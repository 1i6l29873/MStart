# -*- coding: utf-8 -*-
"""与手机互传文件（内置小程序）。

电脑这边开一个局域网小网站，手机连同一个 WiFi，扫码就能用浏览器：
把手机里的照片/文件传到电脑，也能把电脑里的文件下载到手机，
还能把一段文字直接发到电脑剪贴板。

不需要装 App，不需要数据线，不经过任何服务器——只在局域网内直连。
"""
from __future__ import annotations

import html
import json
import os
import queue
import re
import shutil
import socket
import threading
import time
import tkinter as tk
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP = "手机互传"
DEFAULT_PORT = 8899
TEXT_EXT = (".txt", ".md", ".json", ".csv")
CLIP_NAME = "_电脑文字.txt"      # 电脑发给手机的文字，下划线开头不进文件列表


def _cfg_path() -> Path:
    import app_paths
    return Path(app_paths.config_dir()) / "phone.json"


def _load_cfg() -> dict:
    try:
        return json.loads(_cfg_path().read_text(encoding="utf-8"))
    except Exception:                              # noqa: BLE001
        return {}


def _save_cfg(d: dict) -> None:
    try:
        _cfg_path().write_text(json.dumps(d, ensure_ascii=False, indent=1),
                               encoding="utf-8")
    except Exception:                              # noqa: BLE001
        pass


def _clip_path() -> Path:
    """电脑发给手机的文字：存在程序自己的配置目录里。

    不放接收目录——「电脑→手机」只是分享，没理由为此在桌面新建一个文件夹。
    """
    return _cfg_path().parent / "phone_clip.txt"


def _default_dir() -> Path:
    """默认收件箱：使用者桌面上的「手机互传」。只算路径，不建目录。"""
    for base in (Path.home() / "Desktop", Path.home()):
        if base.is_dir():
            return base / "手机互传"
    return Path.cwd() / "手机互传"


def local_ips() -> list:
    """列出本机可用于局域网访问的 IPv4，带网卡名。虚拟网卡排后面。"""
    out = []
    try:
        import psutil
        for name, addrs in psutil.net_if_addrs().items():
            for a in addrs:
                if a.family == socket.AF_INET and a.address != "127.0.0.1":
                    out.append((name, a.address))
    except Exception:                              # noqa: BLE001
        pass
    if not out:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.connect(("8.8.8.8", 80))
            out.append(("默认", s.getsockname()[0]))
            s.close()
        except Exception:                          # noqa: BLE001
            out.append(("默认", "127.0.0.1"))

    def rank(item):
        name, ip = item
        bad = re.search(r"(vmware|virtualbox|hyper-v|vEthernet|loopback|tap|tun)",
                        name, re.I) or ip.startswith("192.168.56.")
        return (1 if bad else 0, name)

    out.sort(key=rank)
    return out


def human_size(n) -> str:
    try:
        n = float(n)
    except Exception:                              # noqa: BLE001
        return "-"
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%.0f %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "-"


def safe_name(name: str) -> str:
    """只留文件名部分，挡掉 ..\\ 之类的路径穿越。"""
    name = str(name or "").replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"|?*\x00-\x1f]', "_", name).strip(" .")
    return name or "未命名文件"


def safe_rel(rel: str) -> Path:
    """把手机传来的相对路径（相册/2024/a.jpg）拆成安全的多级路径。

    逐段清洗，丢掉空段、"." 和 ".."，挡掉盘符和路径穿越；
    清洗完什么都不剩就返回空 Path，调用方回退到顶层目录。
    """
    rel = str(rel or "").replace("\\", "/").strip("/")
    parts = []
    for seg in rel.split("/"):
        seg = seg.strip()
        if not seg or seg in (".", ".."):
            continue
        seg = seg.replace(":", "_")                 # C: 之类的盘符残留
        seg = re.sub(r'[<>:"|?*\x00-\x1f]', "_", seg).strip(" .")
        if seg:
            parts.append(seg[:120])
    return Path(*parts) if parts else Path()


def unique_path(folder: Path, name: str) -> Path:
    p = folder / name
    if not p.exists():
        return p
    stem, suf = p.stem, p.suffix
    for i in range(1, 9999):
        q = folder / ("%s(%d)%s" % (stem, i, suf))
        if not q.exists():
            return q
    return folder / ("%s_%d%s" % (stem, int(time.time()), suf))


# ---------------- HTTP 服务 ----------------

