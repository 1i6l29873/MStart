# -*- coding: utf-8 -*-
"""移动盘盘符漂移修复。

问题：U 盘、移动硬盘每次插进来可能变成别的盘符（U: → V:），
配置里存的是带盘符的绝对路径，下次就找不到。

做法：给每个条目额外记两样东西 ——
  vol_serial : 目标所在卷的序列号（格式化才变，插拔不变）
  vol_path   : 目标在该卷内的相对路径（如 Tools\\a.exe）
启动时如果原路径不存在，就按序列号把当前盘符找出来重新拼路径。
"""
import ctypes
import os
import string
from ctypes import wintypes

from errlog import swallow as _swallow

_k32 = ctypes.windll.kernel32
_k32.GetVolumeInformationW.restype = wintypes.BOOL
_cache: dict[int, str] | None = None


def volume_serial(root: str) -> int:
    """取卷序列号；root 形如 'U:\\'。失败返回 0。"""
    serial = wintypes.DWORD(0)
    try:
        ok = _k32.GetVolumeInformationW(
            ctypes.c_wchar_p(root), None, 0,
            ctypes.byref(serial), None, None, None, 0)
    except Exception:
        return 0
    return int(serial.value) if ok else 0


def split_volume(path: str) -> tuple[int, str]:
    """把绝对路径拆成 (卷序列号, 卷内相对路径)。"""
    try:
        full = os.path.abspath(path)
    except Exception:
        return 0, ""
    drive, rest = os.path.splitdrive(full)
    if not drive:
        return 0, ""
    serial = volume_serial(drive + "\\")
    return serial, rest.lstrip("\\")


def _mount_map() -> dict[int, str]:
    """枚举当前所有盘符，建立 序列号 → 根路径 的映射（一次运行只扫一次）。"""
    global _cache
    if _cache is not None:
        return _cache
    m: dict[int, str] = {}
    for ch in string.ascii_uppercase:
        root = f"{ch}:\\"
        try:
            if not os.path.exists(root):
                continue
        except OSError:
            continue
        s = volume_serial(root)
        if s:
            m.setdefault(s, root)
    _cache = m
    return m


def refresh() -> None:
    """盘符有变化（插拔）后调用，下次重新扫描。"""
    global _cache
    _cache = None


def locate(entry: dict, missing_path: str) -> str | None:
    """原路径失效时，按卷序列号找回真实路径；找不到返回 None。"""
    serial = entry.get("vol_serial") or 0
    rel = (entry.get("vol_path") or "").strip()
    try:
        serial = int(serial)
    except Exception:
        serial = 0
    if not serial or not rel:
        # 老条目没记过卷信息：试着从失效路径本身反推（盘符没了也能算序列号吗？不能）
        return None
    root = _mount_map().get(serial)
    if not root:
        refresh()
        root = _mount_map().get(serial)
    if not root:
        return None
    cand = os.path.join(root, rel)
    if os.path.exists(cand):
        return cand
    # 个别情况下大小写/分隔符差异，再试一次规范化比较
    try:
        low = cand.lower()
        for ch in string.ascii_uppercase:
            alt = low.replace(root.lower(), f"{ch.lower()}:\\", 1)
            if alt != low and os.path.exists(alt):
                return alt
    except Exception as exc:
        _swallow('pathres.locate', exc)
    return None


def attach(entry: dict) -> bool:
    """路径当前可用时，把卷序列号 + 卷内路径记进条目。返回是否有改动。"""
    path = (entry.get("path") or "").strip()
    if not path or path.startswith("#") or path.startswith(">"):
        return False
    low = path.lower()
    if low.startswith(("http://", "https://", "www.", "ftp://", "shell:")):
        return False
    if not os.path.isabs(path):
        return False          # 相对路径交给 relative_path 那套逻辑
    if not os.path.exists(path):
        return False
    serial, rel = split_volume(path)
    if not serial:
        return False
    changed = False
    if entry.get("vol_serial") != serial:
        entry["vol_serial"] = serial
        changed = True
    if entry.get("vol_path") != rel:
        entry["vol_path"] = rel
        changed = True
    return changed


def fix(entry: dict) -> tuple[str, str | None]:
    """返回 (可用的路径, 错误说明)。路径本来就在就原样返回。"""
    path = (entry.get("path") or "").strip()
    if not path:
        return path, None
    if not os.path.isabs(path):
        return path, None      # 相对路径或特殊写法，不在这里处理
    if os.path.exists(path):
        return path, None
    found = locate(entry, path)
    if found:
        return found, None
    # 有卷信息但没找到 → 大概率是盘没插
    if entry.get("vol_serial"):
        return path, (f"找不到目标：{path}\n"
                      "原文件所在的 U 盘/移动硬盘可能没有插上，"
                      "或者里面的文件被移动过。")
    return path, None