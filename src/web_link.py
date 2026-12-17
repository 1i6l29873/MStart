# -*- coding: utf-8 -*-
"""网址（书签）栏目的三项实用能力：

1. 抓取网站图标（favicon）—— 只在用户点「抓取」时才联网，抓好缓存到 config\\favicons；
2. 站点存活检测 —— 批量探活，结果写回条目，失效的在列表里变灰；
3. 浏览器书签导入 —— 自动发现本机 Chrome / Edge / Firefox 等，读它们的书签。

只用标准库 + Pillow，不引入新依赖。
"""
from __future__ import annotations

import base64
import copy
import hashlib
import io
import json
import os
import re
import shutil
import sqlite3
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import ssl
from pathlib import Path

from PIL import Image

from errlog import swallow as _swallow

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/122.0 Safari/537.36")
ICON_BOX = 32


# ---------------------------------------------------------------- 基础请求
def _host(url: str) -> str:
    try:
        p = urllib.parse.urlsplit(url if "://" in url else "http://" + url)
        return (p.hostname or "").lower()
    except Exception:
        return ""


# 仅以下站点允许跳过证书校验：它们的证书早已过期/自签，且都是原版「音速启动」
# 自带的旧服务。**新增条目必须有明确理由**——放行一个域名等于放弃对该域名的
# 身份验证，投递下来的内容会被当作可信数据解析。
_INSECURE_HOSTS = frozenset({
    "www.3lsoft.com",   # 原版皮肤列表服务器，证书早已过期
    "3lsoft.com",
})

_CTX_CACHE: dict[bool, ssl.SSLContext] = {}


def _ctx(url: str = "") -> ssl.SSLContext:
    """按目标站点返回 SSL 上下文：默认强制校验，仅白名单站点放行。"""
    insecure = _host(url) in _INSECURE_HOSTS
    ctx = _CTX_CACHE.get(insecure)
    if ctx is None:
        ctx = ssl.create_default_context()
        if insecure:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        _CTX_CACHE[insecure] = ctx
    return ctx


