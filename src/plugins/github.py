# -*- coding: utf-8 -*-
"""GitHub 加速（原生实现 v2）。

思路照搬 FastGithub / Watt Toolkit（Steam++）的公开做法，两条路线都实现：

**路线一 · 直连（hosts）**
   用多个 DoH 源绕开被污染的本地 DNS，拿到候选 IP；对候选做 TCP 测速，
   再对最快的几个做一次「TLS 握手 + HTTP 首字节」的内容探测——只把真正
   能取到网页数据的 IP 写进 hosts。改完刷新 DNS，全局生效、进程退出也有效。

**路线二 · 本地隧道代理（成功率更高）**
   在本机起一个 HTTP 代理（默认 127.0.0.1:18333），只对 github 相关域名
   走优选 IP，其它网站原样直连。把系统代理指过来之后，浏览器、git 都从
   隧道走，某个 IP 被掐还能换下一个。退出程序时自动把系统代理还原。

写 hosts 需要管理员权限，程序自己检测；不是管理员就用一次 UAC 提权自己
（`--plugin github --hosts-apply <源文件> <目标>`），提权进程只复制文件后退出。
改系统代理只需要当前用户权限，但会备份原值、可一键还原。

两条路线都不使用自签证书，也不解密任何流量。
"""
from __future__ import annotations

import base64
import ctypes
import json
import os
import queue
import re
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk
from urllib.parse import quote
from urllib.request import ProxyHandler, Request, build_opener, urlopen

APP_NAME = "GitHub 加速"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")

# 需要加速的域名：(域名, 说明)
DOMAINS = [
    ("github.com", "主站"),
    ("api.github.com", "API / 客户端"),
    ("github.githubassets.com", "页面样式与脚本"),
    ("avatars.githubusercontent.com", "头像"),
    ("camo.githubusercontent.com", "README 图片代理"),
    ("user-images.githubusercontent.com", "README 图片"),
    ("private-user-images.githubusercontent.com", "私有库图片"),
    ("raw.githubusercontent.com", "raw 文件"),
    ("gist.github.com", "Gist 页面"),
    ("gist.githubusercontent.com", "Gist 内容"),
    ("codeload.github.com", "下载源码包"),
    ("objects.githubusercontent.com", "Release 资源"),
    ("release-assets.githubusercontent.com", "Release 新域名"),
    ("media.githubusercontent.com", "大文件 / LFS"),
]
DOMAIN_NAMES = [d for d, _ in DOMAINS]
DOMAIN_SET = set(DOMAIN_NAMES)
DOMAIN_DESC = dict(DOMAINS)

# DoH 端点：{n} 换成域名。国内几家不依赖翻墙，国外几家结果更干净。
DOH_SOURCES = [
    ("阿里 DoH", "https://dns.alidns.com/resolve?name={n}&type=A"),
    ("腾讯 DoH", "https://doh.pub/resolve?name={n}&type=A"),
    ("DNSPod", "https://dns.pub/resolve?name={n}&type=A"),
    ("Cloudflare", "https://cloudflare-dns.com/dns-query?name={n}&type=A"),
    ("Google", "https://dns.google/resolve?name={n}&type=A"),
    ("Quad9", "https://dns.quad9.net:5053/dns-query?name={n}&type=A"),
]

# 兜底候选：GitHub 长期在用的官方 IP 段。DoH 被拦或只回一条时靠它保命，
# 但全部照样要过测速和内容探测，过期了不会写进 hosts。
SEED_IPS = {
    "github.com": ["140.82.112.3", "140.82.113.3", "140.82.114.3",
                   "140.82.121.3", "20.205.243.166", "20.27.177.113"],
    "api.github.com": ["140.82.112.5", "140.82.113.5", "140.82.114.5",
                       "20.205.243.168"],
    "gist.github.com": ["140.82.112.3", "140.82.113.3", "140.82.114.3"],
    "codeload.github.com": ["140.82.112.9", "140.82.113.9", "140.82.114.9",
                            "20.205.243.165"],
}
_ASSET_IPS = ["185.199.108.133", "185.199.109.133", "185.199.110.133",
              "185.199.111.133"]
for _d in ("avatars.githubusercontent.com", "camo.githubusercontent.com",
           "user-images.githubusercontent.com",
           "private-user-images.githubusercontent.com",
           "raw.githubusercontent.com", "gist.githubusercontent.com",
           "objects.githubusercontent.com",
           "release-assets.githubusercontent.com",
           "media.githubusercontent.com"):
    SEED_IPS[_d] = list(_ASSET_IPS)
SEED_IPS["github.githubassets.com"] = ["185.199.108.154", "185.199.109.154",
                                       "185.199.110.154", "185.199.111.154"]

CONNECT_TIMEOUT = 1.2      # TCP 握手超时
DOH_TIMEOUT = 3            # 单个 DoH 查询超时
HTTP_PROBE_TIMEOUT = 4     # TLS + 首字节探测超时
PROBE_TOP_N = 4            # 每个域名对最快的几个做内容探测
MAX_CANDIDATES = 8         # 每个域名最多留几个候选去测
PARALLEL = 24              # 并发

BEGIN_MARK = "# >>> MStart GitHub Accel BEGIN (auto-generated) >>>"
END_MARK = "# <<< MStart GitHub Accel END <<<"
MUTED_PREFIX = "#MStartOff# "      # 被临时注释的旧条目（纯 ASCII，避免编码问题）

PROXY_HOST = "127.0.0.1"
PROXY_PORT = 18333

HOSTS_PATH = Path(os.environ.get("SystemRoot", r"C:\Windows")) / \
    "System32" / "drivers" / "etc" / "hosts"

_CREATE_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_IPV4_RE = re.compile(r"^\d{1,3}(?:\.\d{1,3}){3}$")
_INTERNET_SETTINGS = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


# ---------------------------------------------------------------- 路径

def _config_dir() -> Path:
    try:
        import app_paths
        d = Path(app_paths.config_dir())
        if str(d):
            return d
    except Exception:                          # noqa: BLE001
        pass
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "MStart" / "config"


CONFIG_DIR = _config_dir()
DATA_DIR = CONFIG_DIR / "github"
CACHE_FILE = DATA_DIR / "last_result.json"
BACKUP_FILE = DATA_DIR / "hosts.original.bak"
PROXY_BAK = DATA_DIR / "proxy_backup.json"
OWNED_FILE = DATA_DIR / "owned.json"


def _ensure_dirs() -> None:
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass


# ---------------------------------------------------------------- 小工具

def is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:                          # noqa: BLE001
        return False


def _valid_ip(ip: str) -> bool:
    if not _IPV4_RE.match(ip or ""):
        return False
    try:
        parts = [int(x) for x in ip.split(".")]
    except ValueError:
        return False
    if any(p > 255 for p in parts):
        return False
    a, b = parts[0], parts[1]
    if a in (0, 10, 127):
        return False
    if a == 172 and 16 <= b <= 31:
        return False
    if a == 192 and b == 168:
        return False
    if a == 169 and b == 254:
        return False
    if a >= 224:
        return False
    return True


def _short_err(exc: BaseException) -> str:
    text = str(exc) or exc.__class__.__name__
    low = text.lower()
    if "timed out" in low or "timeout" in low:
        return "超时"
    if "getaddrinfo" in low or "name or service" in low:
        return "解析失败"
    if "certificate" in low:
        return "证书错误"
    if "refused" in low:
        return "拒绝连接"
    if "unreachable" in low:
        return "网络不可达"
    return text[:36]


# ---------------------------------------------------------------- DoH

def doh_query(tpl: str, name: str) -> list:
    url = tpl.format(n=quote(name))
    req = Request(url, headers={"User-Agent": UA, "Accept": "application/dns-json"})
    with urlopen(req, timeout=DOH_TIMEOUT) as resp:
        raw = resp.read(300000)
    data = json.loads(raw.decode("utf-8", "ignore"))
    out = []
    for ans in (data.get("Answer") or []):
        try:
            if int(ans.get("type") or 0) != 1:
                continue
        except (TypeError, ValueError):
            continue
        ip = str(ans.get("data") or "").strip()
        if _valid_ip(ip):
            out.append(ip)
    return out


def collect_ips(name: str) -> tuple:
    """并行问所有 DoH 源，返回 (去重 IP 列表, 有应答的源名列表)。"""
    results, answered = {}, []
    lock = threading.Lock()

    def work(tag, tpl):
        try:
            ips = doh_query(tpl, name)
        except Exception:                      # noqa: BLE001
            return
        with lock:
            results.setdefault(tag, ips)
            if ips and tag not in answered:
                answered.append(tag)

    threads = [threading.Thread(target=work, args=(t, u), daemon=True)
               for t, u in DOH_SOURCES]
    for t in threads:
        t.start()
    for t in threads:
        t.join(DOH_TIMEOUT + 0.5)

    merged = []
    for _tag, ips in results.items():
        for ip in ips:
            if ip not in merged:
                merged.append(ip)
    for ip in SEED_IPS.get(name, []):
        if ip not in merged:
            merged.append(ip)
    return merged[:MAX_CANDIDATES], answered


# ---------------------------------------------------------------- 探测

def tcp_ms(ip: str, port: int = 443, timeout: float = CONNECT_TIMEOUT):
    """TCP 握手耗时（毫秒），失败返回 None。"""
    t0 = time.perf_counter()
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((ip, port))
    except OSError:
        return None
    finally:
        try:
            sock.close()
        except OSError:
            pass
    return int((time.perf_counter() - t0) * 1000)