PAGE = """<!doctype html>
<html lang="zh-CN"><head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1,user-scalable=no">
<title>和电脑互传</title>
<style>
*{box-sizing:border-box;-webkit-tap-highlight-color:transparent}
body{margin:0;font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;background:#f2f4f8;color:#1f2430;padding-bottom:30px}
.hd{background:linear-gradient(135deg,#2b6cf0,#7b5cf0);color:#fff;padding:22px 18px 26px;border-radius:0 0 22px 22px}
.hd h1{margin:0 0 6px;font-size:21px}
.hd p{margin:0;font-size:13px;opacity:.85}
.wrap{padding:0 14px;margin-top:-14px}
.card{background:#fff;border-radius:16px;padding:16px;margin-bottom:14px;box-shadow:0 4px 16px rgba(28,40,80,.07)}
.card h2{margin:0 0 12px;font-size:15px;color:#3a4256;font-weight:600}
.up{display:block;border:2px dashed #b9c6e4;border-radius:14px;padding:26px 12px;text-align:center;color:#5a6b8c;background:#f8faff}
.up:active{background:#eef3ff;border-color:#7b9de8}
.up b{display:block;font-size:17px;color:#2b6cf0;margin-bottom:6px}
.up span{font-size:12px;color:#8a97ad}
input[type=file]{display:none}
.bar{height:6px;border-radius:4px;background:#e6eaf2;overflow:hidden;margin-top:10px;display:none}
.bar i{display:block;height:100%;width:0;background:linear-gradient(90deg,#2b6cf0,#7b5cf0);transition:width .2s}
.log{font-size:12px;color:#5a6b8c;margin-top:8px;min-height:16px}
li{list-style:none}
ul.files{margin:0;padding:0}
ul.files li{display:flex;align-items:center;gap:10px;padding:11px 0;border-bottom:1px solid #f0f2f7}
ul.files li:last-child{border-bottom:0}
.ic{width:34px;height:34px;border-radius:9px;background:#eef3ff;color:#2b6cf0;display:flex;align-items:center;justify-content:center;font-size:11px;font-weight:700;flex:none}
.meta{flex:1;min-width:0}
.nm{font-size:14px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.sz{font-size:11px;color:#98a2b4;margin-top:2px}
a.dl{flex:none;background:#2b6cf0;color:#fff;text-decoration:none;font-size:13px;padding:8px 14px;border-radius:9px}
a.dl:active{background:#1f55c9}
textarea{width:100%;min-height:78px;border:1px solid #dfe5f0;border-radius:11px;padding:10px;font-size:14px;font-family:inherit;resize:vertical}
button.send{margin-top:9px;width:100%;background:#2b6cf0;color:#fff;border:0;border-radius:11px;padding:12px;font-size:15px}
button.send:active{background:#1f55c9}
.empty{color:#a8b3c6;font-size:13px;text-align:center;padding:14px 0}
.sec{display:flex;align-items:center;gap:10px;margin:18px 4px 10px}
.sec b{font-size:17px;color:#1f2b45;letter-spacing:1px;white-space:nowrap}
.sec b em{color:#2b6cf0;font-style:normal;margin:0 3px}
.sec .ln{flex:1;height:2px;border-radius:2px;background:linear-gradient(90deg,#c2d2f5,rgba(194,210,245,0))}
.gap{height:0;border-top:2px dashed #d5dced;margin:22px 6px 2px}
.sub{display:flex;align-items:center;gap:7px;margin:14px 8px 7px;font-size:13px;color:#42506b;font-weight:600;letter-spacing:1px}
.sub:before{content:"";width:3px;height:13px;border-radius:2px;background:#2b6cf0}
</style></head><body>
<div class="hd"><h1>和电脑互传</h1><p>__HOST__ · 同一 WiFi 下直接传，不上传云端</p></div>
<div class="wrap">
  <div class="sec"><b>手机 <em>→</em> 电脑</b><span class="ln"></span></div>

  <div class="sub">文件</div>
  <div class="card">
    <h2>把文件发到电脑</h2>
    <label class="up" for="f"><b>点这里选文件</b><span>照片、视频、文档都行，可以多选</span></label>
    <input id="f" type="file" multiple>
    <label class="up" for="fd" style="margin-top:10px"><b>传整个文件夹</b><span>里面的子目录会原样保留到电脑</span></label>
    <input id="fd" type="file" webkitdirectory multiple>
    <div class="bar" id="bar"><i id="bari"></i></div>
    <div class="log" id="log"></div>
  </div>

  <div class="sub">文字</div>
  <div class="card">
    <h2>发一段文字到电脑剪贴板</h2>
    <textarea id="tx" placeholder="粘贴或输入文字，点下面按钮，电脑那边就能直接粘贴"></textarea>
    <button class="send" id="send">发送到电脑</button>
    <div class="log" id="tlog"></div>
  </div>

  <div class="gap"></div>
  <div class="sec"><b>电脑 <em>→</em> 手机</b><span class="ln"></span></div>

  <div class="sub">文件</div>
  <div class="card" id="xbox" style="display:none">
    <h2>电脑分享给你的文件 <span style="font-weight:400;color:#98a2b4;font-size:12px">不占电脑空间，直接读原位置</span></h2>
    <ul class="files" id="xlist"></ul>
  </div>
  <div class="card" id="xempty">
    <h2>电脑分享给你的文件</h2>
    <div class="empty">电脑那边还没分享文件</div>
  </div>

  <div class="sub">文字</div>
  <div class="card" id="cbox" style="display:none">
    <h2>电脑发来的文字 <span id="ctime" style="font-weight:400;color:#98a2b4;font-size:12px"></span></h2>
    <textarea id="ctext" readonly onclick="this.select()"></textarea>
    <button class="send" id="ccopy">复制这段文字</button>
    <div class="log" id="clog"></div>
  </div>
  <div class="card" id="cempty">
    <h2>电脑发来的文字</h2>
    <div class="empty">电脑那边还没发文字</div>
  </div>
</div>
<script>
const bar=document.getElementById('bar'),bari=document.getElementById('bari'),log=document.getElementById('log');
function sz(n){const u=['B','KB','MB','GB'];let i=0;n=Number(n)||0;while(n>=1024&&i<3){n/=1024;i++}return (i?n.toFixed(1):n)+' '+u[i]}
async function uploadAll(list, withRel){
  if(!list.length)return;
  bar.style.display='block'; bari.style.width='0'; let done=0;
  for(const f of list){
    const rel=withRel?(f.webkitRelativePath||f.name):'';
    log.textContent='正在传 '+rel+' …';
    await new Promise(res=>{
      const x=new XMLHttpRequest();
      let u='/upload?name='+encodeURIComponent(f.name);
      if(rel)u+='&rel='+encodeURIComponent(rel);
      x.open('POST',u);
      x.setRequestHeader('Content-Type','application/octet-stream');
      x.upload.onprogress=ev=>{if(ev.lengthComputable){
        bari.style.width=(((done+ev.loaded/ev.total)/list.length)*100).toFixed(1)+'%';}};
      x.onload=()=>{done++; log.textContent=done+'/'+list.length+' 传完';res()};
      x.onerror=()=>{log.textContent='传失败：'+rel;res()};
      x.send(f);
    });
  }
  bari.style.width='100%';
  log.textContent='全部完成，传了 '+list.length+' 个文件';
  setTimeout(()=>{bar.style.display='none';bari.style.width='0'},1200);
}
document.getElementById('f').onchange=async e=>{
  const fs=[...e.target.files]; e.target.value=''; await uploadAll(fs,false);
};
document.getElementById('fd').onchange=async e=>{
  const fs=[...e.target.files]; e.target.value=''; await uploadAll(fs,true);
};
document.getElementById('send').onclick=async()=>{
  const t=document.getElementById('tx').value;
  if(!t.trim())return;
  await fetch('/text',{method:'POST',body:t});
  document.getElementById('tlog').textContent='已发到电脑剪贴板';
  document.getElementById('tx').value='';
  setTimeout(()=>document.getElementById('tlog').textContent='',2500);
};
async function refreshX(){
  try{
    const r=await fetch('/extra',{cache:'no-store'});
    const d=await r.json();
    const box=document.getElementById('xbox'), ul=document.getElementById('xlist'),
        empty=document.getElementById('xempty');
    if(!d.files||!d.files.length){box.style.display='none';empty.style.display='block';return}
    box.style.display='block'; empty.style.display='none';
    ul.innerHTML=d.files.map(f=>`<li><div class="ic">${(f.name.split('.').pop()||'?').slice(0,4).toUpperCase()}</div>
      <div class="meta"><div class="nm">${f.name.replace(/[<>&]/g,c=>({'<':'&lt;','>':'&gt;','&':'&amp;'}[c]))}</div>
      <div class="sz">${sz(f.size)} · ${f.time}</div></div>
      <a class="dl" href="/xdl?i=${f.i}">下载</a></li>`).join('');
  }catch(e){}
}
refreshX(); setInterval(refreshX,5000);
async function refreshC(){
  try{
    const r=await fetch('/ctext',{cache:'no-store'});
    const d=await r.json();
    const box=document.getElementById('cbox'), cempty=document.getElementById('cempty');
    if(!d.text){box.style.display='none';cempty.style.display='block';return}
    box.style.display='block'; cempty.style.display='none';
    const t=document.getElementById('ctext');
    if(t.value!==d.text){t.value=d.text}
    document.getElementById('ctime').textContent=d.time||'';
  }catch(e){}
}
document.getElementById('ccopy').onclick=async()=>{
  const t=document.getElementById('ctext'), log=document.getElementById('clog');
  try{ await navigator.clipboard.writeText(t.value); log.textContent='已复制，去聊天框粘一下吧'; }
  catch(e){
    t.focus(); t.select();
    try{ document.execCommand('copy'); log.textContent='已复制'; }
    catch(e2){ log.textContent='复制不了的话，长按上面的文字全选再复制'; }
  }
  setTimeout(()=>log.textContent='',3000);
};
refreshC(); setInterval(refreshC,4000);
</script></body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    server_version = "MStartPhone/1.0"
    app = None                       # 由 LanServer 注入

    def log_message(self, fmt, *args):              # noqa: A003
        pass                                        # 静音，别刷控制台

    # ---- 工具 ----
    def _send(self, code: int, body: bytes, ctype: str, extra=None):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:                           # noqa: BLE001
            pass

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"),
                   "application/json; charset=utf-8")

    def _folder(self) -> Path:
        return Path(self.app.shared_dir)

    def _target(self) -> Path:
        """按 ?n= 取文件，且必须在共享目录内。"""
        q = urllib.parse.urlparse(self.path).query
        name = urllib.parse.parse_qs(q).get("n", [""])[0]
        name = safe_name(name)
        p = self._folder() / name
        try:
            p.resolve().relative_to(self._folder().resolve())
        except Exception:                           # noqa: BLE001
            return None
        return p

    # ---- 路由 ----
    def do_GET(self):                              # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        if path in ("/", "/index.html"):
            page = PAGE.replace("__HOST__", html.escape(self.app.ip))
            self._send(200, page.encode("utf-8"), "text/html; charset=utf-8")
        elif path == "/ctext":
            text, ts = "", ""
            # 新位置优先；旧版写在接收目录里的那个文件也读得出来
            for p in (_clip_path(), self._folder() / CLIP_NAME):
                try:
                    if p.is_file():
                        text = p.read_text(encoding="utf-8", errors="ignore")
                        ts = time.strftime("%H:%M", time.localtime(p.stat().st_mtime))
                        break
                except Exception:                   # noqa: BLE001
                    continue
            self._json({"text": text, "time": ts})
        elif path == "/dl":
            self._download()
        elif path == "/extra":
            self._json({"files": self.app.share_json()})
        elif path == "/xdl":
            self._xdownload()
        elif path == "/favicon.ico":
            self._send(404, b"", "image/x-icon")
        else:
            self._send(404, "没这个页面".encode("utf-8"), "text/plain; charset=utf-8")

    def do_POST(self):                             # noqa: N802
        path = urllib.parse.urlparse(self.path).path
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except Exception:                           # noqa: BLE001
            length = 0
        if path == "/upload":
            self._upload(length)
        elif path == "/text":
            raw = self.rfile.read(min(length, 2 * 1024 * 1024)) if length else b""
            try:
                text = raw.decode("utf-8")
            except Exception:                       # noqa: BLE001
                text = raw.decode("gbk", "ignore")
            self.app.on_text(text)
            self._json({"ok": True})
        elif path == "/del":
            p = self._target()
            if p and p.is_file():
                try:
                    p.unlink()
                    self.app.log("手机删除了 %s" % p.name)
                except Exception as exc:            # noqa: BLE001
                    return self._json({"ok": False, "err": str(exc)}, 500)
            self._json({"ok": True})
        else:
            self._send(404, b"", "text/plain")

    # ---- 上传 ----
    def _upload(self, length: int):
        q = urllib.parse.urlparse(self.path).query
        qs = urllib.parse.parse_qs(q)
        raw_name = qs.get("name", [""])[0]
        raw_rel = qs.get("rel", [""])[0]
        rel = safe_rel(urllib.parse.unquote(raw_rel))
        folder = self._folder()
        # 手机传整个文件夹时，按原来的目录结构落盘；单个文件就落在顶层
        if rel and rel.name:
            target = folder / rel.parent
            name = safe_name(rel.name)
            shown = "/".join(rel.parts)
        else:
            target = folder
            name = safe_name(urllib.parse.unquote(raw_name))
            shown = name
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return self._json({"ok": False, "err": "建不了目录：%s" % exc}, 500)
        dest = unique_path(target, name)
        tmp = dest.with_suffix(dest.suffix + ".part")
        got = 0
        try:
            with open(tmp, "wb") as f:
                remain = length
                while remain > 0:
                    chunk = self.rfile.read(min(262144, remain))
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    remain -= len(chunk)
            tmp.replace(dest)
        except Exception as exc:                    # noqa: BLE001
            try:
                tmp.unlink()
            except OSError:
                pass
            self.app.log("上传失败 %s：%s" % (shown, exc))
            return self._json({"ok": False, "err": str(exc)}, 500)
        self.app.log("手机传来 %s（%s）" % (shown, human_size(got)))
        self._json({"ok": True, "name": shown, "size": got})

    # ---- 下载 ----
    def _download(self):
        p = self._target()
        if not p or not p.is_file():
            return self._send(404, "文件不在了".encode("utf-8"),
                              "text/plain; charset=utf-8")
        size = p.stat().st_size
        quoted = urllib.parse.quote(p.name)
        self.send_response(200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Content-Length", str(size))
        self.send_header("Content-Disposition",
                         "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                         % (quoted, quoted))
        self.end_headers()
        try:
            with open(p, "rb") as f:
                while True:
                    buf = f.read(262144)
                    if not buf:
                        break
                    self.wfile.write(buf)
            self.app.log("手机取走 %s（%s）" % (p.name, human_size(size)))
        except Exception:                           # noqa: BLE001
            pass

    def _xdownload(self):
        """按清单索引下载电脑上的原文件（不复制），支持 Range 以便手机拖动进度。"""
        q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
        try:
            idx = int(q.get("i", ["-1"])[0])
        except Exception:                           # noqa: BLE001
            idx = -1
        lst = self.app.share
        if not (0 <= idx < len(lst)):
            return self._send(404, "这个文件已经不在清单里了".encode("utf-8"),
                              "text/plain; charset=utf-8")
        p = Path(lst[idx])
        if not p.is_file():
            return self._send(404, "原文件被移走或删掉了".encode("utf-8"),
                              "text/plain; charset=utf-8")
        size = p.stat().st_size
        start, end, code = 0, size - 1, 200
        rng = self.headers.get("Range") or ""
        if rng.startswith("bytes=") and size > 0:
            part = rng[6:].split(",")[0]
            a, _, b = part.partition("-")
            try:
                if a:
                    start = int(a)
                    end = int(b) if b else size - 1
                else:
                    start = max(0, size - int(b))
                    end = size - 1
            except Exception:                       # noqa: BLE001
                start, end = 0, size - 1
            start = max(0, min(start, size - 1))
            end = max(start, min(end, size - 1))
            code = 206
        quoted = urllib.parse.quote(p.name)
        self.send_response(code)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(max(0, end - start + 1)))
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Disposition",
                         "attachment; filename=\"%s\"; filename*=UTF-8''%s"
                         % (quoted, quoted))
        self.end_headers()
        try:
            with open(p, "rb") as f:
                f.seek(start)
                remain = max(0, end - start + 1)
                while remain > 0:
                    buf = f.read(min(262144, remain))
                    if not buf:
                        break
                    self.wfile.write(buf)
                    remain -= len(buf)
            if code == 200:
                self.app.log("手机取走分享的 %s（%s）" % (p.name, human_size(size)))
        except Exception:                           # noqa: BLE001
            pass


class LanServer:
    def __init__(self, app):
        self.app = app
        self.httpd = None
        self.thread = None
        self.port = 0

    @property
    def running(self) -> bool:
        return self.httpd is not None

    def start(self, ip: str, port: int) -> None:
        handler = type("H", (_Handler,), {"app": self.app})
        self.httpd = ThreadingHTTPServer((ip, port), handler)  # 0.0.0.0 才接手机
        self.httpd.daemon_threads = True
        self.port = port
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.3}, daemon=True)
        self.thread.start()

    def stop(self) -> None:
        if self.httpd:
            try:
                self.httpd.shutdown()
                self.httpd.server_close()
            except Exception:                       # noqa: BLE001
                pass
        self.httpd = None
        self.thread = None


# ---------------- 拖放（把文件拖进窗口就是发给手机） ----------------

def enable_drop(widget: tk.Misc, ctx: dict) -> None:
    import ctypes
    from ctypes import wintypes as wt
    try:
        raw = widget.winfo_id()
        child = int(raw, 16) if isinstance(raw, str) else int(raw)
        user32 = ctypes.windll.user32
        top = child
        for _ in range(8):
            parent = user32.GetParent(top)
            if not parent:
                break
            top = parent
        ctx["hwnd"] = top
        shell32 = ctypes.windll.shell32
        shell32.DragAcceptFiles(wt.HWND(top), True)
        shell32.DragQueryFileW.restype = wt.UINT
        shell32.DragQueryFileW.argtypes = None
        shell32.DragFinish.argtypes = None

        LRESULT = getattr(wt, "LRESULT", ctypes.c_ssize_t)
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        def wndproc(h, msg, wp, lp):
            if msg == 0x0233:                      # WM_DROPFILES
                try:
                    hdrop = wt.HANDLE(wp)
                    n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                    files = []
                    for i in range(n):
                        length = shell32.DragQueryFileW(hdrop, i, None, 0)
                        buf = ctypes.create_unicode_buffer(length + 1)
                        shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                        files.append(buf.value)
                    shell32.DragFinish(hdrop)
                    ctx["queue"].extend(files)
                except Exception:                  # noqa: BLE001
                    pass
                return 0
            return user32.CallWindowProcW(ctx["old"], h, msg, wp, lp)

        ctx["ref"] = WNDPROC(wndproc)
        user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.CallWindowProcW.argtypes = [ctypes.c_ssize_t, wt.HWND,
                                           wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.CallWindowProcW.restype = LRESULT
        ctx["old"] = user32.SetWindowLongPtrW(
            wt.HWND(top), -4, ctypes.cast(ctx["ref"], ctypes.c_void_p))
        ctx["ok"] = True
    except Exception:                              # noqa: BLE001
        ctx["ok"] = False


# ---------------- 界面 ----------------

class PhoneApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.cfg = _load_cfg()
        self.shared_dir = str(self.cfg.get("shared_dir") or "")
        self._first_time = False
        if not self.shared_dir or not Path(self.shared_dir).is_dir():
            # 没配过：给个默认路径，但不主动建文件夹——真收到文件时才建
            self.shared_dir = str(_default_dir())
            self._first_time = True
        self.ip = ""
        self.server = LanServer(self)
        self.msgs: "queue.Queue" = queue.Queue()
        self._qr_ref = None
        self._ips = local_ips()
        # 分享清单：只记路径，不复制文件
        self.share: list = []
        for s in (self.cfg.get("share") or []):
            try:
                p = Path(s)
                if p.is_file():
                    self.share.append(p)
            except Exception:                        # noqa: BLE001
                pass

        root.title(APP)
        root.geometry("900x748")
        root.minsize(800, 620)
        F = ("Microsoft YaHei", 9)
        FB = ("Microsoft YaHei", 10, "bold")
        FS = ("Microsoft YaHei", 8)
        self.F, self.FB, self.FS = F, FB, FS

        head = ttk.Frame(root, padding=(12, 10, 12, 4))
        head.pack(fill="x")
        ttk.Label(head, text="与手机互传文件", font=("Microsoft YaHei", 14, "bold")).pack(side="left")
        ttk.Label(head, text="手机连同一个 WiFi，扫码即用，不装 App、不过云端",
                  font=FS, foreground="#888888").pack(side="left", padx=(10, 0))

        body = ttk.Frame(root, padding=(12, 4, 12, 4))
        body.pack(fill="x")

        # 左：二维码
        left = ttk.Frame(body, width=215)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.lb_qrtip = ttk.Label(left, text="手机扫码打开", font=FS,
                                  foreground="#666666")
        self.lb_qrtip.pack(pady=(4, 4))
        self.qr_wrap = tk.Frame(left, width=182, height=182, bg="#ffffff",
                                highlightbackground="#ccd3e0", highlightthickness=1)
        self.qr_wrap.pack()
        self.qr_wrap.pack_propagate(False)
        self.qr_box = tk.Label(self.qr_wrap, bg="#ffffff",
                               text="未启动", fg="#9aa5b6",
                               font=("Microsoft YaHei", 9))
        self.qr_box.pack(fill="both", expand=True)

        # 右：控制
        right = ttk.Frame(body)
        right.pack(side="left", fill="both", expand=True, padx=(14, 0))

        st = ttk.Frame(right)
        st.pack(fill="x")
        self.lb_state = ttk.Label(st, text="● 未启动", font=FB, foreground="#b03030")
        self.lb_state.pack(side="left")
        self.lb_url = ttk.Label(st, text="", font=("Consolas", 12),
                                foreground="#1d4ed8")
        self.lb_url.pack(side="left", padx=(10, 0))

        row = ttk.Frame(right)
        row.pack(fill="x", pady=(10, 0))
        ttk.Label(row, text="网卡", font=F).pack(side="left")
        ips = ["%s  %s" % (n, ip) for n, ip in self._ips]
        self.cb_ip = ttk.Combobox(row, width=30, state="readonly", values=ips)
        if ips:
            self.cb_ip.current(0)
        self.cb_ip.pack(side="left", padx=(4, 12))
        ttk.Label(row, text="端口", font=F).pack(side="left")
        self.e_port = ttk.Entry(row, width=7, font=F)
        self.e_port.insert(0, str(self.cfg.get("port") or DEFAULT_PORT))
        self.e_port.pack(side="left", padx=(4, 12))

        btn = ttk.Frame(right)
        btn.pack(fill="x", pady=(10, 0))
        self.btn_start = ttk.Button(btn, text="启动服务", width=12, command=self.do_start)
        self.btn_start.pack(side="left")
        self.btn_stop = ttk.Button(btn, text="停止", width=8, command=self.do_stop,
                                   state="disabled")
        self.btn_stop.pack(side="left", padx=6)
        ttk.Button(btn, text="复制地址", width=10,
                   command=self.copy_url).pack(side="left", padx=6)
        ttk.Button(btn, text="电脑上打开", width=11,
                   command=self.open_local).pack(side="left")

        tip = ttk.Label(right,
                        text="用法：① 手机连上同一个 WiFi（别用 4G/5G） ② 扫码打开网页 "
                             "③ 在手机里选文件或整个文件夹传过来，或点列表右侧下载。\n"
                             "电脑这边按「选文件…」挑文件，或者直接把文件拖进这个窗口，"
                             "手机上刷新就能看到。",
                        font=FS, foreground="#7a8598", wraplength=520, justify="left")
        tip.pack(fill="x", pady=(12, 0))

        # ===== 手机 → 电脑 =====
        self._sec(root, "手机 → 电脑", "照片、文件、整个文件夹都能传，存进下面这个目录")

        mid = ttk.Frame(root, padding=(12, 2, 12, 2))
        mid.pack(fill="x")
        ttk.Label(mid, text="保存到", font=F).pack(side="left")
        self.lb_dir = ttk.Label(mid, text=self.shared_dir, font=FS,
                                foreground="#1d4ed8", width=52, anchor="w")
        self.lb_dir.pack(side="left", padx=(8, 8))
        ttk.Button(mid, text="选择目录…", width=11,
                   command=self.pick_dir).pack(side="left")
        ttk.Button(mid, text="打开", width=6, command=self.open_dir).pack(side="left", padx=6)
        self.lb_cnt = ttk.Label(mid, text="", font=FS, foreground="#888888")
        self.lb_cnt.pack(side="left", padx=(8, 0))

        # ===== 电脑 → 手机 =====
        self._sec(root, "电脑 → 手机", "只记住路径，不复制、不占空间；手机页面下部能看到并下载")

        give = ttk.Frame(root, padding=(12, 2, 12, 2))
        give.pack(fill="x")
        ttk.Button(give, text="选文件…", width=9,
                   command=self.add_files).pack(side="left")
        ttk.Button(give, text="选文件夹…", width=11,
                   command=self.add_folder).pack(side="left", padx=6)
        ttk.Label(give, text="也可以直接把文件 / 文件夹拖进这个窗口",
                  font=FS, foreground="#7a8598").pack(side="left", padx=(6, 0))

        # 发文字到手机
        clipf = ttk.Frame(root, padding=(12, 4, 12, 0))
        clipf.pack(fill="x")
        crow = ttk.Frame(clipf)
        crow.pack(fill="x")
        self.t_clip = tk.Text(crow, height=2, font=("Microsoft YaHei", 9), wrap="word",
                              relief="solid", bd=1, background="#ffffff")
        self.t_clip.pack(side="left", fill="both", expand=True)
        ttk.Button(crow, text="发文字到手机", width=12,
                   command=self.send_text).pack(side="left", padx=(8, 0), fill="y")

        # 下半区：左分享清单 / 右传输记录
        low = ttk.Frame(root, padding=(12, 4, 12, 0))
        ttk.Separator(root, orient="horizontal").pack(fill="x", padx=12, pady=(4, 0))

        sharef = ttk.Frame(low)
        sharef.pack(side="left", fill="both", expand=True)
        sh = ttk.Frame(sharef)
        sh.pack(fill="x")
        ttk.Label(sh, text="正在分享给手机（按原路径发送，不复制）",
                  font=FS, foreground="#666666").pack(side="left")
        ttk.Button(sh, text="移除", width=6,
                   command=self.share_remove).pack(side="right")
        ttk.Button(sh, text="清空", width=6,
                   command=self.share_clear).pack(side="right", padx=4)
        tvw = ttk.Frame(sharef)
        tvw.pack(fill="both", expand=True, pady=(2, 0))
        self.tv = ttk.Treeview(tvw, columns=("nm", "sz"), show="headings",
                               height=6, selectmode="extended")
        self.tv.heading("nm", text="文件")
        self.tv.heading("sz", text="大小")
        self.tv.column("nm", width=210, anchor="w", stretch=True)
        self.tv.column("sz", width=72, anchor="e", stretch=False)
        self.tv.column("#0", width=0, stretch=False)
        sbt = ttk.Scrollbar(tvw, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sbt.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sbt.pack(side="right", fill="y")
        self.tv.bind("<Delete>", lambda e: self.share_remove())

        logf = ttk.Frame(low)
        logf.pack(side="left", fill="both", expand=True, padx=(12, 0))
        ttk.Label(logf, text="传输记录", font=FS, foreground="#666666").pack(anchor="w")
        self.txt = tk.Text(logf, height=6, font=("Microsoft YaHei", 9), wrap="none",
                           background="#fbfcfe", relief="flat")
        sb = ttk.Scrollbar(logf, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        bar = ttk.Frame(root, padding=(12, 6, 12, 8))
        bar.pack(side="bottom", fill="x")
        ttk.Button(bar, text="刷新文件数", width=11, command=self.refresh_count).pack(side="left")
        ttk.Button(bar, text="打开保存目录", width=13, command=self.open_dir).pack(side="left", padx=6)
        self.lb_hint = ttk.Label(bar, text="手机传来的文件存上面目录；左边是分享给手机的文件",
                                 font=FS, foreground="#888888")
        self.lb_hint.pack(side="left", padx=(10, 0))
        low.pack(fill="both", expand=True, before=bar)

        self.refresh_count()
        self.refresh_share()
        self._drop = {"queue": [], "hwnd": 0, "old": None, "ref": None, "ok": False}
        self.root.after(300, self._drain)
        self.root.after(700, self._setup_drop)
        self.root.after(1200, self._watch_drop)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        # 第一次用先问存哪儿；然后自动把服务起起来（端口撞了自动往后挪）
        self.root.after(400, self._boot)

    @staticmethod
    def _sec(parent, title: str, note: str = "") -> None:
        """分区标题 + 分隔线。"""
        f = ttk.Frame(parent, padding=(12, 9, 12, 0))
        f.pack(fill="x")
        ttk.Label(f, text=title, font=("Microsoft YaHei", 12, "bold"),
                  foreground="#1d4ed8").pack(side="left")
        if note:
            ttk.Label(f, text=note, font=("Microsoft YaHei", 8),
                      foreground="#9aa5b6").pack(side="left", padx=(10, 0))
        ttk.Separator(parent, orient="horizontal").pack(fill="x", padx=12, pady=(3, 3))

    def _boot(self) -> None:
        if self._first_time and not self.cfg.get("dir_asked"):
            self.cfg["dir_asked"] = True
            if messagebox.askyesno(
                    APP,
                    "放手机传来的文件，用哪个文件夹？\n\n"
                    "点「是」自己选一个（推荐选「下载」或某个盘里现成的目录）；\n"
                    "点「否」就用默认的：%s" % self.shared_dir,
                    parent=self.root):
                d = filedialog.askdirectory(parent=self.root, title="选一个文件夹保存手机传来的文件",
                                            initialdir=self.shared_dir or str(Path.home()))
                if d:
                    self.shared_dir = d
            self.cfg["shared_dir"] = self.shared_dir
            _save_cfg(self.cfg)
            self.lb_dir.configure(text=self.shared_dir)
            self.refresh_count()
        self.do_start(auto=True)

    # ---- 拖放：把电脑上的文件放进共享目录，手机立刻能看到 ----
    def _setup_drop(self) -> None:
        enable_drop(self.root, self._drop)

    def _watch_drop(self) -> None:
        files = list(self._drop.get("queue") or [])
        self._drop["queue"] = []
        if files:
            plain = []
            for f in files:
                src = Path(f)
                if src.is_dir():                    # 拖进来的是文件夹：里面的文件都加进清单
                    self._scan_folder(src)
                elif src.is_file():
                    plain.append(src)
            if plain:
                self.share_add(plain)
        self.root.after(700, self._watch_drop)

    # ---- 服务 ----
    def _cur_ip(self) -> str:
        idx = self.cb_ip.current()
        if 0 <= idx < len(self._ips):
            return self._ips[idx][1]
        return self._ips[0][1] if self._ips else "127.0.0.1"

    def _cur_port(self) -> int:
        try:
            p = int(self.e_port.get().strip())
            return p if 0 < p < 65536 else DEFAULT_PORT
        except Exception:                          # noqa: BLE001
            return DEFAULT_PORT

    @staticmethod
    def _free(port: int) -> bool:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        try:
            s.bind(("0.0.0.0", port))
            return True
        except OSError:
            return False
        finally:
            s.close()

    def do_start(self, auto: bool = False) -> None:
        """auto=True 是打开窗口时自动起的：端口撞了就往后找，不弹框打扰。"""
        if self.server.running:
            return
        port = self._cur_port()
        if not self._free(port):
            if not auto:
                messagebox.showwarning(APP, "端口 %d 已被占用，换一个（比如 %d）。"
                                       % (port, port + 1), parent=self.root)
                return
            found = 0
            for q in range(port + 1, port + 20):
                if self._free(q):
                    found = q
                    break
            if not found:
                self.lb_state.configure(text="● 端口都被占了", foreground="#b03030")
                return
            port = found
            self.e_port.delete(0, "end")
            self.e_port.insert(0, str(port))
        try:
            self.server.start("0.0.0.0", port)
        except Exception as exc:                   # noqa: BLE001
            if not auto:
                messagebox.showerror(APP, "启动失败：%s" % exc, parent=self.root)
            return
        self.ip = ip = self._cur_ip()
        url = "http://%s:%d/" % (ip, port)
        self.cfg["port"] = port
        self.cfg["shared_dir"] = self.shared_dir
        _save_cfg(self.cfg)
        self.lb_state.configure(text="● 运行中", foreground="#127a35")
        self.lb_url.configure(text=url)
        self.btn_start.configure(state="disabled")
        self.btn_stop.configure(state="normal")
        self.log("服务已启动：%s" % url)
        self.show_qr(url)

    def do_stop(self) -> None:
        self.server.stop()
        self.lb_state.configure(text="● 已停止", foreground="#b03030")
        self.lb_url.configure(text="")
        self.btn_start.configure(state="normal")
        self.btn_stop.configure(state="disabled")
        self.qr_box.configure(image="", text="已停止", fg="#9aa5b6")
        self._qr_ref = None
        self.log("服务已停止")

    def show_qr(self, url: str) -> None:
        """二维码不做平滑缩放——插值会把方块边缘糊掉，手机就扫不出来。

        直接用 box_size 控大小，四周留 4 格静区（border=4），少一格都难扫。
        """
        try:
            import qrcode
            from PIL import Image, ImageTk
            qr = qrcode.QRCode(border=4, box_size=5,
                               error_correction=qrcode.constants.ERROR_CORRECT_M)
            qr.add_data(url)
            qr.make(fit=True)
            img = qr.make_image(fill_color="black", back_color="white").convert("RGB")
            side = img.size[0]
            # 只允许整数倍缩小（像素对齐），绝不双线性插值
            while side > 210:
                img = img.resize((side // 2, side // 2), Image.NEAREST)
                side = img.size[0]
            self._qr_ref = ImageTk.PhotoImage(img)
            self.qr_wrap.configure(width=side + 8, height=side + 8)
            self.qr_box.configure(image=self._qr_ref, text="")
        except Exception as exc:                   # noqa: BLE001
            self.qr_box.configure(image="", text="二维码没生成：\n%s" % str(exc)[:40],
                                  fg="#b03030")

    def copy_url(self) -> None:
        if not self.server.running:
            return
        url = "http://%s:%d/" % (self.ip, self.server.port)
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.log("地址已复制：%s" % url)

    def open_local(self) -> None:
        if not self.server.running:
            return
        import webbrowser
        webbrowser.open("http://127.0.0.1:%d/" % self.server.port)

    # ---- 保存目录 ----
    def pick_dir(self) -> None:
        start = Path(self.shared_dir)
        while not start.is_dir() and start.parent != start:
            start = start.parent
        d = filedialog.askdirectory(parent=self.root, title="选一个文件夹保存手机传来的文件",
                                    initialdir=str(start))
        if not d:
            return
        self.shared_dir = str(Path(d))
        self.cfg["shared_dir"] = self.shared_dir
        self.cfg["dir_asked"] = True
        _save_cfg(self.cfg)
        self.lb_dir.configure(text=self.shared_dir)
        self.refresh_count()
        self.log("保存目录改为：%s" % self.shared_dir)

    def open_dir(self) -> None:
        try:
            Path(self.shared_dir).mkdir(parents=True, exist_ok=True)
            os.startfile(self.shared_dir)           # noqa: S606
        except Exception as exc:                    # noqa: BLE001
            messagebox.showerror(APP, str(exc), parent=self.root)

    def refresh_count(self) -> None:
        folder = Path(self.shared_dir)
        if not folder.is_dir():
            self.lb_cnt.configure(text="共 0 个文件（还没用过，真收到文件才建）")
            return
        try:
            files = [p for p in folder.rglob("*") if p.is_file()]
            sub = len([p for p in folder.iterdir() if p.is_dir()])
            self.lb_cnt.configure(text="共 %d 个文件%s" % (len(files), "（含 %d 个子文件夹）" % sub if sub else ""))
        except Exception:                            # noqa: BLE001
            self.lb_cnt.configure(text="读不到目录")

    # ---- 分享给手机：只记路径，不复制文件 ----
    def refresh_share(self) -> None:
        try:
            self.tv.delete(*self.tv.get_children())
        except Exception:                            # noqa: BLE001
            pass
        gone = 0
        for i, p in enumerate(self.share):
            try:
                st = p.stat()
                size = human_size(st.st_size)
            except OSError:
                size = "原文件不在了"
                gone += 1
            try:
                self.tv.insert("", "end", iid=str(i), values=(p.name, size))
            except Exception:                        # noqa: BLE001
                pass
        if not self.share:
            self.lb_hint.configure(text="还没分享文件：点「选文件…」或直接把文件拖进窗口")
        elif gone:
            self.lb_hint.configure(text="有 %d 个原文件被移走了，手机上会提示取不到" % gone)

    def _save_share(self) -> None:
        self.cfg["share"] = [str(p) for p in self.share]
        _save_cfg(self.cfg)

    def share_add(self, paths: list) -> None:
        have = set()
        for p in self.share:
            try:
                have.add(str(p.resolve()).lower())
            except OSError:
                have.add(str(p).lower())
        added = skipped = 0
        for p in paths:
            try:
                if not p.is_file():
                    continue
                key = str(p.resolve()).lower()
            except OSError:
                continue
            if key in have:
                skipped += 1
                continue
            if len(self.share) >= 500:
                self.log("分享清单最多 500 个文件，多的没加进去")
                break
            self.share.append(p)
            have.add(key)
            added += 1
        if added:
            self._save_share()
            self.refresh_share()
            self.txt.insert("end", "[%s] 分享了 %d 个文件（不复制，手机直接读原位置）\n"
                            % (time.strftime("%H:%M:%S"), added))
            self.txt.see("end")
            self.lb_hint.configure(text="已分享 %d 个，手机上刷新就能看到" % added)
        elif skipped:
            self.lb_hint.configure(text="这些已经在分享清单里了")

    def share_remove(self) -> None:
        sel = list(self.tv.selection())
        if not sel:
            self.lb_hint.configure(text="先在左边的清单里点一下要移除的文件")
            return
        idx = sorted((int(i) for i in sel), reverse=True)
        for i in idx:
            if 0 <= i < len(self.share):
                self.share.pop(i)
        self._save_share()
        self.refresh_share()
        self.log("从分享清单移除了 %d 个" % len(idx))

    def share_clear(self) -> None:
        if not self.share:
            return
        if not messagebox.askyesno(APP, "清空分享清单？（手机就看不到这些文件了，原文件不动）",
                                   parent=self.root):
            return
        self.share = []
        self._save_share()
        self.refresh_share()
        self.log("分享清单已清空")

    def share_json(self) -> list:
        out = []
        for i, p in enumerate(self.share):
            try:
                st = p.stat()
            except OSError:
                continue
            out.append({"i": i, "name": p.name, "size": st.st_size,
                        "dir": str(p.parent),
                        "time": time.strftime("%m-%d %H:%M", time.localtime(st.st_mtime))})
        return out

    def add_files(self) -> None:
        paths = filedialog.askopenfilenames(parent=self.root, title="选要发到手机的文件",
                                            initialdir=str(Path.home()))
        if not paths:
            return
        self.share_add([Path(p) for p in paths])

    def add_folder(self) -> None:
        d = filedialog.askdirectory(parent=self.root, title="选要发到手机的文件夹",
                                    mustexist=True)
        if not d:
            return
        self._scan_folder(Path(d))

    def _scan_folder(self, src: Path) -> None:
        """把文件夹里所有的文件都加进分享清单（仍然只记路径）。"""
        self.txt.insert("end", "[%s] 正在读取文件夹「%s」…\n"
                        % (time.strftime("%H:%M:%S"), src.name))
        self.txt.see("end")

        def work():
            found = []
            try:
                for q in src.rglob("*"):
                    if q.is_file():
                        found.append(q)
                    if len(found) >= 500:
                        break
            except Exception as exc:                 # noqa: BLE001
                self.log("读文件夹失败：%s" % exc)
                return
            self.msgs.put(("share", found))

        threading.Thread(target=work, daemon=True).start()

    def send_text(self) -> None:
        """把框里的文字写到共享目录，手机页面拉到就能看、能复制。"""
        text = self.t_clip.get("1.0", "end").strip()
        if not text:
            messagebox.showinfo(APP, "先在里面打点字。", parent=self.root)
            return
        try:
            p = _clip_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text, encoding="utf-8")
        except Exception as exc:                     # noqa: BLE001
            messagebox.showerror(APP, "写不进去：%s" % exc, parent=self.root)
            return
        one = text.replace("\n", " ")
        self.txt.insert("end", "[%s] 发给手机（%d 字）：%s\n"
                        % (time.strftime("%H:%M:%S"), len(text),
                           one[:60] + ("…" if len(one) > 60 else "")))
        self.txt.see("end")
        self.lb_hint.configure(text="已发到手机，手机上等 1～2 秒或下拉刷新")
        self.t_clip.delete("1.0", "end")

    # ---- 回调（HTTP 线程 → UI 线程）----
    def log(self, text: str) -> None:
        self.msgs.put(("log", text))

    def on_text(self, text: str) -> None:
        self.msgs.put(("clip", text))

    def _drain(self) -> None:
        try:
            while True:
                kind, data = self.msgs.get_nowait()
                if kind == "log":
                    ts = time.strftime("%H:%M:%S")
                    self.txt.insert("end", "[%s] %s\n" % (ts, data))
                    self.txt.see("end")
                    self.refresh_count()
                elif kind == "clip":
                    try:
                        self.root.clipboard_clear()
                        self.root.clipboard_append(data)
                        one = data.strip().replace("\n", " ")
                        self.txt.insert("end", "[%s] 收到手机文字（%d 字），已放进剪贴板：%s\n"
                                        % (time.strftime("%H:%M:%S"), len(data),
                                           one[:60] + ("…" if len(one) > 60 else "")))
                        self.txt.see("end")
                    except Exception as exc:         # noqa: BLE001
                        self.txt.insert("end", "剪贴板写入失败：%s\n" % exc)
                elif kind == "share":
                    try:
                        self.share_add(list(data))
                    except Exception as exc:         # noqa: BLE001
                        self.txt.insert("end", "加进分享清单失败：%s\n" % exc)
        except queue.Empty:
            pass
        self.root.after(300, self._drain)

    def on_close(self) -> None:
        try:
            self.server.stop()
        except Exception:                            # noqa: BLE001
            pass
        self.root.destroy()


def main() -> int:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:                                # noqa: BLE001
        pass
    PhoneApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())