def http_get(url: str, timeout: float = 6.0, limit: int = 400_000) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept": "*/*"})
    with urllib.request.urlopen(req, timeout=timeout, context=_ctx(url)) as r:
        return r.read(limit)


def is_url(text: str) -> bool:
    return str(text or "").strip().lower().startswith(("http://", "https://"))


# ---------------------------------------------------------------- 图标
def icon_file(out_dir: Path, url: str) -> Path:
    """该网址的图标缓存文件（按域名算，同域共用一张）。"""
    h = hashlib.md5(_host(url).encode("utf-8")).hexdigest()[:12]
    return Path(out_dir) / f"{h}.png"


def _to_png(data: bytes, box: int = ICON_BOX) -> bytes | None:
    """把抓到的图标字节（png/ico/jpeg/webp）统一成 box×box 的透明底 PNG。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) > 200:
        # 已经是 PNG：仍过一遍 PIL，顺手把尺寸规范掉
        pass
    try:
        im = Image.open(io.BytesIO(data))
        if (im.format or "").upper() == "ICO":
            try:
                sizes = im.info.get("sizes") or {im.size}
                best = max(sizes, key=lambda s: s[0] * s[1])
                im.size = best
            except Exception as exc:
                _swallow('web_link._to_png', exc)
        im.load()
        im = im.convert("RGBA")
    except Exception:
        return None
    w, h = im.size
    if w <= 0 or h <= 0:
        return None
    scale = box / max(w, h)
    if scale < 1:
        im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                       Image.Resampling.LANCZOS)
    elif scale > 1 and max(w, h) < 24:
        im = im.resize((max(1, round(w * scale)), max(1, round(h * scale))),
                       Image.Resampling.LANCZOS)
    canvas = Image.new("RGBA", (box, box), (0, 0, 0, 0))
    canvas.paste(im, ((box - im.width) // 2, (box - im.height) // 2), im)
    buf = io.BytesIO()
    canvas.save(buf, "PNG")
    return buf.getvalue()


_ICON_LINK = re.compile(r"<link\b[^>]*>", re.I)
_REL_ICON = re.compile(r"""rel\s*=\s*["']?([^"'>]*)["']?""", re.I)
_HREF = re.compile(r"""href\s*=\s*["']([^"']+)["']""", re.I)


def _icons_from_home(html: str, base: str) -> list[str]:
    out = []
    for tag in _ICON_LINK.findall(html):
        m = _REL_ICON.search(tag)
        if not m or "icon" not in m.group(1).lower():
            continue
        h = _HREF.search(tag)
        if not h:
            continue
        href = h.group(1).strip()
        if not href:
            continue
        if href.startswith("data:"):
            if href.lower().startswith("data:image"):
                out.append(href)
            continue
        out.append(urllib.parse.urljoin(base, href))
    return out


def fetch_favicon(url: str, out_dir: Path, timeout: float = 5.0) -> Path | None:
    """抓一个网站的图标并落盘，成功返回 PNG 路径。

    顺序：/favicon.ico（https→http）→ 首页 <head> 里声明的 icon → apple-touch-icon。
    首页只读前 60KB，够解析 <head> 了；整站最多给 14 秒，坏站不拖着进度条。
    """
    host = _host(url)
    if not host:
        return None
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    dst = icon_file(out_dir, url)
    deadline = time.time() + 14.0

    def left() -> float:
        return max(1.0, min(timeout, deadline - time.time()))

    def try_one(cand: str) -> Path | None:
        if time.time() > deadline:
            return None
        if cand.startswith("data:"):
            try:
                data = base64.b64decode(cand.split(",", 1)[1], validate=False)
            except Exception:
                return None
        else:
            try:
                data = http_get(cand, left(), 300_000)
            except Exception:
                return None
        png = _to_png(data)
        if not png:
            return None                      # 很多站 404 也回 200 + HTML，PIL 会拒掉
        tmp = dst.with_suffix(".tmp")
        tmp.write_bytes(png)
        os.replace(tmp, dst)
        return dst

    for scheme in ("https", "http"):
        got = try_one(f"{scheme}://{host}/favicon.ico")
        if got:
            return got

    for scheme in ("https", "http"):
        if time.time() > deadline:
            break
        try:
            home = f"{scheme}://{host}/"
            raw = http_get(home, left(), 150_000)    # 够覆盖 <head> 了
            for cand in _icons_from_home(raw.decode("utf-8", "ignore"), home)[:4]:
                got = try_one(cand)
                if got:
                    return got
            break
        except Exception:
            continue

    for scheme in ("https", "http"):
        got = try_one(f"{scheme}://{host}/apple-touch-icon.png")
        if got:
            return got
    return None


# ---------------------------------------------------------------- 存活检测
def check_site(url: str, timeout: float = 6.0) -> bool:
    """站点是否可访问。403/405 也算活着（服务器在，只是挑客户端）。"""
    url = str(url or "").strip()
    if not is_url(url):
        return False
    host = _host(url)
    if not host:
        return False
    for method in ("HEAD", "GET"):
        try:
            req = urllib.request.Request(url, method=method,
                                         headers={"User-Agent": UA,
                                                  "Accept": "*/*",
                                                  "Range": "bytes=0-2047"})
            with urllib.request.urlopen(req, timeout=timeout, context=_ctx(url)) as r:
                code = getattr(r, "status", 200)
                return code < 500
        except urllib.error.HTTPError as e:
            if e.code in (401, 403, 405, 406, 429):
                return True
            if e.code >= 500:
                continue
            return True
        except Exception:
            continue
    # 最后确认域名本身能不能解析：解析得到但连不上，基本就是站点挂了/被墙
    try:
        import socket
        socket.getaddrinfo(host, None)
    except Exception:
        return False
    return False


# ---------------------------------------------------------------- 浏览器书签
def _count_json_bookmarks(path: Path) -> int:
    return len(read_json_bookmarks(path))


