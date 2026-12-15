# -*- coding: utf-8 -*-
"""天气预报（复刻版原生实现）。

原版的 MyWeather.exe 连的是 3lsoft 的服务器，早就停了，打开只有一片空白。
这里换成 open-meteo.com 的公开接口（免费、无需 key），窗口做成原版那种
小面板：上面当前天气，下面三天预报。

接口：
    地理编码  https://geocoding-api.open-meteo.com/v1/search
    天气预报  https://api.open-meteo.com/v1/forecast
"""
from __future__ import annotations

import json
import os
import sys
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

import tkinter as tk
from tkinter import ttk

def _app_dir() -> Path:
    """程序目录（缓存往它下面的 config 里放）。

    独立小程序 exe 放在 `<程序目录>\\Plugins\\MyWeather\\MyWeather.exe`，
    所以 frozen 时往上找两级，缓存才能和主程序共用同一个 config 目录。
    """
    if not getattr(sys, "frozen", False):
        return Path(__file__).resolve().parent.parent.parent
    here = Path(sys.executable).resolve().parent
    if here.parent.name.lower() == "plugins":
        return here.parent.parent
    return here


APP_DIR = _app_dir()
CACHE = APP_DIR / "config" / "weather_cache.json"

UA = "VStartClone/1.0 (weather panel)"

# 城市库：34 个省级行政区 / 374 个国内城市 + 84 个国外城市
CITY_FILE = Path(__file__).resolve().parent / "cities.json"

# 城市库读不到时的兜底
CITIES = {
    "北京": (39.9042, 116.4074),
    "上海": (31.2304, 121.4737),
    "广州": (23.1291, 113.2644),
    "深圳": (22.5431, 114.0579),
    "杭州": (30.2741, 120.1551),
    "成都": (30.5728, 104.0668),
    "武汉": (30.5928, 114.3055),
    "西安": (34.3416, 108.9398),
}


def load_cities() -> tuple[list[tuple[str, list]], list]:
    """返回 ([(省名, [(城市, lat, lon), ...]), ...], [国外城市])。"""
    meipass = Path(getattr(sys, "_MEIPASS", APP_DIR))
    for p in (CITY_FILE,
              APP_DIR / "plugins" / "cities.json",
              meipass / "cities.json",
              meipass / "plugins" / "cities.json",
              Path(__file__).resolve().parent / "cities.json"):
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            continue
        provs = []
        for item in data.get("provinces") or []:
            cities = [(c[0], c[1], c[2]) for c in (item.get("cities") or []) if len(c) >= 3]
            if cities:
                provs.append((item.get("p") or "", cities))
        foreign = [(c[0], c[1], c[2]) for c in (data.get("foreign") or []) if len(c) >= 3]
        if provs:
            return provs, foreign
    one = [(k, v[0], v[1]) for k, v in CITIES.items()]
    return [("常用", one)], []


WMO = {
    0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
    45: "雾", 48: "雾凇",
    51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨",
    56: "冻毛毛雨", 57: "冻毛毛雨",
    61: "小雨", 63: "中雨", 65: "大雨",
    66: "冻雨", 67: "冻雨",
    71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
    80: "阵雨", 81: "阵雨", 82: "强阵雨",
    85: "阵雪", 86: "阵雪",
    95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "雷阵雨伴冰雹",
}

WEEK = "一二三四五六日"


def _get_json(url: str, timeout: float = 12.0):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8"))


def geocode(name: str):
    q = urllib.parse.quote(name)
    data = _get_json(
        "https://geocoding-api.open-meteo.com/v1/search"
        f"?name={q}&count=1&language=zh&format=json")
    res = (data or {}).get("results") or []
    if not res:
        return None
    r = res[0]
    return float(r["latitude"]), float(r["longitude"]), r.get("name") or name


def fetch(city: str, lat: float | None = None, lon: float | None = None) -> dict:
    """拉取某城市天气，返回 {city, lat, lon, current:{...}, daily:[...]}。"""
    if lat is not None and lon is not None:
        real = city
    elif city in CITIES:
        lat, lon = CITIES[city]
        real = city
    else:
        got = geocode(city)
        if not got:
            raise RuntimeError(f"找不到城市“{city}”")
        lat, lon, real = got
    url = (
        "https://api.open-meteo.com/v1/forecast"
        f"?latitude={lat:.4f}&longitude={lon:.4f}"
        "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
        "weather_code,wind_speed_10m"
        "&daily=weather_code,temperature_2m_max,temperature_2m_min"
        "&timezone=Asia%2FShanghai&forecast_days=4"
    )
    data = _get_json(url)
    cur = data.get("current") or {}
    daily = data.get("daily") or {}
    days = []
    for i, d in enumerate(daily.get("time") or []):
        days.append({
            "date": d,
            "code": (daily.get("weather_code") or [0] * 9)[i],
            "max": (daily.get("temperature_2m_max") or [0] * 9)[i],
            "min": (daily.get("temperature_2m_min") or [0] * 9)[i],
        })
    return {
        "city": real,
        "lat": lat,
        "lon": lon,
        "current": {
            "temp": cur.get("temperature_2m"),
            "feels": cur.get("apparent_temperature"),
            "humidity": cur.get("relative_humidity_2m"),
            "wind": cur.get("wind_speed_10m"),
            "code": cur.get("weather_code"),
        },
        "daily": days,
        "ts": time.time(),
    }


