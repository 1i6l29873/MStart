# -*- coding: utf-8 -*-
"""酷狗音乐 —— 歌词源脚本。

用法：歌词下载器 → 管理源… → 从文件导入… → 选这个文件 → 确定。

酷狗也是两步：先搜出 hash（候选表里叫 FileHash），再拿 hash 换歌词下载地址。
"""
import json
import urllib.parse
import urllib.request

NAME = "酷狗"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _json(url, referer="https://www.kugou.com/"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def search(title, artist=""):
    kw = ("%s %s" % (title, artist)).strip()
    data = _json("https://songsearch.kugou.com/song_search_v2?keyword=%s&page=1"
                 "&pagesize=10&platform=WebFilter&tag=em&filter=2&iscorrection=1"
                 % urllib.parse.quote(kw))
    songs = ((data.get("data") or {}).get("lists") or [])
    out = []
    for s in songs[:6]:
        h = s.get("FileHash") or s.get("EMixSongID")
        if not h:
            continue
        try:
            cand = _json("https://krcs.kugou.com/search?ver=1&man=yes&client=mobi"
                         "&keyword=%s&duration=&hash=%s"
                         % (urllib.parse.quote(kw), h),
                         referer="https://www.kugou.com/")
            items = cand.get("candidates") or []
            if not items:
                continue
            cid = items[0].get("id")
            key = items[0].get("accesskey")
            if not cid or not key:
                continue
            got = _json("https://lyrics.kugou.com/download?ver=1&client=pc&id=%s"
                        "&accesskey=%s&fmt=lrc&charset=utf8" % (cid, key),
                        referer="https://www.kugou.com/")
        except Exception:
            continue
        content = got.get("content") or ""
        if not content:
            continue
        try:
            import base64
            lrc = base64.b64decode(content).decode("utf-8", "replace")
        except Exception:
            lrc = content
        if not lrc.strip():
            continue
        out.append((s.get("SongName") or title,
                    s.get("SingerName") or artist,
                    lrc))
    return out