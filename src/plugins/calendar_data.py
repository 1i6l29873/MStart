# -*- coding: utf-8 -*-
"""万年历数据层（不依赖 Tk，可单独导入测试）。

职责
----
* 农历 / 干支 / 生肖 / 节气 / 星座  —— 由 py310libs 里的 ``lunar_python`` 计算；
* 黄历宜忌、冲煞、值神、彭祖百忌 —— 同一套数据源，直接用它的日课结果；
* 法定假期（含调休）—— 内置 2024–2027，运行时按年联网补新，结果缓存到
  ``config/calendar/holidays/<年>.json``；
* 历史上的今天 —— 内置 365 天本地数据（``calendar_assets/history_today.json``），
  离线可用，不联网；
* 每日一句 —— 联网取一言（hitokoto），失败回落到内置 120 条语录；
  当天取到的句子缓存下来，同一天不会变。

约定：所有日期用 ``datetime.date``；对外返回的字符串一律给人看的中文。
"""
from __future__ import annotations

import datetime as dt
import json
import random
import urllib.request
from functools import lru_cache
from pathlib import Path

try:                                    # 主程序里跑时 errlog 一定在
    from errlog import swallow as _swallow
except Exception:                       # pragma: no cover - 单独测试用
    def _swallow(_where, exc=None):
        return exc

try:
    from lunar_python import Lunar, Solar
except Exception:                       # pragma: no cover
    Lunar = None
    Solar = None

DATA_DIR = Path(__file__).with_name("calendar_assets")

WEEK = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]
LUNAR_MONTHS = ["正", "二", "三", "四", "五", "六", "七", "八", "九", "十", "冬", "腊"]

# 公历固定节日（农历节日与节气节日由 lunar_python 给出）
SOLAR_FESTIVALS = {
    "01-01": "元旦", "02-14": "情人节", "03-05": "学雷锋日", "03-08": "妇女节",
    "03-12": "植树节", "04-01": "愚人节", "05-01": "劳动节", "05-04": "青年节",
    "06-01": "儿童节", "07-01": "建党节", "08-01": "建军节", "09-10": "教师节",
    "10-01": "国庆节", "11-11": "光棍节", "12-13": "国家公祭日",
    "12-24": "平安夜", "12-25": "圣诞节",
}

_HOLI_MEM: dict[str, dict] = {}
_QUOTE_MEM: dict[str, dict] = {}
_HISTORY_MEM: dict | None = None


# ------------------------------------------------------------------ 路径

def _cfg_dir() -> Path:
    try:
        import app_paths
        return Path(app_paths.config_dir())
    except Exception:
        return Path.home() / ".mstart"


def calendar_dir() -> Path:
    p = _cfg_dir() / "calendar"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _read_json(path: Path, default=None):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> bool:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
        return True
    except Exception as exc:
        _swallow("calendar_data._write_json", exc)
        return False


# ------------------------------------------------------------------ 单日信息

def _mk(d=None) -> dt.date:
    if d is None:
        return dt.date.today()
    if isinstance(d, dt.datetime):
        return d.date()
    if isinstance(d, dt.date):
        return d
    if isinstance(d, str):
        try:
            y, m, dd = (int(x) for x in d.replace("/", "-").split("-")[:3])
            return dt.date(y, m, dd)
        except Exception:
            return dt.date.today()
    return dt.date.today()


@lru_cache(maxsize=2048)
def _cell_lunar(d: dt.date) -> tuple[str, bool]:
    """(格子小字, 是不是节气日)；小字优先级：节气 > 农历初一(月名) > 农历日。"""
    if Solar is None:
        return "", False
    try:
        l = Solar.fromYmd(d.year, d.month, d.day).getLunar()
        if l.getJieQi():
            return l.getJieQi(), True
        if l.getDay() == 1:
            return ("闰" if l.getMonth() < 0 else "") + l.getMonthInChinese() + "月", False
        return l.getDayInChinese(), False
    except Exception as exc:
        _swallow("calendar_data._cell_lunar", exc)
        return "", False


def lunar_day_text(d) -> str:
    """月历格子里那行小字：节气 > 农历初一（显示月名）> 农历日。"""
    return _cell_lunar(_mk(d))[0]


