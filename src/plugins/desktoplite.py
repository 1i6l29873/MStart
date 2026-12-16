# -*- coding: utf-8 -*-
"""桌面助手（内置小程序）——毛玻璃「桌面盒子」面板。

视觉和 360 桌面助手的桌面盒子一致：

* 圆角毛玻璃底板（截取背后桌面 → 高斯模糊 → 压暗 → 圆角遮罩）；
* 顶部「桌面」标题 + 右侧 5 个图标按钮（整理 / 固定 / 加号 / 菜单 / 折叠）；
* 正文是竖排条目：此电脑、网络、回收站，然后按 程序→文件夹→文档→图片→
  压缩包→其他 排列桌面图标，带真实系统图标和文字阴影；
* 单击打开、右键改归类/隐藏，滚轮滚动，整窗可拖动、右下角可缩放；
* 菜单里可调透明度、图标大小、锁定位置、开机自动启动（写 HKCU Run）。

配置：config\\desktoplite.json
"""
from __future__ import annotations

import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
from ctypes import wintypes
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog
from tkinter import ttk

try:
    from PIL import Image, ImageChops, ImageDraw, ImageFilter, ImageFont, ImageGrab, ImageTk
except Exception:  # pragma: no cover
    Image = None

APP_NAME = "桌面助手"
def _config_dir() -> Path:
    """配置目录：优先环境变量，其次主程序 config 目录（跟着程序走，换电脑也正常）。"""
    env = os.environ.get("VSTART_CONFIG", "").strip()
    if env:
        return Path(env)
    try:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
        import app_paths
        return app_paths.config_dir()
    except Exception:
        return Path(__file__).resolve().parent.parent.parent / "config"


CONFIG_DIR = _config_dir()
CFG_FILE = CONFIG_DIR / "desktoplite.json"


def _log_dir() -> Path:
    """插件自己的日志也写用户目录下的 logs，和主程序用同一个文件夹。"""
    try:
        import logpaths
        return logpaths.log_dir()
    except Exception:
        try:
            return _config_dir() / "logs"
        except Exception:
            return Path(".") / "logs"


# ---------------- 层级工具 ----------------
_SHELL_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd")


def _win_pid(hwnd) -> int:
    try:
        pid = wintypes.DWORD(0)
        ctypes.windll.user32.GetWindowThreadProcessId(
            ctypes.c_void_p(int(hwnd)), ctypes.byref(pid))
        return pid.value
    except Exception:                              # noqa: BLE001
        return 0


def at_z_bottom(hwnd) -> bool:
    """hwnd 下面（Z 序更低）还有没有「别的程序」的可见窗口。

    桌面图标层（Progman / WorkerW）和任务栏不算，它们本来就在更下面。
    已经在最底就返回 True —— 调用方据此跳过 SetWindowPos。
    这一条是防闪的关键：以前每个栏每隔一两秒都无条件 SetWindowPos 一遍，
    几个窗口轮流把自己压到最底，肉眼就是右侧几块面板交替闪。
    """
    try:
        u = ctypes.windll.user32
        u.GetWindow.restype = ctypes.c_void_p
        u.GetWindow.argtypes = [ctypes.c_void_p, wintypes.UINT]
        u.IsWindowVisible.argtypes = [ctypes.c_void_p]
        u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        me = os.getpid()
        h = u.GetWindow(ctypes.c_void_p(int(hwnd)), 2)      # GW_HWNDNEXT
        for _ in range(400):
            if not h:
                return True
            if u.IsWindowVisible(ctypes.c_void_p(h)):
                buf = ctypes.create_unicode_buffer(64)
                u.GetClassNameW(ctypes.c_void_p(h), buf, 64)
                if buf.value not in _SHELL_CLASSES and _win_pid(h) != me:
                    return False
            h = u.GetWindow(ctypes.c_void_p(h), 2)
        return True
    except Exception:                              # noqa: BLE001
        return False


def _tk_panels():
    """本程序所有可见的面板窗口 [(hwnd, 标题)]，按 Z 序从最上到最下。"""
    out = []
    try:
        u = ctypes.windll.user32
        u.GetWindow.restype = ctypes.c_void_p
        u.GetWindow.argtypes = [ctypes.c_void_p, wintypes.UINT]
        u.GetTopWindow.restype = ctypes.c_void_p
        u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        u.GetWindowTextW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]
        u.IsWindowVisible.argtypes = [ctypes.c_void_p]
        me = os.getpid()
        h = u.GetTopWindow(None)
        for _ in range(400):
            if not h:
                break
            if u.IsWindowVisible(ctypes.c_void_p(h)) and _win_pid(h) == me:
                cb = ctypes.create_unicode_buffer(64)
                u.GetClassNameW(ctypes.c_void_p(h), cb, 64)
                if cb.value == "TkTopLevel":
                    tb = ctypes.create_unicode_buffer(120)
                    u.GetWindowTextW(ctypes.c_void_p(h), tb, 120)
                    out.append((int(h), tb.value))
            h = u.GetWindow(ctypes.c_void_p(h), 2)
    except Exception:                              # noqa: BLE001
        pass
    return out


def sink_group(keep=None) -> None:
    """把面板沉回桌面层：壁纸之上、所有应用窗口之下，不压任何程序。

    沉底顺序固定：先沉信息栏（热榜/新闻/行情/收纳盒），最后沉桌面助手，
    所以桌面助永远是 Z 序最低的那一块。keep 指定的窗口保持不动（用户刚点的那块）。
    """
    try:
        keep = int(keep) if keep else 0
        wins = _tk_panels()
        rest = [h for h, t in wins if h != keep and t != "桌面助手"]
        desk = [h for h, t in wins if h != keep and t == "桌面助手"]
        moved = False
        for h in rest:
            if not at_z_bottom(h):
                sink_to_bottom(h)
                moved = True
        if moved or desk:
            for h in desk:                 # 助手放最后，保证它在最底
                sink_to_bottom(h)
    except Exception:                              # noqa: BLE001
        pass


def sink_others(keep_hwnd) -> None:
    """点某块面板时：只让它留在上面，其它面板退回桌面层。"""
    sink_group(keep=keep_hwnd)


class _WRect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def sink_to_bottom(hwnd) -> bool:
    """把窗口压到 Z 序最底（桌面壁纸之上），并立刻把内容重画回来。

    踩过的坑：对 Tk 的分层窗口单独调 SetWindowPos(HWND_BOTTOM) 之后，
    窗口位置是对的，但画布内容会被清成整块透明 —— 看起来就是「点过之后
    面板凭空消失 / 回底没生效」。实测在同一位置补一次 NOZORDER 的
    SetWindowPos（几何不变）就能把内容刷回来，且因为几何没变不会闪。
    """
    try:
        u = ctypes.windll.user32
        h = ctypes.c_void_p(int(hwnd))
        u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_WRect)]
        ok = u.SetWindowPos(h, ctypes.c_void_p(1), 0, 0, 0, 0,
                            0x0002 | 0x0001 | 0x0010)   # BOTTOM|NOMOVE|NOSIZE|NOACTIVATE
        rc = _WRect()
        if u.GetWindowRect(h, ctypes.byref(rc)):
            w = rc.right - rc.left
            ht = rc.bottom - rc.top
            if w > 0 and ht > 0:
                u.SetWindowPos(h, None, rc.left, rc.top, w, ht, 0x0004 | 0x0010)
        return bool(ok)
    except Exception:                              # noqa: BLE001
        return False


def _dialog_release(master) -> None:
    try:
        n = int(getattr(master, "_dialog_open", 0)) - 1
        master._dialog_open = max(0, n)
    except Exception:                              # noqa: BLE001
        pass


def float_dialog(win, master=None) -> None:
    """让对话框待在普通窗口层最上面，并且不跟着面板一起沉底。

    以前对话框是 transient(master)：成了面板的 owned window，面板每隔几秒
    被压回 Z 序最底，它就跟着一路往下沉，鼠标一点又弹一下，看着"自己在闪"。
    现在解除 owned 关系，单独放到普通层顶部；打开期间顺带暂停母面板的
    沉底轮询，关掉再恢复。
    """
    try:
        win.transient("")                 # 解除 owner，不再跟随面板下沉
    except Exception:                     # noqa: BLE001
        pass
    try:
        src = master if master is not None else win.master
        src._dialog_open = int(getattr(src, "_dialog_open", 0)) + 1
        state = {"done": False}

        def _on_destroy(_e=None):
            if state["done"]:
                return
            state["done"] = True
            _dialog_release(src)

        win.bind("<Destroy>", _on_destroy, add="+")
    except Exception:                     # noqa: BLE001
        pass

    def _raise_top():
        try:
            u = ctypes.windll.user32
            u.GetAncestor.restype = ctypes.c_void_p
            hwnd = int(win.winfo_id())
            root_h = int(u.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd)
            win.lift()
            # HWND_TOP：普通窗口层最上面，不抢 topmost，点别的程序就让它下去
            u.SetWindowPos(ctypes.c_void_p(root_h), ctypes.c_void_p(0),
                           0, 0, 0, 0, 0x0002 | 0x0001)
            win.focus_force()
        except Exception:                 # noqa: BLE001
            pass

    try:
        win.after(60, _raise_top)
    except Exception:                     # noqa: BLE001
        pass

    # 点对话框自身（表格、输入框、按钮）时，顺手把它提回普通层顶部：
    # 否则点一下反而沉到浏览器下面，看着就像"自己在往下掉"。
    def _on_press(_e=None):
        try:
            u = ctypes.windll.user32
            u.GetAncestor.restype = ctypes.c_void_p
            hwnd = int(win.winfo_id())
            root_h = int(u.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd)
            u.SetWindowPos(ctypes.c_void_p(root_h), ctypes.c_void_p(0),
                           0, 0, 0, 0, 0x0002 | 0x0001)   # HWND_TOP，不移动不改尺寸
        except Exception:                 # noqa: BLE001
            pass

    for ev in ("<Button-1>", "<FocusIn>"):
        try:
            win.bind(ev, _on_press, add="+")
        except Exception:                 # noqa: BLE001
            pass

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
AUTO_VALUE = "VStart-DesktopAssistant"

CATS = ["程序", "文件夹", "文档", "图片", "压缩包", "其他"]
DOC_EXT = {".doc", ".docx", ".pdf", ".txt", ".xls", ".xlsx", ".xlsm", ".ppt", ".pptx",
           ".wps", ".et", ".dps", ".md", ".rtf", ".csv"}
IMG_EXT = {".png", ".jpg", ".jpeg", ".bmp", ".gif", ".webp", ".ico", ".tif", ".tiff"}
ZIP_EXT = {".zip", ".rar", ".7z", ".tar", ".gz", ".xz", ".bz2", ".iso"}

KEY_COLOR = "#FF01FE"          # 透明色，圆角外的区域会被抠掉
HEADER_H = 40
FOOT_H = 0
MIN_W, MIN_H = 200, 160
GHOST_HALF = 44          # 拖动时跟随鼠标的图标框半径
LIB_DIR = CONFIG_DIR / "lib"    # 收进助手的文件实际存在这里（桌面因此不再显示）

SHELL_ITEMS = [
    ("此电脑", "::{20D04FE0-3AEA-1069-A2D8-08002B30309D}"),
    ("网络", "::{F02C1A0D-BE21-4350-88B0-7367FC96EF3C}"),
    ("回收站", "::{645FF040-5081-101B-9F08-00AA002F954E}"),
]

# 桌面上的「此电脑/网络/回收站」不是文件，靠注册表这一位决定画不画
SYS_HIDE_KEYS = (
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\HideDesktopIcons\NewStartPanel",
    r"Software\Microsoft\Windows\CurrentVersion\Explorer\HideDesktopIcons\ClassicStartMenu",
)


def _rm_path(p) -> None:
    try:
        p = Path(p)
        if p.is_dir():
            shutil.rmtree(str(p), ignore_errors=True)
        elif p.exists():
            p.unlink()
    except Exception:                             # noqa: BLE001
        pass


def _move_path(src, dst) -> None:
    """把 src 搬到 dst。桌面在 C 盘、收纳库在程序目录（F 盘），必然是跨盘。

    直接用 shutil.move 有个坑：跨盘时它内部是 copytree + 删源，
    中间只要有一个文件没权限就整体抛错，还会在目标留半份副本。
    这里改成先复制到临时名，全部成功再改名，失败就清掉临时目录，
    源文件始终不动 —— 宁可搬不动，也不能搬坏或搬丢。
    """
    src, dst = Path(src), Path(dst)
    try:
        os.rename(str(src), str(dst))             # 同盘：直接改名
        return
    except OSError:
        pass
    tmp = dst.parent / (".~mv_%s" % dst.name)
    _rm_path(tmp)
    try:
        if src.is_dir():
            shutil.copytree(str(src), str(tmp))
        else:
            shutil.copy2(str(src), str(tmp))
        os.replace(str(tmp), str(dst))
    except Exception:
        _rm_path(tmp)
        raise
    _rm_path(src)


def _clsid_name(guid: str) -> str:
    """资源管理器只认带花括号的 {CLSID} 形式，写成裸 GUID 它当没看见。"""
    s = guid.lstrip(":").strip()
    if not s.startswith("{"):
        s = "{" + s + "}"
    return s.upper()


def set_system_icon_hidden(guid: str, hidden: bool) -> bool:
    """把某个系统图标从桌面收走 / 放回桌面（只影响桌面显示，功能不受影响）。

    注意两个坑（都实测过）：
    1. 值名必须是带花括号的 {CLSID}，裸 GUID 资源管理器直接忽略；
    2. 不能靠"删值"来恢复显示 —— 机器级 HKLM 里可能已经写了 1，
       删掉用户级的值只会回落到 HKLM 的隐藏，所以恢复必须显式写 0。
    """
    import winreg
    clsid = _clsid_name(guid)
    ok = False
    for path in SYS_HIDE_KEYS:
        try:
            key = winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, path, 0,
                                     winreg.KEY_SET_VALUE | winreg.KEY_QUERY_VALUE)
        except OSError:
            continue
        try:
            winreg.SetValueEx(key, clsid, 0, winreg.REG_DWORD, 1 if hidden else 0)
            ok = True
        except OSError:
            pass
        finally:
            try:
                key.Close()
            except Exception:
                pass
    return ok


def refresh_system_icons() -> None:
    """让刚写的注册表立刻反映到桌面上（不用重启资源管理器）。"""
    try:
        shell32 = ctypes.windll.shell32
        pidl = ctypes.c_void_p()
        if shell32.SHGetFolderLocation(None, 0, None, 0, ctypes.byref(pidl)) == 0 and pidl:
            shell32.SHChangeNotify(0x0100, 0x0000, pidl, None)   # SHCNE_UPDATEDIR | SHCNF_IDLIST
        else:
            shell32.SHChangeNotify(0x0100, 0x0000, None, None)
        shell32.SHChangeNotify(0x08000000, 0x0000, None, None)   # SHCNE_ASSOCCHANGED
    except Exception:
        pass


def system_icon_hidden(guid: str) -> bool:
    import winreg
    clsid = _clsid_name(guid)
    for path in SYS_HIDE_KEYS:
        try:
            key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, path)
        except OSError:
            continue
        try:
            val, _ = winreg.QueryValueEx(key, clsid)
            if int(val) == 1:
                return True
            if int(val) == 0:
                return False
        except OSError:
            pass
        finally:
            try:
                key.Close()
            except Exception:
                pass
    # 用户级没有明确设置时，看机器级（精简系统常在这儿预置 1）
    for path in SYS_HIDE_KEYS:
        try:
            key = winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, path)
        except OSError:
            continue
        try:
            val, _ = winreg.QueryValueEx(key, clsid)
            return int(val) == 1
        except OSError:
            pass
        finally:
            try:
                key.Close()
            except Exception:
                pass
    return False


# ---------------- 系统图标 ----------------
class _BMIH(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32)]


class _BMI(ctypes.Structure):
    _fields_ = [("bmiHeader", _BMIH), ("bmiColors", ctypes.c_uint32 * 3)]


class _SHFILEINFO(ctypes.Structure):
    _fields_ = [("hIcon", ctypes.c_void_p), ("iIcon", ctypes.c_int),
                ("dwAttributes", ctypes.c_uint32),
                ("szDisplayName", ctypes.c_wchar * 260),
                ("szTypeName", ctypes.c_wchar * 80)]


_wshell = None


def shortcut_target(path: Path) -> Path | None:
    global _wshell
    try:
        if _wshell is None:
            import win32com.client
            _wshell = win32com.client.Dispatch("WScript.Shell")
        t = _wshell.CreateShortcut(str(path)).TargetPath
        return Path(t) if t and Path(t).exists() else None
    except Exception:
        return None


def _hicon_rgba(hicon, size: int):
    try:
        user32, gdi32 = ctypes.windll.user32, ctypes.windll.gdi32
        hdc = user32.GetDC(None)
        mdc = gdi32.CreateCompatibleDC(hdc)
        bi = _BMI()
        bi.bmiHeader.biSize = ctypes.sizeof(_BMIH)
        bi.bmiHeader.biWidth = size
        bi.bmiHeader.biHeight = -size
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        ppv = ctypes.c_void_p()
        hbmp = gdi32.CreateDIBSection(hdc, ctypes.byref(bi), 0,
                                      ctypes.byref(ppv), None, 0)
        old = gdi32.SelectObject(mdc, hbmp)
        user32.DrawIconEx(mdc, 0, 0, hicon, size, size, 0, None, 3)
        buf = ctypes.string_at(ppv, size * size * 4)
        gdi32.SelectObject(mdc, old)
        gdi32.DeleteObject(hbmp)
        gdi32.DeleteDC(mdc)
        user32.ReleaseDC(None, hdc)
        user32.DestroyIcon(hicon)
        return Image.frombuffer("RGBA", (size, size), buf, "raw", "BGRA", 0, 1)
    except Exception:
        return None


def _icon_raw(path: str, size: int, use_attr: bool = False):
    try:
        info = _SHFILEINFO()
        flags = 0x000000100
        flags |= 0x0 if size > 16 else 0x1
        attr = 0
        if use_attr:
            flags |= 0x000000010
            attr = 0x00000080
        shell32 = ctypes.windll.shell32
        shell32.SHGetFileInfoW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32,
                                           ctypes.POINTER(_SHFILEINFO),
                                           ctypes.c_uint32, ctypes.c_uint32]
        shell32.SHGetFileInfoW.restype = ctypes.c_size_t
        if not shell32.SHGetFileInfoW(path, attr, ctypes.byref(info),
                                      ctypes.sizeof(info), flags):
            return None
        if not info.hIcon:
            return None
        return _hicon_rgba(info.hIcon, size)
    except Exception:
        return None


SHELL_ICON_IDX = {"此电脑": 15, "网络": 17, "回收站": 31}
_SYS_ICON_CACHE: dict = {}


def system_icon(name: str, size: int = 32):
    """从 shell32.dll 取「此电脑/网络/回收站」的经典图标。"""
    if Image is None:
        return None
    key = (name, size)
    if key in _SYS_ICON_CACHE:
        return _SYS_ICON_CACHE[key]
    img = None
    idx = SHELL_ICON_IDX.get(name)
    if idx is not None:
        try:
            shell32 = ctypes.windll.shell32
            large = (ctypes.c_void_p * 1)()
            small = (ctypes.c_void_p * 1)()
            shell32.ExtractIconExW(r"C:\Windows\System32\shell32.dll", idx,
                                   large, small, 1)
            hicon = large[0] or small[0]
            if hicon:
                img = _hicon_rgba(hicon, size)
        except Exception:
            img = None
    _SYS_ICON_CACHE[key] = img
    if img is None:                       # 取失败不缓存，下次重试（打包版首次可能还没准备好）
        _SYS_ICON_CACHE.pop(key, None)
    return img


def _icon_from_exe(path: Path, size: int):
    """直接从 exe/dll 里抽第 0 号图标（不依赖 COM 和 shell 缓存）。"""
    try:
        shell32 = ctypes.windll.shell32
        large = (ctypes.c_void_p * 1)()
        small = (ctypes.c_void_p * 1)()
        n = shell32.ExtractIconExW(str(path), 0, large, small, 1)
        hicon = large[0] or small[0]
        if n and hicon:
            return _hicon_rgba(hicon, size)
    except Exception:
        pass
    return None


def _icon_from_ico(path: Path, size: int):
    try:
        return Image.open(str(path)).convert("RGBA").resize((size, size),
                                                            Image.LANCZOS)
    except Exception:
        return None


def shell_icon(path: Path, size: int):
    """返回 PIL RGBA 图标（失败 None）。多种方式依次兜底。"""
    if Image is None:
        return None
    target = path
    if path.suffix.lower() in (".lnk", ".url"):
        resolved = shortcut_target(path)
        if resolved is not None:
            target = resolved

    if path.suffix.lower() == ".ico":
        img = _icon_from_ico(path, size)
        if img is not None:
            return img

    # 1) shell 取目标文件的图标（最准，带正确的高分辨率图层）
    if target != path:
        img = _icon_raw(str(target), size)
        if img is not None:
            return img
    # 2) 直接抽 exe 里的图标资源
    for cand in (target, path):
        if cand.suffix.lower() in (".exe", ".dll"):
            img = _icon_from_exe(cand, size)
            if img is not None:
                return img
        if cand.suffix.lower() == ".ico":
            img = _icon_from_ico(cand, size)
            if img is not None:
                return img
    # 3) 让 shell 自己解析 .lnk（即使 COM 不可用也能出来的那种）
    img = _icon_raw(str(path), size)
    if img is not None:
        return img
    # 4) 按扩展名给通用图标
    return _icon_raw(str(path), size, True)


# ---------------- 开机启动 ----------------
def _run_entries() -> dict:
    import winreg
    out = {}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_READ) as k:
            i = 0
            while True:
                try:
                    name, val, _ = winreg.EnumValue(k, i)
                except OSError:
                    break
                out[name] = str(val)
                i += 1
    except OSError:
        pass
    return out


def autostart_cmd() -> list[str]:
    if getattr(sys, "frozen", False):
        return [sys.executable, "--plugin", "desktoplite"]
    main_py = Path(__file__).resolve().parent.parent / "vstart_clone.py"
    return [sys.executable, str(main_py), "--plugin", "desktoplite"]


def autostart_state() -> tuple[bool, str]:
    entry = _run_entries().get(AUTO_VALUE)
    return (True, entry) if entry else (False, "")


def set_autostart(on: bool) -> str | None:
    import winreg
    try:
        if on:
            cmd = " ".join('"%s"' % p if " " in p else p for p in autostart_cmd())
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                    winreg.KEY_SET_VALUE) as k:
                winreg.SetValueEx(k, AUTO_VALUE, 0, winreg.REG_SZ, cmd)
        else:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0,
                                winreg.KEY_SET_VALUE) as k:
                try:
                    winreg.DeleteValue(k, AUTO_VALUE)
                except FileNotFoundError:
                    pass
        return None
    except OSError as exc:
        return str(exc)


# ---------------- 配置 ----------------
def load_cfg() -> dict:
    try:
        data = json.loads(CFG_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def save_cfg(cfg: dict) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        CFG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    except Exception:
        pass


# ---------------- 桌面条目 ----------------
def desktop_dirs() -> list[Path]:
    out: list[Path] = []
    try:
        buf = ctypes.create_unicode_buffer(260)
        for csidl in (0x0010, 0x0019):
            if ctypes.windll.shell32.SHGetFolderPathW(None, csidl, None, 0, buf) == 0:
                p = Path(buf.value)
                if p.exists() and p not in out:
                    out.append(p)
    except Exception:
        pass
    if not out:
        cand = Path(os.path.expanduser("~")) / "Desktop"
        if cand.exists():
            out.append(cand)
    return out


def _desktop_listview() -> int:
    """找桌面图标层（SHELLDLL_DefView 里的 SysListView32）。"""
    u = ctypes.windll.user32
    u.FindWindowW.restype = ctypes.c_void_p
    u.FindWindowExW.restype = ctypes.c_void_p
    pm = u.FindWindowW("Progman", None)
    dv = 0
    if pm:
        dv = u.FindWindowExW(pm, None, "SHELLDLL_DefView", None)
    if not dv:
        hit: list = []
        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                         wintypes.LPARAM)

        def _cb(hwnd, _lp):
            child = u.FindWindowExW(hwnd, None, "SHELLDLL_DefView", None)
            if child:
                hit.append(child)
                return False
            return True

        u.EnumWindows(WNDENUMPROC(_cb), 0)
        dv = hit[0] if hit else 0
    if not dv:
        return 0
    lv = u.FindWindowExW(dv, None, "SysListView32", None)
    return int(lv or 0)


def desktop_icons_visible():
    """桌面上那层图标窗口现在是显示还是隐藏（找不到就返回 None）。"""
    try:
        lv = _desktop_listview()
        if not lv:
            return None
        return bool(ctypes.windll.user32.IsWindowVisible(lv))
    except Exception:
        return None


def set_desktop_icons(visible: bool) -> str | None:
    """显示/隐藏桌面图标层，成功返回 None。"""
    try:
        u = ctypes.windll.user32
        lv = _desktop_listview()
        if not lv:
            return "没找到桌面图标层（可能被其他美化/壁纸软件接管了）。"
        u.ShowWindow(lv, 5 if visible else 0)
        return None
    except Exception as exc:                      # noqa: BLE001
        return str(exc)


def toggle_desktop_icons() -> str | None:
    """一键收起/还原桌面图标，成功返回 None。"""
    vis = desktop_icons_visible()
    if vis is None:
        return "没找到桌面图标层（可能被其他美化/壁纸软件接管了）。"
    return set_desktop_icons(not vis)


def unique_path(folder: Path, stem: str, suffix: str = "") -> Path:
    p = folder / (stem + suffix)
    n = 2
    while p.exists():
        p = folder / ("%s (%d)%s" % (stem, n, suffix))
        n += 1
    return p


# ---------- 收进助手的项：给文件打「隐藏」标记，桌面就不再显示 ----------
FA_HIDDEN = 0x2


def has_hidden_attr(path: Path) -> bool:
    try:
        k32 = ctypes.windll.kernel32
        k32.GetFileAttributesW.restype = ctypes.c_uint32
        k32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        cur = int(k32.GetFileAttributesW(str(path)))
        return cur != 0xFFFFFFFF and bool(cur & FA_HIDDEN)
    except Exception:
        return False


def set_hidden_attr(path: Path, on: bool) -> bool:
    """只动「隐藏」这一位，别把只读、存档等其它属性擦掉。"""
    try:
        k32 = ctypes.windll.kernel32
        k32.GetFileAttributesW.restype = ctypes.c_uint32
        k32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        k32.SetFileAttributesW.restype = ctypes.c_int
        k32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        cur = int(k32.GetFileAttributesW(str(path)))
        if cur == 0xFFFFFFFF:
            return False
        new = (cur | FA_HIDDEN) if on else (cur & ~FA_HIDDEN)
        if new == cur:
            return True
        return bool(k32.SetFileAttributesW(str(path), new))
    except Exception:
        return False


def refresh_shell() -> None:
    """让桌面立刻重画，不等资源管理器自己刷。"""
    try:
        ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x1000, None, None)
    except Exception:
        pass


def auto_cat(path: Path) -> str:
    ext = path.suffix.lower()
    if ext in (".lnk", ".url", ".exe", ".bat", ".cmd", ".msi"):
        return "程序"
    if path.is_dir():
        return "文件夹"
    if ext in DOC_EXT:
        return "文档"
    if ext in IMG_EXT:
        return "图片"
    if ext in ZIP_EXT:
        return "压缩包"
    return "其他"


class Item:
    __slots__ = ("path", "name", "cat", "icon", "system", "base")

    def __init__(self, path: Path | None, name: str, cat: str,
                 system: str | None = None):
        self.path = path
        self.name = name
        self.cat = cat
        self.system = system
        self.base = name
        self.icon = None


# ---------------- 字体 ----------------
def _font(size: int, bold: bool = False):
    names = (r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc",
             r"C:\Windows\Fonts\msyh.ttf")
    for n in names:
        try:
            return ImageFont.truetype(n, size)
        except Exception:
            continue
    return ImageFont.load_default()


def _hex_rgba(c, a: int = 255):
    """把 "#RRGGBB" 变成 PIL 要的元组；颜色写坏了就退回白色。"""
    s = str(c or "").strip().lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    try:
        return (int(s[0:2], 16), int(s[2:4], 16), int(s[4:6], 16), a)
    except Exception:
        return (246, 249, 252, a)


def _parse_when(s: str):
    """解析提醒时间：支持 9:30 / 2026-12-15 09:30；只写时间且今天已过，就顺延到明天。"""
    s = str(s or "").strip().replace("/", "-")
    now = datetime.now()
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            pass
    for fmt in ("%H:%M", "%H点%M", "%H点"):
        try:
            dt = datetime.strptime(s, fmt).replace(year=now.year, month=now.month, day=now.day)
            if dt <= now:
                dt += timedelta(days=1)
            return dt
        except Exception:
            pass
    m = re.match(r"^(\d{1,2})[:：](\d{1,2})$", s)
    if m:
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                         second=0, microsecond=0)
        if dt <= now:
            dt += timedelta(days=1)
        return dt
    return None


def _fit_text(d, text: str, font, max_w: int) -> str:
    text = str(text or "")
    if not text:
        return ""
    try:
        if d.textlength(text, font=font) <= max_w:
            return text
        for n in range(len(text) - 1, 0, -1):
            s = text[:n] + "…"
            if d.textlength(s, font=font) <= max_w:
                return s
    except Exception:
        pass
    return text[:1] + "…"


class _MSLL(ctypes.Structure):
    _fields_ = [("pt", ctypes.wintypes.POINT),
                ("mouseData", ctypes.c_ulong),
                ("flags", ctypes.c_ulong),
                ("time", ctypes.c_ulong),
                ("dwExtraInfo", ctypes.c_void_p)]


class _GUID(ctypes.Structure):
    _fields_ = [("d1", ctypes.c_ulong), ("d2", ctypes.c_ushort),
                ("d3", ctypes.c_ushort), ("d4", ctypes.c_ubyte * 8)]


class _CMINVOKECOMMANDINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("fMask", ctypes.c_ulong),
                ("hwnd", ctypes.c_void_p), ("lpVerb", ctypes.c_void_p),
                ("lpParameters", ctypes.c_void_p),
                ("lpDirectory", ctypes.c_void_p), ("nShow", ctypes.c_int),
                ("dwHotKey", ctypes.c_ulong), ("hIcon", ctypes.c_void_p)]


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", ctypes.c_ulong),
                ("lpfnWndProc", ctypes.c_void_p),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", ctypes.c_void_p), ("hIcon", ctypes.c_void_p),
                ("hCursor", ctypes.c_void_p),
                ("hbrBackground", ctypes.c_void_p),
                ("lpszMenuName", ctypes.c_wchar_p),
                ("lpszClassName", ctypes.c_wchar_p)]


_LRESULT = ctypes.c_ssize_t
_WNDPROC = ctypes.WINFUNCTYPE(_LRESULT, ctypes.c_void_p, ctypes.c_ulong,
                              ctypes.c_size_t, ctypes.c_ssize_t)


def _guid_from(text: str) -> _GUID:
    g = _GUID()
    ctypes.windll.ole32.CLSIDFromString(ctypes.c_wchar_p(text),
                                        ctypes.byref(g))
    return g


_IID_SHELLFOLDER = _guid_from("{000214E6-0000-0000-C000-000000000046}")
_IID_CTXMENU = _guid_from("{000214E4-0000-0000-C000-000000000046}")
_IID_CTXMENU2 = _guid_from("{000214F3-0000-0000-C000-000000000046}")


def _vt(ptr, idx, restype, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *args)(vtbl[idx])


class _CtxHost:
    """原生右键菜单的宿主窗口：把菜单消息转给 IContextMenu2，子菜单才正常。"""

    wndproc = None
    wc = None
    pcm2 = None

    @classmethod
    def _proc(cls, hwnd, msg, wparam, lparam):
        if msg in (0x0117, 0x002B, 0x002C) and cls.pcm2:
            try:
                _vt(cls.pcm2, 6, ctypes.c_long, ctypes.c_ulong,
                    ctypes.c_size_t, ctypes.c_ssize_t)(
                        cls.pcm2, msg, wparam, lparam)
                return 0
            except Exception:
                pass
        try:
            u = ctypes.windll.user32
            u.DefWindowProcW.restype = _LRESULT
            u.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_ulong,
                                         ctypes.c_size_t, ctypes.c_ssize_t]
            return u.DefWindowProcW(hwnd, msg, wparam, lparam)
        except Exception:
            return 0

    @classmethod
    def ensure(cls):
        if cls.wc is not None:
            return
        cls.wndproc = _WNDPROC(cls._proc)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = ctypes.cast(cls.wndproc, ctypes.c_void_p)
        wc.hInstance = ctypes.windll.kernel32.GetModuleHandleW(None)
        wc.lpszClassName = "VStartCtxHost"
        cls.wc = wc
        ctypes.windll.user32.RegisterClassW(ctypes.byref(wc))


def show_shell_menu(target, x: int, y: int) -> None:
    """在 (x, y) 弹出资源管理器那一套原生右键菜单。"""
    u = ctypes.windll.user32
    shell = ctypes.windll.shell32
    ole = ctypes.windll.ole32
    k32 = ctypes.windll.kernel32
    _CtxHost.ensure()
    ole.OleInitialize(None)
    hwnd = u.CreateWindowExW(0, "VStartCtxHost", "ctxhost", 0x80000000,
                             x, y, 1, 1, None, None,
                             k32.GetModuleHandleW(None), None)
    if not hwnd:
        return
    u.ShowWindow(hwnd, 5)
    fg = u.GetForegroundWindow()
    tid_fg = u.GetWindowThreadProcessId(fg, None) if fg else 0
    tid_me = k32.GetCurrentThreadId()
    attached = False
    try:
        if tid_fg and tid_fg != tid_me:
            attached = bool(u.AttachThreadInput(tid_me, tid_fg, True))
        u.SetForegroundWindow(hwnd)
    except Exception:
        pass
    if attached:
        try:
            u.AttachThreadInput(tid_me, tid_fg, False)
        except Exception:
            pass

    pidl = ctypes.c_void_p()
    hr = shell.SHParseDisplayName(ctypes.c_wchar_p(str(target)), None,
                                  ctypes.byref(pidl), 0, None)
    if hr != 0:
        u.DestroyWindow(hwnd)
        return
    psf = ctypes.c_void_p()
    child = ctypes.c_void_p()
    shell.SHBindToParent(pidl, ctypes.byref(_IID_SHELLFOLDER),
                         ctypes.byref(psf), ctypes.byref(child))
    pcm = ctypes.c_void_p()
    reserved = ctypes.c_ulong(0)
    if psf:
        _vt(psf, 10, ctypes.c_long, ctypes.c_void_p, ctypes.c_ulong,
            ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_void_p))(
                psf, hwnd, 1, ctypes.byref(child), ctypes.byref(_IID_CTXMENU),
                ctypes.byref(reserved), ctypes.byref(pcm))
    if not pcm:
        u.DestroyWindow(hwnd)
        return
    pcm2 = ctypes.c_void_p()
    try:
        _vt(pcm, 0, ctypes.c_long, ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p))(pcm,
                                             ctypes.byref(_IID_CTXMENU2),
                                             ctypes.byref(pcm2))
    except Exception:
        pcm2 = ctypes.c_void_p()
    _CtxHost.pcm2 = pcm2 if pcm2.value else None

    hmenu = u.CreatePopupMenu()
    _vt(pcm, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)(pcm, hmenu, 0, 1,
                                                        0x7FFF, 0)
    cmd = u.TrackPopupMenuEx(hmenu, 0x0100 | 0x0002, x, y, hwnd, None)
    if cmd:
        info = _CMINVOKECOMMANDINFO()
        info.cbSize = ctypes.sizeof(_CMINVOKECOMMANDINFO)
        info.hwnd = hwnd
        info.lpVerb = ctypes.c_void_p(cmd - 1)
        info.nShow = 1
        _vt(pcm, 4, ctypes.c_long,
            ctypes.POINTER(_CMINVOKECOMMANDINFO))(pcm, ctypes.byref(info))
    u.DestroyMenu(hmenu)
    _CtxHost.pcm2 = None
    for ptr in (pcm2, pcm, psf):
        if ptr and ptr.value:
            try:
                _vt(ptr, 2, ctypes.c_long)(ptr)
            except Exception:
                pass
    try:
        ole.CoTaskMemFree(pidl)
    except Exception:
        pass
    u.DestroyWindow(hwnd)


class _PopMenu:
    """自绘右键菜单：Toplevel + Label，点外面任意位置立刻收起。"""

    BG = "#22262C"
    HL = "#3B424B"
    FG = "#E9EDF2"
    DIS = "#7C848E"

    def __init__(self, panel):
        self.panel = panel
        self.items = []
        self.win = None

    # --- 与 tk.Menu 同名接口 ---
    def add_command(self, label, command=None, state="normal"):
        self.items.append({"t": "cmd", "label": label, "cmd": command,
                           "on": state != "disabled"})

    def add_checkbutton(self, label, command=None, state="normal"):
        self.add_command(label, command, state)

    def add_separator(self):
        self.items.append({"t": "sep"})

    def add_cascade(self, label, menu, state="normal"):
        self.items.append({"t": "sub", "label": label, "menu": menu,
                           "on": state != "disabled"})

    # --- 显示/销毁 ---
    def show(self, x, y):
        self.win = tk.Toplevel(self.panel.root)
        self.win.overrideredirect(True)
        try:
            self.win.attributes("-topmost", True)
        except Exception:
            pass
        self.win.configure(bg="#3A414B")
        try:
            self.win.attributes("-alpha", 1.0)
        except Exception:
            pass
        body = tk.Frame(self.win, bg=self.BG, bd=0, highlightthickness=0)
        body.pack(padx=1, pady=1, fill="both", expand=True)
        font = ("Microsoft YaHei UI", 9)
        for it in self.items:
            if it["t"] == "sep":
                tk.Frame(body, bg="#3A414B", height=1).pack(fill="x", pady=4)
                continue
            text = it["label"] + ("   ▸" if it["t"] == "sub" else "")
            lb = tk.Label(body, text=text, anchor="w", justify="left", bg=self.BG,
                          fg=(self.FG if it["on"] else self.DIS), font=font,
                          padx=18, pady=4)
            lb.pack(fill="x")
            lb.bind("<Enter>", lambda e, w=lb: w.configure(bg=self.HL))
            lb.bind("<Leave>", lambda e, w=lb: w.configure(bg=self.BG))
            if it["t"] == "cmd":
                lb.bind("<Button-1>", lambda e, c=it["cmd"]: self.panel._menu_run(c))
            else:
                lb.bind("<Button-1>", lambda e, i=it, w=lb: self.panel._menu_sub(i, w))
        self.win.update_idletasks()
        w = self.win.winfo_reqwidth()
        h = self.win.winfo_reqheight()
        sw = self.win.winfo_screenwidth()
        sh = self.win.winfo_screenheight()
        x = max(0, min(x, sw - w - 4))
        y = max(0, min(y, sh - h - 4))
        self.win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.win.update_idletasks()
        # Tk 的 -topmost 在 overrideredirect 窗口上不生效，这里直接压 Win32
        try:
            u = ctypes.windll.user32
            hwnd = u.GetAncestor(self.win.winfo_id(), 2) or self.win.winfo_id()
            ex = u.GetWindowLongW(hwnd, -20) | 0x00000008 | 0x00000080  # TOPMOST|TOOLWINDOW
            u.SetWindowLongW(hwnd, -20, ex)
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass
        self.panel._menus.append(self)
        self.win.after(10, self._to_top)
        self.win.after(60, self._to_top)
        return self

    def _to_top(self):
        if self.win is None:
            return
        try:
            u = ctypes.windll.user32
            self.win.update_idletasks()
            hwnd = u.GetAncestor(self.win.winfo_id(), 2) or self.win.winfo_id()
            ex = u.GetWindowLongW(hwnd, -20) | 0x00000008 | 0x00000080
            u.SetWindowLongW(hwnd, -20, ex)
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass
        return self

    def destroy(self):
        if self in self.panel._menus:
            self.panel._menus.remove(self)
        if self.win is not None:
            try:
                self.win.destroy()
            except Exception:
                pass
            self.win = None


class TodoWindow(tk.Toplevel):
    """事项清单（照原版样式）：圆点勾选、底部「添加待办事项」。"""

    HEAD = 44            # 标题栏高
    ROW = 34             # 每行高
    FOOT = 38            # 底部栏高
    RADIUS = 12
    MIN_W, MIN_H = 220, 120

    def __init__(self, panel, name: str) -> None:
        super().__init__()
        self.panel = panel
        self.name = name
        self.title("事项清单")
        self.overrideredirect(True)
        try:
            # 不强制置顶：跟着桌面助手的"总在最前"设置走，不然会一直压着别的软件
            self.attributes("-topmost", bool(panel.cfg.get("always_on_top", False)))
        except Exception:
            pass
        try:
            self.configure(bg=KEY_COLOR)
            self.attributes("-transparentcolor", KEY_COLOR)
        except Exception:
            pass
        px = panel.root.winfo_rootx() + 60
        py = panel.root.winfo_rooty() + 40
        # 面板要是贴在屏幕右上角，清单别开出一半到屏幕外面去
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        px = max(0, min(px, max(0, sw - 300 - 8)))
        py = max(0, min(py, max(0, sh - 396 - 8)))
        self.geometry("300x396+%d+%d" % (px, py))
        self.canvas = tk.Canvas(self, bg=KEY_COLOR, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self._img_item = self.canvas.create_image(0, 0, anchor="nw")
        self._photo = None
        self._base = None
        self._base_key = None
        self.hits: list = []
        self.scroll = 0
        self.collapsed = False
        self._expanded = 396
        self._drag = None
        self._resize = None
        self._moved = False
        self._pending = None
        self._pending_row = None
        self._ent = None
        self._ent_win = None
        self._sort = 0                # 0 未完成在前 / 1 已完成在前 / 2 原始顺序
        self._show_done = True
        c = self.canvas
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_motion)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<MouseWheel>", self._on_wheel)
        c.bind("<Button-3>", self._on_right)
        self.after(80, self.refresh_bg)

    # ---------- 数据 ----------
    @staticmethod
    def _norm(t) -> dict:
        """老数据是 [文字, 是否完成]，新的带优先级/颜色/字号/提醒；统一成 dict。"""
        if isinstance(t, dict):
            t.setdefault("t", "")
            t.setdefault("d", False)
            return t
        if isinstance(t, (list, tuple)):
            return {"t": str(t[0]) if t else "",
                    "d": bool(t[1]) if len(t) > 1 else False}
        return {"t": str(t), "d": False}

    def _tasks(self) -> list:
        lst = self.panel.todos.setdefault(self.name, [])
        for i, x in enumerate(list(lst)):
            lst[i] = self._norm(x)      # 老格式顺手升级，dict 里缺字段也补齐
        return lst

    def _visible(self) -> list:
        tasks = self._tasks()
        idx = list(range(len(tasks)))
        if not self._show_done:
            idx = [i for i in idx if not tasks[i].get("d")]
        if self._sort == 2:
            return idx
        if self._sort == 0:
            idx.sort(key=lambda i: (1 if tasks[i].get("d") else 0,
                                    -int(tasks[i].get("p") or 0), i))
        else:
            idx.sort(key=lambda i: (0 if tasks[i].get("d") else 1,
                                    -int(tasks[i].get("p") or 0), i))
        return idx

    def _save(self) -> None:
        self.panel._save_todos()

    # ---------- 几何 ----------
    def _size(self) -> tuple[int, int]:
        return self.winfo_width(), self.winfo_height()

    def toggle_collapse(self) -> None:
        w, h = self._size()
        if not self.collapsed:
            self._expanded = h
            self.collapsed = True
            self.geometry("%dx%d" % (w, self.HEAD))
        else:
            self.collapsed = False
            self.geometry("%dx%d" % (w, self._expanded))
        self.after(60, self.refresh_bg)

    def move_to(self, x: int, y: int) -> None:
        self.geometry("+%d+%d" % (x, y))

    def set_always_on_top(self, on: bool) -> None:
        try:
            self.attributes("-topmost", bool(on))
        except Exception:
            pass

    # ---------- 提醒（由桌面助手主循环统一检查，窗口关掉也会提醒） ----------

    # ---------- 绘制 ----------
    def refresh_bg(self) -> None:
        w, h = self._size()
        if w < 20 or h < 20:
            return
        x, y = self.winfo_rootx(), self.winfo_rooty()
        shot = None
        alpha = None
        try:
            alpha = float(self.attributes("-alpha"))
        except Exception:
            alpha = None
        try:
            if alpha is not None:
                self.attributes("-alpha", 0.0)
            else:
                self.withdraw()
            self.update()
            time.sleep(0.02)
            try:
                shot = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
            except TypeError:
                shot = ImageGrab.grab(bbox=(x, y, x + w, y + h))
        except Exception:
            shot = None
        finally:
            try:
                if alpha is not None:
                    self.attributes("-alpha", 0.96)
                else:
                    self.deiconify()
                self.update()
            except Exception:
                pass
        if shot is None:
            shot = Image.new("RGB", (w, h), "#20252E")
        shot = shot.convert("RGB").resize((w, h))
        if Image is not None:
            # 和桌面助手面板用同一套底板参数，两个窗口看起来才是一家的
            try:
                mode = str(self.panel.cfg.get("bg", "glass") or "glass")
            except Exception:
                mode = "glass"
            if mode == "clear":
                # 助手面板里放的是图标，直透没关系；清单里是密排文字，纯透会看不清，
                # 所以轻微磨砂 + 压暗一层，既跟着桌面走，字又能看清
                shot = shot.filter(ImageFilter.GaussianBlur(8))
                shot = Image.blend(shot, Image.new("RGB", (w, h), "#0A0E14"), 0.62)
                rgba = shot.convert("RGBA")
                mask = Image.new("L", (w, h), 0)
                ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1],
                                                      radius=self.RADIUS, fill=255)
                rgba.putalpha(mask)
                self._base = rgba
                self._base_key = (w, h)
                self.draw()
                return
            shot = shot.filter(ImageFilter.GaussianBlur(24))
            shot = Image.blend(shot, Image.new("RGB", (w, h), "#0E1622"), 0.72)
        rgba = shot.convert("RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1],
                                              radius=self.RADIUS, fill=255)
        rgba.putalpha(mask)
        if Image is not None:
            hl = Image.new("RGBA", (w, h), (0, 0, 0, 0))
            dh = ImageDraw.Draw(hl)
            for i in range(60):
                dh.line([(0, i), (w, i)], fill=(255, 255, 255, int(24 * (1 - i / 60))))
            hl.putalpha(ImageChops.multiply(hl.getchannel("A"), mask))
            rgba = Image.alpha_composite(rgba, hl)
        self._base = rgba
        self._base_key = (w, h)
        self.draw()

    def draw(self) -> None:
        w, h = self._size()
        if self._base is None or self._base_key != (w, h):
            self.refresh_bg()
            return
        img = Image.new("RGB", (w, h), KEY_COLOR)
        img.paste(self._base, (0, 0), self._base)
        d = ImageDraw.Draw(img, "RGBA")
        self.hits = []
        d.rounded_rectangle([0, 0, w - 1, h - 1], radius=self.RADIUS,
                            outline=(255, 255, 255, 26), width=1)

        tasks = self._tasks()
        undone = sum(1 for t in tasks if not t.get("d"))
        d.text((14, 14), "事项清单 - 未完成 (%d)" % undone,
               font=_font(13, True), fill=(255, 255, 255, 240))
        self.hits.append((4, 0, max(40, w - 118), self.HEAD - 4, "drag", None))

        bw = 26
        bx = w - 8 - bw
        for key in ("fold", "menu", "add", "sort"):
            self._glyph(d, key, bx + 5, 14, 16)
            self.hits.append((bx, 4, bx + bw, self.HEAD - 6, "btn", key))
            bx -= bw

        if self.collapsed:
            self._present(img)
            return

        foot_y = h - self.FOOT
        d.line([(10, foot_y), (w - 10, foot_y)], fill=(255, 255, 255, 26), width=1)
        # 左下：⊕ 添加待办事项
        d.ellipse([14, foot_y + 11, 30, foot_y + 27], outline=(206, 215, 228, 225), width=1)
        d.line([22, foot_y + 14, 22, foot_y + 24], fill=(206, 215, 228, 225), width=1)
        d.line([17, foot_y + 19, 27, foot_y + 19], fill=(206, 215, 228, 225), width=1)
        self._text(d, (36, foot_y + 12), "添加待办事项", _font(12), (206, 215, 228, 235))
        self.hits.append((8, foot_y + 6, min(w - 90, 150), foot_y + 32, "btn", "addtext"))

        rx = w - 12 - 20
        for key in ("done", "clear"):
            self._glyph(d, key, rx + 2, foot_y + 13, 16)
            self.hits.append((rx - 4, foot_y + 6, rx + 22, foot_y + 32, "btn", key))
            rx -= 28

        top = self.HEAD
        bottom = foot_y
        vis = self._visible()

        # 每行高度跟着字号走，字号大了行才不挤
        rows = []
        total = 0
        for i in vis:
            size = int(tasks[i].get("s") or 12)
            rh = max(30, size + 18)
            rows.append((i, rh))
            total += rh
        span = max(0, total - (bottom - top))
        self.scroll = max(0, min(self.scroll, span))

        y = top - self.scroll
        for i, rh in rows:
            if y + rh < top or y > bottom:
                y += rh
                continue
            self._draw_row(d, tasks[i], y, rh, w)
            self.hits.append((6, max(y, top), w - 10, min(y + rh - 2, bottom), "row", i))
            y += rh

        if not vis:
            tip = "还没有待办，点下面「添加待办事项」"
            self._text(d, (40, top + 18), tip, _font(11), (188, 197, 210, 200))

        self._present(img)

    # 优先级：2 高 / 1 中 / 0 无
    PRI_COLOR = {2: (233, 86, 86), 1: (240, 168, 64), 0: (150, 160, 175)}

    def _draw_row(self, d, t: dict, y: int, rh: int, w: int) -> None:
        cy = y + rh // 2
        done = bool(t.get("d"))
        pri = int(t.get("p") or 0)
        size = int(t.get("s") or 12)
        if done:
            d.ellipse([16, cy - 6, 28, cy + 6], fill=(118, 196, 148, 235))
            d.line([19, cy, 22, cy + 3], fill=(18, 28, 22, 255), width=2)
            d.line([22, cy + 3, 26, cy - 3], fill=(18, 28, 22, 255), width=2)
        else:
            d.ellipse([16, cy - 6, 28, cy + 6], outline=(226, 232, 240, 235), width=2)
        if pri:
            d.rounded_rectangle([7, y + 5, 10, y + rh - 5], radius=2,
                                fill=self.PRI_COLOR.get(pri, (150, 160, 175)) + (235,))

        # 提醒时间贴在右边，文字给个右边界别压上去
        right_pad = 12
        rt = self._remind_text(t)
        if rt:
            font_s = _font(9)
            bb = d.textbbox((0, 0), rt, font=font_s)
            tw = bb[2] - bb[0]
            self._text(d, (w - 12 - tw, cy - (bb[3] - bb[1]) // 2 - bb[1]),
                       rt, font_s, (255, 213, 128, 230))
            right_pad = 12 + tw + 10

        col = t.get("c")
        if done:
            col = (168, 176, 188, 225) if not col else col
        elif not col:
            col = (246, 249, 252, 240)
        elif isinstance(col, str):
            col = _hex_rgba(col, 240)
        font = _font(size, bool(pri == 2 and not done))
        avail = max(40, w - 40 - right_pad)
        label = _fit_text(d, t.get("t", ""), font, avail)
        bb = d.textbbox((0, 0), label, font=font)
        th = bb[3] - bb[1]
        tx = 40
        self._text(d, (tx, cy - th // 2 - bb[1]), label, font, col)
        if done:
            tw = bb[2] - bb[0]
            d.line([tx, cy + 1, tx + tw, cy + 1], fill=(150, 158, 170, 200), width=1)

    def _present(self, img) -> None:
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.itemconfigure(self._img_item, image=self._photo)

    def _text(self, d, xy, text, font, fill) -> None:
        x, y = xy
        dark = fill[0] < 128
        shade = (255, 255, 255, 150) if dark else (0, 0, 0, 210)
        d.text((x, y + 1), text, font=font, fill=shade)
        d.text((x, y), text, font=font, fill=fill)

    def _glyph(self, d, key, x, y, s) -> None:
        c = (226, 232, 240, 232)
        if key == "sort":
            d.line([x + 4, y + 3, x + 4, y + s - 3], fill=c, width=2)
            d.polygon([(x + 4, y + 2), (x, y + 6), (x + 8, y + 6)], fill=c)
            d.line([x + s - 4, y + 3, x + s - 4, y + s - 3], fill=c, width=2)
            d.polygon([(x + s - 4, y + s - 2), (x + s - 8, y + s - 6), (x + s, y + s - 6)],
                      fill=c)
        elif key == "add":
            d.line([x + s // 2, y + 3, x + s // 2, y + s - 3], fill=c, width=2)
            d.line([x + 3, y + s // 2, x + s - 3, y + s // 2], fill=c, width=2)
        elif key == "menu":
            for i in range(3):
                yy = y + 4 + i * 5
                d.line([x + 2, yy, x + s - 2, yy], fill=c, width=2)
        elif key == "fold":
            if self.collapsed:
                d.line([x + 3, y + s - 6, x + s // 2, y + 4], fill=c, width=2)
                d.line([x + s // 2, y + 4, x + s - 3, y + s - 6], fill=c, width=2)
            else:
                d.line([x + 3, y + 6, x + s // 2, y + s - 4], fill=c, width=2)
                d.line([x + s // 2, y + s - 4, x + s - 3, y + 6], fill=c, width=2)
        elif key == "done":
            # 眼睛：看/不看已完成
            d.arc([x + 1, y + 5, x + s - 1, y + s - 1], 200, 340, fill=c, width=2)
            d.arc([x + 1, y + 3, x + s - 1, y + s - 5], 20, 160, fill=c, width=2)
            d.ellipse([x + s // 2 - 2, y + s // 2 - 2, x + s // 2 + 2, y + s // 2 + 2],
                      fill=c)
            if not self._show_done:
                d.line([x + 2, y + s - 2, x + s - 2, y + 2], fill=c, width=2)
        elif key == "clear":
            # 垃圾桶：清空已完成
            d.line([x + 2, y + 4, x + s - 2, y + 4], fill=c, width=2)
            d.line([x + s // 2 - 2, y + 2, x + s // 2 + 2, y + 2], fill=c, width=2)
            d.rounded_rectangle([x + 4, y + 5, x + s - 4, y + s - 1], radius=2,
                                outline=c, width=1)

    # ---------- 交互 ----------
    def _hit(self, x: int, y: int):
        for (x0, y0, x1, y1, kind, obj) in self.hits:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return kind, obj
        return None, None

    def _on_press(self, event) -> None:
        self._moved = False
        self._press = (event.x, event.y)
        w, h = self._size()
        if event.x >= w - 16 and event.y >= h - 16 and not self.collapsed:
            self._resize = (event.x_root, event.y_root, w, h)
            return
        kind, obj = self._hit(event.x, event.y)
        self._pending_row = None
        if kind == "btn":
            self._pending = obj
            return
        self._pending = None
        if kind == "row":
            self._pending_row = obj
        self._drag = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())
        self._press_root = (event.x_root, event.y_root)
        self._last_move = 0.0

    def _on_motion(self, event) -> None:
        if self._drag:
            # 先要真拖出去 3 像素才算拖动，否则一律当点击（否则手一抖勾选就没了）
            if not self._moved:
                px, py = getattr(self, "_press_root", (event.x_root, event.y_root))
                if abs(event.x_root - px) <= 3 and abs(event.y_root - py) <= 3:
                    return
                self._moved = True
                self._pending_row = None
            # 拖动时窗口整块平移，不重画内容；限制一下频率，别让 Tk 被事件淹了
            now = time.time()
            if now - getattr(self, "_last_move", 0.0) < 0.012:
                return
            self._last_move = now
            self.geometry("+%d+%d" % (event.x_root - self._drag[0],
                                      event.y_root - self._drag[1]))
            return
        if self._resize:
            x0, y0, w0, h0 = self._resize
            w = max(self.MIN_W, w0 + event.x_root - x0)
            h = max(self.MIN_H, h0 + event.y_root - y0)
            self.geometry("%dx%d" % (w, h))
            self._moved = True
            return
        if abs(event.x - self._press[0]) > 3 or abs(event.y - self._press[1]) > 3:
            self._moved = True

    def _on_release(self, event) -> None:
        was_drag, self._drag = bool(self._drag), None
        was_resize, self._resize = bool(self._resize), None
        moved, self._moved = self._moved, False
        if was_resize:
            # 松手后稍微等一下再重新抓底板，避免"啪"一下闪
            self.after(120, self.refresh_bg)
            return
        if was_drag:
            if moved:
                self.after(120, self.refresh_bg)
                return
            # 只抖了一两像素：这就是一次点击，不是拖动，别把勾选吃掉
            row = self._pending_row
            self._pending_row = None
            if row is not None and self._hit(event.x, event.y)[0] == "row":
                self.toggle(row)
            return
        if self._pending is not None:
            btn, self._pending = self._pending, None
            if self._hit(event.x, event.y)[1] == btn:
                self.on_button(btn)
            return
        row = self._pending_row
        self._pending_row = None
        if row is not None and self._hit(event.x, event.y)[0] == "row":
            self.toggle(row)

    def _on_right(self, event) -> None:
        """右键：点在条目上就弹这一条自己的菜单，点空白弹清单菜单。"""
        kind, obj = self._hit(event.x, event.y)
        if kind == "row" and obj is not None:
            self.row_menu(event.x_root, event.y_root, obj)
        else:
            self.menu(event.x_root, event.y_root)

    def _on_wheel(self, event) -> None:
        if self.collapsed:
            return
        w, h = self._size()
        tasks = self._tasks()
        total = sum(max(30, int(tasks[i].get("s") or 12) + 18)
                    for i in self._visible())
        span = max(0, total - (h - self.HEAD - self.FOOT))
        self.scroll = max(0, min(span, self.scroll - int(event.delta / 120) * 34))
        self.draw()

    def on_button(self, btn: str) -> None:
        if btn == "sort":
            self._sort = (self._sort + 1) % 3
            self.draw()
        elif btn == "add":
            self.start_add()
        elif btn in ("addtext",):
            self.start_add()
        elif btn == "menu":
            self.menu(self.winfo_rootx() + self.winfo_width() - 150,
                      self.winfo_rooty() + self.HEAD)
        elif btn == "fold":
            self.toggle_collapse()
        elif btn == "done":
            self._show_done = not self._show_done
            self.scroll = 0
            self.draw()
        elif btn == "clear":
            self.clear_done()

    # ---------- 输入 ----------
    def start_add(self) -> None:
        if self._ent is not None or self.collapsed:
            return
        w, h = self._size()
        y = self.HEAD + len(self._visible()) * self.ROW - self.scroll + 4
        y = max(self.HEAD + 4, min(y, h - self.FOOT - 28))
        self._ent = tk.Entry(self.canvas, bg="#39404C", fg="#FFFFFF",
                             insertbackground="#FFFFFF", relief="flat",
                             font=("Microsoft YaHei UI", 11))
        self._ent_win = self.canvas.create_window(40, y, anchor="nw", window=self._ent,
                                                 width=max(60, w - 56), height=24)
        self._ent.focus_set()
        self._ent.bind("<Return>", self._commit_add)
        self._ent.bind("<Escape>", lambda _e: self.cancel_add())

    def _commit_add(self, _e=None) -> None:
        if self._ent is None:
            return
        text = self._ent.get().strip()
        self.cancel_add()
        if not text:
            return
        self._tasks().append({"t": text, "d": False})
        self._save()
        self.scroll = 10 ** 6
        self.draw()

    def cancel_add(self) -> None:
        if self._ent_win is not None:
            try:
                self.canvas.delete(self._ent_win)
            except Exception:
                pass
        if self._ent is not None:
            try:
                self._ent.destroy()
            except Exception:
                pass
        self._ent = None
        self._ent_win = None

    # ---------- 条目操作 ----------
    def toggle(self, i: int) -> None:
        tasks = self._tasks()
        if 0 <= i < len(tasks):
            tasks[i]["d"] = not bool(tasks[i].get("d"))
            self._save()
            self.draw()

    def remove_task(self, i: int) -> None:
        tasks = self._tasks()
        if 0 <= i < len(tasks):
            del tasks[i]
            self._save()
            self.draw()

    def edit_text(self, i: int) -> None:
        tasks = self._tasks()
        if not (0 <= i < len(tasks)):
            return
        new = simpledialog.askstring("修改待办", "内容：", initialvalue=tasks[i].get("t", ""),
                                     parent=self)
        if new is None:
            return
        tasks[i]["t"] = new.strip()
        self._save()
        self.draw()

    def set_pri(self, i: int, level: int) -> None:
        tasks = self._tasks()
        if 0 <= i < len(tasks):
            tasks[i]["p"] = int(level)
            self._save()
            self.draw()

    def set_color(self, i: int, color) -> None:
        tasks = self._tasks()
        if 0 <= i < len(tasks):
            if color:
                tasks[i]["c"] = color
            else:
                tasks[i].pop("c", None)
            self._save()
            self.draw()

    def pick_color(self, i: int) -> None:
        tasks = self._tasks()
        cur = tasks[i].get("c") or "#FFFFFF" if 0 <= i < len(tasks) else "#FFFFFF"
        rgb, _hx = colorchooser.askcolor(color=cur, parent=self, title="文字颜色")
        if rgb:
            self.set_color(i, "#%02X%02X%02X" % tuple(int(v) for v in rgb))

    def set_size(self, i: int, size: int) -> None:
        tasks = self._tasks()
        if 0 <= i < len(tasks):
            tasks[i]["s"] = int(size)
            self._save()
            self.draw()

    def set_remind(self, i: int) -> None:
        tasks = self._tasks()
        if not (0 <= i < len(tasks)):
            return
        cur = tasks[i].get("r") or ""
        s = simpledialog.askstring(
            "提醒时间",
            "输入 9:30（今天，过了就明天）或 2026-12-15 09:30；留空清除提醒：",
            initialvalue=cur, parent=self)
        if s is None:
            return
        s = s.strip()
        if not s:
            self.clear_remind(i)
            return
        when = _parse_when(s)
        if when is None:
            messagebox.showwarning("提醒时间", "看不懂这个时间，试试 9:30 或 2026-12-15 09:30",
                                   parent=self)
            return
        tasks[i]["r"] = when.strftime("%Y-%m-%d %H:%M")
        tasks[i].pop("rf", None)
        self._save()
        self.draw()

    def clear_remind(self, i: int) -> None:
        tasks = self._tasks()
        if 0 <= i < len(tasks):
            tasks[i].pop("r", None)
            tasks[i].pop("rf", None)
            self._save()
            self.draw()

    def _remind_text(self, t: dict) -> str:
        r = t.get("r")
        if not r:
            return ""
        try:
            dt = datetime.strptime(r, "%Y-%m-%d %H:%M")
        except Exception:
            return ""
        today = datetime.now().date()
        if dt.date() == today:
            s = dt.strftime("%H:%M")
        elif dt.date() == today + timedelta(days=1):
            s = "明 " + dt.strftime("%H:%M")
        else:
            s = dt.strftime("%m-%d %H:%M")
        if t.get("d"):
            return ""
        return "⏰" + s

    def clear_done(self) -> None:
        tasks = self._tasks()
        left = [t for t in tasks if not t.get("d")]
        if len(left) == len(tasks):
            return
        tasks[:] = left
        self._save()
        self.draw()

    def rename(self) -> None:
        new = simpledialog.askstring(APP_NAME, "清单名称：", initialvalue=self.name,
                                     parent=self)
        if not new or not new.strip():
            return
        new = new.strip()
        if new == self.name:
            return
        todos = self.panel.todos
        todos[new] = todos.pop(self.name, [])
        self.panel._todo_wins.pop(self.name, None)
        self.name = new
        self.panel._todo_wins[new] = self
        self.panel._save_todos()
        self.draw()

    def delete_list(self) -> None:
        if not messagebox.askyesno(APP_NAME, "删除清单「%s」和里面所有待办？" % self.name,
                                   parent=self):
            return
        self.panel.todos.pop(self.name, None)
        self.panel._save_todos()
        self._close()

    def row_menu(self, x: int, y: int, i: int) -> None:
        """单条待办的右键菜单：完成、改字、优先级、颜色、字号、提醒、删除。"""
        tasks = self._tasks()
        if not (0 <= i < len(tasks)):
            return
        t = tasks[i]
        m = _PopMenu(self.panel)
        m.add_command("标记未完成" if t.get("d") else "标记完成",
                      lambda: self.toggle(i))

        sub = _PopMenu(self.panel)
        for lv, nm in ((2, "高"), (1, "中"), (0, "无")):
            sub.add_command(("● " if int(t.get("p") or 0) == lv else "　") + nm,
                            lambda lv=lv: self.set_pri(i, lv))
        m.add_cascade("优先级", sub)

        sub = _PopMenu(self.panel)
        for nm, col in (("白（默认）", None), ("红", "#FF6B6B"), ("橙", "#FFB454"),
                        ("黄", "#FFE066"), ("绿", "#69DB7C"), ("青", "#63E6BE"),
                        ("蓝", "#74C0FC"), ("紫", "#B197FC")):
            sub.add_command(nm, lambda col=col: self.set_color(i, col))
        sub.add_separator()
        sub.add_command("自定义…", lambda: self.pick_color(i))
        m.add_cascade("文字颜色", sub)

        sub = _PopMenu(self.panel)
        for s in (10, 11, 12, 14, 16, 18, 20, 24):
            sub.add_command("%d 号" % s, lambda s=s: self.set_size(i, s))
        m.add_cascade("字号", sub)

        rt = self._remind_text(t)
        m.add_command(("提醒 " + rt.replace("⏰", "") + "…") if rt else "设置提醒…",
                      lambda: self.set_remind(i))
        if rt:
            m.add_command("清除提醒", lambda: self.clear_remind(i))

        m.add_separator()
        m.add_command("修改文字…", lambda: self.edit_text(i))
        m.add_command("删除这一条", lambda: self.remove_task(i))
        self.panel._popup(m, x, y)

    def menu(self, x: int, y: int) -> None:
        m = _PopMenu(self.panel)
        m.add_command(label="新建待办事项", command=self.start_add)
        m.add_command(label="重命名清单…", command=self.rename)
        m.add_command(label="清空已完成", command=self.clear_done)
        m.add_command(label="隐藏已完成" if self._show_done else "显示已完成",
                      command=lambda: (setattr(self, "_show_done", not self._show_done),
                                       self.draw()))
        m.add_separator()
        m.add_command(label="删除这个清单…", command=self.delete_list)
        m.add_command(label="关闭", command=self._close)
        self.panel._popup(m, x, y)

    def _close(self) -> None:
        self.panel._todo_wins.pop(self.name, None)
        try:
            self.panel.forget_todo(self.name)
        except Exception:
            pass
        self.destroy()


class _DropTarget:
    """给 tkinter 窗口挂上 WM_DROPFILES，接住从资源管理器拖进来的文件。"""

    WM_DROPFILES = 0x0233
    GWLP_WNDPROC = -4

    def __init__(self, root, on_files) -> None:
        self.root = root
        self.on_files = on_files
        self.pending: list = []       # 拖进来的路径先排队，交给 Tk 主循环处理
        self.hwnd = 0
        self._proc = None
        self._old = None
        try:
            self.install()
        except Exception:
            pass

    def _dbg(self, msg: str) -> None:
        if not os.environ.get("VSTART_DL_DEBUG"):
            return
        try:
            with open(str(_log_dir() / "drop-debug.log"), "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    def install(self) -> None:
        u = ctypes.windll.user32
        sh = ctypes.windll.shell32
        self.root.update_idletasks()
        hwnd = int(self.root.winfo_id())
        u.GetAncestor.restype = ctypes.c_void_p
        hwnd = int(u.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd)
        ok = sh.DragAcceptFiles(ctypes.c_void_p(hwnd), True)
        self.hwnd = hwnd
        self._dbg("install hwnd=%s accept=%s" % (hwnd, ok))

        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_void_p, ctypes.c_uint,
                                     ctypes.c_size_t, ctypes.c_ssize_t)
        u.SetWindowLongPtrW.restype = ctypes.c_void_p
        u.SetWindowLongPtrW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_void_p]
        u.CallWindowProcW.restype = ctypes.c_ssize_t
        u.CallWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint,
                                      ctypes.c_size_t, ctypes.c_ssize_t]
        holder = {}

        def proc(h, msg, wp, lp):
            if msg == 0x0233:                     # WM_DROPFILES
                try:
                    self._dbg("WM_DROPFILES wp=%r" % (wp,))
                    files = self._read(wp)
                    self._dbg("read -> %r" % (files,))
                    # 只做 Win32 的事；不要在这个回调里碰 Tk（会直接把进程搞崩）
                    if files:
                        self.pending.append(files)
                except Exception as exc:          # noqa: BLE001
                    self._dbg("err %r" % (exc,))
                try:
                    ctypes.windll.shell32.DragFinish(ctypes.c_void_p(wp))
                except Exception:
                    pass
                return 0
            old = holder.get("old")
            if old:
                return u.CallWindowProcW(ctypes.c_void_p(old), h, msg, wp, lp)
            return u.DefWindowProcW(h, msg, wp, lp)

        self._proc = WNDPROC(proc)
        old = u.SetWindowLongPtrW(ctypes.c_void_p(hwnd), self.GWLP_WNDPROC,
                                  ctypes.cast(self._proc, ctypes.c_void_p))
        holder["old"] = old
        self._old = old
        self._dbg("subclassed old=%r" % (old,))

    @staticmethod
    def _read(hdrop) -> list:
        sh = ctypes.windll.shell32
        sh.DragQueryFileW.restype = ctypes.c_uint
        n = sh.DragQueryFileW(ctypes.c_void_p(hdrop), 0xFFFFFFFF, None, 0)
        out = []
        for i in range(int(n)):
            ln = sh.DragQueryFileW(ctypes.c_void_p(hdrop), i, None, 0)
            buf = ctypes.create_unicode_buffer(int(ln) + 1)
            sh.DragQueryFileW(ctypes.c_void_p(hdrop), i, buf, int(ln) + 1)
            if buf.value:
                out.append(buf.value)
        return out


def _http_get(url: str, headers: dict | None = None, timeout: int = 8) -> bytes:
    import urllib.request
    h = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"}
    if headers:
        h.update(headers)
    req = urllib.request.Request(url, headers=h)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read()


def _box_dir(box_id) -> Path:
    return CONFIG_DIR / "boxes" / str(box_id or "box")


def _desk_dir() -> Path | None:
    dirs = desktop_dirs()
    return dirs[0] if dirs else None


def _restore_box_items(box: dict, desk: Path | None = None) -> list:
    """把收纳盒里的东西搬回桌面，返回搬回去的路径。

    只搬还躺在 boxes 目录里的；用户自己移动过的条目原样留在列表里。
    """
    moved = []
    items = list(box.get("items") or [])
    if not items:
        return moved
    if desk is None:
        desk = _desk_dir()
    root = _box_dir(box.get("id"))
    keep = []
    for x in items:
        p = Path(x)
        try:
            if not p.exists():
                continue
            inside = str(p.parent).lower() == str(root).lower()
        except Exception:                         # noqa: BLE001
            inside = False
        if inside and desk is not None:
            try:
                dest = unique_path(desk, p.stem, p.suffix)
                shutil.move(str(p), str(dest))
                moved.append(str(dest))
                continue
            except Exception:                     # noqa: BLE001
                pass
        keep.append(str(p))
    box["items"] = keep
    return moved


STOCK_DEFAULT = ["sh000001", "sz399001", "sz399006", "sh000688"]


def norm_symbol(code: str) -> str:
    """把用户输入的代码统一成新浪的写法：sh600519 / sz000001 / hk01810 / gb_aapl。"""
    c = (code or "").strip().lower().replace(" ", "")
    if not c:
        return c
    if c.endswith(".hk"):                       # 01810.HK / 0700.HK
        num = c[:-3].split(".")[-1]
        return "hk" + num.zfill(5)[-5:]
    if c.startswith("hk") and c[2:].isdigit():   # hk01810
        return "hk" + c[2:].zfill(5)[-5:]
    if c.startswith(("sh", "sz", "bj", "gb_", "gb")) and not c[2:].isdigit():
        return c
    if c.isdigit():
        if len(c) == 5:                          # 5 位当港股（01810）
            return "hk" + c
        if len(c) == 6:
            if c[0] in "659":
                return "sh" + c
            if c[0] in "0132":
                return "sz" + c
            if c[0] in "48":
                return "bj" + c
        return c
    if c.isalpha() and len(c) <= 6:              # aapl → 美股
        return "gb_" + c
    return c


class InfoPanel(tk.Toplevel):
    """新闻栏 / 股票栏：标题栏 + 行列表 + 定时自动刷新。"""

    HEAD = 46
    ROW = 30
    RADIUS = 12
    INTERVAL = 180000

    def __init__(self, panel, spec: dict) -> None:
        super().__init__()
        self.panel = panel
        self.spec = spec
        self._floating = False        # 用户刚点过它 = 暂时浮在上面
        self._float_deadline = 0.0    # 超过这个时间没再点，就回到底层
        self.title(spec.get("title") or "信息栏")
        self.overrideredirect(True)
        try:
            # 跟着桌面助手的层级设置走：不置顶时也别盖住浏览器
            self._ontop = bool(getattr(panel, "cfg", {}).get("always_on_top", False))
            # 不用 tk 的 -topmost：它在关闭时会调 SetWindowPos(HWND_NOTOPMOST)，
            # 把面板又压到最底层（被 360 桌面层挡住），层级统一交给 set_no_activate
            self.configure(bg=KEY_COLOR)
            self.attributes("-transparentcolor", KEY_COLOR)
        except Exception:
            self._ontop = False
        w = int(spec.get("w") or 300)
        h = int(spec.get("h") or 340)
        x = int(spec.get("x") or 620)
        y = int(spec.get("y") or 220)
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.canvas = tk.Canvas(self, bg=KEY_COLOR, highlightthickness=0, bd=0)
        self.canvas.pack(fill="both", expand=True)
        self._img_item = self.canvas.create_image(0, 0, anchor="nw")
        self._photo = None
        self._base = None
        self._base_key = None
        self.rows: list = []
        self._q = queue.Queue()
        self.status = "正在加载…"
        self._loading = True
        self.scroll = 0
        self.collapsed = False
        self._expanded = h
        self.hits: list = []
        self._drag = None
        self._resize = None
        self._moved = False
        self._pending = None
        self._pending_row = None
        self._sbar_drag = False
        c = self.canvas
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_motion)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<MouseWheel>", self._on_wheel)
        # 浮在桌面层时窗口拿不到焦点，Tk 就不会把滚轮事件发给它，
        # 所以再挂一个全局兜底：事件发生的位置在本栏里才处理。
        try:
            c.bind_all("<MouseWheel>", self._wheel_anywhere, add="+")
        except Exception:                      # noqa: BLE001
            pass
        c.bind("<Button-3>", lambda e: self.menu(e.x_root, e.y_root))
        # 点哪一栏，哪一栏就升到普通窗口层顶部：以前点完几秒就自己沉到底，
        # 结果被旁边的面板盖住，看着像"点了也没用"
        c.bind("<ButtonPress-1>", self._float_top, add="+")
        self.after(80, self.refresh_bg)
        # 只在这里（启动时）按配置摆一次层级，之后不再自动调整
        self.after(120, lambda: self.set_no_activate(getattr(self, "_ontop", False)))
        self.after(240, self.reload)

    def set_no_activate(self, on: bool = True, force: bool = False) -> None:
        """浮在其他窗口之上时不抢焦点，否则第一次点击只用来激活窗口，看着像没反应。"""
        try:
            u = ctypes.windll.user32
            hwnd = int(self.winfo_id())
            u.GetAncestor.restype = ctypes.c_void_p
            root = int(u.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd)
            gwl = u.GetWindowLongW(root, -20)
            want = (gwl | 0x08000000) if on else (gwl & ~0x08000000)
            if gwl != want:                     # 样式没变就别重复设，省得重绘
                u.SetWindowLongW(root, -20, want)
            if on:
                target = -1                     # HWND_TOPMOST
            else:
                # 沉到 Z 序最底层：任何应用窗口（浏览器/资源管理器/聊天框）都会
                # 自动盖住它，不挡视线。以前锚 Progman 期望「墙纸之上、普通窗口
                # 之下」，实测会被 Tk 自己抬回最上层（截图能盖住浏览器），故改底。
                if not force and at_z_bottom(root):
                    return                      # 已经在最底：一次 API 都不调
                sink_to_bottom(root)
                return
            u.SetWindowPos(ctypes.c_void_p(root), ctypes.c_void_p(target),
                           0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)
        except Exception:
            pass

    def _float_top(self, _e=None) -> None:
        """被点到就升到普通窗口层顶部，停手 4 秒后再回到底层。

        这样点的瞬间它在最上面（不会被旁边的面板盖住），又不会一直赖在
        浏览器前面挡视线——不碰它的时候它就该老老实实待在桌面层。
        """
        try:
            self._floating = True
            self._float_ts = time.time()
            if bool(getattr(self, "_ontop", False)):
                return                          # 已经是 topmost，不用动
            u = ctypes.windll.user32
            hwnd = int(self.winfo_id())
            u.GetAncestor.restype = ctypes.c_void_p
            root = int(u.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd)
            u.SetWindowPos(ctypes.c_void_p(root), ctypes.c_void_p(0),
                           0, 0, 0, 0, 0x0002 | 0x0001)   # HWND_TOP
            sink_others(root)                  # 其它面板退回桌面层，只这块留在上面
            try:
                self.after(4000, self._settle)  # 停手就回底，只排一次，不轮询
            except Exception:                   # noqa: BLE001
                pass
        except Exception:                      # noqa: BLE001
            pass

    def _settle(self) -> None:
        """停手 4 秒后把所有面板（含自己）沉回桌面层，一次就好。

        只由点击排程触发，没有周期轮询，所以不会出现面板互相抢底、来回闪。
        """
        try:
            if time.time() - float(getattr(self, "_float_ts", 0)) < 3.5:
                return                          # 这期间又点过，交给那一次的排程
            if getattr(self, "_drag", None) or getattr(self, "_resize", None):
                self._floating = False          # 正在拖，先记着，松手后再沉
                try:
                    self.after(2000, self._settle)
                except Exception:               # noqa: BLE001
                    pass
                return
            if int(getattr(self, "_dialog_open", 0)):
                return                          # 有对话框开着别动
            if bool(getattr(self, "_ontop", False)):
                return
            self._floating = False
            sink_group(None)                    # 全部沉底，桌面助手最后沉 = 最低
        except Exception:                      # noqa: BLE001
            pass

    def _keep_bottom(self) -> None:
        """不再自动改层级：只在启动时按配置摆一次，之后完全由用户点击决定。

        以前这里每 2 秒把面板压回 Z 序最底、点过 4 秒又自动沉下去，
        用户操作到一半面板自己动，观感很差。现在这里什么都不做。
        """
        return

    def toggle_topmost(self) -> None:
        """单个栏自己选择浮在最上，或者退回桌面层不挡别的窗口。"""
        self._ontop = not bool(getattr(self, "_ontop", False))
        self.set_no_activate(self._ontop)
        self.draw()

    # ---------- 数据（子类实现 fetch） ----------
    def fetch(self) -> list:
        raise NotImplementedError

    def reload(self) -> None:
        self.status = "正在加载…"
        self._loading = True
        self.draw()
        q = self._q

        def work():
            try:
                q.put((self.fetch(), None))
            except Exception as exc:              # noqa: BLE001
                q.put((None, str(exc)))

        threading.Thread(target=work, daemon=True).start()
        self._poll_result()

    def _poll_result(self) -> None:
        """网络在后台线程里跑，结果从队列里取，主线程只负责画。"""
        try:
            rows, err = self._q.get_nowait()
        except queue.Empty:
            try:
                self.after(120, self._poll_result)
            except Exception:
                pass
            return
        self._loaded(rows, err)

    def _loaded(self, rows, err) -> None:
        self._loading = False
        if err:
            if self.rows:
                self.status = "更新失败，显示的是上次结果"
            else:
                self.status = "加载失败：%s" % err[:38]
        else:
            self.rows = rows or []
            self.status = "%s · 更新于 %s" % (self.status_prefix(),
                                              time.strftime("%H:%M:%S"))
        self.draw()
        try:
            self.after(self.INTERVAL, self.reload)
        except Exception:
            pass

    def status_prefix(self) -> str:
        return "共 %d 条" % len(self.rows)

    def activate(self, idx: int) -> None:
        if not (0 <= idx < len(self.rows)):
            return
        payload = self.rows[idx][3] if len(self.rows[idx]) > 3 else None
        if not payload or not isinstance(payload, str):
            return
        try:
            webbrowser.open(payload)
        except Exception:
            pass

    # ---------- 几何/背景 ----------
    def _size(self) -> tuple[int, int]:
        return self.winfo_width(), self.winfo_height()

    def refresh_bg(self) -> None:
        w, h = self._size()
        if w < 20 or h < 20:
            return
        x, y = self.winfo_rootx(), self.winfo_rooty()
        shot = None
        alpha = None
        try:
            alpha = float(self.attributes("-alpha"))
        except Exception:
            alpha = None
        try:
            if alpha is not None:
                self.attributes("-alpha", 0.0)
            else:
                self.withdraw()
            self.update()
            time.sleep(0.02)
            try:
                shot = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
            except TypeError:
                shot = ImageGrab.grab(bbox=(x, y, x + w, y + h))
        except Exception:
            shot = None
        finally:
            try:
                if alpha is not None:
                    self.attributes("-alpha", 0.96)
                else:
                    self.deiconify()
                self.update()
            except Exception:
                pass
        if shot is None:
            shot = Image.new("RGB", (w, h), "#20252E")
        shot = shot.convert("RGB").resize((w, h))
        if Image is not None:
            shot = shot.filter(ImageFilter.GaussianBlur(18))
            shot = Image.blend(shot, Image.new("RGB", (w, h), "#141920"), 0.66)
        rgba = shot.convert("RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1],
                                               radius=self.RADIUS, fill=255)
        rgba.putalpha(mask)
        self._base = rgba
        self._base_key = (w, h)
        self.draw()

    def _max_scroll(self) -> int:
        view = max(0, self._size()[1] - self.HEAD - 44)   # 底部留 24 给状态行
        return max(0, len(self.rows) * self.ROW - view)

    # ---------- 绘制 ----------
    def draw(self) -> None:
        w, h = self._size()
        if self._base is None or self._base_key != (w, h):
            self.refresh_bg()
            return
        img = Image.new("RGB", (w, h), KEY_COLOR)
        img.paste(self._base, (0, 0), self._base)
        d = ImageDraw.Draw(img, "RGBA")
        self.hits = []
        d.rounded_rectangle([0, 0, w - 1, h - 1], radius=self.RADIUS,
                            outline=(255, 255, 255, 26), width=1)

        d.text((14, 14), (self.spec.get("title") or "信息栏")[:12],
               font=_font(13, True), fill=(255, 255, 255, 240))
        self.hits.append((4, 0, max(40, w - 100), self.HEAD - 4, "drag", None))

        bw = 26
        bx = w - 8 - bw
        for key in ("refresh", "menu", "fold"):
            self._glyph(d, key, bx + 5, 14, 16)
            self.hits.append((bx, 4, bx + bw, self.HEAD - 6, "btn", key))
            bx -= bw

        if self.collapsed:
            self._present(img)
            return

        self.scroll = max(0, min(self._max_scroll(), self.scroll))
        # 缓存读回来的行里颜色是 list，PIL 只吃 tuple，这里统一修一次
        if any(isinstance(r, (list, tuple)) and len(r) > 4
               and any(isinstance(r[i], list) for i in (2, 4) if i < len(r))
               for r in self.rows):
            fixed = []
            for r in self.rows:
                r = list(r)
                for i in (2, 4):
                    if i < len(r) and isinstance(r[i], list):
                        r[i] = tuple(r[i])
                fixed.append(tuple(r))
            self.rows = fixed
        top = self.HEAD
        bottom = h - 24
        y = top - self.scroll
        font = _font(12)
        for idx, row in enumerate(self.rows):
            left, right, col = row[0], row[1], row[2]
            if y > bottom - 20 or y + self.ROW <= top:
                y += self.ROW
                continue
            if len(row) > 5 and row[5] == "head":
                # 源分组标题：小字 + 上方分隔线，不算可点击条目
                d.line([(14, y + 4), (w - 14, y + 4)], fill=(255, 255, 255, 22), width=1)
                hcol = row[4] if len(row) > 4 and isinstance(row[4], (tuple, list)) else col
                hcol = tuple(hcol) if isinstance(hcol, (tuple, list)) else (255, 255, 255, 200)
                self._text(d, (14, y + 10), left, _font(10), hcol)
                y += self.ROW
                continue
            extra = row[6] if len(row) > 6 and isinstance(row[6], str) else ""
            rw = 0
            if right:
                rw = d.textlength(right, font=font) + 12
            rest = w - 30 - rw
            extra_w = 0
            if extra:
                # 主演先占住位置，宁可裁片名也别把主演挤没
                extra_w = max(0, min(int(rest * 0.46), 120))
            avail = max(40, rest - extra_w - (8 if extra_w else 0))
            label = self._fit(d, left, font, avail)
            lcol = row[4] if len(row) > 4 and isinstance(row[4], (tuple, list)) else col
            lcol = tuple(lcol) if isinstance(lcol, (tuple, list)) else (255, 255, 255, 235)
            self._text(d, (14, y + 7), label, font, lcol)
            # 第 7 位是补充信息（影视栏的主演），跟在片名后面，浅灰显示
            if extra and extra_w > 24:
                tw = d.textlength(label, font=font)
                self._text(d, (14 + tw + 8, y + 7),
                           self._fit(d, extra, font, extra_w), font,
                           (152, 164, 180, 232))
            if right:
                tw = d.textlength(right, font=font)
                self._text(d, (w - 14 - tw, y + 7), right, font, col)
            self.hits.append((6, y, w - 8, y + self.ROW - 2, "row", idx))
            y += self.ROW

        if not self.rows:
            tip = ("正在获取多个新闻源，约 5 秒…" if self._loading
                   else "还没有内容，点右上角刷新试试")
            self._text(d, (14, top + 10), tip,
                       _font(11), (186, 195, 208, 205))
        self._draw_scrollbar(d, img)
        d.line([(10, h - 23), (w - 10, h - 23)], fill=(255, 255, 255, 18), width=1)
        d.text((14, h - 19), self.status, font=_font(10), fill=(170, 180, 196, 225))
        self._present(img)

    # ---------- 滚动条 ----------
    def _sbar_rect(self):
        """滚动条的 (轨道顶, 轨道底, 滑块顶, 滑块高)，不需要滚动时返回 None。"""
        span = self._max_scroll()
        if span <= 0 or self.collapsed:
            return None
        w, h = self._size()
        top = self.HEAD + 2
        bottom = h - 26
        track = max(1, bottom - top)
        total = max(1, len(self.rows) * self.ROW)
        view = max(1, h - self.HEAD - 44)
        thumb = max(30, int(track * view / total))
        thumb = min(thumb, track)
        pos = top + int((track - thumb) * (self.scroll / float(span)))
        return (top, bottom, pos, thumb)

    def _draw_scrollbar(self, d, img=None) -> None:
        rect = self._sbar_rect()
        if not rect:
            return
        top, bottom, pos, thumb = rect
        w = self._size()[0]
        x = w - 7
        d.rounded_rectangle([x, top, x + 3, bottom], radius=2,
                            fill=(255, 255, 255, 16))
        d.rounded_rectangle([x + 1, pos, x + 4, pos + thumb], radius=2,
                            fill=(255, 255, 255, 92))
        # 热区做宽一点，鼠标不用像素级对准也能拖
        self.hits.insert(0, (w - 22, top - 4, w, bottom + 4, "sbar", None))

    def _scroll_from_y(self, y: int, root: bool = False) -> None:
        rect = self._sbar_rect()
        if not rect:
            return
        if root:
            y = y - self.winfo_rooty()
        top, bottom, pos, thumb = rect
        track = (bottom - top) - thumb
        if track <= 0:
            return
        frac = (y - top - thumb / 2.0) / float(track)
        frac = max(0.0, min(1.0, frac))
        self.scroll = int(self._max_scroll() * frac)
        self.draw()

    def _fit(self, d, text: str, font, max_w: float) -> str:
        if d.textlength(text, font=font) <= max_w:
            return text
        cut = text
        while cut and d.textlength(cut + "…", font=font) > max_w:
            cut = cut[:-1]
        return (cut + "…") if cut else ""

    def _present(self, img) -> None:
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.itemconfigure(self._img_item, image=self._photo)

    def _text(self, d, xy, text, font, fill) -> None:
        x, y = xy
        dark = fill[0] < 128
        shade = (255, 255, 255, 150) if dark else (0, 0, 0, 210)
        d.text((x, y + 1), text, font=font, fill=shade)
        d.text((x, y), text, font=font, fill=fill)

    def _glyph(self, d, key, x, y, s) -> None:
        c = (226, 232, 240, 232)
        if key == "refresh":
            d.arc([x + 2, y + 2, x + s - 2, y + s - 2], 40, 320, fill=c, width=2)
            d.polygon([(x + s - 1, y + 2), (x + s - 7, y + 2), (x + s - 2, y + 7)],
                      fill=c)
        elif key == "menu":
            for i in range(3):
                yy = y + 4 + i * 5
                d.line([x + 2, yy, x + s - 2, yy], fill=c, width=2)
        elif key == "fold":
            if self.collapsed:
                d.line([x + 3, y + s - 6, x + s // 2, y + 4], fill=c, width=2)
                d.line([x + s // 2, y + 4, x + s - 3, y + s - 6], fill=c, width=2)
            else:
                d.line([x + 3, y + 6, x + s // 2, y + s - 4], fill=c, width=2)
                d.line([x + s // 2, y + s - 4, x + s - 3, y + 6], fill=c, width=2)

    # ---------- 交互 ----------
    def _hit(self, x: int, y: int):
        for (x0, y0, x1, y1, kind, obj) in self.hits:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return kind, obj
        return None, None

    def _on_press(self, event) -> None:
        self._moved = False
        self._press = (event.x, event.y)
        w, h = self._size()
        if event.x >= w - 16 and event.y >= h - 16 and not self.collapsed:
            self._resize = (event.x_root, event.y_root, w, h)
            return
        kind, obj = self._hit(event.x, event.y)
        self._pending_row = None
        self._sbar_drag = False
        if kind == "btn":
            self._pending = obj
            return
        self._pending = None
        if kind == "sbar":
            self._sbar_drag = True
            self._scroll_from_y(event.y)
            return
        if kind == "row":
            self._pending_row = obj
        self._drag = (event.x_root - self.winfo_x(), event.y_root - self.winfo_y())

    def _on_motion(self, event) -> None:
        if getattr(self, "_sbar_drag", False):
            self._scroll_from_y(event.y)
            return
        if self._drag:
            self.geometry("+%d+%d" % (event.x_root - self._drag[0],
                                      event.y_root - self._drag[1]))
            self._moved = True
            return
        if self._resize:
            x0, y0, w0, h0 = self._resize
            w = max(200, w0 + event.x_root - x0)
            h = max(110, h0 + event.y_root - y0)
            self.geometry("%dx%d" % (w, h))
            self._moved = True
            return
        if abs(event.x - self._press[0]) > 3 or abs(event.y - self._press[1]) > 3:
            self._moved = True

    def _on_release(self, event) -> None:
        if getattr(self, "_sbar_drag", False):
            self._sbar_drag = False
            self._moved = False
            return
        was_drag, self._drag = bool(self._drag), None
        was_resize, self._resize = bool(self._resize), None
        moved, self._moved = self._moved, False
        if was_resize:
            self._save()
            self.refresh_bg()
            return
        if was_drag:
            if moved:
                self._save()
                self.refresh_bg()
                self.after(150, lambda: self.set_no_activate(
                    getattr(self, "_ontop", False)))
                return
            # 按下又松开、没拖动 = 单击这一行
            row = self._pending_row
            self._pending_row = None
            if row is not None:
                self.activate(row)
            return
        if self._pending is not None:
            btn, self._pending = self._pending, None
            if self._hit(event.x, event.y)[1] == btn:
                self.on_button(btn)
            return
        row = self._pending_row
        self._pending_row = None
        if row is not None:
            self.activate(row)

    def _on_wheel(self, event) -> None:
        if self.collapsed:
            return
        step = int(event.delta / 120) * self.ROW
        self.scroll = max(0, min(self._max_scroll(), self.scroll - step))
        self.draw()

    def _wheel_anywhere(self, event) -> None:
        """全局滚轮兜底：鼠标确实压在本栏范围里才接管。"""
        try:
            if self.collapsed:
                return
            x0, y0 = self.winfo_rootx(), self.winfo_rooty()
            w, h = self._size()
            if not (x0 <= event.x_root <= x0 + w and y0 <= event.y_root <= y0 + h):
                return
        except Exception:                      # noqa: BLE001
            return
        self._on_wheel(event)

    def on_button(self, btn: str) -> None:
        if btn == "refresh":
            self.reload()
        elif btn == "menu":
            self.menu(self.winfo_rootx() + self.winfo_width() - 150,
                      self.winfo_rooty() + self.HEAD)
        elif btn == "fold":
            self.toggle_collapse()

    def toggle_collapse(self) -> None:
        w, h = self._size()
        if not self.collapsed:
            self._expanded = h
            self.collapsed = True
            self.geometry("%dx%d" % (w, self.HEAD))
        else:
            self.collapsed = False
            self.geometry("%dx%d" % (w, self._expanded))
        self.after(60, self.refresh_bg)

    # ---------- 配置 ----------
    def _save(self) -> None:
        self.spec.update({"x": self.winfo_x(), "y": self.winfo_y(),
                          "w": self._size()[0], "h": self._extent(),
                          "open": self.panel._info_wins.get(self.spec.get("id")) is self})
        self.panel._save_panels()

    def _extent(self) -> int:
        return self._expanded if self.collapsed else self._size()[1]

    def rename(self) -> None:
        new = simpledialog.askstring(APP_NAME, "栏目标题：",
                                     initialvalue=self.spec.get("title") or "",
                                     parent=self)
        if not new or not new.strip():
            return
        self.spec["title"] = new.strip()
        self.panel._save_panels()
        self.draw()

    def menu(self, x: int, y: int) -> None:
        m = _PopMenu(self.panel)
        m.add_command(label="立即刷新", command=self.reload)
        m.add_command(label="重命名…", command=self.rename)
        kind = self.spec.get("kind")
        if kind == "stock":
            m.add_command(label="添加股票/基金…", command=self.add_quote)
            m.add_command(label="管理自选…", command=self.edit_symbols)
        elif kind == "news":
            m.add_command(label="选择新闻源…", command=self.choose_sources)
        elif kind == "market":
            m.add_command(label="选择品种…", command=self.choose_market)
        elif kind == "movie":
            m.add_command(label="输入网址抓影视…", command=self.add_url_source)
            m.add_command(label="管理影视源（增删改／启停）…",
                          command=self.manage_sources)
        m.add_command(label="折叠/展开", command=self.toggle_collapse)
        m.add_checkbutton(label="总在最前（浮在其他窗口之上）"
                                + ("（已开启）" if getattr(self, "_ontop", False)
                                   else ""),
                          command=self.toggle_topmost)
        m.add_separator()
        m.add_command(label="删除这个栏", command=self._delete)
        m.add_command(label="关闭", command=self._close)
        self.panel._popup(m, x, y)

    def _delete(self) -> None:
        """从配置里彻底删掉这个栏（下次启动也不会再出现）。"""
        if not messagebox.askyesno(APP_NAME, "删除这个栏？",
                                   parent=self):
            return
        sid = self.spec.get("id")
        cfg = self.panel.cfg
        cfg["panels"] = [p for p in (cfg.get("panels") or [])
                         if p.get("id") != sid]
        self.panel._info_wins.pop(sid, None)
        save_cfg(cfg)
        self.destroy()

    # ---- 股票/基金 ----
    def add_quote(self) -> None:
        dlg = QuoteDialog(self, self.spec.get("symbols") or list(STOCK_DEFAULT))
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.spec["symbols"] = dlg.result
        self.panel._save_panels()
        self.reload()

    def edit_symbols(self) -> None:
        cur = ", ".join(self.spec.get("symbols") or STOCK_DEFAULT)
        text = simpledialog.askstring(
            APP_NAME, "自选代码（逗号分隔；基金写成 f:000001）：",
            initialvalue=cur, parent=self)
        if not text:
            return
        codes = []
        for c in text.replace("，", ",").split(","):
            c = c.strip()
            if not c:
                continue
            if c.lower().startswith("f:"):
                codes.append("f:" + c[2:].strip())
            else:
                codes.append(norm_symbol(c))
        if not codes:
            return
        self.spec["symbols"] = codes
        self.panel._save_panels()
        self.reload()

    # ---- 新闻源 ----
    def choose_sources(self) -> None:
        cur = self.spec.get("sources")
        if not cur:
            cur = [dict(s) for s in NEWS_SOURCES if s["name"] in NEWS_DEFAULT]
        else:
            cur = _effective_sources(self.spec)
        dlg = NewsSourceDialog(self, cur)
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.spec["sources"] = dlg.result
        # 记下用户主动取消的内置栏目，下次别再自动补回来
        picked = {s.get("name") for s in dlg.result}
        self.spec["excluded"] = [s["name"] for s in NEWS_SOURCES
                                 if s["name"] in NEWS_DEFAULT and s["name"] not in picked]
        self.panel._save_panels()
        self.reload()

    # ---- 商品栏 ----
    def choose_market(self) -> None:
        cur = self.spec.get("keys") or list(MARKET_DEFAULT)
        dlg = MarketDialog(self, cur, self.spec.get("province") or "jilin")
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.spec["keys"] = dlg.result
        self.spec["province"] = dlg.province
        self.panel._save_panels()
        self.reload()

    def _close(self) -> None:
        self.spec["open"] = False
        self.panel._info_wins.pop(self.spec.get("id"), None)
        self.panel._save_panels()
        self.destroy()


# ---------- 新闻源 ----------
NEWS_SOURCES = [
    {"name": "要闻", "lid": "2509"},
    {"name": "AI 前沿", "kind": "ai"},
    {"name": "国内", "lid": "2510"},
    {"name": "国际", "lid": "2511"},
    {"name": "社会", "lid": "2512"},
    {"name": "体育", "lid": "2513"},
    {"name": "军事", "lid": "2515"},
    {"name": "科技", "lid": "2516"},
    {"name": "财经", "lid": "2517"},
    {"name": "股市", "lid": "2518"},
    {"name": "微博热搜", "kind": "weibo"},
    {"name": "抖音热搜", "kind": "douyin"},
    {"name": "GitHub 热门", "kind": "github"},
    {"name": "地方新闻", "kind": "local"},
    # ---- 常用 RSS / Atom 源：勾上就能用，外网源在名字里标注 ----
    {"name": "IT之家", "url": "https://www.ithome.com/rss/", "builtin": True},
    {"name": "Solidot", "url": "https://www.solidot.org/index.rss", "builtin": True},
    {"name": "少数派", "url": "https://sspai.com/feed", "builtin": True},
    {"name": "量子位", "url": "https://www.qbitai.com/feed", "builtin": True},
    {"name": "钛媒体", "url": "https://www.tmtpost.com/rss.xml", "builtin": True},
    {"name": "掘金", "url": "https://juejin.cn/rss", "builtin": True},
    {"name": "TechCrunch（外网）", "url": "https://techcrunch.com/feed/", "builtin": True},
    {"name": "The Verge（外网）", "url": "https://www.theverge.com/rss/index.xml",
     "builtin": True},
    {"name": "Ars Technica（外网）",
     "url": "https://feeds.arstechnica.com/arstechnica/index", "builtin": True},
    {"name": "MIT 科技评论（外网）", "url": "https://www.technologyreview.com/feed/",
     "builtin": True},
]
NEWS_DEFAULT = ["要闻", "AI 前沿", "微博热搜", "抖音热搜", "GitHub 热门", "地方新闻"]

LOCAL_REGIONS = [
    "吉林", "北京", "天津", "上海", "重庆", "河北", "山西", "陕西", "内蒙古", "辽宁",
    "黑龙江", "江苏", "浙江", "安徽", "福建", "江西", "山东", "河南", "湖北", "湖南",
    "广东", "广西", "海南", "四川", "贵州", "云南", "西藏", "甘肃", "青海", "宁夏", "新疆",
]
# 省份 → 省会，地方新闻顺带把省会也筛一遍
_PROVINCE_CITY = {
    "吉林": "长春", "辽宁": "沈阳", "黑龙江": "哈尔滨", "河北": "石家庄", "山西": "太原",
    "陕西": "西安", "内蒙古": "呼和浩特", "江苏": "南京", "浙江": "杭州", "安徽": "合肥",
    "福建": "福州", "江西": "南昌", "山东": "济南", "河南": "郑州", "湖北": "武汉",
    "湖南": "长沙", "广东": "广州", "广西": "南宁", "海南": "海口", "四川": "成都",
    "贵州": "贵阳", "云南": "昆明", "西藏": "拉萨", "甘肃": "兰州", "青海": "西宁",
    "宁夏": "银川", "新疆": "乌鲁木齐",
}


def _effective_sources(spec: dict) -> list:
    """面板实际要抓的源。

    老面板当初建的时候没勾「抖音热搜 / GitHub 热门」，这些是后来补的内置栏目，
    直接按已保存的 sources 走就永远看不到它们。所以这里把默认内置源里
    缺的补上，但跳过用户主动取消过的（spec["excluded"]）。
    """
    srcs = [dict(s) for s in (spec.get("sources") or [])]
    if not srcs:
        return [dict(s) for s in NEWS_SOURCES if s["name"] in NEWS_DEFAULT]
    have = {s.get("name") for s in srcs}
    skip = set(spec.get("excluded") or [])
    for s in NEWS_SOURCES:
        if s["name"] in NEWS_DEFAULT and s["name"] not in have and s["name"] not in skip:
            srcs.append(dict(s))
    # 补进来的源按内置顺序排：直接 append 会让新加的「AI 前沿」沉到最后一个，
    # 排在「地方新闻」后面，用户根本翻不到。
    order = {s["name"]: i for i, s in enumerate(NEWS_SOURCES)}
    builtin = sorted([x for x in srcs if x.get("name") in order],
                     key=lambda x: order[x["name"]])
    custom = [x for x in srcs if x.get("name") not in order]
    return builtin + custom


def _weibo_hot() -> list:
    """微博热搜榜。"""
    import json as _json
    raw = _http_get("https://weibo.com/ajax/side/hotSearch",
                    {"Referer": "https://weibo.com/"}, timeout=8)
    data = _json.loads(raw.decode("utf-8", "ignore"))
    items = (data.get("data") or {}).get("realtime") or []
    out = []
    from urllib.parse import quote as _q
    for it in items:
        word = (it.get("word") or it.get("note") or "").strip()
        if not word:
            continue
        out.append((word, "https://s.weibo.com/weibo?q=" + _q(word)))
    return out


def _douyin_hot() -> list:
    """抖音热搜榜。主接口挂了就换官方 web 接口。"""
    import json as _json
    from urllib.parse import quote as _q
    out = []
    for url in ("https://www.iesdouyin.com/web/api/v2/hotsearch/billboard/word/",
                "https://www.douyin.com/aweme/v1/web/hot/search/list/"):
        try:
            data = _json.loads(_http_get(url, timeout=8).decode("utf-8", "ignore"))
        except Exception:
            continue
        items = data.get("word_list") or ((data.get("data") or {}).get("word_list")) or []
        for it in items:
            word = (it.get("word") or it.get("sentence_tag") or "").strip()
            if word:
                out.append((word, "https://www.douyin.com/search/" + _q(word)))
        if out:
            break
    return out


def _gh_cache_path():
    return CONFIG_DIR / "news_github.json"


def _gh_cache_read() -> list:
    import json as _json
    from pathlib import Path as _P
    p = _gh_cache_path()
    try:
        if not _P(p).exists():
            return []
        d = _json.loads(_P(p).read_text(encoding="utf-8"))
        ts = float(d.get("ts") or 0)
        if time.time() - ts > 6 * 3600:
            return []
        return [(a, b) for a, b in (d.get("items") or [])][:15]
    except Exception:                             # noqa: BLE001
        return []


def _gh_cache_write(items: list) -> None:
    import json as _json
    from pathlib import Path as _P
    try:
        p = _P(_gh_cache_path())
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(_json.dumps({"ts": time.time(), "items": items[:15]},
                                 ensure_ascii=False), encoding="utf-8")
    except Exception:                             # noqa: BLE001
        pass


def _github_trending(timeout: int) -> list:
    """抓 trending 页面。国内网络经常直接连不上，超时要给得短。"""
    out = []
    try:
        html = _http_get("https://github.com/trending?since=daily",
                         {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
                         timeout=timeout).decode("utf-8", "ignore")
    except Exception:                             # noqa: BLE001
        return []
    for block in html.split('<article class="Box-row">')[1:16]:
        name = ""
        head = re.search(r"<h2[^>]*>(.*?)</h2>", block, re.S)
        if head:
            a = re.search(r'href="/([^"]+)"', head.group(1))
            if a:
                name = a.group(1).strip("/")
        if not name:
            cands = [c for c in re.findall(r'href="/([A-Za-z0-9_.\-]+/[A-Za-z0-9_.\-]+)"',
                                           block)
                     if not c.startswith(("sponsors/", "topics/", "settings", "login"))]
            name = cands[0] if cands else ""
        if not name:
            continue
        desc = re.search(r'<p class="col-9[^"]*"[^>]*>(.*?)</p>', block, re.S)
        desc = re.sub(r"<[^>]+>", " ", desc.group(1)) if desc else ""
        desc = re.sub(r"\s+", " ", desc).strip()
        title = name if not desc else "%s  ·  %s" % (name, desc[:36])
        out.append((title, "https://github.com/" + name))
    return out


def _github_api(timeout: int) -> list:
    """API 兜底：近 7 天新建、星标最多（api.github.com 在国内一般能直连）。"""
    import datetime as _dt
    import json as _json
    out = []
    since = (_dt.date.today() - _dt.timedelta(days=7)).isoformat()
    url = ("https://api.github.com/search/repositories?q=created:%3E" + since
           + "&sort=stars&order=desc&per_page=15")
    try:
        data = _json.loads(_http_get(url, {"Accept": "application/vnd.github+json",
                                          "User-Agent": "VStartClone"},
                                     timeout=timeout).decode("utf-8", "ignore"))
    except Exception:                             # noqa: BLE001
        return []
    for it in data.get("items") or []:
        full = it.get("full_name") or ""
        if not full:
            continue
        desc = (it.get("description") or "").strip()
        title = full if not desc else "%s  ·  %s" % (full, desc[:36])
        out.append((title, it.get("html_url") or ("https://github.com/" + full)))
    return out


def _github_hot() -> list:
    """GitHub 今日热门。

    以前是「先抓 trending（12s 超时）再退 API」，而 trending 在国内基本连不上，
    白等 12 秒 + API 再 1~2 秒，一共 13~14 秒，超过新闻面板 13 秒的并发等待上限，
    整个源被当成「超时」丢掉——这就是热点新闻里一直看不到 GitHub 的原因。

    现在：先 API（快），不行再用 4 秒短超时试 trending；两条都失败就用上次成功的
    缓存（6 小时内有效），保证栏目不会凭空消失。
    """
    out = _github_api(8) or _github_trending(4)
    if out:
        _gh_cache_write(out)
        return out
    return _gh_cache_read()


def _local_news(region: str) -> list:
    """地方新闻：用 360 资讯搜索按地区名取，省会再补一轮。"""
    from urllib.parse import quote as _q
    region = (region or "北京").strip()
    keys = [region]
    city = _PROVINCE_CITY.get(region)
    if city and city != region:
        keys.append(city)
    out, seen = [], set()
    for kw in keys:
        try:
            html = _http_get("https://news.so.com/ns?q=" + _q(kw),
                             {"User-Agent": "Mozilla/5.0"}, timeout=10) \
                .decode("utf-8", "ignore")
        except Exception:                         # noqa: BLE001
            continue
        for u, t in re.findall(
                r'<a[^>]+href="(https?://[^"]+)"[^>]*?title="([^"]{8,80})"', html):
            if "so.com/s?" in u:
                continue                          # 右侧热榜不是新闻
            t = (t.replace("&quot;", '"').replace("&amp;", "&")
                  .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">"))
            if t in seen:
                continue
            seen.add(t)
            out.append((t, u))
        if len(out) >= 20:
            break
    return out


def _sina_news(lid: str, num: int = 20) -> list:
    import json as _json
    url = ("https://feed.mix.sina.com.cn/api/roll/get"
           "?pageid=153&lid=%s&num=%d&page=0&r=0.1" % (str(lid), num))
    data = _json.loads(_http_get(url).decode("utf-8", "ignore"))
    items = (data.get("result") or {}).get("data") or []
    out = []
    for it in items:
        title = (it.get("title") or "").strip()
        link = it.get("url") or ""
        if title:
            out.append((title, link))
    return out


def _rss_news(url: str, num: int = 20) -> list:
    """任意 RSS / Atom 地址，取标题和链接。"""
    import xml.etree.ElementTree as ET
    raw = _http_get(url, timeout=8)
    root = ET.fromstring(raw)
    out = []
    for node in root.iter():
        tag = node.tag.split("}")[-1].lower()
        if tag not in ("item", "entry"):
            continue
        title, link = "", ""
        for ch in node:
            ctag = ch.tag.split("}")[-1].lower()
            if ctag == "title":
                title = (ch.text or "").strip()
            elif ctag == "link":
                link = (ch.text or "").strip() or (ch.get("href") or "")
        if title:
            out.append((title, link))
        if len(out) >= num:
            break
    return out


# ---------- AI 资讯 ----------
# 「AI 前沿」不是一个站点，而是多家源合并：中文看动态，外网看新模型，
# Hugging Face 专门盯开源权重。
AI_FEEDS = [
    {"name": "量子位", "url": "https://www.qbitai.com/feed", "pure": True},
    {"name": "IT之家", "url": "https://www.ithome.com/rss/", "pure": False},
    {"name": "雷峰网", "url": "https://www.leiphone.com/feed", "pure": False},
    {"name": "Hugging Face", "url": "https://huggingface.co/blog/feed.xml", "pure": True},
    {"name": "OpenAI News", "url": "https://openai.com/news/rss.xml", "pure": True},
    {"name": "Google AI", "url": "https://blog.google/technology/ai/rss/", "pure": True},
    {"name": "The Decoder", "url": "https://the-decoder.com/feed/", "pure": True},
    {"name": "Simon Willison", "url": "https://simonwillison.net/atom/everything/",
     "pure": False},
]

# Simon Willison 的 all-in-one feed 混着包版本发布，"datasette-x 0.1a0" 这种不是新闻
_VER_TAIL_RE = re.compile(r"\b\d+\.\d+(?:[a-z]\d*)?\s*$", re.I)


def _looks_like_release(title: str) -> bool:
    return bool(_VER_TAIL_RE.search(title or ""))

# 英文缩写要卡词边界，否则 "said"、"email" 会被当成 AI
_AI_EN_RE = re.compile(
    r"\b(ai|llm|gpt|chatgpt|claude|gemini|llama|qwen|glm|sora|midjourney|openai|"
    r"anthropic|agent|agents|hugging\s*face|transformer|diffusion|mistral|deepseek)\b",
    re.I)
_AI_CN_WORDS = (
    "人工智能", "大模型", "大语言模型", "语言模型", "开源模型", "模型开源", "推理模型",
    "多模态", "文生图", "文生视频", "智能体", "机器学习", "深度学习", "神经网络",
    "算力", "英伟达", "具身智能", "自动驾驶", "通义", "文心", "混元", "豆包",
    "智谱", "深度求索", "月之暗面", "百川", "零一万物",
)


def _is_ai_title(title: str) -> bool:
    """综合源里的标题：像不像 AI 新闻。"""
    if not title:
        return False
    if _AI_EN_RE.search(title):
        return True
    low = title.lower()
    return any(w in low for w in _AI_CN_WORDS)


def _feed_time(text: str) -> float:
    """RSS 的 RFC822 和 Atom 的 ISO8601 都要能认，认不出就当 0。"""
    t = (text or "").strip()
    if not t:
        return 0.0
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(t).timestamp()
    except Exception:
        pass
    try:
        import datetime as _dt
        return _dt.datetime.fromisoformat(t.replace("Z", "+00:00")).timestamp()
    except Exception:
        return 0.0


def _feed_items(url: str, num: int = 10, timeout: int = 5) -> list:
    """读一条 RSS/Atom，返回 (标题, 链接, 时间戳)，保持原顺序。"""
    import xml.etree.ElementTree as ET
    raw = _http_get(url, timeout=timeout)
    root = ET.fromstring(raw)
    out = []
    for node in root.iter():
        if node.tag.split("}")[-1].lower() not in ("item", "entry"):
            continue
        title, link, when = "", "", ""
        for ch in node:
            ctag = ch.tag.split("}")[-1].lower()
            if ctag == "title":
                title = (ch.text or "").strip()
            elif ctag == "link":
                link = (ch.text or "").strip() or (ch.get("href") or "")
            elif ctag in ("pubdate", "published", "updated", "date"):
                when = (ch.text or "").strip()
        if title:
            out.append((title, link, _feed_time(when)))
        if len(out) >= num:
            break
    return out


def _ai_news(num: int = 20) -> list:
    """多家 AI 源并发抓取，交错合并。

    不做「纯按时间」排序：外网源的时间比国内源快几个小时，直接排会让
    量子位、雷峰网整段沉底，榜单变成一堆英文标题。改成各源先取最新一条
    轮流上，前 8 条一定是 8 家各一条，往下才是第二条。
    """
    from concurrent.futures import ThreadPoolExecutor, wait as _wait

    def grab(feed):
        try:
            return feed, _feed_items(feed["url"], 5, timeout=5)
        except Exception:                          # noqa: BLE001
            return feed, []

    ex = ThreadPoolExecutor(max_workers=len(AI_FEEDS))
    futs = [ex.submit(grab, f) for f in AI_FEEDS]
    done, _pending = _wait(futs, timeout=6)
    got = {}
    for fu in done:
        try:
            feed, items = fu.result(timeout=0)
        except Exception:                          # noqa: BLE001
            continue
        keep = []
        for title, link, ts in items:
            if not title or _looks_like_release(title):
                continue
            # 综合科技站的整站 feed 必须过滤，纯 AI 源全收
            if not feed.get("pure") and not _is_ai_title(title):
                continue
            keep.append((ts, title, link))
        keep.sort(key=lambda x: x[0] or 0, reverse=True)
        got[feed["name"]] = keep
    ex.shutdown(wait=False, cancel_futures=True)
    if not got:
        raise RuntimeError("AI 源没有返回内容")

    buckets = [got[f["name"]] for f in AI_FEEDS if got.get(f["name"])]
    out, seen = [], set()
    for row in range(5):
        for b in buckets:
            if row >= len(b):
                continue
            _ts, title, link = b[row]
            key = re.sub(r"\W+", "", title.lower())[:24]
            if not key or key in seen:
                continue
            seen.add(key)
            out.append((title, link))
            if len(out) >= num:
                return out
    return out


class NewsSourceDialog(tk.Toplevel):
    """新闻源选择：勾选内置栏目，也可以加自己的 RSS 地址。"""

    def __init__(self, master, current):
        super().__init__(master)
        self.title("选择新闻源")
        float_dialog(self, master)
        self.resizable(False, False)
        self.result = None
        self.picked = [dict(s) for s in current]
        self.vars: dict = {}
        self.custom: list = [dict(s) for s in current
                             if s.get("url") and not s.get("builtin")]

        body = tk.Frame(self, padx=12, pady=10)
        body.pack(fill="both", expand=True)
        tk.Label(body,
                 text="内置栏目（勾上就显示；标「外网」的需要能访问国外站点）",
                 anchor="w",
                 font=("Microsoft YaHei", 9, "bold")).grid(row=0, column=0,
                                                           columnspan=3, sticky="w")
        names = {s.get("name") for s in self.picked}
        self.region = tk.StringVar(value="北京")
        for s in self.picked:
            if s.get("kind") == "local" and s.get("region"):
                self.region.set(str(s["region"]))
        for i, s in enumerate(NEWS_SOURCES):
            v = tk.BooleanVar(value=(s["name"] in names))
            self.vars[s.get("lid") or s.get("kind") or s["name"]] = v
            tk.Checkbutton(body, text=s["name"], variable=v,
                           font=("Microsoft YaHei", 9)).grid(
                row=1 + i // 3, column=i % 3, sticky="w", padx=(0, 14))

        rows = 1 + (len(NEWS_SOURCES) + 2) // 3
        reg = tk.Frame(body)
        reg.grid(row=rows, column=0, columnspan=3, sticky="w", pady=(6, 0))
        tk.Label(reg, text="地方新闻地区", font=("Microsoft YaHei", 9)).pack(side="left")
        om = tk.OptionMenu(reg, self.region, *LOCAL_REGIONS)
        om.configure(font=("Microsoft YaHei", 9), width=8, relief="groove")
        om.pack(side="left", padx=6)
        tk.Label(reg, text="（按省份筛，省会城市也一起带上）", fg="#777777",
                 font=("Microsoft YaHei", 8)).pack(side="left")

        row = rows + 1
        tk.Frame(body, height=1, bg="#d0d0d0").grid(row=row, column=0, columnspan=3,
                                                   sticky="ew", pady=8)
        tk.Label(body, text="自定义新闻源（RSS / Atom 地址）", anchor="w",
                 font=("Microsoft YaHei", 9, "bold")).grid(row=row + 1, column=0,
                                                           columnspan=3, sticky="w")
        f = tk.Frame(body)
        f.grid(row=row + 2, column=0, columnspan=3, sticky="w", pady=(4, 2))
        tk.Label(f, text="名称").pack(side="left")
        self.e_name = tk.Entry(f, width=10)
        self.e_name.pack(side="left", padx=(2, 8))
        tk.Label(f, text="地址").pack(side="left")
        self.e_url = tk.Entry(f, width=34)
        self.e_url.pack(side="left", padx=(2, 6))
        tk.Button(f, text="添加", width=6, command=self._add).pack(side="left")

        self.listbox = tk.Listbox(body, height=4, width=64,
                                  font=("Microsoft YaHei", 9))
        self.listbox.grid(row=row + 3, column=0, columnspan=2, sticky="w")
        tk.Button(body, text="删除选中", width=9,
                  command=self._del).grid(row=row + 3, column=2, sticky="n", padx=(6, 0))
        self._refresh_custom()

        bottom = tk.Frame(self, pady=8)
        bottom.pack(fill="x")
        tk.Button(bottom, text="确定", width=9, command=self._ok).pack(side="right", padx=6)
        tk.Button(bottom, text="取消", width=9,
                  command=self.destroy).pack(side="right")
        # 位置跟着面板走，但别跑到屏幕外（面板贴右边缘时尤其容易）
        px, py = master.winfo_rootx() + 30, master.winfo_rooty() + 60
        self.update_idletasks()
        dw, dh = max(self.winfo_reqwidth(), 640), self.winfo_reqheight()
        px = max(10, min(px, self.winfo_screenwidth() - dw - 10))
        py = max(10, min(py, self.winfo_screenheight() - dh - 40))
        self.geometry("+%d+%d" % (px, py))

    def _refresh_custom(self):
        self.listbox.delete(0, "end")
        for s in self.custom:
            self.listbox.insert("end", "%s  %s" % (s.get("name") or "自定义", s.get("url")))

    def _add(self):
        name = self.e_name.get().strip() or "自定义"
        url = self.e_url.get().strip()
        if not url.lower().startswith(("http://", "https://")):
            messagebox.showinfo(APP_NAME, "请填完整的 RSS 地址（http:// 或 https://）",
                                parent=self)
            return
        self.custom.append({"name": name, "url": url})
        self.e_name.delete(0, "end")
        self.e_url.delete(0, "end")
        self._refresh_custom()

    def _del(self):
        sel = list(self.listbox.curselection())
        for i in reversed(sel):
            if 0 <= i < len(self.custom):
                self.custom.pop(i)
        self._refresh_custom()

    def _ok(self):
        out = []
        for s in NEWS_SOURCES:
            key = s.get("lid") or s.get("kind") or s["name"]
            if self.vars.get(key) and self.vars[key].get():
                item = dict(s)
                if item.get("kind") == "local":
                    item["region"] = (self.region.get() or "北京").strip()
                out.append(item)
        out.extend(self.custom)
        if not out:
            messagebox.showinfo(APP_NAME, "至少选一个新闻源。", parent=self)
            return
        self.result = out
        self.destroy()


class QuoteDialog(tk.Toplevel):
    """添加股票或基金：填代码，试取一次数据，能取到就加进自选。"""

    def __init__(self, master, current):
        super().__init__(master)
        self.title("添加股票 / 基金")
        float_dialog(self, master)
        self.resizable(False, False)
        self.result = None
        self.codes = list(current)
        self.kind = tk.StringVar(value="股票")

        body = tk.Frame(self, padx=14, pady=12)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="代码", font=("Microsoft YaHei", 9)).grid(row=0, column=0,
                                                                     sticky="e")
        self.e_code = tk.Entry(body, width=18, font=("Microsoft YaHei", 10))
        self.e_code.grid(row=0, column=1, sticky="w", padx=6)
        tk.Button(body, text="搜索", width=6, font=("Microsoft YaHei", 8),
                  command=self._search).grid(row=0, column=2, sticky="w")
        f = tk.Frame(body)
        f.grid(row=1, column=0, columnspan=2, sticky="w", pady=6)
        for text in ("股票", "基金"):
            tk.Radiobutton(f, text=text, value=text, variable=self.kind).pack(side="left",
                                                                              padx=(0, 10))
        tk.Label(body, text="股票：600519、01810.HK、AAPL，也可直接输名称搜索；基金：000001",
                 fg="#666666", font=("Microsoft YaHei", 8)).grid(
            row=2, column=0, columnspan=3, sticky="w")
        self.tip = tk.Label(body, text="", fg="#b03030", font=("Microsoft YaHei", 8))
        self.tip.grid(row=3, column=0, columnspan=3, sticky="w", pady=(2, 0))

        self.cands: list = []
        self.candbox = tk.Listbox(body, height=4, width=40, font=("Microsoft YaHei", 9))
        self.candbox.grid(row=4, column=0, columnspan=3, sticky="w", pady=(4, 0))
        self.candbox.bind("<Double-Button-1>", self._add_candidate)

        tk.Label(body, text="当前自选（双击可删除）", font=("Microsoft YaHei", 8),
                 fg="#555555").grid(row=5, column=0, columnspan=3, sticky="w", pady=(8, 2))
        self.listbox = tk.Listbox(body, height=6, width=40, font=("Microsoft YaHei", 9))
        self.listbox.grid(row=6, column=0, columnspan=3, sticky="w")
        self.listbox.bind("<Double-Button-1>", lambda e: self._remove())
        self._refresh()

        bottom = tk.Frame(self, pady=8)
        bottom.pack(fill="x")
        tk.Button(bottom, text="添加", width=8, command=self._add).pack(side="right",
                                                                        padx=6)
        tk.Button(bottom, text="关闭", width=8,
                  command=self._cancel).pack(side="right")
        self.e_code.bind("<Return>", lambda e: self._add())
        self.e_code.focus_set()
        self.geometry("+%d+%d" % (master.winfo_rootx() + 40, master.winfo_rooty() + 70))

    def _refresh(self):
        self.listbox.delete(0, "end")
        for c in self.codes:
            self.listbox.insert("end", c)

    def _remove(self):
        sel = list(self.listbox.curselection())
        for i in reversed(sel):
            if 0 <= i < len(self.codes):
                self.codes.pop(i)
        self._refresh()

    def _add(self):
        raw = self.e_code.get().strip()
        if not raw:
            return
        if self.kind.get() == "基金":
            code = raw.lower().replace("f:", "").strip()
            if re.search(r"[\u4e00-\u9fff]", code):
                self.tip.configure(text="基金请输 6 位数字代码", fg="#b03030")
                return
            if self._commit("f:" + code):
                self.e_code.delete(0, "end")
                self.e_code.focus_set()
            return
        if re.search(r"[\u4e00-\u9fff]", raw) or " " in raw or "/" in raw:
            self._search()
            return
        key = norm_symbol(raw)
        if self._commit(key):
            self.e_code.delete(0, "end")
            self.e_code.focus_set()

    def _search(self):
        """按名称/拼音/代码搜，结果列在下面，双击加入自选。"""
        kw = self.e_code.get().strip()
        if not kw:
            return
        self.tip.configure(text="正在搜索…", fg="#555555")
        self.update_idletasks()
        try:
            res = suggest_symbols(kw)
        except Exception as exc:                  # noqa: BLE001
            self.tip.configure(text="搜索失败：%s" % str(exc)[:40], fg="#b03030")
            return
        self.cands = res
        self.candbox.delete(0, "end")
        for name, sym in res:
            self.candbox.insert("end", "%s    %s" % (name, sym))
        if res:
            self.tip.configure(text="搜到 %d 个，双击下面一行加入" % len(res), fg="#555555")
        else:
            self.tip.configure(text="没搜到，试试完整代码（如 600519、01810.HK）", fg="#b03030")

    def _add_candidate(self, event=None):
        sel = self.candbox.curselection()
        if not sel:
            return
        i = sel[0]
        if 0 <= i < len(self.cands):
            self._commit(self.cands[i][1])

    def _commit(self, key: str) -> bool:
        """校验并加入自选，成功返回 True。"""
        self.tip.configure(text="正在检查…", fg="#555555")
        self.update_idletasks()
        try:
            if key.startswith("f:"):
                row = _fund_row(key[2:])
            else:
                row = _stock_row(key)
        except Exception as exc:                  # noqa: BLE001
            self.tip.configure(text="没取到数据：%s" % str(exc)[:40], fg="#b03030")
            return False
        if key in self.codes:
            self.tip.configure(text="已经在自选里了：%s" % row[0], fg="#555555")
            return False
        self.codes.append(key)
        self._refresh()
        self.tip.configure(text="已添加 %s（%s）" % (row[0], key), fg="#1a7f37")
        return True

    def _cancel(self):
        self.result = self.codes
        self.destroy()


class MarketDialog(tk.Toplevel):
    """商品栏显示哪些品种。"""

    def __init__(self, master, current, province="jilin"):
        super().__init__(master)
        self.title("选择品种")
        float_dialog(self, master)
        self.resizable(False, False)
        self.result = None
        self.province = province or "jilin"
        self.vars = {}
        body = tk.Frame(self, padx=14, pady=12)
        body.pack(fill="both", expand=True)
        prow = tk.Frame(body)
        prow.pack(fill="x", pady=(0, 8))
        tk.Label(prow, text="油价省份：", font=("Microsoft YaHei", 9)).pack(side="left")
        prov_names = [p[0] for p in OIL_PROVINCES]
        cur_name = {s: n for n, s in OIL_PROVINCES}.get(self.province, prov_names[0])
        self.prov_var = tk.StringVar(value=cur_name)
        om = tk.OptionMenu(prow, self.prov_var, *prov_names)
        om.config(font=("Microsoft YaHei", 9), width=6)
        om.pack(side="left")
        tk.Label(body, text="勾选要显示的品种", font=("Microsoft YaHei", 9, "bold"),
                 anchor="w").pack(anchor="w")
        for item in MARKET_ITEMS:
            v = tk.BooleanVar(value=(item["key"] in current))
            self.vars[item["key"]] = v
            tk.Checkbutton(body, text="%s（%s）" % (item["name"], item["unit"]),
                           variable=v, font=("Microsoft YaHei", 9)).pack(anchor="w")
        bottom = tk.Frame(self, pady=8)
        bottom.pack(fill="x")
        tk.Button(bottom, text="确定", width=9, command=self._ok).pack(side="right", padx=6)
        tk.Button(bottom, text="取消", width=9,
                  command=self.destroy).pack(side="right")
        self.geometry("+%d+%d" % (master.winfo_rootx() + 40, master.winfo_rooty() + 70))

    def _ok(self):
        out = [k for k, v in self.vars.items() if v.get()]
        if not out:
            messagebox.showinfo(APP_NAME, "至少选一个品种。", parent=self)
            return
        self.result = out
        try:
            self.province = {n: s for n, s in OIL_PROVINCES}.get(
                self.prov_var.get(), self.province)
        except Exception:
            pass
        self.destroy()


# ---------- 各个面板 ----------
class NewsPanel(InfoPanel):
    kind = "news"
    INTERVAL = 300000

    def fetch(self) -> list:
        srcs = _effective_sources(self.spec)
        def one(s):
            kind = s.get("kind") or ""
            if s.get("url"):
                return _rss_news(str(s["url"]))
            if kind == "weibo":
                return _weibo_hot()
            if kind == "douyin":
                return _douyin_hot()
            if kind == "github":
                return _github_hot()
            if kind == "ai":
                return _ai_news()
            if kind == "local":
                return _local_news(str(s.get("region") or "北京"))
            return _sina_news(str(s.get("lid") or "2509"))

        from concurrent.futures import ThreadPoolExecutor, wait as _wait
        got_map, errs = {}, []
        ex = ThreadPoolExecutor(max_workers=max(1, min(6, len(srcs))))
        futs = {ex.submit(one, s): i for i, s in enumerate(srcs)}
        # 并发等：以前逐个 result(timeout=12)，5 个源最坏要等 60 秒才出结果
        done, pending = _wait(list(futs), timeout=13)
        for fu in done:
            i = futs[fu]
            try:
                got_map[i] = fu.result(timeout=0) or []
            except Exception as exc:              # noqa: BLE001
                errs.append("%s(%s)" % (srcs[i].get("name") or "源",
                                        str(exc)[:24]))
        for fu in pending:
            i = futs[fu]
            errs.append("%s(超时)" % (srcs[i].get("name") or "源"))
        ex.shutdown(wait=False, cancel_futures=True)

        rows = []
        seen = set()
        for i in sorted(got_map):
            items = got_map[i][:15]
            if not items:
                continue
            # 每个源前面插一行分组标题：不然「GitHub 热门」这种排在列表第 46 位，
            # 用户根本不知道下面还有内容
            rows.append(("%s · %d 条" % (srcs[i].get("name") or "新闻", len(items)),
                         "", (120, 132, 148, 220), "", (120, 132, 148, 220), "head"))
            for title, link in items:
                if title in seen:
                    continue
                seen.add(title)
                rows.append((title, "", (234, 240, 248, 240), link))
            if len(rows) >= 90:
                break
        if not rows:
            raise RuntimeError("；".join(errs)[:52] or "新闻源没有返回内容")
        return rows

    def status_prefix(self) -> str:
        n = len(_effective_sources(self.spec))
        return "%d 条 · %d 个源" % (len(self.rows), n)


# ---------- 影视栏 ----------
# 所有分组（含内置六个）都写成“源”对象，放在面板的 srcs 列表里，
# 由「管理影视源」统一增删改：
#   {"name": 分组名, "type": 类型, "arg": 参数, "on": 是否启用, "mode": 排序}
#   type: maoyan | douban | bili | iqiyi | tencent | youku | rss
MOVIE_HEAD_COL = (126, 168, 214, 235)
MOVIE_NAME_COL = (234, 240, 248, 240)
MOVIE_RATE_COL = (238, 182, 96, 238)
MOVIE_YEARS = 2                          # 只看最近两年上映/更新的
MOVIE_ROWS_FILE = "movie_rows.json"
MOVIE_BID = "bid=rY9dKp2LmQ8"            # 豆瓣匿名 cookie，不带会被判异常请求
MOVIE_MAOYAN_URL = "https://piaofang.maoyan.com/dashboard-ajax/movie"
# 猫眼榜里混着演唱会、曲艺、话剧，不是“剧荒”要找的片子，直接跳过
MOVIE_SKIP_WORDS = ("演唱会", "音乐会", "演奏会", "脱口秀", "相声", "话剧", "歌剧", "戏曲")
_MOVIE_GUARD = threading.Lock()
_MOVIE_LAST = [0.0]
MOVIE_GAP = 0.15                         # 两次豆瓣请求之间的最小间隔（秒）

# 源类型 → (界面上显示的名字, 参数怎么填)
MOVIE_SRC_TYPES = [
    ("maoyan", "猫眼实时票房（电影）", "不用填"),
    ("douban", "豆瓣榜单（电影/剧集）", '标签，如“国产剧”“美剧”“电影”“Netflix”，多个用竖线分隔'),
    ("bili", "B站排行榜", "分区号，0=全站 11=电视剧 23=电影 13=番剧 4=国创"),
    ("biliup", "B站 UP 主视频", "UP 主的 mid 或空间链接，如 546195"),
    ("iqiyi", "爱奇艺", "频道号，2=电视剧 1=电影 4=动漫 6=综艺"),
    ("tencent", "腾讯视频", "tv / movie / variety"),
    ("youku", "优酷", "tv / movie"),
    ("url", "网页链接（任意影视站）", "列表页地址，如 https://www.4kcz.com/；"
                                    "脚本异步加载的站也支持，会自动开浏览器渲染（首次慢些）"),
    ("rss", "订阅地址（RSS/Atom）", "RSS 地址；YouTube 频道可直接填 UC 开头的频道号"),
]

# 内置六个分组：第一次打开时写进配置，之后可以在「管理影视源」里改
MOVIE_DEFAULT_SRCS = [
    {"name": "正在热映 · 票房榜", "type": "maoyan", "arg": "", "on": True},
    {"name": "最近热门电影", "type": "douban", "arg": "电影", "on": True},
    {"name": "国产电视剧", "type": "douban", "arg": "国产剧", "on": True},
    {"name": "Netflix 原创剧", "type": "douban", "arg": "Netflix", "on": True,
     "mode": "new"},
    {"name": "美剧", "type": "douban", "arg": "美剧", "on": True},
    {"name": "日韩剧", "type": "douban", "arg": "日剧|韩剧", "on": True},
    # 平台源先默认关着，怕列表太长；在「管理影视源」里点一下启用就能看
    {"name": "爱奇艺热播剧", "type": "iqiyi", "arg": "2", "on": False},
    {"name": "腾讯视频热播", "type": "tencent", "arg": "tv", "on": False},
    {"name": "优酷热播剧", "type": "youku", "arg": "tv", "on": False},
    # UP 主示例：填上 mid 就能用，默认关着
    {"name": "B站 UP主（示例）", "type": "biliup", "arg": "546195", "on": False},
]

# 订阅地址的现成示例：(按钮名, 类型, 参数)，点一下两样都填好
MOVIE_RSS_EXAMPLES = [
    ("B站 UP主（填 mid）", "biliup", "546195"),
    ("B站 UP主（空间链接）", "biliup", "https://space.bilibili.com/546195"),
    ("YouTube 频道号", "rss", "UC_x5XG1OV2P6uZZ5FSM9Ttw"),
    ("YouTube 频道地址", "rss",
     "https://www.youtube.com/feeds/videos.xml?channel_id=UC_x5XG1OV2P6uZZ5FSM9Ttw"),
    ("少数派（普通 RSS）", "rss", "https://sspai.com/feed"),
    ("网页：Netflix 官方榜（香港）", "url", "https://top10.netflix.com/hong-kong"),
    ("网页：Netflix 香港（需登录才出片单）", "url", "https://www.netflix.com/hk/"),
    ("网页：优酷剧集频道", "url", "https://www.youku.com/channel/webtv"),
    ("任意站点 RSS", "rss", "https://example.com/feed.xml"),
]


def _douban_get(url: str, referer: str = "https://m.douban.com/tv/",
                timeout: int = 8) -> bytes:
    """所有豆瓣请求都从这里走：全局限速 + 撞到限流时退一次再试。"""
    last = ""
    for attempt in range(2):
        with _MOVIE_GUARD:
            wait = MOVIE_GAP - (time.time() - _MOVIE_LAST[0])
            if wait > 0:
                time.sleep(wait)
            _MOVIE_LAST[0] = time.time()
        try:
            return _http_get(url, {"Referer": referer, "Cookie": MOVIE_BID},
                             timeout=timeout)
        except Exception as exc:              # noqa: BLE001
            last = str(exc)[:30]
        time.sleep(1.2 + attempt * 1.2)
    raise RuntimeError(last or "豆瓣没有响应")


def _douban_cards(path: str, tags: str, count: int = 60) -> list:
    """豆瓣移动榜单（rexxar），返回 [(片名, 评分, 链接, id, [主演], 年份)]。

    card_subtitle 形如「2026 / 中国大陆 / 剧情 家庭 / 蓝鸿春 / 李思潼 王彦桐」，
    最后一段是主演，第一段是年份。
    """
    from urllib.parse import quote as _q
    url = ("https://m.douban.com/rexxar/api/v2/%s/recommend?refresh=0&start=0"
           "&count=%d&selected_categories=%%7B%%7D&uncollect=false&tags=%s"
           % (path, count, _q(tags)))
    referer = "https://m.douban.com/tv/" if path == "tv" else "https://m.douban.com/movie/"
    data = json.loads(_douban_get(url, referer, timeout=10).decode("utf-8", "ignore"))
    out = []
    for it in (data.get("items") or []):
        title = (it.get("title") or "").strip()
        if not title:
            continue
        val = (it.get("rating") or {}).get("value")
        rate = ("%.1f" % float(val)) if val else ""
        if rate in ("0.0", ""):
            rate = ""
        sub = (it.get("card_subtitle") or "").strip()
        parts = [p.strip() for p in sub.split("/")]
        year = parts[0][:4] if parts and parts[0][:4].isdigit() else ""
        casts = [c for c in (parts[-1].split() if len(parts) > 1 else []) if c][:2]
        sid = str(it.get("id") or "")
        link = ("https://movie.douban.com/subject/%s/" % sid) if sid else ""
        out.append((title, rate, link, sid, casts, year))
    return out


def _douban_recent(tags: str, limit: int = 20, sort: str = "S") -> list:
    """PC 端检索接口（备用），返回 [(片名, 评分, 链接, id, [主演], "")]。"""
    from urllib.parse import quote as _q
    url = ("https://movie.douban.com/j/new_search_subjects?sort=%s&range=0,10"
           "&tags=%s&start=0" % (sort, _q(tags)))
    raw = _douban_get(url, "https://movie.douban.com/explore")
    data = json.loads(raw.decode("utf-8", "ignore"))
    if data.get("r") == 1:
        raise RuntimeError((data.get("msg") or "豆瓣拒绝访问")[:30])
    out = []
    for it in (data.get("data") or [])[:limit]:
        name = (it.get("title") or "").strip()
        if not name:
            continue
        casts = [c for c in (it.get("casts") or []) if c][:2]
        out.append((name, (it.get("rate") or "").strip(), it.get("url") or "",
                    str(it.get("id") or ""), casts, ""))
    return out


def _maoyan_stars() -> dict:
    """猫眼移动端在映片单：片名 → (猫眼评分, [主演])。票房榜不给演员，这里补上。"""
    raw = _http_get("https://m.maoyan.com/ajax/movieOnInfoList?token=",
                    {"Referer": "https://m.maoyan.com/",
                     "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                                    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/16.0 "
                                    "Mobile/15E148 Safari/604.1")}, timeout=8)
    data = json.loads(raw.decode("utf-8", "ignore"))
    out = {}
    for m in (data.get("movieList") or []):
        name = (m.get("nm") or "").strip()
        if not name:
            continue
        sc = m.get("sc")
        sc = ("%s" % sc) if isinstance(sc, (int, float)) and sc else ""
        stars = [s for s in (m.get("star") or "").split(",") if s.strip()][:2]
        out[name] = (sc, stars)
    return out


def _maoyan_playing(limit: int = 10) -> list:
    """猫眼专业版实时票房榜 + 移动端主演，返回 [(片名, 票房, 链接, 上映信息, 猫眼评分, [主演])]。

    排序就是真实票房，不是豆瓣评分——电影到底热不热，看票房最直接。
    """
    raw = _http_get(MOVIE_MAOYAN_URL,
                    {"Referer": "https://piaofang.maoyan.com/dashboard"}, timeout=8)
    data = json.loads(raw.decode("utf-8", "ignore"))
    try:
        stars = _maoyan_stars()
    except Exception:                          # noqa: BLE001
        stars = {}
    out = []
    for m in ((data.get("movieList") or {}).get("list") or []):
        info = m.get("movieInfo") or {}
        name = (info.get("movieName") or "").strip()
        if not name or any(w in name for w in MOVIE_SKIP_WORDS):
            continue
        mid = info.get("movieId")
        sc, cast = stars.get(name, ("", []))
        out.append((name,
                    (m.get("sumBoxDesc") or "").strip() or
                    "%s%s" % ((m.get("boxSplitUnit") or {}).get("num", ""),
                              (m.get("boxSplitUnit") or {}).get("unit", "")),
                    ("https://piaofang.maoyan.com/movie/%s" % mid) if mid else "",
                    (info.get("releaseInfo") or "").strip(), sc, cast))
        if len(out) >= limit:
            break
    return out


def _fmt_num(n) -> str:
    try:
        n = float(n)
    except (TypeError, ValueError):
        return ""
    if n >= 1e8:
        return "%.1f亿" % (n / 1e8)
    if n >= 1e4:
        return "%.1f万" % (n / 1e4)
    return "%d" % n


# ---------- 各平台抓取 ----------
BILI_RID_NAMES = {"0": "全站", "11": "电视剧", "23": "电影", "4": "国创",
                  "13": "番剧", "1": "动画", "5": "综艺", "177": "纪录片"}


def _bili_rank(rid: str = "0", limit: int = 12) -> list:
    """B站排行榜，返回 [(标题, 播放量, UP主, 链接)]。

    B站风控只认完整的浏览器请求头：UA 写短了会直接回 -352。
    """
    url = "https://api.bilibili.com/x/web-interface/ranking/v2?rid=%s&type=all" % (rid or "0")
    raw = _http_get(url, {"Referer": "https://www.bilibili.com/",
                          "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                         "AppleWebKit/537.36 (KHTML, like Gecko) "
                                         "Chrome/131.0.0.0 Safari/537.36"),
                          "Accept": "application/json, text/plain, */*",
                          "Accept-Language": "zh-CN,zh;q=0.9"}, timeout=10)
    data = json.loads(raw.decode("utf-8", "ignore"))
    if data.get("code") not in (0, None):
        raise RuntimeError("B站接口 %s" % data.get("code"))
    out = []
    for it in ((data.get("data") or {}).get("list") or [])[:limit]:
        title = (it.get("title") or "").strip()
        if not title:
            continue
        bv = it.get("bvid") or ""
        up = (it.get("owner") or {}).get("name") or ""
        view = _fmt_num((it.get("stat") or {}).get("view"))
        link = ("https://www.bilibili.com/video/" + bv) if bv else ""
        out.append((title, view, up, link))
    return out


def _iqiyi_rows(channel: str = "2", limit: int = 12) -> list:
    """爱奇艺推荐榜单（官方 pcw-api），返回 [(剧名, 集数, 主演/简介, 链接)]。"""
    url = ("https://pcw-api.iqiyi.com/search/recommend/list?channel_id=%s"
           "&data_type=1&mode=11&page_id=1&ret_num=30" % (channel or "2"))
    raw = _http_get(url, {"Referer": "https://www.iqiyi.com/",
                          "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                         "AppleWebKit/537.36 (KHTML, like Gecko) "
                                         "Chrome/131.0.0.0 Safari/537.36")}, timeout=10)
    data = json.loads(raw.decode("utf-8", "ignore"))
    if data.get("code") not in ("A00000", 0, None):
        raise RuntimeError("爱奇艺接口 %s" % data.get("code"))
    out = []
    for it in ((data.get("data") or {}).get("list") or [])[:limit]:
        name = (it.get("name") or "").strip()
        if not name:
            continue
        # people 是 {"main_charactor": [{"id":…,"name":"…"}, …]}，不是字符串
        people = it.get("people") or {}
        cast = []
        if isinstance(people, dict):
            for p in (people.get("main_charactor") or []):
                if isinstance(p, dict) and p.get("name"):
                    cast.append(str(p["name"]))
        elif isinstance(people, str):
            cast = [people]
        info = []
        cnt = it.get("videoCount")
        if isinstance(cnt, int) and cnt > 0:
            info.append("%d集" % cnt)
        if it.get("period"):
            info.append(str(it["period"]))
        if cast:
            info.append("、".join(cast))
        if not cast:
            desc = str(it.get("description") or "").replace("\n", " ").strip()
            if desc:
                info.append(desc[:22])
        link = "https://so.iqiyi.com/so/q_" + name
        out.append((name, "/".join(info[:1]), " · ".join(info[1:]), link))
    return out


JUNK_TITLE = ("更新", "热播", "广告", "正在", "首播", "预告", "花絮", "看点",
              "专访", "直播", "特辑", "会员", "推荐", "更多", "全部", "排序",
              "首页", "打开APP", "下载", "登录", "搜索", "排行", "我的",
              "电视剧", "电影", "综艺", "动漫", "少儿", "教育", "生活",
              "游戏", "体育", "纪录片", "知识", "音乐", "VIP",
              "优酷", "剧集", "资讯", "片库", "专题", "客户端", "关于",
              "财经", "娱乐", "科技", "汽车", "搞笑", "情感", "三农", "美食",
              "旅游", "时尚", "母婴", "健康", "文化", "军事", "历史", "公益", "电竞",
              "体育赛事", "直播回看")
# 腾讯/优酷首页是"剧+综艺+少儿"混排，剧荒的人不想看佩奇和跑男
JUNK_KIND = ("佩奇", "海绵宝宝", "乐高", "熊出没", "柯南", "奥特曼", "汪汪队",
             "幻影忍者", "猪猪侠", "喜羊羊", "奶龙", "宝宝巴士", "巴啦啦",
             "奔跑吧", "极限挑战", "王牌对王牌", "脱口秀", "披荆斩棘", "乘风破浪",
             "天赐的声音", "好声音", "向往的生活", "中餐厅", "歌手", "晚会",
             "演唱会", "精彩片段", "合集")


def _site_titles(url: str, referer: str, limit: int = 12) -> list:
    """从移动端首页 HTML 里捞「剧名」（腾讯/优酷没有可用接口，只能这样）。"""
    raw = _http_get(url, {"Referer": referer,
                          "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like "
                                         "Mac OS X) AppleWebKit/605.1.15 (KHTML, like Gecko) "
                                         "Version/16.0 Mobile/15E148 Safari/604.1")},
                    timeout=12).decode("utf-8", "ignore")
    names = re.findall(r'"title":"([^"]{2,30})"', raw)
    out, seen = [], set()
    for n in names:
        n = n.split("·")[0].strip()
        if len(n) < 2 or n in seen:
            continue
        # 首页混着短剧片段、娱乐八卦，只留像剧名的（句子里有标点的一律丢）
        if any(j in n for j in JUNK_TITLE):
            continue
        if any(j in n for j in JUNK_KIND):
            continue
        # “00年度狠剧”“必看神作”这类是宣传语，不是剧名
        if re.search(r"\d{2}年度|狠剧|爽剧|神作|必看|上头|热播|更新至", n):
            continue
        if len(n) > 9:
            continue
        if any(ch in n for ch in "！？!?，,、。；;：:“”\"·（）()…~～"):
            continue
        if any(ord(ch) > 0x1F000 for ch in n):
            continue
            continue
        seen.add(n)
        out.append(n)
        if len(out) >= limit:
            break
    return out


def _tencent_cast(cid: str) -> list:
    """腾讯自己的演员接口：node.video.qq.com/x/api/float_vinfo2?cid=，返回 nam 里的名单。"""
    if not cid:
        return []
    raw = _http_get("https://node.video.qq.com/x/api/float_vinfo2?cid=%s" % cid,
                    {"Referer": "https://v.qq.com/",
                     "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                    "AppleWebKit/537.36 (KHTML, like Gecko) "
                                    "Chrome/131.0.0.0 Safari/537.36")}, timeout=8)
    data = json.loads(raw.decode("utf-8", "ignore")) or {}
    for group in (data.get("nam") or []):
        names = [str(x).strip() for x in (group or []) if str(x).strip()]
        if names:
            return names[:4]
    return []


def _tencent_rows(mode: str = "tv", limit: int = 12) -> list:
    """腾讯视频热播：剧名 + 更新情况 + 主演（主演来自腾讯自己的接口，不走豆瓣）。"""
    raw = _http_get("https://m.v.qq.com/index.html",
                    {"Referer": "https://m.v.qq.com/",
                     "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                                    "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                                    "Version/16.0 Mobile/15E148 Safari/604.1")},
                    timeout=14).decode("utf-8", "ignore")
    items, seen = [], set()
    for m in re.finditer(r'"cid":"([0-9a-zA-Z]{6,})","vid":"[^"]*","pid":"[^"]*",'
                         r'"type":"\d+","title":"([^"]+)"', raw):
        cid, title = m.group(1), m.group(2).split("·")[0].strip()
        if len(title) < 2 or title in seen:
            continue
        if any(j in title for j in JUNK_TITLE) or any(j in title for j in JUNK_KIND):
            continue
        if any(ch in title for ch in "！？!?，,、。；;：:“”\"（）()…~～"):
            continue
        tail = raw[m.end():m.end() + 220]
        tm = re.search(r'"timelong":"([^"]{1,16})"', tail)
        upd = tm.group(1) if tm else ""
        seen.add(title)
        items.append((cid, title, upd))
        if len(items) >= limit:
            break
    if not items:
        names = _site_titles("https://m.v.qq.com/index.html", "https://m.v.qq.com/",
                             max(40, limit))
        if not names:
            raise RuntimeError("腾讯没解析到剧名")
        return [(n, "", "", "https://v.qq.com/x/search/?q=" + n) for n in names[:limit]]

    casts, need = {}, []
    cache0 = _cast_load()
    for cid, title, _u in items:
        hit = cache0.get(title) or {}
        if hit.get("cast") and not hit.get("miss"):
            casts[title] = "、".join(hit["cast"])
        else:
            need.append((cid, title))
    if need:
        from concurrent.futures import ThreadPoolExecutor, wait as _wait
        ex = ThreadPoolExecutor(max_workers=7)
        try:
            futs = {ex.submit(_tencent_cast, cid): title for cid, title in need}
            done, _pending = _wait(list(futs), timeout=9)
            for fu in done:
                try:
                    casts[futs[fu]] = "、".join(fu.result(timeout=0))
                except Exception:              # noqa: BLE001
                    casts[futs[fu]] = ""
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    out = [(title, upd, casts.get(title, ""), "https://v.qq.com/x/cover/%s.html" % cid)
           for cid, title, upd in items]
    try:                                   # 腾讯接口一条要 8 秒，存下来下次刷新就不用再问
        cache = _cast_load()
        with _CAST_LOCK:
            for title, _u, cast in out:
                if cast:
                    cache[title] = {"rate": "", "cast": cast.split("、"),
                                    "url": "", "ts": int(time.time())}
        _cast_save()
    except Exception:                          # noqa: BLE001
        pass
    return _fill_cast(out, budget=0, do_sort=False)   # 演员已就位，只借用缓存兜底


def _iqiyi_cast(name: str) -> str:
    """拿片名去爱奇艺搜索接口要主演：star 字段是「许凯;刘奕铁;王子璇」。"""
    if not name:
        return ""
    try:
        raw = _http_get("https://search.video.iqiyi.com/o?if=html5&key=%s&pageNum=1&pageSize=6"
                        % urllib.parse.quote(name),
                        {"Referer": "https://so.iqiyi.com/",
                         "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                        "AppleWebKit/537.36 (KHTML, like Gecko) "
                                        "Chrome/131.0.0.0 Safari/537.36")}, timeout=10)
        data = json.loads(raw.decode("utf-8", "ignore")) or {}
        docs = ((data.get("data") or {}).get("docinfos") or [])
    except Exception:                          # noqa: BLE001
        return ""
    best = ""
    for doc in docs:
        info = doc.get("albumDocInfo") or {}
        title = str(info.get("albumTitle") or "").strip()
        star = str(info.get("star") or "").strip()
        if not star:
            continue
        names = [x.strip() for x in star.split(";") if x.strip()][:4]
        if not names:
            continue
        if title == name:
            return "、".join(names)
        if not best and (name in title or title in name):
            best = "、".join(names)
    return best


def _cast_by_title(names: list, workers: int = 6) -> dict:
    """按片名批量要主演（爱奇艺搜索），带着缓存，一次刷新只补没查过的。"""
    cache = _cast_load()
    todo, got = [], {}
    for n in names:
        hit = cache.get(_base_title(n)) or {}
        if hit.get("cast") and not hit.get("miss"):
            got[n] = "、".join(hit["cast"])
        else:
            todo.append(n)
    if todo:
        from concurrent.futures import ThreadPoolExecutor, wait as _wait
        ex = ThreadPoolExecutor(max_workers=workers)
        try:
            futs = {ex.submit(_iqiyi_cast, n): n for n in todo}
            done, _pending = _wait(list(futs), timeout=14)
            for fu in done:
                n = futs[fu]
                try:
                    cast = fu.result(timeout=0)
                except Exception:              # noqa: BLE001
                    cast = ""
                got[n] = cast
                with _CAST_LOCK:
                    if cast:
                        cache[_base_title(n)] = {"rate": "", "url": "",
                                                 "cast": cast.split("、"),
                                                 "ts": int(time.time())}
                    else:                  # 没查到记一笔，半小时内不重复问，免得每次都慢
                        cache[_base_title(n)] = {"miss": 1, "ts": int(time.time())}
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        _cast_save()
    return got


def _youku_rows(mode: str = "tv", limit: int = 12) -> list:
    # PC 频道页比移动首页干净得多：移动首页混着“亲子”“电竞”这些栏目名
    page = {"movie": "https://www.youku.com/channel/webmovie"}.get(
        mode or "tv", "https://www.youku.com/channel/webtv")
    names = _site_titles(page, "https://www.youku.com/", max(40, limit))
    rows = [(n, "", "", "https://so.youku.com/search_video/q_" + n) for n in names[:limit]]
    if not rows:
        raise RuntimeError("优酷没解析到剧名")
    # 优酷自己的页面/接口都不吐演员，改按片名去爱奇艺的搜索接口要主演
    # （同一个片子在爱奇艺基本都有条目，star 字段直接是「许凯;刘奕铁;…」）
    got = _cast_by_title([r[0] for r in rows])
    out = [(n, r, got.get(n, ""), l) for n, r, _e, l in rows]
    return _fill_cast(out, budget=0)       # 只套缓存，不再额外问豆瓣


# ---------- 豆瓣补主演 / 通用网页源 ----------
_CAST_MEM = {}
_CAST_FILE = CONFIG_DIR / "movie_cast.json"
_CAST_TTL = 14 * 86400
_CAST_MISS_TTL = 1800                    # 查不到的半小时内不再问，免得把豆瓣问毛了
_CAST_LOCK = threading.Lock()
_CAST_GUARD = threading.Lock()
_CAST_LAST = [0.0]
_CAST_GAP = 0.35                          # 豆瓣建议接口一次问太多会被限流


def _cast_pace() -> None:
    with _CAST_GUARD:
        gap = _CAST_GAP - (time.time() - _CAST_LAST[0])
        if gap > 0:
            time.sleep(gap)
        _CAST_LAST[0] = time.time()


def _cast_load() -> dict:
    global _CAST_MEM
    if _CAST_MEM:
        return _CAST_MEM
    try:
        _CAST_MEM = json.loads(_CAST_FILE.read_text(encoding="utf-8")) or {}
    except Exception:                          # noqa: BLE001
        _CAST_MEM = {}
    return _CAST_MEM


def _cast_save() -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        _CAST_FILE.write_text(json.dumps(_CAST_MEM, ensure_ascii=False),
                              encoding="utf-8")
    except Exception:                          # noqa: BLE001
        pass


def _douban_cast_suggest(name: str):
    """备用路：subject_suggest + subject_abstract（会被 IP 限流，能通就用）。"""
    key = _base_title(name)
    try:
        raw = _douban_get("https://movie.douban.com/j/subject_suggest?q="
                          + urllib.parse.quote(key))
        cands = json.loads(raw.decode("utf-8", "ignore")) or []
    except Exception:                          # noqa: BLE001
        return None
    picked = None
    for c in cands:
        if c.get("type") in ("movie", "tv") and _base_title(c.get("title") or "") == key:
            picked = c
            break
    if picked is None:
        for c in cands:
            if c.get("type") in ("movie", "tv"):
                picked = c
                break
    if not picked or not picked.get("id"):
        return None
    try:
        raw = _douban_get("https://movie.douban.com/j/subject_abstract?subject_id=%s"
                          % picked["id"])
        sub = (json.loads(raw.decode("utf-8", "ignore")) or {}).get("subject") or {}
    except Exception:                          # noqa: BLE001
        return None
    rate = str(sub.get("rate") or "").strip()
    cast = [str(a).strip() for a in (sub.get("actors") or []) if str(a).strip()][:4]
    if not rate and not cast:
        return None
    return rate, cast, str(sub.get("url") or "").strip()


def _douban_cast(name: str):
    """按名字查豆瓣，拿 (评分, 主演, 豆瓣链接)。查不到返回 None。

    走 m.douban.com/rexxar 的搜索接口（和榜单同源，不会被 subject_suggest
    那条路的限流连坐），返回的 card_subtitle 形如
    「中国大陆 / 剧情 悬疑 / 导演名 / 演员1 演员2」，最后一段就是主演。
    """
    key = _base_title(name)
    cache = _cast_load()
    hit = cache.get(key)
    if hit:
        age = time.time() - float(hit.get("ts") or 0)
        if age < (_CAST_MISS_TTL if hit.get("miss") else _CAST_TTL):
            if hit.get("miss"):
                return None
            return hit.get("rate") or "", hit.get("cast") or [], hit.get("url") or ""
    try:
        _cast_pace()
        raw = _http_get("https://m.douban.com/rexxar/api/v2/search/subjects?q=%s&for_mobile=1"
                        % urllib.parse.quote(key),
                        {"Referer": "https://m.douban.com/",
                         "User-Agent": ("Mozilla/5.0 (iPhone; CPU iPhone OS 16_0 like Mac OS X) "
                                        "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                                        "Version/16.0 Mobile/15E148 Safari/604.1")},
                        timeout=10)
        data = json.loads(raw.decode("utf-8", "ignore")) or {}
        items = ((data.get("subjects") or {}).get("items") or [])
    except Exception:                          # noqa: BLE001
        items = []
    if not items:                              # rexxar 被拒/没命中，退回老接口再试一次
        got = _douban_cast_suggest(key)
        if got:
            rate, cast, url = got
            with _CAST_LOCK:
                cache[key] = {"rate": rate, "cast": cast, "url": url,
                              "ts": int(time.time())}
            return got
        return None
    picked = None
    for it in items:
        t = it.get("target") or {}
        if _base_title(t.get("title") or "") == key:
            picked = t
            break
    if picked is None and items:
        picked = (items[0].get("target") or None)
    if not picked or not picked.get("id"):
        with _CAST_LOCK:
            cache[key] = {"ts": int(time.time()), "miss": 1}
        return None
    rating = picked.get("rating") or {}
    val = float(rating.get("value") or 0)
    rate = ("%.1f" % val) if val > 0 else ""
    cast = []
    parts = [p.strip() for p in str(picked.get("card_subtitle") or "").split("/") if p.strip()]
    if len(parts) >= 2:
        cast = [x for x in re.split(r"\s+", parts[-1]) if 1 < len(x) <= 6][:4]
    url = "https://movie.douban.com/subject/%s/" % picked["id"]
    if not rate and not cast:
        with _CAST_LOCK:
            cache[key] = {"ts": int(time.time()), "miss": 1}
        return None
    with _CAST_LOCK:
        cache[key] = {"rate": rate, "cast": cast, "url": url, "ts": int(time.time())}
    return rate, cast, url


def _fill_cast(rows: list, budget: int = 8, do_sort: bool = True) -> list:
    """给只有剧名的源（腾讯/优酷）补豆瓣评分和主演。

    豆瓣建议接口连续问十几次会短暂限流（返回空列表），所以这里改成走同一个
    rexxar 搜索接口（和榜单同源，不会额外触发限流），一次一条；已有的评分/
    主演（比如腾讯自己接口给的）保留，不被空结果冲掉。缓存 movie_cast.json
    保留 14 天。
    """
    if not rows:
        return rows
    cache = _cast_load()
    todo = []
    for name, _r, cur, _l in rows:
        if not _base_title(name) in cache and name not in todo and not cur:
            todo.append(name)
    if todo:
        from concurrent.futures import ThreadPoolExecutor, wait as _wait
        ex = ThreadPoolExecutor(max_workers=3)
        try:
            futs = [ex.submit(_douban_cast, n) for n in todo[:budget]]
            _wait(futs, timeout=24)        # 结果直接落缓存，下面统一读缓存渲染
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
    cache = _cast_load()
    out = []
    for name, right, cur, link in rows:
        hit = cache.get(_base_title(name)) or {}
        rate = "" if hit.get("miss") else (hit.get("rate") or "")
        cast = "、".join(hit.get("cast") or []) or (cur or "")
        out.append((name, ("豆瓣 %s" % rate) if rate else right, cast,
                    (hit.get("url") or link) if rate else link))
    _cast_save()
    if do_sort:
        out.sort(key=lambda x: (-_rate_num(x[1]), x[0]))
    return out


# 网页源：这些是页脚/功能入口，不是片子
JUNK_NAV = ("登入", "登錄", "登录", "登陸", "注册", "註冊", "登出", "我的账户", "我的帳戶",
            "账户", "帳戶", "说明中心", "說明中心", "常见问题", "常見問題", "帮助中心", "幫助中心",
            "支援中心", "帮助", "幫助", "客服", "联系我们", "聯絡我們", "意见反馈", "意見反饋",
            "媒体中心", "媒體中心", "投资人", "投資人", "工作机会", "工作機會", "招聘", "加入我们",
            "兑换", "兌換", "礼卡", "禮卡", "购买礼卡", "使用条款", "使用條款", "服务条款",
            "隐私", "隱私", "法律声明", "法律聲明", "企业信息", "企業資訊", "Cookie 设定",
            "cookie", "Cookie", "观赏方式", "觀賞方式", "速度测试", "速度測試", "网站地图",
            "全部影片", "全部分類", "app", "App", "APP 下载", "下载客户端", "下载app",
            "login", "Login", "Sign In", "Sign up", "Sign Up", "Log in", "Log In",
            "Help", "FAQ", "Terms", "Privacy", "Jobs", "Careers", "Investor",
            "Media Center", "Contact", "Gift", "Redeem", "Cookie", "Legal", "Support")
JUNK_LINK = ("help.netflix.com", "ir.netflix.com", "jobs.netflix.com", "media.netflix.com",
             "/login", "/signup", "/youraccount", "/redeem", "/gift-cards", "/watch",
             "fast.com", "/legal/", "/termsofuse", "/privacy", "mailto:", "tel:")
# 影视站卡片上那些"全16集/更新至8集/4K/豆瓣8.2"的角标，不是片名
JUNK_LABEL_RE = re.compile(
    r"^(全\s*\d+\s*集|共\s*\d+\s*集|更新至?\s*\d+\s*集?|第\s*\d+\s*[集期话季]|"
    r"\d+\s*集(全)?|\d+\s*期|全\s*\d+\s*季|\d+\s*季|"
    r"HD|BD|TC|TS|4K|8K|1080P|2160P|高清|超清|蓝光|杜比|"
    r"已完结|连载中|更新中|完结|大结局|抢先看|预告|花絮|"
    r"VIP|会员|独播|热播|限免|免费|付费|点播|"
    r"\d+(\.\d+)?\s*分?)$", re.I)


def _is_netflix_bare(host: str, url: str) -> bool:
    """Netflix 未登录的首页/分类页只有页脚，没有片单，早点说清楚。"""
    h = (host or "").lower()
    if "netflix.com" not in h:
        return False
    path = urllib.parse.urlparse(url).path.strip("/")
    return path.count("/") <= 1


def _socks5_http_get(url: str, proxy: str, headers: dict, timeout: int = 14) -> bytes:
    """urllib 不支持 socks，这里手搓一个 SOCKS5 隧道发 GET（v2rayN 常常只开 socks 口）。"""
    for _hop in range(4):
        raw, code, loc = _socks5_once(url, proxy, headers, timeout)
        if code in (301, 302, 303, 307, 308) and loc:
            url = urllib.parse.urljoin(url, loc)
            continue
        if code != 200:
            raise RuntimeError("HTTP %s" % code)
        return raw
    raise RuntimeError("重定向太多次")


def _socks5_once(url: str, proxy: str, headers: dict, timeout: int = 14):
    import socket as _socket
    import ssl as _ssl
    p = urllib.parse.urlparse(proxy if "://" in proxy else "socks5://" + proxy)
    phost, pport = p.hostname or "127.0.0.1", int(p.port or 1080)
    u = urllib.parse.urlparse(url)
    host = u.hostname or ""
    port = u.port or (443 if u.scheme == "https" else 80)
    path = (u.path or "/") + (("?" + u.query) if u.query else "")
    s = _socket.create_connection((phost, pport), timeout=timeout)
    try:
        s.sendall(b"\x05\x01\x00")
        if s.recv(2) != b"\x05\x00":
            raise RuntimeError("代理拒绝握手（端口可能不是 socks5）")
        hb = host.encode("idna") if host.isascii() else host.encode()
        s.sendall(b"\x05\x01\x00\x03" + bytes([len(hb)]) + hb + port.to_bytes(2, "big"))
        rep = s.recv(4)
        if len(rep) < 2 or rep[1] != 0:
            raise RuntimeError("代理连不上目标站")
        at = rep[3] if len(rep) > 3 else 1
        if at == 1:
            s.recv(4)
        elif at == 3:
            n = s.recv(1)
            s.recv(n[0] if n else 0)
        else:
            s.recv(16)
        s.recv(2)
        if u.scheme == "https":
            s = _ssl.create_default_context().wrap_socket(s, server_hostname=host)
        lines = ["GET %s HTTP/1.1" % path, "Host: %s" % host, "Connection: close",
                 "Accept-Encoding: identity"]
        lines += ["%s: %s" % (k, v) for k, v in headers.items()]
        s.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        buf = b""
        while True:
            chunk = s.recv(65536)
            if not chunk:
                break
            buf += chunk
            if len(buf) > 4_000_000:
                break
    finally:
        try:
            s.close()
        except Exception:                      # noqa: BLE001
            pass
    head, _sep, body = buf.partition(b"\r\n\r\n")
    first = head.split(b"\r\n")[0].decode("latin-1", "ignore")
    try:
        code = int(first.split(" ")[1])
    except Exception:                          # noqa: BLE001
        code = 0
    loc = ""
    for line in head.split(b"\r\n"):
        if line.lower().startswith(b"location:"):
            loc = line.split(b":", 1)[1].strip().decode("latin-1", "ignore")
            break
    if code != 200:
        return buf, code, loc
    if b"chunked" in head.lower():
        out, rest = b"", body
        while True:
            line, _s, rest = rest.partition(b"\r\n")
            try:
                n = int(line.split(b";")[0].strip() or b"0", 16)
            except Exception:                  # noqa: BLE001
                break
            if n <= 0:
                break
            out += rest[:n]
            rest = rest[n + 2:]
        body = out
    return body, code, loc


_TUDUM_HOSTS = ("top10.netflix.com", "www.netflix.com/tudum", "netflix.com/tudum")
# 用户在 netflix.com/hk 这类地址里写的是国家码，Top10 官方榜用的是地名
_TUDUM_REGION = {"hk": "hong-kong", "tw": "taiwan", "jp": "japan", "kr": "south-korea",
                 "us": "united-states", "gb": "united-kingdom", "uk": "united-kingdom",
                 "ca": "canada", "au": "australia", "sg": "singapore", "th": "thailand",
                 "my": "malaysia", "ph": "philippines", "id": "indonesia", "in": "india",
                 "de": "germany", "fr": "france", "es": "spain", "it": "italy",
                 "br": "brazil", "mx": "mexico", "cn": "hong-kong", "mo": "hong-kong"}


def _decode_page(raw: bytes) -> str:
    """按页面自己声明的编码解码。国内老站大量是 GBK/GB2312，
    直接用 utf-8 硬解会得到一堆乱码片名。"""
    if not raw:
        return ""
    if raw[:3] == b"\xef\xbb\xbf":
        return raw[3:].decode("utf-8", "ignore")
    enc = ""
    head = raw[:4096].decode("latin-1", "ignore")
    m = re.search(r'charset=["\']?([\w-]+)', head, re.I)
    if m:
        enc = m.group(1).lower()
    if enc in ("gb2312", "gbk", "gb-2312"):
        enc = "gb18030"
    if enc and enc not in ("utf-8", "utf8"):
        try:
            txt = raw.decode(enc)
            if txt.count("\ufffd") < len(txt) // 200:
                return txt
        except Exception:                      # noqa: BLE001
            pass
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        pass
    for enc2 in ("gb18030", "big5", "utf-8"):
        try:
            return raw.decode(enc2, "ignore")
        except Exception:                      # noqa: BLE001
            continue
    return raw.decode("utf-8", "ignore")


def _get_text(url: str, proxy: str = "", timeout: int = 16) -> str:
    """统一取网页文本：支持 代理|网址，socks5 走手搓隧道。"""
    hdrs = {"User-Agent": BILI_UA,
            "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}
    if proxy and proxy.startswith("socks"):
        raw = _socks5_http_get(url, proxy, hdrs, timeout)
    elif proxy:
        opener = urllib.request.build_opener(
            urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
        req = urllib.request.Request(url, headers=hdrs)
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read()
    else:
        raw = _http_get(url, hdrs, timeout=timeout)
    return _decode_page(raw)


def _tudum_rows(url: str, proxy: str = "", limit: int = 20) -> list:
    """Netflix 官方 Top10（top10.netflix.com）：服务端渲染的表格，能直接读片名+名次。"""
    import html as _html
    from concurrent.futures import ThreadPoolExecutor
    pages = [url]
    low = url.lower()
    if "/tv" not in low and "/films" not in low:
        base = url.split("?")[0].rstrip("/")
        pages += [base + "/tv", base + "/films"]

    def grab(pu):
        try:
            return pu, _get_text_smart(pu, proxy)
        except Exception:                      # noqa: BLE001
            return pu, ""

    with ThreadPoolExecutor(max_workers=3) as ex:
        fetched = list(ex.map(grab, pages))
    out, seen = [], set()
    for pu, text in fetched:
        if not text:
            continue
        head = ""
        m = re.search(r"<title[^>]*>(.*?)</title>", text, re.S | re.I)
        if m:
            head = _html.unescape(re.sub(r"\s+", " ", m.group(1))).strip()
        kind = "电影" if ("Movies" in head or "/films" in pu.lower()) else "剧集"
        if "TV" in head or "/tv" in pu.lower():
            kind = "剧集"
        n = 0
        for cell in re.findall(r'<td[^>]*data-uia="top10-table-row-title"[^>]*>(.*?)</td>',
                               text, re.S | re.I):
            name = re.sub(r"<[^>]+>", " ", cell)
            name = _html.unescape(name)
            name = re.sub(r"\s+", " ", name).strip()
            name = re.sub(r"^0?(\d{1,2})\s*", r"\1. ", name)
            if not name or name in seen:
                continue
            seen.add(name)
            out.append(("%s %s" % (kind, name), "", "",
                        urllib.parse.urljoin(pu, "/" + pu.split("/", 3)[-1])))
            n += 1
            if n >= 10:
                break
        if len(out) >= limit:
            break
    if not out:
        raise RuntimeError("Netflix Top10 页面没解析出榜单（可能要挂代理）")
    return out[:limit]


def _port_open(host: str, port: int, to: float = 0.45) -> bool:
    import socket as _s
    try:
        c = _s.create_connection((host, port), to)
        c.close()
        return True
    except Exception:                          # noqa: BLE001
        return False


# 本机常见代理端口：直连被墙时按这个顺序自己试，用户不用手写前缀
_AUTO_PROXY_CANDS = ["socks5://127.0.0.1:10808", "http://127.0.0.1:10809",
                     "socks5://127.0.0.1:1080", "http://127.0.0.1:7890",
                     "socks5://127.0.0.1:7897", "http://127.0.0.1:1087"]
_AUTO_PROXY_HIT = {}
# 直连失败过的站点（慢站/被墙站），本次运行里直接走代理，别再白等 6 秒
_DIRECT_BAD = set()


def _guess_proxy(url: str, timeout: float = 8.0) -> str:
    """直连不通时，自动在本机找一个能用的代理（端口开就算，别在这里浪费 GET）。"""
    host = urllib.parse.urlparse(url).netloc
    if host in _AUTO_PROXY_HIT:
        return _AUTO_PROXY_HIT[host]
    for cand in _AUTO_PROXY_CANDS:
        p = urllib.parse.urlparse(cand)
        if _port_open(p.hostname, p.port or 80):
            _AUTO_PROXY_HIT[host] = cand
            return cand
    return ""


# 这些站国内基本直连不通，别白等 12 秒直连超时
_WALLED_HOSTS = ("netflix.com", "youtube.com", "ytimg.com", "google.com",
                 "tmdb.org", "themoviedb.org", "imdb.com", "spotify.com")

def _get_text_smart(url: str, proxy: str = "", timeout: int = 12) -> str:
    """取网页文本：已知被墙或上次用过代理的，直接走代理；其余先直连再兜底。"""
    host = urllib.parse.urlparse(url).netloc
    if not proxy:
        hit = _AUTO_PROXY_HIT.get(host) or ""
        if hit:
            return _get_text(url, hit, timeout)
        if any(w in host for w in _WALLED_HOSTS):
            p = _guess_proxy(url)
            if p:
                return _get_text(url, p, timeout)
    if proxy:
        return _get_text(url, proxy, timeout)
    try:
        return _get_text(url, "", timeout)
    except Exception as exc:                   # noqa: BLE001
        p = _guess_proxy(url)
        if not p:
            raise
        try:
            return _get_text(url, p, timeout + 4)
        except Exception:                      # noqa: BLE001
            raise exc


def _clean_cast(raw: str) -> str:
    """把“役所广司,滨田雅功,贺来贤人”洗成“役所广司 滨田雅功 贺来贤人”，最多留 3 个。"""
    import html as _html
    if not raw:
        return ""
    cast = _html.unescape(raw)
    cast = re.sub(r"\s+", " ", cast).strip(" ,，、。")
    if cast.lower() in ("", "false", "none", "null", "暂无", "未知", "-", "0", "/"):
        return ""
    parts = [p.strip() for p in
             re.split(r"[,，、/]|\.(?=[\u4e00-\u9fa5])", cast) if p.strip()]
    return " ".join(parts[:3])


def _cast_from_detail(url: str) -> str:
    """详情页取主演：先找结构化数据，再找“主演：xxx”文本。"""
    try:
        text = _get_text_smart(url, "", 10)
    except Exception:                          # noqa: BLE001
        return ""
    if not text:
        return ""
    m = re.search(r'"actor"\s*:\s*\[(.*?)\]', text, re.S)
    if m:
        names = re.findall(r'"name"\s*:\s*"([^"]{1,20})"', m.group(1))
        if names:
            return _clean_cast(",".join(names[:3]))
    m = re.search(r"主演\s*[:：]\s*((?:\s*<span[^>]*>[^<]{1,40}</span>){1,14})", text)
    if m:
        got = _cast_names(m.group(1))
        if got:
            return got
    for key in ("主演", "演员", "主演阵容"):
        m = re.search(key + r"\s*[:：]\s*([^<\n]{2,300})", text)
        if m:
            got = _clean_cast(m.group(1))
            if got:
                return got
    # 电影天堂那类资源站写成「◎主 演　张三 李四」，没有冒号
    m = re.search(r"[◎●]\s*主\s*演\s*[:：]?\s*([^<\n]{2,300})", text)
    if m:
        got = _clean_cast(m.group(1))
        if got:
            return got
    return ""


_URL_CAST_FILE = "movie_url_cast.json"


def _url_cast_cache() -> dict:
    try:
        return json.loads((CONFIG_DIR / _URL_CAST_FILE).read_text(encoding="utf-8"))
    except Exception:                          # noqa: BLE001
        return {}


def _url_cast_save(data: dict) -> None:
    try:
        if len(data) > 600:
            data = dict(list(data.items())[-600:])
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (CONFIG_DIR / _URL_CAST_FILE).write_text(
            json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except Exception:                          # noqa: BLE001
        pass


def _fill_url_cast(rows: list, budget: int = 6) -> list:
    """列表页没给主演的，去详情页补（只补前 budget 条，别把刷新拖太慢）。"""
    if not rows:
        return rows
    cache = _url_cast_cache()
    out, need = [], []
    for r in rows:
        title, rate = r[0], r[1] if len(r) > 1 else ""
        cast = r[2] if len(r) > 2 else ""
        link = r[3] if len(r) > 3 else ""
        tail = tuple(r[4:]) if len(r) > 4 else ()
        if not cast and link:
            if link in cache:
                cast = cache[link]
            else:
                need.append(len(out))
        out.append((title, rate, cast, link) + tail)
    todo = need[:budget]
    if todo:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        ex = ThreadPoolExecutor(max_workers=6)
        futs = {ex.submit(_cast_from_detail, out[i][3]): i for i in todo}
        try:
            # 补主演总共只给 6 秒，慢站不能把整栏刷新拖死
            ok_n, fail_n = 0, 0
            for fu in as_completed(futs, timeout=budget):
                i = futs[fu]
                try:
                    got = fu.result(timeout=0)
                except Exception:              # noqa: BLE001
                    got = ""
                if got:
                    ok_n += 1
                    t_, r_, _c, l_ = out[i][:4]
                    out[i] = (t_, r_, got, l_) + tuple(out[i][4:])
                    cache[l_] = got
                else:
                    fail_n += 1
                    # 前两条都白跑，说明这个站详情页压根没写主演，别再耗时间
                    if ok_n == 0 and fail_n >= 2:
                        break
        except Exception:                      # noqa: BLE001
            pass
        finally:
            ex.shutdown(wait=False, cancel_futures=True)
        _url_cast_save(cache)
    return out


_DETAIL_NOISE = ("/page/", "/list/", "/index", "/tag/", "/search", "/user/", "/login",
                 "/comment", "/about", "/help", "/type/", "/show/", "/year/", "/sort/",
                 "/api/", "/static/", "/upload/", "/assets/", ".js", ".css", ".jpg", ".png")


def _detail_links(text: str, base: str) -> list:
    """找出页面里“同构的详情页链接”。

    通用技巧：列表页上必然有一批路径形状一样的链接（/movie/123.html、
    /detail/456/、/vod/78/xx.html…），把数字换成 # 后同一个模板会重复出现十几次。
    不写任何站点名，靠"重复度 + 带数字"就能认出详情页。
    """
    from collections import Counter
    c, samples = Counter(), {}
    for m in re.finditer(r'href=["\']([^"\'#\s]+)["\']', text, re.I):
        href = m.group(1)
        if not href or href.startswith(("javascript:", "mailto:", "tel:", "data:")):
            continue
        full = urllib.parse.urljoin(base, href)
        p = urllib.parse.urlparse(full)
        if p.scheme not in ("http", "https"):
            continue
        path = p.path
        if len(path) < 5 or not re.search(r"\d", path):
            continue
        low = path.lower()
        if any(n in low for n in _DETAIL_NOISE):
            continue
        tpl = re.sub(r"\d+", "#", low)
        c[tpl] += 1
        samples.setdefault(tpl, []).append((m.start(), full))
    out = []
    for tpl, _n in c.most_common(3):
        if c[tpl] >= 3:
            out.extend(samples[tpl])
    out.sort()
    seen, res = set(), []
    for pos, full in out:
        if full in seen:
            continue
        seen.add(full)
        res.append((pos, full))
    return res


def _txt(html: str) -> str:
    import html as _html
    s = re.sub(r"<[^>]+>", " ", html or "")
    s = _html.unescape(s)
    return re.sub(r"\s+", " ", s).strip()


def _name_ok(s: str) -> bool:
    """判断一段文字像不像片名。允许《》？！：之类，但不许是整句话。"""
    if not (2 <= len(s) <= 44):
        return False
    if any(j in s for j in JUNK_NAV) or any(j in s for j in JUNK_TITLE):
        return False
    if JUNK_LABEL_RE.match(s):
        return False
    if s.startswith(("主演", "导演", "类型", "地区", "年份", "语言", "片长", "又名",
                     "上映", "编剧", "别名", "评分", "简介", "更新", "状态", "标签",
                     "猜你喜欢", "相关推荐", "更多")):
        return False
    if re.fullmatch(r"(国产|日|韩|美|欧美|港|台|泰|英|新加坡|印度|土耳其|西班牙|意大利)剧", s):
        return False
    if s in ("电影", "电视剧", "动漫", "综艺", "纪录片", "动画", "连续剧", "短剧",
             "动作片", "喜剧片", "科幻片", "爱情片", "恐怖片", "剧情片", "悬疑片",
             "战争片", "犯罪片", "冒险片", "奇幻片", "动画片", "伦理片", "预告片"):
        return False
    if re.search(r"必看|热片|热映|排行榜|片单|合集|专题|更多|榜单", s):
        return False
    if re.search(r"[。；;]", s):                    # 句号分号基本不是片名
        return False
    if len(s) > 24 and re.search(r"[，,]", s):      # 太长的带逗号文本是句子
        return False
    if s.count("：") > 1 or s.count(":") > 1:
        return False
    if not re.search(r"[\u4e00-\u9fa5A-Za-z]", s):
        return False
    if re.fullmatch(r"[\d.\s%]+", s):
        return False
    return True


def _title_cands(blk: str) -> list:
    """块内所有"可能像片名"的文本，按可信度从高到低排。"""
    out = []
    for m in re.finditer(r'\balt=["\']([^"\']{2,60})["\']', blk, re.I):
        s = _txt(m.group(1))
        if _name_ok(s):
            out.append(s)
    for m in re.finditer(r'<a\b[^>]*\btitle=["\']([^"\']{2,60})["\']', blk, re.I):
        s = _txt(m.group(1))
        if _name_ok(s):
            out.append(s)
    for m in re.finditer(r"<h[1-6][^>]*>(.*?)</h[1-6]>", blk, re.S | re.I):
        s = _txt(m.group(1))
        if _name_ok(s):
            out.append(s)
    for m in re.finditer(r"<a\b[^>]*>(.*?)</a>", blk, re.S | re.I):
        s = _txt(m.group(1))
        if _name_ok(s):
            out.append(s)
    longs = []
    for m in re.finditer(r">([^<>{}]{2,44})<", blk):
        s = _txt(m.group(1))
        if _name_ok(s):
            longs.append(s)
    if longs:
        out.append(max(longs, key=len))
    seen, res = set(), []
    for s in out:
        if s not in seen:
            seen.add(s)
            res.append(s)
    return res


_TAIL_JUNK_RE = re.compile(
    r"[\s\-_]*((HD|BD|TC|TS|HDTV|WEB|WEB-DL|4K|8K|1080P?|2160P?|720P?)"
    r"(国语|粤语|英语|日语|韩语)?(中字|中英双字|中英字幕|双字|中文字幕)?|"
    r"国语|粤语|国粤双语|中英双字|中英字幕|中文字幕|完整版|未删减|高清|超清|蓝光|"
    r"抢先版|枪版|修复版|加长版|导演剪辑版)[\s]*$", re.I)


def _norm_title(s: str) -> tuple:
    """把资源站的整条标题压成片名，顺带把评分捞出来。

    '2025年国产7.4分动作片《用武之地》HD国语' → ('用武之地', '7.4')
    """
    raw = s or ""
    rate = ""
    m = re.search(r"(\d{1,2}\.\d)\s*分", raw)
    if m:
        rate = m.group(1)
    m = re.search(r"《([^》]{1,40})》", raw)
    if m:
        return m.group(1).strip(), rate
    s2 = re.sub(r"^(19|20)\d{2}\s*年?\s*", "", raw).strip()
    for _ in range(3):
        s3 = _TAIL_JUNK_RE.sub("", s2).strip(" -_·|")
        if s3 == s2:
            break
        s2 = s3
    return (s2 or raw).strip(), rate


def _card_rows(text: str, base: str, host: str, limit: int) -> list:
    """通用列表页解析：靠"同构详情链接"切卡片，不认任何站点名和 class。

    片名的通用判定：把每张卡片里的候选文本都收集起来，
    凡是"在大部分卡片里都出现"的词（日剧、欧美剧、更新至…），
    那就是分类标签/模板文字，直接排除；剩下第一个合格的才是片名。
    """
    from collections import Counter
    links = _detail_links(text, base)
    if len(links) < 3:
        return []
    blocks = []
    for idx, (pos, full) in enumerate(links):
        end = links[idx + 1][0] if idx + 1 < len(links) else min(len(text), pos + 2500)
        blk = text[pos:end]
        if len(blk) < 30:
            continue
        blocks.append((blk, full))
    if not blocks:
        return []
    freq = Counter()
    cand_map = []
    for blk, _full in blocks:
        cands = _title_cands(blk)
        cand_map.append(cands)
        for s in set(cands):
            freq[s] += 1
    n = len(blocks)
    common = {s for s, k in freq.items() if n >= 4 and k >= max(3, int(n * 0.3))}
    out = []
    for (blk, full), cands in zip(blocks, cand_map):
        name = ""
        for s in cands:
            if s in common:
                continue
            if re.fullmatch(r"[A-Za-z]{1,3}", s):   # CC、HD 这类多半是 logo/角标
                continue
            name = s
            break
        if not name:
            continue
        name, trate = _norm_title(name)
        if not _name_ok(name):
            continue
        if _is_ad_card(blk, full):
            continue
        cast = _pick_cast(blk)
        # 没主演就填年份/地区/类型/更新到第几集，总比右边空着强
        info = "" if cast else _pick_extra(blk, name)
        out.append((name, _pick_rate(blk) or trate, cast, full, info))
        if len(out) >= limit:
            break
    return out


def _cast_names(html: str) -> str:
    """把「主演：<span>甲</span><span>乙</span>」里的名字挑出来，顺手剔掉 false/暂无。"""
    names = []
    for x in re.findall(r"<span[^>]*>([^<]{1,40})</span>", html or ""):
        x = x.strip()
        if not x or len(x) > 16:
            continue
        if re.fullmatch(r"(?i)(false|true|none|null|undefined|暂无|未知|-|/|0)", x):
            continue
        names.append(x)
    return " ".join(names[:3])


def _pick_cast(blk: str) -> str:
    # 「主演：<span>张三</span><span>李四</span>」这种把名字拆进标签的写法
    m = re.search(r"主演\s*[:：]\s*((?:\s*<span[^>]*>[^<]{1,40}</span>){1,14})", blk)
    if m:
        got = _cast_names(m.group(1))
        if got:
            return got
    for key in ("主演", "演员", "配音", "主要演员", "领衔主演"):
        m = re.search(key + r"\s*[:：]\s*([^<\n]{2,300})", blk)
        if m:
            got = _clean_cast(m.group(1))
            if got:
                return got
    m = re.search(r'itemprop=["\']actor["\'][^>]*>(?:<[^>]+>)*([^<]{2,120})', blk, re.I)
    if m:
        return _clean_cast(m.group(1))
    m = re.search(r"[◎●]\s*主\s*演\s*[:：]?\s*([^<\n]{2,300})", blk)
    if m:
        got = _clean_cast(m.group(1))
        if got:
            return got
    return ""


def _pick_rate(blk: str) -> str:
    m = re.search(r"(?:评分|豆瓣|评分：|rating|score|pingfen|imdb)[^0-9]{0,14}"
                  r"(\d{1,2}(?:\.\d)?)", blk, re.I)
    if m:
        return m.group(1)
    m = re.search(r'class=["\'][^"\']*(?:rating|score|pingfen|star)[^"\']*["\'][^>]*>'
                  r'[^0-9]{0,14}(\d{1,2}(?:\.\d)?)', blk, re.I)
    if m:
        return m.group(1)
    return ""


def _card_rows_legacy_unused(text: str, base: str, host: str, limit: int) -> list:
    """（已废弃，逻辑在文件前面的 _card_rows 里）"""
    return []


# ---------- 卡片上的"有效信息"（没有主演时拿来顶上） ----------
_EXTRA_YEAR_RE = re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")
_EXTRA_REGIONS = ("中国大陆", "内地", "大陆", "国产", "香港", "台湾", "美国", "日本",
                  "韩国", "英国", "法国", "德国", "泰国", "印度", "西班牙", "意大利",
                  "俄罗斯", "加拿大", "澳大利亚", "新加坡", "港台")
_EXTRA_KINDS = ("动作", "喜剧", "爱情", "科幻", "恐怖", "剧情", "悬疑", "战争", "犯罪",
                "冒险", "奇幻", "武侠", "古装", "都市", "家庭", "历史", "传记", "音乐",
                "运动", "灾难", "西部", "惊悚", "青春", "校园", "职场", "伦理", "动画",
                "纪录片", "真人秀", "脱口秀", "综艺")
# 广告位常见的营销词 / 落地链接特征
_AD_TEXT = ("广告", "赞助", "推广", "优惠", "充值", "返利", "扫码", "加群", "QQ群",
            "客服", "代理", "私服", "开服", "棋牌", "彩票", "贷款", "办证", "立即下载",
            "下载APP", "下载客户端", "点击安装", "博彩", "彩金", "首充")
_AD_LINK = ("/ad/", "/ads/", "/adv/", "/banner", "/promo", "/goto", "/click",
            "/redirect", "taobao", "tmall", "pinduoduo", "jd.com", "union",
            "t.me/", "/download", "/app/", "duoduo", "pdd")


def _pick_extra(blk: str, name: str = "") -> str:
    """卡片里没写主演时，退而求其次列点真有用的。

    '2025 · 国产 · 悬疑 · 更新至12集' / '2024 · 美剧 · 动作 · 全24集'。
    优先用「年份：/地区：/类型：」这种带标签的字段，没有标签再从全文里认。
    """
    t = _txt(blk)
    if not t:
        return ""
    bits = []

    def _add(x):
        x = (x or "").strip(" ·|/-—")
        if x and x != name and x not in bits and len(x) <= 12:
            bits.append(x)

    m = re.search(r"年份\s*[:：]\s*((?:19|20)\d{2})", t)
    if m:
        _add(m.group(1))
    else:
        m = _EXTRA_YEAR_RE.search(t)
        if m:
            _add(m.group(1))

    m = re.search(r"(?:地区|国家)\s*[:：]\s*([^\s|/,，]{2,12})", t)
    if m:
        _add(m.group(1))
    else:
        for r in _EXTRA_REGIONS:
            if r in t:
                _add(r)
                break

    m = re.search(r"类型\s*[:：]\s*([^\n|<]{2,30})", t)
    if m:
        for k in re.split(r"[\s/,，、]+", m.group(1))[:1]:
            _add(k)
    if len(bits) < 3:
        # 类型只留一个：年份/地区/更新进度比"第二个类型"更值得占位
        for k in [k for k in _EXTRA_KINDS if k in t][:1]:
            _add(k)

    m = re.search(r"(更新至?\s*\d+\s*[集期话]|全\s*\d+\s*集|共\s*\d+\s*集|"
                  r"已完结|大结局|更新中|完结)", t)
    if m:
        _add(re.sub(r"\s+", "", m.group(1)))

    m = re.search(r"导演\s*[:：]\s*([^<\n|/,，]{2,12})", t)
    if m and len(bits) < 4:
        _add("导演 " + m.group(1))

    return " · ".join(bits[:4])


def _is_ad_card(blk: str, link: str = "") -> bool:
    """列表里常混着广告位：判广告才跳过，别把真卡片误杀。

    * 链接是跳转/电商/下载的落地页 → 广告；
    * 文字带营销词、又没有年份/评分/主演/导演 → 广告；
    * 有影视字段的一律当正常卡片（广告位常常顺手抄个片名上去）。
    """
    low = (link or "").lower()
    if any(x in low for x in _AD_LINK):
        return True
    t = _txt(blk)
    if not any(x in t for x in _AD_TEXT):
        return False
    if _EXTRA_YEAR_RE.search(t) or _pick_rate(blk) or re.search(r"(主演|导演)\s*[:：]", t):
        return False
    return True


# ---------- JS 异步站点的无头渲染兜底 ----------
# 有些站的列表页 HTML 就是个空壳，片单要等页面脚本去接口取，接口往往还带签名
# （直接 POST 只回 0 字节）。这类站唯一稳的办法是让浏览器自己跑一遍脚本，我们
# 把渲染完的 DOM 拿回来解析——不用按站点写规则，也不用逆向签名。
_RENDER_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
_RENDER_CACHE = {}                   # url -> (时间戳, 行列表)
_RENDER_LOCK = threading.Lock()      # 渲染很吃资源，同一时间只跑一个
_RENDER_TTL = 600                    # 10 分钟内同一个地址不重复渲染


def _chrome_exe() -> str:
    """找本机 Chrome / Edge：渲染只要一个 Chromium 内核就行。"""
    cands = []
    for env in ("LOCALAPPDATA", "PROGRAMFILES", "PROGRAMFILES(X86)"):
        base = os.environ.get(env) or ""
        if not base:
            continue
        cands.append(os.path.join(base, r"Google\Chrome\Application\chrome.exe"))
        cands.append(os.path.join(base, r"Microsoft\Edge\Application\msedge.exe"))
    for path in cands:
        if os.path.isfile(path):
            return path
    return ""


def _dom_render(url: str, timeout: int = 18, budget: int = 9000) -> str:
    """让无头浏览器把页面跑一遍，返回渲染后的 DOM 文本。"""
    import tempfile
    exe = _chrome_exe()
    if not exe:
        raise RuntimeError("本机没找到 Chrome/Edge，渲染不了 JS 站点")
    tmp = tempfile.mkdtemp(prefix="vcrender_")
    try:
        cmd = [exe, "--headless=new", "--disable-gpu", "--no-sandbox",
               "--disable-dev-shm-usage", "--disable-extensions",
               "--disable-background-networking", "--disable-sync",
               "--no-first-run", "--mute-audio",
               "--user-data-dir=" + tmp,
               # 关掉图片：封面图又多又慢，是这类站最大的时间黑洞（能快 5 倍）
               "--blink-settings=imagesEnabled=false",
               "--user-agent=" + _RENDER_UA,
               "--virtual-time-budget=%d" % budget,
               "--dump-dom", url]
        proc = subprocess.run(cmd, capture_output=True, timeout=timeout)
        return (proc.stdout or b"").decode("utf-8", "ignore")
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


_CARD_META_RE = re.compile(
    r"^(热度|人气|播放|观看|更新|评分|收藏|点赞|时长|片长|第\s*\d+\s*[集话期])"
    r"\s*[:：]?\s*[\d.]*\s*万?$", re.I)


def _dom_name_ok(s: str) -> bool:
    """渲染卡片上的片名判定。

    比静态页宽松一点：这类站的标题常把「女主是谁、剧情梗概」一起写进去，
    四五十个字很常见，按 44 字卡会白丢一半。上限放到 70，仍然挡掉句子。
    """
    if not s:
        return False
    if len(s) <= 44:
        return _name_ok(s)
    if len(s) > 70:
        return False
    if any(j in s for j in JUNK_TITLE) or any(j in s for j in JUNK_NAV):
        return False
    if re.search(r"[。；;]", s):
        return False
    if s.startswith(("主演", "导演", "类型", "地区", "年份", "语言", "片长",
                     "上映", "编剧", "别名", "评分", "简介", "更新", "状态")):
        return False
    return bool(re.search(r"[\u4e00-\u9fa5A-Za-z]", s))


def _dom_one_card(attrs: str, inner: str, base: str):
    """从一张卡片里抽 (片名, 评分, 主演, 链接, 补充信息)。"""
    if "<li" in inner.lower():            # 只认最内层，避免嵌套 li 重复计数
        return None
    txts = []
    for m in re.finditer(r">([^<>]{2,80})<", inner):
        s = _txt(m.group(1))
        # 「热度 108.3万」「2026-12-14」这种是卡片上的元信息，不是片名
        if not s or _CARD_META_RE.match(s) or re.fullmatch(r"\d{4}-\d{1,2}-\d{1,2}", s):
            continue
        if _dom_name_ok(s):
            txts.append(s)
    if not txts:
        return None
    # 优先认 class 里带 title/name 的容器，那是标题位；没有再退回最长文本
    name = ""
    tm = re.search(r"""<(p|div|h\d|span)\b[^>]*class=["'][^"']*"""
                   r"""(?:title|textoverflow|vod[_-]?name|video[_-]?title)[^"']*["'][^>]*>(.*?)</\1>""",
                   inner, re.S | re.I)
    if tm:
        cand = _txt(tm.group(2))
        if cand and _dom_name_ok(cand):
            name = cand
    if not name:
        name = max(txts, key=len)
    name, trate = _norm_title(name)
    if not _dom_name_ok(name):
        return None
    # 不少站不写 href，而是 onclick="openframe('xxx.html')" 这种跳转
    link = ""
    lm = re.search(r"""onclick\s*=\s*["'][^"']*?\(\s*['"]([^'"]+\.(?:html?|php|aspx?)[^'"]*)['"]""",
                   attrs + inner, re.I)
    if not lm:
        lm = re.search(r"""onclick\s*=\s*["'][^"']*?\(\s*['"]([^'"]{3,120})['"]""",
                       attrs + inner, re.I)
    if lm:
        link = urllib.parse.urljoin(base, lm.group(1))
    else:
        hm = re.search(r"""href\s*=\s*["']([^"']+)["']""", attrs + inner, re.I)
        if hm and not hm.group(1).startswith(("#", "javascript:", "mailto:", "tel:")):
            link = urllib.parse.urljoin(base, hm.group(1))
    cast = _pick_cast(inner)
    info = "" if cast else _pick_extra(inner, name)
    return (name, _pick_rate(inner) or trate, cast, link, info)


def _dom_card_rows(dom: str, base: str, limit: int = 20) -> list:
    """渲染后 DOM 的通用解析：靠"同一 class 的 li 整批重复"认出卡片列表。

    class 名一个字都不用认，只看"这类块出现了 4 次以上"；导航条、广告位
    通常不会整批同构重复，重复最多的那一类就是片单。
    """
    groups = {}
    for m in re.finditer(r"<li([^>]*)>(.*?)</li>", dom or "", re.S | re.I):
        attrs, inner = m.group(1), m.group(2)
        if len(inner) < 80:
            continue
        cm = re.search(r"""class\s*=\s*["']([^"']*)["']""", attrs, re.I)
        cls = (cm.group(1) if cm else "").strip()
        if not cls:
            continue
        groups.setdefault(cls, []).append((attrs, inner))
    ranked = sorted(((len(v), k) for k, v in groups.items() if len(v) >= 4), reverse=True)
    for _n, cls in ranked[:5]:
        rows, seen = [], set()
        for attrs, inner in groups[cls]:
            try:
                row = _dom_one_card(attrs, inner, base)
            except Exception:                      # noqa: BLE001
                row = None
            if not row or row[0] in seen:
                continue
            seen.add(row[0])
            rows.append(row)
            if len(rows) >= limit:
                break
        if len(rows) >= 3:
            return rows
    return []


def _render_rows(url: str, limit: int = 20) -> list:
    """渲染一个 JS 站并解析出片单；结果缓存 10 分钟，避免每次刷新都开浏览器。"""
    hit = _RENDER_CACHE.get(url)
    if hit and time.time() - hit[0] < _RENDER_TTL:
        return list(hit[1])
    with _RENDER_LOCK:
        # 排队等锁的这段时间，别的线程可能已经把这个地址渲染好了
        hit = _RENDER_CACHE.get(url)
        if hit and time.time() - hit[0] < _RENDER_TTL:
            return list(hit[1])
        dom = _dom_render(url)
        if len(dom) < 400:
            raise RuntimeError("渲染后页面还是空的（可能要登录或被人机校验拦住）")
        rows = _dom_card_rows(dom, url, limit)
        if not rows:
            rows = _card_rows(dom, url, urllib.parse.urlparse(url).netloc, limit)
        if not rows:
            path = urllib.parse.urlparse(url).path.lower()
            if re.search(r"detail|/video[-_]|/movie/\d|/vod/\d|/play/|/subject/\d", path):
                raise RuntimeError("这个地址是某一部片的详情页，不是剧集列表页；"
                                   "请改填分类页/首页这种一页能列出多部片子的地址")
            raise RuntimeError("渲染成功但页面里没有片单，这个地址多半是入口页/"
                               "跳转页，请填真正的剧集列表页")
        _RENDER_CACHE[url] = (time.time(), rows)
        if len(_RENDER_CACHE) > 24:              # 简单限量，别一直涨
            for key, _v in sorted(_RENDER_CACHE.items(),
                                  key=lambda kv: kv[1][0])[:8]:
                _RENDER_CACHE.pop(key, None)
        return list(rows)


def _url_rows(url: str, limit: int = 12) -> list:
    """通用网页源：给一个影视站的列表页，把页面里的片名链接抓成文字列表。

    参数可以写成「代理|地址」，例如 http://127.0.0.1:7890|https://www.netflix.com/hk/，
    Netflix 这类站点屏蔽国内直连，必须挂代理才拉得到。
    """
    url = (url or "").strip()
    proxy = ""
    if "|" in url:
        proxy, url = [x.strip() for x in url.split("|", 1)]
        if not url.lower().startswith(("http://", "https://")):
            url, proxy = proxy, url
    if not url.lower().startswith(("http://", "https://")):
        raise RuntimeError("地址要以 http 开头")
    orig_url = url                      # 记下用户填的原地址，报错时好指认
    host = urllib.parse.urlparse(url).netloc

    def _render_fallback(n: int):
        """交给无头浏览器渲染；失败时按用户填的原地址给出最贴切的原因。"""
        try:
            return _render_rows(url, n)
        except RuntimeError as exc:
            opath = urllib.parse.urlparse(orig_url).path.lower()
            if re.search(r"detail|/video[-_]|/movie/\d|/vod/\d|/play/|/subject/\d",
                         opath):
                raise RuntimeError("这个地址是某一部片的详情页，不是剧集列表页；"
                                   "请改填分类页/首页这种一页能列出多部片子的地址")
            raise RuntimeError(str(exc))
    if any(h in url.lower() for h in _TUDUM_HOSTS):
        return _tudum_rows(url, proxy, limit=max(limit, 20))
    if _is_netflix_bare(host, url):
        # 别去拉 netflix 首页（只有页脚，还得等十几秒），直接读同地区官方榜
        reg = urllib.parse.urlparse(url).path.strip("/").split("/")[0].lower()
        reg = _TUDUM_REGION.get(reg, reg)
        if not reg or len(reg) > 20:
            reg = "hong-kong"
        try:
            return _tudum_rows("https://top10.netflix.com/" + reg, proxy,
                               limit=max(limit, 20))
        except Exception:                      # noqa: BLE001
            pass
    req = urllib.request.Request(url, headers={
        "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                       "AppleWebKit/537.36 (KHTML, like Gecko) "
                       "Chrome/131.0.0.0 Safari/537.36"),
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        "Referer": "https://%s/" % host})
    def _grab(px_label):
        if px_label and px_label.startswith("socks"):
            return _socks5_http_get(url, px_label, {
                "User-Agent": req.headers["User-agent"],
                "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"}, timeout=12)
        if px_label:
            opener = urllib.request.build_opener(
                urllib.request.ProxyHandler({"http": px_label, "https": px_label}))
            with opener.open(req, timeout=10) as resp:
                return resp.read()
        return _http_get(url, dict(req.headers), timeout=6)

    hostkey = urllib.parse.urlparse(url).netloc.lower()
    px = proxy
    if not px and hostkey in _DIRECT_BAD:
        px = _guess_proxy(url) or ""
    try:
        raw = _grab(px)
    except Exception as exc:                   # noqa: BLE001
        msg = str(exc)
        _DIRECT_BAD.add(hostkey)
        if not proxy:
            px = _guess_proxy(url) or ""
            if px:
                # 直连不通（被墙/超时），本机代理往往秒回，换过去再取一次
                try:
                    raw = _grab(px)
                except Exception as exc2:      # noqa: BLE001
                    raise RuntimeError("直连超时，代理 %s 也没取到（%s）"
                                       % (px.split("//")[-1], str(exc2)[:20]))
            else:
                if "403" in msg or "401" in msg:
                    raise RuntimeError("站点拦了直连(%s)，本机也没找到可用代理"
                                       % ("403" if "403" in msg else "401"))
                if "timed out" in msg.lower() or "timeout" in msg.lower():
                    raise RuntimeError("连接超时，本机也没找到可用代理")
                raise RuntimeError(msg[:26])
        else:
            raise RuntimeError(msg[:26])
    import html as _html
    text = _decode_page(raw)
    # 有些站首页只是个跳板，靠脚本往外跳（window.location = "enter/index.html"）。
    # 跟两跳就够：既能落到真正的列表页，又不会绕进死循环。
    for _ in range(2):
        mj = re.search(r"""(?:window\.)?location(?:\.href)?\s*=\s*["']([^"'\s]{3,200})["']""",
                       text, re.I)
        if not mj:
            break
        nxt = urllib.parse.urljoin(url, mj.group(1).strip())
        if nxt == url or not nxt.lower().startswith(("http://", "https://")):
            break
        try:
            raw = _http_get(nxt, dict(req.headers), timeout=6)
        except Exception:                          # noqa: BLE001
            break
        txt2 = _decode_page(raw)
        if len(txt2) < 200:
            break
        url, text = nxt, txt2
        host = urllib.parse.urlparse(url).netloc
    if len(text) < 400:
        # 空壳页：八成是 JS 站，交给无头浏览器渲染
        return _render_fallback(limit)
    # 先按"卡片"解析（能带出主演和评分）；不够再退回只看链接的老办法
    cards = _card_rows(text, url, host, limit)
    if len(cards) >= 5:
        return cards
    # 影视站首页混着大量分类入口（/meijutt、/gcj…），真片子通常是 /movie/12345.html 这种
    strong_re = re.compile(
        r"/(movie|voddetail|detail|video|subject|title|vod|film|mv|play|show|tv)/\d+"
        r"|/\d{3,}\.html?$|/vod/\d+", re.I)
    cands = []
    for href, body in re.findall(r"<a\b[^>]*href=[\"']([^\"']+)[\"'][^>]*>(.*?)</a>",
                                 text, re.S | re.I):
        label = re.sub(r"<[^>]+>", " ", body)
        label = _html.unescape(label)
        label = re.sub(r"\s+", " ", label).strip(" ·|/-—")
        if not (2 <= len(label) <= 28) or any(c[2] == label for c in cands):
            continue
        if any(j in label for j in JUNK_TITLE) or any(j in label for j in JUNK_KIND):
            continue
        if any(j in label for j in JUNK_NAV):
            continue
        if any(j in label for j in _AD_TEXT):      # 广告/跳转位的锚文本不是片名
            continue
        if JUNK_LABEL_RE.match(label):
            continue
        if href.startswith(("#", "javascript:", "tel:", "mailto:")):
            continue
        full = urllib.parse.urljoin(url, href)
        if any(h in full for h in JUNK_LINK):
            continue
        if any(ch in label for ch in "！？!?，,。；;：“”\"（）()…"):
            continue
        if not re.search(r"[\u4e00-\u9fa5A-Za-z]", label):
            continue
        score = 1 if strong_re.search(urllib.parse.urlparse(full).path) else 0
        cands.append((score, len(cands), label, full))
    cands.sort(key=lambda t: (-t[0], t[1]))
    out = [(label, "", host, full, "") for _s, _i, label, full in cands[:limit]]
    if not out or (len(out) < 3 and _is_netflix_bare(host, url)):
        if _is_netflix_bare(host, url):
            # 用户填了 netflix.com/hk 这种首页，自动改走同地区的官方 Top10 榜单
            reg = urllib.parse.urlparse(url).path.strip("/").split("/")[0].lower()
            reg = _TUDUM_REGION.get(reg, reg)
            if not reg or len(reg) > 20:
                reg = "hong-kong"
            try:
                return _tudum_rows("https://top10.netflix.com/" + reg, proxy,
                                   limit=max(limit, 20))
            except Exception:                  # noqa: BLE001
                raise RuntimeError("Netflix 首页要登录才有片单；官方榜单也没拉到，"
                                   "建议填 top10.netflix.com/hong-kong")
        anchors = re.findall(r"""href=["']([^"']+)["']""", text, re.I)
        _links = [a for a in anchors
                  if not a.startswith(("#", "javascript:", "data:", "tel:", "mailto:"))]
        # 全站就两三个链接、其余全是 #home、#ranking 这种页内锚点 —— 这是
        # 单页宣传/导航站（甚至整页数据都是编的），它本来就没有剧集详情页。
        if len(_links) <= 3:
            # 链接太少：可能是纯跳转壳，先让浏览器跑一遍看看
            return _render_fallback(limit)
        # 页面源码里能看到 $.ajax / fetch / getvideos 这类调用，说明片单是
        # 打开页面之后才用脚本去接口取的，静态抓 HTML 只能拿到空壳。
        if re.search(r"\$\.(ajax|post|get)\(|fetch\(|XMLHttpRequest", text, re.I):
            # 页面里有脚本取数据的痕迹：静态 HTML 只有空壳，改用浏览器渲染一遍
            return _render_fallback(limit)
        return _render_fallback(limit)
    return out


_WBI_CACHE = {"key": "", "ts": 0.0}
_WBI_MIXIN = [46, 47, 18, 2, 53, 8, 23, 32, 15, 50, 10, 31, 58, 3, 45, 35, 27, 43, 5, 49,
              33, 9, 42, 19, 29, 28, 14, 39, 12, 38, 41, 13, 37, 48, 7, 16, 24, 55, 40,
              61, 26, 17, 0, 1, 60, 51, 30, 4, 22, 25, 54, 21, 56, 59, 6, 63, 57, 62,
              11, 36, 20, 34, 44, 52]
BILI_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
           "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


def _bili_mixin_key() -> str:
    """B站接口签名用的 mixin key，一小时换一次，缓存着别每次都问。"""
    if _WBI_CACHE["key"] and time.time() - _WBI_CACHE["ts"] < 3600:
        return _WBI_CACHE["key"]
    raw = _http_get("https://api.bilibili.com/x/web-interface/nav",
                    {"Referer": "https://space.bilibili.com/",
                     "User-Agent": BILI_UA, "Accept": "application/json"}, timeout=10)
    data = json.loads(raw.decode("utf-8", "ignore"))
    wbi = (data.get("data") or {}).get("wbi_img") or {}
    img = str(wbi.get("img_url") or "").rsplit("/", 1)[-1].split(".")[0]
    sub = str(wbi.get("sub_url") or "").rsplit("/", 1)[-1].split(".")[0]
    if not img or not sub:
        raise RuntimeError("拿不到B站签名")
    both = img + sub
    key = "".join(both[i] for i in _WBI_MIXIN if i < len(both))[:32]
    _WBI_CACHE.update({"key": key, "ts": time.time()})
    return key


def _bili_up_rows(mid: str, limit: int = 12) -> list:
    """某个 UP 主最近的投稿（纯文字列表），参数可以是 mid 也可以是空间链接。"""
    m = re.search(r"(\d{3,})", str(mid or ""))
    if not m:
        raise RuntimeError("要填 UP 主 mid")
    uid = m.group(1)
    params = {"mid": uid, "ps": limit, "pn": 1, "order": "pubdate",
              "wts": int(time.time())}
    query = urllib.parse.urlencode(sorted(params.items()))
    url = ("https://api.bilibili.com/x/space/wbi/arc/search?" + query
           + "&w_rid=" + hashlib.md5((query + _bili_mixin_key()).encode()).hexdigest())
    raw = _http_get(url, {"Referer": "https://space.bilibili.com/%s/video" % uid,
                          "User-Agent": BILI_UA, "Accept": "application/json"}, timeout=12)
    data = json.loads(raw.decode("utf-8", "ignore"))
    if data.get("code") not in (0, None):
        raise RuntimeError("B站接口 %s" % data.get("code"))
    lst = (data.get("data") or {}).get("list") or {}
    vlist = lst.get("vlist") if isinstance(lst, dict) else []
    out = []
    for v in vlist or []:
        title = (v.get("title") or "").strip()
        if not title:
            continue
        bv = v.get("bvid") or ""
        play = _fmt_num(v.get("play"))
        when = v.get("created")
        day = time.strftime("%m-%d", time.localtime(when)) if isinstance(when, int) else ""
        out.append((title, play, (("B站 · " + day) if day else "B站"),
                    ("https://www.bilibili.com/video/" + bv) if bv else ""))
    if not out:
        raise RuntimeError("这个UP主没有投稿")
    return out


def _rss_url(arg: str) -> str:
    """订阅参数归一化：光填 UC 开头的频道号也能直接变成 YouTube 订阅地址。"""
    arg = (arg or "").strip()
    if not arg:
        raise RuntimeError("没填地址")
    if re.fullmatch(r"UC[\w-]{20,}", arg):
        return "https://www.youtube.com/feeds/videos.xml?channel_id=" + arg
    if not arg.lower().startswith(("http://", "https://")):
        raise RuntimeError("地址要以 http 开头")
    return arg


def _rss_rows(url: str, limit: int = 12) -> list:
    """通用 RSS / Atom 订阅，返回 [(标题, 时间, 来源, 链接)]。"""
    import html as _html
    url = _rss_url(url)
    raw = _http_get(url, {"Referer": url}, timeout=10).decode("utf-8", "ignore")
    blocks = re.findall(r"<item[\s>].*?</item>", raw, re.S) or \
        re.findall(r"<entry[\s>].*?</entry>", raw, re.S)
    out = []
    months = {"Jan": "01", "Feb": "02", "Mar": "03", "Apr": "04", "May": "05",
              "Jun": "06", "Jul": "07", "Aug": "08", "Sep": "09", "Oct": "10",
              "Nov": "11", "Dec": "12"}
    for b in blocks[:limit]:
        m = re.search(r"<title[^>]*>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", b, re.S)
        title = _html.unescape((m.group(1) if m else "").strip())
        title = re.sub(r"<[^>]+>", "", title).strip()
        if not title:
            continue
        href = ""
        m2 = re.search(r'<link[^>]*href="([^"]+)"', b)
        if m2:
            href = m2.group(1)
        else:
            m3 = re.search(r"<link>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</link>", b, re.S)
            href = (m3.group(1).strip() if m3 else "")
        m4 = re.search(r"<(?:pubDate|published|updated)>(.*?)</", b, re.S)
        when = (m4.group(1) if m4 else "").strip()
        md = re.search(r"(\d{1,2})\s+([A-Za-z]{3})[a-z]*\s+(\d{4})", when)
        if md:
            when = "%s-%s" % (months.get(md.group(2).title(), md.group(2)),
                              md.group(1).zfill(2))
        else:
            when = re.sub(r"^\d{4}-", "", when)[:10]
        out.append((title, when, "", href))
    if not out:
        raise RuntimeError("订阅里没有条目")
    return out


def _rate_value(rate: str) -> float:
    try:
        return float(rate)
    except (TypeError, ValueError):
        return -1.0


def _rate_num(text: str) -> float:
    """从"豆瓣 8.1"这类文本里捞出分数，捞不到算 -1。"""
    m = re.search(r"\d+(?:\.\d+)?", text or "")
    return float(m.group()) if m else -1.0


_SEASON_RE = re.compile(r"\s*第[一二三四五六七八九十百0-9]+季$")


def _base_title(title: str) -> str:
    """去掉季数后缀：避免同一部剧的六季把整栏占满。"""
    return _SEASON_RE.sub("", title or "").strip() or (title or "")


def _clean_rows(rows: list) -> list:
    """把缓存里的页脚/导航条目（登入、常見問題…）剔掉，整组都脏就整组扔。"""
    out, head, items = [], None, []

    def flush():
        if head is not None and items:
            out.append(head)
            out.extend(items)

    for r in rows or []:
        if len(r) > 5 and r[5] == "head":
            flush()
            head, items = r, []
            continue
        label = r[0] if r else ""
        if not isinstance(label, str) or not label:
            continue
        if any(j in label for j in JUNK_NAV):
            continue
        items.append(r)
    flush()
    return out


def _movie_cache_read() -> list:
    try:
        rows = json.loads((CONFIG_DIR / MOVIE_ROWS_FILE).read_text(
            encoding="utf-8")).get("rows") or []
        return _clean_rows(rows)
    except Exception:                          # noqa: BLE001
        return []


def _movie_cache_write(rows: list) -> None:
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        (CONFIG_DIR / MOVIE_ROWS_FILE).write_text(
            json.dumps({"ts": int(time.time()), "rows": rows}, ensure_ascii=False),
            encoding="utf-8")
    except Exception:                          # noqa: BLE001
        pass


def _group_blocks(rows: list) -> dict:
    """把行按分组标题切成 {分组名: [行…]}，缓存合并时用。"""
    out, cur = {}, None
    for r in rows or []:
        if len(r) > 5 and r[5] == "head":
            cur = r[0]
            out[cur] = []
        elif cur:
            out[cur].append(r)
    return out


def _count_items(rows) -> int:
    """数条目，不算分组标题行。"""
    return sum(1 for r in rows or [] if not (len(r) > 5 and r[5] == "head"))


def _filter_srcs(rows: list, names) -> list:
    """只留下当前启用源的分组，关掉的源别再从缓存里冒出来。"""
    if not names:
        return rows
    ok = {str(n) for n in names}
    out, keep = [], False
    for r in rows or []:
        if len(r) > 5 and r[5] == "head":
            keep = str(r[0]).split(" · ")[0] in ok
            if keep:
                out.append(r)
        elif keep:
            out.append(r)
    return out


def _movie_cache_merge(rows: list, valid=()) -> list:
    """这次没抓到的组（豆瓣限流常见）用上次缓存补上，别让整栏变空。"""
    if not rows:
        return rows
    old = _group_blocks(_movie_cache_read())
    new = _group_blocks(rows)
    if not old:
        return rows
    out = list(rows)
    have = {k.split(" · ")[0] for k in new}
    for key, items in old.items():
        base = key.split(" · ")[0]
        # 已经删掉/改名的旧分组不再补回来
        if valid and base not in set(valid):
            continue
        if base in have or not items:
            continue
        out.append(("%s · %d 条（上次）" % (base, len(items)), "",
                    MOVIE_HEAD_COL, "", MOVIE_HEAD_COL, "head"))
        out.extend(items)
    return out


def _douban_src_rows(tags: str, mode: str = "score") -> list:
    """豆瓣榜单：标签可写多个（竖线分隔），按年份抓两年再合并。"""
    year = datetime.now().year
    years = [str(year - i) for i in range(MOVIE_YEARS)]
    items = []
    for tag in [t.strip() for t in (tags or "").split("|") if t.strip()]:
        path = "movie" if tag == "电影" else "tv"
        for yi, y in enumerate(years):
            try:
                cards = _douban_cards(path, "%s,%s" % (tag, y), 30) or []
            except Exception:                 # noqa: BLE001
                cards = []
            for idx, it in enumerate(cards):
                items.append(it + (yi, idx))
    if mode == "new":
        # 越新越靠前，同年再比评分（Netflix 看“现在在播的”）
        items.sort(key=lambda x: (x[6], -_rate_value(x[1]), x[7]))
    else:
        items.sort(key=lambda x: (-_rate_value(x[1]), x[6], x[7]))
    out, seen = [], set()
    for it in items:
        title, rate, link, _sid, casts = it[0], it[1], it[2], it[3], it[4]
        key = _base_title(title)
        if not rate or key in seen:
            continue
        seen.add(key)
        out.append((title, rate, "、".join(casts or []), link))
        if len(out) >= 12:
            break
    return out


def _maoyan_src_rows() -> list:
    rows = []
    for r in _maoyan_playing(10):
        name, box, link, rel = r[0], r[1], r[2], r[3]
        sc = r[4] if len(r) > 4 else ""
        cast = r[5] if len(r) > 5 else []
        head = ("猫眼 %s · %s" % (sc, rel)) if sc else rel
        extra = " · ".join([x for x in (head, "、".join(cast or [])) if x])
        rows.append((name, box, extra, link))
    return rows


def _fetch_src(src: dict) -> list:
    """按源定义抓一次，统一返回 [(标题, 右文字, 补充文字, 链接)]。"""
    stype = (src.get("type") or "").strip()
    arg = (src.get("arg") or "").strip()
    if stype == "maoyan":
        return _maoyan_src_rows()
    if stype == "douban":
        return _douban_src_rows(arg, src.get("mode") or "score")
    if stype == "bili":
        rows = _bili_rank(arg or "0", 12)
        return [(t, v, ("UP主：" + u) if u else "", l) for t, v, u, l in rows]
    if stype == "biliup":
        return _bili_up_rows(arg, 12)
    if stype == "iqiyi":
        return _iqiyi_rows(arg or "2", 12)
    if stype == "tencent":
        return _tencent_rows(arg or "tv", 12)
    if stype == "youku":
        return _youku_rows(arg or "tv", 12)
    if stype == "url":
        return _fill_url_cast(_url_rows(arg, 20))
    if stype == "rss":
        return _rss_rows(arg, 12)
    raise RuntimeError("不认识的源类型")


class MoviePanel(InfoPanel):
    """影视栏：所有分组都是“源”，由「管理影视源」统一增删改。

    内置六组只是默认写进配置的六条源记录，同样可以停用、改名、删除。
    """

    kind = "movie"
    INTERVAL = 1800000                   # 半小时刷一次就够了

    # ---------- 源列表 ----------
    def srcs(self) -> list:
        data = self.spec.get("srcs")
        if not isinstance(data, list) or not data:
            data = [dict(s) for s in MOVIE_DEFAULT_SRCS]
            self.spec["srcs"] = data
        out = []
        for s in data:
            if not isinstance(s, dict) or not (s.get("name") or "").strip():
                continue
            s.setdefault("on", True)
            out.append(s)
        return out

    def enabled_srcs(self) -> list:
        return [s for s in self.srcs() if s.get("on", True)]

    # ---------- 抓取 ----------
    def _compose(self, srcs: list, got: dict) -> list:
        rows = []
        for i in sorted(got):
            items = [x for x in (got[i] or []) if x and x[0]][:20]
            if not items:
                continue
            name = srcs[i].get("name") or "影视源"
            rows.append(("%s · %d 条" % (name, len(items)), "",
                         MOVIE_HEAD_COL, "", MOVIE_HEAD_COL, "head"))
            for it in items:
                title, right = it[0], it[1]
                # 第 3 位是主演；没有主演就退回第 5 位的年份/类型/集数
                extra = (it[2] if len(it) > 2 else "") or (it[4] if len(it) > 4 else "")
                link = it[3] if len(it) > 3 else ""
                rows.append((title, right, MOVIE_RATE_COL, link,
                             MOVIE_NAME_COL, "", extra))
        return rows

    def fetch(self) -> list:
        """同步版（给不关心渐进的地方用）：等所有源，最多 26 秒。"""
        from concurrent.futures import ThreadPoolExecutor, wait as _wait
        srcs = self.enabled_srcs()
        got = {}
        ex = ThreadPoolExecutor(max_workers=6)
        futs = {ex.submit(_fetch_src, s): i for i, s in enumerate(srcs)}
        done, _pending = _wait(list(futs), timeout=45)
        for fu in done:
            i = futs[fu]
            try:
                got[i] = fu.result(timeout=0) or []
            except Exception:                      # noqa: BLE001
                got[i] = []
        ex.shutdown(wait=False, cancel_futures=True)
        rows = self._compose(srcs, got)
        if rows:
            return _movie_cache_merge(rows, [s.get("name") for s in srcs])
        raise RuntimeError("没有拿到榜单")

    # ---------- 秒开 + 逐源渐进 ----------
    def reload(self) -> None:
        """先用上次结果把窗口画出来（秒开），再一个个源补上。"""
        self._loading = True
        self._stream_final = False
        if not self.rows:
            cached = _filter_srcs(_movie_cache_read(),
                                  [s.get("name") for s in self.enabled_srcs()])
            if cached:
                self.rows = cached
                self.status = "先看上次的 %d 条，正在刷新…" % _count_items(cached)
            else:
                self.status = "正在获取影视源…"
        else:
            self.status = "正在刷新… 已有 %d 条" % _count_items(self.rows)
        self.draw()
        threading.Thread(target=self._stream_work, daemon=True).start()
        self.after(150, self._poll_stream)

    def _stream_work(self) -> None:
        from concurrent.futures import ThreadPoolExecutor, as_completed
        srcs = self.enabled_srcs()
        q = self._q
        got, dead = {}, []
        ex = ThreadPoolExecutor(max_workers=6)
        try:
            futs = {ex.submit(_fetch_src, s): i for i, s in enumerate(srcs)}
            try:
                for fu in as_completed(futs, timeout=45):
                    i = futs[fu]
                    try:
                        got[i] = fu.result(timeout=0) or []
                    except Exception as exc:       # noqa: BLE001
                        got[i] = []
                        dead.append("%s（%s）" % (srcs[i].get("name"), str(exc)[:26]))
                    q.put(("part", self._compose(srcs, got), (len(got), len(srcs))))
            except Exception:                      # 超时的源不再等，先把已有的画出来
                for fu, i in futs.items():
                    if i not in got:
                        dead.append("%s(超时)" % srcs[i].get("name"))
            q.put(("done", self._compose(srcs, got), dead))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    def _poll_stream(self) -> None:
        last = None
        while True:
            try:
                last = self._q.get_nowait()
            except queue.Empty:
                break
        if last:
            tag, rows, info = last
            if tag == "part":
                if rows:
                    self.rows = rows
                self.status = "正在加载… 已完成 %d/%d 个源 · 已有 %d 条" % (
                    info[0], info[1], _count_items(self.rows))
                self.draw()
            elif tag == "done":
                self._loading = False
                if rows:
                    self.rows = _movie_cache_merge(
                        rows, [s.get("name") for s in self.enabled_srcs()])
                    _movie_cache_write(self.rows)
                    self.status = "%s · 更新于 %s" % (self.status_prefix(),
                                                      time.strftime("%H:%M:%S"))
                elif self.rows:
                    self.status = "没刷到新内容，显示的是上次结果"
                else:
                    self.status = "加载失败：%s" % ("；".join(info)[:54] or "没有拿到榜单")
                self.draw()
                self.after(self.INTERVAL, self.reload)
                return
        self.after(150, self._poll_stream)

    def status_prefix(self) -> str:
        n = sum(1 for r in self.rows if not (len(r) > 5 and r[5] == "head"))
        total = len(self.srcs())
        on = len(self.enabled_srcs())
        tail = " · %d 源" % on if total == on else " · %d/%d 源" % (on, total)
        return "%d 条 · 近%d年%s" % (n, MOVIE_YEARS, tail)

    # ---------- 管理 ----------
    # ---- 影视源 ----
    def add_url_source(self) -> None:
        """输入一个影视站列表页地址，直接加成一条网页源。"""
        text = simpledialog.askstring(
            APP_NAME,
            "影视站列表页地址（要代理就写成 代理|网址，\n"
            "例如 http://127.0.0.1:7890|https://www.netflix.com/hk/）：",
            initialvalue="https://", parent=self)
        text = (text or "").strip()
        if not text or text == "https://":
            return
        target = text.split("|")[-1].strip()
        if not target.lower().startswith(("http://", "https://")):
            messagebox.showwarning(APP_NAME, "地址要以 http:// 或 https:// 开头",
                                   parent=self)
            return
        host = urllib.parse.urlparse(target).netloc.replace("www.", "") or "网页源"
        name = host[:18]
        data = self.spec.get("srcs")
        if not isinstance(data, list) or not data:
            data = [dict(s) for s in MOVIE_DEFAULT_SRCS]
        # 同一个站点不重复加，改成更新参数
        for s in data:
            if (s.get("name") or "") == name:
                s["type"], s["arg"], s["on"] = "url", text, True
                break
        else:
            data.append({"name": name, "type": "url", "arg": text, "on": True})
        self.spec["srcs"] = data
        self.panel._save_panels()
        self.reload()

    def manage_sources(self) -> None:
        dlg = MovieSourceDialog(self, self.srcs())
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.spec["srcs"] = dlg.result
        try:
            self.panel._save_panels()
        except Exception:                      # noqa: BLE001
            pass
        self.reload()


class MovieSourceDialog(tk.Toplevel):
    """管理影视源：内置分组 + 自己加的源，全都能增、删、改、启停、排序。"""

    def __init__(self, master, srcs):
        super().__init__(master)
        self.title("管理影视源")
        float_dialog(self, master)
        self.resizable(False, False)
        self.result = None
        self.items = [dict(s) for s in srcs]
        self.sel = -1

        body = tk.Frame(self, padx=12, pady=10)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="影视源（内置分组和自己加的源都在这里；点「启用/停用」控制显示）",
                 anchor="w", font=("Microsoft YaHei", 9, "bold")).grid(
            row=0, column=0, columnspan=4, sticky="w")

        wrap = tk.Frame(body, bd=1, relief="solid")
        wrap.grid(row=1, column=0, columnspan=3, sticky="nw", pady=(4, 4))
        style = ttk.Style(self)
        style.configure("Src.Treeview", font=("Microsoft YaHei", 9), rowheight=22)
        style.configure("Src.Treeview.Heading", font=("Microsoft YaHei", 9))
        self.tree = ttk.Treeview(wrap, columns=("on", "name", "type", "arg"),
                                 show="headings", height=9, style="Src.Treeview",
                                 selectmode="browse")
        for key, text, width in (("on", "状态", 52), ("name", "分组名", 190),
                                 ("type", "类型", 92), ("arg", "参数", 240)):
            self.tree.heading(key, text=text, anchor="w")
            self.tree.column(key, width=width, anchor="w", stretch=False)
        sb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left")
        sb.pack(side="right", fill="y")
        self.tree.bind("<<TreeviewSelect>>", self._pick)
        self.tree.bind("<Double-1>", lambda e: self._toggle())

        side = tk.Frame(body)
        side.grid(row=1, column=3, sticky="n", padx=(8, 0))
        tk.Button(side, text="上移", width=7,
                  command=lambda: self._move(-1)).pack(pady=1)
        tk.Button(side, text="下移", width=7,
                  command=lambda: self._move(1)).pack(pady=1)
        tk.Button(side, text="启用/停用", width=9,
                  command=self._toggle).pack(pady=1)
        tk.Button(side, text="删除", width=7,
                  command=self._del).pack(pady=1)

        form = tk.LabelFrame(body, text="选中项的内容（改完点「保存修改」）",
                             padx=8, pady=6, font=("Microsoft YaHei", 9))
        form.grid(row=2, column=0, columnspan=4, sticky="ew", pady=(2, 4))
        tk.Label(form, text="分组名", font=("Microsoft YaHei", 9)).grid(
            row=0, column=0, sticky="w")
        self.e_name = tk.Entry(form, width=18, font=("Microsoft YaHei", 9))
        self.e_name.grid(row=0, column=1, sticky="w", padx=(4, 12))
        tk.Label(form, text="类型", font=("Microsoft YaHei", 9)).grid(
            row=0, column=2, sticky="w")
        self.type_names = [t[1] for t in MOVIE_SRC_TYPES]
        self.type_keys = [t[0] for t in MOVIE_SRC_TYPES]
        self.v_type = tk.StringVar(value=self.type_names[0])
        om = tk.OptionMenu(form, self.v_type, *self.type_names)
        om.configure(font=("Microsoft YaHei", 9), width=18, relief="groove")
        om["menu"].configure(font=("Microsoft YaHei", 9))
        om.grid(row=0, column=3, sticky="w", padx=(4, 0))

        tk.Label(form, text="参数", font=("Microsoft YaHei", 9)).grid(
            row=1, column=0, sticky="w", pady=(4, 0))
        self.e_arg = tk.Entry(form, width=52, font=("Microsoft YaHei", 9))
        self.e_arg.grid(row=1, column=1, columnspan=3, sticky="w",
                        padx=(4, 0), pady=(4, 0))
        self.hint = tk.Label(form, text="", fg="#666666", anchor="w",
                             font=("Microsoft YaHei", 8), wraplength=430,
                             justify="left")
        self.hint.grid(row=2, column=0, columnspan=4, sticky="w", pady=(2, 0))
        self.v_type.trace_add("write", lambda *a: self._hint())

        btns = tk.Frame(form)
        btns.grid(row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        tk.Button(btns, text="新增一条", width=10,
                  command=self._add).pack(side="left")
        tk.Button(btns, text="保存修改", width=10,
                  command=self._save).pack(side="left", padx=6)
        tk.Button(btns, text="试抓一次", width=10,
                  command=self._test).pack(side="left")

        tk.Label(body, text="订阅地址示例（点一下自动填进参数）", anchor="w",
                 font=("Microsoft YaHei", 9, "bold")).grid(
            row=3, column=0, columnspan=4, sticky="w", pady=(6, 0))
        ex = tk.Frame(body)
        ex.grid(row=4, column=0, columnspan=4, sticky="w")
        for i, (label, stype, sample) in enumerate(MOVIE_RSS_EXAMPLES):
            tk.Button(ex, text=label, font=("Microsoft YaHei", 8),
                      command=lambda s=sample, t=stype: self._use_example(s, t)).grid(
                row=i // 3, column=i % 3, sticky="w", padx=(0, 6), pady=1)
        tk.Label(body, text="注：腾讯/优酷只给片名，程序会自动去豆瓣补评分和主演；\n"
                            "网页源填任意影视站列表页即可，脚本异步加载的站会自动开浏览器渲染"
                            "（首次较慢，之后走缓存）；\n"
                            "Netflix 本机直连是 403，需代理或镜像。加完点「试抓一次」可立刻看效果。",
                 fg="#777777", font=("Microsoft YaHei", 8), justify="left",
                 anchor="w").grid(row=5, column=0, columnspan=4,
                                  sticky="w", pady=(4, 0))

        bottom = tk.Frame(self, pady=8)
        bottom.pack(fill="x")
        tk.Button(bottom, text="确定", width=9, command=self._ok).pack(side="right", padx=6)
        tk.Button(bottom, text="取消", width=9,
                  command=self.destroy).pack(side="right")

        self._refresh()
        px, py = master.winfo_rootx() - 260, master.winfo_rooty() + 40
        self.update_idletasks()
        dw, dh = max(self.winfo_reqwidth(), 660), self.winfo_reqheight()
        px = max(10, min(px, self.winfo_screenwidth() - dw - 10))
        py = max(10, min(py, self.winfo_screenheight() - dh - 40))
        self.geometry("+%d+%d" % (px, py))

    # ---- 列表 ----
    TYPE_SHORT = {"maoyan": "猫眼票房", "douban": "豆瓣榜单", "bili": "B站排行",
                  "biliup": "B站UP主", "iqiyi": "爱奇艺", "tencent": "腾讯视频",
                  "youku": "优酷", "url": "网页链接", "rss": "订阅源"}

    def _refresh(self, keep=None):
        for iid in self.tree.get_children():
            self.tree.delete(iid)
        for s in self.items:
            mark = "启用" if s.get("on", True) else "停用"
            stype = s.get("type") or "?"
            self.tree.insert("", "end", values=(
                mark, s.get("name") or "", self.TYPE_SHORT.get(stype, stype),
                (s.get("arg") or "").strip()))
        kids = self.tree.get_children()
        if not kids:
            self.sel = -1
            return
        idx = 0 if keep is None else keep
        idx = max(0, min(idx, len(kids) - 1))
        self.tree.selection_set(kids[idx])
        self.tree.focus(kids[idx])
        self.tree.see(kids[idx])
        self._pick()

    def _pick(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        kids = list(self.tree.get_children())
        try:
            self.sel = kids.index(sel[0])
        except ValueError:
            return
        s = self.items[self.sel]
        self.e_name.delete(0, "end")
        self.e_name.insert(0, s.get("name") or "")
        stype = s.get("type") or "douban"
        if stype in self.type_keys:
            self.v_type.set(self.type_names[self.type_keys.index(stype)])
        self.e_arg.delete(0, "end")
        self.e_arg.insert(0, s.get("arg") or "")
        self._hint()

    def _hint(self):
        key = self._type_key()
        for t, _label, hint in MOVIE_SRC_TYPES:
            if t == key:
                self.hint.configure(text="参数：%s" % hint)
                return

    def _type_key(self) -> str:
        name = self.v_type.get()
        return self.type_keys[self.type_names.index(name)] if name in self.type_names else "douban"

    def _use_example(self, sample, stype="rss"):
        if stype in self.type_keys:
            self.v_type.set(self.type_names[self.type_keys.index(stype)])
        self.e_arg.delete(0, "end")
        self.e_arg.insert(0, sample)
        self._hint()

    # ---- 试抓 ----
    def _test(self):
        """按表单里当前填的内容试抓一次，把结果或失败原因直接显示出来。"""
        if self.sel < 0 or self.sel >= len(self.items):
            messagebox.showinfo(APP_NAME, "先在列表里选一条。", parent=self)
            return
        src = dict(self.items[self.sel])
        src["name"] = (self.e_name.get() or "").strip() or src.get("name") or "影视源"
        src["type"] = self._type_key()
        src["arg"] = (self.e_arg.get() or "").strip()

        win = tk.Toplevel(self)
        win.title("试抓：%s" % src["name"])
        win.transient(self)
        win.geometry("580x340")
        box = tk.Text(win, wrap="word", font=("Microsoft YaHei", 9),
                      padx=8, pady=8)
        box.pack(fill="both", expand=True, padx=6, pady=6)
        box.insert("end", "正在抓取…\n\n"
                          "直出站一般 2～6 秒；脚本异步加载的站要开浏览器渲染，"
                          "第一次可能 5～18 秒，第二次走缓存就快了。")
        box.configure(state="disabled")

        def _show(msg):
            box.configure(state="normal")
            box.delete("1.0", "end")
            box.insert("end", msg)
            box.configure(state="disabled")

        def _work():
            t0 = time.time()
            try:
                rows = _fetch_src(src)
            except Exception as exc:                   # noqa: BLE001
                msg = "抓取失败（%.1f 秒）\n\n%s\n\n常见原因：\n" % (time.time() - t0, exc) + \
                    "· 地址填的是首页/入口页，不是剧集列表页\n" \
                    "· 站点要代理（写成 代理|网址）\n" \
                    "· 站点被人机校验/登录拦住"
                self.after(0, lambda m=msg: _show(m))
                return
            show = rows[:10]
            lines = ["抓到 %d 条，用时 %.1f 秒" % (len(rows), time.time() - t0), ""]
            for it in show:
                title = (it[0] if it else "") or ""
                cast = ""
                if len(it) > 2 and it[2]:
                    cast = it[2]
                elif len(it) > 4 and it[4]:
                    cast = it[4]
                lines.append("· %s%s" % (title, ("　｜" + cast) if cast else ""))
            if len(rows) > len(show):
                lines.append("… 其余 %d 条略" % (len(rows) - len(show)))
            msg = "\n".join(lines)
            self.after(0, lambda m=msg: _show(m))

        threading.Thread(target=_work, daemon=True).start()

    # ---- 增删改 ----
    def _add(self):
        name = (self.e_name.get() or "").strip() or "新的影视源"
        item = {"name": name, "type": self._type_key(),
                "arg": (self.e_arg.get() or "").strip(), "on": True}
        self.items.append(item)
        self._refresh(len(self.items) - 1)

    def _save(self):
        if self.sel < 0 or self.sel >= len(self.items):
            messagebox.showinfo(APP_NAME, "先在列表里选一条。", parent=self)
            return
        s = self.items[self.sel]
        s["name"] = (self.e_name.get() or "").strip() or s.get("name") or "影视源"
        s["type"] = self._type_key()
        s["arg"] = (self.e_arg.get() or "").strip()
        self._refresh(self.sel)

    def _del(self):
        if self.sel < 0:
            return
        self.items.pop(self.sel)
        self.sel = min(self.sel, len(self.items) - 1)
        self._refresh(self.sel if self.sel >= 0 else None)

    def _toggle(self):
        if self.sel < 0:
            return
        self.items[self.sel]["on"] = not self.items[self.sel].get("on", True)
        self._refresh(self.sel)

    def _move(self, step):
        if self.sel < 0:
            return
        j = self.sel + step
        if 0 <= j < len(self.items):
            self.items[self.sel], self.items[j] = self.items[j], self.items[self.sel]
            self.sel = j
            self._refresh(j)

    def _ok(self):
        if not any(s.get("on", True) for s in self.items):
            messagebox.showinfo(APP_NAME, "至少留一个启用的源。", parent=self)
            return
        self.result = self.items
        self.destroy()

def _stock_row(symbol: str) -> tuple:
    """取一只股票/指数，返回 (名称, 右侧文字, 涨跌色, 链接, 名称色)。"""
    raw = _http_get("https://hq.sinajs.cn/list=" + symbol,
                    {"Referer": "https://finance.sina.com.cn"}, timeout=8)
    text = raw.decode("gbk", "ignore")
    if '"' not in text:
        raise RuntimeError("代码无效")
    body = text.split("=", 1)[1].strip().strip(";").strip('"')
    return _parse_quote(symbol, body)


def _parse_quote(symbol: str, body: str) -> tuple:
    """把新浪行情一行解析成行数据，A 股 / 港股 / 美股分开处理。"""
    parts = (body or "").split(",")
    if not parts or not parts[0].strip():
        raise RuntimeError("代码无效")

    if symbol.startswith("hk"):
        # 英文名,中文名,开,昨收,高,低,现价,涨跌,涨跌幅,…
        if len(parts) < 9:
            raise RuntimeError("代码无效")
        try:
            cur = float(parts[6])
            prev = float(parts[3])
        except Exception:
            raise RuntimeError("没有行情")
        if prev <= 0:
            raise RuntimeError("没有昨收价")
        pct = (cur - prev) / prev * 100.0
        name = (parts[1] or parts[0]).strip()
        return (name, "%.2f  %+.2f%%" % (cur, pct), _pct_color(pct),
                "https://stock.finance.sina.com.cn/hkstock/quotes/%s.html" % symbol[2:],
                (233, 237, 244, 238))

    if symbol.startswith("gb_"):
        # 名称,现价,涨跌幅,时间,涨跌额,开,高,低,…
        if len(parts) < 3:
            raise RuntimeError("代码无效")
        try:
            cur = float(parts[1])
            pct = float(parts[2])
        except Exception:
            raise RuntimeError("没有行情")
        return ((parts[0] or symbol[3:].upper()).strip(),
                "%.2f  %+.2f%%" % (cur, pct), _pct_color(pct),
                "https://stock.finance.sina.com.cn/usstock/quotes/%s.html"
                % symbol[3:].upper(), (233, 237, 244, 238))

    if len(parts) < 6 or not parts[0]:
        raise RuntimeError("代码无效")
    cur = float(parts[3])
    prev = float(parts[2])
    if prev <= 0:
        raise RuntimeError("没有昨收价")
    pct = (cur - prev) / prev * 100.0
    col = _pct_color(pct)
    return (parts[0], "%.2f  %+.2f%%" % (cur, pct), col,
            "https://finance.sina.com.cn/realstock/company/%s/nc.shtml" % symbol,
            (233, 237, 244, 238))


def suggest_symbols(kw: str, limit: int = 12) -> list:
    """按名称/代码搜证券，返回 [(显示名, 新浪代码), …]（A 股、港股、美股）。"""
    from urllib.parse import quote
    kw = (kw or "").strip()
    if not kw:
        return []
    url = "https://suggest3.sinajs.cn/suggest/type=&key=" + quote(kw)
    raw = _http_get(url, {"Referer": "https://finance.sina.com.cn"}, timeout=6)
    text = raw.decode("gbk", "ignore")
    m = re.search(r'="(.*)"', text, re.S)
    if not m:
        return []
    out, seen = [], set()
    for item in m.group(1).split(";"):
        f = item.split(",")
        if len(f) < 5:
            continue
        typ, name = f[1], (f[4] or f[0]).strip()
        if not name:
            continue
        if typ == "11":
            sym = f[3] if f[3][:2] in ("sh", "sz", "bj") else norm_symbol(f[2])
        elif typ == "31":
            sym = "hk" + f[2].zfill(5)[-5:]
        elif typ == "41":
            sym = "gb_" + f[3].lower()
        else:
            continue
        if not sym or sym in seen:
            continue
        seen.add(sym)
        out.append((name, sym))
        if len(out) >= limit:
            break
    return out


def _fund_row(code: str) -> tuple:
    """取一只基金净值。新浪格式：名称,单位净值,累计净值,前一日净值,日期,规模(亿)。"""
    raw = _http_get("https://hq.sinajs.cn/list=f_" + code,
                    {"Referer": "https://finance.sina.com.cn"}, timeout=5)
    text = raw.decode("gbk", "ignore")
    if '"' not in text:
        raise RuntimeError("代码无效")
    body = text.split("=", 1)[1].strip().strip(";").strip('"')
    parts = body.split(",")
    if len(parts) < 4 or not parts[0]:
        raise RuntimeError("代码无效")
    cur = float(parts[1])
    prev = float(parts[3])
    pct = ((cur - prev) / prev * 100.0) if prev > 0 else 0.0
    col = _pct_color(pct)
    return (parts[0], "%.4f  %+.2f%%" % (cur, pct), col,
            "https://fund.eastmoney.com/%s.html" % code,
            (233, 237, 244, 238))


def _pct_color(pct: float):
    if pct > 0.001:
        return (240, 96, 96, 255)                 # 涨：红
    if pct < -0.001:
        return (86, 206, 136, 255)                # 跌：绿
    return (216, 223, 234, 255)


class StockPanel(InfoPanel):
    kind = "stock"
    INTERVAL = 30000

    def fetch(self) -> list:
        syms = list(self.spec.get("symbols") or STOCK_DEFAULT)
        stocks = [str(s) for s in syms if not str(s).lower().startswith("f:")]
        funds = [str(s)[2:].strip() for s in syms if str(s).lower().startswith("f:")]
        rows = []
        if stocks:
            raw = _http_get("https://hq.sinajs.cn/list=" + ",".join(stocks),
                            {"Referer": "https://finance.sina.com.cn"}, timeout=8)
            text = raw.decode("gbk", "ignore")
            for line in text.replace("\n", "").split(";"):
                line = line.strip()
                if "hq_str_" not in line or '"' not in line:
                    continue
                head, body = line.split("=", 1)
                symbol = head.split("hq_str_")[-1].strip()
                body = body.strip().strip(";").strip('"')
                try:
                    rows.append(_parse_quote(symbol, body))
                except Exception:                 # noqa: BLE001
                    continue
        for code in funds:
            try:
                rows.append(_fund_row(code))
            except Exception:                     # noqa: BLE001
                continue
        if not rows:
            raise RuntimeError("没有取到行情，检查代码或网络")
        return rows

    def status_prefix(self) -> str:
        return "%d 只 · 每 30 秒刷新" % len(self.rows)


# ---------- 商品栏：国内油价 / 黄金 / 比特币 ----------
MARKET_ITEMS = [
    {"key": "oil92", "name": "92号汽油", "unit": "元/升"},
    {"key": "oil95", "name": "95号汽油", "unit": "元/升"},
    {"key": "oil0", "name": "0号柴油", "unit": "元/升"},
    {"key": "nf_AU0", "name": "黄金", "unit": "元/克"},
    {"key": "btc", "name": "比特币", "unit": "USDT"},
    {"key": "eth", "name": "以太坊", "unit": "USDT"},
]
MARKET_DEFAULT = ["oil92", "oil95", "oil0", "nf_AU0"]
OIL_GRADES = {"oil92": "92", "oil95": "95", "oil0": "0"}
OIL_PROVINCES = [
    ("吉林", "jilin"), ("北京", "beijing"), ("天津", "tianjin"), ("上海", "shanghai"),
    ("重庆", "chongqing"), ("河北", "hebei"), ("山西", "shanxi"), ("陕西", "shanxi-3"),
    ("内蒙古", "neimenggu"), ("辽宁", "liaoning"), ("黑龙江", "heilongjiang"),
    ("江苏", "jiangsu"), ("浙江", "zhejiang"), ("安徽", "anhui"), ("福建", "fujian"),
    ("江西", "jiangxi"), ("山东", "shandong"), ("河南", "henan"), ("湖北", "hubei"),
    ("湖南", "hunan"), ("广东", "guangdong"), ("广西", "guangxi"), ("海南", "hainan"),
    ("四川", "sichuan"), ("贵州", "guizhou"), ("云南", "yunnan"), ("西藏", "xizang"),
    ("甘肃", "gansu"), ("青海", "qinghai"), ("宁夏", "ningxia"), ("新疆", "xinjiang"),
]
_CRYPTO_SYM = {"btc": "BTCUSDT", "eth": "ETHUSDT"}


def _oil_prices(slug: str) -> dict:
    """国内成品油零售价（元/升）：92#、95#、0#。数据来自汽油价格网省级页面。"""
    html = _http_get("http://www.qiyoujiage.com/%s.shtml" % slug, timeout=8) \
        .decode("utf-8", "ignore")
    out = {}
    for name, val in re.findall(r"<dt>([^<]*)</dt>\s*<dd>([^<]*)</dd>", html):
        name = (name or "").strip()
        val = (val or "").strip()
        if not val or not re.match(r"^[0-9]+(\.[0-9]+)?$", val):
            continue
        if "92#" in name:
            out["92"] = val
        elif "95#" in name:
            out["95"] = val
        elif "0#" in name and "柴" in name:
            out["0"] = val
    return out


def _crypto_price(key: str) -> tuple:
    """币价：先用币安只读镜像，失败再试 gate.io。返回 (价格, 24 小时涨跌幅)。"""
    import json as _json
    sym = _CRYPTO_SYM.get(key, "BTCUSDT")
    try:
        url = "https://data-api.binance.vision/api/v3/ticker/24hr?symbol=" + sym
        d = _json.loads(_http_get(url, timeout=6).decode("utf-8", "ignore"))
        return float(d["lastPrice"]), float(d.get("priceChangePercent") or 0)
    except Exception:
        pass
    pair = sym[:-4] + "_" + sym[-4:]
    url = "https://api.gateio.ws/api/v4/spot/tickers?currency_pair=" + pair
    d = _json.loads(_http_get(url, timeout=6).decode("utf-8", "ignore"))
    if not d:
        raise RuntimeError("币价没取到")
    return float(d[0]["last"]), float(d[0].get("change_percentage") or 0)


class MarketPanel(InfoPanel):
    kind = "market"
    INTERVAL = 60000

    def fetch(self) -> list:
        valid = {m["key"] for m in MARKET_ITEMS}
        keys = [k for k in (self.spec.get("keys") or MARKET_DEFAULT) if k in valid]
        if not keys:
            keys = list(MARKET_DEFAULT)
        names = {m["key"]: m["name"] for m in MARKET_ITEMS}
        rows = []
        sina = [k for k in keys if k.startswith(("hf_", "nf_"))]
        crypto = [k for k in keys if k in _CRYPTO_SYM]
        oil = [k for k in keys if k in OIL_GRADES]

        if oil:
            slug = str(self.spec.get("province") or "jilin")
            try:
                prices = _oil_prices(slug)
            except Exception:                     # noqa: BLE001
                prices = {}
            for k in oil:
                grade = OIL_GRADES[k]
                if grade in prices:
                    rows.append((names.get(k, k),
                                 "%s 元/升" % prices[grade], (222, 228, 242, 238),
                                 "http://www.qiyoujiage.com/%s.shtml" % slug,
                                 (233, 237, 244, 238)))

        if sina:
            raw = _http_get("https://hq.sinajs.cn/list=" + ",".join(sina),
                            {"Referer": "https://finance.sina.com.cn"}, timeout=6)
            text = raw.decode("gbk", "ignore")
            got = {}
            for line in text.replace("\n", "").split(";"):
                line = line.strip()
                if "hq_str_" not in line or '"' not in line:
                    continue
                head, body = line.split("=", 1)
                symbol = head.split("hq_str_")[-1].strip()
                parts = body.strip().strip(";").strip('"').split(",")
                try:
                    if symbol.startswith("hf_"):
                        # 最新,,买,卖,最高,最低,时间,昨收,开盘,…
                        cur, prev = float(parts[0]), float(parts[7])
                    else:
                        # 名称,时间,开,高,低,昨收,买,卖,最新,结算,昨结算,…
                        cur, prev = float(parts[8]), float(parts[10])
                        if prev <= 0:
                            prev = float(parts[2])
                except Exception:
                    continue
                if prev <= 0:
                    continue
                got[symbol] = (cur, (cur - prev) / prev * 100.0)
            for k in sina:
                if k in got:
                    cur, pct = got[k]
                    rows.append((names.get(k, k), _fmt_price(cur) + "  " + "%+.2f%%" % pct,
                                 _pct_color(pct),
                                 "https://finance.sina.com.cn/money/globalindex/" if k.startswith("hf_")
                                 else "https://finance.sina.com.cn/futures/quotes/%s.shtml" % k.upper(),
                                 (233, 237, 244, 238)))
        for k in crypto:
            try:
                cur, pct = _crypto_price(k)
            except Exception:                     # noqa: BLE001
                continue
            rows.append((names.get(k, k.upper()), _fmt_price(cur) + "  " + "%+.2f%%" % pct,
                         _pct_color(pct),
                         "https://www.binance.com/zh-CN/trade/%s" % _CRYPTO_SYM[k],
                         (233, 237, 244, 238)))
        if not rows:
            raise RuntimeError("没取到商品行情，检查网络")
        return rows

    def status_prefix(self) -> str:
        base = "%d 个品种 · 每 60 秒刷新" % len(self.rows)
        keys = self.spec.get("keys") or []
        if any(k in OIL_GRADES for k in keys):
            slug = str(self.spec.get("province") or "jilin")
            prov = {s: n for n, s in OIL_PROVINCES}.get(slug)
            if prov:
                base = "%d 个品种（%s油价） · 每 60 秒刷新" % (len(self.rows), prov)
        return base


def _fmt_price(v: float) -> str:
    if v >= 10000:
        return "{:,.2f}".format(v)
    if v >= 10:
        return "%.2f" % v
    return "%.3f" % v


# ---------------- 剪贴板历史：后台常驻采集 ----------------
# 以前只有「剪贴板历史」窗口开着的时候才轮询，窗口一关复制什么都留不下，
# 用户看到的就是"复制了好多，一条都没存住"。现在由桌面助手这个常驻进程
# 后台盯着系统剪贴板，窗口只负责展示和删除。
_CLIP_MAX = 60
_CLIP_MAX_CHARS = 4000
_clip_lock = threading.Lock()


def _clip_store_path() -> Path:
    return CONFIG_DIR / "clipboard.json"


def _clip_read() -> list:
    try:
        data = json.loads(_clip_store_path().read_text(encoding="utf-8"))
    except Exception:                              # noqa: BLE001
        return []
    if not isinstance(data, list):
        return []
    return [str(x) for x in data if str(x).strip()]


def _clip_write(items: list) -> None:
    """先写临时文件再替换，别让同时读它的窗口读到半个 JSON。"""
    try:
        p = _clip_store_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[:_CLIP_MAX], ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
    except Exception:                              # noqa: BLE001
        pass


def _clip_get_text() -> str:
    """直接读系统剪贴板（CF_UNICODETEXT），不依赖任何 Tk 窗口。"""
    try:
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        if not u.OpenClipboard(None):
            return ""
        try:
            u.GetClipboardData.restype = ctypes.c_void_p
            h = u.GetClipboardData(13)             # CF_UNICODETEXT
            if not h:
                return ""
            k.GlobalLock.restype = ctypes.c_void_p
            p = k.GlobalLock(ctypes.c_void_p(h))
            if not p:
                return ""
            try:
                return ctypes.wstring_at(p) or ""
            finally:
                k.GlobalUnlock(ctypes.c_void_p(h))
        finally:
            u.CloseClipboard()
    except Exception:                              # noqa: BLE001
        return ""


def _clip_add(text: str) -> None:
    text = (text or "").strip()
    if not text:
        return
    text = text[:_CLIP_MAX_CHARS]
    with _clip_lock:
        items = [x for x in _clip_read() if x != text]
        items.insert(0, text)
        _clip_write(items)


def _clip_watch_loop() -> None:
    last = None
    while True:
        try:
            t = _clip_get_text()
            if t and t != last:
                last = t
                _clip_add(t)
        except Exception:                          # noqa: BLE001
            pass
        time.sleep(1.0)


class GlassPanel:
    _todo_tick_started = False
    _clip_tick_started = False

    def __init__(self, master=None, box: dict | None = None) -> None:
        self.cfg = load_cfg()
        # box 为 None 时是主面板（跟着桌面走）；给一个 dict 就是一个「收纳盒」
        # 窗口——独立的桌面助手面板，装用户自己放进去的东西。
        self.box = box
        self.box_id = (box or {}).get("id")
        self.overrides: dict = dict(self.cfg.get("overrides") or {})
        self.hidden: set = set(self.cfg.get("hidden") or [])
        self.items: list[Item] = []
        self.icon_cache: dict = {}
        self._menus: list = []
        self._pt = ctypes.wintypes.POINT()
        self._menu_poll_on = False
        self._clicked = False
        self._click_pos = (0, 0)
        self._hook = None
        self._hook_proc = None
        self.hits: list[tuple[int, int, int, int, str, object]] = []
        self.scroll = 0
        self.hover = None
        self.sel_key = None      # 当前单击选中的条目（用 _key 记录，重扫后还能对上）
        self.collapsed = bool(self.cfg.get("collapsed"))
        self.locked = bool(self.cfg.get("locked"))
        self.icon_size = int(self.cfg.get("icon_size") or 18)
        if self.icon_size not in (16, 18, 22, 26):
            self.icon_size = 18          # 旧版本存过 32/40，这里统一回落到中号
        self.opacity = float(self.cfg.get("opacity") or 1.0)
        if self.opacity < 0.9:
            self.opacity = 1.0          # 旧配置的半透明会把背景字透出来，统一回满
        # 背景模式：glass=毛玻璃底板，clear=完全透明（只有文字和图标）
        self.bg_mode = str(self.cfg.get("bg") or "clear")
        if self.bg_mode not in ("glass", "clear"):
            self.bg_mode = "clear"
        self.title = str((box or self.cfg).get("title")
                         or ("收纳盒" if box else "桌面"))
        self.view = str((box or self.cfg).get("view") or "list")
        if self.view not in ("list", "icon"):
            self.view = "list"
        self.titles: dict = dict(self.cfg.get("titles") or {})
        # 待办清单：{清单名: [[内容, 是否完成], ...]}
        self.todos: dict = dict(self.cfg.get("todos") or {})
        self._todo_wins: dict = {}
        self._box_wins: dict = {}
        self._info_wins: dict = {}
        # 桌面图标交给助手显示：开启后桌面那层图标会被藏起来，只在面板里看得到
        self.hide_desk = bool(self.cfg.get("hide_desktop", False)) and box is None
        # 助手「收纳」的绝对路径清单。进了这个清单 = 设隐藏属性，
        # 桌面看不到、面板里有；拖出面板 = 去掉隐藏属性，桌面重新显示。
        self.lib: list = [] if box is not None else [str(x) for x in
                                                     (self.cfg.get("lib") or [])]
        # 被放回桌面的系统图标（此电脑/网络/回收站）：在助手列表里就不出现了
        self.sys_out: set = set() if box is not None else set(
            self.cfg.get("sys_out") or [])
        self._drag_item = None
        self._ghost = None
        self._ghost_img = None
        self.row_h = max(22, self.icon_size + 8)

        if master is None:
            self.root = tk.Tk()
        else:
            self.root = tk.Toplevel(master)
        self.root.title(APP_NAME if box is None else "收纳盒")
        self.root.overrideredirect(True)
        src = box or self.cfg
        w = int(src.get("w") or (180 if box else 268))
        h = int(src.get("h") or (260 if box else 320))
        x = int(src.get("x") if src.get("x") is not None else (60 if not box else 400))
        y = int(src.get("y") if src.get("y") is not None else (200 if not box else 260))
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        # 层级：默认贴着桌面层（不遮挡浏览器等普通窗口），需要置顶可在右键菜单打开
        try:
            self.root.attributes("-topmost", bool(self.cfg.get("always_on_top", False)))
        except Exception:
            pass
        try:
            self.root.configure(bg=KEY_COLOR)
            self.root.attributes("-transparentcolor", KEY_COLOR)
            self.root.attributes("-alpha", max(0.5, min(1.0, self.opacity)))
        except Exception:
            pass
        self._install_click_hook()
        self.canvas = tk.Canvas(self.root, highlightthickness=0, bd=0, bg=KEY_COLOR)
        self.canvas.pack(fill="both", expand=True)
        self._img_item = self.canvas.create_image(0, 0, anchor="nw")
        self._hover_item = self.canvas.create_rectangle(0, 0, 0, 0, outline="",
                                                        fill="#FFFFFF", width=0,
                                                        stipple="gray12", state="hidden")
        self._photo = None
        self._base = None
        self._drag = None
        self._resize = None
        self._moved = False
        self._press_at = (0, 0)
        self._press_root = (0, 0)

        self._bind()
        if self.box is None:
            self._migrate_lib()
            # 上次异常退出留下的东西：先放回桌面，别让人一开机就找不着
            try:
                self._release_stale_lib()
            except Exception:                     # noqa: BLE001
                pass
        try:
            self.root.protocol("WM_DELETE_WINDOW", self.quit)
        except Exception:                         # noqa: BLE001
            pass
        self.scan()
        self._drop = _DropTarget(self.root, self.on_drop)
        self.root.after(200, self._poll_drop)
        self.root.after(60, self._apply_zorder)
        self.root.after(80, self.refresh_all)
        # 遮挡检测只用来「记状态」，不再自动重抓底图：抓屏这一步会让窗口
        # 瞬间变全透明，肉眼就是闪一下，遮挡物一移开就闪谁都受不了。
        # 新底图只在锁定、拖完位置、改尺寸/背景这几个明确时机取一次。
        self._covered = False
        self._was_covered = False
        self._floating = False      # 点过这块面板 = 暂时浮起来
        self._float_deadline = 0.0  # 停手几秒后自动回到底层
        self._last_repaint = 0.0
        self._repaint_job = None
        self.root.after(700, self._watch_cover)
        # 点哪块面板，哪块就在最上面（否则旁边那块会把它盖住）
        try:
            self.root.bind("<Button-1>", self._float_top, add="+")
        except Exception:                         # noqa: BLE001
            pass
        self.root.after(1500, self._retry_sys_icons)
        self._toasts = []
        # 提醒只由一个实例（主面板）来跑，收纳盒是同一个进程里的另外几个 GlassPanel，
        # 不然同一条待办会被弹好几次
        if not GlassPanel._todo_tick_started:
            GlassPanel._todo_tick_started = True
            self.root.after(3000, self.todo_reminder_tick)
        # 剪贴板历史由后台线程一直记（跟窗口开没开无关），只起一次
        if not GlassPanel._clip_tick_started:
            GlassPanel._clip_tick_started = True
            threading.Thread(target=_clip_watch_loop, daemon=True).start()
        if self.hide_desk:
            self.root.after(900, self._hide_watch)

    # ---------- 收纳：助手 <-> 桌面 ----------
    def _migrate_lib(self) -> None:
        """收进助手 = 文件真的搬进 LIB_DIR，桌面才不会还挂着一个图标。

        （老版本试过只给文件打「隐藏」标记，可这台机器上桌面那层由
         360 桌面服务绘制，隐藏属性不管用，图标照样显示，所以改成搬移。）
        """
        recs, legacy = [], False
        for rec in (self.cfg.get("lib") or []):
            if isinstance(rec, dict) and rec.get("name"):
                recs.append(rec)
            elif isinstance(rec, str):
                legacy = True                     # 旧版存的纯路径，顺手把隐藏撤了
                p = Path(rec)
                try:
                    if p.exists() and has_hidden_attr(p):
                        set_hidden_attr(p, False)
                except OSError:
                    pass
        self.lib = recs
        if legacy:
            self.cfg["lib"] = recs
            refresh_shell()
        if self.cfg.get("hide_desktop"):
            set_desktop_icons(True)               # 逐项搬移替代整层隐藏
            self.hide_desk = False
            self.cfg["hide_desktop"] = False
        save_cfg(self.cfg)
        try:
            self._apply_sys_hidden()              # 默认：系统图标也只在助手里显示
        except Exception:                         # noqa: BLE001
            pass
        if not self.cfg.get("lib_ask") and not recs:
            self.cfg["lib_ask"] = True
            save_cfg(self.cfg)
            self.root.after(1200, self._ask_stow_all)

    def _desktop_files(self) -> list:
        out = []
        for d in desktop_dirs():
            try:
                entries = sorted(d.iterdir(), key=lambda q: q.name.lower())
            except OSError:
                continue
            for p in entries:
                low = p.name.lower()
                if low in ("desktop.ini", "thumbs.db") or low.startswith("~$"):
                    continue
                if str(p) in self.hidden:
                    continue
                out.append(str(p))
        return out

    def _ask_stow_all(self) -> None:
        files = self._desktop_files()
        if not files:
            return
        if not messagebox.askyesno(
                APP_NAME,
                "桌面助手已经可以用了。\n\n"
                "要把桌面上现有的 %d 个图标一次性收进助手吗？\n"
                "收进后桌面不再显示它们，随时可以拖回来，或右键「全部放回桌面」。\n\n"
                "（「此电脑 / 网络 / 回收站」已经收进助手，桌面不显示了）"
                % len(files), parent=self.root):
            return
        self.absorb(files)

    def stow_all_lib(self) -> None:
        """菜单入口：桌面上的图标全部收进助手（文件搬进 LIB_DIR，桌面不再显示）。"""
        files = self._desktop_files()
        if not files:
            messagebox.showinfo(APP_NAME, "桌面上已经没有可收进助手的项目了。",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                APP_NAME,
                "把桌面上的 %d 个图标收进助手？\n\n"
                "文件会被搬到程序目录的 lib 文件夹，桌面不再显示；\n"
                "随时可以拖回桌面，或右键「把助手里的东西全部放回桌面」。"
                % len(files), parent=self.root):
            return
        n = self.absorb(files)
        if n > 0:
            messagebox.showinfo(APP_NAME, "已收进 %d 个。" % n, parent=self.root)

    def _lib_path(self, rec: dict) -> Path:
        return LIB_DIR / str(rec.get("name") or "")

    # ---------- 此电脑 / 网络 / 回收站：桌面不画，助手里有 ----------
    def _apply_sys_hidden(self) -> None:
        for name, guid in SHELL_ITEMS:
            try:
                set_system_icon_hidden(guid, guid not in self.sys_out)
            except Exception:                     # noqa: BLE001
                pass
        try:
            refresh_system_icons()
        except Exception:                         # noqa: BLE001
            pass
        refresh_shell()

    def set_sys_out(self, guid: str, out: bool) -> None:
        """out=True 放回桌面（桌面显示、助手移除）；False 收回助手。"""
        if not guid:
            return
        if out:
            self.sys_out.add(guid)
        else:
            self.sys_out.discard(guid)
        self.cfg["sys_out"] = sorted(self.sys_out)
        save_cfg(self.cfg)
        try:
            set_system_icon_hidden(guid, not out)
            refresh_system_icons()
        except Exception:                         # noqa: BLE001
            pass
        refresh_shell()
        self.scan()
        self.refresh_all()

    def take_sys_back(self) -> None:
        """一键：此电脑/网络/回收站全部收回助手（桌面不再显示）。"""
        for name, guid in SHELL_ITEMS:
            try:
                set_system_icon_hidden(guid, True)
            except Exception:                     # noqa: BLE001
                pass
        try:
            refresh_system_icons()
        except Exception:                         # noqa: BLE001
            pass
        self.sys_out = set()
        self.cfg["sys_out"] = []
        save_cfg(self.cfg)
        refresh_shell()
        self.scan()
        self.refresh_all()

    def _lg(self, msg: str) -> None:
        if not os.environ.get("VSTART_DL_DEBUG"):
            return
        try:
            with open(str(_log_dir() / "drop-debug.log"), "a", encoding="utf-8") as f:
                f.write("%s [panel] %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    def absorb(self, paths) -> int:
        """把东西收进助手：文件搬进 LIB_DIR，桌面上的图标随之消失。"""
        if self.box is not None:
            return -1
        self._lg("absorb start %r" % (paths,))
        try:
            LIB_DIR.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._lg("mkdir fail %r" % (exc,))
            messagebox.showerror(APP_NAME, "创建收纳目录失败：%s" % exc, parent=self.root)
            return -1
        known = {str(r.get("src", "")).lower() for r in self.lib}
        n = 0
        for s in paths or []:
            src = Path(s)
            try:
                if not src.exists() or str(src).lower() in known:
                    continue
            except OSError:
                continue
            dst = LIB_DIR / src.name
            k = 2
            while dst.exists():
                dst = LIB_DIR / ("%s (%d)%s" % (src.stem, k, src.suffix))
                k += 1
            self._lg("move %r -> %r" % (str(src), str(dst)))
            try:
                _move_path(src, dst)
            except Exception as exc:              # noqa: BLE001
                self._lg("move fail %r" % (exc,))
                messagebox.showwarning(APP_NAME, "「%s」搬不进来：%s" % (src.name, exc),
                                       parent=self.root)
                continue
            self.lib.append({"src": str(src), "name": dst.name})
            known.add(str(src).lower())
            n += 1
        self._lg("moved n=%r" % (n,))
        if n:
            self.cfg["lib"] = self.lib
            save_cfg(self.cfg)
            refresh_shell()
            self._lg("cfg saved")
            self.scan()
            self._lg("scanned items=%d" % len(self.items))
            self.refresh_all()
            self._lg("refreshed")
        return n

    def _release_one(self, rec: dict) -> bool:
        cur = self._lib_path(rec)
        src = Path(str(rec.get("src") or ""))
        if not src.name:
            return False
        if not src.parent.exists():               # 原目录没了就放回桌面根
            desk = self._desktop()
            if desk is None:
                return False
            src = desk / src.name
        dst = src if not src.exists() else unique_path(src.parent, src.stem, src.suffix)
        try:
            if cur.exists():
                _move_path(cur, dst)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showwarning(APP_NAME, "「%s」放不回去：%s" % (cur.name, exc),
                                   parent=self.root)
            return False
        if rec in self.lib:
            self.lib.remove(rec)
        return True

    def release_to_desktop(self, item: "Item") -> None:
        """把条目放回桌面：文件搬回原位置，助手列表里同步移除。"""
        if item is None or item.path is None or self.box is not None:
            return
        rec = None
        for r in self.lib:
            try:
                if self._lib_path(r) == Path(item.path):
                    rec = r
                    break
            except OSError:
                continue
        if rec is None:
            return
        if not self._release_one(rec):
            return
        self.cfg["lib"] = self.lib
        save_cfg(self.cfg)
        refresh_shell()
        self.scan()
        self.refresh_all()

    def release_all(self) -> None:
        if self.box is not None:
            return
        if not self.lib:
            messagebox.showinfo(APP_NAME, "助手里现在是空的。", parent=self.root)
            return
        if not messagebox.askyesno(APP_NAME, "把助手里的 %d 个项目全部放回桌面？"
                                   % len(self.lib), parent=self.root):
            return
        for rec in list(self.lib):
            self._release_one(rec)
        self.cfg["lib"] = self.lib
        # 系统图标也一起放回桌面（否则「全部放回」后它们还只在助手里）
        try:
            for _n, _g in SHELL_ITEMS:
                set_system_icon_hidden(_g, False)
            self.sys_out = {g for _n, g in SHELL_ITEMS}
            self.cfg["sys_out"] = sorted(self.sys_out)
            refresh_system_icons()
        except Exception:                         # noqa: BLE001
            pass
        save_cfg(self.cfg)
        refresh_shell()
        self.scan()
        self.refresh_all()

    # ---------- 桌面图标 ----------
    def _hide_watch(self) -> None:
        """explorer 重启或刷新后图标会冒出来，这里盯着，一旦露头就再藏回去。"""
        if not self.hide_desk:
            return
        try:
            if desktop_icons_visible():
                if set_desktop_icons(False) is None:
                    # 图标刚藏起来，底板要重抓一次，别留着带图标的老画面
                    self.root.after(500, self.refresh_all)
        except Exception:
            pass
        try:
            self.root.after(2500, self._hide_watch)
        except Exception:
            pass

    def set_hide_desk(self, on: bool) -> None:
        self.hide_desk = bool(on)
        self.cfg["hide_desktop"] = self.hide_desk
        save_cfg(self.cfg)
        err = set_desktop_icons(not self.hide_desk)
        if err:
            messagebox.showerror(APP_NAME, err, parent=self.root)
            return
        if self.hide_desk:
            self.root.after(300, self._hide_watch)
        self.draw()

    def _hwnd(self) -> int:
        try:
            self.root.update_idletasks()
            hwnd = int(self.root.winfo_id())
            u = ctypes.windll.user32
            u.GetAncestor.restype = ctypes.c_void_p
            root_hwnd = u.GetAncestor(ctypes.c_void_p(hwnd), 2)   # GA_ROOT
            return int(root_hwnd or hwnd)
        except Exception:
            return 0

    def _float_top(self, _e=None) -> None:
        """点到这块面板就升到普通窗口层顶部，停手 4 秒后再回到底层。

        点的瞬间它在最上面（不会被旁边的面板盖住）；不碰它的时候它就该
        老老实实待在桌面层，绝不占着浏览器前面——这是用户反复强调的点。
        """
        try:
            if bool(self.cfg.get("always_on_top", False)):
                return
            self._floating = True
            self._float_ts = time.time()
            hwnd = self._hwnd()
            if not hwnd:
                return
            ctypes.windll.user32.SetWindowPos(
                ctypes.c_void_p(hwnd), ctypes.c_void_p(0), 0, 0, 0, 0,
                0x0002 | 0x0001)                    # HWND_TOP | NOMOVE | NOSIZE
            sink_others(hwnd)                       # 其它面板退回桌面层
            try:
                self.root.after(4000, self._settle)  # 停手回底，只排一次
            except Exception:                       # noqa: BLE001
                pass
        except Exception:                          # noqa: BLE001
            pass

    def _settle(self) -> None:
        """停手 4 秒后沉回桌面层，只由点击排程触发，没有周期轮询。"""
        try:
            if time.time() - float(getattr(self, "_float_ts", 0)) < 3.5:
                return
            if getattr(self, "_drag", None) or getattr(self, "_resize", None):
                self._floating = False
                try:
                    self.root.after(2000, self._settle)
                except Exception:                   # noqa: BLE001
                    pass
                return
            if bool(self.cfg.get("always_on_top", False)):
                return
            self._floating = False
            sink_group(None)
        except Exception:                          # noqa: BLE001
            pass

    def _apply_zorder(self) -> None:
        """层级：默认贴桌面层（不遮挡浏览器）；打开「总在最前」才浮在最上。"""
        on = bool(self.cfg.get("always_on_top", False))
        try:
            u = ctypes.windll.user32
            hwnd = self._hwnd()
            if not hwnd:
                return
            gwl = u.GetWindowLongW(hwnd, -20)          # GWL_EXSTYLE
            if on:
                # 浮在普通窗口之上，但仍加 WS_EX_NOACTIVATE：不抢焦点，
                # 否则第一下点击只用来激活窗口，表现为“点了没反应 / 双击失效”。
                u.SetWindowLongW(hwnd, -20, gwl | 0x08000000)
                u.SetWindowPos(ctypes.c_void_p(hwnd), ctypes.c_void_p(-1), 0, 0, 0, 0,
                               0x0002 | 0x0001 | 0x0010)   # NOMOVE|NOSIZE|NOACTIVATE
                try:
                    self.root.lift()
                except Exception:
                    pass
            else:
                want = gwl | 0x08000000                 # WS_EX_NOACTIVATE
                if gwl != want:
                    u.SetWindowLongW(hwnd, -20, want)
                if bool(getattr(self, "_floating", False)):
                    return                              # 用户点过它，别再压下去
                if at_z_bottom(hwnd):
                    return                              # 已在最底，不碰 Z 序
                # 沉到 Z 序最底层：任何应用窗口（浏览器/资源管理器/聊天框）都会
                # 自动盖住它，不会再挡住视线。仍留在桌面图标层之上，所以点得到、
                # 也能接拖放。
                sink_to_bottom(hwnd)
        except Exception:
            pass

    def _watch_cover(self) -> None:
        """盯着遮挡状态，只记录、不重抓。

        以前这里发现「遮挡物移开」就立刻重新抓底图 + 整窗重画，而抓屏前必须
        把窗口设成全透明再抓，所以每移开一次就闪一下，拖个窗口路过要闪好几回。
        现在退成纯标记：移开后沿用原来那张底板，不抓屏、不重画、不闪。
        真正需要新底图的时机只有三个——点「锁定」、拖完位置、改尺寸/背景。
        """
        try:
            hwnd = self._hwnd()
            if hwnd and self.root.winfo_viewable():
                u = ctypes.windll.user32
                u.WindowFromPoint.restype = ctypes.c_void_p
                u.WindowFromPoint.argtypes = [wintypes.POINT]
                u.GetAncestor.restype = ctypes.c_void_p
                u.GetAncestor.argtypes = [ctypes.c_void_p, wintypes.UINT]

                def _root_of(px, py):
                    top = int(u.WindowFromPoint(wintypes.POINT(int(px), int(py))) or 0)
                    if not top:
                        return 0
                    return int(u.GetAncestor(ctypes.c_void_p(top), 2) or top)

                x0, y0 = self.root.winfo_rootx(), self.root.winfo_rooty()
                w = max(1, self.root.winfo_width())
                h = max(1, self.root.winfo_height())
                # 内缩取样：圆角和 1px 边框是 key 色，会穿透命中下层窗口，
                # 拿它们当采样点会造成误判。
                ix, iy = max(3, int(w * 0.16)), max(3, int(h * 0.10))
                xs = (x0 + ix, x0 + w // 2, x0 + w - ix)
                ys = (y0 + iy, y0 + h // 2, y0 + h - iy)
                pts = [(px, py) for px in xs for py in ys]
                hits = 0
                for px, py in pts:
                    if _root_of(px, py) == int(hwnd):
                        hits += 1
                # 完全被盖住（一个点都不剩）：这时候抓屏只会抓到自己上层的残影，
                # 得让 refresh_bg 用旧底板撑着。
                self._covered = hits <= 1
                self._cover_hits = hits
                self._was_covered = hits < len(pts)
                # 这里不再自动压底：层级只由用户点击决定，后台不自己动窗口。
        except Exception:                         # noqa: BLE001
            pass
        # 1.5 秒一轮足够：只是几个 WindowFromPoint，不抓屏，也几乎不吃 CPU。
        try:
            self.root.after(1500, self._watch_cover)
        except Exception:                         # noqa: BLE001
            pass

    def _repaint_after_cover(self) -> None:
        """保留给老配置/老调用，现在只做一次重绘，不重新抓屏。"""
        self._repaint_job = None
        try:
            self.root.update_idletasks()
            self.draw()
            self.root.update_idletasks()
        except Exception as exc:                  # noqa: BLE001
            self._lg("repaint after cover err %r" % (exc,))

    def set_always_on_top(self, on: bool) -> None:
        """右键菜单里的「总在最前」开关。"""
        self.cfg["always_on_top"] = bool(on)
        save_cfg(self.cfg)
        self._apply_zorder()
        for w in list(self._box_wins.values()):
            try:
                w.set_always_on_top(on)
            except Exception:
                pass
        for w in list(self._info_wins.values()):
            try:
                w._ontop = bool(on)
                w.set_no_activate(bool(on))
            except Exception:
                pass
        for w in list(self._todo_wins.values()):
            try:
                w.set_always_on_top(on)
            except Exception:
                pass

    def _retry_sys_icons(self) -> None:
        """启动瞬间 shell 可能还没准备好，缺图标的重试一次。"""
        missing = [it for it in self.items if it.icon is None]
        if not missing:
            return
        _SYS_ICON_CACHE.clear()
        for it in missing:
            if it.system:
                it.icon = system_icon(it.base, 32)
            elif it.path is not None:
                self.icon_cache.pop(str(it.path), None)
                it.icon = shell_icon(it.path, self.icon_size * 2)
        self.draw()

    # ---------- 事件 ----------
    def _bind(self) -> None:
        c = self.canvas
        c.bind("<ButtonPress-1>", self._on_press)
        c.bind("<B1-Motion>", self._on_motion)
        c.bind("<ButtonRelease-1>", self._on_release)
        c.bind("<Button-3>", self._on_right)
        c.bind("<Motion>", self._on_hover)
        c.bind("<Double-Button-1>", self._on_double)
        c.bind("<MouseWheel>", self._on_wheel)
        # 不再用 Esc 退出：面板没有焦点时容易误触发，退出请走菜单/关闭按钮

    def _hit(self, x: int, y: int):
        for (x0, y0, x1, y1, kind, obj) in self.hits:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return kind, obj
        return None, None

    def _on_press(self, event) -> None:
        self._moved = False
        self._press_at = (event.x, event.y)
        self._press_root = (event.x_root, event.y_root)
        self._drag_item = None
        kind, obj = self._hit(event.x, event.y)
        w, h = self._size()
        if event.x >= w - 16 and event.y >= h - 16 and not self.collapsed and not self.locked:
            self._resize = (event.x_root, event.y_root, w, h)
            return
        if kind == "btn":
            self._pending_btn = obj
            return
        if kind == "row":
            key = self._key(obj)
            if key != self.sel_key:
                self.sel_key = key
                self.draw()
            self._pending_btn = None
            # 按住条目 = 准备把它拖出去（拖到面板外就还给桌面）。
            # 这里的 locked 只管窗口能不能被挪动，不影响搬条目。
            if not self.collapsed and obj is not None and (
                    obj.path is not None or obj.system is None):
                self._drag_item = obj
            return
        if self.sel_key is not None:
            self.sel_key = None
            self.draw()
        if not self.locked:
            self._drag = (event.x_root - self.root.winfo_x(),
                          event.y_root - self.root.winfo_y())

    def _on_motion(self, event) -> None:
        if self._drag_item is not None and self._ghost is None:
            if (abs(event.x_root - self._press_root[0]) > 6 or
                    abs(event.y_root - self._press_root[1]) > 6):
                self._moved = True
                self._start_ghost(self._drag_item, event.x_root, event.y_root)
                try:
                    self.canvas.grab_set()    # 指针移出窗口也要继续收事件
                except Exception:
                    pass
                return
        if self._ghost is not None:
            try:
                self._ghost.geometry("+%d+%d" % (event.x_root - GHOST_HALF,
                                                 event.y_root - GHOST_HALF))
            except Exception:
                pass
            return
        if self._drag:
            if abs(event.x_root - self._press_at[0]) > 2:
                self._moved = True
            self.root.geometry("+%d+%d" % (event.x_root - self._drag[0],
                                           event.y_root - self._drag[1]))
            return
        if self._resize:
            x0, y0, w0, h0 = self._resize
            w = max(MIN_W, w0 + event.x_root - x0)
            h = max(MIN_H, h0 + event.y_root - y0)
            self.root.geometry("%dx%d" % (w, h))
            self._moved = True
            return
        if abs(event.x - self._press_at[0]) > 3 or abs(event.y - self._press_at[1]) > 3:
            self._moved = True

    def _on_release(self, event) -> None:
        # 不再每次松手都重设层级：重设会把面板抬到所有普通窗口之上，
# 在浏览器里点一下面板就把它盖住了。层级只在启动和切换置顶时设定。
        was_drag, self._drag = bool(self._drag), None
        was_resize, self._resize = bool(self._resize), None
        if self._ghost is not None or self._drag_item is not None:
            item, ghost = self._drag_item, self._ghost
            self._drag_item, self._ghost = None, None
            if ghost is not None:
                try:
                    self.canvas.grab_release()
                except Exception:
                    pass
                try:
                    ghost.destroy()
                except Exception:
                    pass
                self._ghost_img = None
                self._moved = True
            # 松手在面板外 = 把这一项还给桌面（有没有幽灵图标都要执行）
            if item is not None and not self._inside_panel(event.x_root, event.y_root):
                try:
                    if self.box is not None:
                        self.box_remove(item)
                    elif item.system:
                        self.set_sys_out(item.system, True)   # 系统图标：桌面重新显示
                    else:
                        self.release_to_desktop(item)
                except Exception as exc:              # noqa: BLE001
                    self._lg("release err %r" % (exc,))
            self._pending_btn = None
            return
        kind, obj = self._hit(event.x, event.y)
        if getattr(self, "_pending_btn", None) is not None:
            btn, self._pending_btn = self._pending_btn, None
            if kind == "btn" and obj == btn:
                self.on_button(btn)
            return
        if was_resize:
            self._save_geom()
            self.root.after(120, self.refresh_all, True)
            return
        if was_drag:
            self._save_geom()
            if self._moved:
                # 只调 refresh_bg 的话底板换了、画布上那张旧图还留着，
                # 表现就是移动完"底色还是老地方的画面"，得手动拉一下大小才更新。
                self.root.after(220, self.refresh_all, True)
            return

    def _inside_panel(self, x: int, y: int) -> bool:
        try:
            x0 = self.root.winfo_rootx()
            y0 = self.root.winfo_rooty()
            return (x0 <= x <= x0 + self.root.winfo_width() and
                    y0 <= y <= y0 + self.root.winfo_height())
        except Exception:
            return True

    def _start_ghost(self, item: "Item", x_root: int, y_root: int) -> None:
        """拖动时跟着鼠标的小图标，让人看得见自己正在搬什么。"""
        try:
            g = tk.Toplevel(self.root)
            g.overrideredirect(True)
            g.attributes("-topmost", True)
            try:
                g.attributes("-alpha", 0.88)
            except Exception:
                pass
            bg = "#20242b"
            g.configure(bg=bg)
            cv = tk.Canvas(g, width=GHOST_HALF * 2, height=GHOST_HALF * 2,
                           bg=bg, highlightthickness=0)
            cv.pack()
            ic = None
            try:
                img = item.icon or self._icon(item)
                if img is not None and hasattr(img, "resize"):
                    img = img.convert("RGBA").resize((64, 64), Image.LANCZOS)
                if img is not None:
                    ic = ImageTk.PhotoImage(img)
            except Exception:
                ic = None
            self._ghost_img = ic
            if ic is not None:
                cv.create_image(GHOST_HALF, GHOST_HALF - 10, image=ic)
            cv.create_text(GHOST_HALF, GHOST_HALF + 30, text=(item.name or "")[:10],
                           fill="#e6e9f0", font=("Microsoft YaHei UI", 8))
            g.geometry("+%d+%d" % (x_root - GHOST_HALF, y_root - GHOST_HALF))
            self._ghost = g
        except Exception:
            self._ghost = None

    def _on_double(self, event) -> None:
        kind, obj = self._hit(event.x, event.y)
        if kind == "row":
            self.open_item(obj)          # 双击才打开，和桌面上一致
        elif kind == "title":
            self.rename_title()

    def _on_right(self, event) -> None:
        kind, obj = self._hit(event.x, event.y)
        if kind == "row":
            self.item_menu(event, obj)
        else:
            self.menu(event.x_root, event.y_root)

    def _on_hover(self, event) -> None:
        """悬停只移动一个 canvas 矩形，不再重画整张图（重画会闪）。"""
        kind, obj = self._hit(event.x, event.y)
        key = id(obj) if kind == "row" else None
        if key == self.hover:
            return
        self.hover = key
        box = getattr(self, "_boxes", {}).get(key)
        if box:
            # 悬停不再画高亮块：透明底板上一块色斑反而更显眼，也免了重绘闪烁
            self.canvas.itemconfigure(self._hover_item, state="hidden")
        else:
            self.canvas.itemconfigure(self._hover_item, state="hidden")

    def _max_scroll(self) -> int:
        """最多能往上推多少：内容全露出来了就一步也不许再滚。"""
        w, h = self._size()
        if self.view == "icon":
            pad = 8
            cell_w = max(66, self.icon_size + 42)
            cols = max(3, (w - pad * 2) // cell_w)      # 和绘制时的列数保持一致
            cell_h = self.icon_size + 30
            rows = (len(self.items) + cols - 1) // cols
            total = rows * cell_h
        else:
            total = len(self.items) * self.row_h
        view = max(0, h - HEADER_H - 10)
        return max(0, total - view)

    def _on_wheel(self, event) -> None:
        if self.collapsed:
            return
        step = int(event.delta / 120) * self.row_h
        if self.view == "icon":
            step = int(event.delta / 120) * (self.icon_size + 30)
        self.scroll = max(0, min(self._max_scroll(), self.scroll - step))
        self.draw()

    # ---------- 按钮 ----------
    def on_button(self, btn: str) -> None:
        if btn == "grid":
            # 第一个按钮：列表 / 大图标 两种显示模式切换
            self.view = "icon" if self.view == "list" else "list"
            self.cfg["view"] = self.view
            save_cfg(self.cfg)
            self.scroll = 0
            self.refresh_all()
        elif btn == "lock":
            self.set_locked(not self.locked)
        elif btn == "add":
            self.new_menu(self.root.winfo_rootx() + self.root.winfo_width() - 170,
                          self.root.winfo_rooty() + HEADER_H)
        elif btn == "menu":
            self.menu(self.root.winfo_rootx() + self.root.winfo_width() - 150,
                      self.root.winfo_rooty() + HEADER_H)
        elif btn == "fold":
            self.toggle_collapse()
        elif btn == "restore":
            self.toggle_collapse()
        elif btn == "close":
            self.quit()

    # ---------- 尺寸/几何 ----------
    def _size(self) -> tuple[int, int]:
        return self.root.winfo_width(), self.root.winfo_height()

    def _save_geom(self) -> None:
        geom = {"x": self.root.winfo_x(), "y": self.root.winfo_y(),
                "w": self.root.winfo_width(), "h": self.root.winfo_height()}
        if self.box is not None:
            self.box.update(geom)
            self.box["title"] = self.title
            self._save_boxes()
            return
        self.cfg.update(geom)
        self.cfg.update({"collapsed": self.collapsed, "locked": self.locked,
                         "icon_size": self.icon_size, "opacity": self.opacity,
                         "bg": self.bg_mode, "title": self.title,
                         "view": self.view, "titles": self.titles})
        save_cfg(self.cfg)

    def _save_boxes(self) -> None:
        self.cfg["boxes"] = list(self.cfg.get("boxes") or [])
        save_cfg(self.cfg)

    def toggle_collapse(self) -> None:
        if not self.collapsed:
            self._expanded = self.root.winfo_height()
            self.collapsed = True
            self.root.geometry("%dx%d" % (self.root.winfo_width(), HEADER_H))
        else:
            self.collapsed = False
            self.root.geometry("%dx%d" % (self.root.winfo_width(),
                                          getattr(self, "_expanded", 320)))
        self._save_geom()
        self.root.after(150, self.refresh_all)

    def set_locked(self, v: bool) -> None:
        self.locked = v
        self._save_geom()
        if v:
            # 锁定 = 位置定稿，这时候取一次新底板（也就是用户要的「按锁定抓一次」）；
            # 之后除非再锁定、再拖动、再改尺寸，否则不会再抓，浮窗也就不会闪。
            self._bg_shot_at = time.time()
            self.refresh_all(force_bg=True)
        else:
            self.draw()

    def set_opacity(self, v: float) -> None:
        self.opacity = max(0.35, min(1.0, v))
        try:
            self.root.attributes("-alpha", self.opacity)
        except Exception:
            pass
        self._save_geom()
        self.refresh_bg()

    def set_bg_mode(self, mode: str) -> None:
        """切换背景：clear=完全透明，glass=毛玻璃底板。"""
        self.bg_mode = mode if mode in ("glass", "clear") else "clear"
        self._save_geom()
        self.refresh_all(force_bg=True)

    def set_icon_size(self, px: int) -> None:
        self.icon_size = px
        self.row_h = max(22, px + 8)
        self.icon_cache.clear()
        self._save_geom()
        self.refresh_all()

    # ---------- 数据 ----------
    def scan(self) -> None:
        if self.box is not None:
            items: list[Item] = []
            for p in list(self.box.get("items") or []):
                path = Path(p)
                if not path.exists():
                    continue
                name = (path.stem if path.suffix.lower() in (".lnk", ".url")
                        else path.name)
                cat = "文件夹" if path.is_dir() else auto_cat(path)
                items.append(Item(path, name, cat if cat in CATS else "其他"))
            self.items = items
            self.scroll = 0
            return
        items: list[Item] = []
        for name, guid in SHELL_ITEMS:
            if guid in self.sys_out:          # 已经放回桌面了，助手这边不重复显示
                continue
            items.append(Item(None, name, "系统", system=guid))
        seen = set()
        desktop = []
        # 只显示收进助手的项：文件已经搬到 LIB_DIR，桌面自然不再显示。
        # 用户后来自己往桌面丢的新文件不会自动进来，拖一下才算。
        source = []
        for rec in self.lib:
            try:
                p = LIB_DIR / str(rec.get("name") or "")
                if p.exists():
                    source.append(p)
            except OSError:
                continue
        for p in source:
            low = p.name.lower()
            if low in ("desktop.ini", "thumbs.db") or low.startswith("~$"):
                continue
            if low in seen or str(p) in self.hidden:
                continue
            seen.add(low)
            cat = self.overrides.get(p.name) or auto_cat(p)
            name = p.stem if p.suffix.lower() in (".lnk", ".url") else p.name
            desktop.append(Item(p, name, cat if cat in CATS else "其他"))
        desktop.sort(key=lambda it: (CATS.index(it.cat) if it.cat in CATS else 99,
                                     it.name.lower()))
        self.items = items + desktop
        for it in self.items:
            alias = self.titles.get(self._key(it))
            if alias:
                it.name = alias
        self.scroll = 0

    @staticmethod
    def _key(item: "Item") -> str:
        return item.path.name if item.path is not None else (item.system or item.name)

    def _icon(self, item: Item):
        if item.icon is not None:
            return item.icon
        if item.system:
            img = system_icon(item.base, 32)
            item.icon = img                # None 时退回矢量线条图标
            return img
        key = str(item.path)
        if key not in self.icon_cache:
            self.icon_cache[key] = shell_icon(item.path, self.icon_size * 2)
        item.icon = self.icon_cache[key]
        return item.icon

    # ---------- 绘制 ----------
    def refresh_all(self, force_bg: bool = False) -> None:
        # 画布一旦停在 key 色上，窗口就整块透明且点击穿透（看着像"消失/假死"），
        # 所以这里两边都兜住，出错也要留痕，别静默变透明。
        try:
            self.refresh_bg(force_bg)
        except Exception as exc:                  # noqa: BLE001
            self._lg("refresh_bg err %r" % (exc,))
        try:
            self.draw()
        except Exception as exc:                  # noqa: BLE001
            import traceback
            self._lg("draw err %r\n%s" % (exc, traceback.format_exc()))

    def refresh_bg(self, force: bool = False) -> None:
        """取背后画面做底板。

        * glass：高斯模糊 + 压暗 → 毛玻璃；
        * clear：原样贴回（不模糊、不压暗、不描边），看上去就是背景完全透明，
          同时避免了半透明像素和抠色混在一起产生的彩边。

        抓屏代价很高：抓之前要把窗口设成全透明、抓完再变回来，肉眼就是闪一下。
        所以默认不抓——底板还在、尺寸也没变就直接复用。只有 force=True，
        或者底板缺失 / 尺寸变了，才真的去取一次。
        """
        w, h = self._size()
        if w < 20 or h < 20:
            return
        if getattr(self, "_covered", False) and getattr(self, "_base", None) is not None:
            # 正被别人盖着：这时候抓屏抓到的只会是挡它的那个窗口，
            # 贴上去就是花屏。先用旧底板撑着。
            return
        if (not force and getattr(self, "_base", None) is not None
                and self._base.size == (w, h)):
            # 最常见的情况：只是重绘一下界面（选中、滚动、切视图），
            # 底板完全能复用，绝不为了画一遍就闪一次。
            return
        x, y = self.root.winfo_x(), self.root.winfo_y()
        self._lg("bg shot force=%s %dx%d" % (bool(force), w, h))
        shot = None
        alpha = None
        try:
            alpha = float(self.root.attributes("-alpha"))
        except Exception:
            alpha = None
        try:
            # 抓屏的一瞬间必须让窗口"不存在"，否则抓到的是自己面板的旧画面。
            # 用临时全透明代替 withdraw：不丢 Z 序、不闪窗，桌面层也不会被挤动。
            if alpha is not None:
                self.root.attributes("-alpha", 0.0)
            else:
                self.root.withdraw()
            self.root.update()
            time.sleep(0.02)
            try:
                shot = ImageGrab.grab(bbox=(x, y, x + w, y + h), all_screens=True)
            except TypeError:
                shot = ImageGrab.grab(bbox=(x, y, x + w, y + h))
        except Exception:
            shot = None
        finally:
            try:
                if alpha is not None:
                    self.root.attributes("-alpha", max(0.35, min(1.0, self.opacity)))
                else:
                    self.root.deiconify()
                self.root.update()
            except Exception:
                pass
        if shot is None or Image is None:
            shot = Image.new("RGB", (w, h), "#2E3238")
        shot = shot.convert("RGB").resize((w, h))
        if self.bg_mode == "clear":
            # 只轻轻压暗，保留背后的真实画面（不模糊），保证白字可读
            shot = Image.blend(shot, Image.new("RGB", (w, h), "#0A0E14"), 0.05)
            rgba = shot.convert("RGBA")
            mask = Image.new("L", (w, h), 0)
            ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1],
                                                   radius=14, fill=255)
            rgba.putalpha(mask)
            self._base = rgba
            return
        shot = shot.filter(ImageFilter.GaussianBlur(24))
        dark = Image.new("RGB", (w, h), "#0E1622")
        shot = Image.blend(shot, dark, 0.72)
        rgba = shot.convert("RGBA")
        mask = Image.new("L", (w, h), 0)
        ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=14, fill=255)
        rgba.putalpha(mask)
        # 顶部高光，做出玻璃的反光
        hl = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        dh = ImageDraw.Draw(hl)
        for i in range(60):
            dh.line([(0, i), (w, i)], fill=(255, 255, 255, int(24 * (1 - i / 60))))
        hl.putalpha(ImageChops.multiply(hl.getchannel("A"), mask))
        self._base = Image.alpha_composite(rgba, hl)

    def draw(self) -> None:
        if Image is None:
            return
        w, h = self._size()
        if self._base is None or self._base.size != (w, h):
            self.refresh_bg()
        if not self.collapsed:
            self.scroll = max(0, min(self._max_scroll(), self.scroll))
        img = Image.new("RGB", (w, h), KEY_COLOR)
        if self._base is not None:
            img.paste(self._base, (0, 0), self._base)
        d = ImageDraw.Draw(img, "RGBA")
        self.hits = []
        # 外描边：透明模式只留极淡的一圈，避免看起来像一块灰板
        d.rounded_rectangle([0, 0, w - 1, h - 1], radius=14,
                            outline=(255, 255, 255, 38 if self.bg_mode == "glass" else 8),
                            width=1)

        # 顶部按钮：折叠 / 菜单 / 加号 / 固定 / 整理
        # 窄面板时一直缩到按钮放得下为止（以前最小只到 16，窗口再窄就压到标题上，
        # 而标题的命中区又比按钮先登记，导致点最左边那个按钮没反应）
        keys = ("fold", "menu", "add", "lock", "grid")
        avail = w - 14 - 44
        bw, gap = 22, 6
        for cand, cg in ((22, 6), (20, 5), (18, 4), (16, 3), (14, 2), (12, 2)):
            if len(keys) * cand + (len(keys) - 1) * cg <= avail:
                bw, gap = cand, cg
                break
        else:
            bw, gap = 12, 2
        bx = w - 14 - bw
        btn_hits = []
        for key in keys:
            self._glyph(d, key, bx + max(0, (bw - 16) // 2), 12, 16)
            btn_hits.append((bx - 3, 3, bx + bw - 1, 37, "btn", key))
            bx -= bw + gap
        # 按钮命中区先进列表：和标题重叠时按钮优先
        self.hits.extend(btn_hits)

        title_font = _font(14, bold=True)
        left_edge = bx + gap              # 最左按钮的左边
        title_right = max(26, min(120, left_edge - 6))
        maxchars = max(1, int((title_right - 14) / 15))
        self._text(d, (14, 11), self.title[:maxchars], title_font,
                   self._auto_fill(4, HEADER_H))
        self.hits.append((6, 6, title_right, 34, "title", None))

        if self.collapsed:
            self._present(img)
            return

        # 条目先画在一张透明图层上，最后只把标题栏以下的部分贴回去：
        # 滚到边上的时候图标会被裁掉，绝不会盖住标题和按钮。
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer, "RGBA")

        if self.view == "icon":
            self._draw_grid(ld, layer, w, h)
            part = layer.crop((0, HEADER_H, w, h))
            img.paste(part, (0, HEADER_H), part)
            self._present(img)
            return

        y = HEADER_H + 2 - self.scroll
        bottom = h - 8
        for item in self.items:
            if y + self.row_h < HEADER_H:
                y += self.row_h
                continue
            if y > bottom:
                break
            icon = self._icon(item)
            iy = y + (self.row_h - self.icon_size) // 2 - 1
            if icon is not None:
                icon_size = self.icon_size
                ic = icon.resize((icon_size, icon_size), Image.LANCZOS)
                layer.paste(ic, (14, iy), ic)
            else:
                self._sys_glyph(ld, item.base, 14, iy)
            name = item.name
            if len(name) > 16:
                name = name[:15] + "…"
            nfont = _font(12)
            tx = 14 + self.icon_size + 10
            if self.sel_key is not None and self._key(item) == self.sel_key:
                # 选中条只包住文字本身，不铺满整行
                tw = ld.textlength(name, font=nfont)
                ld.rounded_rectangle([tx - 6, y + 3, tx + tw + 6, y + self.row_h - 5],
                                     radius=5, fill=(255, 255, 255, 52),
                                     outline=(255, 255, 255, 96), width=1)
            self._text(ld, (tx, y + max(2, (self.row_h - 16) // 2)), name,
                       nfont, self._auto_fill(y, y + self.row_h))
            self.hits.append((6, y, w - 8, y + self.row_h - 2, "row", item))
            y += self.row_h

        part = layer.crop((0, HEADER_H, w, h))
        img.paste(part, (0, HEADER_H), part)
        self._present(img)

    def _draw_grid(self, d, img, w: int, h: int) -> None:
        """大图标模式：一行若干个格子，图标在上、名字在下。"""
        pad = 8
        cell_w = max(66, self.icon_size + 42)
        cols = max(3, (w - pad * 2) // cell_w)
        cell_w = (w - pad * 2) // cols
        cell_h = self.icon_size + 30
        top = HEADER_H + 2 - self.scroll
        font = _font(11)
        for idx, item in enumerate(self.items):
            r, c = divmod(idx, cols)
            cx = pad + c * cell_w
            cy = top + r * cell_h
            if cy + cell_h < HEADER_H:
                continue
            if cy > h:
                break
            icon = self._icon(item)
            ix = cx + (cell_w - self.icon_size) // 2
            iy = cy + 5
            if icon is not None:
                ic = icon.resize((self.icon_size, self.icon_size), Image.LANCZOS)
                img.paste(ic, (ix, iy), ic)
            else:
                self._sys_glyph(d, item.base, ix, iy)
            name = item.name
            if len(name) > 6:
                name = name[:5] + "…"
            tw = d.textlength(name, font=font)
            if self.sel_key is not None and self._key(item) == self.sel_key:
                ty0 = iy + self.icon_size + 2
                d.rounded_rectangle([cx + (cell_w - tw) / 2 - 6, ty0,
                                     cx + (cell_w + tw) / 2 + 6, ty0 + 18],
                                    radius=4, fill=(255, 255, 255, 52),
                                    outline=(255, 255, 255, 96), width=1)
            self._text(d, (cx + (cell_w - tw) / 2, iy + self.icon_size + 4),
                       name, font, self._auto_fill(cy, cy + cell_h))
            self.hits.append((cx + 2, cy + 2, cx + cell_w - 2, cy + cell_h - 4,
                              "row", item))

    def _present(self, img) -> None:
        self._boxes = {id(o): (x0, y0, x1, y1)
                       for (x0, y0, x1, y1, kind, o) in self.hits if kind == "row"}
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.itemconfigure(self._img_item, image=self._photo)

    def _text(self, d, xy, text, font, fill) -> None:
        x, y = xy
        # 背景几乎是透明的，字全靠这层反色阴影撑对比度
        dark_text = fill[0] < 128
        shade = (255, 255, 255, 150) if dark_text else (0, 0, 0, 215)
        d.text((x, y + 1), text, font=font, fill=shade)
        d.text((x, y), text, font=font, fill=fill)

    def _auto_fill(self, y0: int, y1: int):
        """按背后画面的明暗自动选白字或深色字，尽量不糊。"""
        try:
            if self._base is None:
                return (255, 255, 255, 238)
            hh = self._base.height
            box = (0, max(0, int(y0)), self._base.width, min(hh, int(y1)))
            if box[3] <= box[1]:
                return (255, 255, 255, 238)
            px = self._base.crop(box).convert("RGB").resize((1, 1)).getpixel((0, 0))
            lum = 0.299 * px[0] + 0.587 * px[1] + 0.114 * px[2]
            return (18, 22, 28, 245) if lum > 118 else (255, 255, 255, 240)
        except Exception:
            return (255, 255, 255, 238)

    def _glyph(self, d, key, x, y, s) -> None:
        c = (232, 236, 242, 225)
        w = 2
        if key == "grid":
            q = s // 2 - 2
            for dx in (0, q + 3):
                for dy in (0, q + 3):
                    d.rounded_rectangle([x + dx, y + dy, x + dx + q, y + dy + q],
                                        radius=2, outline=c, width=w - 1)
        elif key == "lock":
            # 锁定时实心闭合锁；解锁时锁梁向右上打开、锁体空心
            if self.locked:
                d.rounded_rectangle([x + 3, y + 7, x + s - 3, y + s - 2], radius=3,
                                    fill=c)
                d.arc([x + 5, y + 1, x + s - 5, y + 11], 180, 360, fill=c, width=w)
                d.ellipse([x + s // 2 - 1, y + 11, x + s // 2 + 2, y + 15],
                          fill=(20, 24, 30, 255))
            else:
                d.rounded_rectangle([x + 3, y + 8, x + s - 4, y + s - 2], radius=3,
                                    outline=c, width=w - 1)
                d.arc([x + 7, y + 1, x + s - 1, y + 12], 170, 330, fill=c, width=w - 1)
        elif key == "add":
            d.line([x + s // 2, y + 3, x + s // 2, y + s - 3], fill=c, width=w)
            d.line([x + 3, y + s // 2, x + s - 3, y + s // 2], fill=c, width=w)
        elif key == "menu":
            for i in range(3):
                yy = y + 4 + i * 5
                d.line([x + 2, yy, x + s - 2, yy], fill=c, width=w)
        elif key == "fold":
            d.line([x + 3, y + s - 6, x + s // 2, y + 4], fill=c, width=w)
            d.line([x + s // 2, y + 4, x + s - 3, y + s - 6], fill=c, width=w)
        elif key == "close":
            d.line([x + 4, y + 4, x + s - 4, y + s - 4], fill=c, width=w)
            d.line([x + s - 4, y + 4, x + 4, y + s - 4], fill=c, width=w)

    def _sys_glyph(self, d, name, x, y) -> None:
        s = self.icon_size
        c = (214, 222, 232, 235)
        if name == "此电脑":
            d.rounded_rectangle([x + 1, y + 2, x + s - 1, y + s - 5], radius=2,
                                outline=c, width=2)
            d.line([x + s // 3, y + s - 3, x + s - s // 3, y + s - 3], fill=c, width=2)
            d.line([x + s // 2, y + s - 5, x + s // 2, y + s - 3], fill=c, width=2)
        elif name == "网络":
            r = s // 2 - 1
            d.ellipse([x + 1, y + 1, x + 1 + 2 * r, y + 1 + 2 * r], outline=c, width=2)
            d.line([x + 1, y + 1 + r, x + 1 + 2 * r, y + 1 + r], fill=c, width=1)
            d.arc([x + r // 2, y + 1, x + 1 + r + r // 2, y + 1 + 2 * r],
                  90, 270, fill=c, width=1)
            d.arc([x + r - r // 2, y + 1, x + 1 + r + r // 2, y + 1 + 2 * r],
                  270, 90, fill=c, width=1)
        elif name == "回收站":
            d.rounded_rectangle([x + 3, y + 5, x + s - 3, y + s - 1], radius=2,
                                outline=c, width=2)
            d.line([x + 1, y + 4, x + s - 1, y + 4], fill=c, width=2)
            d.line([x + s // 2 - 2, y + 1, x + s // 2 + 2, y + 1], fill=c, width=2)
        else:
            d.rounded_rectangle([x + 2, y + 2, x + s - 2, y + s - 2], radius=3,
                                outline=c, width=2)

    # ---------- 动作 ----------
    def open_item(self, item: Item) -> None:
        try:
            if item.system:
                os.startfile(item.system)      # noqa: S606
            elif item.path is not None:
                os.startfile(str(item.path))   # noqa: S606
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror(APP_NAME, "打开失败：%s" % exc, parent=self.root)

    def _menu_run(self, cmd) -> None:
        self._close_menus()
        if cmd is not None:
            self.root.after(10, cmd)
        self._menu_closed()

    def _menu_sub(self, it, w) -> None:
        if not it["on"] or it.get("menu") is None:
            return
        self._menu_grace = time.time() + 0.35
        it["menu"].show(w.winfo_rootx() + w.winfo_width() - 8,
                        w.winfo_rooty() - 4)

    def _close_menus(self) -> None:
        for m in list(self._menus):
            m.destroy()

    def _install_click_hook(self) -> None:
        """全局低压鼠标钩子：任何位置按下左/右键都记一笔。"""
        if self._hook:
            return
        try:
            from ctypes import wintypes
            HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                          ctypes.c_size_t, ctypes.c_ssize_t)
            self._hook_proc = HOOKPROC(self._on_mouse)
            self._hook = ctypes.windll.user32.SetWindowsHookExW(14, self._hook_proc, None, 0)
        except Exception:
            self._hook = None

    def _on_mouse(self, code, wparam, lparam):
        try:
            if code >= 0 and wparam in (0x0201, 0x0204):   # LBUTTONDOWN / RBUTTONDOWN
                ms = ctypes.cast(lparam, ctypes.POINTER(_MSLL)).contents
                self._click_pos = (ms.pt.x, ms.pt.y)
                self._clicked = True
        except Exception:
            pass
        try:
            return ctypes.windll.user32.CallNextHookEx(None, code, wparam, lparam)
        except Exception:
            return 0

    def _inside_menus(self, px: int, py: int) -> bool:
        for m in self._menus:
            if m.win is None:
                continue
            x0, y0 = m.win.winfo_rootx(), m.win.winfo_rooty()
            x1, y1 = x0 + m.win.winfo_width(), y0 + m.win.winfo_height()
            if x0 - 3 <= px <= x1 + 3 and y0 - 3 <= py <= y1 + 3:
                return True
        return False

    def _menu_poll(self) -> None:
        """菜单开着时盯鼠标：点到菜单外就全部收起。"""
        if not self._menus:
            self._menu_poll_on = False
            return
        if self._clicked:
            self._clicked = False
            px, py = self._click_pos
            if time.time() >= getattr(self, "_menu_grace", 0) and \
                    not self._inside_menus(px, py):
                self._close_menus()
                self._menu_closed()
        else:
            try:
                if ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:
                    self._close_menus()
                    self._menu_closed()
            except Exception:
                pass
        if self._menus:
            self.root.after(30, self._menu_poll)
        else:
            self._menu_poll_on = False

    def _popup(self, m, x: int, y: int) -> None:
        # 打开菜单这次点击本身也会被全局钩子记下来，位置还可能落在被挪回屏幕内的菜单外面，
        # 导致菜单刚出来就被自己关掉（点 ≡ 一闪而过）。所以先清账并给一小段豁免期。
        self._clicked = False
        self._menu_grace = time.time() + 0.35
        m.show(x, y)
        if not getattr(self, "_menu_poll_on", False):
            self._menu_poll_on = True
            self.root.after(60, self._menu_poll)

    def _menu_closed(self) -> None:
        """菜单收起后重画面板，避免残影。"""
        def go():
            try:
                self.draw()
            except Exception:
                pass
        self.root.after(15, go)

    def show_properties(self, item: Item) -> None:
        """调系统的“属性”对话框。"""
        target = item.path if item.path is not None else item.system
        if not target:
            return
        try:
            ctypes.windll.shell32.ShellExecuteW(None, "properties", str(target),
                                               None, None, 5)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "打不开属性：%s" % exc, parent=self.root)

    def item_menu(self, event, item: Item) -> None:
        # 和桌面右键完全一致：直接弹资源管理器原生菜单
        target = item.system if item.system else (str(item.path) if item.path else None)
        if target and self.box is None:
            try:
                show_shell_menu(target, event.x_root, event.y_root)
                return
            except Exception:
                pass
        if item.system:
            m = _PopMenu(self)
            m.add_command(label="打开", command=lambda: self.open_item(item))
            m.add_command(label="属性", command=lambda: self.show_properties(item))
            m.add_command(label="重命名…", command=lambda: self.rename_item(item),
                          state=("normal" if not self.locked else "disabled"))
            m.add_separator()
            m.add_command(label="放到桌面（拖出面板同效）",
                          command=lambda: self.set_sys_out(item.system, True))
            m.add_command(label="刷新", command=self.refresh_all)
            self._popup(m, event.x_root, event.y_root)
            return
        m = _PopMenu(self)
        m.add_command(label="打开", command=lambda: self.open_item(item))
        m.add_command(label="打开所在位置",
                      command=lambda: subprocess.Popen(
                          ["explorer", "/select,", str(item.path)]))
        m.add_command(label="属性", command=lambda: self.show_properties(item))
        m.add_command(label="重命名…", command=lambda: self.rename_item(item),
                      state=("normal" if not self.locked else "disabled"))
        if self.box is not None:
            m.add_separator()
            m.add_command(label="从这个收纳盒移除", command=lambda: self.box_remove(item))
            m.add_command(label="添加文件…", command=self.box_add_files)
            m.add_command(label="刷新", command=self.refresh_all)
            m.add_separator()
            m.add_command(label="解散收纳盒（东西放回桌面）", command=self.quit)
            self._popup(m, event.x_root, event.y_root)
            return
        sub = _PopMenu(self)
        for cat in CATS:
            sub.add_command(label=cat, command=lambda c=cat: self.set_cat(item, c))
        m.add_cascade(label="归类到", menu=sub)
        boxes = list(self.cfg.get("boxes") or [])
        if boxes and item.path is not None:
            bsub = _PopMenu(self)
            for b in boxes[:8]:
                bsub.add_command(label=b.get("title") or "收纳盒",
                                 command=lambda bb=b: self.stow_into(bb, item))
            m.add_cascade(label="收进收纳盒", menu=bsub)
        m.add_separator()
        m.add_command(label="放到桌面（拖出面板同效）",
                      command=lambda: self.release_to_desktop(item))
        m.add_command(label="隐藏该项", command=lambda: self.hide_item(item))
        m.add_command(label="全部放回桌面", command=self.release_all)
        m.add_command(label="刷新", command=self.refresh_all)
        self._popup(m, event.x_root, event.y_root)

    def stow_into(self, box: dict, item: "Item") -> None:
        """把桌面上的条目收进指定收纳盒：文件搬进盒子目录，桌面就不再显示。"""
        if item.path is None or not item.path.exists():
            return
        self._move_into_box(box, [str(item.path)])
        self.scan()
        self.refresh_all()

    def _main_box(self) -> dict:
        boxes = list(self.cfg.get("boxes") or [])
        for b in boxes:
            if b.get("id") == "main":
                return b
        box = {"id": "main", "title": "收纳盒", "open": True, "items": [],
               "x": self.root.winfo_rootx() + self.root.winfo_width() + 24,
               "y": self.root.winfo_rooty(), "w": 200, "h": 300}
        boxes.append(box)
        self.cfg["boxes"] = boxes
        save_cfg(self.cfg)
        return box

    def stow_all_desktop(self) -> None:
        """把桌面上的图标一次性收进收纳盒：文件真的会被搬走，桌面就空了。"""
        files = []
        for d in desktop_dirs():
            try:
                for p in d.iterdir():
                    if p.name.lower() in ("desktop.ini", "thumbs.db"):
                        continue
                    files.append(str(p))
            except OSError:
                continue
        if not files:
            messagebox.showinfo(APP_NAME, "桌面上已经没有可收纳的项目了。",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                APP_NAME,
                "把桌面上的 %d 个项目收进「收纳盒」？\n\n"
                "文件会被移动到程序目录下的 boxes 文件夹，桌面上不再显示；\n"
                "随时可以用菜单「把收纳盒里的东西全部放回桌面」还原。" % len(files),
                parent=self.root):
            return
        box = self._main_box()
        self._move_into_box(box, files)
        self.open_box(box)
        self.scan()
        self.refresh_all()

    def restore_everything(self, notify: bool = False) -> int:
        """把所有收纳盒里的东西都搬回桌面，桌面重新显示这些图标。"""
        desk = self._desktop()
        n = 0
        for box in list(self.cfg.get("boxes") or []):
            n += len(_restore_box_items(box, desk))
        if n:
            self._save_boxes()
            self._refresh_desktop_shell()
            for wid, win in list(self._box_wins.items()):
                try:
                    win.scan()
                    win.refresh_all()
                except Exception:                 # noqa: BLE001
                    pass
            try:
                self.scan()
                self.refresh_all()
            except Exception:                     # noqa: BLE001
                pass
        if notify:
            messagebox.showinfo(
                APP_NAME,
                ("已把 %d 个项目放回桌面。" % n) if n else "收纳盒里现在是空的。",
                parent=self.root)
        return n

    def restore_all(self) -> None:
        """菜单入口：把收纳盒里的东西全部搬回桌面（先问一句）。"""
        total = sum(len(b.get("items") or []) for b in self.cfg.get("boxes") or [])
        if not total:
            messagebox.showinfo(APP_NAME, "收纳盒里现在是空的。", parent=self.root)
            return
        if not messagebox.askyesno(
                APP_NAME, "把助手里的 %d 个项目都放回桌面？" % total,
                parent=self.root):
            return
        self.restore_everything(notify=True)

    def set_cat(self, item: Item, cat: str) -> None:
        self.overrides[item.path.name] = cat
        self.cfg["overrides"] = self.overrides
        save_cfg(self.cfg)
        self.scan()
        self.draw()

    def hide_item(self, item: Item) -> None:
        self.hidden.add(str(item.path))
        self.cfg["hidden"] = sorted(self.hidden)
        save_cfg(self.cfg)
        self.scan()
        self.draw()

    def rename_item(self, item: Item) -> None:
        """改显示名（只改面板里显示的文字，不动桌面上真实文件）。"""
        if self.locked:
            messagebox.showinfo(APP_NAME, "已锁定，先点锁头解锁再改名。",
                                parent=self.root)
            return
        name = simpledialog.askstring(APP_NAME, "新的名称：", initialvalue=item.name,
                                      parent=self.root)
        if not name:
            return
        name = name.strip()
        if not name:
            return
        key = self._key(item)
        self.titles[key] = name
        self.cfg["titles"] = self.titles
        save_cfg(self.cfg)
        self.scan()
        self.draw()

    def rename_title(self) -> None:
        if self.locked:
            messagebox.showinfo(APP_NAME, "已锁定，先点锁头解锁再改名。",
                                parent=self.root)
            return
        name = simpledialog.askstring(APP_NAME, "面板标题：", initialvalue=self.title,
                                      parent=self.root)
        if not name or not name.strip():
            return
        self.title = name.strip()
        self.cfg["title"] = self.title
        save_cfg(self.cfg)
        self.draw()

    # ---------- 新建（顶部「＋」） ----------
    def new_menu(self, x: int, y: int) -> None:
        m = _PopMenu(self)
        if self.box is not None:
            m.add_command(label="添加文件…", command=self.box_add_files)
            m.add_command(label="添加文件夹…", command=self.box_add_folder)
            m.add_command(label="重命名收纳盒…", command=self.rename_title,
                          state=("normal" if not self.locked else "disabled"))
            m.add_separator()
            m.add_command(label="关闭收纳盒", command=self.quit)
            self._popup(m, x, y)
            return
        m.add_command(label="新建收纳盒…", command=self.new_box,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="新建待办清单…", command=self.new_todo)
        # 三类信息栏在菜单里各只占一条：已有就“打开/（已打开）”，没有就“新建”
        labels = {"news": "新闻栏", "stock": "股票栏", "market": "商品栏"}
        creators = {"news": self.new_news_panel, "stock": self.new_stock_panel,
                    "market": self.new_market_panel}
        have = {}
        for pnl in (self.cfg.get("panels") or []):
            k = pnl.get("kind")
            if k in labels and k not in have:
                have[k] = pnl
        m.add_separator()
        for k in ("news", "stock", "market"):
            if k in have:
                pnl = have[k]
                prefix = "（已打开）" if pnl.get("open") else "打开"
                m.add_command(
                    label="%s%s：%s" % (prefix, labels[k], pnl.get("title") or ""),
                    command=lambda pp=pnl: self.open_info(pp))
            else:
                m.add_command(label="新建%s…" % labels[k], command=creators[k])
        # 影视栏和新闻/股票/商品栏摆在同一栏里
        movie_pnl = None
        for pnl in (self.cfg.get("panels") or []):
            if pnl.get("kind") == "movie":
                movie_pnl = pnl
                break
        if movie_pnl is not None:
            prefix = "（已打开）" if movie_pnl.get("open") else "打开"
            m.add_command(
                label="%s影视栏：%s" % (prefix, movie_pnl.get("title") or ""),
                command=lambda pp=movie_pnl: self.open_info(pp))
        else:
            m.add_command(label="打开影视栏", command=self.open_movie_panel)
        boxes = list(self.cfg.get("boxes") or [])
        if boxes:
            m.add_separator()
            for b in boxes[:8]:
                title = b.get("title") or "收纳盒"
                if b.get("open"):
                    m.add_command(label="（已打开）收纳盒：%s" % title,
                                  command=lambda bb=b: self.open_box(bb))
                else:
                    m.add_command(label="打开收纳盒：%s" % title,
                                  command=lambda bb=b: self.open_box(bb))
        names = list(self.todos.keys())
        if names:
            m.add_separator()
            for nm in names[:10]:
                m.add_command(label="打开待办清单：%s" % nm,
                              command=lambda n=nm: self.open_todo(n))
        self._popup(m, x, y)

    def _selected_item(self):
        if not self.sel_key:
            return None
        for it in self.items:
            if self._key(it) == self.sel_key:
                return it
        return None

    # ---------- 收纳盒 ----------
    def new_box(self) -> None:
        """新建一个收纳盒 = 再开一个桌面助手面板窗口。"""
        name = simpledialog.askstring(APP_NAME, "收纳盒名称：", initialvalue="收纳盒",
                                      parent=self.root)
        if not name or not name.strip():
            return
        boxes = list(self.cfg.get("boxes") or [])
        box = {"id": "box%d" % int(time.time() * 1000),
               "title": name.strip(), "open": True, "items": [],
               "x": self.root.winfo_rootx() + 40,
               "y": self.root.winfo_rooty() + 60,
               "w": 200, "h": 280}
        boxes.append(box)
        self.cfg["boxes"] = boxes
        save_cfg(self.cfg)
        self.open_box(box)

    def open_box(self, box: dict) -> None:
        wid = box.get("id")
        win = self._box_wins.get(wid)
        try:
            if win is not None and win.root.winfo_exists():
                return
        except Exception:
            pass
        if not box.get("open"):
            box["open"] = True
            self._save_boxes()
        try:
            win = GlassPanel(master=self.root, box=box)
            win.parent = self
            self._box_wins[wid] = win
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "打开收纳盒失败：%s" % exc, parent=self.root)

    def box_add_files(self) -> None:
        files = filedialog.askopenfilenames(parent=self.root, title="往收纳盒里放文件")
        if files:
            self.box_add(list(files))

    def box_add_folder(self) -> None:
        d = filedialog.askdirectory(parent=self.root, title="往收纳盒里放文件夹")
        if d:
            self.box_add([d])

    def box_add(self, paths) -> None:
        """把东西收进盒子：桌面上的原文件会被搬进盒子目录，桌面上就不再显示了。"""
        self._move_into_box(self.box, paths)
        self.scan()
        self.refresh_all()

    def _move_into_box(self, box: dict, paths) -> dict:
        """把文件搬进盒子目录并记进盒子。桌面上那份会消失。"""
        root = CONFIG_DIR / "boxes" / str(box.get("id") or "box")
        try:
            root.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        desks = set(str(p).lower() for p in desktop_dirs())
        items = list(box.get("items") or [])
        for p in paths:
            src = Path(p)
            target = src
            try:
                if src.exists() and str(src.parent).lower() in desks:
                    target = unique_path(root, src.stem, src.suffix)
                    shutil.move(str(src), str(target))
            except Exception:                     # noqa: BLE001
                target = src
            if str(target) not in items:
                items.append(str(target))
        box["items"] = items
        self._save_boxes()
        self._refresh_desktop_shell()
        win = self._box_wins.get(box.get("id"))
        if win is not None:
            try:
                win.scan()
                win.refresh_all()
            except Exception:
                pass
        return box

    def _poll_drop(self) -> None:
        """把窗口消息线程排队进来的拖放，放到 Tk 主循环里处理。"""
        try:
            pending = list(getattr(self._drop, "pending", []) or [])
            if pending:
                self._drop.pending = []
                for files in pending:
                    try:
                        self.on_drop(files)
                    except Exception as exc:      # noqa: BLE001
                        self._lg("on_drop err %r" % (exc,))
        finally:
            try:
                self.root.after(200, self._poll_drop)
            except Exception:
                pass

    def on_drop(self, files) -> None:
        """从资源管理器/桌面拖进来的文件：收进助手，桌面那份搬走。"""
        self._lg("on_drop %r" % (files,))
        if not files:
            return
        try:
            if self.box is not None:
                self.box_add(files)
                return
            n = self.absorb(files)
            self._lg("absorb -> %r" % (n,))
            if not n:
                messagebox.showinfo(APP_NAME, "这些项目已经在助手或不是有效文件。",
                                    parent=self.root)
                return
            self.sel_key = str(Path(files[0]))
            self.refresh_all()
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "拖放处理失败：%s" % exc, parent=self.root)

    def _refresh_desktop_shell(self) -> None:
        """让桌面上刚被搬走的图标立刻消失，不用等资源管理器自己刷。"""
        try:
            ctypes.windll.shell32.SHChangeNotify(0x08000000, 0x1000, None, None)
        except Exception:
            pass

    def _box_root(self) -> Path:
        d = CONFIG_DIR / "boxes" / str(self.box_id or "box")
        try:
            d.mkdir(parents=True, exist_ok=True)
        except Exception:
            pass
        return d

    def box_remove(self, item: "Item") -> None:
        """从盒子拿出来：文件搬回桌面，桌面上又会显示。"""
        if self.box is None or item.path is None:
            return
        p = item.path
        root = self._box_root()
        desk = self._desktop()
        try:
            if (desk is not None and p.exists() and
                    str(p.parent).lower() == str(root).lower()):
                shutil.move(str(p), str(unique_path(desk, p.stem, p.suffix)))
                self._refresh_desktop_shell()
        except Exception:                         # noqa: BLE001
            pass
        self.box["items"] = [x for x in (self.box.get("items") or [])
                             if Path(x) != p]
        self._save_boxes()
        self.scan()
        self.refresh_all()

    def new_todo(self) -> None:
        name = simpledialog.askstring(APP_NAME, "待办清单名称：", initialvalue="待办清单",
                                      parent=self.root)
        if not name or not name.strip():
            return
        name = name.strip()
        self.todos.setdefault(name, [])
        self._save_todos()
        self.open_todo(name)

    def open_todo(self, name: str) -> None:
        win = self._todo_wins.get(name)
        try:
            if win is not None and win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                return
        except Exception:
            pass
        self.todos.setdefault(name, [])
        self._todo_wins[name] = TodoWindow(self, name)
        # 记住开着的清单，下次启动直接恢复
        opened = [x for x in (self.cfg.get("todo_open") or []) if x != name]
        opened.append(name)
        self.cfg["todo_open"] = opened
        save_cfg(self.cfg)

    def forget_todo(self, name: str) -> None:
        opened = [x for x in (self.cfg.get("todo_open") or []) if x != name]
        self.cfg["todo_open"] = opened
        save_cfg(self.cfg)

    def _save_todos(self) -> None:
        self.cfg["todos"] = self.todos
        save_cfg(self.cfg)

    # ---------- 待办提醒 ----------
    def todo_toast(self, text: str, when: str, list_name: str = "") -> None:
        """右下角弹一个提醒小条，6 秒自己消失，点一下就关。"""
        try:
            w, h = 300, 86
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            alive = []
            for z in list(getattr(self, "_toasts", [])):
                try:
                    if z.winfo_exists():
                        alive.append(z)
                except Exception:
                    pass
            self._toasts = alive
            n = len(alive)
            x = max(0, sw - w - 24)
            y = max(0, sh - 110 - n * (h + 10))
            t = tk.Toplevel(self.root)
            t.overrideredirect(True)
            try:
                t.attributes("-topmost", True)
            except Exception:
                pass
            t.geometry("%dx%d+%d+%d" % (w, h, x, y))
            t.configure(bg="#1B2430")
            tk.Frame(t, bg="#4C8DFF", height=3).pack(fill="x")
            tk.Label(t, text="⏰ 到点提醒 · " + str(when)[-5:], bg="#1B2430",
                     fg="#8FB8FF", font=("Microsoft YaHei UI", 9)).pack(
                anchor="w", padx=12, pady=(7, 0))
            tk.Label(t, text=(str(text)[:24] or "（空）"), bg="#1B2430", fg="#FFFFFF",
                     font=("Microsoft YaHei UI", 11, "bold")).pack(anchor="w", padx=12)
            if list_name:
                tk.Label(t, text="清单：" + str(list_name), bg="#1B2430", fg="#8A93A0",
                         font=("Microsoft YaHei UI", 8)).pack(anchor="w", padx=12)
            t.bind("<Button-1>", lambda _e: t.destroy())
            self._toasts.append(t)

            def bye():
                try:
                    t.destroy()
                except Exception:
                    pass
            t.after(6000, bye)
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK)
            except Exception:
                pass
        except Exception:
            pass

    def todo_reminder_tick(self) -> None:
        """每 45 秒检查一次所有清单，到点的就弹提醒（不用打开清单窗口也有效）。"""
        try:
            now = datetime.now().strftime("%Y-%m-%d %H:%M")
            changed = False
            for nm, lst in list(self.todos.items()):
                for t in lst:
                    if not isinstance(t, dict):
                        continue
                    if t.get("d") or t.get("rf") or not t.get("r"):
                        continue
                    if str(t["r"]) <= now:
                        t["rf"] = True
                        changed = True
                        self.todo_toast(t.get("t", "待办"), t["r"], nm)
            if changed:
                self._save_todos()
                for w in list(self._todo_wins.values()):
                    try:
                        w.draw()
                    except Exception:
                        pass
        except Exception:
            pass
        try:
            self.root.after(45000, self.todo_reminder_tick)
        except Exception:
            pass

    # ---------- 新闻栏 / 股票栏 ----------
    def _new_info_panel(self, kind: str, title: str) -> None:
        # 同类栏目只留一个：已经有了就直接打开，不再堆一份新的
        for old in (self.cfg.get("panels") or []):
            if old.get("kind") == kind:
                self.open_info(old)
                return
        panels = list(self.cfg.get("panels") or [])
        size = {"news": (300, 340), "stock": (260, 200), "market": (250, 200),
                "movie": (380, 470)}
        w, h = size.get(kind, (280, 240))
        # 别开出屏幕：右/下边缘各留 12px，否则宽面板会被裁掉一截
        px = self.root.winfo_rootx() + 80
        py = self.root.winfo_rooty() + 60
        try:
            px = max(8, min(px, self.root.winfo_screenwidth() - w - 12))
            py = max(8, min(py, self.root.winfo_screenheight() - h - 60))
        except Exception:                      # noqa: BLE001
            pass
        spec = {"id": "%s%d" % (kind, int(time.time() * 1000)), "kind": kind,
                "title": title, "open": True, "items": [],
                "x": px,
                "y": py,
                "w": w, "h": h}
        if kind == "stock":
            spec["symbols"] = list(STOCK_DEFAULT)
        elif kind == "market":
            spec["keys"] = list(MARKET_DEFAULT)
            spec["province"] = "jilin"
        elif kind == "news":
            spec["sources"] = [dict(s) for s in NEWS_SOURCES if s["name"] in NEWS_DEFAULT]
        panels.append(spec)
        self.cfg["panels"] = panels
        save_cfg(self.cfg)
        self.open_info(spec)

    def new_news_panel(self) -> None:
        name = simpledialog.askstring(APP_NAME, "新闻栏名称：", initialvalue="热点新闻",
                                      parent=self.root)
        if not name or not name.strip():
            return
        self._new_info_panel("news", name.strip())

    def new_stock_panel(self) -> None:
        name = simpledialog.askstring(APP_NAME, "股票栏名称：", initialvalue="我的行情",
                                      parent=self.root)
        if not name or not name.strip():
            return
        self._new_info_panel("stock", name.strip())

    def new_market_panel(self) -> None:
        name = simpledialog.askstring(APP_NAME, "商品栏名称：", initialvalue="油价金价行情",
                                      parent=self.root)
        if not name or not name.strip():
            return
        self._new_info_panel("market", name.strip())

    def open_movie_panel(self) -> None:
        """影视栏：一次点开，含电影/电视剧/Netflix/日韩剧四组。"""
        self._new_info_panel("movie", "影视热榜")

    def open_info(self, spec: dict) -> None:
        sid = spec.get("id")
        win = self._info_wins.get(sid)
        try:
            if win is not None and win.winfo_exists():
                win.lift()
                win.reload()
                return
        except Exception:
            pass
        if not spec.get("open"):
            spec["open"] = True
            self._save_panels()
        cls = {"news": NewsPanel, "stock": StockPanel, "market": MarketPanel,
               "movie": MoviePanel}.get(spec.get("kind"), NewsPanel)
        try:
            self._info_wins[sid] = cls(self, spec)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "打开失败：%s" % exc, parent=self.root)

    def _save_panels(self) -> None:
        self.cfg["panels"] = list(self.cfg.get("panels") or [])
        save_cfg(self.cfg)

    def menu(self, x: int, y: int) -> None:
        on, _ = autostart_state()
        m = _PopMenu(self)

        new_m = _PopMenu(self)
        new_m.add_command(label="新建文件夹", command=self.new_folder)
        new_m.add_command(label="新建文本文档", command=self.new_text)
        new_m.add_command(label="新建快捷方式…", command=self.new_shortcut)
        m.add_cascade(label="新建", menu=new_m,
                      state=("normal" if not self.locked else "disabled"))
        m.add_checkbutton(
            label="桌面图标只在助手里显示" + ("（已开启）" if self.hide_desk else ""),
            command=lambda: self.set_hide_desk(not self.hide_desk))
        m.add_command(label="把桌面图标全部收进助手…",
                      command=self.stow_all_lib,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="把助手里的东西全部放回桌面",
                      command=self.release_all)
        m.add_command(label="把此电脑/网络/回收站收回助手",
                      command=self.take_sys_back)
        m.add_command(label="把桌面图标全部收进收纳盒…",
                      command=self.stow_all_desktop,
                      state=("normal" if not self.locked else "disabled"))

        view_m = _PopMenu(self)
        view_m.add_command(label=("✓ " if self.view == "list" else "   ") + "列表",
                           command=lambda: self.set_view("list"))
        view_m.add_command(label=("✓ " if self.view == "icon" else "   ") + "大图标",
                           command=lambda: self.set_view("icon"))
        view_m.add_separator()
        for label, px in (("小 16", 16), ("中 18", 18), ("大 22", 22), ("特大 26", 26)):
            view_m.add_command(label=("✓ " if px == self.icon_size else "   ") + label,
                               command=lambda v=px: self.set_icon_size(v))
        m.add_cascade(label="显示方式", menu=view_m)

        m.add_command(label="重命名标题…", command=self.rename_title,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="重新扫描桌面", command=lambda: (self.scan(),
                                                       self.refresh_all()))
        m.add_separator()
        m.add_checkbutton(label="开机自动启动" + ("（已开启）" if on else ""),
                          command=self.toggle_autostart)
        m.add_checkbutton(label="总在最前（浮在其他窗口之上）"
                                + ("（已开启）" if self.cfg.get("always_on_top", False)
                                   else ""),
                          command=lambda: self.set_always_on_top(
                              not bool(self.cfg.get("always_on_top", False))))
        m.add_checkbutton(label="固定位置（不可拖动/改名/缩放）",
                          command=lambda: self.set_locked(not self.locked))
        bg_m = _PopMenu(self)
        for label, mode in (("完全透明（只有文字图标）", "clear"),
                            ("毛玻璃底板", "glass")):
            bg_m.add_command(label=("✓ " if mode == self.bg_mode else "   ") + label,
                             command=lambda v=mode: self.set_bg_mode(v))
        m.add_cascade(label="背景", menu=bg_m)
        alpha_m = _PopMenu(self)
        for label, v in (("不透明 100%", 1.0), ("95%", 0.95), ("90%", 0.90),
                         ("85%", 0.85), ("80%", 0.80), ("70%", 0.70), ("60%", 0.60)):
            alpha_m.add_command(label=("✓ " if abs(v - self.opacity) < 0.001 else "   ") + label,
                                command=lambda x=v: self.set_opacity(x))
        m.add_cascade(label="透明度", menu=alpha_m)
        m.add_separator()
        m.add_command(label="重新取背景", command=self.refresh_all)
        m.add_command(label="恢复全部隐藏项", command=self.clear_hidden)
        m.add_separator()
        m.add_command(label="关闭桌面助手", command=self.quit)
        self._popup(m, x, y)

    def set_view(self, view: str) -> None:
        self.view = view if view in ("list", "icon") else "list"
        self.cfg["view"] = self.view
        save_cfg(self.cfg)
        self.scroll = 0
        self.refresh_all()

    def _desktop(self) -> Path | None:
        dirs = desktop_dirs()
        return dirs[0] if dirs else None

    def _after_new(self, p: Path | None) -> None:
        self.scan()
        self.refresh_all()

    def new_folder(self) -> None:
        d = self._desktop()
        if d is None:
            return
        try:
            p = unique_path(d, "新建文件夹")
            p.mkdir()
            self._after_new(p)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "新建文件夹失败：%s" % exc, parent=self.root)

    def new_text(self) -> None:
        d = self._desktop()
        if d is None:
            return
        try:
            p = unique_path(d, "新建文本文档", ".txt")
            p.write_text("", encoding="utf-8")
            self._after_new(p)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "新建文档失败：%s" % exc, parent=self.root)

    def new_shortcut(self) -> None:
        d = self._desktop()
        if d is None:
            return
        target = filedialog.askopenfilename(
            parent=self.root, title="选择要创建快捷方式的程序",
            filetypes=[("程序", "*.exe;*.bat;*.cmd;*.msc"), ("所有文件", "*.*")])
        if not target:
            return
        try:
            lnk = unique_path(d, Path(target).stem, ".lnk")
            global _wshell
            if _wshell is None:
                import win32com.client
                _wshell = win32com.client.Dispatch("WScript.Shell")
            sc = _wshell.CreateShortcut(str(lnk))
            sc.TargetPath = target
            sc.WorkingDirectory = str(Path(target).parent)
            sc.Save()
            self._after_new(lnk)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "新建快捷方式失败：%s" % exc, parent=self.root)

    def tidy_desktop(self) -> None:
        err = toggle_desktop_icons()
        if err:
            messagebox.showerror(APP_NAME, err, parent=self.root)

    def toggle_autostart(self) -> None:
        on, _ = autostart_state()
        err = set_autostart(not on)
        if err:
            messagebox.showerror(APP_NAME, "写启动项失败：%s" % err, parent=self.root)

    def clear_hidden(self) -> None:
        self.hidden.clear()
        self.cfg["hidden"] = []
        save_cfg(self.cfg)
        self.scan()
        self.draw()

    def _release_stale_lib(self) -> None:
        """启动自检：上次没走完退出流程（被杀进程/断电）留下的，先放回桌面。

        正常退出会把 lib 清空，所以这里还能读到记录，就说明上次没收尾。
        """
        if not self.lib:
            return
        moved = 0
        for rec in list(self.lib):
            cur = self._lib_path(rec)
            try:
                exists = cur.exists()
            except OSError:
                exists = False
            if not exists:
                # 文件已经不在收纳目录里（用户自己挪走/已经放过），记录作废
                if rec in self.lib:
                    self.lib.remove(rec)
                continue
            try:
                if self._release_one(rec):
                    moved += 1
            except Exception:                     # noqa: BLE001
                pass
        self.cfg["lib"] = self.lib
        try:
            save_cfg(self.cfg)
        except Exception:                         # noqa: BLE001
            pass
        if moved:
            try:
                refresh_shell()
            except Exception:                     # noqa: BLE001
                pass

    def quit(self) -> None:
        """退出助手：收着的东西全部放回桌面（这是硬要求，不能留在里面）。"""
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        try:
            self._save_geom()
        except Exception:                         # noqa: BLE001
            pass

        if self.box is not None:
            # 收纳盒窗口：只管自己盒里的东西
            try:
                moved = _restore_box_items(self.box, self._desktop())
                self.box["open"] = False
                self._save_boxes()
                if moved:
                    self._refresh_desktop_shell()
            except Exception:                     # noqa: BLE001
                pass
            par = getattr(self, "parent", None)
            if par is not None:
                try:
                    par.scan()
                    par.refresh_all()
                except Exception:                 # noqa: BLE001
                    pass
            try:
                self.root.destroy()
            except Exception:                     # noqa: BLE001
                pass
            return

        # 主面板：先问一句（防误触），确认后全部放回
        pending = sum(len(b.get("items") or []) for b in self.cfg.get("boxes") or [])
        total = pending + len(self.lib)
        if total:
            if not messagebox.askokcancel(
                    APP_NAME,
                    "退出后，助手里的 %d 个项目会全部回到桌面。\n\n确定退出吗？" % total,
                    parent=self.root):
                self._quitting = False
                return

        # 1) 所有收纳盒（含还开着的子窗口）
        for wid, win in list(getattr(self, "_box_wins", {}).items()):
            try:
                _restore_box_items(win.box, self._desktop())
            except Exception:                     # noqa: BLE001
                pass
            try:
                win.root.destroy()
            except Exception:                     # noqa: BLE001
                pass
        try:
            self._box_wins.clear()
        except Exception:                         # noqa: BLE001
            pass
        try:
            self.restore_everything()
        except Exception:                         # noqa: BLE001
            pass

        # 2) 助手收着的桌面项目（拖进来的应用/文件）
        if self.lib:
            for rec in list(self.lib):
                try:
                    self._release_one(rec)
                except Exception:                 # noqa: BLE001
                    pass
            self.cfg["lib"] = self.lib
            try:
                save_cfg(self.cfg)
            except Exception:                     # noqa: BLE001
                pass
            try:
                refresh_shell()
            except Exception:                     # noqa: BLE001
                pass

        # 3) 桌面整层隐藏的先恢复
        if self.hide_desk:
            try:
                set_desktop_icons(True)
            except Exception:                     # noqa: BLE001
                pass

        # 4) 系统图标（此电脑/网络/回收站）也放回桌面
        try:
            for _n, _g in SHELL_ITEMS:
                set_system_icon_hidden(_g, False)
            refresh_system_icons()
            refresh_shell()
        except Exception:                         # noqa: BLE001
            pass
        try:
            self.root.destroy()
        except Exception:                         # noqa: BLE001
            pass

    def run(self) -> None:
        # 启动时总是展开：以前折叠状态会被记住，再点开只剩一条 40px 细条，
        # 看着就像"打不开"。同时把位置夹回屏幕内，避免跑到屏幕外找不着。
        if self.collapsed:
            self.collapsed = False
            h = int(self.cfg.get("h") or 320)
            if h <= HEADER_H + 20:
                h = 320
            self._expanded = h
            w = int(self.cfg.get("w") or 268)
            if w < MIN_W or w <= 1:
                w = 268
            self.root.geometry("%dx%d" % (w, h))
        self._clamp_to_screen()
        self.root.after(120, self.refresh_all)
        self.root.mainloop()

    def _clamp_to_screen(self) -> None:
        """把窗口夹到可见区域内，防止上次位置在屏幕外导致"看不见"。"""
        try:
            self.root.update_idletasks()
            u = ctypes.windll.user32
            vx, vy = u.GetSystemMetrics(76), u.GetSystemMetrics(77)
            vw, vh = u.GetSystemMetrics(78), u.GetSystemMetrics(79)
            if vw <= 0 or vh <= 0:
                raise ValueError
        except Exception:
            vx, vy = 0, 0
            vw, vh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        w, h = self._size()
        if w <= 1 or h <= 1:
            w = int(self.cfg.get("w") or 268)
            h = int(self.cfg.get("h") or 320)
        x, y = self.root.winfo_x(), self.root.winfo_y()
        nx = max(vx + 4, min(x, vx + vw - w - 4))
        ny = max(vy + 4, min(y, vy + vh - h - 4))
        if (nx, ny) != (x, y):
            self.root.geometry("%+d%+d" % (nx, ny))


def _find_healthy_window() -> int:
    """找已在运行的正常面板窗口；宽度 < 120 的历史残窗（1px 空窗）一律忽略。"""
    try:
        u = ctypes.windll.user32
        found = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                         wintypes.LPARAM)

        def _cb(hwnd, _lp):
            buf = ctypes.create_unicode_buffer(64)
            u.GetWindowTextW(hwnd, buf, 64)
            if buf.value == APP_NAME and u.IsWindowVisible(hwnd):
                r = wintypes.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(r))
                if r.right - r.left >= 120 and r.bottom - r.top >= 60:
                    found.append(hwnd)
            return True

        u.EnumWindows(WNDENUMPROC(_cb), 0)
        return found[0] if found else 0
    except Exception:
        return 0


def _wake_existing() -> None:
    """已有面板时把它叫到最前面。"""
    try:
        u = ctypes.windll.user32
        hwnd = _find_healthy_window()
        if hwnd:
            u.ShowWindow(hwnd, 5)
            u.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _startup_log(msg: str) -> None:
    """启动恢复失败时留个痕，免得“面板打不开”查不到原因。"""
    try:
        if getattr(sys, "frozen", False):
            base = Path(sys.executable).parent
        else:
            base = CONFIG_DIR
        base.mkdir(parents=True, exist_ok=True)
        with open(base / "desktoplite-start.log", "a", encoding="utf-8") as f:
            f.write("[%s] cfg=%s %s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), CONFIG_DIR, msg))
    except Exception:
        pass


def main() -> int:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        ctypes.windll.ole32.CoInitialize(None)
    except Exception:
        pass
    if _find_healthy_window():
        _startup_log("已有窗口，唤醒后退出（本进程不建面板）")
        _wake_existing()
        return 0
    try:
        panel = GlassPanel()
        for box in list(panel.cfg.get("boxes") or []):
            if box.get("open"):
                try:
                    w = GlassPanel(master=panel.root, box=box)
                    w.parent = panel
                    panel._box_wins[box.get("id")] = w
                except Exception:
                    pass
        for spec in list(panel.cfg.get("panels") or []):
            if spec.get("open"):
                try:
                    panel.open_info(spec)
                except Exception as exc:          # noqa: BLE001
                    # 只在失败时留痕，正常启动不写日志
                    _startup_log("恢复面板失败 %s(%s): %r"
                                 % (spec.get("title"), spec.get("kind"), exc))
        for nm in list(panel.cfg.get("todo_open") or []):
            if nm in panel.todos:
                try:
                    panel.open_todo(nm)
                except Exception as exc:          # noqa: BLE001
                    _startup_log("恢复清单失败 %s: %r" % (nm, exc))
        panel.run()
    except Exception:
        import traceback
        try:
            (_log_dir() / "desktoplite-error.log").write_text(
                traceback.format_exc(), encoding="utf-8")
        except Exception:
            pass
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())

