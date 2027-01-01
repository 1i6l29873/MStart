# -*- coding: utf-8 -*-
"""计划任务引擎（对标 zTasker）。

设计目标
--------
* **纯逻辑 + 系统调用**，不依赖 Tk，方便单测；
* 一个任务 = 触发方式(trigger) + 动作(action) + 选项(options)；
* 支持 zTasker 的主要计划类型与任务类型，并兼容复刻版早期的
  ``{"type": "启动程序", "time": "09:00", "name": "xxx"}`` 旧格式。

任务结构（存于 launcher.json 的 ``tasks``）::

    {
      "id": "t-xxxx",
      "name": "每天备份",
      "enabled": true,
      "trigger": {"kind": "daily", "time": "09:00"},
      "action":  {"kind": "program", "path": "D:/bak.bat", "args": "", "cwd": "",
                  "admin": false},
      "options": {"confirm": false, "catch_up": true},
      "created":   "2026-12-09 15:00:00",
      "last_run":  "2026-12-09 09:00:00",
      "next_run":  "2026-12-10 09:00:00",
      "run_count": 3
    }
"""
from __future__ import annotations

import calendar
import ctypes
import datetime as dt
import json
import os
import re
import shlex
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import winreg
from ctypes import wintypes
from pathlib import Path

from errlog import swallow as _swallow

# ---------------------------------------------------------------- 触发方式

# (key, 显示名)
TRIGGER_KINDS = [
    ("once", "一次性"),
    ("daily", "每天"),
    ("weekly", "每周"),
    ("monthly", "每月"),
    ("yearly", "每年"),
    ("interval", "间隔循环"),
    ("hourly", "整点/半点"),
    ("startup", "开机启动后"),
    ("resume", "待机恢复后"),
    ("countdown", "倒计时"),
    ("idle", "系统空闲"),
    ("lock", "锁定时"),
    ("unlock", "解锁后"),
    ("screensaver", "屏保启动时"),
    ("session_end", "关机时"),
    ("pre_shutdown", "关机前（本软件发起）"),
    ("pre_restart", "重启前（本软件发起）"),
    ("monitor", "监控触发"),
]

TRIGGER_NAMES = dict(TRIGGER_KINDS)

WEEKDAY_NAMES = ["周一", "周二", "周三", "周四", "周五", "周六", "周日"]

# ---------------------------------------------------------------- 动作类型

# (key, 显示名, 分组)
ACTION_KINDS = [
    ("program", "执行程序", "程序"),
    ("open", "打开文件/文件夹", "程序"),
    ("url", "打开网页", "程序"),
    ("vstart", "启动快捷方式", "程序"),
    ("kill", "结束进程", "程序"),
    ("restart_process", "重启进程", "程序"),
    ("service", "启停服务", "程序"),
    ("sendkeys", "发送按键", "程序"),
    ("script", "运行脚本", "程序"),
    ("remind", "弹窗提醒", "提醒"),
    ("break_remind", "挡屏休息", "提醒"),
    ("sound", "播放声音", "提醒"),
    ("tts", "语音朗读", "提醒"),
    ("time_announce", "整点报时", "提醒"),
    ("shutdown", "关机", "电源"),
    ("restart", "重启", "电源"),
    ("logoff", "注销", "电源"),
    ("sleep", "待机", "电源"),
    ("hibernate", "休眠", "电源"),
    ("lock", "锁定屏幕", "电源"),
    ("volume", "调节音量", "系统"),
    ("mute", "静音开关", "系统"),
    ("monitor_off", "关闭显示器", "系统"),
    ("screensaver", "启动屏保", "系统"),
    ("show_desktop", "显示桌面", "系统"),
    ("wallpaper", "更换壁纸", "系统"),
    ("screenshot", "屏幕截图", "系统"),
    ("empty_recycle", "清空回收站", "清理"),
    ("clean_temp", "清理临时文件", "清理"),
    ("flush_dns", "刷新 DNS", "网络"),
]

ACTION_NAMES = {k: n for k, n, _g in ACTION_KINDS}
ACTION_GROUPS = {}
for _k, _n, _g in ACTION_KINDS:
    ACTION_GROUPS.setdefault(_g, []).append((_k, _n))

VOLUME_MODES = [("up", "增加"), ("down", "减小"), ("mute_on", "静音"),
                ("mute_off", "取消静音"), ("mute_toggle", "切换静音")]

# ---------------------------------------------------------------- 监控触发

# 监控项：key -> 规格。kind: num=数值比较，bool=成立/不成立
MONITOR_SPECS = {
    # —— 程序 ——
    "process": dict(name="进程监测", group="程序", kind="bool",
                    target="进程名", hint="notepad.exe"),
    "program_result": dict(name="程序结果", group="程序", kind="num", unit="退出码",
                           target="程序路径", browse="file"),
    "script_result": dict(name="脚本结果", group="程序", kind="num", unit="退出码",
                          target="脚本路径", browse="file"),
    # —— 文件 ——
    "file_watch": dict(name="文件监控", group="文件", kind="num", unit="",
                       target="文件/文件夹", browse="file"),
    "file_text": dict(name="文本文件内容", group="文件", kind="bool",
                      target="文本文件", browse="file"),
    # —— 网络 ——
    "net_speed": dict(name="网速", group="网络", kind="num", unit="KB/s",
                      target="方向", target_choices=[("down", "下行"), ("up", "上行"),
                                                     ("total", "合计")]),
    "internet": dict(name="互联网状态", group="网络", kind="bool", target="（自动）"),
    "net_conn": dict(name="网络连接数", group="网络", kind="num", unit="个",
                     target="（自动）"),
    "ping": dict(name="Ping", group="网络", kind="num", unit="ms",
                 target="地址", hint="www.baidu.com"),
    "port": dict(name="端口", group="网络", kind="bool",
                 target="地址", hint="127.0.0.1"),
    "web_page": dict(name="网页监控", group="网络", kind="num", unit="状态码",
                     target="网址", hint="https://www.baidu.com"),
    # —— 系统 ——
    "cpu": dict(name="CPU 占用", group="系统", kind="num", unit="%", target="（自动）"),
    "gpu": dict(name="GPU 占用", group="系统", kind="num", unit="%", target="（自动）"),
    "gpu_mem": dict(name="GPU 显存占用", group="系统", kind="num", unit="%", target="（自动）"),
    "gpu_temp": dict(name="GPU 温度", group="系统", kind="num", unit="℃", target="（自动）"),
    "mem": dict(name="内存占用", group="系统", kind="num", unit="%", target="（自动）"),
    "disk_usage": dict(name="磁盘占用率", group="系统", kind="num", unit="%",
                       target="盘符", hint="C:"),
    "disk_space": dict(name="磁盘剩余空间", group="系统", kind="num", unit="GB",
                       target="盘符", hint="C:"),
    "usb": dict(name="U 盘", group="系统", kind="num", unit="个",
                target="盘符（留空=全部）", hint="E:"),
}

# (key, 显示名, 适用)
MONITOR_OPS = [
    (">", "大于", "num"),
    (">=", "大于等于", "num"),
    ("<", "小于", "num"),
    ("<=", "小于等于", "num"),
    ("==", "等于", "num"),
    ("!=", "不等于", "num"),
    ("on", "成立", "bool"),
    ("off", "不成立", "bool"),
    ("change", "发生变化", "any"),
]

MONITOR_GROUPS = {}
for _mk, _ms in MONITOR_SPECS.items():
    MONITOR_GROUPS.setdefault(_ms["group"], []).append((_mk, _ms["name"]))

# file_watch 的监控方式
FILE_WATCH_FIELDS = [("exists", "文件存在"), ("mtime", "修改时间戳"),
                     ("size", "文件大小(KB)"), ("count", "目录内文件数")]


# ---------------------------------------------------------------- 工具

def _parse_dt(s: str) -> dt.datetime | None:
    s = (s or "").strip()
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%d %H:%M", "%Y-%m-%d"):
        try:
            return dt.datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def _fmt(t: dt.datetime | None) -> str:
    return t.strftime("%Y-%m-%d %H:%M:%S") if t else ""


def _parse_hm(s: str) -> tuple[int, int]:
    """'09:30' / '9:30:15' → (9, 30)。非法值退回 09:00。"""
    try:
        parts = (s or "").strip().split(":")
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1]))) if len(parts) > 1 else 0
        return h, m
    except (ValueError, IndexError):
        return 9, 0


