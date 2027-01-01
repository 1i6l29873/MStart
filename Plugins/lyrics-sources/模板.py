# -*- coding: utf-8 -*-
"""自己写一个歌词源 —— 复制这个文件，改掉 NAME 和 search 里的请求地址即可。

测试方法：命令行跑
    python 模板.py
能打印出歌词就算通了，再拿去「管理源 → 从文件导入」里用。
"""
import json
import urllib.parse
import urllib.request

# 显示在「来源」列里的名字
NAME = "我的源"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _json(url, referer=""):
    req = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(req, timeout=10) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def search(title, artist=""):
    """返回 [(歌名, 歌手, 歌词LRC), ...]，没有就返回 []。"""
    kw = ("%s %s" % (title, artist)).strip()
    # ↓↓↓ 换成你要用的接口
    url = "https://example.com/api/search?q=" + urllib.parse.quote(kw)
    try:
        data = _json(url)
    except Exception:
        return []

    out = []
    for it in (data.get("list") or [])[:5]:
        lrc = it.get("lyric") or ""
        if not lrc.strip():
            continue
        out.append((it.get("name") or title, it.get("singer") or artist, lrc))
    return out


if __name__ == "__main__":
    for name, who, lrc in search("晴天", "周杰伦"):
        print("%s - %s" % (name, who))
        print("\n".join(lrc.splitlines()[:6]))
        break
    else:
        print("没取到歌词，检查接口地址")