def http_probe(ip: str, host: str, timeout: float = HTTP_PROBE_TIMEOUT):
    """TLS 握手 + 发一个 HEAD，收到 HTTP 响应才算这个 IP 真的能用。

    只看 TCP 延迟会踩坑：有些 IP 三次握手正常，一进数据阶段就被掐断，
    表现出来就是"页面一直转圈"。这里直接验证应用层有没有回话。
    """
    t0 = time.perf_counter()
    ctx = ssl.create_default_context()
    try:
        raw = socket.create_connection((ip, 443), timeout=3)
    except OSError:
        return False, None
    try:
        with ctx.wrap_socket(raw, server_hostname=host) as sock:
            sock.settimeout(timeout)
            req = ("HEAD / HTTP/1.1\r\nHost: %s\r\nUser-Agent: %s\r\n"
                   "Accept: */*\r\nConnection: close\r\n\r\n" % (host, UA))
            sock.sendall(req.encode("ascii"))
            data = sock.recv(256)
            if data.startswith(b"HTTP/"):
                return True, int((time.perf_counter() - t0) * 1000)
    except (OSError, ssl.SSLError):
        pass
    finally:
        try:
            raw.close()
        except OSError:
            pass
    return False, None


def best_for_domain(name: str, strict: bool = True) -> dict:
    """给一个域名挑 IP：TCP 测速 → 最快的几个做内容探测 → 取最优。"""
    ips, sources = collect_ips(name)
    if not ips:
        return {"domain": name, "ip": "", "ms": None,
                "note": "没有解析结果", "probe": 0, "verified": False}

    scored, lock = [], threading.Lock()

    def work(ip):
        ms = tcp_ms(ip)
        if ms is not None:
            with lock:
                scored.append((ms, ip))

    threads = [threading.Thread(target=work, args=(ip,), daemon=True) for ip in ips]
    for t in threads:
        t.start()
    for t in threads:
        t.join(CONNECT_TIMEOUT + 0.8)

    if not scored:
        return {"domain": name, "ip": "", "ms": None,
                "note": "候选 %d 个都连不上" % len(ips), "probe": len(ips),
                "verified": False}

    scored.sort()
    if not strict:
        ms, ip = scored[0]
        return {"domain": name, "ip": ip, "ms": ms, "note": "可用（未做内容探测）",
                "probe": len(ips), "verified": False}

    # 对最快的几个并行做内容探测：能取到 HTTP 回包才算数
    top = scored[:PROBE_TOP_N]
    ok_list, lock2 = [], threading.Lock()

    def verify(ms, ip):
        ok, real_ms = http_probe(ip, name)
        if ok:
            with lock2:
                ok_list.append((real_ms if real_ms is not None else ms, ip))

    vthreads = [threading.Thread(target=verify, args=(ms, ip), daemon=True)
                for ms, ip in top]
    for t in vthreads:
        t.start()
    for t in vthreads:
        t.join(HTTP_PROBE_TIMEOUT + 1.5)

    if ok_list:
        ok_list.sort()
        ms, ip = ok_list[0]
        return {"domain": name, "ip": ip, "ms": ms,
                "note": "可用 · 内容已校验", "probe": len(ips), "verified": True}

    ms, ip = scored[0]
    return {"domain": name, "ip": ip, "ms": ms,
            "note": "仅能连上，内容被阻断", "probe": len(ips), "verified": False}


# ---------------------------------------------------------------- hosts

def hosts_exists() -> bool:
    try:
        return HOSTS_PATH.is_file()
    except OSError:
        return False


def read_hosts() -> str:
    raw = HOSTS_PATH.read_bytes()
    for enc in ("utf-8-sig", "gbk", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("latin-1", "ignore")


def _line_disabled(line: str) -> bool:
    return line.lstrip().startswith(MUTED_PREFIX)


def strip_block(text: str) -> str:
    """去掉我们写的托管区。

    结构不完整（有 BEGIN 没 END，可能被人手动改坏）时**原样返回**，
    绝不吞掉后半段文件；这种情况由备份还原兜底。
    """
    lines = text.splitlines()
    has_begin = any(l.strip().startswith(BEGIN_MARK) for l in lines)
    has_end = any(l.strip().startswith(END_MARK) for l in lines)
    if has_begin and not has_end:
        return text

    out, skip = [], False
    for line in lines:
        s = line.strip()
        if s.startswith(BEGIN_MARK):
            skip = True
            continue
        if skip:
            if s.startswith(END_MARK):
                skip = False
            continue
        out.append(line)
    return "\n".join(out)


def unmute_lines(text: str) -> str:
    out = []
    for line in text.splitlines():
        if _line_disabled(line):
            cut = line.find(MUTED_PREFIX)
            out.append(line[:cut] + line[cut + len(MUTED_PREFIX):])
        else:
            out.append(line)
    return "\n".join(out)


def hosts_enabled_count(text: str) -> int:
    count, inside = 0, False
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(BEGIN_MARK):
            inside = True
            continue
        if inside:
            if s.startswith(END_MARK):
                break
            if s and not s.startswith("#"):
                count += 1
    return count


def build_hosts_text(base_text: str, mapping: dict) -> str:
    body = strip_block(base_text)
    out = []
    for line in body.splitlines():
        raw = line.strip()
        if raw and not raw.startswith("#"):
            parts = raw.split()
            if len(parts) >= 2:
                names = [p.lower() for p in parts[1:] if p and not p.startswith("#")]
                if any(n in DOMAIN_SET for n in names):
                    out.append(MUTED_PREFIX + line.lstrip())
                    continue
        out.append(line)

    while out and not out[-1].strip():
        out.pop()

    block = [BEGIN_MARK,
             "# generated by MStart GitHub Accel. Delete this whole block to revert."]
    for name in DOMAIN_NAMES:
        ip = mapping.get(name)
        if ip:
            block.append("%-16s %s" % (ip, name))
    block.append(END_MARK)
    return "\n".join(out + [""] + block) + "\n"


def build_restored_text(current_text: str) -> str:
    body = unmute_lines(strip_block(current_text))
    lines = body.splitlines()
    while lines and not lines[-1].strip():
        lines.pop()
    return "\n".join(lines) + "\n"


# ---- 备份：每次动 hosts 之前都留一份，随时能退回去
def _stamp_dir() -> Path:
    d = DATA_DIR / "hosts_backups"
    _ensure_dirs()
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def hosts_backup_now() -> str:
    """把当前 hosts 存一份（时间戳 + 固定 BACKUP_FILE），返回备份路径。"""
    if not hosts_exists():
        return ""
    stamp = time.strftime("%Y%m%d_%H%M%S")
    target = _stamp_dir() / ("hosts.%s.bak" % stamp)
    made = ""
    try:
        raw = HOSTS_PATH.read_bytes()
        target.write_bytes(raw)
        made = str(target)
        if not BACKUP_FILE.exists():
            BACKUP_FILE.write_bytes(raw)
    except OSError:
        pass
    # 只留最近 5 份时间戳备份，别把磁盘堆满
    try:
        olds = sorted(_stamp_dir().glob("hosts.*.bak"))
        for p in olds[:-5]:
            p.unlink(missing_ok=True)
    except OSError:
        pass
    return made


def hosts_looks_restored(text: str) -> bool:
    """还原成功判定：没有托管区标记，也没有被我们注释掉的条目。"""
    for line in text.splitlines():
        s = line.strip()
        if s.startswith(BEGIN_MARK) or s.startswith(END_MARK):
            return False
        if _line_disabled(line):
            return False
    return True


def _hosts_touched(text: str) -> bool:
    return (BEGIN_MARK in text) or (MUTED_PREFIX in text)


def _latest_backup() -> Path | None:
    if BACKUP_FILE.exists():
        return BACKUP_FILE
    try:
        stamps = sorted(_stamp_dir().glob("hosts.*.bak"))
    except OSError:
        stamps = []
    return stamps[-1] if stamps else None


def _copy_file_as_admin(src: Path) -> tuple:
    """把 src 原样覆盖到 hosts（二进制，不碰编码）。"""
    if is_admin():
        return _copy_into_hosts(src)
    tmp = Path(tempfile.gettempdir()) / ("mstart_hosts_fl_%d.bin" % os.getpid())
    try:
        shutil.copyfile(src, tmp)
    except OSError as exc:
        return False, "准备备份文件失败：%s" % exc
    ok, msg = _runas_self(tmp)
    _cleanup(tmp)
    return ok, msg


def restore_hosts() -> tuple:
    """还原 hosts：先按标记精确还原，校验不过就用备份兜底。"""
    try:
        current = read_hosts()
    except OSError as exc:
        return False, "读 hosts 失败：%s" % exc

    if not _hosts_touched(current):
        return True, "hosts 本来就没有被改动"

    # 第一步：按标记还原（能保留加速期间用户自己加的条目）
    ok, msg = _write_bytes_as_admin(build_restored_text(current), "hosts 已还原")
    if ok:
        try:
            if hosts_looks_restored(read_hosts()):
                return True, "hosts 已还原（读回校验通过）"
        except OSError:
            pass

    # 第二步：标记方式不可靠，用备份原样覆盖
    bak = _latest_backup()
    if bak is None:
        return False, ("按标记还原失败，也找不到备份文件。"
                       "请在 %s 里手动删掉 MStart 那一段" % HOSTS_PATH)

    ok2, msg2 = _copy_file_as_admin(bak)
    if not ok2:
        return False, "用备份还原也失败：%s（备份在 %s）" % (msg2, bak)
    try:
        if hosts_looks_restored(read_hosts()):
            return True, "hosts 已用备份还原（%s）" % bak.name
    except OSError:
        pass
    return True, "hosts 已用备份还原，但读回校验未通过，请检查 %s" % HOSTS_PATH


# ---------------------------------------------------------------- 提权写 hosts

def _write_bytes_as_admin(new_text: str, note: str) -> tuple:
    _ensure_dirs()
    # 动 hosts 之前先留一份原始备份，出任何问题都能原样退回去
    hosts_backup_now()

    tmp = Path(tempfile.gettempdir()) / ("mstart_hosts_%d.txt" % os.getpid())
    data = new_text.replace("\r\n", "\n").replace("\n", "\r\n").encode("utf-8")
    try:
        tmp.write_bytes(data)
    except OSError as exc:
        return False, "临时文件写入失败：%s" % exc

    if is_admin():
        ok, msg = _copy_into_hosts(tmp)
        _cleanup(tmp)
        return (True, note + "，" + msg) if ok else (False, msg)

    ok, msg = _runas_self(tmp)
    _cleanup(tmp)
    return (True, note + "，" + msg) if ok else (False, msg)


def _copy_into_hosts(src: Path) -> tuple:
    try:
        if HOSTS_PATH.exists():
            try:
                os.chmod(HOSTS_PATH, 0o666)
            except OSError:
                pass
        want = Path(src).read_bytes()
        shutil.copyfile(src, HOSTS_PATH)
        # 写完立刻读回比对，字节不一致就报错，绝不假装成功
        got = HOSTS_PATH.read_bytes()
        if got != want:
            return False, "写入后校验不一致（hosts 可能被别的程序占用），已保留备份"
        subprocess.run(["ipconfig", "/flushdns"], capture_output=True,
                       creationflags=_CREATE_NO_WINDOW, timeout=20)
        return True, "已写入 hosts 并刷新 DNS"
    except OSError as exc:
        return False, "写入 hosts 失败：%s" % exc


def _cleanup(*paths) -> None:
    for p in paths:
        try:
            Path(p).unlink()
        except OSError:
            pass


def _runas_self(src: Path) -> tuple:
    ok_mark = Path(str(src) + ".ok")
    err_mark = Path(str(src) + ".err")
    _cleanup(ok_mark, err_mark)

    if getattr(sys, "frozen", False):
        exe = sys.executable
        args = ["--plugin", "github", "--hosts-apply", str(src), str(HOSTS_PATH)]
    else:
        main_py = ""
        for cand in sys.argv:
            if cand.lower().endswith("vstart_clone.py"):
                main_py = cand
                break
        if not main_py:
            main_py = str(Path(__file__).resolve().parent.parent / "vstart_clone.py")
        exe = sys.executable
        args = [main_py, "--plugin", "github",
                "--hosts-apply", str(src), str(HOSTS_PATH)]

    # -ArgumentList 收一个字符串：带空格的路径要自己补引号
    parts = []
    for a in args:
        one = a.replace("'", "''")
        parts.append('"%s"' % one.replace('"', '\\"') if " " in one else one)
    argstr = " ".join(parts)
    script = ("$ErrorActionPreference='Stop'; "
              "Start-Process -FilePath '%s' -ArgumentList '%s' "
              "-Verb RunAs -Wait -WindowStyle Hidden"
              % (exe.replace("'", "''"), argstr))
    enc = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-EncodedCommand", enc],
            capture_output=True, timeout=180,
            creationflags=_CREATE_NO_WINDOW)
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("mbcs", "ignore").strip()
            if "canceled" in err.lower() or "取消" in err:
                return False, "已取消管理员授权，hosts 未改动"
            return False, "提权失败：%s" % (err[:80] or "返回码 %d" % proc.returncode)
    except subprocess.TimeoutExpired:
        return False, "提权超时，hosts 未改动"
    except OSError as exc:
        return False, "无法提权：%s" % exc

    if ok_mark.exists():
        _cleanup(ok_mark, err_mark)
        return True, "已写入 hosts 并刷新 DNS"
    detail = ""
    if err_mark.exists():
        try:
            detail = err_mark.read_text(encoding="utf-8", errors="ignore").strip()
        except OSError:
            detail = ""
        _cleanup(ok_mark, err_mark)
    return False, "写入未完成" + ("：" + detail[:80] if detail else "（授权已取消？）")