def new_id() -> str:
    return "t-" + uuid.uuid4().hex[:8]


# ---------------------------------------------------------------- 迁移 / 规范化

_OLD_TYPE_MAP = {
    "启动程序": ("program", None),
    "打开网址": ("url", None),
    "关机": ("shutdown", None),
    "重启": ("restart", None),
    "注销": ("logoff", None),
    "休眠": ("hibernate", None),
    "显示提醒": ("remind", None),
}


def normalize(task: dict) -> dict:
    """补齐字段；把复刻版早期的旧格式就地迁移到新结构。"""
    t = task if isinstance(task, dict) else {}
    t.setdefault("id", new_id())
    t.setdefault("name", "")
    t.setdefault("enabled", True)
    t.setdefault("created", _fmt(dt.datetime.now()))
    t.setdefault("last_run", "")
    t.setdefault("run_count", 0)

    trig = t.get("trigger")
    act = t.get("action")
    old_type = str(t.get("type") or "").strip()
    old_time = str(t.get("time") or "").strip()
    # ---- 旧格式：{"type": "启动程序", "time": "09:00", "name": "记事本"}
    # 只有「没有 trigger/action」且带旧字段时才算旧格式，否则会把正常任务误判成旧任务。
    if not isinstance(trig, dict) and not isinstance(act, dict) and (old_type or old_time):
        kind, _ = _OLD_TYPE_MAP.get(old_type, ("program", None))
        new_act = {"kind": kind}
        if kind == "remind":
            new_act["text"] = t.get("name") or "计划任务提醒"
        elif kind == "url":
            new_act["url"] = t.get("url") or "https://www.baidu.com"
        else:
            new_act["path"] = t.get("path") or ""
            new_act["args"] = ""
            new_act["cwd"] = ""
            new_act["admin"] = False
        # 旧任务靠 page/cat/idx 或名字指向列表里的应用
        if kind == "program" and not new_act["path"]:
            new_act["vstart_ref"] = {"page": t.get("page"), "cat": t.get("cat"),
                                     "idx": t.get("idx"), "name": t.get("name")}
        t["action"] = new_act
        t["trigger"] = ({"kind": "daily", "time": old_time}
                        if old_time else {"kind": "daily", "time": "09:00"})
        for k in ("type", "time", "page", "cat", "idx", "url", "path"):
            t.pop(k, None)
    else:
        if not isinstance(trig, dict):
            t["trigger"] = {"kind": "daily", "time": old_time or "09:00"}
        if not isinstance(act, dict):
            t["action"] = {"kind": "program"}
        t["trigger"].setdefault("kind", "daily")
        t["action"].setdefault("kind", "program")
        for k in ("type", "time", "page", "cat", "idx", "url", "path"):
            t.pop(k, None)

    opt = t.get("options")
    if not isinstance(opt, dict):
        opt = {}
        t["options"] = opt
    opt.setdefault("confirm", False)      # 执行前弹提示确认
    opt.setdefault("catch_up", False)     # 错过是否补跑
    opt.setdefault("silent", False)       # 不写日志

    trig = t["trigger"]
    trig.setdefault("time", "09:00")
    if trig.get("kind") == "weekly":
        days = trig.get("days")
        if not isinstance(days, list) or not days:
            trig["days"] = [0]
        trig["days"] = sorted({int(d) % 7 for d in trig["days"]})
    if trig.get("kind") == "monthly":
        trig["day"] = max(1, min(31, int(trig.get("day") or 1)))
    if trig.get("kind") == "interval":
        trig["every"] = max(1, int(trig.get("every") or 30))
        trig["unit"] = trig.get("unit") if trig.get("unit") in ("minute", "hour") else "minute"
    if trig.get("kind") == "hourly":
        mins = trig.get("minutes")
        if not isinstance(mins, list) or not mins:
            mins = [0, 30]
        trig["minutes"] = sorted({max(0, min(59, int(m))) for m in mins})
    if trig.get("kind") == "idle":
        trig["minutes"] = max(1, int(trig.get("minutes") or 5))
    if trig.get("kind") == "startup":
        trig["delay"] = max(0, int(trig.get("delay") or 30))
    if trig.get("kind") == "resume":
        trig["delay"] = max(0, int(trig.get("delay") or 5))
    if trig.get("kind") == "yearly":
        trig["month"] = max(1, min(12, int(trig.get("month") or 1)))
        trig["day"] = max(1, min(31, int(trig.get("day") or 1)))
    if trig.get("kind") == "countdown":
        trig["minutes"] = max(0, int(trig.get("minutes") or 5))
        trig["seconds"] = max(0, min(59, int(trig.get("seconds") or 0)))
    if trig.get("kind") == "monitor":
        typ = trig.get("type") if trig.get("type") in MONITOR_SPECS else "cpu"
        spec = MONITOR_SPECS[typ]
        trig["type"] = typ
        trig.setdefault("target", "")
        trig.setdefault("keyword", "")
        trig.setdefault("field", "exists")
        trig["port"] = max(1, min(65535, int(trig.get("port") or 80)))
        if trig.get("op") not in {k for k, _n, _a in MONITOR_OPS}:
            trig["op"] = "on" if spec["kind"] == "bool" else ">"
        try:
            trig["value"] = float(trig.get("value") or 0)
        except (TypeError, ValueError):
            trig["value"] = 0.0
        trig["interval"] = max(1, min(3600, int(trig.get("interval") or 5)))
        trig["cooldown"] = max(0, min(86400, int(trig.get("cooldown") or 60)))

    act = t["action"]
    for k, v in (("path", ""), ("args", ""), ("cwd", "")):
        if k in ("path", "args", "cwd"):
            act.setdefault(k, v)
    act.setdefault("admin", False)
    if act.get("kind") == "volume":
        act.setdefault("mode", "up")
        act.setdefault("step", 2)
    if act.get("kind") == "remind":
        act.setdefault("text", t.get("name") or "计划任务提醒")
        act.setdefault("title", "计划任务")
    if act.get("kind") == "sound":
        act.setdefault("path", "")
    if act.get("kind") == "kill":
        act.setdefault("process", "")
    if act.get("kind") == "script":
        act.setdefault("lang", "bat")
        act.setdefault("code", "")
    if act.get("kind") == "screenshot":
        act.setdefault("folder", "")
    if act.get("kind") == "service":
        act.setdefault("name", "")
        act.setdefault("op", "start")
    if act.get("kind") == "restart_process":
        act.setdefault("path", "")
        act.setdefault("args", "")
    if act.get("kind") == "sendkeys":
        act.setdefault("keys", "")
    if act.get("kind") == "wallpaper":
        act.setdefault("path", "")
        act.setdefault("mode", "fill")
    if act.get("kind") == "clean_temp":
        act.setdefault("days", 7)
    if act.get("kind") == "break_remind":
        act.setdefault("minutes", 5)
        act.setdefault("text", "该休息一下了，看看远处。")
    return t


def normalize_all(tasks) -> list[dict]:
    out = []
    for t in tasks or []:
        if isinstance(t, dict):
            out.append(normalize(t))
    return out


# ---------------------------------------------------------------- 计划计算

def _next_daily(now: dt.datetime, hh: int, mm: int) -> dt.datetime:
    cand = now.replace(hour=hh, minute=mm, second=0, microsecond=0)
    if cand <= now:
        cand += dt.timedelta(days=1)
    return cand


def _next_weekly(now: dt.datetime, days: list[int], hh: int, mm: int) -> dt.datetime:
    """days 用 0=周一 … 6=周日（和 datetime.weekday() 一致）。"""
    best = None
    for d in days or [0]:
        delta = (int(d) - now.weekday()) % 7
        cand = (now + dt.timedelta(days=delta)).replace(
            hour=hh, minute=mm, second=0, microsecond=0)
        if cand <= now:
            cand += dt.timedelta(days=7)
        if best is None or cand < best:
            best = cand
    return best or _next_daily(now, hh, mm)


def _next_monthly(now: dt.datetime, day: int, hh: int, mm: int) -> dt.datetime:
    y, m = now.year, now.month
    for _ in range(14):
        last = calendar.monthrange(y, m)[1]
        d = min(max(1, day), last)
        cand = dt.datetime(y, m, d, hh, mm)
        if cand > now:
            return cand
        m += 1
        if m > 12:
            m, y = 1, y + 1
    return now + dt.timedelta(days=30)


