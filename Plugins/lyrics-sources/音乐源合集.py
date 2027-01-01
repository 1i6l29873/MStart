# -*- coding: utf-8 -*-
"""音乐源合集 —— 一个文件 5 个歌词源，直接上传到歌词下载器即可。

怎么用
------
歌词下载器 → 管理源… → 上传源… → 选这个文件 → 确定
导入后「数据源」那一行会变成「5 个：网易云、QQ音乐、酷狗、LRCLIB、LRCLIB宽松」。

里面有什么
----------
  网易云       两步：先按歌名搜 id，再用 id 取词
  QQ音乐       两步：先搜 songmid，再取词
  酷狗         三步：搜 hash → 换 id/accesskey → 取词
  LRCLIB       一步：按歌名+歌手查，速度最快
  LRCLIB宽松   只按歌名查，歌名带 (Live) 之类的后缀也能捞到

想拆开只留几个：把这个文件复制一份，删掉 SOURCES 里不要的那几行即可。
想自己加源：照单文件脚本的写法（NAME + search）另写一个 .py，两个可以同时上传。
"""
import base64
import json
import time
import urllib.parse
import urllib.request

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _req(url, referer="", timeout=12):
    r = urllib.request.Request(url, headers={"User-Agent": UA, "Referer": referer})
    with urllib.request.urlopen(r, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _json(url, referer="", timeout=12, wrap=""):
    text = _req(url, referer, timeout)
    if wrap and text.strip().startswith(wrap):
        i, j = text.find("("), text.rfind(")")
        if 0 < i < j:
            text = text[i + 1:j]
    return json.loads(text)


# ---------------------------------------------------------------- 网易云
def netease(title, artist=""):
    kw = ("%s %s" % (title, artist)).strip()
    data = _json("https://music.163.com/api/search/get/web?csrf_token=&type=1"
                 "&offset=0&total=true&limit=10&s=" + urllib.parse.quote(kw))
    out = []
    for s in (((data.get("result") or {}).get("songs")) or [])[:6]:
        sid = s.get("id")
        if not sid:
            continue
        try:
            lyr = _json("https://music.163.com/api/song/lyric?id=%s&lv=1&kv=1&tv=-1" % sid)
        except Exception:
            continue
        main = (lyr.get("lrc") or {}).get("lyric") or ""
        if not main.strip():
            continue
        out.append((s.get("name") or title,
                    "、".join(a.get("name", "") for a in (s.get("artists") or [])),
                    main))
    return out


# ---------------------------------------------------------------- QQ音乐
def qq(title, artist=""):
    kw = ("%s %s" % (title, artist)).strip()
    data = _json("https://c.y.qq.com/soso/fcgi-bin/client_search_cp?p=1&n=10&w="
                 + urllib.parse.quote(kw) + "&format=json", "https://y.qq.com/")
    songs = ((((data.get("data") or {}).get("song")) or {}).get("list")) or []
    out = []
    for s in songs[:6]:
        mid = s.get("songmid")
        if not mid:
            continue
        try:
            lyr = _json("https://c.y.qq.com/lyric/fcgi-bin/fcg_query_lyric_new.fcg"
                        "?songmid=%s&format=json&nobase64=1" % mid,
                        "https://y.qq.com/portal/player.html")
        except Exception:
            continue
        main = (lyr.get("lyric") or "")
        if not main.strip():
            continue
        main = (main.replace("&apos;", "'").replace("&quot;", '"')
                    .replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&"))
        out.append((s.get("songname") or title,
                    "、".join(x.get("name", "") for x in (s.get("singer") or [])),
                    main))
    return out


# ---------------------------------------------------------------- 酷狗
def kugou(title, artist=""):
    kw = ("%s %s" % (artist, title)).strip() or title
    data = _json("https://songsearch.kugou.com/song_search_v2?keyword=%s&page=1"
                 "&pagesize=10&userid=-1&clientver=&platform=WebFilter&filter=2"
                 "&iscorrection=1&privilege_filter=0"
                 % urllib.parse.quote(kw), "https://www.kugou.com/")
    lists = ((data.get("data") or {}).get("lists")) or []
    out = []
    for s in lists[:6]:
        h = s.get("FileHash")
        if not h:
            continue
        try:
            cand = _json("https://krcs.kugou.com/search?ver=1&man=yes&client=mobi"
                         "&keyword=%s&duration=&hash=%s"
                         % (urllib.parse.quote(kw), h), "https://www.kugou.com/")
            items = cand.get("candidates") or []
            if not items:
                continue
            cid, key = items[0].get("id"), items[0].get("accesskey")
            if not cid or not key:
                continue
            got = _json("https://lyrics.kugou.com/download?ver=1&client=pc&id=%s"
                        "&accesskey=%s&fmt=lrc&charset=utf8" % (cid, key),
                        "https://www.kugou.com/")
        except Exception:
            continue
        content = got.get("content") or ""
        if not content:
            continue
        try:
            lrc = base64.b64decode(content).decode("utf-8", "ignore")
        except Exception:
            lrc = content
        if lrc.strip():
            out.append((s.get("SongName") or title, s.get("SingerName") or artist, lrc))
    return out


# ---------------------------------------------------------------- LRCLIB
def _lrclib(params):
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode(params)
    data = None
    # LRCLIB 同一 IP 短时间连打会不理人，等 1.5 秒再试一次基本就通
    for _attempt in range(2):
        try:
            data = json.loads(_req(url, timeout=14))
            break
        except Exception:
            time.sleep(1.5)
    out = []
    for it in (data if isinstance(data, list) else [])[:20]:
        lrc = it.get("syncedLyrics") or it.get("plainLyrics") or ""
        if not lrc.strip():
            continue
        out.append((it.get("trackName") or params.get("track_name", ""),
                    it.get("artistName") or "",
                    lrc))
    return out


def lrclib(title, artist=""):
    p = {"track_name": title}
    if artist:
        p["artist_name"] = artist
    return _lrclib(p)


def lrclib_loose(title, artist=""):
    return _lrclib({"track_name": title})


# 一个文件打包 5 个源，名字就是界面「来源」列显示的字
SOURCES = [
    {"name": "网易云", "search": netease},
    {"name": "QQ音乐", "search": qq},
    {"name": "酷狗", "search": kugou},
    {"name": "LRCLIB", "search": lrclib},
    {"name": "LRCLIB宽松", "search": lrclib_loose},
]


if __name__ == "__main__":
    # 自测：双击运行或命令行 python 音乐源合集.py
    for item in SOURCES:
        try:
            rows = item["search"]("晴天", "周杰伦")
            first = rows[0][2].splitlines()[:2] if rows else []
            print("%-9s %2d 条   %s" % (item["name"], len(rows), " / ".join(first)))
        except Exception as exc:
            print("%-9s 失败：%s" % (item["name"], exc))