_JUNK_HOSTS = {"separator.mayastudios.com", "separator.chrome.google.com"}


def _is_real_bookmark(url: str) -> bool:
    """排掉浏览器自己塞进来的占位项（分隔符、内部页）。"""
    u = str(url or "").strip()
    if not is_url(u):
        return False
    if _host(u) in _JUNK_HOSTS:
        return False
    return True


def read_json_bookmarks(path: Path) -> list[dict]:
    """Chrome 系 Bookmarks 文件（Chromium 内核通用 JSON 结构）。"""
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8", errors="ignore"))
    except Exception:
        return []
    out: list[dict] = []

    def walk(node, folder: str):
        if not isinstance(node, dict):
            return
        if node.get("type") == "url":
            u = str(node.get("url") or "").strip()
            # javascript: 书签（bookmarklet）也是用户真加的书签，别当垃圾扔掉
            if _is_real_bookmark(u) or u.lower().startswith("javascript:"):
                out.append({"name": str(node.get("name") or "").strip() or _host(u),
                            "url": u, "folder": folder})
            return
        name = str(node.get("name") or "")
        kids = node.get("children") or []
        if kids:
            sub = folder if name in ("", "书签栏", "Bookmarks bar", "书签") else (folder or name)
            for k in kids:
                walk(k, sub)

    roots = (data or {}).get("roots") or {}
    for key in ("bookmark_bar", "other", "synced", "mobile"):
        walk(roots.get(key), "")
    return out


def read_favorites_dir(directory: Path) -> list[dict]:
    """IE / Edge 旧版收藏夹：一堆 .url 文件。"""
    out: list[dict] = []
    directory = Path(directory)
    if not directory.is_dir():
        return out
    for p in directory.rglob("*.url"):
        try:
            text = p.read_text(encoding="mbcs", errors="ignore")
        except Exception:
            continue
        url = ""
        for line in text.splitlines():
            if line.strip().lower().startswith("url="):
                url = line.split("=", 1)[1].strip()
                break
        if not is_url(url):
            continue
        folder = p.parent.name if p.parent != directory else ""
        if folder.lower() == "favorites":
            folder = ""
        out.append({"name": p.stem, "url": url, "folder": folder})
    return out


def read_firefox_places(places: Path) -> list[dict]:
    """Firefox 的 places.sqlite（先复制一份再读，避免锁库）。"""
    out: list[dict] = []
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(suffix=".sqlite")
        os.close(fd)
        shutil.copy2(places, tmp)
        con = sqlite3.connect(tmp)
        try:
            rows = con.execute(
                "SELECT b.title, p.url FROM moz_bookmarks b "
                "JOIN moz_places p ON b.fk = p.id WHERE b.type = 1").fetchall()
        finally:
            con.close()
        for title, url in rows:
            u = str(url or "").strip()
            if _is_real_bookmark(u):
                out.append({"name": str(title or "").strip() or _host(u),
                            "url": u, "folder": ""})
    except Exception:
        return []
    finally:
        if tmp:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    return out


def _user_dirs() -> tuple[Path, Path, Path]:
    local = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData/Local"))
    roam = Path(os.environ.get("APPDATA") or (Path.home() / "AppData/Roaming"))
    home = Path.home()
    return local, roam, home


CHROMIUM_ROOTS = [
    ("Google Chrome", ("Google", "Chrome", "User Data")),
    ("Microsoft Edge", ("Microsoft", "Edge", "User Data")),
    ("Brave", ("BraveSoftware", "Brave-Browser", "User Data")),
    ("360 极速浏览器", ("360Chrome", "Chrome", "User Data")),
    ("QQ 浏览器", ("Tencent", "QQBrowser", "User Data")),
    ("Vivaldi", ("Vivaldi", "User Data")),
]