def _next_yearly(now: dt.datetime, month: int, day: int,
                 hh: int, mm: int) -> dt.datetime:
    """每年 M 月 D 日；2 月 29 日在平年落到 2 月 28 日。"""
    for y in (now.year, now.year + 1, now.year + 2):
        last = calendar.monthrange(y, month)[1]
        cand = dt.datetime(y, month, min(max(1, day), last), hh, mm)
        if cand > now:
            return cand
    return now + dt.timedelta(days=365)


def _next_hourly(now: dt.datetime, minutes: list[int]) -> dt.datetime:
    best = None
    for base in (now, now + dt.timedelta(hours=1)):
        for m in minutes or [0]:
            cand = base.replace(minute=int(m), second=0, microsecond=0)
            if cand > now and (best is None or cand < best):
                best = cand
    return best or (now + dt.timedelta(hours=1))


def compute_next(task: dict, now: dt.datetime | None = None,
                 started_at: dt.datetime | None = None) -> dt.datetime | None:
    """算出下一次该触发的时刻；返回 None 表示不会再触发。"""
    now = now or dt.datetime.now()
    t = normalize(task)
    trig = t["trigger"]
    kind = trig.get("kind", "daily")
    hh, mm = _parse_hm(trig.get("time", "09:00"))

    if kind == "once":
        at = _parse_dt(trig.get("at", ""))
        if at is None:
            return None
        # 已经执行过的一次性任务不再触发
        last = _parse_dt(t.get("last_run", ""))
        if last is not None and last >= at:
            return None
        return at if at > now else None

    if kind == "countdown":
        anchor = _parse_dt(t.get("created", "")) or now
        at = anchor + dt.timedelta(minutes=int(trig.get("minutes", 5)),
                                   seconds=int(trig.get("seconds", 0)))
        return at if at > now else None

    if kind == "daily":
        return _next_daily(now, hh, mm)

    if kind == "weekly":
        return _next_weekly(now, trig.get("days") or [0], hh, mm)

    if kind == "monthly":
        return _next_monthly(now, int(trig.get("day", 1)), hh, mm)

    if kind == "yearly":
        return _next_yearly(now, int(trig.get("month", 1)),
                            int(trig.get("day", 1)), hh, mm)

    if kind == "hourly":
        return _next_hourly(now, trig.get("minutes") or [0, 30])

    if kind == "interval":
        every = max(1, int(trig.get("every", 30)))
        unit = trig.get("unit", "minute")
        step = dt.timedelta(minutes=every) if unit == "minute" else dt.timedelta(hours=every)
        anchor = _parse_dt(t.get("last_run", "")) or _parse_dt(t.get("created", "")) or now
        cand = anchor + step
        # 关机/休眠错过很多轮时，不要补跑，直接对齐到最近的一个未来时刻
        while cand <= now:
            cand += step
        return cand

    if kind == "startup":
        # 每次启动只跑一次：last_run 晚于本次启动时刻就说明这一轮已经跑过
        base = started_at or now
        last = _parse_dt(t.get("last_run", ""))
        if last is not None and last >= base:
            return None
        return base + dt.timedelta(seconds=int(trig.get("delay", 30)))

    if kind == "resume":
        # 由调度器在检测到「睡眠→唤醒」时把 next_run 置为 now+delay；
        # 平时不主动排期，返回 None 表示等事件。已经过去的时刻不再重复触发。
        nxt = _parse_dt(t.get("next_run", ""))
        return nxt if (nxt is not None and nxt > now) else None

    if kind == "idle":
        return now + dt.timedelta(minutes=1)     # 由调度器按空闲时长判断

    if kind in ("lock", "unlock", "screensaver", "session_end",
                "pre_shutdown", "pre_restart"):
        # 系统事件触发：由调度器轮询到状态变化时执行，不排具体时刻
        return None

    return _next_daily(now, hh, mm)


def refresh_next(task: dict, now: dt.datetime | None = None,
                 started_at: dt.datetime | None = None) -> None:
    task["next_run"] = _fmt(compute_next(task, now, started_at))


def describe_trigger(task: dict) -> str:
    """给人看的计划描述。"""
    trig = (task.get("trigger") or {})
    kind = trig.get("kind", "daily")
    t = trig.get("time", "09:00")
    if kind == "once":
        return f"一次性 {trig.get('at', '')}"
    if kind == "countdown":
        m, s = int(trig.get("minutes", 0)), int(trig.get("seconds", 0))
        return f"倒计时 {m} 分 {s} 秒"
    if kind == "daily":
        return f"每天 {t}"
    if kind == "weekly":
        days = "".join(WEEKDAY_NAMES[d] + " " for d in trig.get("days") or [])
        return f"每周 {days.strip()} {t}"
    if kind == "monthly":
        return f"每月 {trig.get('day', 1)} 日 {t}"
    if kind == "yearly":
        return f"每年 {trig.get('month', 1)} 月 {trig.get('day', 1)} 日 {t}"
    if kind == "resume":
        return f"待机恢复后 {trig.get('delay', 5)} 秒"
    if kind == "hourly":
        mins = "/".join(f"{m:02d}" for m in trig.get("minutes") or [])
        return f"每小时 {mins} 分"
    if kind == "interval":
        unit = "分钟" if trig.get("unit", "minute") == "minute" else "小时"
        return f"每隔 {trig.get('every', 30)} {unit}"
    if kind == "startup":
        return f"启动后 {trig.get('delay', 30)} 秒"
    if kind == "idle":
        return f"空闲 {trig.get('minutes', 5)} 分钟"
    if kind == "lock":
        return "锁屏时"
    if kind == "unlock":
        return "解锁后"
    if kind == "screensaver":
        return "屏保启动时"
    if kind == "session_end":
        return "关机时"
    if kind == "pre_shutdown":
        return "关机前（本软件发起）"
    if kind == "pre_restart":
        return "重启前（本软件发起）"
    if kind == "monitor":
        spec = MONITOR_SPECS.get(trig.get("type", ""), {})
        nm = spec.get("name", trig.get("type", "监控"))
        op = {k: n for k, n, _a in MONITOR_OPS}.get(trig.get("op"), trig.get("op", ""))
        unit = spec.get("unit", "")
        tgt = str(trig.get("target") or "").strip()
        if trig.get("type") == "port" and tgt:
            tgt = f"{tgt}:{trig.get('port', 80)}"
        if spec.get("kind") == "bool" and trig.get("op") in ("on", "off"):
            return f"{nm} {tgt} {op}".replace("  ", " ")
        if trig.get("op") == "change":
            return f"{nm} {tgt} 发生变化".replace("  ", " ")
        return f"{nm} {tgt} {op} {trig.get('value', 0):g}{unit}".replace("  ", " ")
    return t


def describe_action(task: dict) -> str:
    act = (task.get("action") or {})
    kind = act.get("kind", "program")
    name = ACTION_NAMES.get(kind, kind)
    if kind in ("program", "open"):
        target = act.get("path") or (act.get("vstart_ref") or {}).get("name") or ""
        return f"{name} {target}".strip()
    if kind == "url":
        return f"{name} {act.get('url', '')}".strip()
    if kind == "vstart":
        return f"{name} {act.get('name', '')}".strip()
    if kind == "kill":
        return f"{name} {act.get('process', '')}".strip()
    if kind == "restart_process":
        return f"{name} {act.get('path', '')}".strip()
    if kind == "service":
        op = "启动" if act.get("op", "start") == "start" else "停止"
        return f"{name}（{op} {act.get('name', '')}）"
    if kind == "sendkeys":
        return f"{name} {act.get('keys', '')}".strip()
    if kind == "wallpaper":
        return f"{name} {Path(act.get('path', '')).name}".strip()
    if kind == "clean_temp":
        return f"{name}（{act.get('days', 7)} 天前）"
    if kind == "break_remind":
        return f"{name} {act.get('minutes', 5)} 分钟"
    if kind == "remind":
        return f"{name}：{(act.get('text') or '')[:20]}"
    if kind == "sound":
        return f"{name} {Path(act.get('path', '')).name}"
    if kind == "volume":
        mode = dict(VOLUME_MODES).get(act.get("mode", "up"), "增加")
        return f"{name}（{mode}）"
    if kind == "script":
        return f"{name}（{act.get('lang', 'bat')}）"
    if kind in ("shutdown", "restart", "logoff", "sleep", "hibernate", "lock") \
            and act.get("monitor_first"):
        return f"{name} + 先关显示器"
    return name


