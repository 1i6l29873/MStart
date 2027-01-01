# -*- coding: utf-8 -*-
"""网易云音乐 —— 歌词源脚本。

用法：歌词下载器 → 管理源… → 从文件导入… → 选这个文件 → 确定。

这是一个"两步"接口：先按歌名搜出歌曲 id，再用 id 取歌词。
写成脚本就不受"一个地址"的限制了，想请求几次都行。

脚本要提供两样东西：
    NAME   —— 显示在「来源」列里的名字
    search(title, artist) -> [(歌名, 歌手, 歌词文本), ...]
"""
import json
import urllib.parse
import urllib.request

NAME = "网易云"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _get(url, referer="https://music.163.com/"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def search(title, artist=""):
    kw = ("%s %s" % (title, artist)).strip()
    url = ("https://music.163.com/api/search/get/web?csrf_token=&type=1&offset=0"
           "&total=true&limit=10&s=" + urllib.parse.quote(kw))
    data = _get(url)
    songs = ((data.get("result") or {}).get("songs") or [])
    out = []
    for s in songs[:6]:
        sid = s.get("id")
        if not sid:
            continue
        try:
            lyr = _get("https://music.163.com/api/song/lyric?id=%s&lv=1&kv=1&tv=-1" % sid)
        except Exception:
            continue
        main = ((lyr.get("lrc") or {}).get("lyric") or "")
        if not main.strip():
            continue
        out.append((s.get("name") or title,
                    "、".join(a.get("name", "") for a in (s.get("artists") or [])),
                    main))
    return out