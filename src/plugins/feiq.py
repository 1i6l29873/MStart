# -*- coding: utf-8 -*-
"""局域网互通（内置小程序）。

功能：
* 读取飞秋安装目录下的联系人、昵称与聊天记录，兼容飞秋 2013 的 IPMsg 协议（UDP/TCP 2425）；
* 发文字、发文件、录语音（WAV）、查看本地聊天记录；
* 改昵称并可同步回飞秋配置，设置本程序头像。

说明：如果飞秋正在运行，2425 端口被它占用，本程序自动进入“兼容模式”：
文字仍可直接发给飞秋；文件/语音改用本机 HTTP 链接发送，飞秋里点开即可下载。
"""
from __future__ import annotations

import base64
import ctypes
import datetime as dt
import io
import json
import os
import queue
import re
import socket
import sqlite3
import struct
import subprocess
import sys
import tempfile
import threading
import time
import tkinter as tk
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

try:
    from PIL import Image, ImageDraw, ImageTk
except Exception:                       # pragma: no cover
    Image = ImageDraw = ImageTk = None

try:                                    # SMB 共享窗口的快速数据源：注册表 + Win32，不起进程
    from smb_reg import list_shares as _reg_list_shares, env as _reg_env
    _HAVE_SMB_REG = True
except Exception:                       # 插件目录可能不在 sys.path，自己补一次
    try:
        _here = str(Path(__file__).resolve().parent)
        if _here not in sys.path:
            sys.path.insert(0, _here)
        from smb_reg import list_shares as _reg_list_shares, env as _reg_env
        _HAVE_SMB_REG = True
    except Exception:                   # 没有这个模块就退回 PowerShell 老路径
        _reg_list_shares = _reg_env = None
        _HAVE_SMB_REG = False

APP_NAME = "局域网互通"


def _config_dir() -> Path:
    """配置目录：优先环境变量，其次主程序 config 目录（跟着程序走，换电脑也正常）。"""
    env = os.environ.get("VSTART_CONFIG", "").strip()
    if env:
        return Path(env)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import app_paths
        return app_paths.config_dir()
    except Exception:
        return Path(__file__).resolve().parent.parent.parent / "config"


CONFIG_DIR = _config_dir()


def _detect_feiq_root() -> Path:
    """飞秋安装目录：环境变量 → 上次记下的 → 常见安装位置。"""
    env = os.environ.get("FEIQ_ROOT", "").strip()
    if env:
        return Path(env)
    try:
        prof = CONFIG_DIR / "feiq_profile.json"
        data = json.loads(prof.read_text(encoding="utf-8"))
        raw = str(data.get("feiq_root") or "").strip()
        if raw and Path(raw).is_dir():
            return Path(raw)
    except Exception:
        pass
    cands = [Path("F:/feiq"), Path("D:/feiq"), Path("E:/feiq"), Path("C:/feiq")]
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("ProgramW6432")):
        if base:
            cands.append(Path(base) / "feiq")
            cands.append(Path(base) / "FeiQ")
    for c in cands:
        try:
            if (c / "FeiQ.exe").is_file() or (c / "feiq").is_dir():
                return c
        except OSError:
            continue
    return Path("F:/feiq")


FEIQ_ROOT = _detect_feiq_root()
FEIQ_DIR = Path(os.environ.get("FEIQ_DIR", str(FEIQ_ROOT / "feiq")))
FEIQ_EXE = FEIQ_ROOT / "FeiQ.exe"
CFG_FILE = FEIQ_DIR / "FeiqCfg.xml"
CONTACT_DB = FEIQ_DIR / "Db" / "info.db"
HISTORY_DB = CONFIG_DIR / "feiq_history.db"
PROFILE_FILE = CONFIG_DIR / "feiq_profile.json"
VOICE_DIR = CONFIG_DIR / "feiq_voice"
RECV_DIR = CONFIG_DIR / "feiq_recv"
HIDDEN_FILE = CONFIG_DIR / "feiq_hidden.json"
BLOCKED_FILE = CONFIG_DIR / "feiq_blocked.json"
OUTBOX_FILE = CONFIG_DIR / "feiq_outbox.json"

IPMSG_PORT = 2425
IPMSG_SENDMSG = 0x00000020
IPMSG_FILEATTACHOPT = 0x00200000
IPMSG_SENDCHECKOPT = 0x00000004
IPMSG_BR_ENTRY = 0x00000001
IPMSG_BR_EXIT = 0x00000002
IPMSG_ANSENTRY = 0x00000003
IPMSG_GETFILEDATA = 0x00000060
IPMSG_RECVMSG = 0x00000021
IPMSG_FILE_REGULAR = 0x00000001
IPMSG_FILE_DIR = 0x00000002
IPMSG_FILE_CLIPBOARD = 0x00000020
# 飞秋私有：图片/自定义表情按 512 字节 UDP 分片直传，命令字 0x2000C0
IPMSG_IMG_UDP = 0x000000C0
# 文字里引用的图片占位符，如 /~#>000ecb16<B~
FACE_TOKEN_RE = re.compile(r"/~#>([0-9a-fA-F]{8})<B~")
# 飞秋自己的接收缓存目录（它把 JPEG 转成 BMP 存这里）
FEIQ_FACE_DIRS = [Path(r"C:\Program Files\feiq\RecvFace"),
                  FEIQ_ROOT / "feiq" / "RecvFace"]

ENC = "gb18030"


# ------------------------------------------------------------------ 工具

def local_ip(peer: str | None = None) -> str:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        if peer:
            s.connect((peer, 1))
        else:
            s.connect(("223.5.5.5", 53))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def human_size(n: float) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return f"{n:.1f} GB"


def read_feiq_name() -> str:
    try:
        txt = CFG_FILE.read_bytes().decode(ENC, "ignore")
        m = re.search(r"<NICKNAMESTR_STR>(.*?)</NICKNAMESTR_STR>", txt, re.S)
        if m and m.group(1).strip():
            return m.group(1).strip()
    except OSError:
        pass
    return "我"


def feiq_own_ip() -> str:
    """从 FeiqCfg.xml 的最近联系人里推断飞秋自己的 IP。"""
    nick = read_feiq_name()
    try:
        txt = CFG_FILE.read_bytes().decode(ENC, "ignore")
        for m in re.finditer(r"<N_\d+>(.*?)</N_\d+>", txt, re.S):
            line = m.group(1).strip()
            mm = re.match(r"(.*?)\(组名:(.*?)\)\(IP:([\d.]+)\)", line)
            if mm and mm.group(1).startswith(nick + "("):
                return mm.group(3)
    except OSError:
        pass
    return ""


def write_feiq_name(name: str) -> None:
    """把昵称写回 FeiqCfg.xml，保留原编码与其余内容。"""
    raw = CFG_FILE.read_bytes()
    txt = raw.decode(ENC, "ignore")
    new = re.sub(r"<NICKNAMESTR_STR>.*?</NICKNAMESTR_STR>",
                 "<NICKNAMESTR_STR>%s</NICKNAMESTR_STR>" % name, txt,
                 count=1, flags=re.S)
    if "<NICKNAMESTR_STR>" not in txt:
        new = txt.replace("</FeiqConfig>",
                          "<NICKNAMESTR_STR>%s</NICKNAMESTR_STR></FeiqConfig>" % name)
    backup = CFG_FILE.with_suffix(".xml.vstart.bak")
    if not backup.exists():
        backup.write_bytes(raw)
    CFG_FILE.write_bytes(new.encode(ENC, "ignore"))


def load_outbox() -> dict:
    """离线待发队列：{ip: [{"name","text","ts"}]}，关机重启也不丢。"""
    try:
        data = json.loads(OUTBOX_FILE.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict = {}
    for ip, items in (data or {}).items():
        if not isinstance(items, list):
            continue
        rows = [r for r in items if isinstance(r, dict) and str(r.get("text") or "").strip()]
        if rows:
            out[str(ip)] = rows
    return out


def save_outbox(data: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        OUTBOX_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                               encoding="utf-8")
    except OSError:
        pass


def load_profile() -> dict:
    try:
        data = json.loads(PROFILE_FILE.read_text(encoding="utf-8"))
    except Exception:
        data = {}
    data.setdefault("name", read_feiq_name())
    data.setdefault("avatar", "")
    return data


def save_profile(data: dict) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    PROFILE_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2),
                            encoding="utf-8")


def load_hidden() -> set[str]:
    """被手动隐藏的联系人 IP，只影响本程序列表，不动飞秋配置。"""
    try:
        data = json.loads(HIDDEN_FILE.read_text(encoding="utf-8"))
        return {str(x).strip() for x in data if str(x).strip()}
    except Exception:
        return set()


def save_hidden(items: set[str]) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        HIDDEN_FILE.write_text(
            json.dumps(sorted(items), ensure_ascii=False, indent=2),
            encoding="utf-8")
    except OSError:
        pass


def load_blocked() -> dict:
    """被彻底删除的联系人：按 IP 和主机名双份记录。

    飞秋同一台机器可能同时挂多个网卡（192.168.0.x / 192.168.1.x），
    也会在重启后换 IP，所以只记 IP 拦不住，必须连名字一起记。
    """
    try:
        data = json.loads(BLOCKED_FILE.read_text(encoding="utf-8"))
        return {"ips": {str(x).strip() for x in data.get("ips") or [] if str(x).strip()},
                "names": {str(x).strip() for x in data.get("names") or [] if str(x).strip()}}
    except Exception:
        return {"ips": set(), "names": set()}


def save_blocked(data: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        BLOCKED_FILE.write_text(
            json.dumps({"ips": sorted(data.get("ips") or []),
                        "names": sorted(data.get("names") or [])},
                       ensure_ascii=False, indent=2),
            encoding="utf-8")
    except OSError:
        pass


def feiq_contacts() -> list[dict]:
    """读取飞秋联系人和 FeiqCfg.xml 里的历史联系人（含 IP）。"""
    out: list[dict] = []
    seen: set[str] = set()
    own_ip = feiq_own_ip()
    if own_ip:
        out.append({"mac": "feiq-local", "name": read_feiq_name(), "user": "",
                    "host": "", "group": "飞秋本机", "ip": own_ip, "face": 0,
                    "online": False})
        seen.add("feiq-local")
    try:
        txt = CFG_FILE.read_bytes().decode(ENC, "ignore")
        for m in re.finditer(r"<N_\d+>(.*?)</N_\d+>", txt, re.S):
            line = m.group(1).strip()
            mm = re.match(r"(.*?)\(组名:(.*?)\)\(IP:([\d.]+)\)\((.*?)\)\((.*?)\)", line)
            if not mm:
                continue
            name, group, ip, user, mac = mm.groups()
            key = mac or ip
            if key in seen:
                continue
            seen.add(key)
            out.append({"mac": mac, "name": name or user or ip, "user": user,
                        "host": "", "group": group, "ip": ip, "face": 0,
                        "online": False})
    except OSError:
        pass
    try:
        c = sqlite3.connect("file:%s?mode=ro" % CONTACT_DB, uri=True)
        for row in c.execute("select mac,nickname,username,hostname,groupname,addr,"
                             "faceimage,ontime from contact"):
            mac, nick, user, host, group, addr, face, ontime = row
            ip = (addr or "").split(":")[0]
            key = mac or ip
            if key in seen or not (nick or user or ip):
                continue
            seen.add(key)
            out.append({"mac": mac or "", "name": nick or user or addr,
                        "user": user or "", "host": host or "",
                        "group": group or "", "ip": ip,
                        "face": face or 0, "online": False})
        c.close()
    except Exception:
        pass
    return out


# ------------------------------------------------------------------ 聊天记录

class History:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.lock = threading.Lock()
        self.db = sqlite3.connect(str(path), check_same_thread=False)
        self.db.execute("""create table if not exists msg(
            id integer primary key autoincrement,
            ts text, peer_ip text, peer_name text, direction text,
            kind text, text text, path text)""")
        self.db.commit()

    def add(self, peer_ip, peer_name, direction, kind, text="", path=""):
        ts = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with self.lock:
            self.db.execute("insert into msg(ts,peer_ip,peer_name,direction,kind,text,path)"
                            " values(?,?,?,?,?,?,?)",
                            (ts, peer_ip, peer_name, direction, kind, text, path))
            self.db.commit()
        return ts

    def history(self, peer_ip: str) -> list[tuple]:
        with self.lock:
            return list(self.db.execute(
                "select ts,direction,kind,text,path from msg where peer_ip=?"
                " order by id", (peer_ip,)))

    def delete_peer(self, peer_ip: str) -> int:
        """删除与某个 IP 的全部聊天记录，返回删除条数。"""
        with self.lock:
            cur = self.db.execute("delete from msg where peer_ip=?", (peer_ip,))
            self.db.commit()
            return cur.rowcount or 0

    def all(self, keyword: str = "") -> list[tuple]:
        with self.lock:
            if keyword:
                q = "%" + keyword + "%"
                return list(self.db.execute(
                    "select ts,peer_name,peer_ip,direction,kind,text,path from msg"
                    " where text like ? or peer_name like ? or peer_ip like ?"
                    " order by id desc", (q, q, q)))
            return list(self.db.execute(
                "select ts,peer_name,peer_ip,direction,kind,text,path from msg"
                " order by id desc"))


# ------------------------------------------------------------------ 文件分享

class _ShareHandler(BaseHTTPRequestHandler):
    def log_message(self, *_a):
        pass

    def do_GET(self):
        token = self.path.rsplit("/", 1)[-1].split("?")[0]
        item = getattr(self.server, "files", {}).get(token)
        if not item:
            self.send_error(404)
            return
        path = Path(item["path"])
        try:
            data = path.read_bytes()
        except OSError:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Content-Disposition",
                         "attachment; filename*=UTF-8''%s" %
                         __import__("urllib.parse", fromlist=["quote"]).quote(path.name))
        self.end_headers()
        self.wfile.write(data)