def hosts_apply_cli(src: str, dst: str) -> int:
    """提权子进程入口：只复制文件 + 刷 DNS，不建窗口。"""
    ok_mark = Path(src + ".ok")
    err_mark = Path(src + ".err")
    try:
        target = Path(dst)
        if target.exists():
            try:
                os.chmod(target, 0o666)
            except OSError:
                pass
        shutil.copyfile(src, target)
        subprocess.run(["ipconfig", "/flushdns"], capture_output=True,
                       creationflags=_CREATE_NO_WINDOW, timeout=20)
        try:
            ok_mark.write_text("ok", encoding="utf-8")
        except OSError:
            pass
        return 0
    except Exception as exc:                   # noqa: BLE001
        try:
            err_mark.write_text(str(exc), encoding="utf-8")
        except OSError:
            pass
        return 1


# ---------------------------------------------------------------- 系统代理

def get_system_proxy() -> dict:
    """读当前用户的系统代理设置。"""
    out = {"enable": 0, "server": "", "override": ""}
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS)
        try:
            for name, field in (("ProxyEnable", "enable"),
                                ("ProxyServer", "server"),
                                ("ProxyOverride", "override")):
                try:
                    val, _ = winreg.QueryValueEx(key, name)
                except OSError:
                    continue
                out[field] = val
        finally:
            winreg.CloseKey(key)
    except Exception:                          # noqa: BLE001
        pass
    return out


def _notify_proxy_change() -> None:
    """让 WinINet 立刻应用新的代理设置，不用重启浏览器。"""
    try:
        wininet = ctypes.windll.wininet
        wininet.InternetSetOptionW(0, 39, 0, 0)   # SETTINGS_CHANGED
        wininet.InternetSetOptionW(0, 37, 0, 0)   # REFRESH
    except Exception:                          # noqa: BLE001
        pass


def set_system_proxy(enable: bool, server: str = "") -> bool:
    """改系统代理（当前用户，不需要管理员）。"""
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS,
                             0, winreg.KEY_SET_VALUE)
        try:
            if server:
                winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ, server)
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD,
                              1 if enable else 0)
        finally:
            winreg.CloseKey(key)
        _notify_proxy_change()
        return True
    except Exception:                          # noqa: BLE001
        return False


def backup_proxy(adopt: str = "") -> None:
    """把原系统代理设置存起来。

    adopt 有值时表示我们只是「接管」了用户自己已经在跑的代理（比如 v2rayN），
    这种情况关窗口时不能替他关掉代理，否则浏览器立刻又上不去。
    """
    _ensure_dirs()
    if PROXY_BAK.exists():
        return
    try:
        data = get_system_proxy()
        if adopt:
            data["adopt"] = adopt
        PROXY_BAK.write_text(json.dumps(data, ensure_ascii=False),
                             encoding="utf-8")
    except OSError:
        pass


