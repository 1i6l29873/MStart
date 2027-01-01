# -*- coding: utf-8 -*-
"""日志目录的唯一来源：固定放在用户目录，跟 exe 放哪没有关系。

为什么不用 ``<exe目录>/config``：日志跟着 exe 走的话，用户一旦把程序从
D 盘挪到别处（或换个盘符、重装到另一个目录），以前的记录就找不到了；
排查问题最需要的恰恰是"之前那次为什么失败"。

所以这里固定成：

    %LOCALAPPDATA%\\VStartClone\\logs\\

打包发行、绿色拷贝、换盘符、换机器（同一用户）都落在同一个位置。
需要改地方时设环境变量 ``VSTART_LOG_DIR`` 即可，不用改代码。

主程序、桌面助手插件、错误日志模块都从这里取路径，保证写的是同一个目录。
"""
from __future__ import annotations

import os
import shutil
from pathlib import Path

APP_FOLDER = "VStartClone"
LOG_NAMES = ("crash.log", "error.log", "desktoplite-error.log", "drop-debug.log")


def log_dir() -> Path:
    """日志目录（不存在就建）。取不到用户目录时退回程序目录下的 logs。"""
    env = (os.environ.get("VSTART_LOG_DIR") or "").strip()
    if env:
        path = Path(os.path.expandvars(env))
    else:
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA")
        if base:
            path = Path(base) / APP_FOLDER / "logs"
        else:
            path = Path(__file__).resolve().parent.parent / "logs"
    try:
        path.mkdir(parents=True, exist_ok=True)
    except Exception:
        pass
    return path


def log_file(name: str = "crash.log") -> Path:
    """某个日志文件的完整路径（目录会顺手建好）。"""
    return log_dir() / name


def migrate_legacy(*old_dirs) -> None:
    """把老版本留在 config 目录里的日志并过来。

    只复制、不删除、不覆盖已经存在的文件：老版本可能还在用同一个 config
    目录，动它容易出问题；新目录已有内容时也以新的为准。
    """
    target = log_dir()
    for old in old_dirs:
        try:
            old = Path(old)
            if not old.is_dir() or old.resolve() == target.resolve():
                continue
            for name in LOG_NAMES:
                src = old / name
                if not src.is_file():
                    continue
                dst = target / name
                if dst.exists():
                    continue
                shutil.copy2(str(src), str(dst))
        except Exception:
            continue