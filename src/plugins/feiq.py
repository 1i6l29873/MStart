# -*- coding: utf-8 -*-
"""飞秋联动（内置小程序）。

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

APP_NAME = "飞秋联动"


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
        self.host = socket.gethostname() + "-VStart"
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

    def send_file(self, ip: str, path: Path) -> str:
        """优先原生 IPMsg 文件传输；端口被飞秋占用时返回 HTTP 链接。"""
        path = Path(path)
        if self.mode == "full":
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

    def _serve_file(self, conn: socket.socket, _addr):
        try:
            conn.settimeout(5)
            req = b""
            while b"\0" not in req and len(req) < 4096:
                chunk = conn.recv(1024)
                if not chunk:
                    return
                req += chunk
            line = req.split(b"\0")[0].decode(ENC, "ignore")
            parts = line.split(":", 5)
            if len(parts) >= 6:
                # 完整报文：...:96:packetNo:fileID:offset
                content = parts[5]
            else:
                content = line
            cparts = content.split(":")
            if len(cparts) < 3:
                return
            raw_fid = cparts[1]
            try:
                offset = int(cparts[2] or "0", 16)
            except ValueError:
                offset = 0
            path = self.files.get(raw_fid)
            if not path:
                try:
                    path = self.files.get(str(int(raw_fid, 16)))
                except ValueError:
                    path = None
            if not path:
                return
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
                          ("文件", self.send_file), ("聊天记录", self.show_history)):
            tk.Button(bar, text=text, width=9,
                      font=("Microsoft YaHei UI", 9), command=cmd).pack(side="left", padx=3)
        tk.Label(bar, text="Ctrl+Enter 发送", font=("Microsoft YaHei UI", 8),
                 fg="#808080").pack(side="right")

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
        self.status.configure(
            text="%s · 端口 %s · 在线 %d · 联系人 %d%s · 隐藏 %d" % (
                "完整模式" if self.mode == "full" else "兼容模式（飞秋占用 2425）",
                self.client.port if hasattr(self, "client") else "-",
                sum(1 for c in merged.values() if c.get("online")), count,
                ("（已合并 %d 条重复 IP）" % self.merged_count
                 if self.merged_count else ""),
                len(self.hidden)))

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