def adopted_proxy() -> str:
    """返回我们替用户打开、且现在仍在生效的外部代理地址。"""
    try:
        data = json.loads(PROXY_BAK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ""
    if not isinstance(data, dict):
        return ""
    addr = str(data.get("adopt") or "")
    if not addr:
        return ""
    st = get_system_proxy()
    if st.get("enable") and str(st.get("server") or "") == addr:
        return addr
    return ""


def restore_proxy() -> bool:
    """把系统代理还原成启用前的样子。"""
    data = None
    try:
        data = json.loads(PROXY_BAK.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        data = None
    if not isinstance(data, dict):
        return set_system_proxy(False)
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS,
                             0, winreg.KEY_SET_VALUE)
        try:
            winreg.SetValueEx(key, "ProxyServer", 0, winreg.REG_SZ,
                              str(data.get("server") or ""))
            winreg.SetValueEx(key, "ProxyOverride", 0, winreg.REG_SZ,
                              str(data.get("override") or ""))
            winreg.SetValueEx(key, "ProxyEnable", 0, winreg.REG_DWORD,
                              1 if data.get("enable") else 0)
        finally:
            winreg.CloseKey(key)
        _notify_proxy_change()
        _cleanup(PROXY_BAK)
        return True
    except Exception:                          # noqa: BLE001
        return False


def our_proxy_active() -> bool:
    st = get_system_proxy()
    return bool(st.get("enable")) and ("127.0.0.1:%d" % PROXY_PORT) in str(
        st.get("server") or "")


# 常见代理客户端的本地端口（只是兜底，真正的发现靠进程名和注册表）
LOCAL_PROXY_PORTS = (10808, 10809, 7890, 7891, 7897, 7898, 1080, 1081,
                     2080, 2081, 8889, 20171, 4780, 7078, 6152, 6153)

# 按进程名认代理客户端：端口可以改，进程名基本不变
PROXY_PROC_HINTS = ("v2ray", "xray", "clash", "mihomo", "verge", "nekoray",
                    "nekobox", "sing-box", "singbox", "ss-local", "ssr",
                    "shadowsocks", "trojan", "hysteria", "naive", "tuic",
                    "qv2ray", "netch", "sstap", "gost", "winsw", "proxy")


def _port_open(port: int, host: str = "127.0.0.1", timeout: float = 0.35) -> bool:
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        return sock.connect_ex((host, port)) == 0
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _pid_name(pid: int) -> str:
    """取进程的完整镜像路径（不依赖 tasklist 的本地化输出）。"""
    try:
        k32 = ctypes.windll.kernel32
        handle = k32.OpenProcess(0x1000, False, int(pid))   # QUERY_LIMITED_INFORMATION
        if not handle:
            return ""
        try:
            size = ctypes.c_ulong(1024)
            buf = ctypes.create_unicode_buffer(1024)
            if k32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return str(buf.value)
            return ""
        finally:
            k32.CloseHandle(handle)
    except Exception:                          # noqa: BLE001
        return ""


def _listen_ports() -> list:
    """[(port, pid)]：本机回环上正在 LISTEN 的 TCP 端口。"""
    out = []
    try:
        proc = subprocess.run(["netstat", "-ano", "-p", "TCP"],
                              capture_output=True, timeout=15,
                              creationflags=_CREATE_NO_WINDOW)
        text = (proc.stdout or b"").decode("mbcs", "ignore")
    except (OSError, subprocess.SubprocessError):
        return out
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5 or parts[0].upper() != "TCP":
            continue
        if parts[3].upper() != "LISTENING":
            continue
        local, pid = parts[1], parts[4]
        host, _, port = local.rpartition(":")
        if host not in ("127.0.0.1", "0.0.0.0", "[::1]", "[::]"):
            continue
        try:
            out.append((int(port), int(pid)))
        except ValueError:
            continue
    return out


def _http_connect_ok(spec: str, timeout: float = 4.0) -> bool:
    """这个端口像不像一个能连 github 的 HTTP 代理。"""
    host, _, port = spec.rpartition(":")
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout)
    except (OSError, ValueError):
        return False
    try:
        sock.settimeout(timeout)
        sock.sendall(b"CONNECT github.com:443 HTTP/1.1\r\n"
                     b"Host: github.com:443\r\n\r\n")
        head = sock.recv(96)
        first = head.split(b"\r\n", 1)[0]
        return head.startswith(b"HTTP/1.") and b" 200" in first
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def _socks5_ok(spec: str, timeout: float = 4.0) -> bool:
    host, _, port = spec.rpartition(":")
    try:
        sock = socket.create_connection((host, int(port)), timeout=timeout)
    except (OSError, ValueError):
        return False
    try:
        sock.settimeout(timeout)
        sock.sendall(b"\x05\x01\x00")
        if sock.recv(2) != b"\x05\x00":
            return False
        name = b"github.com"
        sock.sendall(b"\x05\x01\x00\x03" + bytes([len(name)]) + name
                     + b"\x01\xbb")          # 443
        reply = sock.recv(10)
        return bool(reply) and reply[0] == 0x05 and reply[1] == 0x00
    except OSError:
        return False
    finally:
        try:
            sock.close()
        except OSError:
            pass


def probe_proxy_kind(spec: str) -> str:
    """返回这个本地端口是什么代理：http / socks5 / 空。"""
    if not spec:
        return ""
    host, _, port = spec.rpartition(":")
    if not _port_open(int(port)):
        return ""
    if _http_connect_ok(spec):
        return "http"
    if _socks5_ok(spec):
        return "socks5"
    return ""


def discover_proxy_candidates() -> list:
    """通用发现本机代理，不假设端口号。

    三个来源：注册表里记过的地址、按进程名认出来的监听端口、常见端口兜底。
    """
    found = []

    def add(spec: str) -> None:
        if spec and spec not in found:
            found.append(spec)

    for part in re.split(r"[;,]", str(get_system_proxy().get("server") or "")):
        m = re.search(r"(\d{1,3}(?:\.\d{1,3}){3}|localhost):(\d{2,5})", part)
        if m:
            add("127.0.0.1:%s" % m.group(2))

    by_pid = {}
    for port, pid in _listen_ports():
        if port >= 1024:
            by_pid.setdefault(pid, []).append(port)

    for pid, ports in by_pid.items():
        name = _pid_name(pid).lower()
        if not name:
            continue
        if any(hint in name for hint in PROXY_PROC_HINTS):
            for port in sorted(ports):
                add("127.0.0.1:%d" % port)

    for port in LOCAL_PROXY_PORTS:
        add("127.0.0.1:%d" % port)
    return found


def find_working_local_proxy() -> str:
    """找一个本机正在跑、并且真能打开 github.com 的代理。

    不写死端口：先看注册表记过的地址，再按代理进程名找它监听的端口，
    最后才用常见端口兜底。找到的只是地址，不改任何系统设置。
    """
    for spec in discover_proxy_candidates():
        port = int(spec.rsplit(":", 1)[1])
        if port == PROXY_PORT:
            continue                       # 自己的隧道由调用方单独处理
        if not _port_open(port):
            continue
        if probe_proxy_kind(spec):
            return spec
    return ""


# ---------------------------------------------------------------- PAC 分流
#
# 系统代理只有一个位置，谁写谁占，这就是「加速工具和代理软件打架」的根源。
# PAC 是 Windows 自带的分流机制：可以按域名决定走哪个代理，所以能把
# GitHub 单独挑出来交给本工具，其余流量原样交还给用户自己的代理或直连，
# 而且完全不碰 ProxyEnable / ProxyServer 这两个会被代理软件反复重写的键。

PAC_PORT_BASE = 18334
PAC_PORT_TRIES = 24

# 只把这些后缀交给加速通道
PAC_SUFFIXES = ("github.com", "githubusercontent.com", "githubassets.com",
                "github.io", "github.dev", "githubapp.com", "ghcr.io",
                "git.io", "github.blog")

PAC_FILE_RE = re.compile(r"^http://127\.0\.0\.1:(\d+)/pac$")


def build_pac_text(github_proxy: str, rest_proxy: str = "DIRECT") -> str:
    """生成 PAC：GitHub 走 github_proxy，其它走 rest_proxy。"""
    rest_proxy = rest_proxy or "DIRECT"
    suffixes = ",".join('"%s"' % s for s in PAC_SUFFIXES)
    return (
        "// MStart GitHub Accel (auto-generated)\n"
        "function FindProxyForURL(url, host) {\n"
        "  host = host.toLowerCase();\n"
        "  var gh = [%s];\n"
        "  for (var i = 0; i < gh.length; i++) {\n"
        "    if (host === gh[i] || dnsDomainIs(host, '.' + gh[i])) {\n"
        "      return '%s';\n"
        "    }\n"
        "  }\n"
        "  return '%s';\n"
        "}\n" % (suffixes, github_proxy, rest_proxy))


class PacServer:
    """托管一个 PAC 文件的小服务，只监听回环。

    自己写 accept 循环而不用 http.server：退出时可以随时关掉，不会像
    serve_forever 那样在 shutdown 上卡住。
    """

    def __init__(self, port_base: int = PAC_PORT_BASE):
        self._base = port_base
        self.port = 0
        self.srv = None
        self.text = ""
        self._stop = threading.Event()
        self._thread = None

    def start(self) -> tuple:
        if self.srv is not None:
            return True, "PAC 服务已在运行"
        last = ""
        for port in range(self._base, self._base + PAC_PORT_TRIES):
            try:
                srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                srv.bind(("127.0.0.1", port))
                srv.listen(32)
                srv.settimeout(0.3)
            except OSError as exc:
                last = str(exc)
                try:
                    srv.close()
                except OSError:
                    pass
                continue
            self.srv = srv
            self.port = port
            self._stop.clear()
            self._thread = threading.Thread(target=self._serve, daemon=True)
            self._thread.start()
            return True, "PAC 分流服务已启动 127.0.0.1:%d" % port
        return False, "没有空闲端口可用（%s）" % last

    def stop(self) -> None:
        self._stop.set()
        srv, self.srv = self.srv, None
        self.port = 0
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass

    def running(self) -> bool:
        return self.srv is not None

    def update(self, text: str) -> None:
        self.text = text

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/pac" % self.port

    # ---- 内部
    def _serve(self) -> None:
        srv = self.srv
        while not self._stop.is_set() and srv is not None:
            try:
                conn, _ = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._reply, args=(conn,),
                             daemon=True).start()

    def _reply(self, conn) -> None:
        try:
            conn.settimeout(2.0)
            try:
                conn.recv(2048)
            except OSError:
                pass
            body = (self.text or "").encode("utf-8")
            if not body:
                conn.sendall(b"HTTP/1.1 404 Not Found\r\n"
                             b"Content-Length: 0\r\nConnection: close\r\n\r\n")
                return
            head = ("HTTP/1.1 200 OK\r\n"
                    "Content-Type: application/x-ns-proxy-autoconfig\r\n"
                    "Content-Length: %d\r\n"
                    "Cache-Control: no-store\r\n"
                    "Connection: close\r\n\r\n" % len(body))
            conn.sendall(head.encode("ascii") + body)
        except OSError:
            pass
        finally:
            try:
                conn.close()
            except OSError:
                pass


def get_autoconfig_url() -> str:
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS)
        try:
            val, _ = winreg.QueryValueEx(key, "AutoConfigURL")
            return str(val or "")
        except OSError:
            return ""
        finally:
            winreg.CloseKey(key)
    except Exception:                          # noqa: BLE001
        return ""