def festivals(d) -> list[str]:
    """当天的节日/纪念日：公历固定节日 + 农历节日 + 节气本身。"""
    return list(_festivals(_mk(d)))


@lru_cache(maxsize=1024)
def _festivals(d: dt.date) -> tuple[str, ...]:
    d = _mk(d)
    out = []
    key = f"{d.month:02d}-{d.day:02d}"
    if key in SOLAR_FESTIVALS:
        out.append(SOLAR_FESTIVALS[key])
    # 母亲节/父亲节/感恩节这类"第几个周日"的
    extra = _nth_weekday_festival(d)
    if extra:
        out.append(extra)
    if Solar is not None:
        try:
            s = Solar.fromYmd(d.year, d.month, d.day)
            l = s.getLunar()
            for name in list(l.getFestivals() or []) + list(s.getFestivals() or []):
                if name and name not in out:
                    out.append(name)
            if l.getJieQi() and l.getJieQi() not in out:
                out.append(l.getJieQi())
        except Exception as exc:
            _swallow("calendar_data._festivals", exc)
    return tuple(out)


def _nth_weekday_festival(d: dt.date) -> str:
    n = (d.day - 1) // 7 + 1
    if d.month == 5 and d.weekday() == 6 and n == 2:
        return "母亲节"
    if d.month == 6 and d.weekday() == 6 and n == 3:
        return "父亲节"
    if d.month == 11 and d.weekday() == 3 and n == 4:
        return "感恩节"
    return ""


def day_info(d=None) -> dict:
    """某一天的全部展示信息（今日卡 / 黄历页共用）。"""
    d = _mk(d)
    info = {
        "date": d.isoformat(),
        "year": d.year, "month": d.month, "day": d.day,
        "weekday": WEEK[d.weekday()],
        "solar_text": f"{d.year}年{d.month}月{d.day}日",
        "weekend": d.weekday() >= 5,
        "festivals": festivals(d),
    }
    if Solar is None:
        info.update({"lunar_full": "", "yi": [], "ji": [], "gz_day": ""})
        return info
    try:
        s = Solar.fromYmd(d.year, d.month, d.day)
        l = s.getLunar()
        jieqi = l.getJieQi() or ""
        # 下一个节气与倒计时
        nxt_name, nxt_date, nxt_days = "", "", 0
        try:
            nj = l.getNextJieQi(True)
            if nj is not None:
                sd = nj.getSolar()
                nd = dt.date(sd.getYear(), sd.getMonth(), sd.getDay())
                if nd == d and jieqi:
                    nj = l.getNextJieQi(False)
                    sd = nj.getSolar()
                    nd = dt.date(sd.getYear(), sd.getMonth(), sd.getDay())
                nxt_name, nxt_date = nj.getName(), nd.strftime("%m-%d")
                nxt_days = (nd - d).days
        except Exception as exc:
            _swallow("calendar_data.day_info.next_jieqi", exc)
        if not jieqi and nxt_days == 0:
            jieqi = nxt_name
        month_cn = ("闰" if l.getMonth() < 0 else "") + l.getMonthInChinese()
        info.update({
            "lunar_year_cn": l.getYearInChinese(),
            "lunar_month": month_cn + "月",
            "lunar_day": l.getDayInChinese(),
            "lunar_month_num": l.getMonth(),
            "lunar_day_num": l.getDay(),
            "lunar_full": f"{l.getYearInChinese()}年{month_cn}月{l.getDayInChinese()}",
            "gz_year": l.getYearInGanZhi() + "年",
            "gz_month": l.getMonthInGanZhi() + "月",
            "gz_day": l.getDayInGanZhi() + "日",
            "shengxiao": l.getYearShengXiao(),
            "jieqi": jieqi,
            "jieqi_next": nxt_name,
            "jieqi_next_date": nxt_date,
            "jieqi_next_days": nxt_days,
            "yi": list(l.getDayYi()),
            "ji": list(l.getDayJi()),
            "chong": l.getDayChongDesc(),
            "sha": l.getDaySha(),
            "na_yin": l.getDayNaYin(),
            "zhi_xing": l.getZhiXing() if hasattr(l, "getZhiXing") else "",
            "tian_shen": l.getDayTianShen(),
            "tian_shen_type": l.getDayTianShenType(),
            "tian_shen_luck": l.getDayTianShenLuck(),
            "ji_shen": list(l.getDayJiShen())[:6],
            "xiong_sha": list(l.getDayXiongSha())[:6],
            "peng_zu": f"{l.getPengZuGan()} {l.getPengZuZhi()}",
            "xing_zuo": s.getXingZuo() + "座",
            "lunar_festivals": list(l.getFestivals() or []),
        })
    except Exception as exc:
        _swallow("calendar_data.day_info", exc)
        info.setdefault("yi", [])
        info.setdefault("ji", [])
    return info