class FileShare:
    def __init__(self):
        self.httpd = None
        self.files: dict[str, dict] = {}

    def start(self):
        try:
            self.httpd = ThreadingHTTPServer(("0.0.0.0", 0), _ShareHandler)
            self.httpd.files = self.files
            threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        except Exception:
            self.httpd = None

    def add(self, path: Path, peer: str) -> str:
        token = base64.urlsafe_b64encode(os.urandom(9)).decode().strip("=")
        self.files[token] = {"path": str(path)}
        port = self.httpd.server_address[1] if self.httpd else 0
        return "http://%s:%d/f/%s" % (local_ip(peer), port, token)


# ------------------------------------------------------------------ SMB 共享文件夹
#
# 一键把本机的文件夹/文件通过 Windows 网络共享（SMB）发给同局域网的人：
# 选目录 → 建共享（自动放通「文件和打印机共享」防火墙）→ 把 \\主机名\共享名 复制到剪贴板。
# 建共享要管理员权限，这里统一走 UAC 提权，一次授权只做一次动作。

PS_EXE = (Path(os.environ.get("SYSTEMROOT", r"C:\Windows"))
          / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe")
SMB_DB = CONFIG_DIR / "feiq_smb.json"
SMB_SHARE_DESC = "MStart 共享"
_SHARE_BAD = set('\\/:*?"<>|')
# 「文件和打印机共享」规则组的语言无关标识（中英文系统都一样）
_FW_GROUP = "@FirewallAPI.dll,-28502"
# 防火墙配置文件的中文名（规则串里是 Domain/Private/Public）
_PROFILE_CN = {"Domain": "域", "Private": "专用", "Public": "公用"}


def _profile_cn(text: str) -> str:
    items = [p.strip() for p in str(text or "").split(",") if p.strip()]
    return "/".join(_PROFILE_CN.get(p, p) for p in items)


def _ms_text(ms: float) -> str:
    """耗时展示：走缓存时直接说缓存，否则按毫秒/秒显示。"""
    if ms <= 0:
        return "缓存"
    return ("%.2fs" % (ms / 1000.0)) if ms >= 1000 else ("%.0fms" % ms)


def _enc_ps(text: str) -> str:
    return base64.b64encode(text.encode("utf-16-le")).decode()


def _ps_quote(text) -> str:
    return "'" + str(text).replace("'", "''") + "'"


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


class _SHELLEXECUTEINFOW(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("fMask", ctypes.c_ulong),
                ("hwnd", ctypes.c_void_p), ("lpVerb", ctypes.c_wchar_p),
                ("lpFile", ctypes.c_wchar_p), ("lpParameters", ctypes.c_wchar_p),
                ("lpDirectory", ctypes.c_wchar_p), ("nShow", ctypes.c_int),
                ("hInstApp", ctypes.c_void_p), ("lpIDList", ctypes.c_void_p),
                ("lpClass", ctypes.c_wchar_p), ("hkeyClass", ctypes.c_void_p),
                ("dwHotKey", ctypes.c_ulong), ("hIcon", ctypes.c_void_p),
                ("hProcess", ctypes.c_void_p)]


def _run_ps(script: str, admin: bool = False, timeout: int = 120) -> tuple[bool, str]:
    """跑一段 PowerShell，返回 (是否成功, 输出文本)。admin=True 且当前没提权时走 UAC。"""
    if not PS_EXE.exists():
        return False, "找不到 PowerShell：%s" % PS_EXE
    out_file = Path(tempfile.gettempdir()) / (
        "mstart_smb_%d_%d.txt" % (os.getpid(), int(time.time() * 1000)))
    body = "\n".join([
        "$ErrorActionPreference = 'Stop'",
        "$ProgressPreference = 'SilentlyContinue'",
        "try {",
        "  $r = & {",
        script,
        "  }",
        "  $ok = 'OK'",
        "} catch {",
        "  $r = $_.Exception.Message",
        "  $ok = 'ERR'",
        "}",
        "$txt = ($r | Out-String).Trim()",
        "Set-Content -LiteralPath %s -Value ($ok + \"`n\" + $txt) -Encoding UTF8" % _ps_quote(out_file),
    ])
    param = ("-NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand "
             + _enc_ps(body))
    elevated = bool(admin and not _is_admin())
    try:
        if elevated:
            sei = _SHELLEXECUTEINFOW()
            sei.cbSize = ctypes.sizeof(sei)
            sei.fMask = 0x40                 # SEE_MASK_NOCLOSEPROCESS
            sei.lpVerb = "runas"
            sei.lpFile = str(PS_EXE)
            sei.lpParameters = param
            sei.nShow = 0                    # 提权的 PowerShell 窗口别闪出来
            if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
                err = ctypes.windll.kernel32.GetLastError()
                if err == 1223:
                    return False, "已取消管理员授权（UAC），这次操作没有执行"
                return False, "无法以管理员身份运行（错误 %d）" % err
            ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, int(timeout * 1000))
            ctypes.windll.kernel32.CloseHandle(sei.hProcess)
        else:
            subprocess.run([str(PS_EXE), "-NoProfile", "-NonInteractive",
                            "-ExecutionPolicy", "Bypass", "-EncodedCommand", _enc_ps(body)],
                           capture_output=True, timeout=timeout,
                           creationflags=0x08000000)
    except Exception as exc:                  # noqa: BLE001
        return False, "调用 PowerShell 失败：%s" % exc
    text = ""
    for _ in range(60):
        try:
            if out_file.exists():
                text = out_file.read_text(encoding="utf-8-sig", errors="replace")
                if text.strip():
                    break
        except OSError:
            pass
        time.sleep(0.1)
    try:
        out_file.unlink()
    except OSError:
        pass
    lines = text.replace("\r", "").split("\n")
    flag = lines[0].strip() if lines else ""
    rest = "\n".join(lines[1:]).strip()
    if flag == "OK":
        return True, rest
    if flag == "ERR":
        return False, rest or "未知错误"
    return False, rest or "PowerShell 没有返回结果（可能被系统策略拦截）"


def _ps_smb_env() -> dict:
    """老路径（PowerShell）：本机共享环境。仅在注册表/Win32 直读失败时兜底。"""
    ok, out = _run_ps(
        "$svc = Get-Service LanmanServer -ErrorAction SilentlyContinue\n"
        "$fw = @(Get-NetFirewallRule -Group " + _ps_quote(_FW_GROUP) +
        " -ErrorAction SilentlyContinue | Where-Object { $_.Enabled -eq 'True' }).Count\n"
        "\"svc=\" + $(if ($svc) { $svc.Status.ToString() } else { '缺失' }) + \";fw=\" + $fw")
    env = {"svc": "未知", "fw": 0, "admin": _is_admin(), "src": "ps"}
    if ok:
        m = re.search(r"svc=(\S+);fw=(\d+)", out)
        if m:
            env["svc"] = m.group(1)
            env["fw"] = int(m.group(2))
    return env


def _ps_list_smb_shares() -> tuple[bool, list[dict]]:
    """老路径（PowerShell）：列出本机的普通共享（不含 C$、IPC$ 这类管理共享）。"""
    ok, out = _run_ps(
        "Get-SmbShare | Where-Object { -not $_.Special } | ForEach-Object {\n"
        "  $a = (Get-SmbShareAccess -Name $_.Name -ErrorAction SilentlyContinue |\n"
        "        ForEach-Object { $_.AccessControlType.ToString() + ':' + "
        "$_.AccessRight.ToString() }) -join ','\n"
        "  $_.Name + \"`t\" + $_.Path + \"`t\" + $_.Description + \"`t\" + $a\n"
        "}")
    rows = []
    if not ok:
        return False, rows
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) < 2 or not parts[0].strip():
            continue
        access = parts[3] if len(parts) > 3 else ""
        rows.append({"name": parts[0].strip(),
                     "path": parts[1].strip(),
                     "desc": parts[2].strip() if len(parts) > 2 else "",
                     "access": access,
                     "writable": ("Allow:Full" in access) or ("Allow:Change" in access)})
    return True, rows


# 共享信息的短时缓存：窗口反复刷新时不必每次都重读
SMB_CACHE = {"ts": 0.0, "rows": None, "env": None}
SMB_CACHE_TTL = 10.0


def smb_env() -> dict:
    """本机共享环境：服务状态、防火墙是否放通、是否已提权。

    优先用注册表 + Win32 直读（本机实测 0.2~8ms），读不到才回退 PowerShell。
    """
    if _HAVE_SMB_REG:
        try:
            env = _reg_env()
            env["admin"] = _is_admin()
            if env.get("svc") not in (None, "未知") or env.get("fw_known"):
                return env
        except Exception:                     # noqa: BLE001
            pass
    return _ps_smb_env()


def list_smb_shares() -> tuple[bool, list[dict]]:
    """列出本机的普通共享（不含管理共享），附带 Everyone 的权限。"""
    if _HAVE_SMB_REG:
        try:
            rows = _reg_list_shares()
            if rows is not None:
                return True, rows
        except Exception:                     # noqa: BLE001
            pass
    return _ps_list_smb_shares()


def smb_snapshot(force: bool = False) -> tuple[bool, list[dict], dict, float]:
    """一次取齐列表 + 环境，返回 (成功, 行, 环境, 耗时ms)。10 秒内复用缓存。"""
    c = SMB_CACHE
    if not force and c["rows"] is not None and (time.time() - c["ts"]) < SMB_CACHE_TTL:
        return True, [dict(r) for r in c["rows"]], dict(c["env"] or {}), 0.0
    t0 = time.perf_counter()
    ok, rows = list_smb_shares()
    env = smb_env()
    ms = (time.perf_counter() - t0) * 1000
    if ok:
        c.update(ts=time.time(), rows=[dict(r) for r in rows], env=dict(env))
    return ok, rows, env, ms


def create_smb_share(name: str, path: str, writable: bool = False) -> tuple[bool, str]:
    """建共享；顺手把「文件和打印机共享」防火墙规则放通，否则对方连不上。"""
    access = "FullAccess" if writable else "ReadAccess"
    return _run_ps(
        "$p = " + _ps_quote(path) + "\n"
        "if (-not (Test-Path -LiteralPath $p)) { throw ('路径不存在：' + $p) }\n"
        "if (Get-SmbShare -Name " + _ps_quote(name) + " -ErrorAction SilentlyContinue) "
        "{ throw ('已经有同名共享：' + " + _ps_quote(name) + ") }\n"
        "Get-NetFirewallRule -Group " + _ps_quote(_FW_GROUP) +
        " -ErrorAction SilentlyContinue | Where-Object { -not $_.Enabled } | "
        "Enable-NetFirewallRule -ErrorAction SilentlyContinue\n"
        "# 光放行共享不够：文件夹的 NTFS 权限也得给 Everyone 读，否则对方报「无权限访问」\n"
        "$o = & icacls $p /grant '*S-1-1-0:(OI)(CI)(RX)' /Q 2>&1\n"
        "if ($LASTEXITCODE -ne 0) { throw ('icacls 失败：' + ($o -join ' ')) }\n"
        "New-SmbShare -Name " + _ps_quote(name) + " -Path $p -" + access +
        " 'Everyone' -Description " + _ps_quote(SMB_SHARE_DESC) + " | Out-Null\n"
        "'已创建共享 ' + " + _ps_quote(name), admin=True, timeout=120)


def remove_smb_share(name: str) -> tuple[bool, str]:
    return _run_ps(
        "if (-not (Get-SmbShare -Name " + _ps_quote(name) +
        " -ErrorAction SilentlyContinue)) { throw ('共享不存在：' + " + _ps_quote(name) + ") }\n"
        "Remove-SmbShare -Name " + _ps_quote(name) + " -Force | Out-Null\n"
        "'已取消共享 ' + " + _ps_quote(name), admin=True)


def ntfs_grant_read(path: str) -> tuple[bool, str]:
    """给共享目录补 NTFS 读取权限（Everyone）。SMB 放行了但文件系统没放行，
    对方就会报「无权限访问」——这是最常见的坑。"""
    return _run_ps(
        "$p = " + _ps_quote(path) + "\n"
        "if (-not (Test-Path -LiteralPath $p)) { throw ('路径不存在：' + $p) }\n"
        "$out = & icacls $p /grant '*S-1-1-0:(OI)(CI)(RX)' /Q 2>&1\n"
        "if ($LASTEXITCODE -ne 0) { throw ('icacls 失败：' + ($out -join ' ')) }\n"
        "'已给 Everyone 读取权限：' + $p", admin=True)


def enable_guest_access() -> tuple[bool, str]:
    """开启免密（来宾）访问：允许不安全的来宾登录、放开 Guest、关掉密码保护。"""
    return _run_ps(
        "$k = 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\LanmanServer\\Parameters'\n"
        "New-ItemProperty -Path $k -Name AllowInsecureGuestAuth -Value 1 "
        "-PropertyType DWord -Force | Out-Null\n"
        "Set-ItemProperty -Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Lsa' "
        "-Name everyoneincludesanonymous -Value 1\n"
        "# Guest 是空密码，系统默认禁止空密码走网络登录，这一项不放开就永远连不上\n"
        "Set-ItemProperty -Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Lsa' "
        "-Name LimitBlankPasswordUse -Value 0\n"
        "$g = Get-LocalUser -Name Guest -ErrorAction SilentlyContinue\n"
        "if (-not $g) { throw '本机没有 Guest（来宾）账号，没法免密共享' }\n"
        "if (-not $g.Enabled) { Enable-LocalUser -Name Guest }\n"
        "$inf = Join-Path $env:TEMP 'mstart_ur.inf'\n"
        "secedit /export /areas USER_RIGHTS /cfg $inf | Out-Null\n"
        "$line = (Select-String -Path $inf -Pattern '^SeDenyNetworkLogonRight' "
        "-ErrorAction SilentlyContinue).Line\n"
        "Remove-Item $inf -Force -ErrorAction SilentlyContinue\n"
        "if ($line -and ($line -match '(^|,)Guest(,|\\*)')) "
        "{ throw '来宾账号被「拒绝从网络访问这台计算机」挡住了，要在 secpol.msc 里移除 Guest' }\n"
        "Restart-Service LanmanServer -Force\n"
        "'已开启免密（来宾）访问，共享服务已重启'", admin=True, timeout=120)


