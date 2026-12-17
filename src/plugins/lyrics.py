# -*- coding: utf-8 -*-
"""歌词下载器（内置小程序）。

搜歌词 / 按文件夹批量补 / 按歌单文本批量补，五个数据源一起问：
网易云、QQ音乐、酷我、酷狗、LRCLIB（国外）。
支持双语（原文＋翻译）、可选编码（UTF-8 BOM / UTF-8 / GBK）、可选保存目录。

输出标准 LRC（默认 UTF-8 带 BOM，Windows 播放器不会乱码），
文件名默认「歌手 - 歌名.lrc」。
"""
from __future__ import annotations

import ast
import base64
import ctypes
import html as _html
import importlib.util
import json
import os
import queue
import re
import socket
import threading
import time
import tkinter as tk
import urllib.error
import urllib.parse
import urllib.request
import webbrowser
from ctypes import wintypes as wt
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

APP = "歌词下载器"
UA_LRC = "VStartLyrics/1.0 (https://github.com/1i6l29873/MStart)"
UA_WEB = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
          "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
AUDIO_EXT = (".mp3", ".flac", ".m4a", ".wma", ".ogg", ".ape", ".wav")
TEXT_EXT = (".txt", ".lrc", ".m3u", ".m3u8", ".lst", ".list", ".csv")
AUTO_SCORE = 55          # 分数到这儿才自动采用，低于此只给候选
ENCODINGS = (("UTF-8 带 BOM（推荐）", "utf-8-sig"),
             ("UTF-8 无 BOM", "utf-8"),
             ("GBK（老播放器）", "gbk"),
             ("UTF-16 LE", "utf-16"))
# 界面上不再固定某几个源：用户自己写源，一条一行，格式统一为「名称=地址」。
# 地址里 {q}=歌名、{a}=歌手；接口返回 LRC 文本，或含 lyric/lrc/lyrics 之类
# 字段的 JSON，都能吃。可以填任意多条，搜索时全部并发去问。
DEFAULT_SRC_NAME = "自定义"
SOURCE_NAMES: tuple = ()      # 运行时：当前启用的全部源名
SRC_DEFS: list = []           # 文本源 [{"name","url"}]
SCRIPT_DEFS: list = []        # 脚本源 [{"name","path"}]
_SCRIPT_MODS: dict = {}       # 模块引用，防 GC
CUSTOM_URL = ""               # 第一条文本源的地址（兼容老代码/老配置）

# 源全部外置：程序本身一个源都不带，默认为空。
# 用户自己「上传源…」导入 .py 源包（比如 Plugins\lyrics-sources\音乐源合集.py），
# 或者在下面文本框里写一行 名称 = 地址。
BUILTIN_NAMES: tuple = ()
BUILTIN_ON: dict = {}


def set_builtin(states: dict) -> None:
    """勾选/取消内置源。states 里没有的键保持原值。"""
    for n in BUILTIN_NAMES:
        if n in (states or {}):
            BUILTIN_ON[n] = bool(states[n])
    _rebuild_names()


def parse_sources(text: str) -> list:
    """把用户写的多行文本解析成 [{"name","url"}]。

    每行一条：``名称 = 地址``。分隔符用 = 也行，用 | 也行，用 Tab 也行。
    以 # 开头的行是注释，行尾 # 之后的内容会被忽略（网址里带 # 的极少数情况
    请把 # 写成 %23）。没有写名称的行只当地址，名称自动取域名。
    """
    out = []
    for raw in (text or "").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        cut = line.find(" #")
        if cut > 0:
            line = line[:cut].strip()
        name, url = "", line
        low = line.lower()
        if not low.startswith(("http://", "https://")):
            # 只在 "://" 之前找分隔符：地址里 ?q={q} 这种等号不能被当成分隔符
            limit = low.find("://")
            if limit < 0:
                limit = len(line)
            idx = -1
            for sep in ("=", "|", "\t"):
                i = line.find(sep, 0, limit)
                if i > 0 and (idx < 0 or i < idx):
                    idx = i
            if idx > 0:
                name, url = line[:idx].strip(), line[idx + 1:].strip()
        if not url:
            continue
        if not name:
            try:
                name = urllib.parse.urlsplit(url).netloc or ("源%d" % (len(out) + 1))
            except Exception:                      # noqa: BLE001
                name = "源%d" % (len(out) + 1)
        out.append({"name": name, "url": url})
    return out


def format_sources(defs: list) -> str:
    """反过来：把列表拼成用户看的文本。"""
    return "\n".join("%s = %s" % (d.get("name") or "", d.get("url") or "")
                     for d in (defs or []))


def _rebuild_names() -> None:
    """源名 = 勾选的内置源在前，用户写的文本源、脚本源在后。"""
    global SOURCE_NAMES
    SOURCE_NAMES = tuple([n for n in BUILTIN_NAMES if BUILTIN_ON.get(n)]
                         + [d["name"] for d in SRC_DEFS]
                         + [d["name"] for d in SCRIPT_DEFS])


_rebuild_names()          # 模块一导入就有默认的 5 个源


def apply_sources(defs: list) -> list:
    """装进运行时：登记到 SEARCHERS，让搜索能按名字找到对应地址。"""
    global SOURCE_NAMES, SRC_DEFS, CUSTOM_URL
    clean, seen = [], set()
    for d in (defs or []):
        url = str((d or {}).get("url") or "").strip()
        if not url:
            continue
        name = str((d or {}).get("name") or "").strip()
        if not name:
            try:
                name = urllib.parse.urlsplit(url).netloc or ("源%d" % (len(clean) + 1))
            except Exception:                      # noqa: BLE001
                name = "源%d" % (len(clean) + 1)
        # 自带源已启用时，同名的自填地址就不重复加了（否则界面上出现两个同名源）
        if name in BUILTIN_NAMES and BUILTIN_ON.get(name):
            continue
        base, n = name, 2
        while name in seen:
            name = "%s%d" % (base, n)
            n += 1
        seen.add(name)
        clean.append({"name": name, "url": url})
    SRC_DEFS = clean
    CUSTOM_URL = clean[0]["url"] if clean else ""
    for d in clean:
        SEARCHERS[d["name"]] = (lambda u, nm: (lambda t, a="", du=0:
                                               _search_url(u, t, a, du, nm)))(
                                                   d["url"], d["name"])
    _rebuild_names()
    return clean


def _wrap_script(fn, name: str):
    """把脚本里的 search() 包成程序认识的搜索函数。

    脚本返回什么形状都收：``(歌名, 歌手, 歌词)`` 三元组，或者带
    title/artist/lrc 的 dict。返回里没歌词的直接丢掉。
    """
    def go(title: str, artist: str = "", dur: float = 0) -> list:
        got = fn(title, artist) or []
        rows = []
        for it in got:
            if isinstance(it, dict):
                t = str(it.get("title") or it.get("name") or title)
                a = str(it.get("artist") or it.get("singer") or artist)
                lrc = str(it.get("lrc") or it.get("lyric")
                          or it.get("synced") or it.get("text") or "")
            elif isinstance(it, (list, tuple)) and len(it) >= 3:
                t, a, lrc = str(it[0] or title), str(it[1] or artist), str(it[2] or "")
            else:
                continue
            lrc = lrc.replace("\\n", "\n").strip()
            if not lrc:
                continue
            rows.append({"src": name, "title": t, "artist": a, "album": "",
                         "dur": dur or 0, "synced": lrc, "plain": lrc,
                         "trans": str(it.get("trans") or "") if isinstance(it, dict) else "",
                         "id": None, "_lazy": ""})
        return rows
    return go


def load_scripts(paths: list) -> tuple:
    """导入 .py 脚本源（这就是"两步接口"的解法：脚本里想怎么请求都行）。

    一个脚本可以两种写法，随便哪种：
      1) 单个源：``NAME`` + ``search(title, artist)``
      2) 多个源：``SOURCES = [{"name": "网易云", "search": fn}, ...]``
    返回 (成功的列表, 错误说明列表)。
    """
    out, errs = [], []
    for p in (paths or []):
        p = Path(str(p))
        try:
            if not p.is_file():
                errs.append("%s 不存在" % p.name)
                continue
            spec = importlib.util.spec_from_file_location(
                "lyrics_src_%d" % (abs(hash(str(p))) % 10 ** 8), str(p))
            if spec is None or spec.loader is None:
                errs.append("%s 打不开" % p.name)
                continue
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)

            # 一个文件里打包好几个源
            bundle = getattr(mod, "SOURCES", None)
            pairs = []
            if isinstance(bundle, (list, tuple)) and bundle:
                for it in bundle:
                    if isinstance(it, dict):
                        n, f = it.get("name"), it.get("search") or it.get("func")
                    elif isinstance(it, (list, tuple)) and len(it) >= 2:
                        n, f = it[0], it[1]
                    else:
                        continue
                    if callable(f):
                        pairs.append((str(n or p.stem).strip(), f))
            if not pairs:
                fn = getattr(mod, "search", None)
                if not callable(fn):
                    errs.append("%s 里既没有 search(title, artist)，也没有 SOURCES 列表" % p.name)
                    continue
                pairs = [(str(getattr(mod, "NAME", "") or p.stem).strip() or p.stem, fn)]

            got = 0
            # 判重只看"当前真正在用的源"，不看 SEARCHERS 全集：
            # 全集里还留着程序内置的同名函数，拿它判重会让导入的源全变成「网易云2」
            existing = {d["name"]: d.get("path") for d in SCRIPT_DEFS}
            busy = set(existing) | {d["name"] for d in SRC_DEFS}
            for name, fn in pairs:
                uniq, n = name, 2
                # 同一份文件换个写法再传（相对路径 / 大小写不同）也算同一份，
                # 否则会多出一个「网易云2」这种重复源
                while uniq in busy and not same_file(existing.get(uniq) or "", p):
                    uniq = "%s%d" % (name, n)
                    n += 1
                busy.add(uniq)
                SEARCHERS[uniq] = _wrap_script(fn, uniq)
                _SCRIPT_MODS[uniq] = mod
                if uniq not in [d["name"] for d in SCRIPT_DEFS]:
                    SCRIPT_DEFS.append({"name": uniq, "path": str(p)})
                out.append({"name": uniq, "path": str(p)})
                got += 1
            if not got:
                errs.append("%s 里没找到能用的源" % p.name)
        except Exception as exc:                   # noqa: BLE001
            errs.append("%s 加载失败：%s" % (p.name, str(exc)[:80]))
    dedupe_scripts()
    _rebuild_names()
    return out, errs