# ---------------------------------------------------------------- 系统动作

def idle_seconds() -> float:
    """距离最后一次键鼠输入的秒数。"""
    class LASTINPUTINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.UINT), ("dwTime", wintypes.DWORD)]

    li = LASTINPUTINFO()
    li.cbSize = ctypes.sizeof(LASTINPUTINFO)
    if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(li)):
        return 0.0
    tick = ctypes.windll.kernel32.GetTickCount()
    return max(0.0, (tick - li.dwTime) / 1000.0)


def _shell_exec(target: str, params: str | None = None, verb: str = "open") -> bool:
    try:
        se = ctypes.windll.shell32.ShellExecuteW
        se.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                       wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
        se.restype = ctypes.c_void_p
        ret = se(None, verb, target, params, None, 1)
        return int(ret or 0) > 32
    except Exception:
        return False


def _volume_step(n: int) -> None:
    vk = 0xAF if n > 0 else 0xAE
    for _ in range(max(1, abs(n))):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)


def _volume_mute() -> None:
    ctypes.windll.user32.keybd_event(0xAD, 0, 0, 0)
    ctypes.windll.user32.keybd_event(0xAD, 0, 2, 0)


def _monitor_off() -> None:
    ctypes.windll.user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2)


def _show_desktop() -> None:
    ctypes.windll.user32.keybd_event(0x5B, 0, 0, 0)      # LWIN down
    ctypes.windll.user32.keybd_event(0x44, 0, 0, 0)      # D down
    ctypes.windll.user32.keybd_event(0x44, 0, 2, 0)
    ctypes.windll.user32.keybd_event(0x5B, 0, 2, 0)


def _empty_recycle() -> bool:
    try:
        flags = 0x7                                       # 不提示/不进度/不声效
        return ctypes.windll.shell32.SHEmptyRecycleBinW(None, None, flags) == 0
    except Exception:
        return False


def _play_sound(path: str) -> bool:
    """wav 用 winsound；其它（mp3 等）走 MCI。"""
    import winsound
    if not path or not os.path.isfile(path):
        return False
    try:
        if path.lower().endswith(".wav"):
            winsound.PlaySound(path, winsound.SND_FILENAME | winsound.SND_ASYNC)
            return True
        buf = ctypes.create_unicode_buffer(256)
        err = ctypes.windll.winmm.mciSendStringW(
            f'open "{path}" type mpegvideo alias ztask', buf, 256, None)
        if err:
            err = ctypes.windll.winmm.mciSendStringW(
                f'open "{path}" alias ztask', buf, 256, None)
        if err:
            return False
        ctypes.windll.winmm.mciSendStringW("play ztask", buf, 256, None)
        return True
    except Exception:
        return False


def _tts(text: str) -> bool:
    """用 SAPI 朗读；失败返回 False。"""
    try:
        import win32com.client  # type: ignore
        win32com.client.Dispatch("SAPI.SpVoice").Speak(text)
        return True
    except Exception as exc:
        _swallow('task_engine._tts', exc)
    try:
        # 没装 pywin32 时退回 PowerShell 的 System.Speech
        subprocess.run(
            ["powershell", "-NoProfile", "-Command",
             "Add-Type -AssemblyName System.Speech;"
             "(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak($env:ZTEXT)"],
            env={**os.environ, "ZTEXT": text}, timeout=30,
            creationflags=0x08000000)
        return True
    except Exception:
        return False


def _screenshot(folder: str) -> str | None:
    from PIL import ImageGrab
    out_dir = Path(folder) if folder else Path(tempfile.gettempdir()) / "MStartShots"
    try:
        out_dir.mkdir(parents=True, exist_ok=True)
        name = dt.datetime.now().strftime("%Y-%m-%d %H时%M分%S秒.png")
        p = out_dir / name
        ImageGrab.grab(all_screens=True).save(p)
        return str(p)
    except Exception:
        return None


def _screensaver() -> bool:
    """给前台窗口发 WM_SYSCOMMAND/SC_SCREENSAVE，等同用户没在动鼠标时系统启动屏保。"""
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        if not hwnd:
            hwnd = ctypes.windll.user32.GetDesktopWindow()
        ctypes.windll.user32.SendMessageW(hwnd, 0x0112, 0xF140, 0)
        return True
    except Exception:
        return False


def _set_wallpaper(path: str, mode: str = "fill") -> bool:
    """SPI_SETDESKWALLPAPER=20；风格写进注册表 WallpaperStyle。"""
    if not path or not os.path.isfile(path):
        return False
    style = {"fill": ("10", "0"), "fit": ("6", "0"),
             "stretch": ("2", "0"), "center": ("0", "0"),
             "tile": ("0", "1")}.get(mode, ("10", "0"))
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop", 0,
                            winreg.KEY_SET_VALUE) as k:
            winreg.SetValueEx(k, "WallpaperStyle", 0, winreg.REG_SZ, style[0])
            winreg.SetValueEx(k, "TileWallpaper", 0, winreg.REG_SZ, style[1])
    except OSError:
        pass
    try:
        SPI_SETDESKWALLPAPER, SPIF_UPDATEINIFILE, SPIF_SENDCHANGE = 20, 0x01, 0x02
        return bool(ctypes.windll.user32.SystemParametersInfoW(
            SPI_SETDESKWALLPAPER, 0, path, SPIF_UPDATEINIFILE | SPIF_SENDCHANGE))
    except Exception:
        return False


def _service(name: str, op: str) -> bool:
    """启停服务。sc 需要管理员权限，失败由返回值体现。"""
    if not name:
        return False
    cmd = "start" if op == "start" else "stop"
    try:
        r = subprocess.run(["sc", cmd, name], capture_output=True,
                           creationflags=0x08000000)
        return r.returncode == 0
    except Exception:
        return False


_VK_NAMED = {
    "enter": 0x0D, "tab": 0x09, "esc": 0x1B, "space": 0x20, "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E, "insert": 0x2D, "home": 0x24, "end": 0x23,
    "pgup": 0x21, "pgdn": 0x22, "up": 0x26, "down": 0x28, "left": 0x25,
    "right": 0x27, "win": 0x5B, "capslock": 0x14, "printscreen": 0x2C,
    "f1": 0x70, "f2": 0x71, "f3": 0x72, "f4": 0x73, "f5": 0x74, "f6": 0x75,
    "f7": 0x76, "f8": 0x77, "f9": 0x78, "f10": 0x79, "f11": 0x7A, "f12": 0x7B,
}


def _send_keys(seq: str) -> bool:
    """迷你 SendKeys：^=Ctrl +=Shift %=Alt，{ENTER} 这类花括号键名，其余按字符发。

    例：^c 复制、%{F4} 关闭窗口、{ENTER} 回车、hello 输入 hello
    """
    if not seq:
        return False
    KEYUP = 0x0002
    u = ctypes.windll.user32
    mods = []

    def tap(vk, up=False):
        u.keybd_event(vk, 0, KEYUP if up else 0, 0)

    i, n = 0, len(seq)
    try:
        while i < n:
            ch = seq[i]
            if ch in "^+%":
                vk = {"^": 0x11, "+": 0x10, "%": 0x12}[ch]
                u.keybd_event(vk, 0, 0, 0)
                mods.append(vk)
                i += 1
                continue
            if ch == "{":
                j = seq.find("}", i)
                if j < 0:
                    break
                nm = seq[i + 1:j].strip().lower()
                vk = _VK_NAMED.get(nm)
                if vk is None and len(nm) == 1:
                    vk = ord(nm.upper())
                if vk:
                    tap(vk)
                    tap(vk, up=True)
                i = j + 1
                continue
            if ch.isupper():
                u.keybd_event(0x10, 0, 0, 0)
                tap(ord(ch))
                tap(ord(ch), up=True)
                u.keybd_event(0x10, 0, KEYUP, 0)
            else:
                vk = ord(ch.upper()) if ch.isalpha() or ch.isdigit() else None
                if vk is None:
                    # 其它符号用 VkKeyScan 拿虚拟键
                    v = u.VkKeyScanW(ord(ch))
                    vk = v & 0xFF if v != -1 else None
                if vk:
                    tap(vk)
                    tap(vk, up=True)
            i += 1
        return True
    finally:
        for vk in reversed(mods):
            u.keybd_event(vk, 0, KEYUP, 0)