def disable_guest_access() -> tuple[bool, str]:
    """关掉免密访问，恢复正常（要账号密码才能连）。"""
    return _run_ps(
        "$k = 'HKLM:\\SYSTEM\\CurrentControlSet\\Services\\LanmanServer\\Parameters'\n"
        "New-ItemProperty -Path $k -Name AllowInsecureGuestAuth -Value 0 "
        "-PropertyType DWord -Force | Out-Null\n"
        "Set-ItemProperty -Path 'HKLM:\\SYSTEM\\CurrentControlSet\\Control\\Lsa' "
        "-Name everyoneincludesanonymous -Value 0\n"
        "Restart-Service LanmanServer -Force\n"
        "'已关闭免密访问，连接共享需要本机的账号和密码'", admin=True, timeout=120)


def create_share_account(name: str, pwd: str) -> tuple[bool, str]:
    """建一个专门给局域网用的本地账号（放进 Users 组，密码不过期）。

    这里不用 ConvertTo-SecureString/New-LocalUser：非交互 PowerShell 里
    Microsoft.PowerShell.Security 模块偶尔加载不了，net user 更稳。
    """
    return _run_ps(
        "$n = " + _ps_quote(name) + "\n"
        "$p = " + _ps_quote(pwd) + "\n"
        "$u = Get-LocalUser -Name $n -ErrorAction SilentlyContinue\n"
        "if ($u) { $o = net user $n $p 2>&1 } else { $o = net user $n $p /add 2>&1 }\n"
        "if ($LASTEXITCODE -ne 0) { throw ('net user 失败：' + ($o -join ' ')) }\n"
        "# 新建的账号本来就在 Users 组里，已在组内会报 1378，属正常，忽略\n"
        "$EAP0 = $ErrorActionPreference; $ErrorActionPreference = 'SilentlyContinue'\n"
        "$null = net localgroup Users $n /add 2>&1 | Out-String\n"
        "$ErrorActionPreference = $EAP0\n"
        "try {\n"
        "  $acc = Get-CimInstance Win32_UserAccount -Filter \"Name='$n' and LocalAccount=True\"\n"
        "  if ($acc -and $acc.PasswordExpires) { $acc | Set-CimInstance -Property @{PasswordExpires=$false} }\n"
        "} catch { }\n"
        "'账号已就绪：' + $n", admin=True, timeout=120)


def peer_guest_reg_text() -> str:
    """给对方电脑用的一键开关：Windows 默认也禁止访问免密共享，需要这行注册表。"""
    return ("Windows Registry Editor Version 5.00\r\n\r\n"
            "[HKEY_LOCAL_MACHINE\\SYSTEM\\CurrentControlSet\\Services\\"
            "LanmanWorkstation\\Parameters]\r\n"
            "\"AllowInsecureGuestAuth\"=dword:00000001\r\n")


def load_smb_db() -> dict:
    try:
        data = json.loads(SMB_DB.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("shares"), list):
            return data
    except Exception:
        pass
    return {"shares": []}


def save_smb_db(data: dict) -> None:
    try:
        SMB_DB.parent.mkdir(parents=True, exist_ok=True)
        SMB_DB.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


def smb_share_name(base: str, taken) -> str:
    """把文件夹名整理成合法共享名，重名时追加 -2、-3。"""
    s = "".join(ch for ch in str(base or "") if ch not in _SHARE_BAD).strip().strip(".")
    s = re.sub(r"\s+", " ", s)[:60] or "MStartShare"
    low = {str(t).lower() for t in taken}
    name, i = s, 2
    while name.lower() in low:
        name = "%s-%d" % (s, i)
        i += 1
    return name


def unc_path(share: str, leaf: str = "") -> str:
    host = os.environ.get("COMPUTERNAME") or socket.gethostname()
    p = "\\\\%s\\%s" % (host, share)
    if leaf:
        p += "\\" + leaf
    return p


