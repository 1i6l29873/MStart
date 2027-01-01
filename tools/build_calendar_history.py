# -*- coding: utf-8 -*-
"""一次性脚本：从百度百科「历史上的今天」接口抓 12 个月的 JSON，
压平成插件用的本地数据文件 src/plugins/calendar_data/history_today.json。

数据格式::

    {
      "MM-DD": {
        "f": ["世界艾滋病日", ...],            # 当天的节日/纪念日（去重）
        "e": [{"y": "1135", "t": "英国国王亨利一世逝世"}, ...]
      },
      ...
    }

只在打包/维护时跑一次，运行期插件不联网取历史。
"""
import html
import json
import re
import sys
import urllib.request
from pathlib import Path

OUT = Path(__file__).resolve().parent.parent / "src" / "plugins" / "calendar_assets" / "history_today.json"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) Chrome/120"}
TAG = re.compile(r"<[^>]+>")
MAX_EVENTS = 12


def fetch(month: int) -> dict:
    url = f"https://baike.baidu.com/cms/home/eventsOnHistory/{month:02d}.json"
    req = urllib.request.Request(url, headers=UA)
    with urllib.request.urlopen(req, timeout=25) as r:
        return json.loads(r.read().decode("utf-8"))


def clean(text: str) -> str:
    text = TAG.sub("", str(text or ""))
    return html.unescape(text).replace("\u00a0", " ").strip()


def main() -> int:
    out: dict[str, dict] = {}
    for month in range(1, 13):
        try:
            data = fetch(month)
        except Exception as exc:                       # noqa: BLE001
            print(f"{month:02d} 月抓取失败: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        node = data.get(f"{month:02d}") or {}
        for md, items in node.items():
            key = f"{md[:2]}-{md[2:]}"
            fest, events, seen = [], [], set()
            for it in items or []:
                name = clean(it.get("festival"))
                if name and name not in fest:
                    fest.append(name)
                year = clean(it.get("year"))
                body = clean(it.get("title"))
                if not body:
                    continue
                sig = (year, body)
                if sig in seen:
                    continue
                seen.add(sig)
                events.append({"y": year, "t": body})
            # 按年份升序，取最早的若干条（更“历史”），再截断
            events.sort(key=lambda e: int(e["y"]) if e["y"].isdigit() else 9999)
            out[key] = {"f": fest[:6], "e": events[:MAX_EVENTS]}
        print(f"{month:02d} 月 OK, 累计 {len(out)} 天")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(out, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    print(f"写入 {OUT} ({OUT.stat().st_size} 字节)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