def set_autoconfig_url(url: str) -> bool:
    try:
        import winreg
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, _INTERNET_SETTINGS,
                             0, winreg.KEY_SET_VALUE)
        try:
            if url:
                winreg.SetValueEx(key, "AutoConfigURL", 0, winreg.REG_SZ, url)
            else:
                try:
                    winreg.DeleteValue(key, "AutoConfigURL")
                except OSError:
                    pass
        finally:
            winreg.CloseKey(key)
        _notify_proxy_change()
        return True
    except Exception:                          # noqa: BLE001
        return False


def pac_is_ours(url: str) -> bool:
    return bool(PAC_FILE_RE.match(str(url or "")))


def _pac_alive(url: str) -> bool:
    m = PAC_FILE_RE.match(str(url or ""))
    return bool(m) and _port_open(int(m.group(1)), timeout=0.4)


def _load_owned() -> dict:
    try:
        data = json.loads(OWNED_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _save_owned(data: dict) -> None:
    _ensure_dirs()
    try:
        OWNED_FILE.write_text(json.dumps(data, ensure_ascii=False),
                              encoding="utf-8")
    except OSError:
        pass


def restore_owned_settings() -> tuple:
    """只回退「确实是我们写、而且没被别人改过」的设置。

    代理软件会随时重写注册表，所以不能盲目还原：只有当前值仍然等于我们
    写进去的那个值时才动手。
    """
    data = _load_owned()
    if not data:
        return False, "没有本工具改过的记录"
    cur = get_autoconfig_url()
    mine = str(data.get("pac_url") or "")
    orig = str(data.get("original_autoconfig") or "")
    if mine and cur == mine:
        set_autoconfig_url(orig)
        try:
            OWNED_FILE.unlink()
        except OSError:
            pass
        return True, "已撤销 PAC 分流，系统代理回到原来的样子"
    if mine and cur and cur != mine:
        try:
            OWNED_FILE.unlink()
        except OSError:
            pass
        return True, "PAC 已被别的软件改成 %s，没有动它" % cur
    return False, "当前设置不是本工具写的，未改动"


def cleanup_stale_pac() -> str:
    """清掉上次异常退出留下的 PAC（否则全系统的流量都会解析失败）。"""
    url = get_autoconfig_url()
    if not pac_is_ours(url):
        return ""
    if _pac_alive(url):
        return ""                             # 另一个实例还在提供 PAC，别拆
    ok, msg = restore_owned_settings()
    return msg if ok else ""


# ---------------------------------------------------------------- 本地隧道代理

class LocalProxy:
    """极简 HTTP 代理：CONNECT 隧道 + 明文请求转发。

    github 相关域名走优选 IP（带缓存），其它域名原样直连，不碰用户别的流量。
    """

    def __init__(self, host: str = PROXY_HOST, port: int = PROXY_PORT):
        self.host = host
        self.port = port
        self.srv = None
        self._stop = threading.Event()
        self._thread = None
        self._ip_cache = {}          # domain -> (ts, [ip...])
        self._verified = {}          # domain -> (ts, ip)  已确认能读数据的 IP
        self._dead = {}              # domain -> ts  最近确认不通，冷却期内快速拒绝
        self._cache_lock = threading.Lock()
        self.stats = {"connect": 0, "http": 0, "fail": 0}

    # ---- 生命周期
    def start(self) -> tuple:
        if self.srv is not None:
            return True, "已在运行"
        try:
            srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            srv.bind((self.host, self.port))
            srv.listen(128)
            srv.settimeout(0.5)
        except OSError as exc:
            return False, "端口 %d 被占用或无法监听：%s" % (self.port, exc)
        self.srv = srv
        self._stop.clear()
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()
        return True, "本地代理已启动 %s:%d" % (self.host, self.port)

    def stop(self) -> None:
        self._stop.set()
        if self.srv is not None:
            try:
                self.srv.close()
            except OSError:
                pass
            self.srv = None

    def running(self) -> bool:
        return self.srv is not None

    # ---- 选 IP
    def candidates(self, host: str) -> list:
        """返回这个域名的候选 IP（快的在前）。

        首次访问某个域名时不能卡太久，所以先拿内置候选 + 一次快速 DoH 补齐，
        按 TCP 延迟排一下就用；真正的「内容校验」发生在测速阶段。
        """
        if host not in DOMAIN_SET:
            return []
        with self._cache_lock:
            hit = self._ip_cache.get(host)
            if hit and time.time() - hit[0] < 120:
                return list(hit[1])

        ips = list(SEED_IPS.get(host, []))
        try:
            for ip in collect_ips(host)[0]:
                if ip not in ips:
                    ips.append(ip)
        except Exception:                      # noqa: BLE001
            pass

        scored, lock = [], threading.Lock()

        def ping(ip):
            ms = tcp_ms(ip, timeout=0.8)
            if ms is not None:
                with lock:
                    scored.append((ms, ip))

        threads = [threading.Thread(target=ping, args=(ip,), daemon=True)
                   for ip in ips[:MAX_CANDIDATES]]
        for t in threads:
            t.start()
        for t in threads:
            t.join(1.5)

        scored.sort()
        out = [ip for _ms, ip in scored] or ips
        with self._cache_lock:
            self._ip_cache[host] = (time.time(), out)
        return out

    def _probe_best(self, host: str, ips: list) -> str:
        """并行做内容探测，返回第一个真正能取到 HTTP 回包的 IP。"""
        if not ips:
            return ""
        got, lock = [], threading.Lock()

        def one(ip):
            ok, ms = http_probe(ip, host, timeout=2.5)
            if ok:
                with lock:
                    got.append((ms if ms is not None else 9999, ip))

        threads = [threading.Thread(target=one, args=(ip,), daemon=True)
                   for ip in ips]
        for t in threads:
            t.start()
        for t in threads:
            t.join(3.0)
        if not got:
            return ""
        got.sort()
        return got[0][1]

    def _rotate(self, host: str, ip: str) -> None:
        """把这个 IP 挪到队尾，下次请求换下一个试。"""
        with self._cache_lock:
            hit = self._ip_cache.get(host)
            if not hit:
                return
            order = [x for x in hit[1] if x != ip] + [ip]
            self._ip_cache[host] = (hit[0], order)

    def _upstream(self, host: str, port: int):
        """返回已连上的 socket；github 域名依次试候选 IP。"""
        dead = self._dead.get(host)
        if dead and time.time() - dead < 30:
            return None, ""
        cands = self.candidates(host)
        if not cands:
            try:
                return socket.create_connection((host, port), timeout=8), host
            except OSError:
                return None, ""

        if port == 443:
            vhit = None
            with self._cache_lock:
                vhit = self._verified.get(host)
            if vhit and time.time() - vhit[0] < 300 and vhit[1] in cands:
                cands = [vhit[1]] + [ip for ip in cands if ip != vhit[1]]
            else:
                good = self._probe_best(host, cands[:4])
                if good:
                    cands = [good] + [ip for ip in cands if ip != good]
                    with self._cache_lock:
                        self._verified[host] = (time.time(), good)
                else:
                    # 没有一个 IP 真能读到数据：加速链路此刻不通。
                    # 记 30 秒冷却，避免用户每刷新一次都要干等十几秒。
                    self._dead[host] = time.time()
                    return None, ""

        for ip in cands[:4]:
            try:
                return socket.create_connection((ip, port), timeout=2.2), ip
            except OSError:
                self._rotate(host, ip)
                continue
        return None, ""

    # ---- 服务循环
    def _serve(self) -> None:
        srv = self.srv
        while not self._stop.is_set() and srv is not None:
            try:
                conn, addr = srv.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle, args=(conn, addr),
                             daemon=True).start()

    def _handle(self, conn, addr) -> None:
        up = None
        try:
            conn.settimeout(15)
            head = b""
            while b"\r\n\r\n" not in head and len(head) < 65536:
                chunk = conn.recv(4096)
                if not chunk:
                    return
                head += chunk
            if not head:
                return
            first = head.split(b"\r\n", 1)[0].decode("latin-1", "ignore")
            parts = first.split()
            if len(parts) < 3:
                self._fail(conn, 400, "Bad Request")
                return
            method, target = parts[0].upper(), parts[1]

            if method == "CONNECT":
                host, _, port_s = target.partition(":")
                port = int(port_s or 443)
                self.stats["connect"] += 1
                up, ip = self._upstream(host, port)
                if up is None:
                    self.stats["fail"] += 1
                    self._fail(conn, 502, "Bad Gateway")
                    return
                conn.sendall(b"HTTP/1.1 200 Connection Established\r\n"
                             b"Proxy-Agent: MStart\r\n\r\n")
                rest = head.split(b"\r\n\r\n", 1)[1]
                if rest:
                    up.sendall(rest)
                self._pipe(conn, up)
                return

            # 明文 HTTP：只有绝对 URL 才需要代转
            if target.lower().startswith("http://"):
                rest_url = target[7:]
                host, _, path = rest_url.partition("/")
                hostname, _, port_s = host.partition(":")
                port = int(port_s or 80)
                path = "/" + path if path else "/"
                self.stats["http"] += 1
                up, _ip = self._upstream(hostname, port)
                if up is None:
                    self.stats["fail"] += 1
                    self._fail(conn, 502, "Bad Gateway")
                    return
                lines = head.split(b"\r\n")
                lines[0] = ("%s %s %s" % (method, path, parts[2])).encode("latin-1")
                kept = [lines[0]]
                for ln in lines[1:]:
                    low = ln.lower()
                    if low.startswith(b"proxy-connection:") or \
                            low.startswith(b"proxy-authorization:"):
                        continue
                    kept.append(ln)
                up.sendall(b"\r\n".join(kept))
                self._pipe(conn, up)
                return

            self._fail(conn, 400, "Bad Request")
        except Exception:                      # noqa: BLE001
            self.stats["fail"] += 1
        finally:
            for s in (conn, up):
                if s is None:
                    continue
                try:
                    s.close()
                except OSError:
                    pass

    def _fail(self, conn, code: int, text: str) -> None:
        try:
            conn.sendall(("HTTP/1.1 %d %s\r\nContent-Length: 0\r\n"
                          "Connection: close\r\n\r\n" % (code, text)).encode("latin-1"))
        except OSError:
            pass

    def _pipe(self, a, b) -> None:
        """双向转发；任一端断开就拆两边。"""
        done = threading.Event()

        def pump(src, dst):
            try:
                while not done.is_set():
                    try:
                        chunk = src.recv(65536)
                    except (socket.timeout, OSError):
                        break
                    if not chunk:
                        break
                    dst.sendall(chunk)
            except OSError:
                pass
            finally:
                done.set()
                for s in (src, dst):
                    try:
                        s.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

        t = threading.Thread(target=pump, args=(b, a), daemon=True)
        t.start()
        pump(a, b)
        t.join(0.3)