def _clean_temp(days: int = 7) -> tuple[int, int]:
    """删 %TEMP% 下超过 N 天的文件（只删文件，不递归删目录）。返回 (个数, 字节)。"""
    root = Path(tempfile.gettempdir())
    cutoff = time.time() - max(1, days) * 86400
    cnt = size = 0
    try:
        for p in root.iterdir():
            try:
                if not p.is_file():
                    continue
                st = p.stat()
                if st.st_mtime > cutoff:
                    continue
                size += st.st_size
                p.unlink()
                cnt += 1
            except OSError:
                continue
    except OSError:
        pass
    return cnt, size


# ---------------------------------------------------------------- 监控探测

try:                                   # psutil 在打包环境里是内置依赖，缺失时降级
    import psutil  # type: ignore
except Exception:                      # pragma: no cover
    psutil = None

_net_cache = {"t": 0.0, "down": 0.0, "up": 0.0}


def _net_sample() -> dict:
    """全局每秒采样一次网卡流量，避免多个任务重复采样把差值算成 0。"""
    if psutil is None:
        return _net_cache
    now = time.time()
    if _net_cache["t"] and now - _net_cache["t"] < 0.9:
        return _net_cache
    try:
        c = psutil.net_io_counters()
    except Exception:
        return _net_cache
    if not _net_cache["t"]:
        _net_cache.update(t=now, down=0.0, up=0.0)
        return _net_cache
    dt_ = max(0.001, now - _net_cache["t"])
    prev = _net_cache.get("_raw") or (c.bytes_recv, c.bytes_sent)
    down = max(0.0, (c.bytes_recv - prev[0]) / dt_ / 1024.0)
    up = max(0.0, (c.bytes_sent - prev[1]) / dt_ / 1024.0)
    _net_cache.update(t=now, down=down, up=up, _raw=(c.bytes_recv, c.bytes_sent))
    return _net_cache


def _removable_drives() -> list[str]:
    """枚举可移动盘（U 盘）。"""
    out = []
    try:
        DRIVE_REMOVABLE = 2
        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if not (mask >> i) & 1:
                continue
            root = f"{chr(65 + i)}:\\"
            if ctypes.windll.kernel32.GetDriveTypeW(root) == DRIVE_REMOVABLE:
                out.append(f"{chr(65 + i)}:")
    except Exception as exc:
        _swallow('task_engine._removable_drives', exc)
    return out


def _probe_ping(host: str, timeout_ms: int = 1200) -> float:
    """返回往返毫秒；不通返回 -1。"""
    if not host:
        return -1.0
    try:
        r = subprocess.run(["ping", "-n", "1", "-w", str(timeout_ms), host],
                           capture_output=True, text=True, errors="ignore",
                           creationflags=0x08000000, timeout=8)
        out = (r.stdout or "") + (r.stderr or "")
        m = re.search(r"[=<]\s*(\d+)\s*ms", out)
        if m:
            return float(m.group(1))
        return 0.0 if r.returncode == 0 else -1.0
    except Exception:
        return -1.0