def _registry_chromium_roots() -> list[tuple[str, Path]]:
    """从注册表 App Paths 找浏览器 exe，再推它旁边的 User Data（便携版也能找到）。"""
    out: list[tuple[str, Path]] = []
    try:
        import winreg
    except Exception:
        return out
    keys = [
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe", "Google Chrome"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\chrome.exe", "Google Chrome"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe", "Microsoft Edge"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\msedge.exe", "Microsoft Edge"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\360chrome.exe", "360 极速浏览器"),
    ]
    for hive, key, name in keys:
        try:
            with winreg.OpenKey(hive, key) as k:
                exe = str(winreg.QueryValueEx(k, "")[0])
        except Exception:
            continue
        exe_p = Path(exe)
        for cand in (exe_p.parent / "User Data", exe_p.parent.parent / "User Data",
                     exe_p.parent / "Chrome" / "User Data"):
            if cand.is_dir() and (cand / "Default").is_dir():
                if all(cand != p for _n, p in out):
                    out.append((name, cand))
                break
    return out


def _safe_iter(p: Path):
    try:
        return sorted(p.iterdir())
    except Exception:
        return []


# 目录名 → 品牌名。国产套壳 Chromium 浏览器大多直接把 User Data 放在自己的目录下，
# 名字五花八门，只能靠通配扫描 + 这张表来认。
KNOWN_BRAND_DIRS = {
    "115chrome": "115 浏览器",
    "2345explorer": "2345 加速浏览器",
    "2345chrome": "2345 浏览器",
    "quark": "夸克浏览器",
    "quarkpc": "夸克浏览器",
    "sogouexplorer": "搜狗浏览器",
    "maxthon": "遨游浏览器",
    "liebao": "猎豹浏览器",
    "ucbrowser": "UC 浏览器",
    "doubao": "豆包浏览器",
    "tencent": "QQ 浏览器",
    "qianwen": "千问浏览器",
    "360se6": "360 安全浏览器",
    "360se": "360 安全浏览器",
    "360chrome": "360 极速浏览器",
    "chrome": "Google Chrome",
    "edge": "Microsoft Edge",
    "firefox": "Firefox",
}

# 目录名里出现这些词，就值得往下翻几层找 Bookmarks
BROWSER_HINTS = (
    "chrome", "chromium", "browser", "explorer", "edge", "firefox", "quark",
    "360", "115", "uc", "sogou", "maxthon", "liebao", "doubao", "qianwen",
    "secoresdk", "opera", "brave", "vivaldi", "2345", "haosou", "yandex", "safari",
)


def _brand_name(dirname: str) -> str:
    low = (dirname or "").lower()
    if low in KNOWN_BRAND_DIRS:
        return KNOWN_BRAND_DIRS[low]
    base = dirname or ""
    for suf in ("Chromium", "chromium", "Chrome", "chrome", "Browser", "browser"):
        if base.endswith(suf) and len(base) > len(suf):
            base = base[: -len(suf)]
            break
    return base.strip(" _-") or (dirname or "浏览器")


def _has_subdir(base: Path, name: str, depth: int, deadline: float = 0.0) -> bool:
    """base 下面 depth 层内有没有名叫 name 的目录（不递归太深，够用即可）。"""
    if depth <= 0:
        return False
    if deadline and time.monotonic() > deadline:
        return False
    for p in _safe_iter(base):
        try:
            if not p.is_dir():
                continue
            if p.name.lower() == name:
                return True
            if depth > 1 and _has_subdir(p, name, depth - 1, deadline):
                return True
        except Exception:
            continue
    return False


def _find_bookmark_files(base: Path, max_depth: int = 4, deadline: float = 0.0) -> list[Path]:
    """在 base 下有限层数内找所有 Bookmarks 文件。

    浏览器数据经常被搬到别的盘、套上符号链接、或者像 360 那样藏在
    App\\<版本号>\\ 里，只认固定路径必然漏。
    """
    out: list[Path] = []
    stack: list[tuple[Path, int]] = [(base, 0)]
    while stack:
        if deadline and time.monotonic() > deadline:
            break
        cur, depth = stack.pop()
        for p in _safe_iter(cur):
            try:
                if p.is_dir():
                    if depth < max_depth:
                        stack.append((p, depth + 1))
                elif p.name.lower() == "bookmarks" and p.stat().st_size > 0:
                    out.append(p)
            except Exception:
                continue
    return out


