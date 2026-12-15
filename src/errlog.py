# -*- coding: utf-8 -*-
"""统一错误日志与「静默异常」记账。

背景：项目里曾有近 200 处 ``except Exception: pass``。桌面应用的静默失败
最难排查——用户报「点了没反应」，日志里一片空白。但反过来，无差别地给每一处
补日志也不行：``_render`` 这类每秒重绘几十次的路径一旦持续失败，会瞬间把
error.log 刷到几百 MB。

所以这里提供两档：

- :func:`log_error` —— 明确知道该记的失败（保存/删除/加解密/权限），照实记。
- :func:`swallow`   —— 原本被 ``pass`` 吞掉、事后又需要可观测的失败。
  按调用点做节流：同一 tag 只在第 1/10/100/1000/10000 次落盘，日志量有上界，
  但「有没有出错、错在哪、错了多少次」全都留得下来。

进程退出时把统计汇总写一行，便于事后一眼看出哪里在持续失败。
"""
from __future__ import annotations

import atexit
import datetime
import os
import sys
import threading
from pathlib import Path

# 默认日志位置：打包后是 <exe目录>/config/error.log，源码运行是 <项目根>/config/error.log
APP_DIR = (Path(sys.executable).parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent.parent)
_LOG_PATH = APP_DIR / "config" / "error.log"

_COUNTS: dict[str, int] = {}
_LOCK = threading.Lock()
_THRESHOLDS = (1, 10, 100, 1000, 10000)
_summary_written = False


def set_log_path(path: str | os.PathLike) -> None:
    """由主程序指定日志路径，保证和它自己的 _log_error 写同一个文件。"""
    global _LOG_PATH
    _LOG_PATH = Path(path)


def log_path() -> Path:
    return _LOG_PATH


def log_error(msg: str) -> None:
    """追加一行到 error.log。**绝不抛异常**——日志失败不能影响主流程。"""
    try:
        p = _LOG_PATH
        p.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(p, "a", encoding="utf-8") as f:
            f.write(f"[{stamp}] {msg}\n")
    except Exception:
        pass


def swallow(tag: str, exc: BaseException | None = None) -> None:
    """记一次「被吞掉的异常」。

    :param tag: 调用点标识，通常用所在函数名，便于定位。
    :param exc: 捕获到的异常对象，可为 None。

    只在阈值次数上落盘，因此放在每秒几十次的热路径里也是安全的。
    """
    try:
        with _LOCK:
            n = _COUNTS.get(tag, 0) + 1
            _COUNTS[tag] = n
        if n in _THRESHOLDS:
            detail = ""
            if exc is not None:
                detail = f" {type(exc).__name__}: {exc}"
            log_error(f"[已忽略] {tag} 第 {n} 次{detail}")
    except Exception:
        pass


def counts() -> dict[str, int]:
    """当前各调用点的累计次数（只读副本，供诊断用）。"""
    with _LOCK:
        return dict(_COUNTS)


def write_summary() -> None:
    """把统计写一行到日志。退出时自动调用，也可手工触发。"""
    global _summary_written
    try:
        with _LOCK:
            if _summary_written:
                return
            _summary_written = True
            snap = dict(_COUNTS)
        if not snap:
            return
        total = sum(snap.values())
        top = sorted(snap.items(), key=lambda kv: kv[1], reverse=True)[:10]
        brief = ", ".join(f"{k}×{v}" for k, v in top)
        log_error(f"[已忽略汇总] 共 {total} 次，涉及 {len(snap)} 处；高频：{brief}")
    except Exception:
        pass


atexit.register(write_summary)