class SmbShareDialog(tk.Toplevel):
    """SMB 共享文件夹：添加目录/文件一键共享，列已有共享，复制网络路径。"""

    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("SMB 共享文件夹 - %s" % APP_NAME)
        self.transient(app.root)
        self.resizable(True, True)
        self.geometry("760x460")
        self.minsize(640, 380)
        self.rows: list[dict] = []
        self._build()
        self.refresh()

    # ---------- 界面
    def _build(self):
        head = tk.Frame(self)
        head.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(head, text="SMB 共享文件夹", anchor="w",
                 font=("Microsoft YaHei UI", 12, "bold"), fg="#004080").pack(side="left")
        self.lbl_env = tk.Label(head, text="正在检查共享环境…", anchor="e",
                                font=("Microsoft YaHei UI", 8), fg="#606060")
        self.lbl_env.pack(side="right")

        tk.Label(self, anchor="w", justify="left", fg="#404040",
                 font=("Microsoft YaHei UI", 8),
                 text=("同一局域网的人直接在资源管理器地址栏粘贴下面的网络路径就能打开；"
                       "第一次连接可能要输入本机的用户名和密码。\n"
                       "要共享单个文件时，SMB 只能共享它所在的文件夹，路径会直接指向那个文件。")
                 ).pack(fill="x", padx=10, pady=(0, 6))

        # 状态条先占住底部，否则窗口一缩就被列表挤出可视区
        self.status = tk.Label(self, anchor="w", fg="#404040",
                               font=("Microsoft YaHei UI", 8), bd=1, relief="sunken")
        self.status.pack(fill="x", side="bottom")

        box = tk.Frame(self, bd=1, relief="groove")
        box.pack(fill="both", expand=True, padx=10)
        self.tree = ttk.Treeview(box, columns=("name", "path", "mode", "unc"),
                                 show="headings", selectmode="browse")
        for cid, text, width in (("name", "共享名", 130), ("path", "本机路径", 260),
                                 ("mode", "权限", 70), ("unc", "网络路径", 250)):
            self.tree.heading(cid, text=text)
            self.tree.column(cid, width=width, anchor="w")
        sb = tk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-1>", lambda _e: self.open_share())

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=10, pady=8)
        for text, cmd in (("添加文件夹…", self.add_folder), ("添加文件…", self.add_file),
                          ("取消共享", self.remove_selected), ("复制网络路径", self.copy_unc),
                          ("打开共享目录", self.open_share), ("刷新", self.refresh)):
            tk.Button(bar, text=text, font=("Microsoft YaHei UI", 9),
                      command=cmd).pack(side="left", padx=3)
        self.writable = tk.BooleanVar(value=False)
        tk.Checkbutton(bar, text="允许对方修改", variable=self.writable,
                       font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(8, 0))

        # 对方报「无权限访问」时的三把钥匙
        bar2 = tk.Frame(self)
        bar2.pack(fill="x", padx=10, pady=(0, 6))
        tk.Label(bar2, text="对方报「无权限访问」：", fg="#b00000",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        for text, cmd in (("先修文件权限", self.fix_perms),
                          ("开启免密访问", self.guest_on),
                          ("关闭免密", self.guest_off),
                          ("建访问账号…", self.make_account),
                          ("给对方免密开关(.reg)", self.save_peer_reg)):
            tk.Button(bar2, text=text, font=("Microsoft YaHei UI", 9),
                      command=cmd).pack(side="left", padx=3)

    def _say(self, text: str):
        self.status.configure(text=text)

    def _taken(self) -> set[str]:
        return {r["name"] for r in self.rows}

    # ---------- 数据
    def refresh(self, force: bool = False, sync: bool = False):
        """刷新列表与环境。

        数据源是注册表直读（实测 <10ms），放在后台线程里跑，界面不会假死；
        刚改过系统状态（建/删共享、开关免密）时传 force=True 立即重读、sync=True 等结果。
        """
        self._say("正在读取共享信息…")
        if sync:
            try:
                data = smb_snapshot(force=force)
            except Exception:                 # noqa: BLE001
                data = (False, [], {}, 0.0)
            self._apply(*data)
            return

        self._pending = ()                    # 空元组表示“还在算”，避免和 None 混淆
        self._pending_t = time.perf_counter()

        def work():
            try:
                self._pending = smb_snapshot(force=force)
            except Exception:                 # noqa: BLE001
                self._pending = (False, [], {}, 0.0)

        threading.Thread(target=work, daemon=True, name="smb-refresh").start()
        self._poll()

    def _poll(self):
        """主线程轮询后台结果（Tk 的 after 不能在子线程里调用）。"""
        data = getattr(self, "_pending", ())
        if data:
            self._pending = ()
            self._apply(*data)
            return
        try:
            self.after(40, self._poll)
        except Exception:                     # 窗口已关
            pass

    def _apply(self, ok: bool, rows: list[dict], env: dict, elapsed: float):
        db = load_smb_db()
        mine = {str(s.get("name")): s for s in db.get("shares") or []}
        if not ok:
            self._say("读取共享列表失败：系统可能限制了共享信息的读取。")
            rows = []
        # 以系统里真实存在的为准，顺手清掉已经被别人删掉的记录
        alive = [{"name": r["name"], "path": r["path"],
                  "writable": bool(r.get("writable")),
                  "access": r.get("access", ""),
                  "unc": unc_path(r["name"])} for r in rows]
        if ok and set(mine) - {r["name"] for r in rows}:
            db["shares"] = [s for s in db.get("shares") or [] if str(s.get("name")) in
                            {r["name"] for r in rows}]
            save_smb_db(db)
        self.rows = alive
        self._render_rows(alive)
        self._render_env(env)
        if alive:
            self._say("共 %d 条共享 · 读取 %s · 双击一行直接打开 · 选中后可复制路径或取消共享"
                      % (len(alive), _ms_text(elapsed)))
        else:
            self._say("还没有共享。点「添加文件夹…」选一个目录即可一键共享。")

    def _render_rows(self, rows):
        """只改动有变化的行，避免整表重建带来的闪烁和选中丢失。"""
        want = {r["name"]: r for r in rows}
        for iid in list(self.tree.get_children()):
            if self.tree.item(iid, "values")[0] not in want:
                self.tree.delete(iid)
        index = {self.tree.item(iid, "values")[0]: iid
                 for iid in self.tree.get_children()}
        for pos, r in enumerate(rows):
            if r["writable"]:
                mode = "可修改"
            else:
                mode = "只读" if r.get("access") else "—"      # 没有 Everyone 条目时不要谎报只读
            vals = (r["name"], r["path"], mode, r["unc"])
            iid = index.get(r["name"])
            if iid is None:
                self.tree.insert("", pos, values=vals)
                continue
            if tuple(str(v) for v in self.tree.item(iid, "values")) != tuple(vals):
                self.tree.item(iid, values=vals)
            self.tree.move(iid, "", pos)

    def _render_env(self, env: dict):
        svc = env.get("svc") or "未知"
        fw = int(env.get("fw") or 0)
        profiles = env.get("fw_profiles") or ""
        if env.get("fw_known") is False:
            fw_txt = "未知"
        elif fw:
            fw_txt = "已放通" + ("（%s）" % _profile_cn(profiles) if profiles else "")
        else:
            fw_txt = "未放通（建共享时会自动放通）"
        guest = env.get("allow_insecure")
        guest_txt = " · 免密已开" if guest == 1 else (" · 免密关" if guest == 0 else "")
        self.lbl_env.configure(
            text="本机 %s · %s · 共享服务 %s · 防火墙 %s%s · %s" % (
                os.environ.get("COMPUTERNAME") or socket.gethostname(),
                local_ip(), svc, fw_txt, guest_txt,
                "已提权" if env.get("admin") else "普通权限（建共享会弹 UAC）"))

    def _record(self, name: str, path: str, writable: bool):
        db = load_smb_db()
        db.setdefault("shares", [])
        db["shares"] = [s for s in db["shares"] if str(s.get("name")) != name]
        db["shares"].append({"name": name, "path": path, "writable": bool(writable),
                             "ts": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        save_smb_db(db)

    def _forget(self, name: str):
        db = load_smb_db()
        db["shares"] = [s for s in db.get("shares") or [] if str(s.get("name")) != name]
        save_smb_db(db)

    # ---------- 动作
    def add_folder(self):
        path = filedialog.askdirectory(parent=self, title="选择要共享的文件夹",
                                       mustexist=True)
        if not path:
            return
        p = Path(path)
        if p.parent == p:
            messagebox.showwarning(APP_NAME, "整个磁盘根目录不适合共享，请选一个具体文件夹。",
                                   parent=self)
            return
        self._share(p, leaf="")

    def add_file(self):
        path = filedialog.askopenfilename(parent=self, title="选择要共享的文件")
        if not path:
            return
        f = Path(path)
        if not f.exists():
            return
        if not messagebox.askyesno(
                APP_NAME,
                "SMB 只能共享文件夹。\n\n点「是」会把该文件所在的目录「%s」共享出去，"
                "网络路径直接指到这个文件；同目录下的其他文件对方也能看到。\n\n继续吗？"
                % f.parent.name,
                parent=self):
            return
        self._share(f.parent, leaf=f.name)

    def _share(self, folder: Path, leaf: str):
        if not folder.is_dir():
            messagebox.showwarning(APP_NAME, "只能共享文件夹：%s" % folder, parent=self)
            return
        name = smb_share_name(folder.name, self._taken())
        self._say("正在创建共享（可能会弹管理员授权）…")
        self.update_idletasks()
        ok, msg = create_smb_share(name, str(folder), self.writable.get())
        if not ok:
            self._say("创建共享失败：%s" % msg)
            messagebox.showerror(APP_NAME, "创建共享失败：\n%s" % msg, parent=self)
            return
        self._record(name, str(folder), self.writable.get())
        link = unc_path(name, leaf)
        self.refresh(force=True, sync=True)
        self._copy(link)
        for iid in self.tree.get_children():
            if self.tree.item(iid, "values")[0] == name:
                self.tree.selection_set(iid)
                self.tree.see(iid)
        self._say("已共享：%s（网络路径已复制到剪贴板）" % link)

    def remove_selected(self):
        sel = self.tree.selection()
        if not sel:
            self._say("先在列表里选一条共享。")
            return
        name = self.tree.item(sel[0], "values")[0]
        if not messagebox.askyesno(APP_NAME, "取消共享「%s」？\n本机文件不会被删除，"
                                             "只是别人不能再通过网络访问。" % name, parent=self):
            return
        self._say("正在取消共享…")
        self.update_idletasks()
        ok, msg = remove_smb_share(name)
        if not ok:
            self._say("取消失败：%s" % msg)
            messagebox.showerror(APP_NAME, "取消共享失败：\n%s" % msg, parent=self)
            return
        self._forget(name)
        self.refresh(force=True, sync=True)
        self._say("已取消共享：%s" % name)

    def copy_unc(self):
        sel = self.tree.selection()
        if not sel:
            self._say("先在列表里选一条共享。")
            return
        vals = self.tree.item(sel[0], "values")
        self._copy(vals[3])
        self._say("已复制：%s" % vals[3])

    def open_share(self):
        sel = self.tree.selection()
        if not sel:
            return
        vals = self.tree.item(sel[0], "values")
        try:
            os.startfile(vals[3])
        except Exception as exc:              # noqa: BLE001
            self._say("打不开：%s" % exc)

    def _copy(self, text: str):
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
        except Exception:
            pass

    # ---------- 对方「无权限访问」的三种修法
    def _selected(self):
        sel = self.tree.selection()
        if not sel:
            return None
        return self.tree.item(sel[0], "values")

    def fix_perms(self):
        """SMB 给了 Everyone 读，但文件夹的 NTFS 权限没给，对方一样进不去。"""
        vals = self._selected()
        if not vals:
            self._say("先在列表里选中一条共享，再点「先修文件权限」。")
            return
        path = vals[1]
        if not messagebox.askyesno(
                APP_NAME,
                "给「%s」加上 Everyone 的读取权限？\n\n"
                "只加读取（RX），不改其他权限；加完这台机器上任何本地账号\n"
                "都能读到这个目录。" % path, parent=self):
            return
        self._say("正在修复 NTFS 权限…")
        self.update_idletasks()
        ok, msg = ntfs_grant_read(path)
        self._say(("权限已修复：" if ok else "修复失败：") + msg)

    def guest_on(self):
        """开启免密（来宾）访问：对方不用输账号密码就能进。"""
        if not messagebox.askyesno(
                APP_NAME,
                "开启免密访问会做三件事：\n"
                "1) 允许不安全的来宾登录（AllowInsecureGuestAuth=1）\n"
                "2) 启用 Guest 账号、关闭密码保护共享\n"
                "3) 重启「Server」共享服务（正在传的文件会断一下）\n\n"
                "风险：同一局域网内任何人都能读取你的共享目录。\n"
                "只在自家或可信网络里开。继续吗？", parent=self):
            return
        self._say("正在开启免密访问…")
        self.update_idletasks()
        ok, msg = enable_guest_access()
        if ok:
            # 免密进来的是 Guest，文件夹的 NTFS 权限也得给 Everyone 才读得到
            vals = self._selected()
            if vals:
                ntfs_grant_read(vals[1])
            self._say("已开启免密访问。对方地址：%s（若仍打不开，让对方双击运行「免密开关.reg」）"
                      % (vals[3] if vals else unc_path("")))
            messagebox.showinfo(
                APP_NAME,
                "已开启免密访问。\n\n如果对方是 Windows 10/11，它默认也禁止访问免密共享，"
                "需要它运行一次「给对方免密开关(.reg)」再重启，或者直接给对方本机账号密码。",
                parent=self)
        else:
            self._say("开启失败：" + msg)
            messagebox.showerror(APP_NAME, "开启免密访问失败：\n%s" % msg, parent=self)
        self.refresh(force=True, sync=True)

    def guest_off(self):
        """关掉免密访问，恢复成必须输入账号密码。"""
        if not messagebox.askyesno(
                APP_NAME,
                "关闭免密访问？\n\n之后访问共享必须输入本机的账号和密码，"
                "已经给 Everyone 的文件夹读取权限不会自动收回。", parent=self):
            return
        self._say("正在关闭免密访问…")
        self.update_idletasks()
        ok, msg = disable_guest_access()
        self._say(("已关闭：" if ok else "关闭失败：") + msg)
        self.refresh(force=True, sync=True)

    def make_account(self):
        """建一个专用访问账号，比免密安全，适合长期用。"""
        name = simpledialog.askstring("建访问账号", "账号名：", initialvalue="mshare",
                                      parent=self)
        if not name:
            return
        pwd = simpledialog.askstring("建访问账号",
                                     "密码（至少 8 位，字母+数字）：",
                                     initialvalue="Share" + str(int(time.time()) % 100000),
                                     parent=self)
        if not pwd:
            return
        self._say("正在创建账号…")
        self.update_idletasks()
        ok, msg = create_share_account(name.strip(), pwd)
        if not ok:
            self._say("创建账号失败：" + msg)
            messagebox.showerror(APP_NAME, "创建账号失败：\n%s" % msg, parent=self)
            return
        vals = self._selected()
        if vals:
            ntfs_grant_read(vals[1])
        cred = "%s / %s" % (name.strip(), pwd)
        self._copy(cred)
        self._say("账号已建好并复制：%s　对方连接时输入这组账号密码即可" % cred)
        messagebox.showinfo(
            APP_NAME,
            "账号：%s\n密码：%s\n\n已复制到剪贴板。对方连 %s 时输入这组凭据即可。\n"
            "（账号已自动加了该共享目录的读取权限）"
            % (name.strip(), pwd, vals[3] if vals else unc_path("")), parent=self)

    def save_peer_reg(self):
        """生成一个 .reg，拿到对方电脑上双击就能允许访问免密共享。"""
        path = filedialog.asksaveasfilename(
            parent=self, title="保存给对方用的免密开关",
            defaultextension=".reg", initialfile="允许访问免密共享.reg",
            filetypes=[("注册表文件", "*.reg")])
        if not path:
            return
        try:
            Path(path).write_text(peer_guest_reg_text(), encoding="utf-8")
        except Exception as exc:              # noqa: BLE001
            self._say("保存失败：%s" % exc)
            return
        self._say("已保存：%s（对方双击导入后重启一次即可）" % path)



# ------------------------------------------------------------------ 语音录制

class Recorder:
    def __init__(self):
        self.alias = "vstartfeiqrec"
        self.active = False
        self.started = 0.0

    def _mci(self, cmd: str) -> int:
        return ctypes.windll.winmm.mciSendStringW(cmd, None, 0, None)

    def start(self) -> bool:
        try:
            self._mci("close " + self.alias)
        except Exception:
            pass
        if self._mci("open new type waveaudio alias " + self.alias) != 0:
            return False
        self._mci("record " + self.alias)
        self.active = True
        self.started = time.time()
        return True

    def stop(self, path: Path) -> bool:
        if not self.active:
            return False
        path.parent.mkdir(parents=True, exist_ok=True)
        self._mci("stop " + self.alias)
        rc = self._mci('save %s "%s"' % (self.alias, str(path)))
        self._mci("close " + self.alias)
        self.active = False
        return rc == 0 and path.exists()


# ------------------------------------------------------------------ IPMsg 协议

class IPMsgClient:
    def __init__(self, name: str, on_text, on_contact, on_file, on_status,
                 on_image=None):
        self.name = name
        # 飞秋会用“主机名”判断是不是自己发的包；与飞秋同机时必须换一个主机名，
        # 否则消息会被静默丢弃（实测）。
        self.host = socket.gethostname() + "-MStart"
        self.on_text = on_text
        self.on_contact = on_contact
        self.on_file = on_file
        self.on_status = on_status
        self.on_image = on_image or (lambda *_a: None)
        self.images_in: dict[str, dict] = {}
        self.done_images: dict[str, float] = {}
        self._img_lock = threading.Lock()
        self.sock: socket.socket | None = None
        self.tcp: socket.socket | None = None
        self.mode = "compat"
        self.port = 0
        self.seq = int(time.time()) & 0x7FFFFFFF
        self.running = False
        self.files: dict[str, Path] = {}
        self.share = FileShare()
        self._lock = threading.Lock()
        # 最近一次收到该 IP 任何包的时间：用来判断“在线/离线”（离线消息靠它）
        self.online: dict[str, float] = {}

    # ---------- 生命周期
    def start(self):
        self.share.start()
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        # 图片是按 512 字节连续分片推过来的，缓冲区太小会直接丢片
        for opt in (socket.SO_RCVBUF, getattr(socket, "SO_RCVBUFFORCE", None)):
            if opt is None:
                continue
            try:
                s.setsockopt(socket.SOL_SOCKET, opt, 8 * 1024 * 1024)
            except OSError:
                pass
        try:
            s.bind(("0.0.0.0", IPMSG_PORT))
            self.mode = "full"
        except OSError:
            s.bind(("0.0.0.0", 0))
            self.mode = "compat"
        self.port = s.getsockname()[1]
        self.sock = s
        self.running = True
        threading.Thread(target=self._recv_loop, daemon=True).start()
        if self.mode == "full":
            self._start_tcp()
        self.announce()
        self.on_status(self.mode, self.port)

    def stop(self):
        self.running = False
        if self.mode == "full":
            try:
                self._send_to("255.255.255.255", IPMSG_BR_EXIT, self.name)
            except Exception:
                pass
        for s in (self.sock, self.tcp):
            try:
                s and s.close()
            except Exception:
                pass
        try:
            self.share.httpd and self.share.httpd.shutdown()
        except Exception:
            pass

    def _start_tcp(self):
        try:
            t = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            t.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            t.bind(("0.0.0.0", IPMSG_PORT))
            t.listen(8)
            self.tcp = t
            threading.Thread(target=self._tcp_loop, daemon=True).start()
        except OSError:
            self.tcp = None

    # ---------- 发包
    def _next_seq(self) -> int:
        with self._lock:
            self.seq = (self.seq + 1) & 0x7FFFFFFF
            return self.seq

    def _packet(self, cmd: int, content: str = "") -> bytes:
        head = "1:%d:%s:%s:%d:" % (self._next_seq(), self.name, self.host, cmd)
        return (head + content).encode(ENC, "replace")

    def _send_to(self, ip: str, cmd: int, content: str = ""):
        if not self.sock:
            return
        try:
            self.sock.sendto(self._packet(cmd, content), (ip, IPMSG_PORT))
        except OSError:
            pass

    def announce(self):
        pkt = self._packet(IPMSG_BR_ENTRY, self.name)
        for addr in ("255.255.255.255", "192.168.255.255"):
            try:
                self.sock.sendto(pkt, (addr, IPMSG_PORT))
            except OSError:
                pass
        # 直接通知联系人库里的人，跨网段也能看到
        for c in feiq_contacts():
            if c["ip"]:
                self._send_to(c["ip"], IPMSG_BR_ENTRY, self.name)

    def send_text(self, ip: str, text: str):
        # 飞秋实测只认 0x20；带 SENDCHECK(0x4) 的包不会弹聊天窗。
        self._send_to(ip, IPMSG_SENDMSG, text)

    # ---------- 在线判断（离线消息的基础）
    def is_online(self, ip: str, fresh: float = 90.0) -> bool:
        """最近 fresh 秒内收到过它的包，就算在线。"""
        if not ip:
            return False
        return (time.time() - self.online.get(ip, 0.0)) < fresh

    def probe(self, ip: str, timeout: float = 0.9) -> bool:
        """主动问一声：发 BR_ENTRY，在线的一方（飞秋或本插件）会回 ANSENTRY。"""
        if not ip or not self.sock:
            return False
        before = self.online.get(ip, 0.0)
        self._send_to(ip, IPMSG_BR_ENTRY, self.name)
        end = time.time() + timeout
        while time.time() < end:
            if self.online.get(ip, 0.0) > before:
                return True
            time.sleep(0.04)
        return False

    def send_file(self, ip: str, path: Path) -> str:
        """优先原生 IPMsg 文件传输；端口被飞秋占用时返回 HTTP 链接。"""
        path = Path(path)
        # 没有 TCP 监听就没法把文件数据交给对方，这时必须退化成下载链接：
        # 否则对方只会收到一条“文件消息”提示，点接收永远失败。
        if self.mode == "full" and self.tcp is not None:
            fid = str(int(time.time() * 1000) % 100000000)
            self.files[fid] = path
            mtime = int(path.stat().st_mtime)
            content = "文件：%s\0%s:%s:%x:%x:1:\a\0" % (
                path.name, fid, path.name, path.stat().st_size, mtime)
            self._send_to(ip, IPMSG_SENDMSG | IPMSG_FILEATTACHOPT,
                          content)
            return "IPMsg"
        return self.share.add(path, ip)

    # ---------- 收包
    def _recv_loop(self):
        self.sock.settimeout(1.0)
        while self.running:
            try:
                data, addr = self.sock.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError as exc:
                # 10054 = WSAECONNRESET（ICMP 端口不可达），不能因此退出收包
                if getattr(exc, "winerror", None) in (10052, 10053, 10054):
                    continue
                break
            try:
                self._handle(data, addr)
            except Exception:
                pass

    def _handle(self, data: bytes, addr):
        ip, src_port = addr[0], addr[1]
        self.online[ip] = time.time()                  # 收到任何包都算“它在线”
        if self._handle_image_chunk(data, ip):
            return
        try:
            text = data.decode(ENC)
        except UnicodeDecodeError:
            text = data.decode("utf-8", "ignore")
        parts = text.split(":", 5)
        if len(parts) < 5:
            return
        try:
            cmd = int(parts[4].split("#")[0])
        except ValueError:
            return
        content = parts[5] if len(parts) > 5 else ""
        base = cmd & 0xFFFF
        user, host = parts[2], parts[3]

        if base in (IPMSG_BR_ENTRY, IPMSG_ANSENTRY) or (
                base == 1 and not cmd & IPMSG_SENDMSG):
            nick = content.split("\0")[0].strip() or user
            if ip == local_ip() and (nick == self.name or user == self.name):
                return
            self.on_contact({"name": nick, "user": user, "host": host,
                             "ip": ip, "online": True})
            return
        if base == 0x21:
            return
        if not (cmd & IPMSG_SENDMSG):
            return
        body = content.rstrip("\0")
        if cmd & IPMSG_FILEATTACHOPT:
            packet_no = parts[1]
            if cmd & IPMSG_SENDCHECKOPT:
                try:
                    self._send_to(ip, IPMSG_RECVMSG, "%x" % int(packet_no))
                except Exception:
                    pass
            head, _, tail = body.partition("\0")
            for chunk in tail.split("\0"):
                for entry in chunk.split("\a"):
                    entry = entry.strip("\a").strip("\0")
                    if not entry:
                        continue
                    bits = entry.split(":", 4)
                    if len(bits) < 5:
                        continue
                    fid, name, size_s, mtime_s, rest = bits
                    attr_s = rest.split(":", 1)[0]
                    try:
                        size = int(size_s, 16) if size_s else 0
                        attr = int(attr_s, 16) if attr_s else 1
                    except ValueError:
                        continue
                    name = name.replace("::", ":")
                    if attr & 0xFF in (IPMSG_FILE_DIR, 0x03):
                        # 目录/目录返回标记暂不递归接收，只提示
                        self.on_file(ip, head.strip(), fid, name, size, "", attr)
                        continue
                    threading.Thread(
                        target=self._recv_file,
                        args=(ip, src_port, packet_no, fid, name, size,
                              head.strip(), attr),
                        daemon=True).start()
            return
        self.on_text(ip, body)

    # ---------- 飞秋私有图片分片（0x2000C0）
    def _handle_image_chunk(self, data: bytes, ip: str) -> bool:
        """解析飞秋图片分片包，返回 True 表示已经消费掉这个包。

        报文：...:<cmd=2097344>:<id>|<total>|<offset>|<count>|<index>|<size>|0|2|0|00000000#\\x00<二进制>
        """
        head, sep, payload = data.partition(b"#\x00")
        if not sep or not payload:
            return False
        fields = head.split(b":")
        if len(fields) < 6:
            return False
        try:
            cmd = int(fields[4])
        except ValueError:
            return False
        if not (cmd & IPMSG_FILEATTACHOPT) or (cmd & 0xFF) != IPMSG_IMG_UDP:
            return False
        seg = fields[5].decode("latin1").strip().split("|")
        if len(seg) < 6:
            return False
        iid = seg[0].strip().lower()
        try:
            total = int(seg[1])
            offset = int(seg[2])
            count = int(seg[3])
            size = int(seg[5])
        except ValueError:
            return False
        if not iid or total <= 0 or total > 64 * 1024 * 1024:
            return False
        if offset < 0 or offset >= total:
            return False
        chunk = payload[:size] if 0 < size <= len(payload) else payload
        chunk = chunk[:total - offset]
        if not chunk:
            return True

        with self._img_lock:
            st = self.images_in.get(iid)
            if st is None:
                st = {"total": total, "count": count, "buf": bytearray(total),
                      "have": 0, "seen": set(), "ip": ip,
                      "started": time.time(), "last": time.time()}
                self.images_in[iid] = st
            if offset in st["seen"]:
                return True
            st["buf"][offset:offset + len(chunk)] = chunk
            st["seen"].add(offset)
            st["have"] += len(chunk)
            st["last"] = time.time()
            if len(st["seen"]) < st["count"] and st["have"] < st["total"]:
                return True
            raw = bytes(st["buf"])
            have = st["have"]
            self.images_in.pop(iid, None)

        if iid in self.done_images:
            return True
        path = self._decode_image(iid, raw)
        if not path:
            return True
        self.done_images[iid] = time.time()
        if len(self.done_images) > 300:
            self.done_images.clear()
        self.on_image(ip, iid, path, have)
        return True

    @staticmethod
    def _decode_image(iid: str, raw: bytes) -> str:
        """把重组好的字节解码成 PNG 落盘；失败返回空串。"""
        try:
            RECV_DIR.mkdir(parents=True, exist_ok=True)
        except OSError:
            return ""
        if Image is not None:
            try:
                im = Image.open(io.BytesIO(raw))
                im.load()
                dest = RECV_DIR / ("feiq_img_%s_%s.png" % (
                    iid, dt.datetime.now().strftime("%H%M%S%f")[:-3]))
                im.convert("RGB").save(dest, "PNG")
                return str(dest)
            except Exception:
                pass
        # 解不出图也留个原始件，方便排查是不是新编码
        try:
            dest = RECV_DIR / ("feiq_img_%s.raw" % iid)
            dest.write_bytes(raw)
            return str(dest)
        except OSError:
            return ""

    def sweep_images(self, timeout: float = 20.0):
        """丢掉长时间收不全的分片缓存，避免内存一直涨。"""
        now = time.time()
        with self._img_lock:
            for iid in [k for k, v in self.images_in.items()
                        if now - v["last"] > timeout]:
                self.images_in.pop(iid, None)

    def _recv_file(self, ip, port, packet_no, fid, name, size, msg, attr):
        """按 IPMsg GETFILEDATA 拉取附件，保存后把本地路径交给界面。"""
        path = None
        try:
            RECV_DIR.mkdir(parents=True, exist_ok=True)
            safe = re.sub(r'[\\/:*?"<>|]+', "_", name or "").strip(" .") or "feiq_file"
            dest = RECV_DIR / safe
            if dest.exists():
                dest = RECV_DIR / ("%s_%s%s" % (dest.stem,
                                                dt.datetime.now().strftime("%H%M%S"),
                                                dest.suffix))
            try:
                pkt_hex = "%x" % int(packet_no)
            except ValueError:
                pkt_hex = packet_no
            try:
                fid_hex = "%x" % int(fid)
            except ValueError:
                fid_hex = fid
            payload = None
            # packetNo/fileID 按协议是十六进制；个别客户端头部用十进制，失败再试原样。
            for content in ("%s:%s:0" % (pkt_hex, fid_hex),
                            "%s:%s:0" % (packet_no, fid)):
                try:
                    with socket.create_connection((ip, port), timeout=8) as s:
                        s.settimeout(10)
                        s.sendall(self._packet(IPMSG_GETFILEDATA, content) + b"\0")
                        buf = bytearray()
                        while size <= 0 or len(buf) < size:
                            chunk = s.recv(65536)
                            if not chunk:
                                break
                            buf.extend(chunk)
                            if size > 0 and len(buf) >= size:
                                break
                    if buf:
                        payload = bytes(buf[:size] if size > 0 else buf)
                        break
                except OSError:
                    continue
            if not payload:
                self.on_file(ip, msg, fid, name, size, "", attr)
                return
            # 剪贴板图片常常没有扩展名，用 PIL 探测后补上。
            if not dest.suffix:
                try:
                    fmt = Image.open(io.BytesIO(payload)).format if Image else None
                except Exception:
                    fmt = None
                if fmt:
                    dest = dest.with_suffix("." + fmt.lower().replace("jpeg", "jpg"))
            dest.write_bytes(payload)
            path = str(dest)
        except Exception:
            path = None
        self.on_file(ip, msg, fid, name, size, path or "", attr)

    def _tcp_loop(self):
        while self.running and self.tcp:
            try:
                conn, addr = self.tcp.accept()
            except OSError:
                break
            threading.Thread(target=self._serve_file, args=(conn, addr),
                             daemon=True).start()

    # ---------- 对外提供文件数据（对方按 GETFILEDATA 来拉）
    def _file_by_id(self, raw: str) -> Path | None:
        """按对方回传的 fileID 找文件。

        各家客户端回传的写法不一样：原样回传、补零的十六进制、换算成十进制
        都遇到过，所以几种形式都试一遍，最后再按数值兜底比一遍。
        """
        raw = (raw or "").strip()
        if not raw:
            return None
        cands = {raw, raw.lstrip("0") or "0"}
        for base in (16, 10):
            try:
                cands.add(str(int(raw, base)))
            except ValueError:
                pass
        for key in cands:
            if key in self.files:
                return self.files[key]
        want = set()
        for base in (16, 10):
            try:
                want.add(int(raw, base))
            except ValueError:
                pass
        for key, path in list(self.files.items()):
            for base in (10, 16):
                try:
                    if int(key, base) in want:
                        return path
                except ValueError:
                    continue
        return None

    @staticmethod
    def _parse_offset(raw: str) -> int:
        """协议规定 offset 是十六进制，个别客户端发十进制，退一步再试。"""
        for base in (16, 10):
            try:
                return max(0, int(raw or "0", base))
            except ValueError:
                continue
        return 0

    @staticmethod
    def _split_file_request(line: str) -> tuple[str, str]:
        """从 GETFILEDATA 请求里拆出 fileID / offset（带不带报文头都能认）。"""
        parts = line.split(":", 5)
        content = parts[5] if len(parts) >= 6 else line
        cparts = content.split(":")
        if len(cparts) < 2:
            return "", "0"
        return cparts[1].strip(), (cparts[2].strip() if len(cparts) > 2 else "0")

    def _serve_file(self, conn: socket.socket, _addr):
        try:
            # 飞秋在 TCP 上发取文件请求时不一定带结尾 \0（实测直接发串），
            # 所以不能死等 \0：收到能解析出已知 fileID 就开工，空闲超时也按已收到的解析。
            conn.settimeout(3.0)
            req = b""
            while len(req) < 4096:
                try:
                    chunk = conn.recv(1024)
                except socket.timeout:
                    break
                if not chunk:
                    break
                req += chunk
                if b"\0" in req:
                    break
                fid, _off = self._split_file_request(req.decode(ENC, "ignore"))
                if fid and self._file_by_id(fid):
                    break
            line = req.split(b"\0")[0].decode(ENC, "ignore")
            raw_fid, raw_off = self._split_file_request(line)
            path = self._file_by_id(raw_fid)
            if not path:
                return
            offset = self._parse_offset(raw_off)
            with open(path, "rb") as f:
                f.seek(offset)
                while True:
                    buf = f.read(65536)
                    if not buf:
                        break
                    conn.sendall(buf)
        except Exception:
            pass
        finally:
            try:
                conn.close()
            except Exception:
                pass


# ------------------------------------------------------------------ 界面

class FeiQApp:
    def __init__(self):
        self.profile = load_profile()
        self.history = History(HISTORY_DB)
        self.contacts: dict[str, dict] = {}
        self.current: dict | None = None
        self.recorder = Recorder()
        self.rec_tick = None
        self.images = []
        self.search_var = None
        self.tree = None
        self.chat = None
        self.input = None
        self.status = None
        self.mode = "compat"
        self.events: queue.Queue = queue.Queue()
        self.pending_tokens: dict[str, dict] = {}
        self.shown_images: set[str] = set()
        self.hidden: set[str] = load_hidden()
        self.blocked: dict = load_blocked()
        self.merged_count = 0
        # 离线消息：对方不在线时先存本地，等它上线再自动送达（存盘，重启不丢）
        self.outbox: dict[str, list[dict]] = load_outbox()
        self.offline_on = bool(self.profile.get("offline", True))

        self.root = tk.Tk()
        self.root.title(APP_NAME)
        self.root.geometry("1020x620")
        self.root.minsize(820, 480)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self._build()
        self.client = None
        self._start_client()
        self._load_contacts()
        self._render_profile()
        self._append_sys("已启动。%s" % (
            "2425 端口可用，支持飞秋原生文字/文件传输。"
            if self.client.mode == "full" else
            "飞秋正在运行，已进入兼容模式：文字直接送达，文件/语音用下载链接。"))
        self.root.after(1000, self._clock)
        self.root.after(80, self._drain_events)
        self.root.after(4000, self._outbox_tick)
        if self.outbox:
            self._append_sys("有 %d 条离线消息待送，对方一上线自动发出。"
                             % sum(len(v) for v in self.outbox.values()))

    # ---------- 布局
    def _build(self):
        top = tk.Frame(self.root, bd=1, relief="groove")
        top.pack(fill="x", padx=8, pady=(8, 4))
        self.avatar = tk.Canvas(top, width=56, height=56, highlightthickness=0,
                                bg="#f4f7fb")
        self.avatar.pack(side="left", padx=(8, 6), pady=6)
        box = tk.Frame(top)
        box.pack(side="left", fill="x", expand=True)
        self.lbl_name = tk.Label(box, text="", font=("Microsoft YaHei UI", 12, "bold"),
                                 fg="#004080", anchor="w")
        self.lbl_name.pack(anchor="w")
        self.lbl_ip = tk.Label(box, text="", font=("Microsoft YaHei UI", 8),
                               fg="#606060", anchor="w")
        self.lbl_ip.pack(anchor="w")
        btns = tk.Frame(top)
        btns.pack(side="right", padx=8)
        for text, cmd in (("改名", self.rename), ("换头像", self.choose_avatar),
                          ("同步名片到飞秋", self.sync_feiq),
                          ("刷新联系人", self.refresh_contacts),
                          ("接管接收", self.takeover)):
            btn = tk.Button(btns, text=text, font=("Microsoft YaHei UI", 9),
                      command=cmd)
            btn.pack(side="left", padx=3)
            if text == "接管接收":
                self.btn_takeover = btn

        self.status = tk.Label(self.root, text="正在启动…", anchor="w",
                               font=("Microsoft YaHei UI", 8), fg="#404040",
                               bd=1, relief="sunken")
        self.status.pack(fill="x", side="bottom")

        body = tk.PanedWindow(self.root, orient="horizontal", sashwidth=5,
                              bd=0, bg="#d8dde3")
        body.pack(fill="both", expand=True, padx=8, pady=4)

        left = tk.Frame(body, bd=1, relief="groove")
        body.add(left, width=300)
        search = tk.Frame(left)
        search.pack(fill="x", padx=4, pady=(4, 2))
        tk.Label(search, text="搜索：", font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.search_var = tk.StringVar()
        ent = tk.Entry(search, textvariable=self.search_var,
                       font=("Microsoft YaHei UI", 9))
        ent.pack(side="left", fill="x", expand=True)
        ent.bind("<KeyRelease>", lambda _e: self._fill_tree())

        self.tree = ttk.Treeview(left, columns=("ip",), show="tree",
                                 selectmode="browse")
        self.tree.column("#0", width=175)
        self.tree.column("ip", width=118)
        self.tree.pack(fill="both", expand=True, padx=4, pady=(0, 4))
        self.tree.bind("<<TreeviewSelect>>", self._on_select)
        self.tree.bind("<Button-3>", self._tree_menu)

        right = tk.Frame(body, bd=1, relief="groove")
        body.add(right, width=660)
        right.columnconfigure(0, weight=1)
        right.rowconfigure(0, weight=1)
        chat_box = tk.Frame(right)
        chat_box.grid(row=0, column=0, sticky="nsew", padx=4, pady=4)
        self.chat = tk.Text(chat_box, font=("Microsoft YaHei UI", 9), state="disabled",
                            wrap="word", bg="#fbfcfe", padx=8, pady=6)
        sb = tk.Scrollbar(chat_box, orient="vertical", command=self.chat.yview)
        self.chat.configure(yscrollcommand=sb.set)
        self.chat.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.chat.tag_configure("me", foreground="#0050a0", justify="right")
        self.chat.tag_configure("peer", foreground="#202020")
        self.chat.tag_configure("time", foreground="#909090", font=("Microsoft YaHei UI", 8))
        self.chat.tag_configure("sys", foreground="#a05000")

        tools = tk.Frame(right)
        tools.grid(row=1, column=0, sticky="ew", padx=4, pady=(0, 4))
        self.input = tk.Text(tools, height=4, font=("Microsoft YaHei UI", 10),
                             wrap="word")
        self.input.pack(fill="x", pady=(2, 4))
        self.input.bind("<Control-Return>", lambda _e: (self.send_text(), "break")[1])
        bar = tk.Frame(tools)
        bar.pack(fill="x", pady=(0, 4))
        for text, cmd in (("发送", self.send_text), ("语音", self.toggle_record),
                          ("文件", self.send_file), ("网络共享", self.open_smb),
                          ("打印机", self.open_printer),
                          ("离线消息", self.open_outbox),
                          ("聊天记录", self.show_history)):
            tk.Button(bar, text=text, width=9,
                      font=("Microsoft YaHei UI", 9), command=cmd).pack(side="left", padx=3)
        tk.Label(bar, text="Ctrl+Enter 发送", font=("Microsoft YaHei UI", 8),
                 fg="#808080").pack(side="right")

    def open_smb(self):
        """SMB 共享文件夹：把本机目录/文件一键共享给同局域网的人。"""
        win = getattr(self, "_smb_win", None)
        try:
            if win is not None and win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                win.refresh()
                return
        except Exception:
            pass
        self._smb_win = SmbShareDialog(self)

    def open_printer(self):
        """打印机小工具：共享 / 连接 / 修复 / 驱动，装到哪台机器都能用。"""
        try:
            import printer_ui
            printer_ui.open_dialog(self)
        except Exception as exc:                         # noqa: BLE001
            messagebox.showerror(APP_NAME, "打印机工具打不开：\n%s" % exc, parent=self.root)

    # ---------- 离线消息
    def open_outbox(self):
        win = getattr(self, "_outbox_win", None)
        try:
            if win is not None and win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                win.reload()
                return
        except Exception:                                # noqa: BLE001
            pass
        self._outbox_win = OutboxDialog(self)            # noqa: F821  （定义在本文件末尾）

    def _queue_offline(self, ip: str, name: str, text: str) -> int:
        """把发不出去的消息存起来（最多留最近 200 条/人）。"""
        rows = self.outbox.setdefault(ip, [])
        rows.append({"name": name or ip, "text": text,
                     "ts": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")})
        if len(rows) > 200:
            del rows[:-200]
        save_outbox(self.outbox)
        return len(rows)

    def _flush_offline(self, ip: str | None = None) -> int:
        """把暂存的消息补给已经上线的联系人，返回补发条数。"""
        if not self.outbox or self.client is None:
            return 0
        targets = [ip] if ip else list(self.outbox)
        total = 0
        for target in targets:
            rows = self.outbox.get(target) or []
            if not rows:
                self.outbox.pop(target, None)
                continue
            if not self.client.is_online(target):
                continue
            for row in list(rows):
                text = str(row.get("text") or "")
                if not text:
                    continue
                self.client.send_text(target, text)
                self.history.add(target, row.get("name") or target, "out", "text", text)
                total += 1
                if self.current and self.current.get("ip") == target:
                    self._append("[%s] 我（补发）：%s" % (
                        dt.datetime.now().strftime("%H:%M:%S"), text), "me")
            self.outbox.pop(target, None)
        if total:
            save_outbox(self.outbox)
            self._append_sys("对方已上线，补发 %d 条离线消息。" % total)
            self._fill_tree()
            win = getattr(self, "_outbox_win", None)
            try:
                if win is not None and win.winfo_exists():
                    win.reload()
            except Exception:                            # noqa: BLE001
                pass
        return total

    def _outbox_tick(self):
        """每 15 秒试一次：只对已经被判定在线的联系人补发，不主动骚扰离线机器。"""
        try:
            if self.outbox:
                self._flush_offline()
                win = getattr(self, "_outbox_win", None)
                try:
                    if win is not None and win.winfo_exists():
                        win.reload()
                except Exception:                        # noqa: BLE001
                    pass
        except Exception:                                # noqa: BLE001
            pass
        try:
            self.root.after(15000, self._outbox_tick)
        except Exception:                                # noqa: BLE001
            pass

    def set_offline_enabled(self, flag: bool):
        self.offline_on = bool(flag)
        self.profile["offline"] = self.offline_on
        save_profile(self.profile)
        self._append_sys("离线消息已%s。" % ("开启（对方不在线时先存下来）"
                                            if self.offline_on else "关闭"))

    def _start_client(self):
        self.client = IPMsgClient(self.profile["name"], self._on_text,
                                  self._on_contact, self._on_file, self._on_mode,
                                  self._on_image)
        self.client.start()

    def takeover(self):
        """关闭飞秋，独占 2425，才能真正收到其他飞秋发来的消息。"""
        if self.client and self.client.mode == "full":
            messagebox.showinfo(APP_NAME, "已经在接管 2425，可以直接接收消息。",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                APP_NAME,
                "飞秋正在占用 2425 端口，插件只能发、不能收。\n\n"
                "接管接收会关闭飞秋客户端，然后由本插件独占 2425，\n"
                "这样才能收到其他飞秋发来的消息。继续吗？",
                parent=self.root):
            return
        self.client.stop()
        time.sleep(0.6)
        pid = feiq_pid()
        if pid:
            subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                           capture_output=True, creationflags=0x08000000)
            time.sleep(1.0)
        self._start_client()
        self._load_contacts()
        if self.client.mode == "full":
            self._append_sys("已接管 2425，现在可以接收其他飞秋的消息。")
        else:
            self._append_sys("2425 仍被占用，请先彻底退出飞秋再点“接管接收”。")

    # ---------- 名片
    def _render_profile(self):
        self.lbl_name.configure(text=self.profile["name"])
        self.lbl_ip.configure(text="本机 %s · IPMsg 2425" % local_ip())
        self._draw_avatar()

    def _draw_avatar(self):
        self.avatar.delete("all")
        path = self.profile.get("avatar") or ""
        if path and Path(path).exists() and Image is not None:
            try:
                im = Image.open(path).convert("RGB").resize((56, 56))
                ph = ImageTk.PhotoImage(im)
                self.images = [ph]
                self.avatar.create_image(0, 0, anchor="nw", image=ph)
                return
            except Exception:
                pass
        self.avatar.create_oval(2, 2, 54, 54, fill="#4b8fd6", outline="#2b6cb0")
        self.avatar.create_text(28, 29, text=self.profile["name"][:1] or "我",
                                fill="white", font=("Microsoft YaHei UI", 20, "bold"))

    def rename(self):
        name = simpledialog.askstring("改名", "新的昵称：", initialvalue=self.profile["name"],
                                      parent=self.root)
        if not name or not name.strip():
            return
        self.profile["name"] = name.strip()
        save_profile(self.profile)
        self._render_profile()
        self.client.name = self.profile["name"]
        self.client.announce()
        self._append_sys("昵称已改为“%s”，已向局域网广播。" % self.profile["name"])

    def choose_avatar(self):
        path = filedialog.askopenfilename(
            parent=self.root, title="选择头像",
            filetypes=[("图片", "*.png *.jpg *.jpeg *.bmp *.gif"), ("全部", "*.*")])
        if not path:
            return
        self.profile["avatar"] = path
        save_profile(self.profile)
        self._draw_avatar()
        self._append_sys("头像已更新（本程序内显示）。")

    def sync_feiq(self):
        """把昵称写回飞秋配置；飞秋在运行则询问是否重启。"""
        if not CFG_FILE.exists():
            messagebox.showerror(APP_NAME, "没有找到 %s" % CFG_FILE, parent=self.root)
            return
        running = feiq_pid() is not None
        if running and not messagebox.askyesno(
                APP_NAME, "飞秋正在运行，改名需要重启飞秋才能生效。现在重启吗？",
                parent=self.root):
            return
        try:
            if running:
                pid = feiq_pid()
                subprocess.run(["taskkill", "/PID", str(pid), "/F"],
                               capture_output=True, creationflags=0x08000000)
                time.sleep(1)
            write_feiq_name(self.profile["name"])
            if FEIQ_EXE.exists():
                subprocess.Popen([str(FEIQ_EXE)], cwd=str(FEIQ_ROOT))
            self._append_sys("已把昵称“%s”写入飞秋配置。" % self.profile["name"])
            messagebox.showinfo(APP_NAME, "昵称已同步到飞秋。\n头像请在飞秋“设置 → 个人资料设置”里选择。",
                                parent=self.root)
        except Exception as exc:
            messagebox.showerror(APP_NAME, "同步失败：%s" % exc, parent=self.root)

    # ---------- 联系人
    def _load_contacts(self):
        running = feiq_pid() is not None
        for c in feiq_contacts():
            ip = (c.get("ip") or "").strip()
            name = (c.get("name") or "").strip()
            if ip and (ip in self.blocked["ips"] or
                       (name and name in self.blocked["names"])):
                continue
            key = c.get("mac") or c["ip"] or c["name"]
            c["key"] = key
            if key == "feiq-local":
                c["online"] = running
            self.contacts[key] = c
        self._fill_tree()

    def _on_contact(self, info):
        # 回调运行在收包线程，绝不能直接碰 Tk。
        self.events.put(("contact", info))

    def _handle_contact(self, info):
        ip = (info.get("ip") or "").strip()
        name = (info.get("name") or "").strip()
        # 已删除的联系人：广播收到也直接丢弃，不进列表、不占内存
        if ip and (ip in self.blocked["ips"] or
                   (name and name in self.blocked["names"])):
            return
        key = info.get("mac") or info["ip"]
        old = self.contacts.get(key) or {}
        old.update(info)
        old["key"] = key
        old["online"] = True
        self.contacts[key] = old
        self._fill_tree()
        # 它上线了（广播/应答到了）：把之前存给它的离线消息补发出去
        if ip and ip in self.outbox:
            try:
                self._flush_offline(ip)
            except Exception:                            # noqa: BLE001
                pass

    def _drain_events(self):
        """把收包线程的事件搬到主线程处理，避免 tkinter 跨线程死锁。"""
        try:
            while True:
                kind, *payload = self.events.get_nowait()
                if kind == "text":
                    self._handle_text(*payload)
                elif kind == "contact":
                    self._handle_contact(*payload)
                elif kind == "file":
                    self._handle_file(*payload)
                elif kind == "image":
                    self._handle_image(*payload)
                elif kind == "mode":
                    self._handle_mode(*payload)
                elif kind == "flush":
                    self._flush_offline(*payload)
        except queue.Empty:
            pass
        except Exception:
            pass
        try:
            self.root.after(80, self._drain_events)
        except Exception:
            pass

    def _contact_score(self, c: dict) -> tuple:
        """同一 IP 有多条记录时，挑最像“这个人”的那条显示。"""
        nick = (read_feiq_name() or "").strip()
        name = (c.get("name") or "").strip()
        return (1 if c.get("online") else 0,
                1 if nick and name == nick else 0,
                1 if name and name != c.get("ip") else 0,
                len(name))

    def _merged_contacts(self) -> dict:
        """按 IP 去重：飞秋会给同一台机器留下多个别名/网卡记录，列表只留一条。"""
        merged: dict[str, dict] = {}
        self.merged_count = 0
        for key, c in self.contacts.items():
            ip = (c.get("ip") or "").strip()
            if not ip:
                continue
            name = (c.get("name") or "").strip()
            # 删掉的联系人：IP 或主机名任一命中都不再显示，
            # 这样重启软件、重新广播、对方换 IP 都不会复活。
            if ip in self.hidden:
                continue
            if ip in self.blocked["ips"] or (name and name in self.blocked["names"]):
                continue
            old = merged.get(ip)
            if old is None:
                merged[ip] = dict(c, _key=key, _alias=[c.get("name", "")])
                continue
            self.merged_count += 1
            if self._contact_score(c) > self._contact_score(old):
                alias = old["_alias"] + [c.get("name", "")]
                merged[ip] = dict(c, _key=key, _alias=alias)
            else:
                old["_alias"].append(c.get("name", ""))
        return merged

    def _fill_tree(self):
        if not self.tree:
            return
        kw = (self.search_var.get() if self.search_var else "").strip().lower()
        merged = self._merged_contacts()
        self.tree.delete(*self.tree.get_children())
        online = self.tree.insert("", "end", text="在线好友", open=True)
        offline = self.tree.insert("", "end", text="离线联系人", open=True)
        count = 0
        for ip, c in sorted(merged.items(), key=lambda kv: kv[1]["name"]):
            if kw and kw not in (c["name"] + ip).lower():
                continue
            parent = online if c.get("online") else offline
            label = "  " + c["name"]
            extra = [a for a in c.get("_alias", []) if a and a != c["name"]]
            if extra:
                label += "（+%d）" % len(set(extra))
            self.tree.insert(parent, "end", iid=c["_key"], text=label,
                             values=(ip,))
            count += 1
        pending = sum(len(v) for v in self.outbox.values())
        self.status.configure(
            text="%s · 端口 %s · 在线 %d · 联系人 %d%s · 隐藏 %d%s" % (
                "完整模式" if self.mode == "full" else "兼容模式（飞秋占用 2425）",
                self.client.port if hasattr(self, "client") else "-",
                sum(1 for c in merged.values() if c.get("online")), count,
                ("（已合并 %d 条重复 IP）" % self.merged_count
                 if self.merged_count else ""),
                len(self.hidden),
                (" · 离线待发 %d 条" % pending) if pending else
                ("" if self.offline_on else " · 离线消息已关")))

    def refresh_contacts(self):
        self._load_contacts()
        self.client.announce()
        self._append_sys("已重新广播并刷新联系人。")

    def _on_select(self, _e=None):
        sel = self.tree.selection()
        if not sel:
            return
        c = self.contacts.get(sel[0])
        if not c:
            return
        self.current = c
        self._show_history_for(c)

    # ---------- 联系人右键菜单
    def _tree_menu(self, event):
        row = self.tree.identify_row(event.y)
        if row and self.tree.parent(row):
            self.tree.selection_set(row)
            self._on_select()
        peer = self.current if (row and self.tree.parent(row)) else None
        # 不指定 font：Tk 计算菜单项高度用的是默认字体，指定后中文会压字
        m = tk.Menu(self.root, tearoff=0)
        state = "normal" if peer else "disabled"
        m.add_command(label="写消息", state=state, command=self._focus_input)
        m.add_command(label="发送文件…", state=state,
                      command=lambda: self.send_file())
        m.add_separator()
        m.add_command(label="复制 IP", state=state,
                      command=lambda: self._copy(peer.get("ip", "") if peer else ""))
        m.add_command(label="复制昵称", state=state,
                      command=lambda: self._copy(peer["name"] if peer else ""))
        m.add_command(label="查看该联系人聊天记录", state=state,
                      command=lambda: self.show_history(peer.get("ip", "") if peer else ""))
        m.add_separator()
        m.add_command(label="隐藏该联系人", state=state, command=self._hide_current)
        m.add_command(label="删除该联系人…", state=state, command=self._delete_current)
        m.add_command(label="恢复已隐藏的联系人（%d）" % len(self.hidden),
                      state="normal" if self.hidden else "disabled",
                      command=self._unhide_all)
        m.add_command(label="恢复已删除的联系人（%d）" % (
                          len(self.blocked["ips"]) + len(self.blocked["names"])),
                      state="normal" if (self.blocked["ips"] or self.blocked["names"])
                      else "disabled",
                      command=self._unblock_all)
        m.add_separator()
        m.add_command(label="刷新联系人", command=self.refresh_contacts)
        m.add_command(label="接管接收（关闭飞秋）", command=self.takeover)
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _focus_input(self):
        try:
            self.input.focus_set()
        except Exception:
            pass

    def _copy(self, text):
        if not text:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self._append_sys("已复制：%s" % text)

    def _hide_current(self):
        if not self.current or not self.current.get("ip"):
            return
        ip = self.current["ip"]
        self.hidden.add(ip)
        save_hidden(self.hidden)
        name = self.current["name"]
        self.current = None
        self._fill_tree()
        self._append_sys("已隐藏 %s（%s）。右键菜单可一键恢复。" % (name, ip))

    def _delete_current(self):
        """彻底删除联系人：清条目、清聊天记录、清收到的文件，并永久拉黑。

        与「隐藏」的区别：隐藏只是本列表不显示，重启软件会回来；
        删除会把 IP 和主机名写进 feiq_blocked.json，重启、刷新、重新广播、
        对方换网段都会被拦住。
        """
        if not self.current or not self.current.get("ip"):
            return
        ip = self.current["ip"]
        name = self.current["name"]
        # 同一台机器可能同时有多个网卡 IP，靠名字把兄弟条目一起收进来
        targets = {ip}
        for c in self.contacts.values():
            cip = (c.get("ip") or "").strip()
            cname = (c.get("name") or "").strip()
            if cip and (cip == ip or (name and cname == name)):
                targets.add(cip)
        recs = []
        for t in targets:
            recs.extend(self.history.history(t))
        extra = ""
        if len(targets) > 1:
            extra = "\n· 该机器的其他 %d 个网卡地址（%s）" % (
                len(targets) - 1, "、".join(sorted(targets - {ip})))
        if not messagebox.askyesno(
                APP_NAME,
                "删除联系人「%s」（%s）？\n\n"
                "将同时清除：\n"
                "· 该联系人的 %d 条聊天记录\n"
                "· 收到的图片和文件%s\n\n"
                "删除后重启软件、重新广播都不会再出现，此操作不可恢复。" % (
                    name, ip, len(recs), extra),
                parent=self.root, icon="warning"):
            return
        # 先删收到的文件，再删数据库记录
        removed = 0
        for _ts, _dir, kind, _text, path in recs:
            if kind in ("image", "file", "voice") and path:
                p = Path(path)
                try:
                    if p.exists() and RECV_DIR in p.parents:
                        p.unlink()
                        removed += 1
                except OSError:
                    pass
        n = 0
        for t in targets:
            n += self.history.delete_peer(t)
        for k in [k for k, c in self.contacts.items()
                  if (c.get("ip") or "").strip() in targets]:
            self.contacts.pop(k, None)
        # 永久黑名单：IP + 主机名双份，广播再遇到直接丢弃
        self.blocked["ips"].update(targets)
        if name:
            self.blocked["names"].add(name)
        save_blocked(self.blocked)
        self.hidden.discard(ip)
        save_hidden(self.hidden)
        self.current = None
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        self.chat.configure(state="disabled")
        self._fill_tree()
        self._append_sys("已删除联系人 %s（%s）：%d 条聊天记录%s，已加入黑名单。" % (
            name, ip, n,
            "，%d 个文件" % removed if removed else ""))

    def _unblock_all(self):
        n = len(self.blocked["ips"]) + len(self.blocked["names"])
        if not n:
            return
        if not messagebox.askyesno(
                APP_NAME,
                "恢复全部已删除的联系人？\n\n共 %d 条黑名单记录，恢复后这些联系人"
                "会在下次刷新或广播时重新出现。" % n,
                parent=self.root, icon="question"):
            return
        self.blocked["ips"].clear()
        self.blocked["names"].clear()
        save_blocked(self.blocked)
        self.refresh_contacts()
        self._append_sys("已清空黑名单，联系人会在广播中重新出现。")

    def _unhide_all(self):
        n = len(self.hidden)
        self.hidden.clear()
        save_hidden(self.hidden)
        self._fill_tree()
        self._append_sys("已恢复 %d 个隐藏的联系人。" % n)

    # ---------- 聊天区
    def _append(self, text, tag):
        self.chat.configure(state="normal")
        self.chat.insert("end", text + "\n", tag)
        self.chat.see("end")
        self.chat.configure(state="disabled")

    def _append_sys(self, text):
        self._append("[%s] %s" % (dt.datetime.now().strftime("%H:%M:%S"), text), "sys")

    def _show_history_for(self, peer):
        self.chat.configure(state="normal")
        self.chat.delete("1.0", "end")
        self.chat.configure(state="disabled")
        self._append_sys("与 %s（%s）的聊天记录" % (peer["name"], peer.get("ip", "")))
        for ts, direction, kind, text, path in self.history.history(peer.get("ip", "")):
            tag = "me" if direction == "out" else "peer"
            who = "我" if direction == "out" else peer["name"]
            if kind == "voice":
                body = "🎤 语音 %s" % Path(path).name
            elif kind == "file":
                body = "📎 文件 %s\n%s" % (Path(path).name if path else "", text)
            else:
                body = FACE_TOKEN_RE.sub("🖼 图片", text or "")
            self._append("[%s] %s：%s" % (ts[11:], who, body), tag)
            # 图片记录重绘时把图补回来，否则切来切去只剩一行文字
            if kind == "image" and path and Path(path).exists():
                self._insert_image(path, limit=(300, 220))
            elif kind == "text" and text:
                # 老记录只存了 /~#>id<B~ 占位符，若本机飞秋缓存里还有这张图就补上
                for tok in FACE_TOKEN_RE.findall(text):
                    hit = self._find_image_file(tok.lower())
                    if hit:
                        self._insert_image(hit, limit=(300, 220))

    def _on_text(self, ip, text):
        self.events.put(("text", ip, text))

    def _handle_text(self, ip, text):
        peer = self._peer_by_ip(ip)
        if peer is None:
            peer = {"name": ip, "ip": ip, "key": ip, "online": True}
            self.contacts[ip] = peer
            self._fill_tree()
        # 飞秋的图片消息正文只有 /~#>000ecb16<B~ 这种占位符，图片本体在
        # 0x2000C0 分片里异步到达；这里把占位符剥掉，等图片落地再显示。
        tokens = FACE_TOKEN_RE.findall(text)
        plain = FACE_TOKEN_RE.sub("", text).strip()
        if plain:
            self.history.add(ip, peer["name"], "in", "text", plain)
            self._incoming(peer, plain)
        for iid in tokens:
            self._resolve_token(peer, iid)

    def _incoming(self, peer, text):
        if self.current and self.current.get("ip") == peer.get("ip"):
            self._append("[%s] %s：%s" % (
                dt.datetime.now().strftime("%H:%M:%S"), peer["name"], text), "peer")
        else:
            self._append_sys("收到 %s 的消息：%s" % (peer["name"], text[:60]))
            self.root.bell()

    def _on_file(self, ip, msg, fid, name, size, path, attr=0):
        self.events.put(("file", ip, msg, fid, name, size, path, attr))

    def _handle_file(self, ip, msg, fid, name, size, path, attr=0):
        peer = self._peer_by_ip(ip)
        if peer is None:
            peer = {"name": ip, "ip": ip, "key": ip, "online": True}
            self.contacts[ip] = peer
            self._fill_tree()
        is_image = False
        if path and Path(path).exists():
            try:
                if Image is not None:
                    with Image.open(path) as im:
                        im.verify()
                    is_image = True
            except Exception:
                is_image = False
        if is_image:
            self.history.add(ip, peer["name"], "in", "image",
                             "对方发来图片：%s" % name, path)
            if self.current and self.current.get("ip") == ip:
                self._append_image(peer, path)
            else:
                self._append_sys("%s 发来图片 %s，已保存到 %s" %
                                 (peer["name"], name, path))
        elif path:
            self.history.add(ip, peer["name"], "in", "file",
                             "对方发来文件：%s（%s）" % (name, human_size(size)), path)
            if self.current and self.current.get("ip") == ip:
                self._append_sys("%s 发来文件 %s（%s），已保存到 %s" %
                                 (peer["name"], name, human_size(size), path))
            else:
                self._append_sys("%s 发来文件 %s（%s），已保存到 %s" %
                                 (peer["name"], name, human_size(size), path))
        else:
            self.history.add(ip, peer["name"], "in", "file",
                             "对方发来文件：%s（%s）" % (name, human_size(size)))
            self._append_sys("%s 发来文件 %s（%s），接收失败；如果飞秋还开着，"
                             "请先点“接管接收”。" %
                             (peer["name"], name, human_size(size)))

    def _append_image(self, peer, path):
        if Image is None or ImageTk is None:
            self._append_sys("%s 发来图片 %s（未加载 Pillow，无法显示）" %
                             (peer["name"], Path(path).name))
            return
        try:
            self.chat.configure(state="normal")
            self.chat.insert("end", "[%s] %s：\n" % (
                dt.datetime.now().strftime("%H:%M:%S"), peer["name"]), "peer")
            self.chat.configure(state="disabled")
            self._insert_image(path, limit=(360, 260))
            self.root.bell()
        except Exception as exc:
            self._append_sys("图片已收到，但显示失败：%s" % exc)

    def _insert_image(self, path, limit=(360, 260)):
        """把本地图片嵌进聊天区，按窗口宽度等比缩放。"""
        if Image is None or ImageTk is None:
            return
        im = Image.open(path).convert("RGB")
        im.thumbnail(limit)
        ph = ImageTk.PhotoImage(im)
        self.images.append(ph)
        self.images = self.images[-60:]
        self.chat.configure(state="normal")
        self.chat.insert("end", "  ")
        self.chat.image_create("end", image=ph)
        self.chat.insert("end", "\n")
        self.chat.see("end")
        self.chat.configure(state="disabled")

    # ---------- 图片（飞秋私有 512 字节分片）
    def _on_image(self, ip, iid, path, size):
        self.events.put(("image", ip, iid, path, size))

    def _ensure_peer(self, ip):
        peer = self._peer_by_ip(ip)
        if peer is None:
            peer = {"name": ip, "ip": ip, "key": ip, "online": True}
            self.contacts[ip] = peer
            self._fill_tree()
        return peer

    def _handle_image(self, ip, iid, path, size):
        peer = self._ensure_peer(ip)
        if not path:
            self._append_sys("收到一张图片，但保存失败。")
            return
        if not path.lower().endswith(".png"):
            self._append_sys("%s 发来图片，解码失败；原始数据已存到 %s"
                             % (peer["name"], path))
            return
        self._display_image(peer, iid, path)

    def _resolve_token(self, peer, iid):
        """文字里的图片占位符：图片已落地就直接显示，否则等分片收完。"""
        iid = (iid or "").lower()
        if not iid or iid in self.shown_images:
            return
        path = self._find_image_file(iid)
        if path:
            self._display_image(peer, iid, path)
            return
        self.pending_tokens[iid] = {"peer": peer, "ts": time.time()}
        self.root.after(800, lambda i=iid: self._retry_token(i))

    def _retry_token(self, iid):
        info = self.pending_tokens.get(iid)
        if not info:
            return
        path = self._find_image_file(iid)
        if path:
            self._display_image(info["peer"], iid, path)
            return
        if time.time() - info["ts"] < 12:
            self.root.after(800, lambda i=iid: self._retry_token(i))
            return
        self.pending_tokens.pop(iid, None)
        self._append_sys("收到 %s 发来的图片，但分片没收全（%s），没能显示。"
                         % (info["peer"]["name"], iid))

    def _find_image_file(self, iid):
        hits = []
        try:
            hits = [p for p in RECV_DIR.glob("feiq_img_%s_*.png" % iid) if p.exists()]
        except OSError:
            hits = []
        if hits:
            return str(max(hits, key=lambda p: p.stat().st_mtime))
        for d in FEIQ_FACE_DIRS:
            p = d / ("%s.bmp" % iid)
            if p.exists():
                return str(p)
        return ""

    def _display_image(self, peer, iid, path):
        if iid in self.shown_images:
            return
        self.shown_images.add(iid)
        if len(self.shown_images) > 300:
            self.shown_images.clear()
        self.pending_tokens.pop(iid, None)
        self.history.add(peer.get("ip", ""), peer["name"], "in", "image",
                         "对方发来图片", path)
        if self.current and self.current.get("ip") == peer.get("ip"):
            self._append_image(peer, path)
        else:
            # 没选中这个联系人也要把图贴出来，别只丢一行“已保存到”
            self._append_sys("%s 发来图片：%s" % (peer["name"], path))
            try:
                self._insert_image(path, limit=(360, 260))
            except Exception:
                pass
            self.root.bell()

    def _on_mode(self, mode, port):
        self.events.put(("mode", mode, port))

    def _handle_mode(self, mode, port):
        self.mode = mode
        self._fill_tree()
        if getattr(self, "btn_takeover", None):
            self.btn_takeover.configure(
                state="disabled" if mode == "full" else "normal")

    def _peer_by_ip(self, ip):
        for c in self.contacts.values():
            if c.get("ip") == ip:
                return c
        return None

    # ---------- 发送
    def send_text(self):
        if not self.current:
            messagebox.showinfo(APP_NAME, "先在左侧选择一个联系人。", parent=self.root)
            return
        text = self.input.get("1.0", "end").strip()
        if not text:
            return
        ip = self.current.get("ip", "")
        if not ip:
            messagebox.showwarning(APP_NAME, "这个联系人没有 IP 地址。", parent=self.root)
            return
        if self.offline_on and not self.client.is_online(ip) and not self.client.probe(ip):
            n = self._queue_offline(ip, self.current["name"], text)
            self.history.add(ip, self.current["name"], "out", "text", text)
            self._append("[%s] 我（离线待发，共 %d 条）：%s" % (
                dt.datetime.now().strftime("%H:%M:%S"), n, text), "me")
            self.input.delete("1.0", "end")
            self._fill_tree()
            self._append_sys("%s 现在不在线，这条已暂存；它一上线会自动发出去。"
                             % self.current["name"])
            return
        self.client.send_text(ip, text)
        self.history.add(ip, self.current["name"], "out", "text", text)
        self._append("[%s] 我：%s" % (dt.datetime.now().strftime("%H:%M:%S"), text), "me")
        self.input.delete("1.0", "end")

    def send_file(self, path=None):
        if not self.current:
            messagebox.showinfo(APP_NAME, "先在左侧选择一个联系人。", parent=self.root)
            return
        ip = self.current.get("ip", "")
        if not ip:
            return
        if not path:
            path = filedialog.askopenfilename(parent=self.root, title="选择要发送的文件")
        if not path:
            return
        p = Path(path)
        ret = self.client.send_file(ip, p)
        if ret == "IPMsg":
            note = "已通过飞秋文件协议发送：%s" % p.name
            self.history.add(ip, self.current["name"], "out", "file", note, str(p))
        else:
            note = "【文件】%s（%s）\n下载：%s" % (p.name, human_size(p.stat().st_size), ret)
            self.client.send_text(ip, note)
            self.history.add(ip, self.current["name"], "out", "file", note, str(p))
        self._append_sys(note)
        if self.mode == "compat":
            messagebox.showinfo(APP_NAME,
                                "飞秋正在运行，文件已用下载链接发送。\n"
                                "对方在飞秋里点开链接即可下载。", parent=self.root)

    def toggle_record(self):
        if not self.current:
            messagebox.showinfo(APP_NAME, "先在左侧选择一个联系人。", parent=self.root)
            return
        if self.recorder.active:
            VOICE_DIR.mkdir(parents=True, exist_ok=True)
            path = VOICE_DIR / ("voice_%s.wav" %
                                dt.datetime.now().strftime("%Y%m%d_%H%M%S"))
            ok = self.recorder.stop(path)
            if self.rec_tick:
                try:
                    self.root.after_cancel(self.rec_tick)
                except Exception:
                    pass
            if not ok:
                messagebox.showerror(APP_NAME, "录音保存失败，请检查麦克风。", parent=self.root)
                return
            self._append_sys("录音完成：%s（%.1f 秒）" % (path.name, time.time() - self.recorder.started))
            self.send_file(str(path))
        else:
            if not self.recorder.start():
                messagebox.showerror(APP_NAME, "无法打开麦克风。", parent=self.root)
                return
            self._append_sys("开始录音，再点一次“语音”停止并发送。")
            self._tick_record()

    def _tick_record(self):
        if not self.recorder.active:
            return
        sec = int(time.time() - self.recorder.started)
        self.status.configure(text="● 正在录音 %02d:%02d，点“语音”停止" % (sec // 60, sec % 60))
        self.rec_tick = self.root.after(500, self._tick_record)

    # ---------- 记录窗口
    def show_history(self, keyword=""):
        win = tk.Toplevel(self.root)
        win.title("聊天记录")
        win.geometry("820x480")
        win.transient(self.root)
        top = tk.Frame(win)
        top.pack(fill="x", padx=8, pady=6)
        tk.Label(top, text="搜索：", font=("Microsoft YaHei UI", 9)).pack(side="left")
        var = tk.StringVar(value=keyword)
        ent = tk.Entry(top, textvariable=var, font=("Microsoft YaHei UI", 9))
        ent.pack(side="left", fill="x", expand=True)
        cols = ("time", "peer", "dir", "kind", "text")
        tv = ttk.Treeview(win, columns=cols, show="headings")
        for k, t, w in (("time", "时间", 130), ("peer", "联系人", 110),
                        ("dir", "方向", 50), ("kind", "类型", 50),
                        ("text", "内容", 420)):
            tv.heading(k, text=t)
            tv.column(k, width=w, anchor="w")
        tv.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        detail = tk.Text(win, height=6, font=("Microsoft YaHei UI", 9), wrap="word")
        detail.pack(fill="x", padx=8, pady=(0, 8))

        def load():
            tv.delete(*tv.get_children())
            for i, row in enumerate(self.history.all(var.get().strip())):
                ts, peer, ip, direction, kind, text, path = row
                tv.insert("", "end", iid=str(i),
                          values=(ts, "%s (%s)" % (peer, ip),
                                  "发出" if direction == "out" else "收到",
                                  {"text": "文字", "file": "文件", "voice": "语音",
                                   "image": "图片"}.get(kind, kind),
                                  (text or path)[:160].replace("\n", " ")))
        var.trace_add("write", lambda *_a: load())
        load()

        def show_detail(_e=None):
            sel = tv.selection()
            if not sel:
                return
            _, peer, ip, direction, kind, text, path = self.history.all(var.get().strip())[int(sel[0])]
            detail.configure(state="normal")
            detail.delete("1.0", "end")
            detail.insert("end", "联系人：%s (%s)\n方向：%s\n类型：%s\n\n%s\n%s" % (
                peer, ip, "发出" if direction == "out" else "收到", kind,
                text, path))
            detail.configure(state="disabled")
        tv.bind("<<TreeviewSelect>>", show_detail)

    # ---------- 退出
    def _clock(self):
        try:
            self.client.sweep_images()
        except Exception:
            pass
        try:
            self.root.after(60000, self._clock)
        except Exception:
            pass

    def close(self):
        try:
            self.client.stop()
        except Exception:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


class OutboxDialog(tk.Toplevel):
    """离线消息：对方不在线时暂存的内容，可手动补发 / 删除。"""

    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("离线消息 - %s" % APP_NAME)
        self.transient(app.root)
        self.geometry("780x430")
        self.minsize(640, 320)

        tk.Label(self, anchor="w", justify="left", wraplength=740,
                 font=("Microsoft YaHei UI", 8), fg="#505050",
                 text=("对方不在线时，消息先存在本机（关机重启也不丢），"
                       "它一上线（发广播/应答）就自动补发；一次最多留 200 条/人。\n"
                       "「立即补发」会先探一下对方在不在线，不在线的继续留着。")
                 ).pack(fill="x", padx=10, pady=(8, 4))

        self.var_on = tk.BooleanVar(value=bool(app.offline_on))
        tk.Checkbutton(self, text="对方不在线时暂存消息（可离线接收）",
                       variable=self.var_on, font=("Microsoft YaHei UI", 9),
                       command=lambda: app.set_offline_enabled(self.var_on.get())
                       ).pack(anchor="w", padx=10)

        box = tk.Frame(self, bd=1, relief="groove")
        box.pack(fill="both", expand=True, padx=10, pady=6)
        cols = (("peer", "联系人", 150), ("ip", "IP", 130),
                ("time", "暂存时间", 140), ("text", "内容", 340))
        self.tv = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings",
                               selectmode="extended")
        for cid, text, width in cols:
            self.tv.heading(cid, text=text)
            self.tv.column(cid, width=width, anchor="w")
        sb = tk.Scrollbar(box, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=10, pady=(0, 8))
        for text, cmd in (("立即补发", self.retry_all),
                          ("补发选中", self.retry_selected),
                          ("删除选中", self.delete_selected),
                          ("全部清空", self.clear_all)):
            tk.Button(bar, text=text, font=("Microsoft YaHei UI", 9),
                      command=cmd).pack(side="left", padx=3)
        tk.Button(bar, text="关闭", font=("Microsoft YaHei UI", 9),
                  command=self.destroy).pack(side="right")
        self.lbl = tk.Label(self, anchor="w", font=("Microsoft YaHei UI", 8), fg="#606060")
        self.lbl.pack(fill="x", padx=10, pady=(0, 6))
        self.reload()

    def reload(self):
        self.tv.delete(*self.tv.get_children())
        n = 0
        for ip, rows in self.app.outbox.items():
            for i, row in enumerate(rows):
                self.tv.insert("", "end", iid="%s|%d" % (ip, i),
                               values=(row.get("name") or ip, ip,
                                       row.get("ts") or "", row.get("text") or ""))
                n += 1
        self.lbl.configure(text="共 %d 条待发%s" % (
            n, "" if self.app.offline_on else "（离线消息已关闭，不会自动补发）"))

    def _sel(self) -> list[str]:
        return list(self.tv.selection())

    def _probe_flush(self, ips: list[str]):
        ips = [ip for ip in dict.fromkeys(ips) if ip]
        if not ips:
            return
        self.app._append_sys("正在确认 %d 个联系人是否在线…" % len(ips))

        def work():
            for ip in ips:
                if self.app.client and self.app.client.probe(ip, 1.2):
                    self.app.events.put(("flush", ip))
            self.app.events.put(("flush", None))

        threading.Thread(target=work, daemon=True, name="outbox-probe").start()

    def retry_all(self):
        self._probe_flush(list(self.app.outbox))

    def retry_selected(self):
        self._probe_flush([iid.split("|")[0] for iid in self._sel()])

    def delete_selected(self):
        sel = self._sel()
        if not sel:
            return
        drop: dict[str, set[int]] = {}
        for iid in sel:
            ip, idx = iid.split("|")
            drop.setdefault(ip, set()).add(int(idx))
        for ip, idxs in drop.items():
            rows = self.app.outbox.get(ip) or []
            keep = [r for i, r in enumerate(rows) if i not in idxs]
            if keep:
                self.app.outbox[ip] = keep
            else:
                self.app.outbox.pop(ip, None)
        save_outbox(self.app.outbox)
        self.app._fill_tree()
        self.reload()

    def clear_all(self):
        if not self.app.outbox:
            return
        if not messagebox.askyesno(APP_NAME, "确定清空全部离线消息？", parent=self):
            return
        self.app.outbox.clear()
        save_outbox(self.app.outbox)
        self.app._fill_tree()
        self.reload()


def feiq_pid():
    try:
        out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq FeiQ.exe", "/FO", "CSV"],
                             capture_output=True, text=True, encoding="mbcs",
                             errors="ignore",
                             creationflags=0x08000000, timeout=5).stdout
        for line in out.splitlines():
            m = re.search(r'"FeiQ\.exe","(\d+)"', line, re.I)
            if m:
                return int(m.group(1))
    except Exception:
        pass
    return None


def main() -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    app = FeiQApp()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())