def _brand_from_path(bm: Path, top: Path) -> str:
    """从 Bookmarks 的实际路径反推是哪个浏览器。"""
    parts = [str(p) for p in bm.parts]
    lows = [p.lower() for p in parts]
    # 1) 优先：…\<品牌>\User Data\<profile>\Bookmarks
    for i in range(len(parts) - 1, -1, -1):
        if lows[i] == "user data" and i >= 1:
            return _brand_name(parts[i - 1])
    # 2) 其次：路径里任何一级命中已知品牌（360se6、115Chrome…）
    for i in range(len(parts) - 1, -1, -1):
        if lows[i] in KNOWN_BRAND_DIRS:
            return KNOWN_BRAND_DIRS[lows[i]]
    # 3) 最后：路径里带浏览器关键词的那一级
    for i in range(len(parts) - 1, -1, -1):
        if any(h in lows[i] for h in BROWSER_HINTS):
            return _brand_name(parts[i])
    return _brand_name(top.name)


def _browser_roots() -> list[Path]:
    """候选扫描根：用户 AppData 两个 + 各固定盘下的 AppData（数据被搬走的情况）。"""
    local, roam, _home = _user_dirs()
    roots = [local, roam]
    try:
        for ch in "CDEFGHIJKLMNOPQRSTUVWXYZ":
            d = Path(f"{ch}:\\AppData")
            try:
                if d.is_dir() and d not in roots:
                    roots.append(d)
            except Exception:
                continue
    except Exception as exc:
        _swallow('web_link._browser_roots', exc)
    return roots


def _drive_roots() -> list[Path]:
    """各盘符根目录（浏览器数据被指到某个自定义目录时靠它）。"""
    out: list[Path] = []
    try:
        import ctypes
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if not (mask & (1 << i)):
                continue
            d = Path(f"{chr(65 + i)}:\\")
            try:
                if d.is_dir():
                    out.append(d)
            except Exception:
                continue
    except Exception as exc:
        _swallow('web_link._drive_roots', exc)
    return out


def _sweep_bookmark_files(deadline: float = 0.0) -> list[tuple[str, list[Path]]]:
    """深度扫描：把本机所有真实存在书签文件的浏览器找出来，按品牌归并。

    顺序很重要——先扫「最可能命中且便宜」的地方，保证时间预算用尽时已经拿到结果：
      1) 各盘根下一层名字像浏览器的目录（数据目录被搬到某个盘根的情况）
      2) 用户 AppData（绝大多数浏览器的默认位置，两层内找 User Data）
      3) 其他盘的 AppData（数据被整体搬盘的情况，只看一层，扫得浅但快）
    """
    groups: dict[str, list[Path]] = {}
    seen: set[str] = set()

    def take(bm: Path, top: Path) -> None:
        key = str(bm).lower()
        if key in seen:
            return
        seen.add(key)
        brand = _brand_from_path(bm, top)
        groups.setdefault(brand, []).append(bm)

    def out_of_time() -> bool:
        return bool(deadline) and time.monotonic() > deadline

    # 1) 盘根
    for root in _drive_roots():
        if out_of_time():
            break
        for d in _safe_iter(root):
            try:
                if not d.is_dir():
                    continue
                if not any(h in d.name.lower() for h in BROWSER_HINTS):
                    continue
                for bm in _find_bookmark_files(d, 4, deadline):
                    take(bm, d)
            except Exception:
                continue

    # 2) 用户 AppData（可多翻两层）
    local, roam, _home = _user_dirs()
    for root in (local, roam):
        for d in _safe_iter(root):
            try:
                if not d.is_dir():
                    continue
                nm = d.name.lower()
                if not (any(h in nm for h in BROWSER_HINTS)
                        or (d / "User Data").is_dir()
                        or _has_subdir(d, "user data", 2, deadline)
                        or (d / "Bookmarks").is_file()):
                    continue
                for bm in _find_bookmark_files(d, 4, deadline):
                    take(bm, d)
            except Exception:
                continue
            if out_of_time():
                break

    # 3) 其他盘 AppData（只看一层，避免把整块盘翻一遍）
    for root in _browser_roots():
        if root in (local, roam) or out_of_time():
            continue
        for d in _safe_iter(root):
            try:
                if not d.is_dir():
                    continue
                if not (any(h in d.name.lower() for h in BROWSER_HINTS)
                        or (d / "User Data").is_dir()):
                    continue
                for bm in _find_bookmark_files(d, 4, deadline):
                    take(bm, d)
            except Exception:
                continue
    return list(groups.items())


