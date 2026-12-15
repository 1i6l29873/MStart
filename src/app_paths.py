# -*- coding: utf-8 -*-
"""程序目录与原版安装目录的统一解析。

复刻版需要读取原版的皮肤、VICON 图标库、插件和 Config.ini；这些资源
早期在多处被写死成一个固定目录。这里集中处理：

1. 用户可在 ``config/paths.json`` 里指定 ``original_dir``；
2. 支持环境变量 ``VSTART_ORIGINAL``；
3. 自动探测常见安装位置与注册表卸载项；
4. 全部失败时返回 None，调用方按“没有原版资源”降级，而不是静默指向
   一个不存在的路径。
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

from errlog import swallow as _swallow

_OVERRIDE_FILE = "paths.json"


def app_dir() -> Path:
    """程序目录：源码运行是 src 的上一级，打包后是 exe 所在目录。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def config_dir() -> Path:
    return app_dir() / "config"


def ensure_runtime_dirs() -> None:
    """启动兜底：保证 config 目录存在，并把内嵌的皮肤释放到程序目录。

    打包版把 Skin 打进了 exe（_MEIPASS）。换一台电脑只拷 exe 时，程序目录
    没有 Skin，界面就会掉回无皮肤外壳。这里在首次启动时补一份，之后用户
    自己换皮肤也不会被覆盖。
    """
    try:
        config_dir().mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        _swallow('app_paths.ensure_runtime_dirs', exc)
    meipass = getattr(sys, "_MEIPASS", None)
    if not meipass:
        return  # 源码运行：Skin 就在项目里，无需释放
    src = Path(meipass) / "Skin"
    dst = app_dir() / "Skin"
    try:
        if not src.is_dir():
            return
        if dst.is_dir() and any(dst.iterdir()):
            return
        import shutil
        shutil.copytree(src, dst, dirs_exist_ok=True)
    except Exception as exc:
        _swallow('app_paths.ensure_runtime_dirs', exc)


_original_cache: Path | None | bool = False  # False = 尚未解析


def _read_override() -> Path | None:
    p = config_dir() / _OVERRIDE_FILE
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception:
        return None
    raw = str(data.get("original_dir") or "").strip()
    if not raw:
        return None
    path = Path(os.path.expandvars(raw))
    return path if path.is_dir() else None


def _looks_like_original(path: Path) -> bool:
    try:
        return path.is_dir() and (
            (path / "VStart.exe").is_file()
            or (path / "Files" / "Config.ini").is_file()
            or (path / "Skin").is_dir()
            or (path / "Plugins").is_dir()
        )
    except OSError:
        return False


def _from_registry() -> Path | None:
    """从卸载表里找“音速启动 / VStart”的安装位置。"""
    try:
        import winreg
    except Exception:
        return None
    roots = [
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall"),
        (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall"),
    ]
    for hive, sub in roots:
        try:
            with winreg.OpenKey(hive, sub) as key:
                for i in range(winreg.QueryInfoKey(key)[0]):
                    try:
                        name = winreg.EnumKey(key, i)
                        with winreg.OpenKey(key, name) as item:
                            try:
                                display = str(winreg.QueryValueEx(item, "DisplayName")[0])
                            except OSError:
                                continue
                            low = display.lower()
                            if "音速启动" not in display and "vstart" not in low:
                                continue
                            for value_name in ("InstallLocation", "DisplayIcon", "UninstallString"):
                                try:
                                    raw = str(winreg.QueryValueEx(item, value_name)[0]).strip('"')
                                except OSError:
                                    continue
                                if not raw:
                                    continue
                                path = Path(raw.split(",")[0].strip('"'))
                                if path.suffix.lower() in (".exe", ".ico"):
                                    path = path.parent
                                if _looks_like_original(path):
                                    return path
                    except OSError:
                        continue
        except OSError:
            continue
    return None


def detect_original() -> Path | None:
    env = os.environ.get("VSTART_ORIGINAL", "").strip()
    if env:
        p = Path(os.path.expandvars(env))
        if _looks_like_original(p):
            return p
    override = _read_override()
    if override is not None:
        return override
    here = app_dir()
    candidates = [
        here / "Original",
        Path(r"F:\VStart"),
        Path(r"D:\VStart"),
        Path(r"C:\VStart"),
        Path(r"E:\VStart"),
    ]
    # 安装目录的常见父级：Program Files 下再套一层
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                 os.environ.get("ProgramW6432")):
        if base:
            candidates.append(Path(base) / "VStart")
            candidates.append(Path(base) / "音速启动")
    for p in candidates:
        if _looks_like_original(p):
            return p
    return _from_registry()


def original_dir() -> Path | None:
    global _original_cache
    if _original_cache is False:
        _original_cache = detect_original()
    return _original_cache


def set_original_dir(path: str | Path | None) -> None:
    """运行时切换原版目录，并写入 config/paths.json。"""
    global _original_cache
    p = Path(path) if path else None
    _original_cache = p if p is not None and _looks_like_original(p) else None
    try:
        cfg = config_dir() / _OVERRIDE_FILE
        cfg.parent.mkdir(parents=True, exist_ok=True)
        data = {}
        if cfg.is_file():
            try:
                data = json.loads(cfg.read_text(encoding="utf-8"))
            except Exception:
                data = {}
        data["original_dir"] = str(_original_cache) if _original_cache else ""
        cfg.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception as exc:
        _swallow('app_paths.set_original_dir', exc)