def dedupe_scripts() -> int:
    """同名源只留第一条，返回被收掉的个数。

    既传了单源文件（网易云.py）又传了合集（里面也有网易云）时，旧逻辑会多出
    「网易云2」「QQ音乐2」——搜索时白问两遍。名字去掉结尾数字后相同就算同一个。
    """
    seen, keep = set(), []
    for d in SCRIPT_DEFS:
        base = re.sub(r"\d+$", "", d.get("name") or "")
        if base and base in seen:
            SEARCHERS.pop(d["name"], None)
            _SCRIPT_MODS.pop(d["name"], None)
            continue
        seen.add(base)
        keep.append(d)
    dropped = len(SCRIPT_DEFS) - len(keep)
    if dropped:
        SCRIPT_DEFS[:] = keep
        _rebuild_names()
    return dropped


def same_file(a, b) -> bool:
    """两个路径是不是同一个文件（大小写、相对/绝对都算同一份）。"""
    try:
        return (os.path.normcase(os.path.abspath(str(a)))
                == os.path.normcase(os.path.abspath(str(b))))
    except Exception:                              # noqa: BLE001
        return str(a) == str(b)


def drop_scripts(paths: list | None = None) -> int:
    """把已经加载的脚本源撤下来（paths=None 就全撤）。返回撤掉的源个数。

    光从界面上删掉路径是不够的：SEARCHERS 里还挂着一份同名的搜索函数，
    名字留在 SOURCE_NAMES 里就能被搜索用到，所以这里一并清掉。
    """
    global SCRIPT_DEFS
    if paths is None:
        targets = list(SCRIPT_DEFS)
        SCRIPT_DEFS = []
    else:
        targets = [d for d in SCRIPT_DEFS
                   if any(same_file(d.get("path") or "", p) for p in paths)]
        SCRIPT_DEFS = [d for d in SCRIPT_DEFS if d not in targets]
    for d in targets:
        SEARCHERS.pop(d.get("name"), None)
        _SCRIPT_MODS.pop(d.get("name"), None)
    _rebuild_names()
    return len(targets)


# ---------------- 基础工具 ----------------

def _cfg_path() -> Path:
    import app_paths
    return Path(app_paths.config_dir()) / "lyrics.json"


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


def _live_proxy() -> str:
    """找一台开着的本机代理（v2rayN / Clash 常见端口），没有就返回空。"""
    for port in (10808, 10809, 7890, 7897, 1080):
        try:
            with socket.create_connection(("127.0.0.1", port), 0.25):
                return "http://127.0.0.1:%d" % port
        except Exception:                          # noqa: BLE001
            continue
    return ""


def _http(url: str, headers: dict, timeout: int = 12,
          proxy: str = "") -> bytes:
    req = urllib.request.Request(url, headers=headers)
    if proxy:
        op = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        with op.open(req, timeout=timeout) as r:
            return r.read()
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read()


def _fetch(url: str, headers: dict, timeout: int = 10) -> bytes:
    """直连和本机代理同时发一遍，谁先回来用谁。

    这台机器上国内站有时直连要十几秒、走代理反而快；国外站反过来。
    与其猜哪条路通，不如竞速。
    """
    box: dict = {}
    lock = threading.Lock()
    px = _live_proxy()

    def go(proxy):
        try:
            data = _http(url, headers, timeout, proxy)
        except Exception as exc:                   # noqa: BLE001
            with lock:
                box.setdefault("e", "%s: %s" % (type(exc).__name__, str(exc)[:60]))
            return
        with lock:
            if "v" not in box:
                box["v"] = data

    ts = [threading.Thread(target=go, args=(None,), daemon=True)]
    if px:
        ts.append(threading.Thread(target=go, args=(px,), daemon=True))
    for t in ts:
        t.start()
    t0 = time.time()
    while time.time() - t0 < timeout and "v" not in box:
        time.sleep(0.05)
    if "v" not in box:
        raise TimeoutError("直连和代理都没响应" + ("（%s）" % box["e"] if box.get("e") else ""))
    return box["v"]


def _json(url: str, headers: dict, timeout: int = 10) -> dict:
    return json.loads(_fetch(url, headers, timeout).decode("utf-8", "ignore"))


def _json_slow(url: str, headers: dict, timeout: int = 14, wait: float = 1.5):
    """给容易限流的站（LRCLIB）用：失败等一会儿再试一次。

    LRCLIB 同一 IP 短时间内连打好几次会不理人，等 1.5 秒再来一次基本就通。
    """
    try:
        return _json(url, headers, timeout)
    except Exception:                              # noqa: BLE001
        time.sleep(wait)
    return _json(url, headers, timeout)


def _loose_json(text: str):
    """酷我那套接口返回的是单引号字典，json 解析不了，得退回 ast。"""
    try:
        return json.loads(text)
    except Exception:                              # noqa: BLE001
        pass
    try:
        return ast.literal_eval(text)
    except Exception:                              # noqa: BLE001
        return {}


def _clean(s) -> str:
    """去 &nbsp; 之类的 HTML 实体、搜索高亮标签和多余空白。"""
    s = str(s or "")
    s = re.sub(r"</?[a-zA-Z][^>]{0,20}>", "", s)     # 源里的 <em>歌手名</em> 高亮片段
    s = _html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _norm(s: str) -> str:
    """归一化：去括号补充说明、去 feat.、全角转半角、只留汉字字母数字。"""
    s = str(s or "")
    s = re.sub(r"</?[a-zA-Z][^>]{0,20}>", " ", s)   # 高亮标签不参与比较
    s = _html.unescape(s)
    s = re.sub(r"[（(\[【].*?[)）\]】]", " ", s)
    s = re.sub(r"(?i)\bfeat\.?\b.*$", " ", s)
    s = re.sub(r"(?i)\b(ft|featuring)\b.*$", " ", s)
    s = re.sub(r"(?i)(live|remaster(ed)?|version|版|伴奏|纯音乐|ktv)", " ", s)
    s = s.lower()
    s = "".join(ch for ch in s if ch.isalnum() or "\u4e00" <= ch <= "\u9fa5")
    return s.strip()


