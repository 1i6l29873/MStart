# -*- coding: utf-8 -*-
"""QQ音乐 —— 歌词源脚本。

用法：歌词下载器 → 管理源… → 从文件导入… → 选这个文件 → 确定。
同样是两步：先搜 songmid，再按 songmid 取歌词。
"""
import json
import urllib.parse
import urllib.request

NAME = "QQ音乐"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _get(url, referer="https://y.qq.com/"):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=10) as r:
        text = r.read().decode("utf-8", "replace")
    # QQ 音乐有些接口会包一层 callback(...)，去掉再用
    i, j = text.find("("), text.rfind(")")
    if text.strip().startswith(("callback", "MusicJsonCallback")) and 0 < i < j:
        text = text[i + 1:j]
    return json.loads(text)


def search(title, artist=""):
    kw = ("%s %s" % (title, artist)).strip()
    url = ("https://c.y.qq.com/soso/fcgi-bin/client_search_cp?p=1&n=10&w="
           + urllib.parse.quote(kw) + "&format=json")
    data = _get(url)
    songs = (((data.get("data") or {}).get("song") or {}).get("list") or [])
    out = []
    for s in songs[:6]:
        mid = s.get("songmid")
        if not mid:
            continue
        try:
            lyr = _get("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
                       "?songmid=%s&format=json&nobase64=1" % mid,
                       referer="https://y.qq.com/portal/player.html")
        except Exception:
            continue
        main = lyr.get("lyric") or ""
        if not main.strip():
            continue
        # 接口给的是 HTML 实体转义过的，换回来
        main = (main.replace("&apos;", "'").replace("&quot;", '"')
                    .replace("&lt;", "<").replace("&gt;", ">")
                    .replace("&amp;", "&"))
        out.append((s.get("songname") or title,
                    "、".join(x.get("name", "") for x in (s.get("singer") or [])),
                    main))
    return out