# ------------------------------------------------------------------ 月历

def month_cells(year: int, month: int, network: bool = True) -> list[dict]:
    """返回 42 个格子（6 行 × 7 列，周一起始），含跨月的补白日期。"""
    first = dt.date(year, month, 1)
    start = first - dt.timedelta(days=first.weekday())
    hol = holidays(year, network=network)
    hol2 = holidays(start.year, network=network) if start.year != year else hol
    hol_end = holidays((first.replace(day=28) + dt.timedelta(days=7)).year, network=network)
    today = dt.date.today()
    cells = []
    for i in range(42):
        d = start + dt.timedelta(days=i)
        h = (hol if d.year == year else (hol2 if d.year == start.year else hol_end)).get(d.isoformat()) or {}
        fest = festivals(d)
        ltext, is_jq = _cell_lunar(d)
        cells.append({
            "date": d.isoformat(),
            "day": d.day,
            "year": d.year,
            "month": d.month,
            "in_month": d.month == month,
            "today": d == today,
            "weekend": d.weekday() >= 5,
            "lunar": ltext,
            "lunar_is_jieqi": is_jq,
            "festivals": fest,
            "holiday": h.get("n") or "",
            "off": ("休" if h.get("off") else "班") if h else "",
        })
    return cells


# ------------------------------------------------------------------ 法定假期

def _fetch_holidays(year: int) -> dict | None:
    """联网取某一年的放假安排；多个源并发抢答，先成功的算数，404 立刻判定没发布。"""
    urls = [
        f"https://gcore.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
        f"https://fastly.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
        f"https://cdn.jsdelivr.net/gh/NateScarlet/holiday-cn@master/{year}.json",
        f"https://raw.githubusercontent.com/NateScarlet/holiday-cn/master/{year}.json",
    ]

    def one(url: str):
        """返回 ('ok', days) / ('404', None) / ('err', None)。"""
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": "MStart-Calendar/1.1 (local; windows)"})
            with urllib.request.urlopen(req, timeout=8) as r:
                data = json.loads(r.read().decode("utf-8"))
            days = {}
            for it in data.get("days") or []:
                date = str(it.get("date") or "")
                if len(date) == 10:
                    days[date] = {"n": it.get("name") or "", "off": bool(it.get("isOffDay"))}
            return ("ok", days) if days else ("err", None)
        except urllib.error.HTTPError as exc:
            _swallow("calendar_data._fetch_holidays", exc)
            return ("404", None) if exc.code == 404 else ("err", None)
        except Exception as exc:                      # noqa: BLE001
            _swallow("calendar_data._fetch_holidays", exc)
            return ("err", None)

    from concurrent.futures import ThreadPoolExecutor, as_completed
    pool = ThreadPoolExecutor(max_workers=len(urls))
    try:
        futures = [pool.submit(one, u) for u in urls]
        for fut in as_completed(futures, timeout=10):
            try:
                status, days = fut.result()
            except Exception:                         # noqa: BLE001
                continue
            if status == "ok":
                for other in futures:
                    other.cancel()
                return days
            if status == "404":                       # 这一年还没发布，别再等慢源
                for other in futures:
                    other.cancel()
                return None
    except Exception:                                 # noqa: BLE001
        pass
    finally:
        pool.shutdown(wait=False)                     # 不等慢请求，别把结果回传拖住
    return None