def _fmt_time(sec) -> str:
    try:
        sec = int(round(float(sec)))
    except Exception:                              # noqa: BLE001
        return ""
    return "%d:%02d" % (sec // 60, sec % 60)


_TS = re.compile(r"\[(\d{1,3}):(\d{1,2})(?:[.:](\d{1,3}))?\]")


def _parse_lrc(text: str) -> list:
    """LRC → [(毫秒, 歌词)]，一行多个时间标签的拆成多条。"""
    out = []
    for line in str(text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        tags = _TS.findall(line)
        if not tags:
            continue
        body = _TS.sub("", line).strip()
        for h, m, f in tags:
            frac = (f or "0").ljust(3, "0")[:3]
            ms = int(h) * 60000 + int(m) * 1000 + int(frac)
            out.append((ms, body))
    out.sort(key=lambda x: x[0])
    return out


def _ms_tag(ms: int) -> str:
    return "[%02d:%02d.%02d]" % (ms // 60000, (ms % 60000) // 1000, (ms % 1000) // 10)


def _lrc_fix(text: str) -> str:
    """把 [mm:ss:xx] 统一成 [mm:ss.xx]，去掉非歌词的纯标签行。"""
    text = str(text or "").replace("\r\n", "\n").replace("\r", "\n")
    text = re.sub(r"\[(\d{1,3}):(\d{1,2}):(\d{1,2})\]", r"[\1:\2.\3]", text)
    out = []
    for line in text.split("\n"):
        if re.fullmatch(r"\[[a-zA-Z]+:.*\]", line.strip() or "x"):
            continue                               # [by:xxx] [ti:xxx]
        out.append(line.rstrip())
    return "\n".join(out).strip() + "\n"


def merge_bilingual(lrc: str, trans: str) -> str:
    """原文和翻译按时间戳对齐，翻成「原文一行、翻译一行」。"""
    src = _parse_lrc(lrc)
    if not src:
        return _lrc_fix(lrc)
    tr = _parse_lrc(trans)
    if not tr:
        return _lrc_fix(lrc)
    # 时间不完全对齐时允许 ±350ms 就近配对
    idx = {ms: txt for ms, txt in tr}
    keys = sorted(idx)

    def near(ms):
        if ms in idx:
            return idx[ms]
        best, gap = None, 10 ** 9
        for k in keys:
            d = abs(k - ms)
            if d < gap:
                best, gap = k, d
        return idx[best] if best is not None and gap <= 350 else ""

    out, last = [], None
    for ms, body in src:
        line = "%s%s" % (_ms_tag(ms), body)
        if line != last:
            out.append(line)
            last = line
        t = near(ms)
        if t and _norm(t) != _norm(body):
            tl = "%s%s" % (_ms_tag(ms), t)
            if tl != last:
                out.append(tl)
                last = tl
    return "\n".join(out) + "\n"


def write_text(path: Path, text: str, enc: str = "utf-8-sig") -> None:
    """按指定编码写文件，换行统一 CRLF（Windows 播放器和编辑器都认）。"""
    data = text.replace("\r\n", "\n").replace("\n", "\r\n")
    if enc == "utf-16":
        path.write_bytes(b"\xff\xfe" + data.encode("utf-16-le"))
        return
    path.write_text(data, encoding=enc, newline="")


# ---------------- 数据源 ----------------

def search_netease(title: str, artist: str = "", dur: float = 0) -> list:
    kw = ("%s %s" % (artist, title)).strip() or title
    if not kw:
        return []
    url = ("https://music.163.com/api/search/get/web?csrf_token=&s=%s"
           "&type=1&offset=0&total=true&limit=12" % urllib.parse.quote(kw))
    data = _json(url, {"User-Agent": UA_WEB,
                       "Referer": "https://music.163.com/"}, 12)
    songs = ((data.get("result") or {}).get("songs") or []) if isinstance(data, dict) else []
    rows = []
    for s in songs:
        rows.append({
            "src": "网易云",
            "title": str(s.get("name") or ""),
            "artist": "/".join(a.get("name") or "" for a in (s.get("artists") or [])),
            "album": str((s.get("album") or {}).get("name") or ""),
            "dur": (float(s.get("duration") or 0) / 1000.0),
            "synced": "", "plain": "", "trans": "",
            "id": s.get("id"),
            "_lazy": "netease",                    # 选中时再去取歌词
        })
    return rows


def fetch_netease(song_id) -> tuple:
    url = ("https://music.163.com/api/song/lyric?id=%s&lv=1&kv=1&tv=-1"
           % song_id)
    data = _json(url, {"User-Agent": UA_WEB,
                       "Referer": "https://music.163.com/"}, 12)
    lrc = str((data.get("lrc") or {}).get("lyric") or "")
    tly = str((data.get("tlyric") or {}).get("lyric") or "")
    return lrc, tly


def search_qq(title: str, artist: str = "", dur: float = 0) -> list:
    kw = ("%s %s" % (artist, title)).strip() or title
    if not kw:
        return []
    url = ("https://c.y.qq.com/soso/fcgi-bin/client_search_cp?p=1&n=10"
           "&w=%s&format=json&new_json=1&cr=1&t=0"
           % urllib.parse.quote(kw))
    data = _json(url, {"User-Agent": UA_WEB, "Referer": "https://y.qq.com/"}, 10)
    lst = (((data.get("data") or {}).get("song") or {}).get("list") or []) \
        if isinstance(data, dict) else []
    rows = []
    for s in lst:
        mid = s.get("mid") or (s.get("file") or {}).get("media_mid") or ""
        rows.append({
            "src": "QQ音乐",
            "title": _clean(s.get("title") or s.get("songname")),
            "artist": "/".join(_clean(a.get("name")) for a in (s.get("singer") or [])),
            "album": _clean((s.get("album") or {}).get("name")),
            "dur": float(s.get("interval") or 0),
            "synced": "", "plain": "", "trans": "",
            "id": mid,
            "_lazy": "qq" if mid else "",
        })
    return rows


def fetch_qq(mid) -> tuple:
    url = ("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
           "?songmid=%s&format=json&nobase64=1&g_tk=5381" % mid)
    data = _json(url, {"User-Agent": UA_WEB,
                       "Referer": "https://y.qq.com/portal/player.html"}, 10)
    return str(data.get("lyric") or ""), str(data.get("trans") or "")


def search_kuwo(title: str, artist: str = "", dur: float = 0) -> list:
    kw = ("%s %s" % (artist, title)).strip() or title
    if not kw:
        return []
    url = ("http://search.kuwo.cn/r.s?all=%s&ft=music&itemset=web_2013"
           "&client=kt&pn=0&rn=12&rformat=json&encoding=utf8"
           % urllib.parse.quote(kw))
    data = _loose_json(_fetch(url, {"User-Agent": UA_WEB}, 10)
                       .decode("utf-8", "ignore"))
    rows = []
    for s in (data.get("abslist") or []) if isinstance(data, dict) else []:
        rid = str(s.get("DC_TARGETID") or s.get("MUSICRID") or "").replace("MUSIC_", "")
        rows.append({
            "src": "酷我",
            "title": _clean(s.get("SONGNAME")),
            "artist": _clean(s.get("ARTIST")),
            "album": _clean(s.get("ALBUM")),
            "dur": float(s.get("DURATION") or 0),
            "synced": "", "plain": "", "trans": "",
            "id": rid,
            "_lazy": "kuwo" if rid else "",
        })
    return rows


def fetch_kuwo(rid) -> tuple:
    url = "http://m.kuwo.cn/newh5/singles/songinfoandlrc?musicId=%s" % rid
    data = _json(url, {"User-Agent": UA_WEB}, 10)
    rows = ((data.get("data") or {}).get("lrclist") or []) if isinstance(data, dict) else []
    lines = []
    for it in rows:
        try:
            ms = int(float(it.get("time") or 0) * 1000)
        except Exception:                          # noqa: BLE001
            continue
        body = _clean(it.get("lineLyric"))
        tr = _clean(it.get("translation") or "")
        lines.append((ms, body, tr))
    if not lines:
        return "", ""
    lrc = "\n".join("%s%s" % (_ms_tag(ms), b) for ms, b, _t in lines) + "\n"
    trs = [(ms, t) for ms, _b, t in lines if t]
    trans = "\n".join("%s%s" % (_ms_tag(ms), t) for ms, t in trs) + "\n" if trs else ""
    return lrc, trans


def search_kugou(title: str, artist: str = "", dur: float = 0) -> list:
    kw = ("%s %s" % (artist, title)).strip() or title
    if not kw:
        return []
    url = ("https://songsearch.kugou.com/song_search_v2?keyword=%s&page=1"
           "&pagesize=10&userid=-1&clientver=&platform=WebFilter&filter=2"
           "&iscorrection=1&privilege_filter=0" % urllib.parse.quote(kw))
    data = _json(url, {"User-Agent": UA_WEB,
                       "Referer": "https://www.kugou.com/"}, 10)
    lst = ((data.get("data") or {}).get("lists") or []) if isinstance(data, dict) else []
    rows = []
    for s in lst:
        rows.append({
            "src": "酷狗",
            "title": _clean(s.get("SongName")),
            "artist": _clean(s.get("SingerName")),
            "album": _clean(s.get("AlbumName")),
            "dur": float(s.get("Duration") or 0),
            "synced": "", "plain": "", "trans": "",
            "id": (s.get("FileHash") or "", s.get("AlbumID") or "", s.get("Duration") or 0),
            "_lazy": "kugou" if s.get("FileHash") else "",
        })
    return rows


def fetch_kugou(info) -> tuple:
    """酷狗：先按 hash 找候选，再按候选 id 下歌词（base64）。"""
    hash_, album_id, dur = info if isinstance(info, tuple) else (info, "", 0)
    api = ("https://krcs.kugou.com/search?ver=1&man=yes&client=mobi&keyword="
           "&duration=%s&hash=%s&album_audio_id=%s" % (int(dur or 0), hash_, album_id))
    data = _json(api, {"User-Agent": UA_WEB}, 10)
    cands = (data.get("candidates") or []) if isinstance(data, dict) else []
    if not cands:
        return "", ""
    # 同一首歌能搜出十几版翻唱，按时长最接近的挑
    def gap(c):
        try:
            return abs(float(c.get("duration") or 0) - float(dur or 0))
        except Exception:                          # noqa: BLE001
            return 999
    cands = sorted(cands, key=gap)
    c = cands[0]
    url = ("https://lyrics.kugou.com/download?ver=1&client=pc&id=%s"
           "&accesskey=%s&fmt=lrc&charset=utf8" % (c.get("id"), c.get("accesskey")))
    data = _json(url, {"User-Agent": UA_WEB}, 10)
    content = str((data or {}).get("content") or "")
    if not content:
        return "", ""
    try:
        txt = base64.b64decode(content).decode("utf-8", "ignore")
    except Exception:                              # noqa: BLE001
        return "", ""
    # 酷狗爱在头部塞 [hash:] [sign:] 这些，_lrc_fix 会一起清掉
    return txt, ""


def search_lrclib(title: str, artist: str = "", dur: float = 0) -> list:
    params = {}
    if title:
        params["track_name"] = title
    if artist:
        params["artist_name"] = artist
    if not params:
        return []
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode(params)
    data = _json_slow(url, {"User-Agent": UA_LRC, "Accept": "application/json"}, 12)
    rows = []
    for it in data if isinstance(data, list) else []:
        rows.append({
            "src": "LRCLIB",
            "title": str(it.get("trackName") or ""),
            "artist": str(it.get("artistName") or ""),
            "album": str(it.get("albumName") or ""),
            "dur": it.get("duration") or 0,
            "synced": str(it.get("syncedLyrics") or ""),
            "plain": str(it.get("plainLyrics") or ""),
            "trans": "",
            "id": it.get("id"),
            "_lazy": "",
        })
    return rows


def search_lrclib_loose(title: str, artist: str = "", dur: float = 0) -> list:
    """LRCLIB 宽松版：只按歌名搜，同名不同歌手的也捞进来。

    歌名带翻译/后缀（比如「晴天 (Live)」）时特别有用——精确版搜不到，
    这一版常常能出。缺点是候选里歌手不对的会多一些，靠打分排序兜住。
    """
    if not title:
        return []
    # 用 track_name 而不是 q：q 是全文搜，返回几百 KB，慢且杂
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode({"track_name": title})
    data = _json_slow(url, {"User-Agent": UA_LRC, "Accept": "application/json"}, 12)
    rows = []
    for it in (data if isinstance(data, list) else [])[:20]:
        rows.append({
            "src": "LRCLIB宽松",
            "title": str(it.get("trackName") or ""),
            "artist": str(it.get("artistName") or ""),
            "album": str(it.get("albumName") or ""),
            "dur": it.get("duration") or 0,
            "synced": str(it.get("syncedLyrics") or ""),
            "plain": str(it.get("plainLyrics") or ""),
            "trans": "",
            "id": it.get("id"),
            "_lazy": "",
        })
    return rows


SEARCHERS = {
    "网易云": search_netease,
    "QQ音乐": search_qq,
    # 酷我：官方取词接口已改成必须带合法 csrf，网页端也拿不到，暂时不默认开，
    # 留着代码是为了以后接口恢复时能一键打开。
    "酷我": search_kuwo,
    "酷狗": search_kugou,
    "LRCLIB": search_lrclib,
    "LRCLIB宽松": search_lrclib_loose,
}
def _pick_lyric(obj, depth: int = 0) -> str:
    """从各种形状的 JSON 里挖歌词：字符串/数组/嵌套 dict 都试一遍。"""
    if depth > 6:
        return ""
    if isinstance(obj, str):
        s = obj.strip()
        return s if ("[00:" in s or len(s) > 20) else ""
    if isinstance(obj, list):
        for it in obj:
            got = _pick_lyric(it, depth + 1)
            if got:
                return got
        return ""
    if isinstance(obj, dict):
        for k in ("lrc", "lyric", "lyrics", "syncedLyric", "syncedLyrics",
                  "klyric", "text", "content", "data", "result", "songs", "song"):
            if k in obj:
                got = _pick_lyric(obj[k], depth + 1)
                if got:
                    return got
    return ""


def _rows_from_list(obj, title: str, artist: str, dur: float = 0,
                    src: str = "") -> list:
    """把「搜索结果数组」转成多行候选。每项自己带歌词字段才算一条。

    兼容常见的几种键名：trackName/title/name、artistName/artist/singer、
    albumName/album、duration/dur，歌词取 syncedLyrics/lyrics/lyric/lrc。
    """
    if not isinstance(obj, list):
        return []
    out = []
    seen = set()
    for it in obj[:30]:
        if not isinstance(it, dict):
            continue
        lrc = _pick_lyric(it)
        if not lrc:
            continue
        lrc = lrc.replace("\\n", "\n")
        # 同一个接口常把同一首歌的多个版本都返回来，内容一样就只留一条
        key = (str(it.get("trackName") or it.get("title") or ""),
               str(it.get("artistName") or it.get("artist") or ""),
               lrc[:300])
        if key in seen:
            continue
        seen.add(key)
        try:
            d = float(it.get("duration") or it.get("dur") or 0)
        except Exception:                          # noqa: BLE001
            d = 0.0
        out.append({
            "src": src or DEFAULT_SRC_NAME,
            "title": str(it.get("trackName") or it.get("title")
                         or it.get("name") or title),
            "artist": str(it.get("artistName") or it.get("artist")
                          or it.get("singer") or artist),
            "album": str(it.get("albumName") or it.get("album") or ""),
            "dur": d or dur or 0,
            "synced": lrc, "plain": lrc, "trans": "", "id": None, "_lazy": "",
        })
    return out


def search_custom(title: str, artist: str = "", dur: float = 0) -> list:
    """兼容老调用：用第一条源的地址搜。"""
    return _search_url(CUSTOM_URL, title, artist, dur)


def _search_url(url: str, title: str, artist: str = "", dur: float = 0,
                src: str = "") -> list:
    """按用户填的地址去取歌词。

    地址里可以写 {q}（歌名）和 {a}（歌手），会被自动 URL 编码后替换进去。
    返回什么都能吃：直接返回 LRC 文本，或者 JSON（自动找 lrc / lyric / lyrics 字段，
    数组就逐条列出来当候选）。
    """
    url = (url or "").strip()
    if not url:
        return []
    q = urllib.parse.quote(title or "")
    a = urllib.parse.quote(artist or "")
    u = (url.replace("{q}", q).replace("{a}", a)
            .replace("{title}", q).replace("{artist}", a))
    head = {"User-Agent": UA_WEB}
    try:
        p = urllib.parse.urlsplit(u)
        if p.scheme and p.netloc:
            head["Referer"] = "%s://%s/" % (p.scheme, p.netloc)
    except Exception:                              # noqa: BLE001
        pass
    text = _fetch(u, head, 10).decode("utf-8", "replace")
    # 先试 JSON：LRC 也是以 [ 开头的，光看首字符分不出来，所以拿 json.loads 试一次
    parsed = None
    if text.lstrip()[:1] in ("{", "["):
        try:
            parsed = json.loads(text)
        except Exception:                          # noqa: BLE001
            parsed = None
    if parsed is not None:
        # 搜索结果型的接口（数组，每条带歌名/歌手/歌词）就逐条列出来让用户挑，
        # 只取第一条的话，碰上同名歌或者翻唱就直接给错了。
        rows = _rows_from_list(parsed, title, artist, dur, src)
        if rows:
            return rows
        lrc = _pick_lyric(parsed)
        if lrc:
            lrc = lrc.replace("\\n", "\n")
    else:
        lrc = text if "[00:" in text else ""
    lrc = _lrc_fix(lrc)
    if not (lrc or "").strip():
        return []
    return [{
        "src": src or DEFAULT_SRC_NAME,
        "title": title, "artist": artist, "album": "",
        "dur": dur or 0,
        "synced": lrc, "plain": lrc, "trans": "",
        "id": None, "_lazy": "",
    }]


FETCHERS = {
    "netease": fetch_netease,
    "qq": fetch_qq,
    "kuwo": fetch_kuwo,
    "kugou": fetch_kugou,
}


def fetch_lyric(row: dict) -> tuple:
    """按 row 里记的 _lazy 类型去取歌词，返回 (原文, 翻译)。"""
    kind = row.get("_lazy") or ""
    fn = FETCHERS.get(kind)
    if not fn:
        return row.get("synced") or "", row.get("trans") or ""
    lrc, trans = fn(row.get("id"))
    row["synced"] = lrc or ""
    row["trans"] = trans or ""
    row["_lazy"] = ""
    return row["synced"], row["trans"]


def score(cand: dict, title: str, artist: str, dur: float = 0) -> int:
    """匹配打分：歌名对不对得上占大头，歌手和时长用来排坑。"""
    s = 0
    nt, nc = _norm(title), _norm(cand.get("title"))
    if nt and nt == nc:
        s += 60
    elif nt and (nt in nc or nc in nt):
        s += 35
    else:
        s -= 10
    na, nca = _norm(artist), _norm(cand.get("artist"))
    if not na:
        s += 8
    elif na and (na in nca or nca in na):
        s += 30
    else:
        s -= 18                                # 歌手不符多半是翻唱
    try:
        d = abs(float(cand.get("dur") or 0) - float(dur or 0))
    except Exception:                          # noqa: BLE001
        d = 0
    if dur and cand.get("dur"):
        if d <= 3:
            s += 20
        elif d <= 8:
            s += 8
        elif d > 25:
            s -= 15
    raw = str(cand.get("title") or "") + " " + str(cand.get("album") or "")
    if re.search(r"(伴奏|纯音乐|KTV|karaoke|inst\.|片段|试听|铃声|remix)", raw, re.I):
        s -= 15
    if re.search(r"(cover|翻唱|翻自|改编|抖音版)", raw, re.I):
        s -= 25
    if re.search(r"(live|现场|演唱会)", raw, re.I):
        s -= 10
    # 二三十秒的多半是片段或试听版，歌不会这么短
    try:
        d_cand = float(cand.get("dur") or 0)
    except Exception:                          # noqa: BLE001
        d_cand = 0
    if 0 < d_cand < 45:
        s -= 40
    return s


def _sim(a: str, b: str) -> float:
    """两串的相似度（0~1）。

    自己算编辑距离，不用 difflib —— 打包成 exe 后标准库里没被引用过的模块
    不会被收进去，import difflib 会直接 ModuleNotFoundError。
    """
    if a == b:
        return 1.0
    la, lb = len(a), len(b)
    if not la or not lb or abs(la - lb) > 3:
        return 0.0
    prev = list(range(lb + 1))
    for i in range(1, la + 1):
        cur = [i] + [0] * lb
        ca = a[i - 1]
        for j in range(1, lb + 1):
            cur[j] = min(prev[j] + 1, cur[j - 1] + 1,
                         prev[j - 1] + (0 if ca == b[j - 1] else 1))
        prev = cur
    return 1.0 - prev[lb] / float(max(la, lb))


def near_title(rows: list, title: str) -> str:
    """从候选里找一个和输入只差一两个字的标题——多半是文件名写错字了。

    例：「再见以前**在**说再见」跟源里的「再见以前**先**说再见」只差一个字，
    拿它当线索重搜一次就能命中；差得多的（比如「今天晚间新闻」对「晚间新闻」）
    不认，免得配到别人的歌。
    """
    nt = _norm(title)
    if len(nt) < 5:
        return ""
    best, ratio = "", 0.0
    for r in rows:
        nc = _norm(r.get("title"))
        if not nc or abs(len(nc) - len(nt)) > 1:
            continue
        q = _sim(nt, nc)
        if q > ratio:
            best, ratio = str(r.get("title") or ""), q
    return best if ratio >= 0.85 else ""


def _rank(rows: list, title: str, artist: str, dur: float) -> list:
    for r in rows:
        r["score"] = score(r, title, artist, dur)
    if not dur:
        # 没给时长时，用同名候选的时长中位数当参考，明显对不上的往下压
        groups: dict = {}
        for r in rows:
            try:
                d = float(r.get("dur") or 0)
            except Exception:                  # noqa: BLE001
                d = 0
            if d > 30:
                groups.setdefault(_norm(r.get("title")), []).append(d)
        ref = {}
        for k, ds in groups.items():
            if len(ds) >= 3:
                ds.sort()
                ref[k] = ds[len(ds) // 2]
        for r in rows:
            m = ref.get(_norm(r.get("title")))
            try:
                d = float(r.get("dur") or 0)
            except Exception:                  # noqa: BLE001
                d = 0
            if m and d and abs(d - m) / m > 0.35:
                r["score"] -= 30
    rows.sort(key=lambda r: -r["score"])
    return rows


_CACHE: dict = {}
_CACHE_TTL = 900          # 15 分钟内同样的查询不重复打接口


def search_multi(title: str, artist: str = "", dur: float = 0,
                 names=None, budget: float = 20.0, on_partial=None) -> tuple:
    """几个源同时问，谁先回来先显示（on_partial 每次拿到当前合并结果）。

    返回 (rows, errs)。总预算 budget 秒，到点没回来的源直接放弃——
    不能让一个慢接口把整个界面拖死。
    """
    names = [n for n in (names or SOURCE_NAMES) if n in SEARCHERS]
    key = (_norm(title), _norm(artist), tuple(sorted(names)))
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        if on_partial:
            on_partial(hit[1])
        return hit[1], hit[2]

    lock = threading.Lock()
    acc: list = []
    errs: list = []
    done = {"n": 0}
    total = len(names)

    def go(name):
        try:
            rows = SEARCHERS[name](title, artist, dur) or []
        except Exception as exc:                   # noqa: BLE001
            with lock:
                errs.append("%s 没连上（%s）" % (name, str(exc)[:28]))
                done["n"] += 1
            return
        with lock:
            acc.extend(rows)
            snapshot = _rank(list(acc), title, artist, dur)
            done["n"] += 1
        if on_partial:
            on_partial(snapshot)

    ts = [threading.Thread(target=go, args=(n,), daemon=True) for n in names]
    for t in ts:
        t.start()
    t0 = time.time()
    while time.time() - t0 < budget:
        with lock:
            if done["n"] >= total:
                break
        time.sleep(0.05)

    with lock:
        rows = _rank(acc, title, artist, dur)
        errs = list(errs)
        if done["n"] < total:
            errs.append("有 %d 个源超时没回" % (total - done["n"]))
    _CACHE[key] = (time.time(), rows, errs)
    return rows, errs


# ---------------- 本地音频信息 ----------------

def fix_mojibake(s: str) -> str:
    """把「GBK 字节被当成 ISO-8859-1 解出来」的标签还原成中文。

    中文 MP3 的 ID3v2.3 标签非常多是把 GBK 直接写进 ISO-8859-1 字段的
    （Windows 上的老工具都这么干）。按规范读出来就是 'Æ®ÒÆ' 这种鬼东西，
    拿它去搜歌当然一条都搜不到。这里按 latin-1 还原成原始字节，再试 GBK。
    """
    if not s or any("\u4e00" <= ch <= "\u9fff" for ch in s):
        return s
    try:
        b = s.encode("latin-1")
    except UnicodeEncodeError:
        return s
    for enc in ("gbk", "gb18030", "big5"):
        try:
            t = b.decode(enc)
        except UnicodeDecodeError:
            continue
        if t and any("\u4e00" <= ch <= "\u9fff" for ch in t):
            return t
    return s


def looks_garbled(s: str) -> bool:
    """像不像编码没对上：拉丁补充区扎堆，或者整串只剩问号/方块。"""
    if not s or not s.strip():
        return True
    t = s.strip()
    # 有些工具直接把读不懂的标签写成 "????"，这种必须丢掉
    if all(ch in "?？\ufffd□■" or ch.isspace() for ch in t):
        return True
    odd = sum(1 for ch in s if "\u00c0" <= ch <= "\u00ff")
    return odd >= max(1, len(s) // 3)


def _id3_text(path: Path) -> dict:
    """读 ID3v2 的 TIT2/TPE1/TALB（不够就返回空，退回文件名解析）。"""
    out: dict = {}
    try:
        with open(path, "rb") as f:
            head = f.read(10)
            if len(head) < 10 or head[:3] != b"ID3":
                return out
            size = ((head[6] & 0x7F) << 21 | (head[7] & 0x7F) << 14
                    | (head[8] & 0x7F) << 7 | (head[9] & 0x7F))
            body = f.read(min(size, 1024 * 512))
        ver = head[3]
        i = 0
        while i + 10 <= len(body):
            fid = body[i:i + 4]
            if not fid.strip(b"\x00") or not re.fullmatch(rb"[A-Z0-9]{4}", fid):
                break
            raw = body[i + 4:i + 8]
            if ver >= 4:
                fsz = (raw[0] << 21) | (raw[1] << 14) | (raw[2] << 7) | raw[3]
            else:
                fsz = int.from_bytes(raw, "big")
            data = body[i + 10:i + 10 + fsz]
            i += 10 + fsz
            if not data:
                continue
            key = fid.decode("latin-1")
            if key not in ("TIT2", "TPE1", "TALB"):
                continue
            enc = data[0]
            try:
                if enc == 0:
                    txt = data[1:].decode("latin-1", "ignore")
                elif enc == 1:
                    txt = data[1:].decode("utf-16", "ignore")
                elif enc == 2:
                    txt = data[1:].decode("utf-16-be", "ignore")
                else:
                    txt = data[1:].decode("utf-8", "ignore")
            except Exception:                  # noqa: BLE001
                continue
            out[key] = fix_mojibake(txt.replace("\x00", "").strip())
    except Exception:                          # noqa: BLE001
        pass
    return out


def split_stem(stem: str) -> tuple:
    """文件名 → (歌名, 歌手)。

    认这些写法：
      ``01. 歌名`` / ``01 - 歌名``          开头序号先去掉
      ``歌手 - 歌名`` / ``歌手--歌名`` / ``歌手_歌名``
      ``歌名（完整版）`` / ``歌名(电影插曲)``  括号里的说明去掉（搜歌时是干扰）
    拆不出歌手就整串当歌名。
    """
    s = re.sub(r"^\s*\d{1,3}\s*[.\-、_)）]\s*", "", stem or "").strip()
    s = re.sub(r"[（(\[【][^）)\]】]{0,20}?"
               r"(完整版|现场|伴奏|纯音乐|电影|主题曲|插曲|片尾曲|片头曲|电视剧|"
               r"live|remix|demo|cover|翻自|高音质|无损|flac|320k)"
               r"[^）)\]】]{0,20}[）)\]】]",
               "", s, flags=re.I).strip()
    for sep in (" - ", " – ", " — ", "--", "—", "–", " _ ", "_"):
        if sep in s:
            a, t = s.split(sep, 1)
            if a.strip() and t.strip():
                return t.strip(), a.strip()
    # 「歌手-歌名」这种单减号也认，但两边不能是纯数字（排除 01-02 这种）
    m = re.match(r"^([^\-]{1,20})-([^\-]{1,40})$", s)
    if m and not (m.group(1).strip().isdigit() or m.group(2).strip().isdigit()):
        return m.group(2).strip(), m.group(1).strip()
    return s.strip(), ""


def guess_meta(path: Path) -> tuple:
    """先看标签，再看文件名：歌手 - 歌名 / 01. 歌名 / 歌名。

    标签读出来是乱码就丢掉不用——拿 'Æ®ÒÆ' 去搜，一条都搜不到。
    """
    tags = _id3_text(path)
    title = tags.get("TIT2") or ""
    artist = tags.get("TPE1") or ""
    if looks_garbled(title):
        title = ""
    if looks_garbled(artist):
        artist = ""
    if not title:
        title, from_name = split_stem(path.stem)
        artist = artist or from_name
    return title.strip(), artist.strip()


def parse_playlist(path: Path) -> list:
    """解析歌单文本：每行「歌手 - 歌名」或「歌名」，容错序号/时长/扩展名。

    m3u / lrc 里的 #EXTINF、[ti:] 这类行会被跳过。
    """
    raw = b""
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    text = ""
    for enc in ("utf-8-sig", "gbk", "utf-16", "latin-1"):
        try:
            text = raw.decode(enc)
            break
        except Exception:                      # noqa: BLE001
            continue
    items: list = []
    seen: set = set()
    for line in text.replace("\r\n", "\n").split("\n"):
        s = line.strip()
        if not s or s.startswith("#") or s.startswith("["):
            continue
        s = re.sub(r"^\s*\d{1,3}[.、)）]\s*", "", s)          # 1. 2、 (3)
        s = re.sub(r"\[[^\]]*\]", " ", s)                     # [03:45] [推荐]
        s = re.sub(r"\s{2,}", " ", s).strip()
        s = re.sub(r"\.(mp3|flac|m4a|wav|ape|ogg|wma|ncm|kgm)$", "", s,
                   flags=re.I)
        if not s:
            continue
        artist, title = "", s
        for sep in (" - ", " – ", " — ", "\t"):
            if sep in s:
                a, t = s.split(sep, 1)
                if a.strip() and t.strip():
                    artist, title = a.strip(), t.strip()
                break
        key = (_norm(title), _norm(artist))
        if key in seen:
            continue
        seen.add(key)
        items.append((title, artist))
    return items


def safe_name(name: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "_", name).strip(" .") or "歌词"


# ---------------- 拖放支持 ----------------

def enable_drop(widget: tk.Misc, ctx: dict) -> None:
    """接受资源管理器拖入（WM_DROPFILES），文件名进 ctx["queue"]。"""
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

class SourcesDialog:
    """多源管理：一行一个源，格式「名称 = 地址」。

    为什么用一个大文本框而不是一堆列表控件：用户经常是从别处复制几条地址过来，
    直接粘进来最省事，也方便一次改好几行。解析规则见 parse_sources。
    """

    SAMPLE = ("LRCLIB = https://lrclib.net/api/search?track_name={q}&artist_name={a}\n"
              "# 上面这条能直接用；下面是个格式示例，换成你自己的接口即可\n"
              "# 我的源 = https://example.com/lyric?name={q}&singer={a}\n")

    def __init__(self, master, on_ok) -> None:
        self.on_ok = on_ok
        self.scripts: list = [d["path"] for d in SCRIPT_DEFS]
        self.top = tk.Toplevel(master)
        self.top.title("数据源")
        self.top.geometry("740x520")
        self.top.minsize(620, 440)
        self.top.transient(master)
        F = ("Microsoft YaHei", 9)
        FS = ("Microsoft YaHei", 8)

        head = ttk.Frame(self.top, padding=(10, 8, 10, 2))
        head.pack(fill="x")
        # 源全部外置，程序本身不带源；BUILTIN_NAMES 为空时不画这一行
        self.bvars: dict = {}
        if BUILTIN_NAMES:
            rowb = ttk.Frame(head)
            rowb.pack(anchor="w", fill="x")
            ttk.Label(rowb, text="自带源：", font=F).pack(side="left")
            for n in BUILTIN_NAMES:
                v = tk.BooleanVar(value=bool(BUILTIN_ON.get(n, True)))
                self.bvars[n] = v
                ttk.Checkbutton(rowb, text=n, variable=v).pack(side="left", padx=(0, 10))
        ttk.Label(head,
                  text="源的格式：一行一个，名称 = 地址　　{q} = 歌名，{a} = 歌手",
                  font=FS, foreground="#777777", justify="left").pack(anchor="w", pady=(3, 0))
        ttk.Label(head,
                  text="要上传的文件：.py 源包（例如 Plugins\\lyrics-sources\\音乐源合集.py）",
                  font=FS, foreground="#777777", justify="left").pack(anchor="w", pady=(2, 0))

        # 脚本源单独列出来：文本框里只放「名称 = 地址」，.py 传上来之后在文本框里
        # 看不见，用户就没法确认到底传进去没有，也没法删掉传重的那个。
        srow = ttk.Frame(self.top, padding=(10, 4, 10, 0))
        srow.pack(fill="x")
        ttk.Label(srow, text="脚本源：", font=FS).pack(side="left", anchor="n")
        self.slist = tk.Listbox(srow, height=3, font=FS, activestyle="none",
                                selectmode="extended", relief="solid", borderwidth=1,
                                exportselection=False)
        self.slist.pack(side="left", fill="x", expand=True)
        sbt = ttk.Frame(srow)
        sbt.pack(side="left", padx=(6, 0))
        ttk.Button(sbt, text="移除选中", width=9,
                   command=self._drop_sel).pack()
        ttk.Button(sbt, text="全部移除", width=9,
                   command=self._drop_all).pack(pady=(3, 0))

        # 底部按钮栏先占位，否则文本框 expand 会把它挤出窗口外
        bar = ttk.Frame(self.top, padding=(10, 2, 10, 10))
        bar.pack(side="bottom", fill="x")
        box = ttk.Frame(self.top, padding=(10, 4, 10, 4))
        box.pack(fill="both", expand=True)
        self.txt = tk.Text(box, font=F, wrap="none", undo=True,
                           relief="solid", borderwidth=1)
        sb = ttk.Scrollbar(box, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.txt.insert("1.0", format_sources(SRC_DEFS))

        ttk.Button(bar, text="插入示例", width=10,
                   command=self._sample).pack(side="left")
        ttk.Button(bar, text="上传源…", width=10,
                   command=self._import).pack(side="left", padx=6)
        ttk.Button(bar, text="全部清空", width=10,
                   command=lambda: self.txt.delete("1.0", "end")).pack(side="left")
        ttk.Button(bar, text="取消", width=8,
                   command=self.top.destroy).pack(side="right")
        ttk.Button(bar, text="确定", width=8,
                   command=self._ok).pack(side="right", padx=6)
        self._refresh_scripts()
        self.txt.focus_set()

    def _refresh_scripts(self) -> None:
        """把 self.scripts 重画到列表上。"""
        self.slist.delete(0, "end")
        uniq: list = []
        for p in self.scripts:                     # 同一份文件传两次也只留一条
            if not any(same_file(p, q) for q in uniq):
                uniq.append(p)
        self.scripts = uniq
        if not self.scripts:
            self.slist.insert("end", "（还没上传 .py 源包）")
            self.slist.itemconfigure(0, foreground="#999999")
            return
        for p in self.scripts:
            self.slist.insert("end", Path(p).name)

    def _drop_sel(self) -> None:
        sel = list(self.slist.curselection())
        if not self.scripts or not sel:
            messagebox.showinfo("数据源", "先在列表里点选要移除的脚本源。",
                                parent=self.top)
            return
        for i in sorted(sel, reverse=True):
            if i < len(self.scripts):
                del self.scripts[i]
        self._refresh_scripts()

    def _drop_all(self) -> None:
        if not self.scripts:
            return
        if not messagebox.askyesno("数据源", "把 %d 个脚本源全部移除？\n"
                                   "（点「确定」后才真正生效）" % len(self.scripts),
                                   parent=self.top):
            return
        self.scripts = []
        self._refresh_scripts()

    def _sample(self) -> None:
        cur = self.txt.get("1.0", "end")
        add = self.SAMPLE if self.SAMPLE.splitlines()[0] not in cur else ""
        if not add:
            add = self.SAMPLE.splitlines(True)[0]
        if cur.strip() and not cur.endswith("\n"):
            self.txt.insert("end", "\n")
        self.txt.insert("end", add)

    def _import(self) -> None:
        """选文件导入：.py 当脚本源，.txt/.json 当多源文本。"""
        files = filedialog.askopenfilenames(
            parent=self.top, title="选择源文件",
            filetypes=[("源文件", "*.py *.txt *.json"), ("脚本源", "*.py"),
                       ("文本源", "*.txt *.json"), ("全部文件", "*.*")])
        if not files:
            return
        added_txt, added_py, dup = 0, 0, 0
        for f in files:
            p = Path(f)
            if p.suffix.lower() == ".py":
                if any(same_file(str(p), x) for x in self.scripts):
                    dup += 1                       # 同一份文件传第二次，不重复加
                    continue
                self.scripts.append(str(p))
                added_py += 1
                continue
            try:
                raw = p.read_text(encoding="utf-8", errors="replace")
            except Exception as exc:               # noqa: BLE001
                messagebox.showwarning("数据源", "%s 读不出来：%s" % (p.name, exc),
                                       parent=self.top)
                continue
            cur = self.txt.get("1.0", "end")
            if cur.strip() and not cur.endswith("\n"):
                self.txt.insert("end", "\n")
            self.txt.insert("end", raw if raw.endswith("\n") else raw + "\n")
            added_txt += 1
        self._refresh_scripts()
        tip = []
        if added_py:
            tip.append("%d 个脚本源（已列在窗口中间的「脚本源」里）" % added_py)
        if added_txt:
            tip.append("%d 个文本源（已填进下面的文本框）" % added_txt)
        if dup:
            tip.append("%d 个已经传过了，没有重复添加" % dup)
        if tip:
            head = "已导入：\n· " if (added_py or added_txt) else "没有新增：\n· "
            messagebox.showinfo("数据源", head + "\n· ".join(tip)
                                + "\n\n点「确定」才真正保存。", parent=self.top)
        else:
            messagebox.showinfo("数据源", "没导入任何源（文件都取消或读不出来）。",
                                parent=self.top)

    def _ok(self) -> None:
        text = self.txt.get("1.0", "end")
        defs = parse_sources(text)
        if defs:
            bad = [d["url"] for d in defs if not d["url"].startswith(("http://", "https://"))]
            if bad:
                messagebox.showwarning(
                    "数据源", "这些地址不是 http/https 开头，可能填错了：\n\n"
                              + "\n".join(bad[:5]), parent=self.top)
                return
        self.on_ok(text, list(self.scripts),
                   {n: bool(v.get()) for n, v in self.bvars.items()})
        self.top.destroy()


class LyricsApp:
    def __init__(self, root: tk.Tk) -> None:
        self.root = root
        self.rows: list = []
        self.q: queue.Queue = queue.Queue()
        self.cfg = _load_cfg()
        # 内置源的勾选状态（没存过就全开）
        saved = self.cfg.get("builtin")
        if isinstance(saved, dict):
            for n in BUILTIN_NAMES:
                if n in saved:
                    BUILTIN_ON[n] = bool(saved[n])
        # 老的单条配置（custom_url）自动升级成一条源，不让用户重填
        defs = self.cfg.get("sources")
        if not isinstance(defs, list) or not defs:
            old = str(self.cfg.get("custom_url") or "").strip()
            defs = [{"name": DEFAULT_SRC_NAME, "url": old}] if old else []
        # 老版本把内置源地址也存在这儿了，现在自带源本身就能用，重复的删掉
        defs = [d for d in defs
                if not (str(d.get("name") or "") in ("自定义", "LRCLIB")
                        and "lrclib.net/api/search" in str(d.get("url") or ""))]
        if defs != (self.cfg.get("sources") or []):
            self.cfg["sources"] = defs
            _save_cfg(self.cfg)
        apply_sources(defs)
        # 脚本源（.py）单独存路径，启动时重新加载
        for sp in [x for x in (self.cfg.get("scripts") or []) if x]:
            try:
                load_scripts([sp])
            except Exception:                      # noqa: BLE001
                pass
        # 以前重复上传留下的「网易云2」这类重复源，启动时顺手收掉（只留第一条）
        dedupe_scripts()
        paths = []
        for d in SCRIPT_DEFS:
            p = d.get("path") or ""
            if p and not any(same_file(p, q) for q in paths):
                paths.append(p)
        if SCRIPT_DEFS and paths != (self.cfg.get("scripts") or []):
            self.cfg["scripts"] = paths
            _save_cfg(self.cfg)
        self.last_dir = str(self.cfg.get("last_dir") or "")
        self.save_dir = str(self.cfg.get("save_dir") or "")
        self.busy = False
        self._user_picked = False
        self._drop = {"queue": [], "hwnd": 0, "old": None, "ref": None, "ok": False}

        root.title(APP)
        root.geometry("880x660")
        root.minsize(780, 560)
        F = ("Microsoft YaHei", 9)
        FS = ("Microsoft YaHei", 8)

        # ---- 第一行：搜索条件 ----
        top = ttk.Frame(root, padding=(10, 8, 10, 2))
        top.pack(fill="x")
        ttk.Label(top, text="歌名", font=F).pack(side="left")
        self.e_title = ttk.Entry(top, width=24, font=F)
        self.e_title.pack(side="left", padx=(4, 10))
        ttk.Label(top, text="歌手", font=F).pack(side="left")
        self.e_artist = ttk.Entry(top, width=15, font=F)
        self.e_artist.pack(side="left", padx=(4, 10))
        ttk.Label(top, text="时长", font=F).pack(side="left")
        self.e_dur = ttk.Entry(top, width=6, font=F)
        self.e_dur.pack(side="left", padx=(4, 4))
        ttk.Label(top, text="秒", foreground="#888888", font=FS).pack(side="left")
        self.btn_search = ttk.Button(top, text="搜索歌词", width=10,
                                     command=self.do_search)
        self.btn_search.pack(side="right")

        # ---- 第二行：源 / 双语 / 编码 ----
        opt = ttk.Frame(root, padding=(10, 2, 10, 2))
        opt.pack(fill="x")
        ttk.Label(opt, text="数据源", font=FS, foreground="#666666").pack(side="left")
        ttk.Button(opt, text="管理源…", width=10,
                   command=self.open_sources).pack(side="left", padx=(4, 6))
        self.lb_src = ttk.Label(opt, text=self._src_text(), font=FS,
                                foreground="#2b6cb0")
        self.lb_src.pack(side="left")

        self.v_bi = tk.BooleanVar(value=bool(self.cfg.get("bilingual", True)))
        ttk.Checkbutton(opt, text="双语（原文＋翻译）", variable=self.v_bi,
                        command=self._save_opts).pack(side="left", padx=(14, 0))

        ttk.Label(opt, text="编码", font=FS, foreground="#666666").pack(side="left", padx=(12, 2))
        self.v_enc = tk.StringVar(value=self.cfg.get("encoding") or "utf-8-sig")
        enc_names = [n for n, v in ENCODINGS if v == self.v_enc.get()] or [ENCODINGS[0][0]]
        self.cb_enc = ttk.Combobox(opt, width=18, state="readonly",
                                   values=[n for n, _v in ENCODINGS])
        self.cb_enc.set(enc_names[0])
        self.cb_enc.pack(side="left")
        self.cb_enc.bind("<<ComboboxSelected>>", lambda _e: self._save_opts())

        # ---- 第三行：保存位置 ----
        opt2 = ttk.Frame(root, padding=(10, 2, 10, 4))
        opt2.pack(fill="x")
        ttk.Label(opt2, text="保存到", font=FS, foreground="#666666").pack(side="left")
        self.lb_dir = ttk.Label(opt2, text=self._dir_text(), font=FS, foreground="#2b6cb0")
        self.lb_dir.pack(side="left", padx=(4, 6))
        ttk.Button(opt2, text="选文件夹…", width=10,
                   command=self.pick_save_dir).pack(side="left")
        ttk.Button(opt2, text="清空", width=6,
                   command=self.clear_save_dir).pack(side="left", padx=4)
        ttk.Label(opt2, text="（空＝跟歌曲放一起 / 单曲保存时弹框选）",
                  font=FS, foreground="#999999").pack(side="left", padx=(6, 0))

        # ---- 结果表 ----
        mid = ttk.Frame(root, padding=(10, 0, 10, 0))
        mid.pack(fill="both", expand=False)
        cols = ("src", "title", "artist", "dur", "sync", "bi", "score")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=7)
        for c, w, t in (("src", 62, "来源"), ("title", 250, "歌名"),
                        ("artist", 175, "歌手"), ("dur", 58, "时长"),
                        ("sync", 58, "时间轴"), ("bi", 48, "翻译"),
                        ("score", 55, "匹配")):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w" if c in ("title", "artist") else "center")
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self.on_pick)
        self.tree.bind("<Double-1>", lambda _e: self.preview_current())
        self.tree.bind("<Button-3>", self._popup)
        self.menu = tk.Menu(root, tearoff=0)
        self.menu.add_command(label="复制「歌手 - 歌名」", command=self._copy_meta)
        self.menu.add_command(label="在浏览器里搜歌词", command=self._web_search)

        # ---- 预览 ----
        low = ttk.Frame(root, padding=(10, 6, 10, 0))
        self.txt = tk.Text(low, wrap="none", font=("Microsoft YaHei", 9), undo=True)
        tsb = ttk.Scrollbar(low, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=tsb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        tsb.pack(side="right", fill="y")

        # ---- 按钮 ----
        bar = ttk.Frame(root, padding=(10, 6, 10, 2))
        ttk.Button(bar, text="保存为 .lrc", width=12, command=self.save_lrc).pack(side="left")
        ttk.Button(bar, text="存为 .txt", width=10, command=self.save_txt).pack(side="left", padx=6)
        ttk.Button(bar, text="复制", width=6, command=self.copy_text).pack(side="left")
        ttk.Button(bar, text="打开所在文件夹", width=14,
                   command=self.open_dir).pack(side="left", padx=6)

        ttk.Button(bar, text="歌单批量…", width=11,
                   command=self.batch_playlist).pack(side="right")
        ttk.Button(bar, text="文件夹批量…", width=13,
                   command=self.batch_folder).pack(side="right", padx=6)

        # ---- 状态栏 ----
        st = ttk.Frame(root, padding=(12, 0, 12, 6))
        st.pack(side="bottom", fill="x")
        bar.pack(side="bottom", fill="x")
        low.pack(fill="both", expand=True)
        self.pb = ttk.Progressbar(st, mode="determinate", length=120)
        self.lb = ttk.Label(st, text="填歌名（最好带歌手）→ 搜索 → 挑一条 → 保存；"
                                     "也可以直接把 .txt 歌单拖进这个窗口",
                            foreground="#666666", font=FS)
        self.lb.pack(side="left")
        self.pb.pack(side="right")

        self.e_title.bind("<Return>", lambda _e: self.do_search())
        self.e_artist.bind("<Return>", lambda _e: self.do_search())
        self.e_dur.bind("<Return>", lambda _e: self.do_search())
        self.root.after(200, self._drain)
        self.root.after(600, self._setup_drop)
        self.e_title.focus_set()

    # ---- 选项 ----
    def _enc(self) -> str:
        name = self.cb_enc.get()
        for n, v in ENCODINGS:
            if n == name:
                return v
        return "utf-8-sig"

    def _sources(self) -> list:
        return [n for n in SOURCE_NAMES if SEARCHERS.get(n)]

    def _src_text(self) -> str:
        names = self._sources()
        if not names:
            return "还没有源：点「管理源…」→ 上传源…"
        return "%d 个：%s" % (len(names), "、".join(names))

    def open_sources(self) -> None:
        SourcesDialog(self.root, self._apply_src_text)

    def _apply_src_text(self, text: str, scripts: list | None = None,
                        builtin: dict | None = None) -> None:
        defs = parse_sources(text)
        if builtin is not None:
            set_builtin(builtin)
            self.cfg["builtin"] = dict(BUILTIN_ON)
        apply_sources(defs)
        self.cfg["sources"] = defs
        self.cfg.pop("custom_url", None)
        if scripts is not None:
            # 先全撤再按用户这份列表重装：不然删掉的源还挂在 SEARCHERS 里，
            # 改名撞车的（传重了变成「xxx2」）也清不掉。
            drop_scripts()
            ok, errs = load_scripts(scripts)       # 里面已经按名字收过重
            # 一个源包文件可能注册好几个源，路径要去重后再存
            kept, seen = [], set()
            for d in SCRIPT_DEFS:
                p = d.get("path") or ""
                if p and not any(same_file(p, q) for q in seen):
                    seen.add(p)
                    kept.append(p)
            self.cfg["scripts"] = kept
            if errs:
                messagebox.showwarning("数据源", "有些脚本没能加载：\n\n" + "\n".join(errs),
                                       parent=self.root)
        _save_cfg(self.cfg)
        try:
            self.lb_src.configure(text=self._src_text())
        except Exception:                          # noqa: BLE001
            pass
        n_scr = len({d.get("path") for d in SCRIPT_DEFS})
        self.say("数据源已保存：%d 个源%s" % (
            len(self._sources()), ("（其中脚本源 %d 个）" % n_scr) if n_scr else ""))

    def _save_opts(self) -> None:
        self.cfg["bilingual"] = bool(self.v_bi.get())
        self.cfg["encoding"] = self._enc()
        _save_cfg(self.cfg)

    def _dir_text(self) -> str:
        return self.save_dir or "（未指定：跟歌曲放一起）"

    def pick_save_dir(self) -> None:
        d = filedialog.askdirectory(parent=self.root, title="歌词保存到哪个文件夹",
                                    initialdir=self.save_dir or self.last_dir or None)
        if not d:
            return
        self.save_dir = d
        self.cfg["save_dir"] = d
        _save_cfg(self.cfg)
        self.lb_dir.configure(text=self._dir_text())
        self.say("保存目录：%s" % d)

    def clear_save_dir(self) -> None:
        self.save_dir = ""
        self.cfg.pop("save_dir", None)
        _save_cfg(self.cfg)
        self.lb_dir.configure(text=self._dir_text())

    # ---- 小工具 ----
    def say(self, text: str) -> None:
        try:
            self.lb.configure(text=text)
        except Exception:                          # noqa: BLE001
            pass

    def _drain(self) -> None:
        # 每个回调单独兜住：以前这里一抛异常，after 链就断了，
        # 之后批量结束、进度条、状态栏全都不再更新，看着像「没有任何提示」。
        try:
            while True:
                fn, args = self.q.get_nowait()
                try:
                    fn(*args)
                except Exception as exc:           # noqa: BLE001
                    try:
                        self.say("出错了：%s" % str(exc)[:60])
                    except Exception:              # noqa: BLE001
                        pass
        except queue.Empty:
            pass
        finally:
            try:
                self.root.after(150, self._drain)
            except Exception:                      # noqa: BLE001
                pass                               # 窗口已经关了

    def _dur(self) -> float:
        try:
            return float(self.e_dur.get().strip() or 0)
        except Exception:                          # noqa: BLE001
            return 0.0

    def _setup_drop(self) -> None:
        enable_drop(self.root, self._drop)
        self.root.after(1200, self._watch_drop)

    def _watch_drop(self) -> None:
        files = list(self._drop.get("queue") or [])
        self._drop["queue"] = []
        for f in files:
            p = Path(f)
            if p.is_dir():
                self.run_folder(p)
            elif p.suffix.lower() in TEXT_EXT:
                self.run_playlist(p)
            elif p.suffix.lower() in AUDIO_EXT:
                self.load_from_file(p)
        self.root.after(600, self._watch_drop)

    def load_from_file(self, p: Path) -> None:
        """把一个音频文件的信息填进搜索框。"""
        title, artist = guess_meta(p)
        self.e_title.delete(0, "end")
        self.e_title.insert(0, title)
        self.e_artist.delete(0, "end")
        self.e_artist.insert(0, artist)
        self._last_file = p
        self.say("已从文件读取：%s" % p.name)
        if title:
            self.do_search()

    # ---- 搜索 ----
    def do_search(self) -> None:
        if self.busy:
            return
        title = self.e_title.get().strip()
        artist = self.e_artist.get().strip()
        if not title:
            messagebox.showinfo(APP, "先填歌名。", parent=self.root)
            return
        names = self._sources()
        if not names:
            messagebox.showinfo(
                APP,
                "现在还没有任何源。\n\n点「管理源…」→「上传源…」，选一个 .py 源包就行。\n"
                "软件里带了一个：Plugins\\lyrics-sources\\音乐源合集.py，\n"
                "一个文件包含 5 个源（网易云 / QQ音乐 / 酷狗 / LRCLIB / LRCLIB宽松）。\n\n"
                "也可以自己在文本框里写一行：名称 = 地址（{q}=歌名，{a}=歌手）。",
                parent=self.root)
            self.open_sources()
            return
        self._save_opts()                      # 让刚改的选项立刻生效
        self.busy = True
        self._user_picked = False
        self.say("正在问 %d 个源：%s…" % (len(names), "、".join(names)))
        dur = self._dur()

        def partial(snapshot):
            self.q.put((self._show_rows, (snapshot, [], title, artist, False)))

        def work():
            try:
                # 只有一个源时给它更长的预算：就靠它一个人，慢一点也得等，
                # 9 秒对海外接口（比如 lrclib）经常不够，会被误判成"没搜到"。
                budget = 22.0 if len(names) == 1 else 20.0
                rows, errs = search_multi(title, artist, dur, names, budget, partial)
            except Exception as exc:               # noqa: BLE001
                rows, errs = [], [str(exc)[:50]]
            self.q.put((self._show_rows, (rows, errs, title, artist, True)))

        threading.Thread(target=work, daemon=True).start()

    def _show_rows(self, rows: list, errs: list, title: str, artist: str,
                   final: bool = True) -> None:
        if final:
            self.busy = False
            if self._user_picked:
                return                         # 用户已经挑好了，别动他的列表
        elif self._user_picked:
            return
        self.rows = rows
        self.tree.delete(*self.tree.get_children())
        for i, r in enumerate(rows):
            self.tree.insert("", "end", iid=str(i), values=(
                r.get("src"), r.get("title"), r.get("artist"),
                _fmt_time(r.get("dur")),
                "有" if r.get("synced") else ("待取" if r.get("_lazy") else "无"),
                "有" if r.get("trans") else "-",
                r.get("score")))
        if not rows:
            self.say("都没搜到。换个写法试试（只填歌名、去掉版本后缀）"
                     + ("；" + "；".join(errs) if errs else ""))
            return
        best = rows[0]
        tip = "搜到 %d 条（%d 个源），最佳：%s · %s（匹配 %d）" % (
            len(rows), len({x.get("src") for x in rows}),
            best.get("title"), best.get("artist"), best.get("score"))
        if errs:
            tip += "；" + "；".join(errs)
        self.say(tip)
        if not self._user_picked:
            self.tree.selection_set("0")
            self.tree.focus("0")

    def on_pick(self, _e=None) -> None:
        sel = self.tree.selection()
        if not sel:
            return
        self._user_picked = True
        idx = int(sel[0])
        if idx >= len(self.rows):
            return
        r = self.rows[idx]
        if r.get("synced") or r.get("plain"):
            self._fill_text(r)
            if not r.get("trans") and r.get("_lazy"):
                self._lazy_trans(r)
            return
        if not r.get("_lazy"):
            self._fill_text(r)
            return
        self.say("正在取歌词…")

        def work():
            try:
                fetch_lyric(r)
            except Exception as exc:               # noqa: BLE001
                self.q.put((self.say, ("取歌词失败：%s" % str(exc)[:50],)))
                return
            self.q.put((self._after_fetch, (r,)))

        threading.Thread(target=work, daemon=True).start()

    def _lazy_trans(self, r: dict) -> None:
        """已经有原文、只缺翻译时补一次（有的源一次就把两样都给了）。"""
        def work():
            try:
                fetch_lyric(r)
            except Exception:                      # noqa: BLE001
                return
            self.q.put((self._after_fetch, (r,)))

        threading.Thread(target=work, daemon=True).start()

    def _after_fetch(self, r: dict) -> None:
        for i, x in enumerate(self.rows):
            if x is r:
                self.tree.set(str(i), "sync", "有" if r.get("synced") else "无")
                self.tree.set(str(i), "bi", "有" if r.get("trans") else "-")
                break
        self._fill_text(r)
        self.say("取到了（翻译：%s）" % ("有" if r.get("trans") else "无"))

    def _body(self, r: dict) -> str:
        body = r.get("synced") or r.get("plain") or ""
        if not body:
            return ""
        body = _lrc_fix(body)
        if self.v_bi.get() and r.get("trans"):
            body = merge_bilingual(body, r.get("trans"))
        return body

    def _fill_text(self, r: dict) -> None:
        body = self._body(r)
        self.txt.delete("1.0", "end")
        self.txt.insert("1.0", body)
        if not body:
            self.say("这条没有歌词内容")

    def preview_current(self) -> None:
        r = self._current()
        if r:
            self._fill_text(r)

    # ---- 保存 ----
    def _current(self):
        sel = self.tree.selection()
        if not sel:
            return None
        idx = int(sel[0])
        return self.rows[idx] if idx < len(self.rows) else None

    def _default_name(self, ext: str) -> str:
        r = self._current() or {}
        t = r.get("title") or self.e_title.get().strip() or "歌词"
        a = r.get("artist") or self.e_artist.get().strip()
        return safe_name(("%s - %s" % (a, t)) if a else t) + ext

    def save_lrc(self) -> None:
        self._save(".lrc")

    def save_txt(self) -> None:
        self._save(".txt")

    def _save(self, ext: str) -> None:
        body = self.txt.get("1.0", "end").strip()
        if not body:
            messagebox.showinfo(APP, "还没有歌词内容。", parent=self.root)
            return
        # 单曲：优先用「保存到」的目录，否则弹框让人选
        init_dir = self.save_dir or self.last_dir or None
        path = filedialog.asksaveasfilename(
            parent=self.root, title="保存歌词",
            initialdir=init_dir,
            initialfile=self._default_name(ext),
            defaultextension=ext,
            filetypes=[("歌词文件", "*" + ext), ("所有文件", "*.*")])
        if not path:
            return
        try:
            p = Path(path)
            enc = self._enc() if ext == ".lrc" else "utf-8"
            write_text(p, body + "\n", enc)
            self.last_dir = str(p.parent)
            self.cfg["last_dir"] = self.last_dir
            _save_cfg(self.cfg)
            self.say("已保存：%s（%s）" % (p.name, enc))
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror(APP, "保存失败：%s" % exc, parent=self.root)

    def copy_text(self) -> None:
        body = self.txt.get("1.0", "end").strip()
        if not body:
            return
        self.root.clipboard_clear()
        self.root.clipboard_append(body)
        self.say("已复制到剪贴板")

    def open_dir(self) -> None:
        d = self.save_dir or self.last_dir
        if not d or not Path(d).is_dir():
            messagebox.showinfo(APP, "还没有保存过歌词，先存一首。", parent=self.root)
            return
        try:
            os.startfile(d)                        # noqa: S606
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror(APP, str(exc), parent=self.root)

    def _copy_meta(self) -> None:
        r = self._current()
        if not r:
            return
        txt = "%s - %s" % (r.get("artist"), r.get("title")) if r.get("artist") else str(r.get("title"))
        self.root.clipboard_clear()
        self.root.clipboard_append(txt)
        self.say("已复制：%s" % txt)

    def _web_search(self) -> None:
        r = self._current()
        if not r:
            return
        q = urllib.parse.quote("%s %s 歌词" % (r.get("artist") or "", r.get("title") or ""))
        webbrowser.open("https://www.baidu.com/s?wd=" + q)

    def _popup(self, e) -> None:
        iid = self.tree.identify_row(e.y)
        if iid:
            self.tree.selection_set(iid)
            self.menu.tk_popup(e.x_root, e.y_root)

    # ---- 核心：搜一首并落盘 ----
    def save_one(self, title: str, artist: str, dur: float, out_dir: Path,
                 names: list, note: str = "", as_name: str = "",
                 why: dict | None = None) -> bool:
        """下一首并写成 .lrc。why 非空时把没成的理由写进 why["reason"]。"""
        def no(reason: str) -> bool:
            if why is not None:
                why["reason"] = reason
            return False

        rows, errs = search_multi(title, artist, dur, names, 9.0)
        best = rows[0] if rows else None
        # 歌手写错一个字会把分数拉到线以下，这时丢掉歌手再问一遍。
        # 「某首歌 - 歌手名写错」原本只有 42 分，去掉歌手就是 68 分，够用了。
        if artist and (not best or best.get("score", 0) < AUTO_SCORE):
            rows2, _errs2 = search_multi(title, "", dur, names, 6.0)
            if rows2 and (not best or rows2[0].get("score", 0) > best.get("score", 0)):
                best = rows2[0]
                errs = []
        if not best:
            return no("所有源都没返回结果" + ("（%s）" % errs[0][:40] if errs else ""))
        got = best.get("score", 0)
        # 文件名写错一个字（「在说再见」/「先说再见」）时，拿候选里最接近的标题
        # 当线索再搜一遍——错的那次只能拿到 -2 分，纠过来就是 90 分。
        if got < AUTO_SCORE and rows:
            hint = near_title(rows, title)
            if hint and _norm(hint) != _norm(title):
                for use_artist in ([artist, ""] if artist else [""]):
                    rows3, _e3 = search_multi(hint, use_artist, dur, names, 6.0)
                    if rows3 and rows3[0].get("score", 0) > got:
                        best = rows3[0]
                        got = best.get("score", 0)
                    if got >= AUTO_SCORE:
                        break
        if got < AUTO_SCORE:
            return no("最像的一首只有 %d 分（要 %d 分才算）" % (got, AUTO_SCORE))
        try:
            fetch_lyric(best)
        except Exception as exc:                   # noqa: BLE001
            return no("拿到候选但取词失败：%s" % str(exc)[:40])
        body = best.get("synced") or best.get("plain") or ""
        if not body:
            return no("候选里没有歌词正文")
        body = _lrc_fix(body)
        if self.v_bi.get() and best.get("trans"):
            body = merge_bilingual(body, best.get("trans"))
        # 批量补歌词时用 as_name（跟 mp3 同名），否则播放器按名字找不到歌词
        name = safe_name(as_name or ((("%s - %s" % (artist, title)) if artist else title))) + ".lrc"
        try:
            write_text(out_dir / name, body, self._enc())
            return True
        except Exception as exc:                   # noqa: BLE001
            return no("写文件失败：%s" % str(exc)[:40])

    # ---- 批量：文件夹 ----
    def batch_folder(self) -> None:
        d = filedialog.askdirectory(parent=self.root, title="选一个放歌的文件夹")
        if not d:
            return
        self.run_folder(Path(d))

    def run_folder(self, root_dir: Path) -> None:
        if self.busy:
            return
        try:
            files = sorted([p for p in root_dir.iterdir()
                            if p.is_file() and p.suffix.lower() in AUDIO_EXT])
        except OSError:
            return
        if not files:
            messagebox.showinfo(APP, "这个文件夹里没有音频文件。", parent=self.root)
            return
        todo = [p for p in files if not p.with_suffix(".lrc").exists()]
        skip = len(files) - len(todo)
        if not todo:
            messagebox.showinfo(APP, "这个文件夹里的歌都已经有 .lrc 了。",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                APP, "共 %d 首，%d 首缺歌词（%d 首已有，跳过）。\n"
                     "歌词写到：%s\n开始？"
                     % (len(files), len(todo), skip,
                        self.save_dir or (str(root_dir) + "（跟歌曲放一起）")),
                parent=self.root):
            return
        out_dir = Path(self.save_dir) if self.save_dir else root_dir
        try:
            out_dir.mkdir(parents=True, exist_ok=True)
        except OSError:
            out_dir = root_dir
        names = self._sources()
        self.busy = True
        self.pb.configure(maximum=len(todo), value=0)

        def work():
            ok = 0
            fails: list = []
            for i, p in enumerate(todo, 1):
                self.q.put((self.say, ("(%d/%d) %s" % (i, len(todo), p.name),)))
                self.q.put((self.pb.configure, ({"value": i},)))
                why: dict = {}
                try:
                    title, artist = guess_meta(p)
                    if title and self.save_one(title, artist, 0, out_dir, names,
                                               as_name=p.stem, why=why):
                        ok += 1
                    else:
                        fails.append("%s —— %s" % (
                            p.name, why.get("reason") or ("没认出歌名" if not title else "没配上")))
                except Exception as exc:           # noqa: BLE001
                    fails.append("%s —— 出错：%s" % (p.name, str(exc)[:50]))
                time.sleep(0.2)                    # 别把接口打急了
            self.q.put((self._batch_done, (ok, len(fails), out_dir, fails)))

        threading.Thread(target=work, daemon=True).start()

    # ---- 批量：歌单文本 ----
    def batch_playlist(self) -> None:
        f = filedialog.askopenfilename(
            parent=self.root, title="选歌单文本（每行一首：歌手 - 歌名）",
            initialdir=self.last_dir or None,
            filetypes=[("歌单/文本", "*.txt *.lrc *.m3u *.m3u8 *.lst *.csv"),
                       ("所有文件", "*.*")])
        if not f:
            return
        self.run_playlist(Path(f))

    def run_playlist(self, path: Path) -> None:
        if self.busy:
            return
        items = parse_playlist(path)
        if not items:
            messagebox.showinfo(APP, "这个文件里没解析出歌名。\n"
                                     "格式：每行一首，建议写成「歌手 - 歌名」。",
                                parent=self.root)
            return
        out_dir_s = self.save_dir
        if not out_dir_s:
            d = filedialog.askdirectory(parent=self.root,
                                        title="歌词存到哪个文件夹（%d 首）" % len(items),
                                        initialdir=self.last_dir or None)
            if not d:
                return
            out_dir_s = d
            self.save_dir = d
            self.cfg["save_dir"] = d
            _save_cfg(self.cfg)
            self.lb_dir.configure(text=self._dir_text())
        out_dir = Path(out_dir_s)
        if not messagebox.askyesno(
                APP, "歌单里共 %d 首：\n%s%s\n\n歌词写到：%s\n开始匹配？"
                     % (len(items), "、".join(t for t, _a in items[:6]),
                        " …" if len(items) > 6 else "", out_dir),
                parent=self.root):
            return
        names = self._sources()
        self.busy = True
        self.pb.configure(maximum=len(items), value=0)

        def work():
            ok = miss = 0
            fails = []
            for i, (title, artist) in enumerate(items, 1):
                self.q.put((self.say, ("(%d/%d) %s" % (i, len(items),
                                                       ("%s - %s" % (artist, title)).strip(" -")))))
                self.q.put((self.pb.configure, ({"value": i},)))
                try:
                    if self.save_one(title, artist, 0, out_dir, names):
                        ok += 1
                    else:
                        miss += 1
                        fails.append(("%s - %s" % (artist, title)).strip(" -"))
                except Exception:                  # noqa: BLE001
                    miss += 1
                    fails.append(title)
                time.sleep(0.2)
            self.q.put((self._batch_done, (ok, miss, out_dir, fails)))

        threading.Thread(target=work, daemon=True).start()

    def _batch_done(self, ok: int, miss: int, out_dir: Path, fails=None) -> None:
        self.busy = False
        self.pb.configure(value=0)
        self.say("批量完成：成功 %d 首，没配上 %d 首" % (ok, miss))
        if miss:
            msg = ("完成。\n\n成功 %d 首，没配上 %d 首。\n歌词在：%s"
                   % (ok, miss, out_dir))
            if fails:
                msg += "\n\n没配上的：\n" + "\n".join(fails[:15])
                if len(fails) > 15:
                    msg += "\n…… 还有 %d 首" % (len(fails) - 15)
            msg += "\n\n这些可以在「搜歌词」里把歌名歌手改一改手动下。"
        else:
            msg = "完成。\n\n%d 首都配上了。\n歌词在：%s" % (ok, out_dir)
        try:
            self.root.lift()
            self.root.focus_force()
        except Exception:                          # noqa: BLE001
            pass
        messagebox.showinfo(APP, msg, parent=self.root)


def main() -> int:
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:                              # noqa: BLE001
        pass
    LyricsApp(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())