def _probe_port(host: str, port: int, timeout: float = 1.5) -> bool:
    import socket
    try:
        with socket.create_connection((host or "127.0.0.1", int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _probe_web(url: str, keyword: str = "") -> tuple[float, str]:
    """返回 (状态码, 说明)。有 keyword 时按「页面是否包含关键字」给 1/0。"""
    import urllib.request
    if not url:
        return 0, "未设置网址"
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0 MStart"})
        with urllib.request.urlopen(req, timeout=8) as resp:
            code = resp.getcode()
            if keyword:
                body = resp.read(400000).decode("utf-8", "ignore")
                return (1 if keyword in body else 0), \
                       f"HTTP {code}，{'包含' if keyword in body else '不含'}「{keyword}」"
            return float(code), f"HTTP {code}"
    except Exception as exc:                       # noqa: BLE001
        return 0, f"访问失败：{type(exc).__name__}"


def nvidia_gpus() -> list[dict]:
    """读取 NVIDIA 显卡信息（多卡）。无 nvidia-smi 时返回空列表。"""
    global _GPU_STATS
    now = time.time()
    cached = globals().get("_GPU_STATS")
    if cached and now - cached[0] < 2:
        return cached[1]
    gpus: list[dict] = []
    try:
        r = subprocess.run(
            ["nvidia-smi",
             "--query-gpu=name,utilization.gpu,memory.used,memory.total,temperature.gpu",
             "--format=csv,noheader,nounits"],
            capture_output=True, text=True, errors="ignore",
            creationflags=0x08000000, timeout=5)
        if r.returncode == 0:
            for line in r.stdout.splitlines():
                parts = [p.strip() for p in line.split(",")]
                if len(parts) < 5:
                    continue
                try:
                    used = float(parts[2])
                    total = float(parts[3])
                    gpus.append({
                        "name": parts[0],
                        "util": float(parts[1]),
                        "mem_used": used,
                        "mem_total": total,
                        "mem_percent": (used / total * 100.0) if total else 0.0,
                        "temp": float(parts[4]),
                    })
                except ValueError:
                    continue
    except Exception:
        gpus = []
    _GPU_STATS = (now, gpus)
    return gpus


def _probe_gpu() -> tuple[float | None, str]:
    """NVIDIA 显卡占用，多卡取最大值。"""
    gpus = nvidia_gpus()
    if gpus:
        util = max(g["util"] for g in gpus)
        names = "、".join(g["name"] for g in gpus[:2])
        return util, f"GPU 占用 {util:.0f}%（{names}）"
    return None, "未检测到 NVIDIA 显卡（需要 nvidia-smi）"


def _probe_gpu_mem() -> tuple[float | None, str]:
    gpus = nvidia_gpus()
    if not gpus:
        return None, "未检测到 NVIDIA 显卡（需要 nvidia-smi）"
    used = sum(g["mem_used"] for g in gpus)
    total = sum(g["mem_total"] for g in gpus)
    pct = used / total * 100.0 if total else 0.0
    return pct, f"显存占用 {pct:.0f}%（{used:.0f} / {total:.0f} MB）"


def _probe_gpu_temp() -> tuple[float | None, str]:
    gpus = nvidia_gpus()
    if not gpus:
        return None, "未检测到 NVIDIA 显卡（需要 nvidia-smi）"
    temp = max(g["temp"] for g in gpus)
    return temp, f"GPU 温度 {temp:.0f}℃"


def probe_monitor(trig: dict) -> tuple[float | bool | None, str]:
    """读取一次监控值。返回 (值, 给人看的说明)；值为 None 表示这次读不到。"""
    typ = trig.get("type", "cpu")
    tgt = str(trig.get("target") or "").strip()
    try:
        if typ == "cpu":
            if psutil is None:
                return None, "缺少 psutil"
            v = psutil.cpu_percent(interval=None)
            return v, f"CPU 占用 {v:.0f}%"

        if typ == "mem":
            if psutil is None:
                return None, "缺少 psutil"
            m = psutil.virtual_memory()
            return m.percent, f"内存占用 {m.percent:.0f}%（{m.used / 2**30:.1f}G / {m.total / 2**30:.1f}G）"

        if typ == "gpu":
            return _probe_gpu()

        if typ == "gpu_mem":
            return _probe_gpu_mem()

        if typ == "gpu_temp":
            return _probe_gpu_temp()

        if typ in ("disk_usage", "disk_space"):
            if psutil is None:
                return None, "缺少 psutil"
            drive = tgt or "C:"
            if not drive.endswith("\\"):
                drive += "\\"
            u = psutil.disk_usage(drive)
            if typ == "disk_usage":
                return u.percent, f"{drive[:2]} 已用 {u.percent:.0f}%"
            free = u.free / 2**30
            return free, f"{drive[:2]} 剩余 {free:.1f} GB"

        if typ == "net_speed":
            s = _net_sample()
            direction = tgt or "down"
            val = {"down": s["down"], "up": s["up"],
                   "total": s["down"] + s["up"]}.get(direction, s["down"])
            return val, f"下行 {s['down']:.0f} KB/s，上行 {s['up']:.0f} KB/s"

        if typ == "internet":
            import socket
            try:
                socket.create_connection(("223.5.5.5", 53), timeout=2).close()
                return True, "网络已连接"
            except OSError:
                return False, "网络不通"

        if typ == "net_conn":
            if psutil is None:
                return None, "缺少 psutil"
            try:
                n = len(psutil.net_connections(kind="inet"))
            except Exception:
                n = 0
            return n, f"当前 {n} 个网络连接"

        if typ == "ping":
            ms = _probe_ping(tgt or "www.baidu.com")
            return (ms if ms >= 0 else 99999), \
                   (f"Ping {tgt} = {ms:.0f} ms" if ms >= 0 else f"Ping {tgt} 不通")

        if typ == "port":
            ok = _probe_port(tgt or "127.0.0.1", int(trig.get("port") or 80))
            return ok, f"{tgt or '127.0.0.1'}:{trig.get('port', 80)} {'开放' if ok else '关闭'}"

        if typ == "web_page":
            code, msg = _probe_web(tgt, str(trig.get("keyword") or ""))
            return code, msg

        if typ == "process":
            if psutil is None:
                return None, "缺少 psutil"
            want = (tgt or "").lower()
            if not want:
                return False, "未设置进程名"
            found = False
            for p in psutil.process_iter(["name"]):
                nm = (p.info.get("name") or "").lower()
                if nm == want or nm == want + ".exe":
                    found = True
                    break
            return found, f"{tgt} {'正在运行' if found else '未运行'}"

        if typ in ("program_result", "script_result"):
            if not tgt or not os.path.exists(tgt):
                return None, "路径不存在"
            if tgt.lower().endswith(".py"):
                cmd = [sys.executable, tgt]
            elif tgt.lower().endswith((".bat", ".cmd")):
                cmd = ["cmd", "/c", tgt]
            elif tgt.lower().endswith(".ps1"):
                cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", tgt]
            else:
                cmd = [tgt]
            r = subprocess.run(cmd, capture_output=True, creationflags=0x08000000,
                               timeout=int(trig.get("timeout") or 120))
            return float(r.returncode), f"退出码 {r.returncode}"

        if typ == "file_watch":
            field = trig.get("field", "exists")
            p = Path(tgt) if tgt else None
            if not p or not tgt:
                return None, "未设置路径"
            if field == "exists":
                ok = p.exists()
                return ok, f"{p.name} {'存在' if ok else '不存在'}"
            if field == "count":
                n = len(list(p.glob("*"))) if p.is_dir() else 0
                return n, f"{p.name} 内有 {n} 项"
            if not p.exists():
                return 0, f"{p.name} 不存在"
            if field == "mtime":
                return p.stat().st_mtime, f"{p.name} 修改于 " + \
                    dt.datetime.fromtimestamp(p.stat().st_mtime).strftime("%m-%d %H:%M")
            return p.stat().st_size / 1024.0, f"{p.name} 大小 {p.stat().st_size / 1024:.0f} KB"

        if typ == "file_text":
            p = Path(tgt) if tgt else None
            if not p or not p.is_file():
                return None, "文件不存在"
            kw = str(trig.get("keyword") or "")
            try:
                txt = p.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                txt = ""
            ok = bool(kw) and kw in txt
            return ok, f"{p.name} {'包含' if ok else '不含'}「{kw}」"

        if typ == "usb":
            drives = _removable_drives()
            if tgt:
                drives = [d for d in drives if d.upper() == tgt.upper().rstrip("\\")]
            return len(drives), f"可移动盘 {len(drives)} 个" + \
                (f"（{', '.join(drives)}）" if drives else "")

    except Exception as exc:                       # noqa: BLE001
        return None, f"{type(exc).__name__}: {exc}"
    return None, f"未知监控项：{typ}"


def eval_monitor(trig: dict, val, prev=None) -> bool:
    """把监控值和条件比一下。"""
    op = trig.get("op", ">")
    if op == "change":
        return prev is not None and val != prev
    if op == "on":
        return bool(val)
    if op == "off":
        return not bool(val)
    try:
        target = float(trig.get("value") or 0)
        v = float(val)
    except (TypeError, ValueError):
        return False
    return {">": v > target, ">=": v >= target, "<": v < target,
            "<=": v <= target, "==": v == target, "!=": v != target}.get(op, False)


# ---------------------------------------------------------------- 动作执行

class Ctx:
    """执行动作时需要的宿主能力，由主程序注入（便于脱离 Tk 单测）。"""

    def __init__(self, open_url=None, launch_entry=None, remind=None,
                 resolve_entry=None, started_at=None, log=None, confirm=None,
                 rest_break=None):
        self.open_url = open_url or (lambda u: _shell_exec(u))
        self.launch_entry = launch_entry or (lambda e: _shell_exec(e.get("path", "")))
        self.remind = remind or (lambda title, text: None)
        self.resolve_entry = resolve_entry or (lambda ref: None)
        self.started_at = started_at or dt.datetime.now()
        self.log = log or (lambda msg: None)
        self.confirm = confirm or (lambda task: True)
        # 挡屏休息：默认只弹个提醒，主程序会换成真正的全屏遮罩
        self.rest_break = rest_break or (lambda mins, text: self.remind(
            "该休息了", f"起来活动 {mins} 分钟。\n{text}"))


def run_action(task: dict, ctx: Ctx | None = None) -> tuple[bool, str]:
    """执行一个任务的动作，返回 (是否成功, 说明)。"""
    ctx = ctx or Ctx()
    t = normalize(task)
    act = t["action"]
    kind = act.get("kind", "program")
    path = (act.get("path") or "").strip()
    args = (act.get("args") or "").strip()
    cwd = (act.get("cwd") or "").strip()

    try:
        if kind == "program":
            ref = act.get("vstart_ref")
            if not path and isinstance(ref, dict):
                entry = ctx.resolve_entry(ref)
                if entry:
                    ctx.launch_entry(entry)
                    return True, "已启动快捷方式"
                return False, "找不到对应的快捷方式"
            if not path:
                return False, "未设置程序路径"
            if act.get("admin"):
                ok = _shell_exec(path, args or None, "runas")
                return (True, "已以管理员身份启动") if ok else (False, "提权启动失败")
            cmd = [path] + (shlex.split(args, posix=False) if args else [])
            subprocess.Popen(cmd, cwd=cwd or None, close_fds=True)
            return True, "已启动程序"

        if kind == "open":
            if not path:
                return False, "未设置文件路径"
            ok = _shell_exec(path)
            return (True, "已打开") if ok else (False, "打开失败")

        if kind == "url":
            url = (act.get("url") or "").strip() or "https://www.baidu.com"
            ctx.open_url(url)
            return True, "已打开网页"

        if kind == "vstart":
            entry = ctx.resolve_entry({"name": act.get("name", "")})
            if not entry:
                return False, "找不到对应的快捷方式"
            ctx.launch_entry(entry)
            return True, "已启动快捷方式"

        if kind == "kill":
            proc = (act.get("process") or "").strip()
            if not proc:
                return False, "未设置进程名"
            subprocess.run(["taskkill", "/F", "/IM", proc],
                           capture_output=True, creationflags=0x08000000)
            return True, f"已结束进程 {proc}"

        if kind == "restart_process":
            if not path:
                return False, "未设置程序路径"
            exe = Path(path).name
            subprocess.run(["taskkill", "/F", "/IM", exe],
                           capture_output=True, creationflags=0x08000000)
            time.sleep(0.8)
            cmd = [path] + (shlex.split(args, posix=False) if args else [])
            subprocess.Popen(cmd, cwd=cwd or None, close_fds=True)
            return True, f"已重启 {exe}"

        if kind == "service":
            svc = (act.get("name") or "").strip()
            if not svc:
                return False, "未设置服务名"
            op = act.get("op", "start")
            ok = _service(svc, op)
            return (True, f"已{'启动' if op == 'start' else '停止'}服务 {svc}") \
                if ok else (False, f"{'启动' if op == 'start' else '停止'}服务失败（需要管理员权限？）")

        if kind == "sendkeys":
            keys = act.get("keys") or ""
            return (True, f"已发送按键 {keys}") if _send_keys(keys) else (False, "按键序列为空")

        if kind == "screensaver":
            return (True, "已启动屏保") if _screensaver() else (False, "启动屏保失败")

        if kind == "wallpaper":
            ok = _set_wallpaper(path, act.get("mode", "fill"))
            return (True, "已更换壁纸") if ok else (False, "壁纸文件不存在或设置失败")

        if kind == "clean_temp":
            days = max(1, int(act.get("days", 7)))
            cnt, size = _clean_temp(days)
            return True, f"清理 {cnt} 个临时文件，释放 {size / 1048576:.1f} MB"

        if kind == "time_announce":
            now = dt.datetime.now()
            txt = f"现在是{now.hour}点{now.minute}分"
            return (True, "已报时") if _tts(txt) else (False, "语音引擎不可用")

        if kind == "break_remind":
            ctx.rest_break(int(act.get("minutes", 5)), act.get("text") or "")
            return True, "已进入挡屏休息"

        if kind == "script":
            lang = act.get("lang", "bat")
            code = act.get("code", "")
            if not code.strip():
                return False, "脚本内容为空"
            suffix = {"bat": ".bat", "cmd": ".bat", "ps1": ".ps1",
                      "python": ".py", "vbs": ".vbs"}.get(lang, ".bat")
            f = Path(tempfile.gettempdir()) / f"vstart_task_{t['id']}{suffix}"
            f.write_text(code, encoding="utf-8")
            if lang == "ps1":
                cmd = ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-File", str(f)]
            elif lang == "python":
                cmd = [sys.executable, str(f)]
            elif lang == "vbs":
                cmd = ["cscript", "//nologo", str(f)]
            else:
                cmd = ["cmd", "/c", str(f)]
            subprocess.Popen(cmd, close_fds=True, creationflags=0x08000000)
            return True, f"已运行 {lang} 脚本"

        if kind == "remind":
            ctx.remind(act.get("title") or "计划任务", act.get("text") or t.get("name") or "")
            return True, "已弹出提醒"

        if kind == "sound":
            ok = _play_sound(path)
            return (True, "已播放") if ok else (False, "声音文件不存在或无法播放")

        if kind == "tts":
            ok = _tts(act.get("text") or t.get("name") or "")
            return (True, "已朗读") if ok else (False, "语音引擎不可用")

        # 电源类动作：可勾「执行前先关闭显示器」。先发关屏消息、稍等一下
        # 让显示器真的进待机，再走关机/重启，否则关机过程屏幕还会亮一会儿。
        if kind in ("shutdown", "restart", "logoff", "sleep", "hibernate", "lock") \
                and act.get("monitor_first"):
            try:
                _monitor_off()
                time.sleep(0.5)
            except Exception:
                pass

        if kind == "shutdown":
            subprocess.Popen("shutdown.exe -s -t 0", shell=True)
            return True, "正在关机"
        if kind == "restart":
            subprocess.Popen("shutdown.exe -r -t 0", shell=True)
            return True, "正在重启"
        if kind == "logoff":
            subprocess.Popen("shutdown.exe -l", shell=True)
            return True, "正在注销"
        if kind == "hibernate":
            subprocess.Popen("rundll32.exe powrprof.dll,SetSuspendState 1,1,0", shell=True)
            return True, "正在休眠"
        if kind == "sleep":
            subprocess.Popen("rundll32.exe powrprof.dll,SetSuspendState 0,1,0", shell=True)
            return True, "正在待机"
        if kind == "lock":
            ctypes.windll.user32.LockWorkStation()
            return True, "已锁定"

        if kind == "volume":
            mode = act.get("mode", "up")
            step = max(1, int(act.get("step", 2)))
            if mode == "up":
                _volume_step(step)
            elif mode == "down":
                _volume_step(-step)
            elif mode in ("mute_on", "mute_off", "mute_toggle"):
                _volume_mute()
            return True, "已调节音量"

        if kind == "mute":
            _volume_mute()
            return True, "已切换静音"

        if kind == "monitor_off":
            _monitor_off()
            return True, "已关闭显示器"

        if kind == "show_desktop":
            _show_desktop()
            return True, "已显示桌面"

        if kind == "screenshot":
            p = _screenshot(act.get("folder") or "")
            return (True, f"已保存 {p}") if p else (False, "截图失败")

        if kind == "empty_recycle":
            return (True, "已清空回收站") if _empty_recycle() else (False, "清空回收站失败")

        if kind == "flush_dns":
            subprocess.run(["ipconfig", "/flushdns"],
                           capture_output=True, creationflags=0x08000000)
            return True, "已刷新 DNS"

        return False, f"未知动作类型：{kind}"
    except Exception as exc:                      # noqa: BLE001 - 要把原因显示给用户
        return False, f"{type(exc).__name__}: {exc}"


# ---------------------------------------------------------------- 日志

class TaskLog:
    """任务日志（JSONL，保留最近 N 条）。"""

    def __init__(self, path: str | Path, keep: int = 500):
        self.path = Path(path)
        self.keep = keep

    def add(self, task: dict, ok: bool, message: str) -> None:
        rec = {
            "time": _fmt(dt.datetime.now()),
            "task": task.get("name", ""),
            "action": describe_action(task),
            "ok": bool(ok),
            "message": message,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
            self._trim()
        except OSError:
            pass

    def _trim(self) -> None:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()
        except OSError:
            return
        if len(lines) <= self.keep:
            return
        self.path.write_text("\n".join(lines[-self.keep:]) + "\n", encoding="utf-8")

    def tail(self, n: int = 100) -> list[dict]:
        try:
            lines = self.path.read_text(encoding="utf-8").splitlines()[-n:]
        except OSError:
            return []
        out = []
        for line in lines:
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
        return out


# ---------------------------------------------------------------- 调度器

def workstation_locked() -> bool | None:
    """当前工作站是否锁屏。取不到状态时返回 None。"""
    try:
        user32 = ctypes.windll.user32
        h = user32.OpenInputDesktop(0, False, 0x0100)   # DESKTOP_SWITCHDESKTOP
        if h:
            user32.CloseDesktop(h)
            return False
        return True
    except Exception:
        return None


def screensaver_running() -> bool | None:
    """屏保是否正在运行。"""
    try:
        b = wintypes.BOOL(0)
        ok = ctypes.windll.user32.SystemParametersInfoW(
            0x0072, 0, ctypes.byref(b), 0)              # SPI_GETSCREENSAVERRUNNING
        return bool(b.value) if ok else None
    except Exception:
        return None


# 超过这个秒数才触发，就算「错过」（程序没开 / 系统睡眠），而不是正常的到点抖动
MISSED_GRACE_SECONDS = 60


def catch_up_enabled(task: dict) -> bool:
    """该任务是否开启「错过预定时间后补跑」（options.catch_up）。"""
    return bool((task.get("options") or {}).get("catch_up"))


class Scheduler:
    """每秒 tick 一次，判断哪些任务到点。"""

    def __init__(self, tasks: list[dict], ctx: Ctx | None = None,
                 log: TaskLog | None = None):
        self.tasks = tasks
        self.ctx = ctx or Ctx()
        self.log = log
        self._fired: dict[str, str] = {}      # task id -> 已触发的时刻串
        self._last_tick: dt.datetime | None = None
        self._mon_checked: dict[str, dt.datetime] = {}   # 监控任务上次检测时刻
        self._mon_cond: dict[str, bool] = {}             # 上次条件是否成立（边沿触发）
        self._mon_last: dict[str, object] = {}           # 上次监控值（变化检测用）
        self._mon_msg: dict[str, str] = {}               # 触发时的说明
        self._mon_probing: set[str] = set()              # 正在后台采样的任务
        self._mon_probe_results: dict[str, tuple] = {}   # 采样结果（后台线程回投）
        self._sys_state: dict[str, bool | None] = {"lock": None, "screensaver": None}

    def _poll_system_events(self) -> set[str]:
        """轮询锁屏/屏保状态，返回本 tick 刚发生的事件类型。"""
        events: set[str] = set()
        locked = workstation_locked()
        prev = self._sys_state.get("lock")
        if locked is not None and prev is not None and locked != prev:
            events.add("lock" if locked else "unlock")
        if locked is not None:
            self._sys_state["lock"] = locked

        saver = screensaver_running()
        prev = self._sys_state.get("screensaver")
        if saver is not None and prev is not None and saver and not prev:
            events.add("screensaver")
        if saver is not None:
            self._sys_state["screensaver"] = saver
        return events

    def _on_resume(self, now: dt.datetime) -> None:
        """墙钟比上一次 tick 跳了一大截 → 刚从睡眠/休眠里醒来。"""
        for t in self.tasks:
            trig = t.get("trigger") or {}
            if trig.get("kind") != "resume" or not t.get("enabled", True):
                continue
            t["next_run"] = _fmt(now + dt.timedelta(seconds=int(trig.get("delay", 5))))

    def startup_pending(self, now: dt.datetime | None = None) -> list[dict]:
        """启动时需要用户先确认的待执行任务，但不执行它们。

        覆盖两类：一是关机期间错过、此刻已到点且开启了「错过后补跑」
        （options.catch_up）的任务；二是「开机启动后」这种一启动就会自动跑的。
        未开启补跑的任务错过就跳过：这里直接把 next_run 推到下一个时间点。
        锁屏、屏保、监控、空闲这类事件触发的任务不算在内。
        """
        now = now or dt.datetime.now()
        base = self.ctx.started_at or now
        out = []
        for t in self.tasks:
            if not t.get("enabled", True):
                continue
            kind = (t.get("trigger") or {}).get("kind", "daily")
            if kind in ("monitor", "lock", "unlock", "screensaver", "idle",
                        "session_end", "pre_shutdown", "pre_restart"):
                continue
            if kind == "startup":
                last = _parse_dt(t.get("last_run", ""))
                if last is not None and last >= base:
                    continue        # 这一轮已经跑过了
                out.append(t)
                continue
            try:
                if self._is_due(t, now):
                    if catch_up_enabled(t):
                        out.append(t)
                    else:
                        refresh_next(t, now, self.ctx.started_at)
            except Exception:
                continue
        return out

    def due_now(self, now: dt.datetime | None = None) -> list[dict]:
        """返回此刻已到点的时间型任务，但不执行它们（启动时用来先问一句）。

        只处理按时间触发的类型；锁屏、屏保、监控这类依赖系统事件的不算。
        """
        now = now or dt.datetime.now()
        out = []
        for t in self.tasks:
            if not t.get("enabled", True):
                continue
            kind = (t.get("trigger") or {}).get("kind", "daily")
            if kind in ("monitor", "lock", "unlock", "screensaver",
                        "session_end", "pre_shutdown", "pre_restart"):
                continue
            try:
                if self._is_due(t, now):
                    out.append(t)
            except Exception:
                continue
        return out

    def tick(self, now: dt.datetime | None = None,
             dispatch=None) -> list[dict]:
        """返回这一秒真正触发了的任务列表。

        ``dispatch(task, hit_msg)`` 给定时，tick 只做调度：监控采样与动作执行
        都交给后台线程，本函数立即返回（以前 ping/HTTP/重启动作会直接堵住
        Tk 主线程，整窗假死好几秒）。不给 dispatch 时保持原来的同步语义。
        """
        now = now or dt.datetime.now()
        if self._last_tick is not None:
            # 正常每秒一次；跳 90 秒以上只可能是系统睡过去了
            if (now - self._last_tick).total_seconds() > 90:
                self._on_resume(now)
        self._last_tick = now
        events = self._poll_system_events()
        fired = []
        for t in self.tasks:
            if not t.get("enabled", True):
                continue
            trig = t.get("trigger") or {}
            if trig.get("kind") == "monitor":
                if not self._check_monitor(t, now):
                    continue
            elif trig.get("kind") in ("lock", "unlock", "screensaver"):
                if trig.get("kind") not in events:
                    continue
            elif not self._is_due(t, now):
                continue
            elif not catch_up_enabled(t) and self._missed(t, now):
                # 错过太久（程序没开 / 系统睡眠）且没开「补跑」：跳过这一轮，排到下一次
                refresh_next(t, now, self.ctx.started_at)
                continue
            stamp = now.strftime("%Y-%m-%d %H:%M:%S")
            if self._fired.get(t["id"]) == stamp:
                continue
            self._fired[t["id"]] = stamp
            self._fire(t, now, dispatch=dispatch)
            fired.append(t)
        return fired

    def _missed(self, t: dict, now: dt.datetime) -> bool:
        """这一轮是否已经错过太久（超过宽限），而不是正常的到点触发。"""
        kind = (t.get("trigger") or {}).get("kind", "daily")
        if kind in ("startup", "idle"):
            return False
        nxt = _parse_dt(t.get("next_run", ""))
        if nxt is None:
            return False
        return (now - nxt).total_seconds() > MISSED_GRACE_SECONDS

    def _start_probe(self, key: str, trig: dict) -> None:
        """后台跑一次监控采样（ping/HTTP/进程查询都可能阻塞几秒）。"""
        if key in self._mon_probing:
            return
        self._mon_probing.add(key)

        def work():
            try:
                self._mon_probe_results[key] = probe_monitor(trig)
            except Exception:                       # noqa: BLE001
                self._mon_probe_results[key] = (None, "")
            finally:
                self._mon_probing.discard(key)

        threading.Thread(target=work, name="task-probe", daemon=True).start()

    def _check_monitor(self, t: dict, now: dt.datetime) -> bool:
        """监控触发：按间隔采样，条件由「不成立→成立」时才触发（变化类每次变化都触发）。

        采样放到工作线程，结果等下一 tick 再取；这里只做比较和记账。
        """
        trig = t.get("trigger") or {}
        key = t["id"]
        interval = max(1, int(trig.get("interval", 5)))
        last = self._mon_checked.get(key)
        if last is None or (now - last).total_seconds() >= interval:
            self._mon_checked[key] = now
            self._start_probe(key, trig)

        res = self._mon_probe_results.pop(key, None)
        if res is None:
            return False
        val, msg = res
        if val is None:
            return False
        prev_val = self._mon_last.get(key)
        self._mon_last[key] = val

        if trig.get("op") == "change":
            hit = prev_val is not None and val != prev_val
        else:
            cond = eval_monitor(trig, val)
            prev_cond = self._mon_cond.get(key)
            self._mon_cond[key] = cond
            hit = cond and prev_cond is not True
        if not hit:
            return False

        # 冷却：刚跑过就先压一压，避免条件一直成立时反复执行
        cooldown = int(trig.get("cooldown", 60))
        last_run = _parse_dt(t.get("last_run", ""))
        if cooldown and last_run is not None and \
                (now - last_run).total_seconds() < cooldown:
            return False
        self._mon_msg[key] = msg
        return True

    def _is_due(self, t: dict, now: dt.datetime) -> bool:
        trig = t.get("trigger") or {}
        kind = trig.get("kind", "daily")
        if kind == "idle":
            need = int(trig.get("minutes", 5)) * 60
            # 空闲满 N 分钟，且距上次触发也过了 N 分钟
            if idle_seconds() < need:
                return False
            last = _parse_dt(t.get("last_run", ""))
            return last is None or (now - last).total_seconds() >= need
        nxt = _parse_dt(t.get("next_run", ""))
        if nxt is None:
            refresh_next(t, now, self.ctx.started_at)
            nxt = _parse_dt(t.get("next_run", ""))
            if nxt is None:
                return False
        # 到点即可；容差 1 秒，避免 after() 抖动错过整秒
        return now >= nxt - dt.timedelta(seconds=1)

    def _fire(self, t: dict, now: dt.datetime, skip_confirm: bool = False,
              dispatch=None) -> None:
        if not skip_confirm and (t.get("options") or {}).get("confirm"):
            if not self.ctx.confirm(t):
                return
        hit = self._mon_msg.pop(t["id"], "")
        t["last_run"] = _fmt(now)
        t["run_count"] = int(t.get("run_count", 0)) + 1
        if (t.get("trigger") or {}).get("kind") == "monitor":
            t["next_run"] = ""          # 监控任务没有「下次时间」
        else:
            refresh_next(t, now, self.ctx.started_at)
        if dispatch is not None:
            # 动作交给调用方的工作线程，结果由它回投后记录日志
            dispatch(t, hit)
            return
        ok, msg = run_action(t, self.ctx)
        if hit:
            msg = f"{hit} → {msg}"
        if self.log is not None and not (t.get("options") or {}).get("silent"):
            self.log.add(t, ok, msg)
        try:
            self.ctx.log(f"[任务] {t.get('name','')} → {'成功' if ok else '失败'}：{msg}")
        except Exception as exc:
            _swallow('task_engine._fire', exc)

    def fire_events(self, kind: str, now: dt.datetime | None = None) -> list[dict]:
        """立刻执行所有由某个系统事件触发的任务，返回实际执行了的任务。

        目前用于「关机/重启/注销时」：Windows 发来会话结束通知时调用。
        这里**跳过确认框**——关机流程正在等我们回应，弹窗会把关机卡死。
        """
        now = now or dt.datetime.now()
        done: list[dict] = []
        for t in list(self.tasks):
            if not t.get("enabled", True):
                continue
            if (t.get("trigger") or {}).get("kind") != kind:
                continue
            try:
                self._fire(t, now, skip_confirm=True)
                done.append(t)
            except Exception as exc:
                _swallow('task_engine.fire_events', exc)
        return done