def holidays(year: int, refresh: bool = False, network: bool = True) -> dict:
    """某一年的法定假期（含调休上班日）；缓存优先，其次内置，最后联网。

    network=False 时绝不联网（渲染路径一律用它），只返回已有数据，可能为空。
    """
    year = int(year)
    key = str(year)
    if not refresh and key in _HOLI_MEM:
        return _HOLI_MEM[key]
    cache_file = calendar_dir() / "holidays" / f"{year}.json"

    def _use(days):
        _HOLI_MEM[key] = days
        return days

    if not refresh:
        cached = _read_json(cache_file)
        if isinstance(cached, dict) and cached:
            return _use({str(k): v for k, v in cached.items()})
        builtin = _read_json(DATA_DIR / "holidays.json", {}) or {}
        node = builtin.get(key)
        if isinstance(node, dict):
            days = node.get("days") or {}
            if days:
                _write_json(cache_file, days)
                return _use({str(k): v for k, v in days.items()})
    if not network:
        # 纯离线：内存/缓存/内置都没有就返回空，交给界面去后台补
        builtin = _read_json(DATA_DIR / "holidays.json", {}) or {}
        return {str(k): v for k, v in ((builtin.get(key) or {}).get("days") or {}).items()}
    fetched = _fetch_holidays(year)
    if fetched:
        _write_json(cache_file, fetched)
        return _use(fetched)
    builtin = _read_json(DATA_DIR / "holidays.json", {}) or {}
    days = (builtin.get(key) or {}).get("days") or {}
    return _use({str(k): v for k, v in days.items()})


def clear_holiday_cache(year: int | None = None) -> int:
    """删除假期缓存文件（year=None 清全部），返回删除个数；内存缓存一并清空。"""
    _HOLI_MEM.clear()
    folder = calendar_dir() / "holidays"
    n = 0
    try:
        for p in sorted(folder.glob("*.json")):
            if year is not None and p.stem != str(int(year)):
                continue
            try:
                p.unlink()
                n += 1
            except OSError as exc:
                _swallow("calendar_data.clear_holiday_cache", exc)
    except Exception as exc:                          # noqa: BLE001
        _swallow("calendar_data.clear_holiday_cache", exc)
    return n


def update_holidays(year: int) -> tuple[bool, int]:
    """强制联网更新某年放假安排；返回 (是否取到, 天数)。"""
    year = int(year)
    fetched = _fetch_holidays(year)
    if not fetched:
        return False, 0
    _write_json(calendar_dir() / "holidays" / f"{year}.json", fetched)
    _HOLI_MEM[str(year)] = fetched
    return True, len(fetched)


def holiday_years() -> list[int]:
    builtin = _read_json(DATA_DIR / "holidays.json", {}) or {}
    years = set()
    for k in builtin:
        try:
            years.add(int(k))
        except Exception:
            continue
    try:
        for p in (calendar_dir() / "holidays").glob("*.json"):
            years.add(int(p.stem))
    except Exception:
        pass
    years.add(dt.date.today().year)
    return sorted(years)


def year_holidays(year: int, network: bool = True) -> list[dict]:
    """按日期排好的一年假期列表（只保留放假日，附带调休上班日）。"""
    days = holidays(year, network=network)
    rows = []
    for date in sorted(days):
        it = days[date] or {}
        rows.append({"date": date, "name": it.get("n") or "", "off": bool(it.get("off"))})
    return rows


def holiday_span(date_str: str, network: bool = True) -> tuple[str, int, int]:
    """返回 (假期名, 第几天, 共几天)；连续放假的日期按同名归组。"""
    d = _mk(date_str)
    days = holidays(d.year, network=network)
    info = days.get(d.isoformat()) or {}
    name = info.get("n") or ""
    if not info.get("off"):
        return "", 0, 0
    # 往前找起点
    start = d
    while True:
        prev = start - dt.timedelta(days=1)
        p = days.get(prev.isoformat()) or {}
        if p.get("off") and (p.get("n") or "") == name:
            start = prev
        else:
            break
    end = d
    while True:
        nxt = end + dt.timedelta(days=1)
        p = days.get(nxt.isoformat()) or {}
        if p.get("off") and (p.get("n") or "") == name:
            end = nxt
        else:
            break
    total = (end - start).days + 1
    return name, (d - start).days + 1, total