# ---------------------------------------------------------------- 其它

def _config_browser() -> str:
    """取主程序设置里的自定义浏览器路径（便携版 Chrome 常没注册系统默认）。"""
    try:
        from app_paths import config_dir
        path = Path(config_dir()) / "launcher.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        opt = data.get("options") or {}
        mode = str(opt.get("browser_mode") or "")
        exe = str(opt.get("browser_path") or "")
        if "默认" in mode:
            return ""
        if exe and Path(exe).exists():
            return exe
    except Exception:                          # noqa: BLE001
        pass
    return ""


def _fallback_browsers() -> list:
    """配置里没有浏览器时的兜底：常见安装位置的 Chrome / Edge。"""
    out = []
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        for rel in ("Google/Chrome/Application/chrome.exe",
                    "Microsoft/Edge/Application/msedge.exe"):
            p = Path(base) / rel
            if p.exists():
                out.append(str(p))
    return out


def open_url(url: str) -> bool:
    """唤起浏览器：自定义浏览器 → 系统默认 → 常见浏览器 → cmd start → ShellExecute。"""
    exe = _config_browser()
    if exe:
        try:
            subprocess.Popen([exe, url], close_fds=True,
                             creationflags=getattr(subprocess,
                                                   "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            pass
    try:
        os.startfile(url)                      # noqa: S606
        return True
    except OSError:
        pass
    for exe in _fallback_browsers():
        try:
            subprocess.Popen([exe, url], close_fds=True,
                             creationflags=getattr(subprocess,
                                                   "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            continue
    if os.name == "nt":
        try:
            subprocess.Popen(["cmd", "/c", "start", "", url], close_fds=True,
                             creationflags=getattr(subprocess,
                                                   "CREATE_NO_WINDOW", 0))
            return True
        except OSError:
            pass
        try:
            rc = ctypes.windll.shell32.ShellExecuteW(None, "open", url,
                                                     None, None, 1)
            if rc > 32:
                return True
        except Exception:                      # noqa: BLE001
            pass
    return False


def proxy_can_reach_github(server: str, timeout: float = 7.0) -> bool:
    """实测这个系统代理能不能打开 github.com（用来判断要不要再加速）。"""
    if not server:
        return False
    url = server if server.startswith("http") else "http://" + server
    opener = build_opener(ProxyHandler({"http": url, "https": url}))
    try:
        req = Request("https://github.com/", headers={"User-Agent": UA})
        with opener.open(req, timeout=timeout) as resp:
            return 200 <= resp.status < 400
    except Exception:                          # noqa: BLE001
        return False


# ---------------------------------------------------------------- 界面

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.rows = {}
        self.busy = False
        self.q = queue.Queue()
        self._poll_job = None
        self._note = ""
        self.proxy = LocalProxy()
        self.pac = PacServer()
        self.strict = tk.BooleanVar(value=True)

        root.title(APP_NAME)
        root.geometry("880x640")
        root.minsize(780, 560)
        root.protocol("WM_DELETE_WINDOW", self._on_close)

        style = ttk.Style(root)
        try:
            style.theme_use("vista")
        except Exception:                      # noqa: BLE001
            pass
        style.configure("Accel.TButton", padding=(12, 5))
        style.configure("Treeview", rowheight=24)

        head = tk.Frame(root, padx=14, pady=8)
        head.pack(fill="x")
        self.state_lbl = tk.Label(head, text="正在检查…", anchor="w",
                                  font=("Microsoft YaHei UI", 10, "bold"))
        self.state_lbl.pack(side="left")
        self.proxy_lbl = tk.Label(head, text="", anchor="e",
                                  font=("Microsoft YaHei UI", 9), fg="#b36b00")
        self.proxy_lbl.pack(side="right")

        tk.Label(root, justify="left", anchor="w", padx=14,
                 font=("Microsoft YaHei UI", 9), fg="#555555",
                 text=("① 一键加速：加一层 PAC 分流，只把 GitHub 相关域名交给加速通道，"
                       "其它网站和你的代理软件完全不受影响。\n"
                       "② 写 hosts：把校验过的真实 IP 写进 hosts，适合 git / 命令行。\n"
                       "③ 本地代理：起一个只加速 GitHub 的本地隧道，并把系统代理指向它。")).pack(fill="x")

        body = tk.Frame(root, padx=14, pady=6)
        body.pack(fill="both", expand=True)
        cols = ("domain", "ip", "ms", "note")
        self._sort_col = None
        self._sort_desc = False
        self.tree = ttk.Treeview(body, columns=cols, show="headings", height=11)
        for c, title, w, anchor in (("domain", "域名", 320, "w"),
                                    ("ip", "最优 IP", 140, "w"),
                                    ("ms", "延迟", 70, "e"),
                                    ("note", "说明", 210, "w")):
            self.tree.heading(c, text=title, command=lambda cc=c: self._sort_by(cc))
            self.tree.column(c, width=w, anchor=anchor, stretch=(c == "domain"))
        self.tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.tag_configure("ok", foreground="#0a7d32")
        self.tree.tag_configure("warn", foreground="#b36b00")
        self.tree.tag_configure("bad", foreground="#999999")

        for name, desc in DOMAINS:
            self.tree.insert("", "end", iid=name, values=(name, "-", "-", desc),
                             tags=("bad",))

        opt = tk.Frame(root, padx=14)
        opt.pack(fill="x")
        tk.Checkbutton(opt, text="内容校验（推荐，多点几秒但能排除「能连不能读」的 IP）",
                       variable=self.strict,
                       font=("Microsoft YaHei UI", 9)).pack(side="left")

        bar = tk.Frame(root, padx=14, pady=8)
        bar.pack(fill="x")
        self.btn_smart = ttk.Button(bar, text="一键加速",
                                    style="Accel.TButton", command=self.do_smart)
        self.btn_smart.pack(side="left")
        self.btn_accel = ttk.Button(bar, text="写 hosts",
                                    command=self.do_accel)
        self.btn_accel.pack(side="left", padx=6)
        self.btn_proxy = ttk.Button(bar, text="本地代理",
                                    command=self.do_proxy)
        self.btn_proxy.pack(side="left")
        self.btn_stop = ttk.Button(bar, text="停止 / 还原", command=self.do_restore)
        self.btn_stop.pack(side="left", padx=6)
        ttk.Button(bar, text="测试连接", command=self.do_test).pack(side="left")
        ttk.Button(bar, text="打开 GitHub", command=self.do_open).pack(
            side="left", padx=6)
        ttk.Button(bar, text="关闭", command=self._on_close).pack(side="right")

        self.log_lbl = tk.Label(root, text="", anchor="w", justify="left",
                                padx=14, pady=6, wraplength=840,
                                font=("Microsoft YaHei UI", 9), fg="#333333")
        self.log_lbl.pack(fill="x", side="bottom")

        self.refresh_state()
        self.load_cache()
        self._poll()

    # ---- 状态
    def _hosts_active(self) -> bool:
        try:
            return hosts_enabled_count(read_hosts()) > 0
        except OSError:
            return False

    def _sync_buttons(self) -> None:
        """三种加速方式互斥：开了一个，另外两个按钮置灰。"""
        hosts_on = self._hosts_active()
        proxy_on = self.proxy.running()
        pac_on = pac_is_ours(get_autoconfig_url())
        busy = self.busy

        def st(can_use: bool) -> str:
            return "normal" if (can_use and not busy) else "disabled"

        # 已经启用任一方式时，「一键加速」也不需要了
        self.btn_smart.configure(state=st(not (hosts_on or proxy_on or pac_on)))
        self.btn_accel.configure(state=st(not proxy_on and not pac_on))
        self.btn_proxy.configure(state=st(not hosts_on and not pac_on))
        self.btn_stop.configure(state=st(True))

    def refresh_state(self) -> None:
        host_txt, host_col = "hosts：未启用", "#666666"
        if not hosts_exists():
            host_txt, host_col = "找不到系统 hosts 文件", "#a00000"
        else:
            try:
                n = hosts_enabled_count(read_hosts())
                if n:
                    host_txt, host_col = "hosts：已启用（%d 个域名）" % n, "#0a7d32"
            except OSError as exc:
                host_txt, host_col = "读 hosts 失败：%s" % _short_err(exc), "#a00000"

        if pac_is_ours(get_autoconfig_url()):
            pac_txt = ("PAC 分流：已启用" if self.pac.running()
                       else "PAC 分流：已配置但服务未运行")
            pac_col = "#0a7d32" if self.pac.running() else "#b36b00"
        else:
            pac_txt, pac_col = "", "#666666"

        if self.proxy.running() and our_proxy_active():
            proxy_txt, proxy_col = "本地代理：运行中", "#0a7d32"
        elif self.proxy.running():
            proxy_txt, proxy_col = "本地加速隧道：运行中", "#0a7d32"
        else:
            proxy_txt, proxy_col = "本地加速隧道：未启动", "#666666"

        parts = [host_txt, proxy_txt]
        if pac_txt:
            parts.append(pac_txt)
        self.state_lbl.configure(text="    ".join(parts), fg="#333333")

        other = get_system_proxy()
        if pac_is_ours(get_autoconfig_url()):
            self.proxy_lbl.configure(
                text="只加速 GitHub，其它网站按你原来的设置走")
        elif our_proxy_active():
            self.proxy_lbl.configure(text="系统代理：本工具的本地隧道")
        elif other.get("enable"):
            self.proxy_lbl.configure(
                text="现有系统代理 %s（浏览器走它，不受 hosts 影响）"
                     % (other.get("server") or "?"))
        elif other.get("server"):
            self.proxy_lbl.configure(
                text="系统代理已关闭（记录里是 %s），点「一键加速」自动处理"
                     % other.get("server"))
        else:
            self.proxy_lbl.configure(text="")

        self._sync_buttons()

    def log(self, text: str) -> None:
        try:
            self.log_lbl.configure(text=text)
        except tk.TclError:
            pass

    def load_cache(self) -> None:
        try:
            data = json.loads(CACHE_FILE.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        rows = data.get("domains") or {}
        for name, info in rows.items():
            if name in DOMAIN_SET:
                self.rows[name] = info
                self._paint(info)
        ts = data.get("time")
        if ts:
            self.log("上次测速：%s" % time.strftime("%m-%d %H:%M",
                                                   time.localtime(ts)))

    def save_cache(self) -> None:
        _ensure_dirs()
        try:
            CACHE_FILE.write_text(json.dumps(
                {"time": time.time(), "domains": self.rows},
                ensure_ascii=False, indent=1), encoding="utf-8")
        except OSError:
            pass

    def _paint(self, info: dict) -> None:
        name = info.get("domain") or ""
        if not name:
            return
        ip = info.get("ip") or "-"
        ms = info.get("ms")
        note = info.get("note") or DOMAIN_DESC.get(name, "")
        if info.get("verified"):
            tag = "ok"
        elif ip != "-":
            tag = "warn"
        else:
            tag = "bad"
        try:
            self.tree.item(name, values=(
                name, ip, ("%d ms" % ms) if ms is not None else "-", note),
                tags=(tag,))
        except tk.TclError:
            pass

    # ---- 排序（点表头）
    def _sort_key_of(self, col: str):
        def key(name):
            row = self.rows.get(name) or {}
            if col == "ms":
                ms = row.get("ms")
                # 没有延迟的排最后
                return (1, 0.0) if ms is None else (0, float(ms))
            if col == "ip":
                ip = row.get("ip") or ""
                try:
                    return (0, tuple(int(x) for x in ip.split(".")))
                except ValueError:
                    return (2, ())
            if col == "note":
                return (1, row.get("note") or DOMAIN_DESC.get(name, ""))
            return (1, name)
        return key

    def _is_blank(self, name: str, col: str) -> bool:
        row = self.rows.get(name) or {}
        if col == "ms":
            return row.get("ms") is None
        if col == "ip":
            return not (row.get("ip") or "")
        return False

    def _reorder(self) -> None:
        if not self._sort_col:
            return
        col = self._sort_col
        names = list(DOMAIN_NAMES)
        names.sort(key=self._sort_key_of(col), reverse=self._sort_desc)
        # 「没有数据」的行永远沉底，不然降序时全跑到最上面
        filled = [n for n in names if not self._is_blank(n, col)]
        blank = [n for n in names if self._is_blank(n, col)]
        for i, n in enumerate(filled + blank):
            try:
                self.tree.move(n, "", i)
            except tk.TclError:
                pass

    def _sort_by(self, col: str) -> None:
        if self._sort_col == col:
            self._sort_desc = not self._sort_desc
        else:
            self._sort_col, self._sort_desc = col, False
        self._reorder()
        for c, title in (("domain", "域名"), ("ip", "最优 IP"),
                         ("ms", "延迟"), ("note", "说明")):
            mark = ""
            if c == self._sort_col:
                mark = " ▼" if self._sort_desc else " ▲"
            try:
                self.tree.heading(c, text=title + mark)
            except tk.TclError:
                pass

    # ---- 事件循环
    def _poll(self) -> None:
        try:
            while True:
                kind, payload = self.q.get_nowait()
                if kind == "row":
                    self.rows[payload["domain"]] = payload
                    self._paint(payload)
                elif kind == "log":
                    self.log(payload)
                elif kind == "done":
                    self._finish()
        except queue.Empty:
            pass
        except Exception:                      # noqa: BLE001
            pass
        try:
            self._poll_job = self.root.after(120, self._poll)
        except tk.TclError:
            self._poll_job = None

    def _set_busy(self, busy: bool) -> None:
        self.busy = busy
        try:
            self._sync_buttons()
        except tk.TclError:
            pass

    def _finish(self) -> None:
        self._set_busy(False)
        self.save_cache()
        self._reorder()
        ok = [r for r in self.rows.values() if r.get("verified")]
        if ok:
            ok.sort(key=lambda r: r.get("ms") or 9999)
            summary = ("完成：%d/%d 个域名取到可用的内容校验 IP，最快 %s（%d ms）"
                       % (len(ok), len(DOMAIN_NAMES), ok[0]["domain"],
                          ok[0].get("ms") or 0))
        else:
            weak = [r for r in self.rows.values() if r.get("ip")]
            summary = ("没有域名通过内容校验。%s" %
                       ("有 %d 个只能连上但取不到内容，建议改用「本地代理」"
                        % len(weak) if weak else
                        "当前网络对 GitHub 阻断很强，建议改用「本地代理」或自己的代理工具。"))
        note, self._note = self._note, ""
        self.log((note + "\n" + summary) if note else summary)
        self.refresh_state()

    # ---- 测速
    def do_test(self) -> None:
        if self.busy:
            return
        self._set_busy(True)
        self.log("正在测速并校验内容…")
        threading.Thread(target=self._probe_worker, args=(None,), daemon=True).start()

    def _probe_worker(self, then: str | None) -> None:
        if then == "smart" and self._smart_try_local():
            then = None                    # 已经接管本机代理，测速只用来刷新表格
        try:
            strict = bool(self.strict.get())
        except Exception:                      # noqa: BLE001
            strict = True
        sem = threading.Semaphore(PARALLEL)
        counter = {"n": 0}
        lock = threading.Lock()

        def one(name):
            with sem:
                info = best_for_domain(name, strict)
            with lock:
                counter["n"] += 1
                self.q.put(("row", info))
                self.q.put(("log", "已检测 %d/%d：%s"
                            % (counter["n"], len(DOMAIN_NAMES), name)))

        threads = [threading.Thread(target=one, args=(n,), daemon=True)
                   for n in DOMAIN_NAMES]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        if then == "hosts":
            self._apply_hosts()
        elif then == "proxy":
            self._start_proxy()
        elif then == "smart":
            self._smart_decide()
        self.q.put(("done", None))

    # ---- 一键加速：一律走 PAC 分流，绝不覆盖用户已有的代理
    def _apply_pac(self, github_proxy: str, rest_proxy: str = "DIRECT") -> tuple:
        """把 GitHub 的流量交给 github_proxy，其余交给 rest_proxy。"""
        orig = get_autoconfig_url()
        if orig and not pac_is_ours(orig):
            return False, ("你已经在用自动配置脚本 %s，为免覆盖它，"
                           "这次不改系统设置" % orig)
        self.pac.update(build_pac_text(github_proxy, rest_proxy))
        ok, msg = self.pac.start()
        if not ok:
            return False, msg
        if not set_autoconfig_url(self.pac.url):
            self.pac.stop()
            return False, "写入系统 PAC 地址失败（可能没有权限）"
        _save_owned({"original_autoconfig": orig,
                     "pac_url": self.pac.url,
                     "github_proxy": github_proxy,
                     "rest_proxy": rest_proxy,
                     "ts": time.time()})
        return True, msg

    def _pac_rest(self) -> str:
        """PAC 里「其它流量」走哪：沿用用户原来的系统代理，没有就直连。"""
        st = get_system_proxy()
        if st.get("enable") and st.get("server") and not our_proxy_active():
            return "PROXY %s" % st.get("server")
        return "DIRECT"

    def _smart_try_local(self) -> bool:
        """最快的一条路：本机有能用的代理，就用 PAC 把 GitHub 分流给它。"""
        if pac_is_ours(get_autoconfig_url()) and self.pac.running():
            self._note = "PAC 分流已经在生效，不需要重复设置"
            return True
        self.q.put(("log", "正在检查本机有没有能用的代理…"))
        spec = find_working_local_proxy()
        if not spec:
            return False
        kind = probe_proxy_kind(spec) or "http"
        gh = ("SOCKS5 %s" % spec) if kind == "socks5" else ("PROXY %s" % spec)
        ok, msg = self._apply_pac(gh + "; DIRECT", self._pac_rest())
        if not ok:
            self.q.put(("log", "找到代理 %s，但 %s" % (spec, msg)))
            return False
        rest = self._pac_rest()
        self._note = ("已启用 PAC 分流：GitHub 走你本机的代理 %s，其它网站%s。"
                      "你原来的系统代理设置一点没动。"
                      % (spec, "仍走原代理" if rest != "DIRECT" else "直连"))
        return True

    def do_smart(self) -> None:
        if self.busy:
            return
        self._set_busy(True)
        self.log("一键加速：先看本机有没有能用的代理，没有就测速建隧道…")
        threading.Thread(target=self._probe_worker, args=("smart",),
                         daemon=True).start()

    def _smart_decide(self) -> None:
        """测速完成后按现状选一条路，原则是不覆盖用户已有的代理。"""
        cur = get_autoconfig_url()
        if cur and not pac_is_ours(cur):
            self._note = ("你已经在用自动配置脚本 %s。为免覆盖它，这次不改系统设置；"
                          "请用「写 hosts」，或把 github 相关域名加进你自己的 PAC。"
                          % cur)
            return

        st = get_system_proxy()
        server = str(st.get("server") or "")
        if (st.get("enable") and server and not our_proxy_active()
                and proxy_can_reach_github(server)):
            self._note = ("你现在的代理 %s 已经能正常打开 GitHub（实测 200），"
                          "不需要加速，直接点「打开 GitHub」即可" % server)
            return

        good = [r for r in self.rows.values() if r.get("verified")]
        if not good:
            self._note = ("本机没找到可用代理，也没有通过内容校验的 IP。"
                          "可以先试「写 hosts」，或检查你的代理软件是否正常。")
            return
        self._note = ("已用 PAC 把 GitHub 分流到本地加速隧道（%d 个域名），"
                      "其它网站不受影响" % len(good))
        self.q.put(("log", self._note + "…"))
        self._start_proxy(use_pac=True)

    def _apply_hosts(self) -> None:
        good = {n: r.get("ip") for n, r in self.rows.items()
                if r.get("ip") and r.get("verified")}
        weak = {n: r.get("ip") for n, r in self.rows.items()
                if r.get("ip") and not r.get("verified")}
        if not good:
            self.q.put(("log", "没有通过内容校验的 IP，未改动 hosts。"
                               "建议改用「启动本地代理」。"))
            return
        mapping = dict(good)
        # 没校验通过的域名，宁可留着它走系统 DNS，也不写一个可能被掐的 IP
        self.q.put(("log", "正在写入 hosts（没有管理员权限时会弹一次授权）…"))
        try:
            current = read_hosts()
        except OSError as exc:
            self.q.put(("log", "读 hosts 失败：%s" % _short_err(exc)))
            return
        text = build_hosts_text(current, mapping)
        ok, msg = _write_bytes_as_admin(text, "已加速 %d 个域名" % len(mapping))
        extra = ("（另有 %d 个域名只连得上、取不到内容，已跳过）" % len(weak)
                 if weak else "")
        self.q.put(("log", (msg if ok else "失败：" + msg) + extra))

    def do_accel(self) -> None:
        if self.busy:
            return
        if self.proxy.running():
            self.log("本地代理正在运行。两种加速方式只能用一个，"
                     "先点「停止 / 还原」再写 hosts。")
            self.refresh_state()
            return
        if get_system_proxy().get("enable") and not our_proxy_active():
            # 不再劝用户关代理：关掉代理往往就是「加速完反而上不去」的根源
            self.log("系统代理 %s 正在启用：浏览器会走代理、不读 hosts，"
                     "hosts 只对 git 等直连程序有效。这次不会改动你的代理设置；"
                     "要给浏览器加速请用「一键加速」或「本地代理」。"
                     % (get_system_proxy().get("server") or "?"))
        self._set_busy(True)
        self.log("直连加速：先测速校验，再写 hosts")
        threading.Thread(target=self._probe_worker, args=("hosts",),
                         daemon=True).start()

    def do_proxy(self) -> None:
        if self.busy:
            return
        if self._hosts_active():
            self.log("hosts 加速已生效。两种方式只能用一个，"
                     "先点「停止 / 还原」再切到本地代理。")
            self.refresh_state()
            return
        if self.proxy.running():
            messagebox.showinfo(APP_NAME, "本地加速隧道已经在运行。", parent=self.root)
            return
        cur = get_autoconfig_url()
        if cur and not pac_is_ours(cur):
            messagebox.showinfo(
                APP_NAME,
                "你已经在用自动配置脚本（PAC）：%s\n\n"
                "为避免覆盖它，本工具不写系统设置。需要加速请改用「写 hosts」，"
                "或把 github 相关域名加进你自己的 PAC。" % cur,
                parent=self.root)
            return
        self._set_busy(True)
        self.log("启动本地加速隧道：先测速校验 IP，再用 PAC 只把 GitHub 分流过去")
        threading.Thread(target=self._probe_worker, args=("proxy",),
                         daemon=True).start()

    def _start_proxy(self, use_pac: bool = True) -> None:
        # 把刚校验出来的 IP 直接灌进代理缓存，浏览器第一个请求不用再等测速
        for name, row in self.rows.items():
            ip = row.get("ip")
            if not ip:
                continue
            cands = [ip] + [x for x in SEED_IPS.get(name, []) if x != ip]
            with self.proxy._cache_lock:
                self.proxy._ip_cache[name] = (time.time(), cands)

        ok, msg = self.proxy.start()
        if not ok:
            self.q.put(("log", msg))
            return
        if use_pac:
            ok2, msg2 = self._apply_pac(
                "PROXY %s:%d; DIRECT" % (PROXY_HOST, PROXY_PORT), self._pac_rest())
            if ok2:
                self.q.put(("log", msg + "；" + msg2 + "。浏览器直接开 github.com 即可"))
            else:
                self.q.put(("log", msg + "；但 PAC 设置失败：" + msg2))
            return
        backup_proxy()
        if set_system_proxy(True, "%s:%d" % (PROXY_HOST, PROXY_PORT)):
            self.q.put(("log", msg + "，系统代理已指向它"))
        else:
            self.q.put(("log", msg + "，但改系统代理失败；"
                                 "请手动把代理设成 %s:%d" % (PROXY_HOST, PROXY_PORT)))

    # ---- 还原
    def do_restore(self) -> None:
        if self.busy:
            return
        acted = []
        if self.pac.running() or pac_is_ours(get_autoconfig_url()):
            ok, msg = restore_owned_settings()     # 先撤销注册表，再停服务
            self.pac.stop()
            acted.append(msg if ok else "PAC：" + msg)
        if self.proxy.running():
            self.proxy.stop()
            acted.append("已停本地加速隧道")
        if our_proxy_active() or PROXY_BAK.exists():
            adopt = adopted_proxy()
            if restore_proxy():
                acted.append("系统代理已还原")
                if adopt:
                    acted.append("你自己的代理 %s 还在跑，要用时点「一键加速」"
                                 "会自动接管" % adopt)
            else:
                acted.append("系统代理还原失败，请手动检查")

        self._set_busy(True)
        self.log("正在还原 hosts（会先备份，可能弹一次授权）…")

        def work():
            ok, msg = restore_hosts()
            text = "；".join(acted + [msg])
            self.q.put(("log", text))
            self.q.put(("done", None))

        threading.Thread(target=work, daemon=True).start()

    # ---- 小动作
    def do_open(self) -> None:
        ok = open_url("https://github.com")
        if ok:
            self.log("已打开 github.com")
        else:
            self.log("唤起浏览器失败：系统里没找到可用的浏览器，"
                     "请在主程序设置里指定浏览器路径")
        self.refresh_state()

    def _on_close(self) -> None:
        # 退出前收拾自己的东西，但别把用户自己的代理一起关掉
        try:
            if self.pac.running() or pac_is_ours(get_autoconfig_url()):
                restore_owned_settings()       # PAC 必须先撤，否则全系统无分流
                self.pac.stop()
            if self.proxy.running():
                self.proxy.stop()
            if adopted_proxy():
                pass                      # 接管的是用户自己的代理，保持开启
            elif our_proxy_active() or PROXY_BAK.exists():
                restore_proxy()
        except Exception:                      # noqa: BLE001
            pass
        if self._poll_job is not None:
            try:
                self.root.after_cancel(self._poll_job)
            except tk.TclError:
                pass
            self._poll_job = None
        try:
            self.root.destroy()
        except tk.TclError:
            pass


def main() -> int:
    argv = sys.argv[1:]
    if "--hosts-apply" in argv:
        i = argv.index("--hosts-apply")
        if len(argv) >= i + 3:
            return hosts_apply_cli(argv[i + 1], argv[i + 2])
        return 2
    # 上次异常退出可能留下指向已停服务的 PAC，先清掉，别让全系统的流量受影响
    try:
        cleanup_stale_pac()
    except Exception:                          # noqa: BLE001
        pass
    root = tk.Tk()
    try:
        ttk.Style(root).theme_use("vista")
    except Exception:                          # noqa: BLE001
        pass
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())