def _sweep_chromium_roots() -> list[tuple[str, Path]]:
    """通配扫描 %LOCALAPPDATA% / %APPDATA% 下所有 "User Data" 目录。

    显式列表 + 注册表只能覆盖主流浏览器；国产壳（115、2345、夸克…）的
    User Data 位置各不相同，只能扫一遍目录，谁真的有 Bookmarks 才算谁。
    """
    local, roam, _home = _user_dirs()
    out: list[tuple[str, Path]] = []
    seen: set[Path] = set()

    def add(name: str, base: Path) -> None:
        if base in seen:
            return
        seen.add(base)
        out.append((name, base))

    def has_bookmark(base: Path) -> bool:
        return any((prof / "Bookmarks").is_file() for prof in _safe_iter(base) if prof.is_dir())

    for root in (local, roam):
        for d in _safe_iter(root):
            if not d.is_dir():
                continue
            cands: list[Path] = []
            if (d / "User Data").is_dir():
                cands.append(d / "User Data")
            if (d / "Default").is_dir() and ((d / "Local State").is_file()
                                             or d.name.lower().endswith("user data")):
                cands.append(d)
            # 两层结构：<厂商>/<产品>/User Data（Tencent/QQBrowser、360Chrome/Chrome…）
            for sub in _safe_iter(d):
                if sub.is_dir() and (sub / "User Data").is_dir():
                    cands.append(sub / "User Data")
            for base in cands:
                if has_bookmark(base):
                    add(_brand_name(d.name), base)
    return out


_DETECT_CACHE = {"t": 0.0, "empty": None, "data": None}


def detect_browsers(include_empty: bool = False, max_age: float = 180.0) -> list[dict]:
    """扫本机能找到书签的浏览器，返回 [{name, kind, path, count, error}]。

    include_empty=True 时，把「装了/有数据目录但本地没有 Bookmarks 文件」的
    浏览器也带回来（count=0），界面上可以说明原因，而不是让用户以为漏检了。

    全盘扫描要几秒到二十几秒，同一进程里结果缓存 max_age 秒，
    反复打开导入对话框不会每次都重新扫盘。
    """
    now = time.monotonic()
    if (_DETECT_CACHE["data"] is not None and _DETECT_CACHE["empty"] == include_empty
            and now - _DETECT_CACHE["t"] < max_age):
        return copy.deepcopy(_DETECT_CACHE["data"])
    data = _detect_browsers_raw(include_empty)
    _DETECT_CACHE.update(t=time.monotonic(), empty=include_empty, data=copy.deepcopy(data))
    return data