# ------------------------------------------------------------------ 历史上的今天

def history(mmdd: str | None = None) -> dict:
    """{'f': [节日], 'e': [{'y': '1135', 't': '……'}]}"""
    global _HISTORY_MEM
    d = dt.date.today()
    key = mmdd or f"{d.month:02d}-{d.day:02d}"
    if _HISTORY_MEM is None:
        _HISTORY_MEM = _read_json(DATA_DIR / "history_today.json", {}) or {}
    node = _HISTORY_MEM.get(key) or {}
    if not node and key == "02-29":              # 闰日没有独立数据，借 02-28 的
        node = _HISTORY_MEM.get("02-28") or {}
    return {"f": list(node.get("f") or []), "e": list(node.get("e") or [])}


# ------------------------------------------------------------------ 每日一句

def _local_quotes() -> list[dict]:
    data = _read_json(DATA_DIR / "quotes.json", []) or []
    return [q for q in data if isinstance(q, dict) and q.get("t")]


def quote(force: bool = False, network: bool = True) -> dict:
    """每日一句：当天缓存 → 联网 → 内置语录兜底。

    network=False 时立刻返回内置语录（不写缓存、不占内存），
    这样界面可以先秒开，再在后台线程里换成联网版。
    """
    today = dt.date.today().isoformat()
    cache_file = calendar_dir() / "quote.json"

    def _local(k: int) -> dict:
        pool = _local_quotes()
        if pool:
            seed = int(dt.date.today().strftime("%Y%m%d"))
            got = dict(random.Random(seed + k).choice(pool))
            return {"text": got.get("t", ""), "from": got.get("f", "")}
        return {"text": "今天也要好好过。", "from": ""}

    if not force:
        if today in _QUOTE_MEM:
            return _QUOTE_MEM[today]
        cached = _read_json(cache_file, {}) or {}
        if cached.get("date") == today and cached.get("text"):
            _QUOTE_MEM[today] = {"text": cached["text"], "from": cached.get("from") or ""}
            return _QUOTE_MEM[today]
    if not network:
        return _local(1 if force else 0)
    got = None
    try:
        req = urllib.request.Request("https://v1.hitokoto.cn/?encode=json&c=d",
                                     headers={"User-Agent": "MStart-Calendar/1.1"})
        with urllib.request.urlopen(req, timeout=6) as r:
            data = json.loads(r.read().decode("utf-8"))
        text = (data.get("hitokoto") or "").strip()
        src = (data.get("from_who") or data.get("from") or "").strip()
        if text:
            got = {"text": text, "from": src}
    except Exception as exc:
        _swallow("calendar_data.quote.fetch", exc)
    if not got:
        got = _local(1 if force else 0)
    _QUOTE_MEM[today] = got
    _write_json(cache_file, {"date": today, **got})
    return got


# ------------------------------------------------------------------ 农历换算

def lunar_to_solar(ly: int, lm: int, ld: int) -> dt.date | None:
    """农历 → 公历；lm 为负数表示闰月。"""
    if Lunar is None:
        return None
    try:
        s = Lunar.fromYmd(int(ly), int(lm), int(ld)).getSolar()
        return dt.date(s.getYear(), s.getMonth(), s.getDay())
    except Exception as exc:
        _swallow("calendar_data.lunar_to_solar", exc)
        return None


def solar_to_lunar(d) -> tuple[int, int, int] | None:
    d = _mk(d)
    if Solar is None:
        return None
    try:
        l = Solar.fromYmd(d.year, d.month, d.day).getLunar()
        return l.getYear(), l.getMonth(), l.getDay()
    except Exception:
        return None


def next_lunar_occurrence(lm: int, ld: int, start=None) -> dt.date | None:
    """未来最近一次的"农历某月某日"（用于农历生日/纪念日）。"""
    start = _mk(start)
    lm, ld = int(lm), int(ld)
    for y in range(start.year, start.year + 3):
        got = lunar_to_solar(y, lm, ld)
        if got and got >= start:
            return got
    return None


def days_between(a, b) -> int:
    return (_mk(b) - _mk(a)).days