def load_cache() -> dict | None:
    try:
        return json.loads(CACHE.read_text(encoding="utf-8"))
    except Exception:
        return None


def save_cache(data: dict) -> None:
    try:
        CACHE.parent.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


class WeatherWindow:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("天气预报")
        self.root.resizable(False, False)
        self.root.configure(bg="#f5f6f8")
        for ico in (Path(sys.executable).resolve().parent / "Main1.ico",
                    APP_DIR / "Plugins" / "MyWeather" / "Main1.ico"):
            if ico.exists():
                try:
                    self.root.iconbitmap(default=str(ico))
                except Exception:
                    pass
                break

        cache = load_cache() or {}
        self.provs, self.foreign = load_cities()
        self.city = cache.get("city") or "上海"
        self.prov = cache.get("prov") or self._guess_prov(self.city)
        self.data = cache if cache.get("daily") else None
        self._busy = False

        self._build()
        if self.data:
            self._paint()
        self._refresh(force=False)
        self.root.after(30 * 60 * 1000, lambda: self._refresh(force=True))

    # ---------- 城市库 ----------
    def _guess_prov(self, city: str) -> str:
        for name, cities in self.provs:
            if any(c[0] == city for c in cities):
                return name
        return self.provs[0][0] if self.provs else "常用"

    def _prov_names(self) -> list[str]:
        return [p for p, _ in self.provs] + (["国外"] if self.foreign else [])

    def _cities_of(self, prov: str) -> list[tuple[str, float, float]]:
        if prov == "国外":
            return self.foreign
        for name, cities in self.provs:
            if name == prov:
                return cities
        return []

    def _coords(self, city: str):
        for _name, cities in self.provs:
            for c in cities:
                if c[0] == city:
                    return c[1], c[2]
        for c in self.foreign:
            if c[0] == city:
                return c[1], c[2]
        return None, None

    # ---------- 界面 ----------
    def _build(self):
        pad = {"padx": 10, "pady": 4}

        top = tk.Frame(self.root, bg="#f5f6f8")
        top.pack(fill="x", **pad)
        self.var_prov = tk.StringVar(value=self.prov)
        self.cb_prov = ttk.Combobox(top, textvariable=self.var_prov, width=6,
                                    values=self._prov_names(), state="readonly",
                                    font=("微软雅黑", 9))
        self.cb_prov.pack(side="left", padx=(0, 6))
        self.cb_prov.bind("<<ComboboxSelected>>", lambda _e: self._on_prov())

        self.var_city = tk.StringVar(value=self.city)
        self.cb = ttk.Combobox(top, textvariable=self.var_city, width=10,
                               values=[c[0] for c in self._cities_of(self.prov)],
                               font=("微软雅黑", 9))
        self.cb.pack(side="left", padx=(0, 8))
        self.cb.bind("<<ComboboxSelected>>", lambda _e: self._refresh(force=True))
        self.cb.bind("<Return>", lambda _e: self._refresh(force=True))

        self.btn = tk.Button(top, text="刷新", command=lambda: self._refresh(force=True),
                             font=("微软雅黑", 9), width=5)
        self.btn.pack(side="left")
        self.lbl_time = tk.Label(top, text="", bg="#f5f6f8", fg="#808080",
                                 font=("微软雅黑", 8))
        self.lbl_time.pack(side="right")
        self._build_body()

    def _on_prov(self):
        prov = self.var_prov.get()
        cities = self._cities_of(prov)
        self.cb.config(values=[c[0] for c in cities])
        if cities:
            self.var_city.set(cities[0][0])
        self.prov = prov
        self._refresh(force=True)

    def _build_body(self):
        box = tk.Frame(self.root, bg="#ffffff", bd=1, relief="solid")
        box.pack(fill="both", expand=True, padx=10, pady=(2, 6))

        self.lbl_icon = tk.Label(box, text="", bg="#ffffff", font=("微软雅黑", 34))
        self.lbl_icon.pack(pady=(10, 0))
        self.lbl_temp = tk.Label(box, text="--°", bg="#ffffff", font=("微软雅黑", 26, "bold"))
        self.lbl_temp.pack()
        self.lbl_desc = tk.Label(box, text="", bg="#ffffff", font=("微软雅黑", 11))
        self.lbl_desc.pack()
        self.lbl_detail = tk.Label(box, text="", bg="#ffffff", fg="#555555",
                                   font=("微软雅黑", 9))
        self.lbl_detail.pack(pady=(4, 10))

        self.forecast = tk.Frame(self.root, bg="#f5f6f8")
        self.forecast.pack(fill="x", padx=10)
        self._rows = []
        for _ in range(4):
            row = tk.Frame(self.forecast, bg="#f5f6f8")
            row.pack(fill="x", pady=1)
            a = tk.Label(row, text="", bg="#f5f6f8", width=6, anchor="w",
                         font=("微软雅黑", 9))
            b = tk.Label(row, text="", bg="#f5f6f8", width=8, anchor="w",
                         font=("微软雅黑", 9))
            c = tk.Label(row, text="", bg="#f5f6f8", anchor="e",
                         font=("微软雅黑", 9))
            a.pack(side="left")
            b.pack(side="left")
            c.pack(side="right")
            self._rows.append((row, a, b, c))

        self.lbl_status = tk.Label(self.root, text="数据来源 open-meteo.com", bg="#f5f6f8",
                                   fg="#999999", font=("微软雅黑", 8))
        self.lbl_status.pack(side="bottom", pady=(0, 6))

    def _paint(self):
        d = self.data
        if not d:
            return
        cur = d.get("current") or {}
        code = int(cur.get("code") or 0)
        temp = cur.get("temp")
        self.lbl_icon.config(text=self._icon(code))
        self.lbl_temp.config(text=f"{round(temp)}°" if temp is not None else "--°")
        self.lbl_desc.config(text=f"{d.get('city', '')}  {WMO.get(code, '未知')}")
        detail = []
        if cur.get("feels") is not None:
            detail.append(f"体感 {round(cur['feels'])}°")
        if cur.get("humidity") is not None:
            detail.append(f"湿度 {round(cur['humidity'])}%")
        if cur.get("wind") is not None:
            detail.append(f"风速 {cur['wind']:.1f} m/s")
        self.lbl_detail.config(text="   ".join(detail))

        days = d.get("daily") or []
        for i, (row, a, b, c) in enumerate(self._rows):
            if i >= len(days):
                a.config(text="")
                b.config(text="")
                c.config(text="")
                continue
            day = days[i]
            if i == 0:
                name = "今天"
            elif i == 1:
                name = "明天"
            else:
                try:
                    tm = time.strptime(day["date"], "%Y-%m-%d")
                    name = "周" + WEEK[tm.tm_wday]
                except Exception:
                    name = day["date"][5:]
            a.config(text=name)
            b.config(text=WMO.get(int(day.get("code") or 0), ""))
            c.config(text=f"{round(day['min'])}° / {round(day['max'])}°")
        ts = d.get("ts")
        if ts:
            self.lbl_time.config(text=time.strftime("%H:%M 更新", time.localtime(ts)))

    @staticmethod
    def _icon(code: int) -> str:
        if code == 0:
            return "☀"
        if code in (1, 2):
            return "⛅"
        if code == 3:
            return "☁"
        if code in (45, 48):
            return "🌫"
        if code in (51, 53, 55, 56, 57, 61, 63, 65, 66, 67, 80, 81, 82):
            return "☂"
        if code in (71, 73, 75, 77, 85, 86):
            return "❄"
        if code in (95, 96, 99):
            return "⚡"
        return "☁"

    # ---------- 数据 ----------
    def _refresh(self, force: bool = True):
        if self._busy:
            return
        city = (self.var_city.get() or "").strip() or "上海"
        self.city = city
        self.prov = self.var_prov.get() or self.prov
        if not force and self.data and (time.time() - self.data.get("ts", 0)) < 900:
            return
        lat, lon = self._coords(city)
        self._busy = True
        self.btn.config(state="disabled")
        self.lbl_status.config(text="正在获取天气…")

        def worker():
            try:
                data = fetch(city, lat, lon)
                data["prov"] = self.prov
                save_cache(data)
                err = None
            except Exception as exc:            # noqa: BLE001
                data, err = None, str(exc)
            self.root.after(0, lambda: self._done(data, err))

        threading.Thread(target=worker, daemon=True).start()

    def _done(self, data, err):
        self._busy = False
        self.btn.config(state="normal")
        if data:
            self.data = data
            self._paint()
            self.lbl_status.config(text="数据来源 open-meteo.com")
        else:
            self.lbl_status.config(text=f"获取失败：{err}"[:60])

    def run(self):
        self.root.mainloop()


def main():
    WeatherWindow().run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