def _detect_browsers_raw(include_empty: bool = False) -> list[dict]:
    local, roam, home = _user_dirs()
    found: list[dict] = []
    empty: list[dict] = []
    got_names: set[str] = set()
    seen_base: set[Path] = set()

    # 1) 深度通配：真读到 Bookmarks 的才算。数据搬到别的盘、套符号链接、
    #    藏在 App\<版本号>\ 里（360 安全浏览器）都能找到。
    try:
        for brand, files in _sweep_bookmark_files(time.monotonic() + 5.0):
            paths: list[Path] = []
            total = 0
            for bm in files:
                try:
                    n = len(read_json_bookmarks(bm))
                except Exception:
                    n = 0
                if n:
                    paths.append(bm)
                    total += n
            if total and brand not in got_names:
                found.append({"name": brand, "kind": "chromium_files",
                              "path": str(paths[0].parent), "count": total,
                              "paths": [str(p) for p in paths], "error": ""})
                got_names.add(brand)
    except Exception as exc:
        _swallow('web_link._detect_browsers_raw', exc)

    def scan_chromium(name: str, base: Path) -> None:
        if not base.is_dir() or base in seen_base:
            return
        seen_base.add(base)
        hits = 0
        has_file = False
        for prof in _safe_iter(base):
            bm = prof / "Bookmarks"
            try:
                if prof.is_dir() and bm.is_file():
                    has_file = True
                    hits += len(read_json_bookmarks(bm))
            except Exception:
                continue
        if has_file and hits:
            if name not in got_names:
                found.append({"name": name, "kind": "chromium", "path": base,
                              "count": hits, "error": ""})
                got_names.add(name)
        elif all(name != e["name"] for e in empty):
            empty.append({"name": name, "kind": "chromium", "path": str(base),
                          "count": 0, "error": "", "note": "本地没有书签文件"})

    for name, parts in CHROMIUM_ROOTS:
        for base in (local / Path(*parts), roam / Path(*parts)):
            scan_chromium(name, base)
    for name, base in _registry_chromium_roots():
        scan_chromium(name, base)
    for name, base in _sweep_chromium_roots():
        scan_chromium(name, base)
    # Firefox
    ff = roam / "Mozilla" / "Firefox" / "Profiles"
    if ff.is_dir():
        total = 0
        paths = []
        for prof in _safe_iter(ff):
            pl = prof / "places.sqlite"
            if pl.is_file():
                paths.append(pl)
                total += len(read_firefox_places(pl))
        if total:
            found.append({"name": "Firefox", "kind": "firefox",
                          "path": ff, "count": total, "error": "", "paths": paths})
    # IE / 旧版 Edge 收藏夹
    fav = home / "Favorites"
    if fav.is_dir():
        items = read_favorites_dir(fav)
        if items:
            found.append({"name": "IE / 旧版 Edge 收藏夹", "kind": "favorites",
                          "path": fav, "count": len(items), "error": ""})
    if include_empty:
        return found + [e for e in empty if e["name"] not in got_names]
    return found


def read_bookmarks(desc: dict) -> list[dict]:
    """按 detect_browsers() 的结果，读出该浏览器的全部书签。"""
    kind = desc.get("kind")
    path = Path(desc.get("path"))
    if kind == "chromium":
        out: list[dict] = []
        for prof in sorted(path.iterdir()):
            bm = prof / "Bookmarks"
            if prof.is_dir() and bm.is_file():
                items = read_json_bookmarks(bm)
                prof_name = "" if prof.name == "Default" else prof.name
                for it in items:
                    if prof_name and it.get("folder"):
                        it["folder"] = f"{prof_name}/{it['folder']}"
                    elif prof_name:
                        it["folder"] = prof_name
                out.extend(items)
        return out
    if kind == "chromium_files":
        out: list[dict] = []
        for p in desc.get("paths") or []:
            bm = Path(p)
            try:
                items = read_json_bookmarks(bm)
            except Exception:
                continue
            prof = bm.parent
            prof_name = "" if prof.name.lower() == "default" else prof.name
            for it in items:
                if prof_name and it.get("folder"):
                    it["folder"] = f"{prof_name}/{it['folder']}"
                elif prof_name:
                    it["folder"] = prof_name
            out.extend(items)
        return out
    if kind == "firefox":
        out = []
        for pl in desc.get("paths") or []:
            out.extend(read_firefox_places(Path(pl)))
        return out
    if kind == "favorites":
        return read_favorites_dir(path)
    return []
