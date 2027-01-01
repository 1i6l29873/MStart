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

import base64
import ctypes
import hashlib
import json
import os
import queue
import re
import shutil
import socket
import struct
import subprocess
import sys
import threading
import time
import tkinter as tk
import urllib.parse
import urllib.request
import webbrowser
from ctypes import wintypes
try:                                   # 打包时漏打标准库也不能把整个面板带崩
    from html.parser import HTMLParser as _HtmlParser
except Exception:                                  # noqa: BLE001
    _HtmlParser = None
from datetime import datetime, timedelta
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog
from tkinter import ttk

try:
    from PIL import Image, ImageChops, ImageColor, ImageDraw, ImageFilter, ImageFont, ImageTk
except Exception:  # pragma: no cover
    Image = None

APP_NAME = "桌面助手"
# 给主窗口打的私有标记：底板窗口标题也叫「桌面助手」，只有这个标记能认出
# 哪个才是真正的面板
_PANEL_PROP = "VStartDeskPanel"
def _config_dir() -> Path:
    """配置目录：固定跟着程序走，源码版和打包版各用自己那一个。

    以前这里是「先问 app_paths，失败就 __file__ 往上数三层」，打包后
    __file__ 落在 _internal/plugins 里，往上三层能数到
    C:\\Users\\<用户>\\AppData\\config —— 结果打包版和源码版各写一份配置：
    面板里显示着收纳项、桌面上却没有文件，用户以为东西丢了。现在直接
    按 exe 目录（打包）或源码根目录（源码运行）算，两边都是确定的。
    """
    env = os.environ.get("VSTART_CONFIG", "").strip()
    if env:
        return Path(env)
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent / "config"
    here = Path(__file__).resolve()
    # src/plugins/desktoplite.py -> src -> 项目根
    return here.parent.parent.parent / "config"


CONFIG_DIR = _config_dir()
CFG_FILE = CONFIG_DIR / "desktoplite.json"


# ---------------- 按主程序「打开方式」开网址 ----------------
def _launcher_options() -> dict:
    """读主程序 launcher.json 里的 options（拿「设置 - 打开方式」）。"""
    try:
        with open(CONFIG_DIR / "launcher.json", "r", encoding="utf-8") as fh:
            cfg = json.load(fh)
        opts = cfg.get("options") or {}
        return dict(opts) if isinstance(opts, dict) else {}
    except Exception:                              # noqa: BLE001
        return {}


def _ie_path() -> str:
    for env in ("ProgramFiles", "ProgramFiles(x86)"):
        base = os.environ.get(env) or r"C:\Program Files" + ("" if env == "ProgramFiles" else " (x86)")
        exe = os.path.join(base, "Internet Explorer", "iexplore.exe")
        if os.path.isfile(exe):
            return exe
    return ""


def _real_browser_near(exe: str) -> str:
    """找绿色版浏览器的真身（壳坏了时的兜底，见 open_url_ext）。"""
    names = ("chrome.exe", "msedge.exe", "firefox.exe", "brave.exe",
             "360se.exe", "360chrome.exe", "opera.exe")
    app = os.path.join(os.path.dirname(exe), "App")
    if not os.path.isdir(app):
        return ""
    # 先看 App\ 根目录（F:\Chrome\App\chrome.exe 就躺在这里）
    for f in names:
        p = os.path.join(app, f)
        if os.path.isfile(p):
            return p
    try:
        subs = sorted(os.listdir(app), reverse=True)
    except OSError:
        return ""
    for sub in subs:
        d = os.path.join(app, sub)
        if not os.path.isdir(d):
            continue
        for f in names:
            p = os.path.join(d, f)
            if os.path.isfile(p):
                return p
    return ""


def open_url_ext(url: str) -> None:
    """按主程序的「设置 - 打开方式」打开网址。

    以前新闻/股票栏直接 webbrowser.open()，走的是系统 http 关联——这台机器
    上关联指向 IE，所以不管设置里选的是「使用自定义浏览器」还是别的，点开
    全在 IE 里。现在和主程序 open_url() 用同一份 launcher.json 配置。

    配置的如果是绿色版启动器壳（F:\\Chrome\\Chrome.exe，59 KB 的 .NET 小程序），
    就直接交给壳：反编译确认它会把收到的参数原样加上引号追加到
    --user-data-dir / --disk-cache-dir 那一串后面，再启动 App\\chrome.exe。
    绕开壳直连真身反而会用默认 profile（书签、登录态全换一套），只有在壳
    不存在或启动失败时才退回真身。
    """
    url = str(url or "").strip()
    if not url:
        return
    opt = _launcher_options()
    mode = str(opt.get("browser_mode") or "系统默认浏览器").strip()
    custom = str(opt.get("browser_path") or "").strip()
    cands: list[str] = []
    if mode == "使用 IE":
        ie = _ie_path()
        if ie:
            cands.append(ie)
    elif mode == "使用自定义浏览器" and custom:
        if os.path.isfile(custom):
            cands.append(custom)
            real = _real_browser_near(custom)
            if real and os.path.normcase(real) != os.path.normcase(custom):
                cands.append(real)      # 壳启动不了再直连真身
    for exe in cands:
        try:
            subprocess.Popen([exe, url])            # noqa: S603
            return
        except Exception:                          # noqa: BLE001
            continue
    # 也不在主线程里直接 ShellExecute：先摘鼠标钩子，再后台启动
    def fallback(err) -> None:
        if err is None:
            return
        try:
            webbrowser.open(url)
        except Exception:                          # noqa: BLE001
            pass

    _start_external(url, fallback)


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


_LOG_LOCK = threading.Lock()
_LOG_MAX = 512 * 1024        # 超过就截断重来，别让一个日志文件无限长大


def _log(msg: str) -> None:
    """关键路径（配置保存、拖放、抓取、图标提取）失败时留痕。

    这些地方以前全是 `except: pass`：出问题时界面上什么都不显示、日志里
    也查不到，只能靠猜。这里不是要接住所有异常，只是保证「静默降级」的
    那几个必经之路有据可查。
    """
    try:
        d = _log_dir()
        d.mkdir(parents=True, exist_ok=True)
        p = d / "desktoplite.log"
        with _LOG_LOCK:
            try:
                if p.exists() and p.stat().st_size > _LOG_MAX:
                    p.write_text("", encoding="utf-8")
            except OSError:
                pass
            with open(p, "a", encoding="utf-8") as f:
                f.write("[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg))
    except Exception:                             # noqa: BLE001
        pass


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


class _WRect(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


def _bottom_visible_window(skip=0) -> int:
    """Z 序最底层的那个可见、非置顶、非本进程的窗口（现实里就是壁纸/桌面层）。"""
    try:
        u = ctypes.windll.user32
        u.GetWindow.restype = ctypes.c_void_p
        u.GetWindow.argtypes = [ctypes.c_void_p, wintypes.UINT]
        u.GetTopWindow.restype = ctypes.c_void_p
        u.GetWindowLongW.restype = ctypes.c_long
        u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        me = os.getpid()
        last = 0
        h = u.GetTopWindow(None)
        for _ in range(600):
            if not h:
                break
            try:
                if (int(h) != int(skip) and u.IsWindowVisible(ctypes.c_void_p(h))
                        and not (u.GetWindowLongW(ctypes.c_void_p(h), -20) & 0x00000008)
                        and _win_pid(h) != me):
                    last = int(h)
            except Exception:                     # noqa: BLE001
                pass
            h = u.GetWindow(ctypes.c_void_p(h), 2)      # GW_HWNDNEXT
        return last
    except Exception:                             # noqa: BLE001
        return 0


def sink_to_bottom(hwnd) -> bool:
    """沉到 Z 序最底：所有应用窗口都在它上面，但仍在壁纸之上。

    只发 HWND_NOTOPMOST 等于什么也没做（它对非置顶窗口是空操作），所以
    10741 那边「先沉底再画」的意图从来没生效过。只用 HWND_BOTTOM 又踩过
    另一个坑：本机桌面被 360 壁纸接管，FindWindow("Progman") 返回 0，
    直接沉底会埋到壁纸下面 —— 窗口还在，屏幕上什么都没有。

    做法：先把自己压到最底，再把「原来最底那个窗口」（就是壁纸层）也
    压到最底，它就被换到了我们下面。只动这两个窗口，不碰用户的其它窗口。
    """
    try:
        u = ctypes.windll.user32
        h = int(hwnd)
        if not h:
            return False
        u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                   ctypes.c_uint]
        flags = 0x0002 | 0x0001 | 0x0010       # NOMOVE|NOSIZE|NOACTIVATE
        # 下面紧挨着的已经是「最底层」了，说明早沉好了，别再动（防闪）
        u.GetWindow.restype = ctypes.c_void_p
        u.GetWindow.argtypes = [ctypes.c_void_p, wintypes.UINT]
        nxt = u.GetWindow(ctypes.c_void_p(h), 2)          # GW_HWNDNEXT
        bottom = _bottom_visible_window(skip=h)
        if not bottom:
            return False
        if int(nxt or 0) == int(bottom):
            return True
        ok = u.SetWindowPos(ctypes.c_void_p(h), ctypes.c_void_p(-2), 0, 0, 0, 0,
                            flags)                        # HWND_NOTOPMOST
        # HWND_BOTTOM 的值是 1，不是 -1（-1 是 HWND_TOPMOST）。写成 -1 时
        # 这里实际把面板顶到了最前，于是打开任何程序它都浮在最上层。
        ok = u.SetWindowPos(ctypes.c_void_p(h), ctypes.c_void_p(_HWND_BOTTOM),
                            0, 0, 0, 0, flags)            # HWND_BOTTOM
        # 把壁纸层重新压到我们之下，否则这一下就沉进壁纸里了
        u.SetWindowPos(ctypes.c_void_p(bottom), ctypes.c_void_p(_HWND_BOTTOM),
                       0, 0, 0, 0, flags)
        return bool(ok)
    except Exception:                             # noqa: BLE001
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
# 底板全透明时用来打底的「替身色」：刻意不等于 KEY_COLOR。
# 窗口整体是色键色时 Windows 会把鼠标全部放行给下层窗口，面板就成了
# 「看得见、点不动」的假死状态；换成这块极暗实心底 + 窗口 alpha 压到
# 1/255，肉眼仍然全透明，但整块面板都收得到点击。
_HIT_MATTE = (22, 27, 34)
# SetWindowPos 的层级参数：HWND_BOTTOM 是 1（不是 -1，-1 是 HWND_TOPMOST）
_HWND_BOTTOM = 1
HEADER_H = 40
# 助手面板排版（8px 网格；字号单位 px，字面 Microsoft YaHei UI）
TITLE_TEXT_PX = 15       # 标题
ROW_TEXT_PX = 13         # 列表条目
GRID_TEXT_PX = 12        # 大图标名称
ROW_MIN_H = 28           # 列表行高下限（图标 + 10，至少 28）
ROW_PAD_R = 12           # 列表右侧留白（给滚动指示条让位）
GRID_EXTRA_H = 34        # 大图标格子额外高度（名称 + 上下留白）
# 面板文字缩放（百分比）：100 = 按上面几档原始字号画。
# 上限 150 是因为列表行高只有 28px，再大就会上下压到相邻行。
FONT_SCALE_MIN, FONT_SCALE_MAX = 70, 150
FONT_SCALE_DEFAULT = 100
# 文字层走色键透明（半透明像素会被抠掉），选中/悬停底用预混好的实色：
# 选中 / 悬停底：只包住「图标 + 文字」这一段（不铺满整行、无强调条）。
# 选中 = 白底 + 深色文字（文字层是色键透明不能真半透明，用实色白）；
# 悬停 = 更淡的浅白雾，文字颜色不翻转。
SEL_BG_WHITE = (255, 255, 255, 255)   # 选中白底（纯白，不再掺背景色）
PILL_ALPHA = 0.72                     # 选中/悬停底的不透明度：以白为主，只留一点透
SEL_TEXT_DARK = (24, 28, 34, 255)     # 选中行文字改深色
HOVER_BG_DARK = (44, 49, 57, 255)     # 深底悬停：≈10% 白叠底
HOVER_BG_LIGHT = (248, 250, 252, 255)  # 浅底悬停
FOOT_H = 0
MIN_W, MIN_H = 200, 160
RESIZE_EDGE = 8          # 右侧 / 下侧边缘可单独拉宽 / 拉高
RESIZE_CORNER = 26       # 右下角热区（放大到 26px：16px 太难点中）
GHOST_HALF = 44          # 拖动时跟随鼠标的图标框半径
LIB_TAG = "~MStart收纳"   # 桌面下的隐藏收纳夹（「搬移文件」兜底模式用）



def lib_dir() -> Path:
    """收纳库放在桌面下面的隐藏文件夹里，不放程序目录。

    以前放程序目录的 lib（C 盘桌面 → F 盘程序，跨盘要整份复制），用户
    在桌面和面板之间两头找不着，还以为文件丢了。放到桌面自己的子目录
    里，文件始终在桌面范围内：面板里能用，打开桌面文件夹也永远能找到。
    """
    for d in desktop_dirs():
        try:
            return d / LIB_TAG
        except Exception:                     # noqa: BLE001
            continue
    return CONFIG_DIR / "lib"


def _legacy_lib_dirs() -> list:
    """老版本用过的收纳目录，启动时把里面残留的东西放回桌面。"""
    out = []
    for d in desktop_dirs():
        try:
            out.append(d / "~VStart收纳")   # 改名前的桌面收纳夹
        except Exception:                  # noqa: BLE001
            pass
    try:
        out.append(CONFIG_DIR / "lib")
    except Exception:                         # noqa: BLE001
        pass
    return out

def _is_lib_container(p) -> bool:
    """是不是助手自己的收纳目录（不能被「全部收进助手/收纳盒」收走）。

    收纳库就建在桌面下面，遍历桌面时它和普通文件夹长得一样；一起收走的
    结果是收纳库把自己装进了自己。
    """
    try:
        p = Path(p)
        if p.name.lower() in (LIB_TAG.lower(), "~vstart收纳"):
            return True
        try:
            if p.is_dir() and _norm_path(p) == _norm_path(CONFIG_DIR / "boxes"):
                return True
        except Exception:                         # noqa: BLE001
            return False
    except Exception:                             # noqa: BLE001
        return False
    return False


# 隐藏系统图标要动 HKCU 注册表，进程被强杀/崩溃时没有机会还原，桌面就会
# 一直缺「此电脑/网络/回收站」。所以每次动手之前先把「我改过」记在文件里，
# 下次启动（或 atexit）看到这个记号就先还原。
def _sys_icon_mark_path() -> Path:
    return CONFIG_DIR / "sys_icons_hidden.json"


def _mark_sys_icons_hidden(guids) -> None:
    try:
        _sys_icon_mark_path().write_text(
            json.dumps(sorted(str(g) for g in guids)), encoding="utf-8")
    except Exception as exc:                      # noqa: BLE001
        _log("写系统图标标记失败：%r" % (exc,))


def _clear_sys_icon_mark() -> None:
    try:
        _sys_icon_mark_path().unlink()
    except FileNotFoundError:
        pass
    except Exception as exc:                      # noqa: BLE001
        _log("清除系统图标标记失败：%r" % (exc,))


def restore_sys_icons_if_marked() -> bool:
    """启动时把桌面系统图标对齐配置（助手里有就藏，放回桌面就显示）。

    以前这里是「见到标记就全部放回桌面」，结果是：正常退出还原一次、下次
    开机助手又把它们列出来，桌面和助手各一份。现在状态只认配置，
    标记只作为「这次是我改的」的痕迹，对齐完就清掉。

    返回是否仍有系统图标被助手接管（调用方据此写日志）。
    """
    try:
        owned = apply_sys_icons()
    except Exception as exc:                      # noqa: BLE001
        _log("同步系统图标失败：%r" % (exc,))
        return False
    if owned:
        _mark_sys_icons_hidden(owned)
    else:
        _clear_sys_icon_mark()
    return bool(owned)


def restore_sys_icons_atexit() -> None:
    try:
        restore_sys_icons_if_marked()
    except Exception:                             # noqa: BLE001
        pass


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


def _owned_sys_guids() -> set:
    """助手里「有」哪些系统图标 —— 也就是桌面上该隐藏的那几个。

    口径只有一份，放在配置里：sys_in = 用户在助手里钉住的，
    sys_out = 用户明确放回桌面的。两个都在时以「放回桌面」为准。
    这样开机、崩溃、资源管理器重启都不会让桌面凭空多出来一份。
    """
    try:
        cfg = load_cfg()
    except Exception:                             # noqa: BLE001
        return set()
    sys_in = {str(g).lower() for g in (cfg.get("sys_in") or [])}
    sys_out = {str(g).lower() for g in (cfg.get("sys_out") or [])}
    return {g for _n, g in SHELL_ITEMS if g.lower() in sys_in and g.lower() not in sys_out}


def apply_sys_icons(refresh: bool = True) -> set:
    """按配置把桌面系统图标对齐：助手里有 → 桌面隐藏；放回桌面 → 桌面显示。

    返回当前「助手里有（桌面已隐藏）」的 GUID 集合。
    """
    owned = _owned_sys_guids()
    low = {g.lower() for g in owned}
    for _name, guid in SHELL_ITEMS:
        try:
            set_system_icon_hidden(guid, guid.lower() in low)
        except Exception as exc:                  # noqa: BLE001
            _log("同步系统图标失败 %s：%r" % (guid, exc))
    if refresh:
        try:
            refresh_system_icons()
        except Exception:                         # noqa: BLE001
            pass
        try:
            refresh_shell()
        except Exception:                         # noqa: BLE001
            pass
    return owned


def ensure_autostart() -> None:
    """开机自启：没登记就补上，登记错了（换了路径/换了包）就改正。

    用户自己在设置里关掉过（cfg.autostart_off）就尊重，不再自动补。
    """
    try:
        if load_cfg().get("autostart_off"):
            return
    except Exception:                             # noqa: BLE001
        pass
    if not getattr(sys, "frozen", False):
        # 源码运行时的命令是「python.exe 源码」——写进注册表会把打包版的启动项顶掉，
        # 重装/挪目录后就成了指不到的黑洞，所以只在打包版里自动维护。
        return
    try:
        on, entry = autostart_state()
        want = " ".join('"%s"' % p if " " in p else p for p in autostart_cmd())
        if not on:
            err = set_autostart(True)
            _log("补写开机自启%s：%s" % ("失败 " + err if err else "", want))
        elif " ".join(entry.split()).lower() != " ".join(want.split()).lower():
            err = set_autostart(True)
            _log("修正开机自启%s：%s" % ("失败 " + err if err else "", want))
    except Exception as exc:                      # noqa: BLE001
        _log("检查开机自启失败：%r" % (exc,))


def _rm_path(p) -> None:
    try:
        p = Path(p)
        if p.is_dir():
            shutil.rmtree(str(p), ignore_errors=True)
        elif p.exists():
            p.unlink()
    except Exception:                             # noqa: BLE001
        pass


def _norm_path(p) -> str:
    """路径规范化：Windows 不区分大小写，比较前统一，否则「隐藏了又冒出来」。

    顺带把 8.3 短名（C:\\Users\\ADMINI~1\\...）换成长名，同一个文件两种写法
    才不会互相认不出来。
    """
    s = str(p or "")
    try:
        s = os.path.normpath(s)
    except Exception:                             # noqa: BLE001
        pass
    try:
        buf = ctypes.create_unicode_buffer(32768)
        n = ctypes.windll.kernel32.GetLongPathNameW(s, buf, 32768)
        if 0 < n < 32768:
            s = buf.value
    except Exception:                             # noqa: BLE001
        pass
    return s.lower()


class _SHFILEOPSTRUCTW(ctypes.Structure):
    # fAnyOperationsAborted 必须是 4 字节的 BOOL。用 c_bool（1 字节）会让
    # 后面的字段整体错位 3 字节，SHFileOperationW 按自己的布局去读，就把
    # 垃圾当成指针 —— 后果是删完文件进程异常退出/卡住。
    _fields_ = [("hwnd", ctypes.c_void_p),
                ("wFunc", ctypes.c_uint),
                ("pFrom", ctypes.c_wchar_p),
                ("pTo", ctypes.c_wchar_p),
                ("fFlags", ctypes.c_ushort),
                ("fAnyOperationsAborted", wintypes.BOOL),
                ("hNameMappings", ctypes.c_void_p),
                ("lpszProgressTitle", ctypes.c_wchar_p)]


assert ctypes.sizeof(_SHFILEOPSTRUCTW) in (56, 64), ctypes.sizeof(_SHFILEOPSTRUCTW)


def recycle_path(p) -> tuple:
    """把文件/文件夹删到回收站（可撤销）。返回 (成功, 说明)。"""
    try:
        path = Path(p)
        if not path.exists():
            return False, "文件已经不在了"
    except OSError as exc:
        return False, str(exc)
    try:
        op = _SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = 3                              # FO_DELETE
        op.pFrom = str(path) + "\0"
        op.pTo = None
        op.fFlags = 0x0040 | 0x0010 | 0x0400       # 允许撤销 | 不二次确认 | 不弹错误框
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc != 0:
            return False, "系统拒绝删除（代码 %d）" % rc
        if op.fAnyOperationsAborted:
            return False, "操作被取消"
        return True, "已移到回收站"
    except Exception as exc:                      # noqa: BLE001
        return False, str(exc)


def _move_path(src, dst, delete_src=True) -> None:
    """把 src 搬到 dst。桌面在 C 盘、收纳库在程序目录（F 盘），必然是跨盘。

    delete_src=False 时只复制入库、源文件先留着（拖放场景用）：资源管理器
    在处理 WM_DROPFILES 期间还攥着拖拽源文件，这时候删源必定「被占用」，
    得等消息处理完再延迟删。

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
    if not delete_src:
        return                                     # 拖放：源留给调用方稍后删
    for _i in range(5):                            # .lnk 常被图标缓存短暂占用
        _rm_path(src)
        if not src.exists():
            return
        time.sleep(0.12)
    if src.exists():
        # 复制成功、源却删不掉（.lnk 被资源管理器/图标缓存占用时很常见）。
        # 这种时候必须把刚放下的那份撤回并报错：否则同一样东西在桌面和收纳库
        # 各留一份，下次「放回桌面」发现重名又生成一个 (2)，反复几次桌面上就
        # 会堆出一排一模一样的快捷方式。
        _rm_path(dst)
        raise OSError("源文件被占用，没能移走：%s" % src.name)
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
    """桌面上这个系统图标现在是不是被藏起来了。"""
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


def _icon_raw(path: str, size: int, use_attr: bool = False, why: list | None = None):
    """走 shell 拿图标。why 传个 list 进来就能带出失败原因（日志用）。"""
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
            if why is not None:
                why.append("SHGetFileInfo=0(err=%d,attr=%d)"
                           % (ctypes.get_last_error(), attr))
            return None
        if not info.hIcon:
            if why is not None:
                why.append("SHGetFileInfo 无 hIcon(attr=%d)" % attr)
            return None
        img = _hicon_rgba(info.hIcon, size)
        if img is None and why is not None:
            why.append("hicon->RGBA 失败")
        return img
    except Exception as exc:                       # noqa: BLE001
        if why is not None:
            why.append("%s: %s" % (type(exc).__name__, exc))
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
    why: list = []
    img = _icon_raw(str(path), size, True, why)
    if img is None:
        # 连通用图标都拿不到：面板上就是一片空白格。日志带上尺寸和失败原因，
        # 否则只有路径，打包版和源码版表现不一样时根本没法查。
        _log("图标提取失败（已退回矢量图标）：%s size=%s 原因=%s"
             % (path, size, "；".join(why) or "未知"))
    return img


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
# 全进程共用同一个 dict 实例：主面板和每个收纳盒原来各自 load_cfg() 一份，
# 谁保存都是拿自己那份「旧快照」整份覆盖磁盘，另一个窗口刚写进去的
# boxes / todos 就被盖回去了。共用一份之后，_save_boxes 写下去的永远是
# 内存里最新的树。
_CFG: dict | None = None
_LAST_CFG_TEXT = None

# 保存失败时给界面一次提示的机会（面板启动时注册；收纳盒共用这一份）
CFG_SAVE_ERR_HOOK = None
_CFG_SAVE_ERR_SHOWN = False


def _cfg_bak(n: int) -> Path:
    return CFG_FILE.with_name(CFG_FILE.name + ".bak%d" % n)


def _cfg_keep_broken() -> Path | None:
    """把读不动的配置文件改名留档，别让后面的保存把它覆盖成一片空白。"""
    if not CFG_FILE.exists():
        return None
    dst = CFG_FILE.with_name(CFG_FILE.name + ".broken-" + time.strftime("%Y%m%d-%H%M%S"))
    try:
        shutil.copy2(str(CFG_FILE), str(dst))
        return dst
    except Exception:                              # noqa: BLE001
        return None


def _cfg_rotate_backup() -> None:
    """落盘前把当前这份（能读通的）存成 .bak1，旧的往后挪一格。"""
    try:
        if not CFG_FILE.exists():
            return
        json.loads(CFG_FILE.read_text(encoding="utf-8"))   # 坏的别进备份，免得把好的顶掉
    except Exception:                              # noqa: BLE001
        return
    try:
        if _cfg_bak(1).exists():
            os.replace(str(_cfg_bak(1)), str(_cfg_bak(2)))
        shutil.copy2(str(CFG_FILE), str(_cfg_bak(1)))
    except Exception:                              # noqa: BLE001
        pass


def load_cfg() -> dict:
    global _CFG
    if _CFG is not None:
        return _CFG
    try:
        data = json.loads(CFG_FILE.read_text(encoding="utf-8"))
        _CFG = data if isinstance(data, dict) else {}
        return _CFG
    except FileNotFoundError:
        _CFG = {}
        return _CFG
    except Exception as exc:                       # noqa: BLE001
        kept = _cfg_keep_broken()
        _log("读取配置失败（原文件已留档：%s）：%r" % (kept, exc))
    # 坏文件已留档：优先从滚动备份里把记录捞回来，别让桌面图标跟着一起消失
    for bak in (_cfg_bak(1), _cfg_bak(2)):
        try:
            data = json.loads(bak.read_text(encoding="utf-8"))
            if isinstance(data, dict) and isinstance(data.get("lib"), list):
                _CFG = data
                _log("已从备份恢复配置：%s（%d 条记录）"
                     % (bak.name, len(data.get("lib") or [])))
                save_cfg(_CFG)                     # 坏文件已留档，这时回写是安全的
                return _CFG
        except Exception:                          # noqa: BLE001
            continue
    _log("备份也不可用，按空配置继续；坏文件留档在 config 目录，可手工找回 lib 记录")
    _CFG = {}
    return _CFG


def save_cfg(cfg: dict | None = None) -> None:
    """原子写配置：内容没变就不落盘，先写临时文件再 os.replace。

    失败不再只是记一条日志：退避重试 3 次，还不行就回调界面提示一次
    （磁盘只读 / 写满时，用户改的尺寸、锁定、记录会静默丢掉）。
    """
    global _LAST_CFG_TEXT, _CFG_SAVE_ERR_SHOWN
    if cfg is None:
        cfg = load_cfg()
    try:
        text = json.dumps(cfg, ensure_ascii=False, indent=2, default=str)
    except Exception as exc:                       # noqa: BLE001
        _log("配置序列化失败：%r" % (exc,))
        return
    if text == _LAST_CFG_TEXT and CFG_FILE.exists():
        return
    last = None
    for attempt in range(3):
        try:
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            _cfg_rotate_backup()
            tmp = CFG_FILE.with_name(CFG_FILE.name + ".tmp")
            tmp.write_text(text, encoding="utf-8")
            os.replace(str(tmp), str(CFG_FILE))
            _LAST_CFG_TEXT = text
            _CFG_SAVE_ERR_SHOWN = False
            return
        except Exception as exc:                   # noqa: BLE001
            last = exc
            if attempt < 2:
                time.sleep(0.15 * (attempt + 1))
    _log("保存配置失败（已重试 3 次）：%r" % (last,))
    if not _CFG_SAVE_ERR_SHOWN:
        _CFG_SAVE_ERR_SHOWN = True
        hook = CFG_SAVE_ERR_HOOK
        if hook is not None:
            try:
                hook(last)
            except Exception:                      # noqa: BLE001
                pass


def set_cfg_err_hook(fn) -> None:
    """面板启动时注册：保存失败要能在界面上说一声，不能只写日志。"""
    global CFG_SAVE_ERR_HOOK
    CFG_SAVE_ERR_HOOK = fn


# ---------------- 会话事务：崩溃 / 强杀后的自动释放 ----------------
#
# cfg["lib"] 就是事务日志：收进助手时**先写记录再隐藏图标**，所以只要进程
# 在任意时刻被杀，下次启动读到的 lib 必然完整。启动时若发现上次没走完
# 正常退出（SESSION_FILE.dirty 还是 True），就把这些记录全部还原到桌面。


def _session_file() -> Path:
    return CONFIG_DIR / "desktoplite_session.json"


def _session_read() -> dict:
    try:
        data = json.loads(_session_file().read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:                             # noqa: BLE001
        return {}


def _session_write(dirty: bool) -> None:
    """记下"本次会话是否还持有条目"。dirty=False 表示已经释放干净。"""
    try:
        CONFIG_DIR.mkdir(parents=True, exist_ok=True)
        tmp = _session_file().with_name("desktoplite_session.json.tmp")
        tmp.write_text(json.dumps({"pid": os.getpid(),
                                   "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                                   "dirty": bool(dirty)},
                                  ensure_ascii=False), encoding="utf-8")
        os.replace(str(tmp), str(_session_file()))
    except Exception as exc:                      # noqa: BLE001
        _log("写会话标记失败：%r" % (exc,))


def _release_record_quiet(rec: dict) -> bool:
    """把一条记录还原到桌面，全程不弹框（退出/崩溃回收路径专用）。

    和 GlassPanel._release_one 同一套规则：attr 模式只要撤掉隐藏标记；
    move 模式（老数据/只读盘）先搬回原位置再让它显示。
    """
    if not isinstance(rec, dict):
        return True
    src = Path(str(rec.get("src") or ""))
    name = str(rec.get("name") or "")
    mode = str(rec.get("mode") or "attr")
    try:
        cur = src if (str(src) and src.exists()) else (lib_dir() / name)
    except OSError:
        return True
    try:
        if not cur.exists():
            return True                    # 文件本来就不在了：记录作废
    except OSError:
        return True
    try:
        in_lib = str(cur.parent).lower() == str(lib_dir()).lower()
    except Exception:                              # noqa: BLE001
        in_lib = False
    if mode == "move" or in_lib or (src.name and str(cur) != str(src)):
        dirs = desktop_dirs()
        desk = dirs[0] if dirs else None
        if str(src) and src.parent.exists():
            target = src
        elif desk is not None:
            target = desk / cur.name
        else:
            return False
        try:
            dst = (target if not target.exists()
                   else unique_path(target.parent, target.stem, target.suffix))
            _move_path(cur, dst)
        except Exception as exc:                   # noqa: BLE001
            _log("放回失败 %r：%r" % (str(cur), exc))
            return False
        cur = dst
    try:
        show_on_desktop(cur)
    except Exception as exc:                       # noqa: BLE001
        _log("撤销隐藏失败 %r：%r" % (str(cur), exc))
    return True


def _is_hidden(path: Path) -> bool:
    try:
        attrs = ctypes.windll.kernel32.GetFileAttributesW(str(path))
        return attrs != 0xFFFFFFFF and bool(attrs & 0x2)
    except Exception:                              # noqa: BLE001
        return False


def release_leftovers(reason: str = "") -> int:
    """把上次会话没释放干净的条目还给桌面，返回释放条数。

    判定依据是会话标记 + 文件当前是否真的还带着隐藏属性；正常退出后
    两样都是干净的，所以只有被强杀/崩溃/关机带走时才会走到真正的还原。
    """
    cfg = load_cfg()
    lib = [r for r in (cfg.get("lib") or []) if isinstance(r, dict)]
    boxes = [b for b in (cfg.get("boxes") or []) if isinstance(b, dict)]
    dirty = bool(_session_read().get("dirty"))
    held = 0
    for rec in lib:
        try:
            cur = Path(str(rec.get("src") or "")) or lib_dir() / str(rec.get("name") or "")
            if cur.exists() and _is_hidden(cur):
                held += 1
        except Exception:                          # noqa: BLE001
            pass
    if not dirty and not held:
        return 0
    _log("检测到上次未释放（%s），持有 %d 项，开始还原" % (reason or "异常退出", held))
    n = 0
    for rec in lib:
        try:
            if _release_record_quiet(rec):
                n += 1
        except Exception as exc:                   # noqa: BLE001
            _log("还原失败 %r：%r" % (rec, exc))
    for box in boxes:
        try:
            n += len(_restore_box_items(box))
        except Exception as exc:                   # noqa: BLE001
            _log("还原收纳盒失败 %r：%r" % (box.get("id"), exc))
    # 不按"文件还在不在"清名单：文件被挪走/盘符变了时留着记录，才能在面板里
    # 显示成「缺失」并右键「查找路径…」手动指回去。
    cfg["lib"] = lib
    try:
        save_cfg(cfg)
    except Exception as exc:                       # noqa: BLE001
        _log("回写配置失败：%r" % (exc,))
    try:
        refresh_shell()
    except Exception:                              # noqa: BLE001
        pass
    _session_write(False)
    _log("上次会话已还原 %d 项（记录保留，下次打开仍在列表里）" % n)
    return n


def _record_exists(rec: dict) -> bool:
    """记录指向的文件还在不在（不在了就从名单里清掉，免得列表里留死条目）。"""
    try:
        src = Path(str(rec.get("src") or ""))
        if str(src) and src.exists():
            return True
        return (lib_dir() / str(rec.get("name") or "")).exists()
    except Exception:                              # noqa: BLE001
        return False


def release_now_quiet() -> int:
    """当前进程内立刻释放（atexit / SIGTERM / 外部请求用），不碰 GUI。

    只把图标还给桌面，**记录保留**：下次打开助手还是这一份名单。
    """
    cfg = load_cfg()
    lib = [r for r in (cfg.get("lib") or []) if isinstance(r, dict)]
    n = 0
    for rec in lib:
        try:
            if _release_record_quiet(rec):
                n += 1
        except Exception:                          # noqa: BLE001
            pass
    for box in [b for b in (cfg.get("boxes") or []) if isinstance(b, dict)]:
        try:
            n += len(_restore_box_items(box))
        except Exception:                          # noqa: BLE001
            pass
    # 不按"文件还在不在"清名单：文件被挪走/盘符变了时留着记录，才能在面板里
    # 显示成「缺失」并右键「查找路径…」手动指回去。
    cfg["lib"] = lib
    try:
        save_cfg(cfg)
    except Exception:                              # noqa: BLE001
        pass
    try:
        if cfg.get("hide_desktop"):
            set_desktop_icons(True)
        # 此电脑/网络/回收站：退出时不无条件放回桌面——它们在助手里就一直藏着，
        # 否则每次开机（自启 → 助手列出 + 桌面也画）又变成两份。
        apply_sys_icons(refresh=False)
        refresh_shell()
    except Exception:                              # noqa: BLE001
        pass
    _session_write(False)
    return n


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


class _DesktopWatcher:
    """盯着桌面目录，一有变化就置个标志（读 ReadDirectoryChangesW 的通知）。

    和 360 桌面助手是一套路子：靠系统的事件通知，不是定时扫盘。
    通知本身不携带语义，只是「去查一下」的信号——真正的扫描和重绘仍然交给
    主线程做，免得后台线程直接碰 Tk。每个目录一个等待线程，句柄在 stop()
    里统一关掉，句柄一关阻塞中的 ReadDirectoryChangesW 立刻返回，线程自然退出。
    """

    # 只关心这四类：文件名/目录名/属性/大小。
    # 故意不要 LAST_WRITE——桌面上任何一个程序打开文件都会改写入时间，
    # 那会产生大量无意义的唤醒。
    FILTER = 0x1 | 0x2 | 0x4 | 0x8
    GENERIC_READ = 0x80000000
    FILE_SHARE_ALL = 0x1 | 0x2 | 0x4
    OPEN_EXISTING = 3
    FILE_FLAG_BACKUP_SEMANTICS = 0x02000000

    def __init__(self, dirs):
        self.dirs = []
        for d in dirs or []:
            try:
                if d and Path(d).is_dir():
                    self.dirs.append(str(d))
            except OSError:
                continue
        self.event = threading.Event()
        self.alive = False
        self._handles = []
        self._lock = threading.Lock()
        self._stop = False
        self._threads = []

    # ---- 对外 ----
    def start(self) -> "_DesktopWatcher":
        if self._stop or self._threads or not self.dirs:
            return self
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.ReadDirectoryChangesW.argtypes = [
                wintypes.HANDLE, ctypes.c_void_p, wintypes.DWORD, wintypes.BOOL,
                wintypes.DWORD, ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p, ctypes.c_void_p]
            k32.ReadDirectoryChangesW.restype = wintypes.BOOL
        except Exception:                      # noqa: BLE001
            return self
        for d in self.dirs:
            h = self._open(d)
            if not h:
                continue
            with self._lock:
                self._handles.append(h)
            t = threading.Thread(target=self._wait_loop, args=(h,),
                                 name="dl-watch", daemon=True)
            t.start()
            self._threads.append(t)
        self.alive = bool(self._threads)
        return self

    def take(self) -> bool:
        """有变化就返回 True 并把标志清掉。"""
        if not self.event.is_set():
            return False
        self.event.clear()
        return True

    def stop(self) -> None:
        self._stop = True
        with self._lock:
            handles, self._handles = self._handles, []
        for h in handles:
            self._abort(h)

    def _abort(self, handle) -> None:
        """先 CancelIoEx 把阻塞中的读取消掉，再关句柄。

        CloseHandle 必须声明 argtypes：不声明的话 ctypes 会按 32 位整型
        截断 handle，在 x64 上关不掉反而可能误关别的句柄。
        """
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CancelIoEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p]
            k32.CancelIoEx.restype = wintypes.BOOL
            k32.CancelIoEx(handle, None)
        except Exception:                      # noqa: BLE001
            pass
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            k32.CloseHandle.restype = wintypes.BOOL
            k32.CloseHandle(handle)
        except Exception:                      # noqa: BLE001
            pass

    def running(self) -> bool:
        return bool(self.alive and any(t.is_alive() for t in self._threads))

    # ---- 内部 ----
    def _open(self, path: str):
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.CreateFileW.restype = wintypes.HANDLE
            k32.CreateFileW.argtypes = [
                wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
                wintypes.HANDLE]
            h = k32.CreateFileW(path, self.GENERIC_READ, self.FILE_SHARE_ALL,
                                None, self.OPEN_EXISTING,
                                self.FILE_FLAG_BACKUP_SEMANTICS, None)
        except Exception:                      # noqa: BLE001
            return None
        if not h or h == wintypes.HANDLE(-1).value:
            return None
        return h

    def _wait_loop(self, handle) -> None:
        buf = ctypes.create_string_buffer(64 * 1024)
        back = wintypes.DWORD()
        try:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            while not self._stop:
                ok = k32.ReadDirectoryChangesW(
                    handle, ctypes.cast(buf, ctypes.c_void_p), len(buf),
                    False, self.FILTER, ctypes.byref(back), None, None)
                if self._stop:
                    break
                if not ok:
                    break                      # 句柄被关掉 / 目录没了
                if back.value:
                    self.event.set()
        except Exception:                      # noqa: BLE001
            pass
        finally:
            with self._lock:
                if handle in self._handles:
                    self._handles.remove(handle)
            self._abort(handle)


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


def unique_path(folder: Path, stem: str, suffix: str = "") -> Path:
    p = folder / (stem + suffix)
    n = 2
    while p.exists():
        p = folder / ("%s (%d)%s" % (stem, n, suffix))
        n += 1
    return p


# ---------- 收进助手 = 打「隐藏 + 系统」标记，文件一动都不动 ----------
# 只打「隐藏」在这台机器上不管用（资源管理器开着"显示隐藏文件"）。
# 实测：Hidden|System 两位一起打，桌面图标立刻消失，撤销后立刻回来，
# 而且不会看穿（"隐藏受保护的操作系统文件"默认是勾着的）。
FA_HIDDEN = 0x2
FA_SYSTEM = 0x4
FA_INVALID = 0xFFFFFFFF


def _get_attrs(path) -> int | None:
    try:
        k32 = ctypes.windll.kernel32
        k32.GetFileAttributesW.restype = ctypes.c_uint32
        k32.GetFileAttributesW.argtypes = [ctypes.c_wchar_p]
        cur = int(k32.GetFileAttributesW(str(path)))
        return None if cur == FA_INVALID else cur
    except Exception:                             # noqa: BLE001
        return None


def _set_attrs(path, flags: int) -> bool:
    try:
        k32 = ctypes.windll.kernel32
        k32.SetFileAttributesW.restype = ctypes.c_int
        k32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
        return bool(k32.SetFileAttributesW(str(path), flags))
    except Exception:                             # noqa: BLE001
        return False


def set_hidden_attr(path: Path, on: bool, system: bool | None = None) -> bool:
    """只动「隐藏」「系统」这两位，别把只读、存档等其它属性擦掉。

    system=None 表示系统位不动（老调用点用它，保持行为不变）。
    """
    cur = _get_attrs(path)
    if cur is None:
        return False
    new = (cur | FA_HIDDEN) if on else (cur & ~FA_HIDDEN)
    if system is True:
        new |= FA_SYSTEM
    elif system is False:
        new &= ~FA_SYSTEM
    if new == cur:
        return True
    return _set_attrs(path, new)


def notify_path(path) -> None:
    """让桌面立刻按新属性重画。

    只发 SHCNE_ATTRIBUTES 桌面是不理的（实测图标纹丝不动），
    必须再对父目录发一次 SHCNE_UPDATEDIR。
    """
    try:
        sh = ctypes.windll.shell32
        sh.SHChangeNotify.argtypes = [ctypes.c_long, ctypes.c_uint,
                                      ctypes.c_void_p, ctypes.c_void_p]
        p = Path(path)
        sh.SHChangeNotify(0x00000800, 0x0005, str(p), None)
        sh.SHChangeNotify(0x00001000, 0x0005, str(p.parent), None)
    except Exception:                             # noqa: BLE001
        pass


def hide_on_desktop(path) -> bool:
    """把一项从桌面「收走」：文件原地不动，只打 H+S 标记。"""
    if not set_hidden_attr(path, True, system=True):
        return False
    notify_path(path)
    return True


def show_on_desktop(path) -> bool:
    """把一项还给桌面：撤掉 H+S 标记。"""
    if not set_hidden_attr(path, False, system=False):
        return False
    notify_path(path)
    return True


def desktop_reveals_hidden() -> bool:
    """用户是不是把「显示隐藏文件」和「显示系统文件」都打开了。

    两个都打开时属性法就藏不住，只能退回搬移法。
    """
    try:
        import winreg
        with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Explorer\Advanced") as key:
            def _v(name):
                try:
                    return int(winreg.QueryValueEx(key, name)[0])
                except OSError:
                    return 0
            return bool(_v("Hidden")) and bool(_v("ShowSuperHidden"))
    except Exception:                             # noqa: BLE001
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
_FONT_CACHE: dict = {}


def _font(size: int, bold: bool = False):
    """按 (字号, 粗体) 缓存字体对象：每次 draw 都会调，不缓存太浪费。"""
    key = (int(size), bool(bold))
    hit = _FONT_CACHE.get(key)
    if hit is not None:
        return hit
    path = r"C:\Windows\Fonts\msyhbd.ttc" if bold else r"C:\Windows\Fonts\msyh.ttc"
    # msyh.ttc / msyhbd.ttc 里 index 1 是 "Microsoft YaHei UI"（界面用字面，
    # 小字号更清晰），取不到再退回 index 0 与 .ttf
    cands = ((path, 1), (path, 0), (path.replace(".ttc", ".ttf"), 0))
    font = None
    for n, idx in cands:
        try:
            font = ImageFont.truetype(n, size, index=idx)
            break
        except Exception:
            continue
    if font is None:
        font = ImageFont.load_default()
    _FONT_CACHE[key] = font
    return font


_TEXT_TILE_CACHE: dict = {}
_TEXT_TILE_MAX = 512


def _text_tile(text: str, font, fill):
    """把「1px 反色阴影 + 文字」预渲染成小 RGBA 贴片并缓存。

    文字每帧重渲染是 draw() 里最贵的一步（Font.render ≈ 0.28ms/次，阴影还要
    画两遍）；缓存后每帧只剩一次 alpha_composite。
    """
    key = (text, id(font), fill)
    hit = _TEXT_TILE_CACHE.get(key)
    if hit is not None:
        return hit
    tile = None
    try:
        tw = max(1, int(font.getlength(text)) + 4)
        asc, desc = font.getmetrics()
        tile = Image.new("RGBA", (tw, asc + desc + 4), (0, 0, 0, 0))
        td = ImageDraw.Draw(tile, "RGBA")
        dark_text = fill[0] < 128
        shade = (255, 255, 255, 150) if dark_text else (0, 0, 0, 215)
        td.text((1, 2), text, font=font, fill=shade)
        td.text((1, 1), text, font=font, fill=fill)
    except Exception:                         # noqa: BLE001
        tile = None
    if len(_TEXT_TILE_CACHE) >= _TEXT_TILE_MAX:
        _TEXT_TILE_CACHE.clear()
    _TEXT_TILE_CACHE[key] = tile
    return tile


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
    now_min = now.replace(second=0, microsecond=0)
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt)
        except Exception:
            pass
    for fmt in ("%H:%M", "%H点%M", "%H点"):
        try:
            dt = datetime.strptime(s, fmt).replace(year=now.year, month=now.month, day=now.day)
            if dt < now_min:                  # 同一分钟仍算今天，别手滑顺延到明天
                dt += timedelta(days=1)
            return dt
        except Exception:
            pass
    m = re.match(r"^(\d{1,2})[:：](\d{1,2})$", s)
    if m:
        dt = now.replace(hour=int(m.group(1)), minute=int(m.group(2)),
                         second=0, microsecond=0)
        if dt < now_min:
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
        lo, hi, best = 1, len(text) - 1, 0
        while lo <= hi:                       # 二分：宽度随字数单调递增
            mid = (lo + hi) // 2
            if d.textlength(text[:mid] + "…", font=font) <= max_w:
                best = mid
                lo = mid + 1
            else:
                hi = mid - 1
        if best > 0:
            return text[:best] + "…"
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
_IID_CTXMENU2 = _guid_from("{000214F4-0000-0000-C000-000000000046}")
_IID_CTXMENU3 = _guid_from("{BCFCE0A0-EC17-11D0-8D10-00A0C90F2719}")


def _vt(ptr, idx, restype, *args):
    vtbl = ctypes.cast(ptr, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p)))[0]
    return ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *args)(vtbl[idx])


class _CtxHost:
    """原生右键菜单的宿主窗口：把菜单消息转给 IContextMenu2，子菜单才正常。"""

    wndproc = None
    wc = None
    pcm2 = None
    pcm3 = None

    @classmethod
    def _proc(cls, hwnd, msg, wparam, lparam):
        # 菜单消息必须按实际 QI 到的接口版本转发。IContextMenu2 的
        # HandleMenuMsg 在 vtable[6]，IContextMenu3 的 HandleMenuMsg2 在
        # vtable[7] 且多一个 OUT 参数（vtable[0..2] 是 IUnknown，[3..5] 是
        # IContextMenu 的 QueryContextMenu/InvokeCommand/GetCommandString）。
        # 少跳一格就会调到 IContextMenu::GetCommandString 上，参数对不上，
        # 直接写坏内存 —— 就是「弹菜单偶尔闪退」的根因。
        # 消息 ID 也要用真正的菜单消息：WM_MENUSELECT(0x011F) /
        # WM_MENUCHAR(0x0120)。0x0023/0x0026 是 WM_QUEUESYNC /
        # WM_ICONERASEBKGND，转发过去只会让扩展误解参数。
        if msg in (0x0117, 0x011F, 0x0120, 0x002B, 0x002C):
            if cls.pcm3:
                try:
                    out = ctypes.c_ssize_t(0)
                    hr = _vt(cls.pcm3, 7, ctypes.c_long, ctypes.c_uint,
                             ctypes.c_size_t, ctypes.c_ssize_t,
                             ctypes.POINTER(ctypes.c_ssize_t))(
                                 cls.pcm3, msg, wparam, lparam,
                                 ctypes.byref(out))
                    if hr == 0:
                        return out.value
                except Exception:
                    pass
            if cls.pcm2:
                try:
                    _vt(cls.pcm2, 6, ctypes.c_long, ctypes.c_uint,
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
        u = ctypes.windll.user32
        k = ctypes.windll.kernel32
        # 程序是 64 位：HINSTANCE 在 0x140000000 一带，不声明 restype 会被当成
        # 32 位 int 截断，RegisterClass 拿到野句柄直接 access violation。
        k.GetModuleHandleW.restype = ctypes.c_void_p
        k.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        u.RegisterClassW.restype = ctypes.c_ushort
        u.RegisterClassW.argtypes = [ctypes.POINTER(_WNDCLASSW)]
        u.CreateWindowExW.restype = ctypes.c_void_p
        u.DefWindowProcW.restype = _LRESULT
        u.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                                     ctypes.c_size_t, ctypes.c_ssize_t]
        cls.wndproc = _WNDPROC(cls._proc)
        wc = _WNDCLASSW()
        wc.lpfnWndProc = ctypes.cast(cls.wndproc, ctypes.c_void_p)
        wc.hInstance = ctypes.c_void_p(k.GetModuleHandleW(None))
        cls._clsname = ctypes.c_wchar_p("VStartCtxHost")   # 必须常驻，别被回收
        wc.lpszClassName = cls._clsname
        cls.wc = wc
        u.RegisterClassW(ctypes.byref(wc))


_CUSTOM_ID0 = 0x7000          # 自定义项的命令 id 起点（系统项只用 1..0x6FFF）


def show_shell_menu(target, x: int, y: int, extra=None) -> None:
    """在 (x, y) 弹出资源管理器那一套原生右键菜单。

    extra: [(条目文字, 回调)] 或 [(条目文字, [(子项文字, 回调), ...])]，
    追加在系统菜单末尾，样式仍是系统原生菜单。
    """
    # shell 扩展在 QueryContextMenu 里大量用 SEH 探测内存，会产生自己吞掉的
    # 良性 access violation。faulthandler 抢在扩展前面把它当崩溃打印，还会
    # 打乱扩展的异常状态 —— 表现就是右键偶尔弹不出来、crash.log 狂涨。
    # 弹菜单这一小段时间把它关掉，出来再开。
    try:
        import faulthandler as _fh
        _was = _fh.is_enabled()
    except Exception:
        _fh = None
        _was = False
    if _was:
        try:
            _fh.disable()
        except Exception:
            _was = False
    try:
        _show_shell_menu(target, x, y, extra)
    finally:
        if _was:
            try:
                _fh.enable(file=_crash_fh(), all_threads=True)
            except Exception:
                pass


_CRASH_LOG_PATH = (
    (os.environ.get("LOCALAPPDATA")
     or str(Path.home() / "AppData" / "Local"))
    + r"\VStartClone\logs\crash.log")

_CRASH_FH = None


def _crash_fh():
    """复用一个 crash.log 文件对象。

    以前每弹一次右键就 open 一个新的、永不关闭：右键多了文件句柄一直涨，
    内容还可能因为多个句柄各自缓冲而互相覆盖。
    """
    global _CRASH_FH
    if _CRASH_FH is not None:
        try:
            if not _CRASH_FH.closed:
                return _CRASH_FH
        except Exception:                         # noqa: BLE001
            pass
    Path(_CRASH_LOG_PATH).parent.mkdir(parents=True, exist_ok=True)
    _CRASH_FH = open(str(_CRASH_LOG_PATH), "a", encoding="utf-8", buffering=1)
    return _CRASH_FH


def _show_shell_menu(target, x: int, y: int, extra=None) -> None:
    u = ctypes.windll.user32
    shell = ctypes.windll.shell32
    ole = ctypes.windll.ole32
    k32 = ctypes.windll.kernel32
    _CtxHost.ensure()
    # 这几行不能再省：不声明 restype，64 位句柄会被当成 32 位 int 截断，
    # 传进去就是无效句柄 —— 表现是右键直接 access violation（进程闪退）。
    u.CreateWindowExW.restype = ctypes.c_void_p
    u.CreateWindowExW.argtypes = [ctypes.c_uint, ctypes.c_wchar_p, ctypes.c_wchar_p,
                                  ctypes.c_uint, ctypes.c_int, ctypes.c_int,
                                  ctypes.c_int, ctypes.c_int, ctypes.c_void_p,
                                  ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p]
    u.CreatePopupMenu.restype = ctypes.c_void_p
    u.CreatePopupMenu.argtypes = []
    u.DestroyMenu.argtypes = [ctypes.c_void_p]
    u.DestroyWindow.argtypes = [ctypes.c_void_p]
    u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                           ctypes.POINTER(ctypes.c_ulong)]
    u.GetForegroundWindow.restype = ctypes.c_void_p
    u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
    u.TrackPopupMenuEx.restype = ctypes.c_int
    u.TrackPopupMenuEx.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_int,
                                   ctypes.c_int, ctypes.c_void_p, ctypes.c_void_p]
    u.AppendMenuW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
                              ctypes.c_size_t, ctypes.c_wchar_p]
    u.AppendMenuW.restype = ctypes.c_int
    k32.GetModuleHandleW.restype = ctypes.c_void_p
    # 这几个不声明 argtypes 就等着崩：CoTaskMemFree 默认按 32 位 int 收参数，
    # 64 位 pidl 指针被截断，释放的是一块随机地址 —— access violation，进程闪退。
    shell.SHParseDisplayName.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p,
                                         ctypes.POINTER(ctypes.c_void_p),
                                         ctypes.c_ulong,
                                         ctypes.POINTER(ctypes.c_ulong)]
    shell.SHParseDisplayName.restype = ctypes.c_long
    shell.SHBindToParent.argtypes = [ctypes.c_void_p,
                                     ctypes.POINTER(_GUID),
                                     ctypes.POINTER(ctypes.c_void_p),
                                     ctypes.POINTER(ctypes.c_void_p)]
    shell.SHBindToParent.restype = ctypes.c_long
    ole.CoTaskMemFree.argtypes = [ctypes.c_void_p]
    ole.CoTaskMemFree.restype = None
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

    def _abort(com=(), free_pidl=False):
        """失败路径统一收尾：释放接口指针 / pidl，销毁宿主窗口。

        以前这几个分支只 DestroyWindow 就 return，pidl、psf、pcm 全泄漏
        （每次右键都漏一个 shell 接口和一个 PIDL）。
        """
        _CtxHost.pcm2 = None
        _CtxHost.pcm3 = None
        for ptr in com:
            if ptr is not None and ptr.value:
                try:
                    _vt(ptr, 2, ctypes.c_long)(ptr)
                except Exception:                 # noqa: BLE001
                    pass
        if free_pidl:
            try:
                ole.CoTaskMemFree(pidl)
            except Exception:                     # noqa: BLE001
                pass
        try:
            u.DestroyWindow(hwnd)
        except Exception:                         # noqa: BLE001
            pass

    hr = shell.SHParseDisplayName(ctypes.c_wchar_p(str(target)), None,
                                  ctypes.byref(pidl), 0, None)
    if hr != 0:
        _abort()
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
        _abort((psf,), free_pidl=True)
        return
    pcm2 = ctypes.c_void_p()
    pcm3 = ctypes.c_void_p()
    try:
        _vt(pcm, 0, ctypes.c_long, ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p))(pcm,
                                             ctypes.byref(_IID_CTXMENU2),
                                             ctypes.byref(pcm2))
    except Exception:
        pcm2 = ctypes.c_void_p()
    try:
        _vt(pcm, 0, ctypes.c_long, ctypes.POINTER(_GUID),
            ctypes.POINTER(ctypes.c_void_p))(pcm,
                                             ctypes.byref(_IID_CTXMENU3),
                                             ctypes.byref(pcm3))
    except Exception:
        pcm3 = ctypes.c_void_p()
    _CtxHost.pcm3 = pcm3 if pcm3.value else None
    _CtxHost.pcm2 = pcm2 if pcm2.value else None

    hmenu = u.CreatePopupMenu()
    if not hmenu:
        _abort((pcm, pcm2, pcm3, psf), free_pidl=True)
        return
    _vt(pcm, 3, ctypes.c_long, ctypes.c_void_p, ctypes.c_ulong,
        ctypes.c_ulong, ctypes.c_ulong, ctypes.c_ulong)(pcm, hmenu, 0, 1,
                                                        0x6FFF, 0)
    cbacks = {}
    if extra:
        try:
            u.AppendMenuW(hmenu, 0x00000800, 0, None)          # MF_SEPARATOR
            for i, ent in enumerate(extra):
                label, act = ent[0], ent[1]
                base = _CUSTOM_ID0 + i * 0x100
                if isinstance(act, (list, tuple)):             # 带子菜单
                    hsub = u.CreatePopupMenu()
                    for j, pair in enumerate(act):
                        slabel, scall = pair[0], pair[1]
                        u.AppendMenuW(hsub, 0x00000000, base + 1 + j, slabel)
                        cbacks[base + 1 + j] = scall
                    u.AppendMenuW(hmenu, 0x00000010, int(hsub), label)  # MF_POPUP
                else:
                    u.AppendMenuW(hmenu, 0x00000000, base, label)
                    cbacks[base] = act
        except Exception:
            cbacks = {}
    cmd = u.TrackPopupMenuEx(hmenu, 0x0100 | 0x0002, x, y, hwnd, None)
    if cmd and cmd in cbacks:
        try:
            cbacks[cmd]()
        except Exception:
            pass
    elif cmd:
        info = _CMINVOKECOMMANDINFO()
        info.cbSize = ctypes.sizeof(_CMINVOKECOMMANDINFO)
        info.hwnd = hwnd
        info.lpVerb = ctypes.c_void_p(cmd - 1)
        info.nShow = 1
        _vt(pcm, 4, ctypes.c_long,
            ctypes.POINTER(_CMINVOKECOMMANDINFO))(pcm, ctypes.byref(info))
    u.DestroyMenu(hmenu)
    _CtxHost.pcm2 = None
    _CtxHost.pcm3 = None
    for ptr in (pcm3, pcm2, pcm, psf):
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
    DIS = "#8A929C"          # on #22262C ≈ 5.4:1
    GRP = "#8A929C"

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

    def add_group(self, label):
        """分组小标题：不可点、不响应 hover，只做视觉分区。"""
        self.items.append({"t": "group", "label": label})

    def add_cascade(self, label, menu, state="normal"):
        self.items.append({"t": "sub", "label": label, "menu": menu,
                           "on": state != "disabled"})

    # --- 显示/销毁 ---
    def show(self, x, y):
        if self.win is not None:
            # 同一个菜单对象被重复 show：先把旧窗口收掉，别留一个没人管的 Toplevel
            self._close_win()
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
            if it["t"] == "group":
                tk.Label(body, text=it["label"], anchor="w", justify="left",
                         bg=self.BG, fg=self.GRP, font=("Microsoft YaHei UI", 8, "bold"),
                         padx=14, pady=2).pack(fill="x", pady=(2, 0))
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
        # 按菜单弹出位置所在显示器的工作区裁剪（副屏右键不再被拉回主屏边缘）
        left, top, right, bottom = _work_area_for(x, y, w, h)
        x = max(left, min(x, right - w - 4))
        y = max(top, min(y, bottom - h - 4))
        self.win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.win.update_idletasks()
        # Tk 的 -topmost 在 overrideredirect 窗口上不生效，这里直接压 Win32
        try:
            u = ctypes.windll.user32
            # 显式声明签名：不声明时 64 位句柄会按 32 位截断，窗口样式设到别处
            u.GetAncestor.restype = ctypes.c_void_p
            u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            hwnd = u.GetAncestor(self.win.winfo_id(), 2) or self.win.winfo_id()
            u.GetWindowLongW.restype = ctypes.c_long
            u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            ex = u.GetWindowLongW(hwnd, -20) | 0x00000008 | 0x00000080  # TOPMOST|TOOLWINDOW
            u.SetWindowLongW.restype = ctypes.c_long
            u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            u.SetWindowLongW(hwnd, -20, ex)
            u.SetWindowPos.restype = wintypes.BOOL
            u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.UINT]
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass
        if self not in self.panel._menus:      # 重复 show 不要重复登记，否则越攒越多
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
            u.GetAncestor.restype = ctypes.c_void_p
            u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            hwnd = u.GetAncestor(self.win.winfo_id(), 2) or self.win.winfo_id()
            u.GetWindowLongW.restype = ctypes.c_long
            u.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
            ex = u.GetWindowLongW(hwnd, -20) | 0x00000008 | 0x00000080
            u.SetWindowLongW.restype = ctypes.c_long
            u.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            u.SetWindowLongW(hwnd, -20, ex)
            u.SetWindowPos.restype = wintypes.BOOL
            u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.UINT]
            u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0010)
        except Exception:
            pass
        return self

    def destroy(self):
        if self in self.panel._menus:
            self.panel._menus.remove(self)
        self._close_win()
        # 条目里挂着命令闭包和子菜单对象，销毁后一并松开，否则每次右键
        # 都留一份菜单树在内存里（子菜单又各自挂着 Toplevel）
        self.items = []

    def _close_win(self):
        """只收窗口，不动条目（show() 重开同一份菜单时还要用）。"""
        win = self.win
        if win is None:
            return
        self.win = None
        # 这个菜单是 overrideredirect + topmost 的自绘窗口，直接 destroy 有时
        # 会在屏幕上留一块残影（下面的桌面/面板不会重绘那块区域，点别处也
        # 抹不掉）。所以先隐藏、再挪到屏幕外，最后销毁，并把原区域标脏重画。
        u = ctypes.windll.user32
        rect = None
        try:
            win.update_idletasks()
            x0, y0 = win.winfo_rootx(), win.winfo_rooty()
            rect = _WRect(x0, y0, x0 + win.winfo_width(), y0 + win.winfo_height())
        except Exception:                               # noqa: BLE001
            rect = None
        try:
            # 显式声明签名，避免 64 位句柄按 32 位截断
            u.GetAncestor.restype = ctypes.c_void_p
            u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
            hwnd = u.GetAncestor(win.winfo_id(), 2) or win.winfo_id()
            u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
            u.ShowWindow(hwnd, 0)                       # SW_HIDE
            # 之前这里带了 SWP_NOMOVE（0x0002），挪出屏幕那一步其实从没生效过：
            # 只 NOSIZE|NOZORDER|NOACTIVATE，位置参数才会被采纳。
            u.SetWindowPos.restype = wintypes.BOOL
            u.SetWindowPos.argtypes = [wintypes.HWND, wintypes.HWND, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       wintypes.UINT]
            u.SetWindowPos(hwnd, 0, -32000, -32000, 0, 0,
                           0x0001 | 0x0004 | 0x0010)    # NOSIZE|NOZORDER|NOACTIVATE
        except Exception:                               # noqa: BLE001
            pass
        try:
            win.update_idletasks()
        except Exception:                               # noqa: BLE001
            pass
        try:
            win.destroy()
        except Exception:                               # noqa: BLE001
            pass
        try:
            # 只重绘菜单原来的矩形：以前传 (None, None) 会让整个桌面重绘一遍
            u.InvalidateRect.restype = wintypes.BOOL
            u.InvalidateRect.argtypes = [wintypes.HWND, ctypes.POINTER(_WRect),
                                         wintypes.BOOL]
            u.InvalidateRect(None, ctypes.byref(rect) if rect else None, True)
        except Exception:                               # noqa: BLE001
            pass


class _SafeToplevel(tk.Toplevel):
    """子窗口基类：登记 after 定时器，销毁时统一取消。

    直接 destroy 后仍挂着的 after 回调会引用已被删除的 Tcl 命令，
    Tk 就会报 invalid command name "..._poll_result" 之类的后台错误。
    """

    def after(self, ms, func=None, *args):
        if func is None:
            return tk.Toplevel.after(self, ms)
        if getattr(self, "_destroyed", False):
            return None
        if not hasattr(self, "_after_ids"):
            self._after_ids = set()
        box = [None]

        def _run():
            try:
                self._after_ids.discard(box[0])
            except Exception:                  # noqa: BLE001
                pass
            if getattr(self, "_destroyed", False):
                return
            try:
                func(*args)
            except tk.TclError:
                pass
        try:
            box[0] = tk.Toplevel.after(self, ms, _run)
        except Exception:                      # noqa: BLE001
            return None
        self._after_ids.add(box[0])
        return box[0]

    def _cancel_afters(self) -> None:
        for aid in list(getattr(self, "_after_ids", ()) or ()):
            try:
                tk.Toplevel.after_cancel(self, aid)
            except Exception:                  # noqa: BLE001
                pass
        try:
            self._after_ids.clear()
        except Exception:                      # noqa: BLE001
            pass

    def destroy(self) -> None:
        self._destroyed = True
        self._cancel_afters()
        try:
            tk.Toplevel.destroy(self)
        except Exception:                      # noqa: BLE001
            pass


class TodoWindow(_SafeToplevel):
    """事项清单（照原版样式）：圆点勾选、底部「添加待办事项」。"""

    HEAD = 44            # 标题栏高
    ROW = 34             # 每行高
    FOOT = 38            # 底部栏高
    RADIUS = 12
    MIN_W, MIN_H = 220, 120

    def __init__(self, panel, name: str) -> None:
        super().__init__(master=panel.root)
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
        """画底板：纯绘制，不抓屏（原因见模块里的 _make_base）。"""
        w, h = self._size()
        if w < 20 or h < 20 or Image is None:
            return
        mode = "glass"
        try:
            mode = str(self.panel.cfg.get("bg", "glass") or "glass")
        except Exception:
            mode = "glass"
        # 清单里是密排文字，纯透会看不清，蒙版压得比主面板实一点
        self._base = _make_base(w, h, mode, self.RADIUS, solid=(15, 20, 27, 248))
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
        # 自定义颜色可能存成 "#RRGGBB" 字符串，先统一成 RGBA 元组再用；
        # 否则 _text() 里拿字符串和整数比较（fill[0] < 128）直接 TypeError，
        # 整块待办窗只画到一半就中断（看着就是半屏空白）。
        if isinstance(col, str):
            col = _hex_rgba(col, 240) if col else None
        if done:
            col = (168, 176, 188, 225) if not col else col
        elif not col:
            col = (246, 249, 252, 240)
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
        if not self.collapsed and (event.x >= w - RESIZE_CORNER and
                                   event.y >= h - RESIZE_CORNER or
                                   event.x >= w - RESIZE_EDGE or
                                   event.y >= h - RESIZE_EDGE):
            rw = event.x >= w - RESIZE_EDGE or event.x >= w - RESIZE_CORNER
            rh = event.y >= h - RESIZE_EDGE or event.y >= h - RESIZE_CORNER
            self._resize = (event.x_root, event.y_root, w, h, rw, rh)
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
            x0, y0, w0, h0 = self._resize[:4]
            rw, rh = self._resize[4], self._resize[5]
            w = max(self.MIN_W, w0 + (event.x_root - x0)) if rw else w0
            h = max(self.MIN_H, h0 + (event.y_root - y0)) if rh else h0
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
        if new in todos and new != self.name:
            # 同名清单直接 pop 进去会把原来那份清单整份盖掉，先问一句
            if not messagebox.askyesno(
                    APP_NAME,
                    "已经有一个叫「%s」的清单了，要覆盖它吗？" % new,
                    parent=self):
                return
        todos[new] = todos.pop(self.name, [])
        self.panel._todo_wins.pop(self.name, None)
        self.name = new
        self.panel._todo_wins[new] = self
        self.panel._save_todos()
        self.draw()

    def delete_list(self) -> None:
        # 和收纳盒一致：不弹确认，点一下直接解散（清单和事项一起没）
        self.panel.dissolve_todo(self.name)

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
        m.add_command(label="解散这个清单", command=self.delete_list)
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
        self._lock = threading.Lock()  # 窗口消息线程 append / 主线程取走，必须互斥
        self.hwnd = 0
        self._proc = None
        self._old = None
        try:
            self.install()
        except Exception as exc:                  # noqa: BLE001
            _log("拖放安装失败：%r" % (exc,))

    def take_pending(self) -> list:
        """原子取走排队的拖放（取走和清空之间不会有新条目漏掉）。"""
        with self._lock:
            if not self.pending:
                return []
            out, self.pending = self.pending, []
        return out

    def _dbg(self, msg: str) -> None:
        if not os.environ.get("VSTART_DL_DEBUG"):
            return
        try:
            with open(str(_log_dir() / "drop-debug.log"), "a", encoding="utf-8") as f:
                f.write("%s %s\n" % (time.strftime("%H:%M:%S"), msg))
        except Exception:
            pass

    def install(self) -> None:
        u = ctypes.WinDLL("user32", use_last_error=True)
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
        u.DefWindowProcW.restype = ctypes.c_ssize_t
        u.DefWindowProcW.argtypes = [ctypes.c_void_p, ctypes.c_uint,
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
                        with self._lock:
                            self.pending.append(files)
                except Exception as exc:          # noqa: BLE001
                    self._dbg("err %r" % (exc,))
                    _log("拖放读取失败：%r" % (exc,))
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
        # SetWindowLongPtr 失败时返回 0；但旧值是 0 也算「成功」。所以先清
        # 错误码再判 GetLastError，否则子类化失败会被当成成功，之后所有消息
        # 都落到 DefWindowProcW，根窗口再也不重绘（面板变空白）。
        ctypes.set_last_error(0)
        old = u.SetWindowLongPtrW(ctypes.c_void_p(hwnd), self.GWLP_WNDPROC,
                                  ctypes.cast(self._proc, ctypes.c_void_p))
        err = ctypes.get_last_error()
        if not old and err:
            self._old = None
            _log("拖放子类化失败 hwnd=%s err=%s" % (hwnd, err))
            self._dbg("subclass FAILED err=%s" % (err,))
            return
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


def _screen_box() -> tuple:
    """屏幕尺寸（物理像素，和 Tk 的 geometry 同一坐标系）。"""
    try:
        u = ctypes.windll.user32
        w, h = int(u.GetSystemMetrics(0)), int(u.GetSystemMetrics(1))
        if w > 0 and h > 0:
            return w, h
    except Exception:                              # noqa: BLE001
        pass
    return 1920, 1080


def _make_base(w: int, h: int, mode: str, radius: int, solid=None):
    """生成窗口底板（纯绘制，不抓屏）。

    以前这里是「把窗口设成全透明 -> ImageGrab 抓一块屏幕 -> 高斯模糊 -> 贴回来」，
    实测一块 214x217 要 46~70ms（再叠加 sleep 20ms 等透明生效），拖边框改大小时
    每移动一下就重来一次，卡得很明显。而 clear 模式抓回来贴上去，和「整块透明」
    肉眼几乎没有差别，纯属白抓。

    现在：
      * clear：整块填成色键色，Tk 的 -transparentcolor 会把它抠掉，
        背后壁纸原样透出来（文字靠自带的阴影撑对比度，不依赖底板）；
      * glass：固定的深色竖向渐变 + 顶部高光，看着是一块深色玻璃；
      * solid：给清单/信息栏用的不透明深色板（密排文字必须压住背景才看得清）。
    214x217 一块约 0.1ms，比原来快几百倍，也再不会闪一下。
    """
    if Image is None:
        return None
    if solid is not None:
        rgba = Image.new("RGBA", (w, h), solid)
    elif mode == "clear":
        # 真·全透明：底板一个像素都不画，只剩文字和图标。以前这里填的是
        # 不透明 (22,27,34)，所谓「完全透明」其实是一整块深色板，用户把
        # 透明度拉到 0 也看不出区别。
        rgba = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    else:
        rgba = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(rgba)
        top, bottom = (32, 40, 52), (18, 23, 31)
        span = max(1, h - 1)
        for i in range(h):
            k = i / span
            d.line([(0, i), (w, i)],
                   fill=(int(top[0] + (bottom[0] - top[0]) * k),
                         int(top[1] + (bottom[1] - top[1]) * k),
                         int(top[2] + (bottom[2] - top[2]) * k),
                         250))
        hl = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        dh = ImageDraw.Draw(hl)
        for i in range(min(60, h)):
            dh.line([(0, i), (w, i)],
                    fill=(255, 255, 255, int(24 * (1 - i / 60))))
        rgba = Image.alpha_composite(rgba, hl)
    mask = Image.new("L", (w, h), 0)
    ImageDraw.Draw(mask).rounded_rectangle([0, 0, w - 1, h - 1], radius=radius, fill=255)
    rgba.putalpha(ImageChops.multiply(rgba.getchannel("A"), mask))
    return rgba

class _MONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong),
                ("rcMonitor", _WRect),
                ("rcWork", _WRect),
                ("dwFlags", ctypes.c_ulong)]


def _work_area_for(x, y, w: int, h: int) -> tuple:
    """离这个矩形最近的那块显示器的工作区（不含任务栏）。

    以前全用主屏尺寸：副屏上的面板每 5 秒被 _screen_guard「拉回主屏」，
    多屏用户根本没法把面板放到第二块屏上。
    """
    try:
        u = ctypes.windll.user32
        r = _WRect(int(x), int(y), int(x) + max(1, int(w)),
                   int(y) + max(1, int(h)))
        u.MonitorFromRect.restype = ctypes.c_void_p
        u.MonitorFromRect.argtypes = [ctypes.POINTER(_WRect), ctypes.c_ulong]
        hmon = u.MonitorFromRect(ctypes.byref(r), 2)   # MONITOR_DEFAULTTONEAREST
        if hmon:
            mi = _MONITORINFO()
            mi.cbSize = ctypes.sizeof(_MONITORINFO)
            u.GetMonitorInfoW.argtypes = [ctypes.c_void_p,
                                          ctypes.POINTER(_MONITORINFO)]
            u.GetMonitorInfoW.restype = ctypes.c_int
            if u.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
                rc = mi.rcWork
                if rc.right > rc.left and rc.bottom > rc.top:
                    return rc.left, rc.top, rc.right, rc.bottom
    except Exception:                              # noqa: BLE001
        pass
    return _screen_work_area()


def _fit_on_screen(x, y, w, h, edge: int = 4) -> tuple:
    """把窗口坐标夹回它所在那块显示器的可见区域内。

    换分辨率、拔掉副屏、或者被拖出边界之后，窗口不会再也点不到 ——
    下次打开（或重启程序）会自动回到能看见的位置。判断用「离它最近的
    显示器」，副屏上的窗口就留在副屏上。
    """
    try:
        w, h = max(60, int(w)), max(30, int(h))
    except Exception:                              # noqa: BLE001
        w, h = 200, 120
    try:
        x, y = int(x), int(y)
    except Exception:                              # noqa: BLE001
        x, y = edge, edge
    left, top, right, bottom = _work_area_for(x, y, w, h)
    x = max(left + edge, min(x, max(left + edge, right - w - edge)))
    y = max(top + edge, min(y, max(top + edge, bottom - h - edge)))
    return x, y


def _on_screen(x, y, w, h, edge: int = 4) -> bool:
    """窗口是不是落在它所在那块显示器的可见范围内（副屏同样算数）。"""
    left, top, right, bottom = _work_area_for(x, y, w, h)
    return (x + w > left + edge + 40 and x < right - edge - 40
            and y + h > top + edge + 40 and y < bottom - edge - 40)


def _free_spot(sw: int, sh: int, w: int, h: int, busy: list,
               gap: int = 12, top_reserve: int = 56, step: int = 32) -> tuple:
    """在屏幕上找一块不压住任何已有面板的位置。

    busy: [(x, y, w, h), ...] 已经占着的地方。
    gap: 两个窗口之间至少留的空隙。
    top_reserve: 屏幕顶上这一条不放东西 —— 上边的快捷栏/标题条就住在那儿。

    从上往下、从左往右扫；实在找不到就退回右下角。
    """
    right = max(top_reserve + 1, sw - w - 8)
    bottom = max(top_reserve + 1, sh - h - 48)

    def clash(x, y):
        for ox, oy, ow, oh in busy:
            if (x < ox + ow + gap and ox < x + w + gap
                    and y < oy + oh + gap and oy < y + h + gap):
                return True
        return False

    y = top_reserve
    while y <= bottom:
        x = 8
        while x <= right:
            if not clash(x, y):
                return x, y
            x += step
        y += step
    return _fit_on_screen(sw - w - 24, sh - h - 80, w, h)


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
                show_on_desktop(dest)
                moved.append(str(dest))
                continue
            except Exception:                     # noqa: BLE001
                pass
        # 属性法收进来的项：文件本来就在原位，撤掉标记它就回桌面了
        try:
            restored = show_on_desktop(p)
        except Exception:                         # noqa: BLE001
            restored = False
        if restored:
            # 已经回桌面了就不能再留在盒子里，否则重启后桌面和盒子各一份
            moved.append(str(p))
            continue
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


_WHEEL_PANELS: list = []
_WHEEL_BOUND_ROOTS: set = set()


def _wheel_dispatch(event) -> None:
    """全局滚轮分发：只转给还活着的栏，栏关闭后不留失效回调。"""
    for p in list(_WHEEL_PANELS):
        try:
            if p.winfo_exists():
                p._wheel_anywhere(event)
        except Exception:                      # noqa: BLE001
            pass


class InfoPanel(_SafeToplevel):
    """新闻栏 / 股票栏：标题栏 + 行列表 + 定时自动刷新。"""

    HEAD = 46
    ROW = 30
    RADIUS = 12
    INTERVAL = 180000

    def _max_scroll(self) -> int:
        """最多能往上推多少：行全露出来了就一步也不许再滚。

        InfoPanel 一直没有这个方法（只有 GlassPanel 有），于是每次刷新走到
        draw 就 AttributeError，新闻/股票/商品/影视栏全都停在旧内容不刷新。
        """
        w, h = self._size()
        view = max(0, (h - 24) - self.HEAD)
        return max(0, len(self.rows) * self.ROW - view)

    def _fs(self, px: int) -> int:
        """信息栏字号也跟随「字体大小」百分比（和主面板共用同一份配置）。"""
        try:
            pct = int(round(float(self.panel.cfg.get("font_scale")
                                  or FONT_SCALE_DEFAULT)))
        except Exception:                      # noqa: BLE001
            pct = FONT_SCALE_DEFAULT
        pct = max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, pct))
        return max(7, int(round(px * pct / 100.0)))


    def __init__(self, panel, spec: dict) -> None:
        super().__init__(master=panel.root)
        self.panel = panel
        self.spec = spec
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
        x, y = _fit_on_screen(x, y, w, h)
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
        # 用常驻分发器，栏关闭时只从注册表移除，不在全局绑定里留失效命令。
        _WHEEL_PANELS.append(self)
        try:
            r = panel.root
            if id(r) not in _WHEEL_BOUND_ROOTS:
                _WHEEL_BOUND_ROOTS.add(id(r))
                r.bind_all("<MouseWheel>", _wheel_dispatch, add="+")
        except Exception:                      # noqa: BLE001
            pass
        c.bind("<Button-3>", lambda e: self.menu(e.x_root, e.y_root))
        self.after(80, self.refresh_bg)
        # 启动时不再自动下沉：只有显式开了「总在最前」才按置顶摆一次，
        # 否则一律不碰 Z 序（zorder=False 只设 NOACTIVATE 样式）。
        _ontop = getattr(self, "_ontop", False)
        self.after(120, lambda: self.set_no_activate(_ontop, zorder=_ontop))
        self.after(240, self.reload)

    def destroy(self) -> None:
        try:
            if self in _WHEEL_PANELS:
                _WHEEL_PANELS.remove(self)
        except Exception:                      # noqa: BLE001
            pass
        super().destroy()

    def set_no_activate(self, on: bool = True, force: bool = False,
                        zorder: bool = True) -> None:
        """浮在其他窗口之上时不抢焦点，否则第一次点击只用来激活窗口，看着像没反应。

        zorder=False 时只改 WS_EX_NOACTIVATE 样式，完全不碰 Z 序 —— 启动、
        拖动结束这类自动流程都走这个分支，避免栏窗口自己下沉/乱跳。
        """
        try:
            u = ctypes.windll.user32
            hwnd = int(self.winfo_id())
            u.GetAncestor.restype = ctypes.c_void_p
            root = int(u.GetAncestor(ctypes.c_void_p(hwnd), 2) or hwnd)
            gwl = u.GetWindowLongW(root, -20)
            want = (gwl | 0x08000000) if on else (gwl & ~0x08000000)
            if gwl != want:                     # 样式没变就别重复设，省得重绘
                u.SetWindowLongW(root, -20, want)
            if not zorder:
                return
            if on:
                target = -1                     # HWND_TOPMOST
            else:
                # 沉到 Z 序最底层：任何应用窗口（浏览器/资源管理器/聊天框）都会
                # 自动盖住它，不挡视线。以前锚 Progman 期望「墙纸之上、普通窗口
                # 之下」，实测会被 Tk 自己抬回最上层（截图能盖住浏览器），故改底。
                if not force and at_z_bottom(root):
                    self._repaint_after_sink()
                    return                      # 已经在最底：一次 API 都不调
                sink_to_bottom(root)
                # 沉底会把分层窗口的画布内容清成整块透明（见 sink_to_bottom 注释），
                # 补的那次 NOZORDER SetWindowPos 在打包版里并不总能刷回来。表现就是
                # 面板还在、位置也对，屏幕上却什么都没有 —— 用户看到的就是
                # 「新闻/股票/商品/影视都没数据了」。所以这里强制重画一遍。
                self._repaint_after_sink()
                return
            u.SetWindowPos(ctypes.c_void_p(root), ctypes.c_void_p(target),
                           0, 0, 0, 0, 0x0002 | 0x0001 | 0x0010)
        except Exception:
            pass

    def _repaint_after_sink(self) -> None:
        """沉底之后把画布内容重新贴回去。

        Tk 的画布图不会因为窗口被压到 Z 序最底而自动重画，必须再
        itemconfigure 一次图片，否则出现「窗口在、内容全空」的假象 ——
        用户看到的就是「栏目都没数据了」。延时 60ms 等 SetWindowPos
        真正生效，避免被随后的重排再清掉。
        """
        def _go():
            try:
                if not self.winfo_exists():
                    return
                if getattr(self, "_photo", None) is not None and self._img_item:
                    self.canvas.itemconfigure(self._img_item, image=self._photo)
                else:
                    self.draw()
            except Exception:                 # noqa: BLE001
                pass
        try:
            self.after(60, _go)
        except Exception:                     # noqa: BLE001
            pass

    def _settle(self) -> None:
        """保留空实现：层级不再自动调整，谁来调都不动。

        以前这里停手 4 秒把所有面板沉回桌面层，正是「面板自己往下沉」的元凶。
        """
        return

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
            open_url_ext(payload)          # 跟随主程序的「打开方式」设置
        except Exception:
            pass

    # ---------- 几何/背景 ----------
    def _size(self) -> tuple[int, int]:
        return self.winfo_width(), self.winfo_height()

    def refresh_bg(self) -> None:
        """画底板：纯绘制，不抓屏（原因见模块里的 _make_base）。"""
        w, h = self._size()
        if w < 20 or h < 20 or Image is None:
            return
        self._base = _make_base(w, h, "glass", self.RADIUS, solid=(17, 22, 29, 248))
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

        d.text((14, 14), (self.spec.get("title") or "信息栏")[:12],
               font=_font(self._fs(13), True), fill=(255, 255, 255, 240))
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
        font = _font(self._fs(12))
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
                self._text(d, (14, y + 10), left, _font(self._fs(10)), hcol)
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
                       _font(self._fs(11)), (186, 195, 208, 205))
        self._draw_scrollbar(d, img)
        d.line([(10, h - 23), (w - 10, h - 23)], fill=(255, 255, 255, 18), width=1)
        d.text((14, h - 19), self.status, font=_font(self._fs(10)),
               fill=(170, 180, 196, 225))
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
        if not self.collapsed and (event.x >= w - RESIZE_CORNER and
                                   event.y >= h - RESIZE_CORNER or
                                   event.x >= w - RESIZE_EDGE or
                                   event.y >= h - RESIZE_EDGE):
            rw = event.x >= w - RESIZE_EDGE or event.x >= w - RESIZE_CORNER
            rh = event.y >= h - RESIZE_EDGE or event.y >= h - RESIZE_CORNER
            self._resize = (event.x_root, event.y_root, w, h, rw, rh)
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
            x0, y0, w0, h0 = self._resize[:4]
            rw, rh = self._resize[4], self._resize[5]
            w = max(200, w0 + (event.x_root - x0)) if rw else w0
            h = max(110, h0 + (event.y_root - y0)) if rh else h0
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
                # 拖动结束也不再重设层级：位置变了而已，Z 序不该跟着动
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
            m.add_command(label="添加股票/基金/期货/外汇…", command=self.add_quote)
            m.add_command(label="管理自选…", command=self.edit_symbols)
        elif kind == "news":
            m.add_command(label="选择新闻源…", command=self.choose_sources)
        elif kind == "market":
            m.add_command(label="选择品种…", command=self.choose_market)
        elif kind == "movie":
            m.add_command(label="输入网址抓影视…", command=self.add_url_source)
            m.add_command(label="管理影视源（增删改／启停）…",
                          command=self.manage_sources)
        elif kind == "crawler":
            m.add_command(label="爬虫设置（网址／关键词）…", command=self.crawl_setup)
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
            APP_NAME, "自选（逗号分隔）：股票 600519 / 指数 sh000001 / 基金 f:000001 /\n"
                      "期货 nf_AU0 / 外汇 fx_susdcny：",
            initialvalue=cur, parent=self)
        if not text:
            return
        codes = []
        for c in text.replace("，", ",").split(","):
            c = c.strip()
            if not c:
                continue
            low = c.lower()
            if low.startswith("f:"):
                codes.append("f:" + c[2:].strip())
            elif low.startswith(("nf_", "hf_", "fx_")):
                codes.append(low)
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
        dlg = MarketDialog(self, cur, self.spec.get("province") or "jilin",
                           self.spec.get("fx") or [])
        self.wait_window(dlg)
        if dlg.result is None:
            return
        self.spec["keys"] = dlg.result
        self.spec["province"] = dlg.province
        self.spec["fx"] = list(getattr(dlg, "result_fx", []) or [])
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
    {"name": "关键词", "kind": "keyword"},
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
    # ---- 权威外网媒体 ----
    {"name": "BBC 中文（外网）", "url": "https://feeds.bbci.co.uk/zhongwen/simp/rss.xml",
     "builtin": True},
    {"name": "BBC World（外网）", "url": "https://feeds.bbci.co.uk/news/world/rss.xml",
     "builtin": True},
    {"name": "纽约时报（外网）",
     "url": "https://rss.nytimes.com/services/xml/rss/nyt/World.xml", "builtin": True},
    {"name": "卫报（外网）", "url": "https://www.theguardian.com/world/rss",
     "builtin": True},
    {"name": "NPR（外网）", "url": "https://feeds.npr.org/1001/rss.xml", "builtin": True},
    {"name": "半岛电视台（外网）", "url": "https://www.aljazeera.com/xml/rss/all.xml",
     "builtin": True},
    {"name": "德国之声（外网）", "url": "https://rss.dw.com/rdf/rss-chi-all",
     "builtin": True},
    {"name": "法广中文（外网）", "url": "https://www.rfi.fr/cn/rss", "builtin": True},
    {"name": "华尔街日报（外网）",
     "url": "https://feeds.a.dj.com/rss/RSSWorldNews.xml", "builtin": True},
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
    # 关键词 / 手动网址都是用户自己敲的，最想看，插到「AI 前沿」后面；
    # 留在 custom 尾部会被 90 行的截断挡掉，面板上根本看不见。
    kws = [x for x in custom if x.get("kind") in ("keyword", "scrape")]
    rest = [x for x in custom if x.get("kind") not in ("keyword", "scrape")]
    if kws:
        head = [x for x in builtin if x["name"] in ("要闻", "AI 前沿")]
        tail = [x for x in builtin if x["name"] not in ("要闻", "AI 前沿")]
        builtin = head + kws + tail
    return builtin + rest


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
                                          "User-Agent": "MStart"},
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


def _keyword_news(keyword: str, num: int = 20) -> list:
    """关键词新闻：Google News + 360 资讯（+ Bing 兜底），交错合并去重。

    Google 结果最全但要走代理，360 国内直连且是简体，两边轮流上，
    保证没代理时也有内容、有代理时也不被港台繁体源占满。
    """
    kw = (keyword or "").strip()
    if not kw:
        return []
    from urllib.parse import quote as _q
    urls = [
        "https://news.google.com/rss/search?q=%s&hl=zh-CN&gl=CN&ceid=CN:zh-Hans" % _q(kw),
    ]
    bing = "https://www.bing.com/news/search?q=%s&format=RSS" % _q(kw)

    def grab(u):
        try:
            return [(t, l, ts) for t, l, ts in _feed_items(u, num, timeout=4)]
        except Exception:                          # noqa: BLE001
            return []

    def grab_cn(k):
        try:
            html = _http_get("https://news.so.com/ns?q=" + _q(k),
                             {"User-Agent": "Mozilla/5.0"}, timeout=6) \
                .decode("utf-8", "ignore")
        except Exception:                          # noqa: BLE001
            return []
        out, seen = [], set()
        for u, t in re.findall(
                r'<a[^>]+href="(https?://[^"]+)"[^>]*?title="([^"]{8,80})"', html):
            if "so.com/s?" in u:
                continue
            t = (t.replace("&quot;", '"').replace("&amp;", "&")
                  .replace("&#39;", "'").replace("&lt;", "<").replace("&gt;", ">")).strip()
            if len(t) < 8 or t in seen:
                continue
            seen.add(t)
            out.append((t, u))
        return out[:num]

    from concurrent.futures import ThreadPoolExecutor, wait as _wait
    ex = ThreadPoolExecutor(max_workers=3)
    futs = [ex.submit(grab, u) for u in urls]
    f_cn = ex.submit(grab_cn, kw)
    f_bing = ex.submit(grab, bing)
    done, _p = _wait(futs + [f_cn, f_bing], timeout=6)
    timed, plain, tail = [], [], []
    for fu in done:
        try:
            res = fu.result(timeout=0)
        except Exception:                          # noqa: BLE001
            continue
        if fu is f_bing:                          # 港台繁体源，只当兜底
            tail.extend((it[0], it[1]) for it in res)
            continue
        for it in res:
            (timed if len(it) == 3 else plain).append(it)
    ex.shutdown(wait=False, cancel_futures=True)
    if not timed and not plain and not tail:
        raise RuntimeError("关键词「%s」没有搜到新闻" % kw)

    timed.sort(key=lambda x: x[2] or 0, reverse=True)
    seen = set()

    def dedupe(seq):
        keep = []
        for it in seq:
            k = re.sub(r"\W+", "", it[0].lower())[:24]
            if not k or k in seen:
                continue
            seen.add(k)
            keep.append(it)
        return keep

    timed, plain = dedupe(timed), dedupe(plain)
    out, i, j = [], 0, 0
    while len(out) < num and (i < len(timed) or j < len(plain)):
        if i < len(timed):
            out.append((timed[i][0], timed[i][1]))
            i += 1
        if len(out) >= num:
            break
        if j < len(plain):
            out.append((plain[j][0], plain[j][1]))
            j += 1
    if len(out) < num and tail:
        for t, l in dedupe(tail):
            if len(out) >= num:
                break
            out.append((t, l))
    return out


def _page_charset(raw: bytes) -> str:
    m = re.search(rb'charset\s*=\s*["\']?\s*([\w-]+)', raw[:6000], re.I)
    if not m:
        return "utf-8"
    enc = m.group(1).decode("ascii", "ignore").lower()
    if enc in ("gb2312", "gbk", "gb18030"):
        return "gb18030"
    if enc in ("utf8", "utf-8"):
        return "utf-8"
    return enc or "utf-8"


def _page_text(raw: bytes) -> str:
    """按页面自己声明的编码解，解坏了再退回 utf-8 / gb18030。"""
    for e in (_page_charset(raw), "utf-8", "gb18030"):
        try:
            s = raw.decode(e)
        except Exception:                          # noqa: BLE001
            continue
        if s.count("\ufffd") <= 3:
            return s
    return raw.decode("utf-8", "ignore")


# 页面上到处都有的导航/版权词，抓标题时直接踢掉
_SCRAPE_NAV = {
    "首页", "登录", "注册", "更多", "关于我们", "联系我们", "广告服务", "招聘",
    "客户端", "客户端下载", "隐私政策", "版权声明", "免责声明", "版权所有",
    "返回首页", "上一篇", "下一篇", "查看全文", "点击查看", "阅读原文",
    "分享", "分享到", "收藏", "设为首页", "加入收藏", "网站地图", "用户协议",
    "意见反馈", "无障碍", "English", "中文", "全部", "更多>>", "查看更多",
}

# 标题里带这些词、又不够长的，基本都是导航/推广位，不是新闻
_SCRAPE_BAD_SUB = ("注册", "登录", "下载", "客户端", "公开课", "手机版", "电脑版",
                   "开通会员", "意见反馈", "隐私", "版权", "ICP", "违法和不良",
                   "举报", "邮箱", "App", "APP", "app", "官方微信", "扫码",
                   "公网安备", "网安备", "许可证", "用户协议", "免责")


_UA_FULL = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")


def _links_from_html(html: str, base: str) -> list:
    """从页面里挑出「像标题」的链接，返回 [(标题, 绝对地址)]，不限条数。

    「手动添加网址」和爬虫窗口共用这一套规则：导航词、图片/脚本链接、
    页内锚点先剔掉，相对地址按 base 补全。
    """
    u = base
    out, seen = [], set()
    for href, inner in re.findall(
            r'<a\b[^>]*?href\s*=\s*["\']([^"\']+)["\'][^>]*>(.*?)</a>',
            html, re.S | re.I):
        h = href.strip()
        if not h or h.startswith(("#", "javascript:", "mailto:", "tel:", "void(")):
            continue
        if re.search(r"\.(jpg|jpeg|png|gif|bmp|svg|ico|css|js|zip|rar|exe|apk)"
                     r"(\?|$)", h, re.I):
            continue
        title = re.sub(r"<[^>]+>", " ", inner)
        for a, b in (("&nbsp;", " "), ("&quot;", '"'), ("&amp;", "&"),
                     ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">")):
            title = title.replace(a, b)
        title = re.sub(r"\s+", " ", title).strip()
        # 「推荐 xx」「独家 xx」这类前缀是站内标位，标题本身是新闻
        title = re.sub(r"^(推荐|热点|要闻|独家|视频|图集|直播)\s+", "", title)
        if not 10 <= len(title) <= 60:
            continue
        if title in _SCRAPE_NAV:
            continue
        # 短标题里出现「注册/下载/客户端/App」这种词 = 导航或推广位
        if len(title) < 22 and any(w in title for w in _SCRAPE_BAD_SUB):
            continue
        # 纯大写英文的短串是站名/栏目名（IP SHANGHAI、SIXTH TONE）
        if (not re.search(r"[\u4e00-\u9fff]", title)
                and (title.isupper() or len(title) < 18)):
            continue
        # 「xxx_频道_站名」这类是栏目页标题，不是一条新闻
        if title.count("_") >= 2 or title.count("|") >= 2:
            continue
        key = re.sub(r"\W+", "", title)[:24]
        if not key or key in seen:
            continue
        seen.add(key)
        out.append((title, urllib.parse.urljoin(u, h)))
    return out


def _fetch_html(url: str, timeout: int = 9) -> str:
    """按网址取页面，自动判编码。"""
    u = (url or "").strip()
    if not u.lower().startswith(("http://", "https://")):
        u = "https://" + u
    raw = _http_get(u, {"User-Agent": _UA_FULL,
                        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
                    timeout=timeout)
    return _page_text(raw)


# ---------- 通用抽取：给一个选择器，想抓文本/链接/图片/属性都行 ----------
# 抓取不该是一种内容写一套规则。这里做成一件事：用户指哪儿，就抓哪儿。
# 选择器只支持日常够用的那部分（tag / .class / #id / [attr] / [attr=v] /
# 空格后代 / > 子元素 / 逗号并列），不引第三方库。


class _Dom:
    __slots__ = ("tag", "attrs", "kids", "parent")

    def __init__(self, tag: str, attrs: dict, parent=None) -> None:
        self.tag = tag
        self.attrs = attrs or {}
        self.kids = []
        self.parent = parent


_VOID_TAGS = {"br", "img", "input", "meta", "link", "hr", "source", "area",
              "base", "col", "embed", "param", "track", "wbr"}


class _DomBuilder(_HtmlParser or object):   # 缺了 html.parser 时用 object 占位，走正则退路
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Dom("#root", {})
        self.stack = [self.root]

    def handle_starttag(self, tag, attrs):
        d = _Dom(tag.lower(), {k.lower(): (v or "") for k, v in attrs},
                 self.stack[-1])
        self.stack[-1].kids.append(d)
        if tag.lower() not in _VOID_TAGS:
            self.stack.append(d)

    def handle_startendtag(self, tag, attrs):
        d = _Dom(tag.lower(), {k.lower(): (v or "") for k, v in attrs},
                 self.stack[-1])
        self.stack[-1].kids.append(d)

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                return

    def handle_data(self, data):
        if data and data.strip():
            self.stack[-1].kids.append(data)


_TAG_SCAN = re.compile(r"""(?s)<(/?)([a-zA-Z][\w-]*)((?:[^<>"']|"[^"]*"|'[^']*')*)>""")


def _parse_dom_regex(html: str) -> _Dom:
    """没有 html.parser 时的退路：按标签扫一遍，搭一棵够用的树。

    只在打包漏掉标准库这种极端情况下走到这儿，精度比 HTMLParser 差一点，
    但抓选择器够用了 —— 总比整个面板打不开强。
    """
    root = _Dom("#root", {})
    stack = [root]
    pos = 0
    for m in _TAG_SCAN.finditer(str(html or "")):
        if m.start() > pos:
            txt = html[pos:m.start()]
            if txt.strip():
                stack[-1].kids.append(txt)
        pos = m.end()
        closing, tag, raw = m.group(1), m.group(2).lower(), m.group(3) or ""
        if closing:
            for i in range(len(stack) - 1, 0, -1):
                if stack[i].tag == tag:
                    del stack[i:]
                    break
            continue
        attrs = {}
        for am in re.finditer(r"""([\w:-]+)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s>]+)))?""",
                              raw):
            attrs[am.group(1).lower()] = (am.group(2) or am.group(3)
                                          or am.group(4) or "")
        d = _Dom(tag, attrs, stack[-1])
        stack[-1].kids.append(d)
        if tag not in _VOID_TAGS and not raw.rstrip().endswith("/"):
            stack.append(d)
    return root


def _parse_dom(html: str) -> _Dom:
    if _HtmlParser is None:
        return _parse_dom_regex(html)
    b = _DomBuilder()
    try:
        b.feed(str(html or ""))
        b.close()
    except Exception:                              # noqa: BLE001
        pass
    return b.root


def _node_text(node) -> str:
    """节点的可见文字（跳过 script/style）。"""
    if isinstance(node, str):
        return node
    if node.tag in ("script", "style", "noscript", "template"):
        return ""
    parts = []
    for k in node.kids:
        parts.append(_node_text(k))
    return " ".join(p for p in parts if p)


def _compound_match(node, comp: str) -> bool:
    if not isinstance(node, _Dom) or node.tag in ("#root",):
        return False
    s = comp.strip()
    if not s:
        return False
    # tag
    m = re.match(r"^(\*|[a-zA-Z][\w-]*)", s)
    if m and m.group(1) != "*":
        if node.tag != m.group(1).lower():
            return False
    rest = s[m.end():] if m else s
    # .class 与 #id 与 [attr]
    for tok in re.findall(r"[.#][\w-]+|\[[^\]]*\]", rest):
        if tok.startswith("."):
            cls = tok[1:]
            have = (node.attrs.get("class") or "").split()
            if cls not in have:
                return False
        elif tok.startswith("#"):
            if (node.attrs.get("id") or "") != tok[1:]:
                return False
        else:
            body = tok[1:-1].strip()
            if "=" in body:
                k, v = body.split("=", 1)
                v = v.strip().strip("\"'")
                if (node.attrs.get(k.strip().lower()) or "") != v:
                    return False
            else:
                if body.lower() not in node.attrs:
                    return False
    return True


def _select_one_pass(root: _Dom, steps: list) -> list:
    """按 [(comp, 组合符)] 逐级筛，返回命中节点。"""
    cur = [root]
    for comp, comb in steps:
        nxt = []
        for n in cur:
            cands = []
            if comb == ">":
                cands = [k for k in n.kids if isinstance(k, _Dom)]
            else:
                stack = [k for k in n.kids if isinstance(k, _Dom)]
                while stack:
                    c = stack.pop()
                    cands.append(c)
                    stack.extend([k for k in c.kids if isinstance(k, _Dom)])
            nxt.extend([c for c in cands if _compound_match(c, comp)])
        cur = nxt
        if not cur:
            break
    return cur


def _select_nodes(root: _Dom, selector: str) -> list:
    out, seen = [], set()
    for part in re.split(r"[,，]", selector or ""):
        part = part.strip()
        if not part:
            continue
        toks = re.findall(r"[>]|[^\s>]+", part)
        steps, comb = [], " "
        for t in toks:
            if t == ">":
                comb = ">"
                continue
            steps.append((t, comb))
            comb = " "
        if not steps:
            continue
        for n in _select_one_pass(root, steps):
            if id(n) not in seen:
                seen.add(id(n))
                out.append(n)
    return out


def _first_tag(node, tag: str):
    """在节点下面（含自己）找第一个指定标签的元素。"""
    if isinstance(node, str):
        return None
    if node.tag == tag:
        return node
    for k in node.kids:
        if not isinstance(k, str) and k.tag == tag:
            return k
    for k in node.kids:
        if not isinstance(k, str):
            r = _first_tag(k, tag)
            if r is not None:
                return r
    return None


# 「取什么」用中文给人看，值给代码用
_WHAT_LABELS = (("标题＋链接", "card"), ("只要文字", "text"),
                ("只要链接", "href"), ("只要图片", "src"),
                ("某个属性", "attr"))


def _extract_by_rule(html: str, base: str,
                     selector: str = "", what: str = "text",
                     attr: str = "", pattern: str = "", limit: int = 50) -> list:
    """通用抽取：selector 选元素，what 决定取什么。

    what: card=标题＋链接（元素里有图片时顺带当链接兜底）
          text=文字  href=链接  src=图片/资源地址  attr=attr 里的属性名
    pattern 可选：给了就只保留匹配上的（带分组时取分组），留空表示不过滤。
    """
    sel = (selector or "").strip()
    if not sel:
        return []
    root = _parse_dom(html)
    nodes = _select_nodes(root, sel)
    rx = None
    if (pattern or "").strip():
        try:
            rx = re.compile(pattern.strip())
        except re.error:
            rx = None
    out, seen = [], set()
    for n in nodes:
        if what == "card":
            t = re.sub(r"\s+", " ", _node_text(n)).strip()
            if rx:
                m = rx.search(t)
                if not m:
                    continue
                t = (m.group(1) if m.groups() else m.group(0)).strip()
            a = _first_tag(n, "a")
            link = (a.attrs.get("href") or "").strip() if a is not None else ""
            if not link or link.startswith(("javascript:", "#")):
                link = ""
            else:
                link = urllib.parse.urljoin(base, link)
            img = _first_tag(n, "img")
            pic = ""
            if img is not None:
                pic = (img.attrs.get("src") or img.attrs.get("data-src")
                       or img.attrs.get("data-original") or "").strip()
                if pic.startswith("data:"):
                    pic = ""
                elif pic:
                    pic = urllib.parse.urljoin(base, pic)
            v = t or link or pic
            if not v or len(v) < 2 or v in seen:
                continue
            seen.add(v)
            out.append((v[:120], link or pic or base))
            if len(out) >= limit:
                break
            continue
        if what == "text":
            v = re.sub(r"\s+", " ", _node_text(n)).strip()
        elif what == "href":
            v = (n.attrs.get("href") or "").strip()
            if v and not v.startswith(("javascript:", "#")):
                v = urllib.parse.urljoin(base, v)
        elif what == "src":
            v = (n.attrs.get("src") or n.attrs.get("data-src")
                 or n.attrs.get("data-original") or "").strip()
            if v and not v.startswith("data:"):
                v = urllib.parse.urljoin(base, v)
            elif v.startswith("data:"):
                v = ""
        elif what == "attr":
            v = (n.attrs.get((attr or "").strip().lower()) or "").strip()
        else:
            v = ""
        v = (v or "").strip()
        if not v:
            continue
        if rx:
            m = rx.search(v)
            if not m:
                continue
            v = (m.group(1) if m.groups() else m.group(0)).strip()
            if not v:
                continue
        if len(v) < 2 or v in seen:
            continue
        seen.add(v)
        if what in ("href", "src"):
            name = urllib.parse.unquote(v.rsplit("/", 1)[-1])
            if len(name) < 8:                      # 查询型地址，末段没意义
                name = urllib.parse.unquote(v)[-70:]
            out.append((name[:120] or v, v))
        else:
            out.append((v[:120], base))
        if len(out) >= limit:
            break
    return out


_PICK_JS = r"""
(function(){
  window.__vstart_pick = null;
  if (window.__vstart_pick_on) { return 'ok'; }
  window.__vstart_pick_on = 1;
  function cls(n){
    return (n.className || '').toString().trim().split(/\s+/)
      .filter(function(c){ return /^[A-Za-z][\w-]*$/.test(c); });
  }
  function simple(n){
    var s = n.tagName.toLowerCase(), c = cls(n);
    return c.length ? (s + '.' + c.join('.')) : s;
  }
  function best(el){
    if (el.id && /^[A-Za-z][\w-]*$/.test(el.id)) return '#' + el.id;
    var tag = el.tagName.toLowerCase(), cs = cls(el);
    var base = tag + (cs.length ? '.' + cs[0] : '');
    // 先用最近的带 id 的祖先拼一个 #id 选择器：一眼看得懂，也不会把别的区块一起抓进来
    var q = el.parentElement, hop = 0;
    while (q && q.nodeType === 1 && hop < 4){
      if (q.id && /^[A-Za-z][\w-]*$/.test(q.id)){
        var cc = '#' + q.id + ' ' + base;
        try {
          var cnt = document.querySelectorAll(cc).length;
          if (cnt >= 2 && cnt <= 80) return cc;
        } catch (e) {}
      }
      q = q.parentElement; hop++;
    }
    var tries = [base];
    if (cs.length > 1) tries.push(tag + '.' + cs[0] + '.' + cs[1]);
    var p = el.parentElement, d = 0, up = [];
    while (p && p.nodeType === 1 && d < 2){
      up.unshift(simple(p));
      tries.push(up.join(' ') + ' ' + base);
      p = p.parentElement; d++;
    }
    for (var i = 0; i < tries.length; i++){
      try {
        if (document.querySelectorAll(tries[i]).length >= 2) return tries[i];
      } catch (e) {}
    }
    return tries[tries.length - 1];
  }
  document.addEventListener('click', function(e){
    e.preventDefault(); e.stopPropagation();
    var el = e.target;
    if (!el || el.nodeType !== 1) return;
    window.__vstart_pick = {
      sel: best(el), tag: el.tagName.toLowerCase(),
      src: el.currentSrc || el.src || '', href: el.href || '',
      text: (el.innerText || '').slice(0, 60)
    };
  }, true);
  return 'ok';
})()
"""


# ---------- 纯 JS 页面：借本机浏览器渲染完再取 DOM ----------
# 这类站（Vue/React SPA、Cloudflare Pages 之类）HTML 里只有脚本壳，直接
# HTTP 抓只能拿到空壳。这里借本机 Edge/Chrome 跑一遍 JS，再通过 DevTools
# 协议把渲染后的 DOM 取回来；顺带支持「让用户在真浏览器里输密码/点开内容，
# 抓的时候从那个窗口取」——纯标准库实现，不额外打包任何浏览器内核。
_BROWSER_CANDS = (
    r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
    r"%LOCALAPPDATA%\Google\Chrome\Application\chrome.exe",
)


def _browser_exe() -> str:
    """找本机的 Edge / Chrome，优先 Edge（Win10/11 必有）。"""
    for one in _BROWSER_CANDS:
        p = os.path.expandvars(one)
        if os.path.exists(p):
            return p
    return ""


def _free_port() -> int:
    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]
    finally:
        s.close()


class _WSC:
    """最小 WebSocket 客户端：只为 DevTools 协议服务，别拿去干别的。"""

    def __init__(self, url: str, timeout: float = 12.0):
        rest = url[5:] if url.startswith("ws://") else url
        hostport, path = rest.split("/", 1)
        path = "/" + path
        host, port = hostport.rsplit(":", 1)
        self.s = socket.create_connection((host, int(port)), timeout)
        self.s.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        req = ("GET %s HTTP/1.1\r\nHost: %s\r\nUpgrade: websocket\r\n"
               "Connection: Upgrade\r\nSec-WebSocket-Key: %s\r\n"
               "Sec-WebSocket-Version: 13\r\n\r\n") % (path, hostport, key)
        self.s.sendall(req.encode())
        buf = b""
        while b"\r\n\r\n" not in buf:
            chunk = self.s.recv(4096)
            if not chunk:
                raise IOError("浏览器调试口握手失败")
            buf += chunk
        head, self.rest = buf.split(b"\r\n\r\n", 1)
        if b" 101 " not in head.split(b"\r\n")[0]:
            raise IOError("浏览器调试口握手被拒")

    def send(self, obj) -> None:
        data = json.dumps(obj).encode()
        mask = os.urandom(4)
        n = len(data)
        hdr = bytearray([0x81])
        if n < 126:
            hdr.append(0x80 | n)
        elif n < 65536:
            hdr.append(0x80 | 126)
            hdr += struct.pack(">H", n)
        else:
            hdr.append(0x80 | 127)
            hdr += struct.pack(">Q", n)
        hdr += mask
        self.s.sendall(bytes(hdr) + bytes(b ^ mask[i % 4] for i, b in enumerate(data)))

    def _read(self, n: int) -> bytes:
        while len(self.rest) < n:
            chunk = self.s.recv(1 << 16)
            if not chunk:
                raise IOError("浏览器连接断开")
            self.rest += chunk
        out, self.rest = self.rest[:n], self.rest[n:]
        return out

    def recv(self) -> str:
        while True:
            b1, b2 = self._read(2)
            op = b1 & 0x0F
            ln = b2 & 0x7F
            if ln == 126:
                ln = struct.unpack(">H", self._read(2))[0]
            elif ln == 127:
                ln = struct.unpack(">Q", self._read(8))[0]
            payload = self._read(ln) if ln else b""
            if op == 0x8:
                raise IOError("浏览器关闭了调试连接")
            if op == 0x9:
                continue
            if op in (0x0, 0x1, 0x2):
                if b1 & 0x80:
                    return payload.decode("utf-8", "replace")
                parts = [payload]
                while True:
                    h1, h2 = self._read(2)
                    n2 = h2 & 0x7F
                    if n2 == 126:
                        n2 = struct.unpack(">H", self._read(2))[0]
                    elif n2 == 127:
                        n2 = struct.unpack(">Q", self._read(8))[0]
                    parts.append(self._read(n2) if n2 else b"")
                    if h1 & 0x80:
                        return b"".join(parts).decode("utf-8", "replace")

    def close(self) -> None:
        try:
            self.s.close()
        except Exception:                          # noqa: BLE001
            pass


def _cdp_call(ws, mid: int, method: str, params=None, session=None, timeout=25):
    msg = {"id": mid, "method": method, "params": params or {}}
    if session:
        msg["sessionId"] = session
    ws.send(msg)
    t0 = time.time()
    while time.time() - t0 < timeout:
        data = json.loads(ws.recv())
        if data.get("id") == mid:
            return data
    raise TimeoutError("浏览器没响应：%s" % method)


def _cdp_dom(ctx, wait: float = 1.2, settle: float = 8.0) -> str:
    """从一个已经连上的浏览器上下文里取当前页面的渲染后 HTML。

    纯前端站点的 readyState 早就 complete 了，内容是之后异步拉回来再渲染的。
    所以不能只等固定 1 秒 —— 再盯一会儿正文长度，连续两次不再变化才算渲染完，
    否则就会抓到「只有标题没有列表」的半成品。
    """
    if not ctx:
        raise RuntimeError("没有可用的浏览器窗口")
    ws, sid = ctx.get("ws"), ctx.get("sid")
    mid = int(time.time() * 1000) % 100000
    for i in range(50):
        r = _cdp_call(ws, mid + i, "Runtime.evaluate",
                      {"expression": "document.readyState", "returnByValue": True}, sid)
        if ((r.get("result") or {}).get("result") or {}).get("value") == "complete":
            break
        time.sleep(0.2)
    time.sleep(wait)                              # 给前端拉数据的功夫
    html, last, t0 = "", -1, time.time()
    while True:
        r = _cdp_call(ws, mid + 70, "Runtime.evaluate",
                      {"expression": "[document.documentElement.outerHTML,"
                                     "(document.body ? document.body.innerText.length : 0)]",
                       "returnByValue": True}, sid)
        val = ((r.get("result") or {}).get("result") or {}).get("value") or ["", 0]
        html = val[0] or ""
        n = int(val[1] or 0)
        if n >= 200 and n == last:
            break
        if time.time() - t0 >= settle:
            break
        last = n
        time.sleep(0.5)
    if not html:
        raise RuntimeError("页面取回来是空的")
    return html


def _kill_browser_profile(ud: str, only_headless: bool = False) -> None:
    """干掉命令行里带着这个配置目录的浏览器进程。

    只认 profile 目录，绝不碰用户自己开的浏览器。之所以要这个：Edge/Chrome
    是多进程的，只 kill 父进程经常留下渲染进程，它们继续攥着 profile 锁，
    下一次启动就会失败或者连到一个僵尸实例上。
    """
    if os.name != "nt":
        return
    cond = "$_.CommandLine -like '*%s*'" % ud.replace("'", "''")
    if only_headless:
        cond += " -and $_.CommandLine -like '*--headless*'"
    script = ("Get-CimInstance Win32_Process -Filter \"Name='msedge.exe' or Name='chrome.exe'\" | "
              "Where-Object { %s } | "
              "ForEach-Object { Stop-Process -Id $_.ProcessId -Force "
              "-ErrorAction SilentlyContinue }" % cond)
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", script],
                       capture_output=True, timeout=25, creationflags=0x08000000)
        time.sleep(0.8)
    except Exception:                              # noqa: BLE001
        pass


def _spawn_browser(args: list, port: int, timeout: float = 20.0):
    """启动浏览器并等它的调试口可用，返回 (进程, 版本信息)。"""
    flags = 0x08000000 if os.name == "nt" else 0
    proc = subprocess.Popen(args, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, creationflags=flags)
    info = None
    t0 = time.time()
    while time.time() - t0 < timeout:
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/version" % port, timeout=1) as r:
                info = json.loads(r.read().decode("utf-8", "replace"))
            break
        except Exception:                          # noqa: BLE001
            if proc.poll() is not None:
                return proc, None                  # 起来就退了
            time.sleep(0.25)
    return proc, info


def _screen_work_area():
    """主屏可用区域（不含任务栏）。"""
    try:
        u = ctypes.windll.user32
        r = ctypes.wintypes.RECT()
        if u.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            return r.left, r.top, r.right, r.bottom
    except Exception:                              # noqa: BLE001
        pass
    return 0, 0, 1920, 1080


def _browser_pids_by_profile(ud: str) -> set:
    """同一个配置目录的浏览器会起一堆进程，窗口不一定挂在主进程上 —— 全收进来。"""
    out = set()
    try:
        import psutil
    except Exception:                              # noqa: BLE001
        return out
    key = ud.replace("/", "\\").lower()
    for p in psutil.process_iter(["pid", "name", "cmdline"]):
        try:
            n = (p.info.get("name") or "").lower()
            if n not in ("msedge.exe", "chrome.exe"):
                continue
            cmd = " ".join(p.info.get("cmdline") or "").replace("/", "\\").lower()
            if key in cmd:
                out.add(p.info["pid"])
        except Exception:                          # noqa: BLE001
            continue
    return out


class _BRECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


_ENUMPROC = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)


def _browser_windows(pids) -> list:
    """这批 pid 下 Edge/Chrome 的顶层窗口句柄。"""
    u = ctypes.windll.user32
    if isinstance(pids, int):
        pids = {pids}
    out = []
    u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p,
                                           ctypes.POINTER(ctypes.c_ulong)]
    u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int]

    def cb(hwnd, lparam):
        p = ctypes.c_ulong()
        try:
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(p))
        except Exception:                          # noqa: BLE001
            return True
        if p.value not in pids:
            return True
        buf = ctypes.create_unicode_buffer(160)
        try:
            u.GetClassNameW(hwnd, buf, 160)
        except Exception:                          # noqa: BLE001
            return True
        if buf.value.startswith("Chrome_WidgetWin"):
            out.append(hwnd)
        return True
    try:
        u.EnumWindows(_ENUMPROC(cb), None)
    except Exception:                              # noqa: BLE001
        pass
    return out


def _put_window_inside(hwnd, minimize: bool = False) -> bool:
    """把窗口挪回屏幕内；minimize=True 顺手最小化。返回是否动过。"""
    u = ctypes.windll.user32
    u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p,
                               ctypes.c_int, ctypes.c_int, ctypes.c_int,
                               ctypes.c_int, ctypes.c_uint]
    u.GetWindowRect.argtypes = [ctypes.c_void_p, ctypes.POINTER(_BRECT)]
    u.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    r = _BRECT()
    try:
        u.GetWindowRect(hwnd, ctypes.byref(r))
    except Exception:                              # noqa: BLE001
        return False
    w = max(400, r.right - r.left)
    h = max(300, r.bottom - r.top)
    l, t, rr, bb = _screen_work_area()
    off = (r.right <= l + 40 or r.bottom <= t + 40
           or r.left >= rr - 60 or r.top >= bb - 60 or r.left < l - 60)
    if off:
        try:
            u.SetWindowPos(hwnd, None, l + 80, t + 60, min(w, rr - l - 160),
                           min(h, bb - t - 120), 0x0014)   # NOZORDER|NOACTIVATE
        except Exception:                          # noqa: BLE001
            pass
    if minimize:
        try:
            u.ShowWindow(hwnd, 6)                  # SW_MINIMIZE
        except Exception:                          # noqa: BLE001
            pass
    return off


def _fix_browser_windows(ud: str, minimize: bool = False,
                         tries: int = 20) -> None:
    """浏览器自己记住上次窗口位置：上一次在屏幕外，这次还原照样在屏幕外。
    起来之后把它的窗口拉回屏幕内（不弹到前台），用户从任务栏点开就不会飞走。"""
    for i in range(tries):
        pids = _browser_pids_by_profile(ud)
        wins = _browser_windows(pids) if pids else []
        if wins:
            for h in wins:
                _put_window_inside(h, minimize=minimize)
            return
        time.sleep(0.15 if i < 8 else 0.4)


def _sweep_offscreen_browsers() -> None:
    """启动时把以前留在屏幕外的抓取浏览器窗口收回来（残留进程不再隐身）。"""
    try:
        ud = str(CONFIG_DIR / "browser_ui")
        pids = _browser_pids_by_profile(ud)
        if not pids:
            return
        for h in _browser_windows(pids):
            _put_window_inside(h)
    except Exception:                              # noqa: BLE001
        pass


def _browser_open(url: str = "", proxy: str = "", visible: bool = True,
                  timeout: float = 60.0):
    """起一个带调试口的浏览器。

    visible=False 时是后台无头（自动渲染抓取用）；
    visible=True 时是真窗口，用户可以在里面输密码、点开内容，之后再取 DOM。
    两种模式共用同一个配置目录，所以在窗口里输过一次密码/登录过，
    之后后台自动抓取也是登录态 —— 不然「输完密码还是抓不到」。
    """
    exe = _browser_exe()
    if not exe:
        raise RuntimeError("没找到 Edge/Chrome，装一个再试")
    port = _free_port()
    ud = str(CONFIG_DIR / "browser_ui")
    try:
        os.makedirs(ud, exist_ok=True)
    except OSError:
        pass
    args = [exe]
    # 后台模式也不用 --headless：Edge 的无头进程根本不在给定的配置目录里建 profile
    # （目录都能不存在），等于每次都是全新会话，用户在窗口里输过的密码永远用不上。
    # 改成开一个挪到屏幕外的真窗口，登录态才真的能复用。
    if visible:
        args += ["--window-size=1200,820"]
    else:
        # 以前这里是 --window-position=-3200,-3200（把窗口挪到屏幕外），结果浏览器
        # 会记住这个位置，用户从任务栏点它时「还原」，窗口就飞出去、点不回来。
        # 现在开在屏幕内，起来之后再最小化，一样不打扰人。
        args += ["--window-size=1280,900", "--window-position=40,40"]
    args += ["--disable-gpu", "--no-first-run", "--no-default-browser-check",
             "--disable-extensions", "--mute-audio",
             "--remote-debugging-port=%d" % port,
             "--user-data-dir=" + ud]
    if proxy:
        args.append("--proxy-server=" + proxy)
    args.append("about:blank")
    proc, info = _spawn_browser(args, port)
    if not info:
        # 十有八九是上次留下的进程还占着这个配置目录：先清无头的，再清全部。
        # 但如果用户自己的「助手窗口」正开着，绝不能替他把窗口干掉。
        ui_mark = os.path.join(ud, ".vstart_ui")
        if not visible and os.path.exists(ui_mark):
            try:
                proc.kill()
            except Exception:                      # noqa: BLE001
                pass
            raise RuntimeError("助手窗口正开着（和后台抓取抢同一个浏览器配置），"
                               "先用那个窗口抓，或者先把它关掉")
        try:
            proc.kill()
        except Exception:                          # noqa: BLE001
            pass
        _kill_browser_profile(ud, only_headless=True)
        port = _free_port()
        args = [a for a in args if not a.startswith("--remote-debugging-port=")]
        args.insert(-1, "--remote-debugging-port=%d" % port)
        proc, info = _spawn_browser(args, port, 15)
        if not info:
            _kill_browser_profile(ud)
            port = _free_port()
            args = [a for a in args if not a.startswith("--remote-debugging-port=")]
            args.insert(-1, "--remote-debugging-port=%d" % port)
            proc, info = _spawn_browser(args, port, 15)
        if not info:
            try:
                proc.kill()
            except Exception:                      # noqa: BLE001
                pass
            raise RuntimeError("浏览器起不来（配置目录被占用或被安全软件拦了）")
    # 浏览器会记住上次的窗口位置，上一次在屏幕外就永远在屏幕外 —— 拉回屏幕内。
    # 后台抓取用的窗口顺手最小化，别挡着人；助手窗口保持原样子等用户操作。
    try:
        _fix_browser_windows(ud, minimize=not visible)
    except Exception:                              # noqa: BLE001
        pass
    ws = _WSC(info["webSocketDebuggerUrl"])
    # 注意：这里不能自己 Target.createTarget 再单独导航 —— 那样浏览器里会有
    # 两个标签页，用户在前台那个输密码、程序读的却是后台那个空壳，表现就是
    # 「密码输了还是抓不到」。改成直接接管启动时就有的那个标签页。
    pages = []
    for _ in range(40):
        try:
            with urllib.request.urlopen(
                    "http://127.0.0.1:%d/json/list" % port, timeout=2) as r:
                pages = [t for t in json.loads(r.read().decode("utf-8", "replace"))
                         if t.get("type") == "page"]
        except Exception:                          # noqa: BLE001
            pages = []
        if pages:
            break
        time.sleep(0.2)
    if not pages:
        try:
            proc.kill()
        except Exception:                          # noqa: BLE001
            pass
        raise RuntimeError("浏览器没开出页面")
    page = pages[0]
    tab_ws = _WSC(page["webSocketDebuggerUrl"])
    try:
        ws.close()
    except Exception:                              # noqa: BLE001
        pass
    ctx = {"proc": proc, "ws": tab_ws, "sid": None, "tid": page.get("id") or "",
           "port": port, "url": url, "visible": visible}
    if visible:
        # 留个记号，让后台抓取知道「人在用这个配置」，别把窗口抢掉
        try:
            with open(os.path.join(ud, ".vstart_ui"), "w", encoding="utf-8") as f:
                f.write(str(port))
        except OSError:
            pass
    _cdp_call(tab_ws, 3, "Page.enable", timeout=10)
    if url:
        _cdp_call(tab_ws, 4, "Page.navigate", {"url": url}, timeout=15)
    return ctx


def _browser_close(ctx) -> None:
    if not ctx:
        return
    if ctx.get("visible"):
        try:
            mp = os.path.join(str(CONFIG_DIR / "browser_ui"), ".vstart_ui")
            if os.path.exists(mp):
                os.remove(mp)
        except OSError:
            pass
    # 先让它自己关：Cookie / localStorage 得有机会落盘，下次打开才不会又回到密码墙
    try:
        _cdp_call(ctx["ws"], 99, "Page.close", {}, ctx.get("sid"), timeout=3)
        time.sleep(1.0)
    except Exception:                              # noqa: BLE001
        pass
    try:
        ctx["ws"].close()
    except Exception:                              # noqa: BLE001
        pass
    proc = ctx.get("proc")
    if proc is not None and proc.poll() is not None:
        return                                     # 已经自己退了，不用强杀
    # 只 kill 父进程会留下一串渲染子进程继续攥着配置目录，所以整棵树一起收
    pid = getattr(proc, "pid", 0)
    if os.name == "nt" and pid:
        try:
            subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                           capture_output=True, timeout=15,
                           creationflags=0x08000000)
        except Exception:                          # noqa: BLE001
            pass
    try:
        proc.kill()
    except Exception:                              # noqa: BLE001
        pass


# 抓取浏览器的 profile 里，只有这些是纯缓存，删了会自动重建。
# 反过来 Cookies / Login Data / Local Storage / Network / Sessions / Local State
# 一个都不能碰 —— 那不是缓存，是登录态。
_CACHE_SUBDIRS = (
    ("Default", "Cache"),
    ("Default", "Code Cache"),
    ("Default", "GPUCache"),
    ("Default", "DawnGraphiteCache"),
    ("Default", "DawnWebGPUCache"),
    ("Default", "Service Worker"),
    ("Default", "Shared Dictionary"),
    ("ShaderCache",),
    ("GrShaderCache",),
    ("GPUCache",),
    ("BrowserMetrics",),
    ("WidevineCdm",),
    ("Edge Shopping",),
    ("component_crx_cache",),
    ("extensions_crx_cache",),
)


def _dir_size(p: Path) -> int:
    total = 0
    try:
        for f in p.rglob("*"):
            try:
                if f.is_file():
                    total += f.stat().st_size
            except OSError:
                continue
    except OSError:
        pass
    return total


def browser_cache_size() -> int:
    """抓取缓存当前占多少字节（只算可删的那些）。"""
    ud = CONFIG_DIR / "browser_ui"
    return sum(_dir_size(ud.joinpath(*parts)) for parts in _CACHE_SUBDIRS
               if ud.joinpath(*parts).exists())


def clean_browser_cache(close_first: bool = True):
    """清抓取浏览器的缓存，返回 (释放字节, 没删掉的文件名列表)。

    先把该 profile 的浏览器整棵进程树收掉，否则文件被占用、删一半留一半。
    登录态、保存的密码、Local Storage 都保留，清完再抓仍然是登录着的。
    """
    ud = CONFIG_DIR / "browser_ui"
    if not ud.exists():
        return 0, []
    if close_first:
        pids = _browser_pids_by_profile(str(ud))
        for pid in pids:
            try:
                subprocess.run(["taskkill", "/PID", str(pid), "/T", "/F"],
                               capture_output=True, timeout=15,
                               creationflags=0x08000000)
            except Exception:                      # noqa: BLE001
                pass
        if pids:
            time.sleep(1.2)                        # 等句柄释放
    freed = 0
    failed: list[str] = []
    for parts in _CACHE_SUBDIRS:
        p = ud.joinpath(*parts)
        if not p.exists():
            continue
        sz = _dir_size(p)
        try:
            shutil.rmtree(str(p))
            freed += sz
        except Exception:                          # noqa: BLE001
            # 有文件被占着就逐个删，能删多少算多少
            for f in sorted(p.rglob("*"), key=lambda x: len(x.parts), reverse=True):
                try:
                    if f.is_file():
                        f.unlink()                 # 体积已按目录统计过，不再重复累加
                    elif f.is_dir():
                        f.rmdir()
                except OSError:
                    failed.append(f.name)
    return freed, failed


def _cdp_href(ctx) -> str:
    """取当前页面的真实地址（短链跳转之后的就是这个）。"""
    if not ctx:
        return ""
    try:
        r = _cdp_call(ctx["ws"], 71, "Runtime.evaluate",
                      {"expression": "location.href", "returnByValue": True},
                      ctx["sid"], timeout=6)
        return ((r.get("result") or {}).get("result") or {}).get("value") or ""
    except Exception:                              # noqa: BLE001
        return ""


def _looks_locked(html: str) -> str:
    """看一眼渲染结果是不是「密码墙 / 登录墙 / 人机验证」这类，返回提示语。"""
    low = (html or "")[:60000].lower()
    for words, tip in (
            ("请输入访问密码", "这个站要访问密码"),
            ("访问受限", "这个站要访问密码"),
            ("请输入密码", "这个站要访问密码"),
            ("enter password", "这个站要访问密码"),
            ("havanaone", "淘宝要先登录"),
            ("扫码登录", "这个站要先登录（要扫码）"),
            ("请先登录", "这个站要先登录"),
            ("sign in to continue", "这个站要先登录"),
            ("just a moment", "撞上 Cloudflare 人机验证了"),
            ("checking your browser", "撞上 Cloudflare 人机验证了"),
            ("enable javascript and cookies", "站点要求开 JavaScript 和 Cookie")):
        if words in low:
            return tip
    return ""


_RENDER_LOCK = threading.Lock()
_RENDER_CTX = {"ctx": None, "proxy": "", "t": 0.0}
_RENDER_KEEP = 90.0          # 浏览器实例留这么久的余温，连续抓几条不用每次重开


def _render_release() -> None:
    """把后台那个浏览器实例收掉（退出、切换站点时调）。"""
    with _RENDER_LOCK:
        ctx = _RENDER_CTX.get("ctx")
        _RENDER_CTX["ctx"] = None
        if ctx:
            _browser_close(ctx)


def _render_page(url: str, proxy: str = "", wait: float = 2.0):
    """后台渲染：返回 (渲染后的 HTML, 落地地址)。

    整个软件同时只允许一个抓取占着这个配置目录（否则两个浏览器进程抢 profile
    会互相踢，登录态也会被冲掉），所以这里加锁；实例留 90 秒复用，省掉每次
    十来秒的冷启动。
    """
    with _RENDER_LOCK:
        last = None
        for attempt in (0, 1):
            ctx = _RENDER_CTX.get("ctx")
            if ctx is not None and (_RENDER_CTX.get("proxy") or "") != (proxy or ""):
                _browser_close(ctx)
                ctx = _RENDER_CTX["ctx"] = None
            if ctx is not None and time.time() - _RENDER_CTX["t"] > _RENDER_KEEP:
                _browser_close(ctx)
                ctx = _RENDER_CTX["ctx"] = None
            try:
                if ctx is None:
                    ctx = _browser_open("", proxy=proxy, visible=False)
                    _RENDER_CTX["ctx"] = ctx
                    _RENDER_CTX["proxy"] = proxy or ""
                _cdp_call(ctx["ws"], 40, "Page.navigate", {"url": url},
                          ctx.get("sid"), timeout=20)
                html = _cdp_dom(ctx, wait)
                land = _cdp_href(ctx) or url
                _RENDER_CTX["t"] = time.time()
                return html, land
            except Exception as e:                 # noqa: BLE001
                last = e
                _browser_close(ctx)
                _RENDER_CTX["ctx"] = None
                if attempt:
                    break
        raise last if last else RuntimeError("渲染失败")


def _render_html(url: str, proxy: str = "", wait: float = 2.0) -> str:
    """后台渲染一个页面，返回渲染后的 HTML（纯 JS 站点的兜底手段）。"""
    html, _land = _render_page(url, proxy, wait)
    return html


def _render_reaper() -> None:
    """盯着那个留余温的浏览器实例，闲置超过 90 秒就收掉，别白占内存。"""
    while True:
        time.sleep(20)
        try:
            ctx = _RENDER_CTX.get("ctx")
            if ctx and not _RENDER_LOCK.locked() and \
                    time.time() - _RENDER_CTX.get("t", 0) > _RENDER_KEEP:
                _render_release()
        except Exception:                          # noqa: BLE001
            pass


try:
    import atexit
    atexit.register(_render_release)
    threading.Thread(target=_render_reaper, daemon=True,
                     name="vstart-render-reaper").start()
except Exception:                                  # noqa: BLE001
    pass


def _scrape_news(url: str, num: int = 20) -> list:
    """手动添加网址：把页面上的链接标题当新闻列表抓出来。

    不做站点适配，只按「链接文字够长、像标题」筛。
    纯 JS 渲染的站点抓不到，会明确报错而不是给一张空列表。
    """
    items = _links_from_html(_fetch_html(url), url)
    if not items:
        raise RuntimeError("这个网址没抓到标题")
    return items[:num]


# ---------- 正文分段：一张卡片一个小标题的页面（推荐站、资料页）----------
_BLOCK_END = re.compile(
    r"(?is)</(p|li|div|h1|h2|h3|h4|h5|h6|tr|dd|dt|section|article|blockquote|td)>")
_NOISE_LINE = ("回到顶部", "Skip to content", "成为赞助商", "赞助商广告",
               "详细信息", "测试报告", "价格详情", "目录", "页内导航")
# 属性里带 > 的标签（Vue 的 :class="a > b" 之类）会把标签剥不干净，
# 残下来的这些碎片直接当噪声丢掉，别让它跑进条目摘要里
_NOISE_FRAG = ("class=", "style=", "href=", "<div", "<span", "<a ", "<!--", "-->",
               "To pick up a draggable item", "press the space bar")


def _looks_css(x: str) -> bool:
    """判断一行是不是从标签属性里漏出来的 CSS 类名碎片。

    Tailwind 那类写法（bg-[var(--bg-color)]/90）里带方括号，标签正则剥不干净
    就会漏成正文；整行全是小写字母数字连字符没空格的，也当它是类名。
    """
    if any(c in x for c in "[]{}"):
        return True
    return bool(re.fullmatch(r"[A-Za-z0-9:\-_/.%&!]+", x))


_ATTR_TAG = re.compile(r"""(?s)<[a-zA-Z/!](?:[^<>"']|"[^"]*"|'[^']*')*>""")


def _plain(frag: str) -> str:
    """剥标签、反转义、压空白，顺带去掉 VitePress 标题后面那个零宽字符。

    剥标签不能只写 <[^>]+>：属性值里本身可能带 >（Vue 的 :class="a > b"），
    那样会把标签剥一半，Tailwind 的类名就漏成正文了。这里让引号里的内容
    整体跳过。
    """
    import html as _html
    t = str(frag or "")
    # 先反转义：有些页面把标签的 > 写成 &gt;，不先解开就永远剥不干净
    t = _html.unescape(t)
    t = _ATTR_TAG.sub(" ", t)
    t = re.sub(r"(?s)<[^>]*>", " ", t)
    t = _html.unescape(t)
    return re.sub(r"\s+", " ", t).replace("\u200b", "").strip()


def _text_lines(frag: str) -> list:
    """把一段 HTML 切成一行行正文。

    顺序很关键：必须先把整段的标签剥干净，再按换行切。反过来的话，
    那些 class 写成多行的标签（Tailwind 常见）会被行边界切碎，每行都变成
    「p-4 md:p-6」这种没有尖括号的裸类名，直接混进正文里。
    """
    import html as _html
    s = re.sub(r"(?is)<(script|style|svg|noscript)[^>]*>.*?</\1>", " ", str(frag or ""))
    s = re.sub(r"(?is)<br\s*/?>", "\n", s)
    s = _BLOCK_END.sub("\n", s)
    s = _ATTR_TAG.sub(" ", s)
    s = re.sub(r"(?s)<[^>]*>", " ", s)
    s = _html.unescape(s).replace("\u200b", "")
    out, seen = [], set()
    for raw in s.split("\n"):
        t = re.sub(r"\s+", " ", raw).strip()
        if len(t) < 2 or t in seen:
            continue
        seen.add(t)
        out.append(t)
    return out


def _sections_from_html(html_text: str, base: str) -> list:
    """把页面按小标题切成条目，返回 [(标题 — 摘要, 该段的锚点地址)]。

    适合「一堆卡片、每张卡片一个 h2」的页面：标题当条目标题，标题下面
    前两行正文（节点/协议/优惠码之类）当摘要，点一条直接跳到那一屏。
    纯列表页还是走 _links_from_html，这里抓不出东西就返回空。
    """
    s = re.sub(r"(?is)<(script|style|nav|header|footer|aside|svg|noscript)"
               r"[^>]*>.*?</\1>", " ", str(html_text or ""))
    heads = list(re.finditer(r"(?is)<h([234])\b([^>]*)>(.*?)</h\1>", s))
    out, seen = [], set()
    for i, m in enumerate(heads):
        title = _plain(m.group(3))
        if len(title) < 2 or title in seen:
            continue
        seen.add(title)
        end = heads[i + 1].start() if i + 1 < len(heads) else min(len(s), m.end() + 4000)
        lines = [x for x in _text_lines(s[m.end():end])
                 if x != title
                 and not any(k in x for k in _NOISE_LINE)
                 and not any(k in x for k in _NOISE_FRAG)
                 and x[:1] not in ("<", ">", ".")
                 and not _looks_css(x)]
        if not lines:
            continue
        url = str(base or "").split("#")[0]
        hm = re.search(r'(?i)\bid\s*=\s*"([^"]+)"', m.group(2) or "")
        if hm:
            url += "#" + hm.group(1)
        brief = " · ".join(lines[:2])
        if len(brief) > 76:
            brief = brief[:76] + "…"
        out.append((title + " — " + brief, url))
    return out


def _extract_page(html_text: str, base: str, mode: str = "auto",
                  rule: dict | None = None) -> list:
    """mode: link=只抓链接标题，section=只抓正文分段，price=抓价格，
    custom=按选择器抓（文本/链接/图片/属性），auto=链接优先、抓不到再分段。"""
    rule = rule or {}
    if mode == "custom":
        return _extract_by_rule(
            html_text, base,
            rule.get("selector") or "", rule.get("what") or "text",
            rule.get("attr") or "", rule.get("pattern") or "",
            int(rule.get("num") or 50) if str(rule.get("num") or "50").isdigit() else 50)
    if mode == "price":
        return _prices_from_html(html_text, base)
    if mode == "section":
        return _sections_from_html(html_text, base)
    links = _links_from_html(html_text, base)
    if mode == "link" or links:
        return links
    return _sections_from_html(html_text, base)


_PRICE_RE = re.compile(r"[¥￥]\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)")


def _prices_from_html(html_text: str, base: str) -> list:
    """把页面上的价格挑出来：主要认「¥xx.x / ￥xx」。

    商品页（淘宝、京东这类）价格都是前端渲染出来的，还常被标签拆成
    「¥」和「27.9」两截，所以先整段剥成纯文本再找，不能只看源码里的字符。
    一个价格都没找到时，再退回看 JSON 里的 price 字段。
    """
    txt = str(html_text or "")
    for a, b in (("&yen;", "¥"), ("&#165;", "¥"), ("&#xa5;", "¥"),
                 ("&#65509;", "¥"), ("￥", "¥")):
        txt = txt.replace(a, b)
    plain = _plain(txt)
    out, seen = [], set()
    for m in _PRICE_RE.finditer(plain):
        raw = m.group(1).replace(",", "").rstrip(".")
        try:
            val = float(raw)
        except ValueError:
            continue
        if val <= 0 or val > 999999:
            continue
        tag = "¥%s" % (("%d" % int(val)) if abs(val - int(val)) < 1e-9
                       else ("%.2f" % val).rstrip("0").rstrip("."))
        if tag in seen:
            continue
        seen.add(tag)
        out.append((tag, base))
        if len(out) >= 20:
            return out
    if out:
        return out
    for m in re.finditer(r'"price(?:Text|Str|Range)?"\s*:\s*"?'
                         r'([0-9]{1,7}(?:\.[0-9]{1,2})?)', txt):
        tag = "¥" + m.group(1).rstrip("0").rstrip(".")
        if tag not in seen and tag != "¥":
            seen.add(tag)
            out.append((tag, base))
    return out[:20]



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


class NewsSourceDialog(_SafeToplevel):
    """新闻源选择：勾选内置栏目，也可以加自己的 RSS 地址。"""

    def __init__(self, master, current):
        super().__init__(master)
        self.title("选择新闻源")
        float_dialog(self, master)
        self.resizable(False, False)
        self.result = None
        self.picked = [dict(s) for s in current]
        self.vars: dict = {}
        # 自定义 RSS：带 url 且非内置；「网页抓取」另有一套输入框，别混进来
        self.custom: list = [dict(s) for s in current
                             if s.get("url") and not s.get("builtin")
                             and s.get("kind") != "scrape"]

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
        # 已有的关键词源回填，否则每次点「确定」都会被当成新列表丢掉
        self.keyword = tk.StringVar(
            value=" ".join(str(s.get("keyword") or "")
                           for s in self.picked
                           if s.get("kind") == "keyword" and s.get("keyword")))
        # 网页抓取源同样要回填，不然确定一次就丢一次
        self.sites = tk.StringVar(
            value=" ".join(str(s.get("url") or "")
                           for s in self.picked
                           if s.get("kind") == "scrape" and s.get("url")))
        # 「关键词」本身有下面那行输入框，不再摆一个点了也没用的复选框
        shown = [s for s in NEWS_SOURCES if s.get("kind") != "keyword"]
        for i, s in enumerate(shown):
            v = tk.BooleanVar(value=(s["name"] in names))
            self.vars[s.get("lid") or s.get("kind") or s["name"]] = v
            tk.Checkbutton(body, text=s["name"], variable=v,
                           font=("Microsoft YaHei", 9)).grid(
                row=1 + i // 3, column=i % 3, sticky="w", padx=(0, 14))

        rows = 1 + (len(shown) + 2) // 3
        reg = tk.Frame(body)
        reg.grid(row=rows, column=0, columnspan=3, sticky="w", pady=(6, 0))
        tk.Label(reg, text="地方新闻地区", font=("Microsoft YaHei", 9)).pack(side="left")
        om = tk.OptionMenu(reg, self.region, *LOCAL_REGIONS)
        om.configure(font=("Microsoft YaHei", 9), width=8, relief="groove")
        om.pack(side="left", padx=6)
        tk.Label(reg, text="（按省份筛，省会城市也一起带上）", fg="#777777",
                 font=("Microsoft YaHei", 8)).pack(side="left")

        kwf = tk.Frame(body)
        kwf.grid(row=rows + 1, column=0, columnspan=3, sticky="w", pady=(5, 0))
        tk.Label(kwf, text="关键词新闻", font=("Microsoft YaHei", 9)).pack(side="left")
        tk.Entry(kwf, textvariable=self.keyword, width=30).pack(side="left", padx=6)
        tk.Label(kwf, text="（空格或逗号隔开，每个词单独一栏）", fg="#777777",
                 font=("Microsoft YaHei", 8)).pack(side="left")

        stf = tk.Frame(body)
        stf.grid(row=rows + 2, column=0, columnspan=3, sticky="w", pady=(5, 0))
        tk.Label(stf, text="手动添加网址", font=("Microsoft YaHei", 9)).pack(side="left")
        tk.Entry(stf, textvariable=self.sites, width=52).pack(side="left", padx=6)
        tk.Label(stf, text="填新闻列表页网址，空格隔开多个；自动抓页面上的标题",
                 fg="#777777", font=("Microsoft YaHei", 8)).pack(side="left")

        row = rows + 3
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
            if s.get("kind") == "keyword":
                continue                          # 关键词单独展开成多个源
            key = s.get("lid") or s.get("kind") or s["name"]
            if self.vars.get(key) and self.vars[key].get():
                item = dict(s)
                if item.get("kind") == "local":
                    item["region"] = (self.region.get() or "北京").strip()
                out.append(item)
        kws = [k for k in re.split(r"[\s,，、]+", self.keyword.get().strip()) if k]
        for k in kws:
            out.append({"name": "关键词·%s" % k, "kind": "keyword", "keyword": k})
        seen_url = set()
        for u in re.split(r"[\s,，、]+", self.sites.get().strip()):
            u = u.strip()
            if not u:
                continue
            if not u.lower().startswith(("http://", "https://")):
                u = "https://" + u
            host = urllib.parse.urlparse(u).netloc or u
            if host in seen_url:
                continue
            seen_url.add(host)
            out.append({"name": "网页·%s" % host, "kind": "scrape", "url": u})
        out.extend(self.custom)
        if not out:
            messagebox.showinfo(APP_NAME, "至少选一个新闻源。", parent=self)
            return
        self.result = out
        self.destroy()


class QuoteDialog(_SafeToplevel):
    """添加股票 / 指数 / 基金 / 期货 / 外汇：填代码或名称，试取一次数据，能取到就加进自选。"""

    KIND_HINT = {
        "股票": "股票：600519、01810.HK、AAPL、可转债 113050，也可直接输名称搜索",
        "指数": "指数：上证 sh000001、深证 sz399001、沪深300 sh000300，或输名称搜索",
        "基金": "基金：6 位代码（005827），或输基金名称搜索",
        "期货": "期货：点搜索列出常用主力合约，也可直接输 nf_AU0 / hf_GC",
        "外汇": "外汇：点搜索列出常用货币对，也可直接输 fx_susdcny",
    }
    KIND_TYPES = ("股票", "指数", "基金", "期货", "外汇")

    def __init__(self, master, current):
        super().__init__(master)
        self.title("添加股票 / 基金 / 期货 / 外汇")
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
        f.grid(row=1, column=0, columnspan=3, sticky="w", pady=6)
        for text in self.KIND_TYPES:
            tk.Radiobutton(f, text=text, value=text, variable=self.kind,
                           command=self._kind_changed).pack(side="left", padx=(0, 8))
        self.hint = tk.Label(body, text=self.KIND_HINT["股票"], fg="#666666",
                             font=("Microsoft YaHei", 8))
        self.hint.grid(row=2, column=0, columnspan=3, sticky="w")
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

    def _kind_changed(self):
        self.hint.configure(text=self.KIND_HINT.get(self.kind.get(), ""))
        self.candbox.delete(0, "end")
        self.cands = []
        self.tip.configure(text="", fg="#b03030")

    def _itself_code(self, raw: str) -> str:
        """把输入框里的一串东西按当前品种转成自选里存的那一条。"""
        kind = self.kind.get()
        raw = raw.strip()
        if kind == "基金":
            code = raw.lower().replace("f:", "").replace("f_", "").strip()
            return ("f:" + code) if re.fullmatch(r"\d{6}", code) else ""
        if kind == "期货":
            low = raw.lower()
            if low.startswith(("nf_", "hf_")):
                return low[:3] + raw[3:].strip().upper()   # nf_AU0：合约要大写
            return ""
        if kind == "外汇":
            return raw.lower() if raw.lower().startswith("fx_") else ""
        return norm_symbol(raw) if re.fullmatch(r"[0-9a-zA-Z._]+", raw) else ""

    def _add(self):
        raw = self.e_code.get().strip()
        if not raw:
            return
        key = self._itself_code(raw)
        if not key:
            self._search()
            return
        if self._commit(key):
            self.e_code.delete(0, "end")
            self.e_code.focus_set()

    def _run_async(self, work, done, busy_text="正在查询…"):
        """把联网查询丢到工作线程，主线程只负责轮询和画界面。

        以前 _quote_row / search_funds / suggest_symbols 直接在 Tk 主线程里跑，
        断网时一条请求要等 socket 超时（实测 8s / 6s），整个对话框连着面板
        一起冻住，看着就像程序卡死了。
        """
        if getattr(self, "_busy", False):
            return
        self._busy = True
        try:
            self.tip.configure(text=busy_text, fg="#555555")
        except Exception:                          # noqa: BLE001
            pass
        q = queue.Queue()

        def run():
            try:
                q.put((work(), None))
            except Exception as exc:               # noqa: BLE001
                q.put((None, exc))

        threading.Thread(target=run, daemon=True).start()
        deadline = time.time() + 15

        def poll():
            try:
                res, err = q.get_nowait()
            except queue.Empty:
                if time.time() > deadline:
                    self._busy = False
                    try:
                        self.tip.configure(text="查询超时（网络不通？），稍后再试", fg="#b03030")
                    except Exception:              # noqa: BLE001
                        pass
                    return
                try:
                    self.after(80, poll)
                except Exception:                  # noqa: BLE001
                    self._busy = False
                return
            self._busy = False
            try:
                done(res, err)
            except Exception:                      # noqa: BLE001
                pass

        try:
            self.after(80, poll)
        except Exception:                          # noqa: BLE001
            self._busy = False

    def _search(self):
        """按名称/拼音/代码搜，结果列在下面，双击加入自选。"""
        kind = self.kind.get()
        kw = self.e_code.get().strip()
        if kind in ("期货", "外汇") and not kw:
            kw = ""
        elif not kw:
            return
        # 期货 / 外汇是本地常量表，不用联网，直接算
        if kind in ("期货", "外汇"):
            src = FUTURES_ITEMS if kind == "期货" else FX_ITEMS
            res = [(n, s) for n, s in src
                   if not kw or kw in n or kw.lower() in s.lower()]
            self._show_candidates(res)
            return
        if kind == "基金":
            work = lambda: search_funds(kw)
        else:
            work = lambda: suggest_symbols(kw)
        self._run_async(work, lambda res, err: self._search_done(kind, res, err),
                        "正在搜索…")

    def _search_done(self, kind, res, err):
        if err is not None:
            self.tip.configure(text="搜索失败：%s" % str(err)[:40], fg="#b03030")
            return
        res = res or []
        if kind == "指数":
            idx = [r for r in res if re.match(r"^(sh000|sz399|bj899)", r[1])]
            res = idx or res
        self._show_candidates(res)

    def _show_candidates(self, res):
        self.cands = res
        self.candbox.delete(0, "end")
        for name, sym in res:
            self.candbox.insert("end", "%s    %s" % (name, sym))
        if res:
            self.tip.configure(text="搜到 %d 个，双击下面一行加入" % len(res), fg="#555555")
        else:
            self.tip.configure(text="没搜到，试试完整代码（如 600519 / 005827 / nf_AU0）",
                               fg="#b03030")

    def _add_candidate(self, event=None):
        sel = self.candbox.curselection()
        if not sel:
            return
        i = sel[0]
        if 0 <= i < len(self.cands):
            self._commit(self.cands[i][1])

    def _commit(self, key: str) -> bool:
        """校验并加入自选（联网校验在后台线程，成功返回 True 仅表示已发起）。"""
        if key in self.codes:
            self.tip.configure(text="已经在自选里了：%s" % key, fg="#555555")
            return False
        self._run_async(lambda: _quote_row(key),
                        lambda row, err: self._commit_done(key, row, err),
                        "正在检查…")
        return True

    def _commit_done(self, key, row, err):
        if err is not None or row is None:
            self.tip.configure(text="没取到数据：%s" % str(err)[:40], fg="#b03030")
            return
        if key in self.codes:
            self.tip.configure(text="已经在自选里了：%s" % row[0], fg="#555555")
            return
        self.codes.append(key)
        self._refresh()
        self.tip.configure(text="已添加 %s（%s）" % (row[0], key), fg="#1a7f37")
        try:
            self.e_code.delete(0, "end")
            self.e_code.focus_set()
        except Exception:                          # noqa: BLE001
            pass

    def _cancel(self):
        self.result = self.codes
        self.destroy()


class MarketDialog(_SafeToplevel):
    """商品栏显示哪些品种（含汇率兑换）。"""

    def __init__(self, master, current, province="jilin", fx=None):
        super().__init__(master)
        self.title("选择品种")
        float_dialog(self, master)
        self.resizable(False, False)
        self.result = None
        self.province = province or "jilin"
        self.vars = {}
        self.fx_extra = []
        cur_fx = [str(x).lower() for x in (fx or [])]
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

        # ---- 汇率兑换 ----
        tk.Label(body, text="汇率兑换（勾选要显示的货币对）",
                 font=("Microsoft YaHei", 9, "bold"), anchor="w").pack(
            anchor="w", pady=(10, 2))
        grid = tk.Frame(body)
        grid.pack(anchor="w")
        self.fx_vars = {}
        for i, (name, sym) in enumerate(FX_ITEMS):
            v = tk.BooleanVar(value=(sym in cur_fx))
            self.fx_vars[sym] = v
            tk.Checkbutton(grid, text=name, variable=v,
                           font=("Microsoft YaHei", 9)).grid(
                row=i // 2, column=i % 2, sticky="w", padx=(0, 12))
        for sym in cur_fx:                        # 配置里已有的自定义币对
            if sym and sym not in self.fx_vars:
                self.fx_extra.append(sym)
        arow = tk.Frame(body)
        arow.pack(anchor="w", pady=(6, 0))
        tk.Label(arow, text="自定义：", font=("Microsoft YaHei", 9)).pack(side="left")
        self.e_fx = tk.Entry(arow, width=14, font=("Microsoft YaHei", 9))
        self.e_fx.pack(side="left", padx=4)
        tk.Button(arow, text="添加", width=5, font=("Microsoft YaHei", 8),
                  command=self._add_fx).pack(side="left")
        self.fx_tip = tk.Label(body, text="例：美元-人民币、欧元-人民币、USDCNY（新浪只提供对人民币的即期汇率）",
                               fg="#666666", font=("Microsoft YaHei", 8))
        self.fx_tip.pack(anchor="w", pady=(2, 0))

        bottom = tk.Frame(self, pady=8)
        bottom.pack(fill="x")
        tk.Button(bottom, text="确定", width=9, command=self._ok).pack(side="right", padx=6)
        tk.Button(bottom, text="取消", width=9,
                  command=self.destroy).pack(side="right")
        self.geometry("+%d+%d" % (master.winfo_rootx() + 40, master.winfo_rooty() + 70))

    def _add_fx(self):
        sym = fx_code_from_text(self.e_fx.get())
        if not sym:
            self.fx_tip.configure(text="没认出来，写成「美元-人民币」或 fx_susdcny",
                                  fg="#b03030")
            return
        label = _fx_label(sym) or sym
        if sym in self.fx_vars:
            self.fx_vars[sym].set(True)
        elif sym not in self.fx_extra:
            self.fx_extra.append(sym)
        else:
            self.fx_tip.configure(text="%s 已经在列表里了" % label, fg="#555555")
            return
        self.e_fx.delete(0, "end")
        self.fx_tip.configure(text="已加入 %s" % label, fg="#1a7f37")

    def _selected_fx(self) -> list:
        out = [s for s, v in self.fx_vars.items() if v.get()]
        for s in self.fx_extra:
            if s not in out:
                out.append(s)
        return out

    def _ok(self):
        out = [k for k, v in self.vars.items() if v.get()]
        fx = self._selected_fx()
        if not out and not fx:
            messagebox.showinfo(APP_NAME, "至少选一个品种或一组汇率。", parent=self)
            return
        self.result = out
        self.result_fx = fx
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
            if kind == "scrape":                  # 爬普通网页，别当 RSS 解
                return _scrape_news(str(s.get("url") or ""))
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
            if kind == "keyword":
                return _keyword_news(str(s.get("keyword") or ""))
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
                     "http://127.0.0.1:1080", "socks5://127.0.0.1:1080",
                     "http://127.0.0.1:7890", "socks5://127.0.0.1:7890",
                     "http://127.0.0.1:7891", "socks5://127.0.0.1:7897",
                     "http://127.0.0.1:1087", "http://127.0.0.1:1081",
                     "socks5://127.0.0.1:10810", "http://127.0.0.1:10811",
                     "http://127.0.0.1:2080", "http://127.0.0.1:2081",
                     "http://127.0.0.1:8889", "http://127.0.0.1:8118",
                     "http://127.0.0.1:20171", "http://127.0.0.1:6152"]
_AUTO_PROXY_HIT = {}
# 直连失败过的站点（慢站/被墙站），本次运行里直接走代理，别再白等 6 秒
_DIRECT_BAD = set()


def _system_proxy() -> str:
    """读 Windows 的「系统代理」设置。

    v2rayN / Clash 勾了「系统代理」就会写进注册表，换端口时这里跟着变，
    所以它比自己猜端口靠谱：用户把 10808 改成 10810 也照样认得。
    """
    try:
        import winreg
        key = winreg.OpenKey(
            winreg.HKEY_CURRENT_USER,
            r"Software\Microsoft\Windows\CurrentVersion\Internet Settings")
        try:
            on, _t = winreg.QueryValueEx(key, "ProxyEnable")
            srv, _t = winreg.QueryValueEx(key, "ProxyServer")
        finally:
            winreg.CloseKey(key)
        if not int(on or 0) or not srv:
            return ""
        s = str(srv).strip()
        if "=" in s:                      # http=127.0.0.1:10809;https=...
            pick = ""
            for part in s.split(";"):
                if part.lower().startswith("http="):
                    pick = part.split("=", 1)[1]
                    break
            s = pick or s.split(";")[0].split("=", 1)[-1]
        s = s.strip()
        if not s:
            return ""
        if "://" not in s:
            s = "http://" + s
        return s
    except Exception:                     # noqa: BLE001
        return ""


def _guess_proxy(url: str, timeout: float = 8.0) -> str:
    """直连不通时，自动在本机找一个能用的代理（端口开就算，别在这里浪费 GET）。"""
    host = urllib.parse.urlparse(url).netloc
    hit = _AUTO_PROXY_HIT.get(host) or ""
    if hit:
        # 代理可能已经关了/换端口了，缓存也要复核一下
        try:
            p = urllib.parse.urlparse(hit)
            if _port_open(p.hostname or "", p.port or 80):
                return hit
        except Exception:                  # noqa: BLE001
            pass
        _AUTO_PROXY_HIT.pop(host, None)
    # 先看系统代理：换端口也认
    sys_px = _system_proxy()
    if sys_px:
        try:
            p = urllib.parse.urlparse(sys_px)
            if p.hostname and _port_open(p.hostname, p.port or 80):
                _AUTO_PROXY_HIT[host] = sys_px
                return sys_px
        except Exception:                  # noqa: BLE001
            pass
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
        """先用上次结果把窗口画出来（秒开），再一个个源补上。

        每次刷新都会起一条「后台线程 + _poll_stream 轮询链」，结束时还会
        定时 1 小时再调一次 reload。原来没有重入保护：用户连点两下刷新，
        就有两条链同时活着，每条到点又各起一条 —— 定时器和线程越滚越多。
        这里用序号 token 保证同一时间只有最新那条链在跑。
        """
        self._reload_seq = int(getattr(self, "_reload_seq", 0)) + 1
        seq = self._reload_seq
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
        threading.Thread(target=self._stream_work, args=(seq,),
                         daemon=True).start()
        self.after(150, lambda: self._poll_stream(seq))

    def _stream_work(self, seq: int) -> None:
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
                    q.put((seq, "part", self._compose(srcs, got),
                           (len(got), len(srcs))))
            except Exception:                      # 超时的源不再等，先把已有的画出来
                for fu, i in futs.items():
                    if i not in got:
                        dead.append("%s(超时)" % srcs[i].get("name"))
            q.put((seq, "done", self._compose(srcs, got), dead))
        finally:
            ex.shutdown(wait=False, cancel_futures=True)

    def _poll_stream(self, seq: int) -> None:
        if seq != getattr(self, "_reload_seq", 0):
            return                     # 已经不是最新那条链了，直接收摊
        last = None
        while True:
            try:
                item = self._q.get_nowait()
            except queue.Empty:
                break
            if item and item[0] == seq:
                last = item[1:]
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
        self.after(150, lambda: self._poll_stream(seq))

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


class MovieSourceDialog(_SafeToplevel):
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
        name = (parts[1] or parts[0]).strip()
        if cur <= 0:                            # 未开盘 / 停牌，同 A 股处理
            return (name, "%.2f  0.00%%" % prev, (216, 223, 234, 255),
                    "https://stock.finance.sina.com.cn/hkstock/quotes/%s.html"
                    % symbol[2:], (233, 237, 244, 238))
        pct = (cur - prev) / prev * 100.0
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
    try:
        cur = float(parts[3] or 0)
        prev = float(parts[2] or 0)
    except Exception:                          # noqa: BLE001
        raise RuntimeError("没有行情")
    if prev <= 0:
        raise RuntimeError("没有昨收价")
    if cur <= 0:
        # 开盘前 / 停牌：新浪把现价给 0，按昨收显示、涨跌算 0（以前会算成 -100%）
        return (parts[0], "%.2f  0.00%%" % prev, (216, 223, 234, 255),
                "https://finance.sina.com.cn/realstock/company/%s/nc.shtml" % symbol,
                (233, 237, 244, 238))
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


def _parse_fund_body(code: str, body: str) -> tuple:
    """基金净值。新浪格式：名称,单位净值,累计净值,前一日净值,日期,规模(亿)。"""
    parts = (body or "").split(",")
    if len(parts) < 4 or not parts[0]:
        raise RuntimeError("代码无效")
    try:
        cur = float(parts[1])
        prev = float(parts[3])
    except Exception:                          # noqa: BLE001
        raise RuntimeError("没有净值")
    pct = ((cur - prev) / prev * 100.0) if prev > 0 else 0.0
    return (parts[0], "%.4f  %+.2f%%" % (cur, pct), _pct_color(pct),
            "https://fund.eastmoney.com/%s.html" % code,
            (233, 237, 244, 238))


def _fund_row(code: str) -> tuple:
    """取一只基金净值（单只查询，对话框试取用）。"""
    raw = _http_get("https://hq.sinajs.cn/list=f_" + code,
                    {"Referer": "https://finance.sina.com.cn"}, timeout=5)
    text = raw.decode("gbk", "ignore")
    if '"' not in text:
        raise RuntimeError("代码无效")
    body = text.split("=", 1)[1].strip().strip(";").strip('"')
    return _parse_fund_body(code, body)


# ---------- 自选栏支持的其它品种：期货 / 外汇 ----------
FUTURES_ITEMS = [
    ("沪金主力", "nf_AU0"), ("沪银主力", "nf_AG0"), ("沪铜主力", "nf_CU0"),
    ("螺纹钢主力", "nf_RB0"), ("铁矿石主力", "nf_I0"), ("上海原油主力", "nf_SC0"),
    ("豆粕主力", "nf_M0"), ("棕榈油主力", "nf_P0"), ("玻璃主力", "nf_FG0"),
    ("纽约黄金", "hf_GC"), ("纽约原油", "hf_CL"), ("布伦特原油", "hf_OIL"),
    ("伦铜", "hf_CAD"), ("比特币期货", "hf_BTC"),
]
FX_ITEMS = [
    ("美元/人民币", "fx_susdcny"), ("离岸人民币", "fx_susdcnh"),
    ("欧元/人民币", "fx_seurcny"), ("日元/人民币", "fx_sjpycny"),
    ("英镑/人民币", "fx_sgbpcny"), ("港元/人民币", "fx_shkdcny"),
    ("澳元/人民币", "fx_saudcny"), ("加元/人民币", "fx_scadcny"),
]
_FX_LABEL_MAP = {sym: name for name, sym in FX_ITEMS}
_CURRENCY_CODE = {
    "美元": "usd", "美金": "usd", "欧元": "eur", "日元": "jpy", "日圆": "jpy",
    "英镑": "gbp", "港元": "hkd", "港币": "hkd", "澳元": "aud",
    "加元": "cad", "加拿大元": "cad", "人民币": "cny", "元": "cny",
}
_CURRENCY_CN = {"usd": "美元", "eur": "欧元", "jpy": "日元", "gbp": "英镑",
                "hkd": "港元", "aud": "澳元", "cad": "加元", "cny": "人民币"}


def _fx_label(sym: str) -> str:
    """fx_susdcny → 「美元/人民币」；认不出来返回空串。"""
    s = (sym or "").strip().lower()
    if not s:
        return ""
    if s in _FX_LABEL_MAP:
        return _FX_LABEL_MAP[s]
    if s.startswith("fx_s") and s.endswith("cny") and len(s) > 8:
        base = s[4:-3]
        if base == "usd" and "usdcnh" in s:
            return "离岸人民币"
        return "%s/人民币" % _CURRENCY_CN.get(base, base.upper())
    return ""


def fx_code_from_text(text: str) -> str:
    """「美元-人民币」「USD/CNY」「fx_susdcny」都认，统一成新浪代码。"""
    t = (text or "").strip().lower().replace(" ", "")
    if not t:
        return ""
    if t.startswith("fx_"):
        return t
    for ch in ("→", "/", "—", "－", "对", "兑"):
        t = t.replace(ch, "-")
    if "-" in t:
        a, b = t.split("-", 1)
        ca = _CURRENCY_CODE.get(a) or (a if len(a) == 3 and a.isalpha() else "")
        cb = _CURRENCY_CODE.get(b) or (b if len(b) == 3 and b.isalpha() else "")
        if not ca or not cb:
            return ""
        if cb == "cny":
            return "fx_s%s%s" % (ca, cb)
        if ca == "cny":                        # 人民币-美元 → 仍然按美元/人民币查
            return "fx_s%s%s" % (cb, ca)
        return ""
    if len(t) == 6 and t.isalpha():            # usdcny
        return "fx_s" + t
    return ""


def _parse_nf_body(symbol: str, body: str) -> tuple:
    """国内期货：名称,时间,开,高,低,…,买,卖,最新,结算,昨结算,…"""
    p = (body or "").split(",")
    if len(p) < 11 or not p[0]:
        raise RuntimeError("代码无效")
    try:
        last = float(p[8] or 0)
        prev = float(p[10] or 0)
    except Exception:                          # noqa: BLE001
        raise RuntimeError("没有行情")
    if last <= 0:                              # 未开盘：用开盘价顶上
        try:
            last = float(p[2] or 0)
        except Exception:                      # noqa: BLE001
            last = 0.0
    if last <= 0 or prev <= 0:
        raise RuntimeError("没有行情")
    pct = (last - prev) / prev * 100.0
    return (p[0], "%.2f  %+.2f%%" % (last, pct), _pct_color(pct),
            "https://finance.sina.com.cn/futures/quotes/%s.shtml" % symbol[3:].upper(),
            (233, 237, 244, 238))


def _parse_hf_body(symbol: str, body: str) -> tuple:
    """外盘期货：最新,?,买,卖,高,低,时间,昨结算,开盘,…"""
    p = (body or "").split(",")
    if len(p) < 8:
        raise RuntimeError("代码无效")
    try:
        last = float(p[0] or 0)
        prev = float(p[7] or 0)
    except Exception:                          # noqa: BLE001
        raise RuntimeError("没有行情")
    if last <= 0 or prev <= 0:
        raise RuntimeError("没有行情")
    name = p[13] if len(p) > 13 and p[13].strip() else symbol[3:].upper()
    pct = (last - prev) / prev * 100.0
    return (name, "%.2f  %+.2f%%" % (last, pct), _pct_color(pct),
            "https://finance.sina.com.cn/futures/quotes/%s.shtml" % symbol[3:].upper(),
            (233, 237, 244, 238))


def _parse_fx_body(symbol: str, body: str) -> tuple:
    """外汇：时间,买价,卖价,昨收,…,最低,最高,今开,最新价,名称,…"""
    p = (body or "").split(",")
    if len(p) < 9:
        raise RuntimeError("代码无效")
    try:
        last = float(p[8] or 0)
        prev = float(p[3] or 0)
    except Exception:                          # noqa: BLE001
        raise RuntimeError("没有行情")
    if last <= 0 or prev <= 0:
        raise RuntimeError("没有行情")
    name = p[9] if len(p) > 9 and p[9].strip() else symbol[3:].upper()
    pct = (last - prev) / prev * 100.0
    fmt = "%.6f  %+.2f%%" if last < 1 else "%.4f  %+.2f%%"
    return (name, fmt % (last, pct), _pct_color(pct),
            "https://finance.sina.com.cn/money/forex/hq/%s.shtml" % symbol[3:].upper(),
            (233, 237, 244, 238))


def _query_symbol(key: str) -> str:
    """自选里的一条（股票/指数/债券/基金/期货/外汇）转成新浪查询代码。"""
    s = (key or "").strip()
    low = s.lower()
    if low.startswith("f:"):
        return "f_" + s[2:].strip()
    if low.startswith("f_"):
        return "f_" + s[2:].strip()
    if low.startswith("nf_"):
        # 国内期货合约必须大写（nf_AU0），小写新浪认不出来
        return "nf_" + s[3:].strip().upper()
    if low.startswith("hf_"):
        return "hf_" + s[3:].strip().upper()
    if low.startswith("fx_"):
        return "fx_" + s[3:].strip().lower()
    return norm_symbol(s)


def _parse_any(symbol: str, body: str) -> tuple:
    """按新浪代码前缀挑解析器。"""
    low = symbol.lower()
    if low.startswith("f_"):
        return _parse_fund_body(symbol[2:], body)
    if low.startswith("nf_"):
        return _parse_nf_body(symbol, body)
    if low.startswith("hf_"):
        return _parse_hf_body(symbol, body)
    if low.startswith("fx_"):
        return _parse_fx_body(symbol, body)
    return _parse_quote(symbol, body)


def _quote_row(key: str) -> tuple:
    """取一条自选（任意品种），返回行数据；取不到就抛错。"""
    sym = _query_symbol(key)
    if not sym:
        raise RuntimeError("代码无效")
    raw = _http_get("https://hq.sinajs.cn/list=" + sym,
                    {"Referer": "https://finance.sina.com.cn"}, timeout=8)
    text = raw.decode("gbk", "ignore")
    if '"' not in text:
        raise RuntimeError("代码无效")
    body = text.split("=", 1)[1].strip().strip(";").strip('"')
    if not body.strip(","):
        raise RuntimeError("代码无效")
    return _parse_any(sym, body)


def search_funds(kw: str, limit: int = 12) -> list:
    """按名称/代码搜基金（天天基金公开搜索接口），返回 [(名称, 'f:代码'), …]。"""
    import json as _json
    from urllib.parse import quote
    kw = (kw or "").strip()
    if not kw:
        return []
    url = ("https://searchapi.eastmoney.com/api/suggest/get?input=" + quote(kw) +
           "&type=14&token=D43BF722C8E33BDC906FB84D85E326E8&count=20")
    data = _json.loads(_http_get(url, timeout=6).decode("utf-8", "ignore"))
    rows = ((data.get("QuotationCodeTable") or {}).get("Data") or [])
    out, seen = [], set()
    for it in rows:
        code = (it.get("Code") or "").strip()
        name = (it.get("Name") or "").strip()
        if not code or not name or code in seen:
            continue
        if (it.get("Classify") or "") not in ("Fund", "OTCFUND"):
            continue
        seen.add(code)
        out.append((name, "f:" + code))
        if len(out) >= limit:
            break
    return out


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
        """一次批量取：新浪同一接口支持股票/指数/债券/基金/期货/外汇。"""
        keys = [_query_symbol(s) for s in (self.spec.get("symbols") or STOCK_DEFAULT)]
        keys = [k for k in keys if k]
        if not keys:
            raise RuntimeError("自选是空的，右键 → 添加股票/基金")
        bodies = {}
        CHUNK = 40
        for i in range(0, len(keys), CHUNK):
            part = keys[i:i + CHUNK]
            raw = _http_get("https://hq.sinajs.cn/list=" + ",".join(part),
                            {"Referer": "https://finance.sina.com.cn"}, timeout=8)
            text = raw.decode("gbk", "ignore")
            for line in text.replace("\n", "").split(";"):
                line = line.strip()
                if "hq_str_" not in line or '"' not in line:
                    continue
                head, body = line.split("=", 1)
                symbol = head.split("hq_str_")[-1].strip()
                body = body.strip().strip(";").strip('"')
                if body:
                    bodies[symbol.lower()] = body
        rows = []
        for sym in keys:
            body = bodies.get(sym.lower())
            if body is None:
                continue
            try:
                rows.append(_parse_any(sym, body))
            except Exception:                 # noqa: BLE001
                continue
        if not rows:
            raise RuntimeError("没有取到行情，检查代码或网络")
        return rows

    def status_prefix(self) -> str:
        return "%d 项 · 每 30 秒刷新" % len(self.rows)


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
        # 汇率兑换（自选币对）
        for sym in (self.spec.get("fx") or []):
            sym = str(sym).strip()
            if not sym:
                continue
            try:
                row = _quote_row(sym)
            except Exception:                     # noqa: BLE001
                continue
            label = _fx_label(sym) or row[0]
            rows.append((label, row[1], row[2], row[3], row[4]))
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
#
# 采集的不只是文本：复制的图片存成 PNG（config\clipboard_img），复制的文件
# 记路径列表，三种都能在窗口里原样回写回剪贴板。
_CLIP_MAX = 60
_CLIP_MAX_CHARS = 4000
_CLIP_MAX_IMAGE = 24 * 1024 * 1024          # 单张图片上限
_CLIP_MAX_FILES = 50
_CLIP_MAX_EDGE = 4096                       # 超大图先缩到这个长边
_CLIP_POLL = 0.5                            # 只看剪贴板序号，很便宜
_CLIP_BUSY_RETRY = 0.12                     # 序号变了但剪贴板还被写方占着
_clip_lock = threading.Lock()


def _clip_store_path() -> Path:
    return CONFIG_DIR / "clipboard.json"


def _clip_img_dir() -> Path:
    d = CONFIG_DIR / "clipboard_img"
    try:
        d.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return d


def _clip_ignore_path() -> Path:
    """窗口回写剪贴板后写一行 key，后台采集看到就跳过一次，
    免得刚写回去的内容马上又被当成「新复制的」跳到列表最前面。"""
    return CONFIG_DIR / "clipboard_ignore.txt"


def _clip_read() -> list:
    """读历史，元素统一成 dict。

    老版本存的是纯字符串列表，这里顺手升级，别让用户丢掉已有历史。
    """
    try:
        data = json.loads(_clip_store_path().read_text(encoding="utf-8"))
    except Exception:                              # noqa: BLE001
        return []
    if not isinstance(data, list):
        return []
    out = []
    for x in data:
        if isinstance(x, str):
            if x.strip():
                out.append({"kind": "text", "text": x})
        elif isinstance(x, dict):
            kind = str(x.get("kind") or "text")
            if kind == "text" and not str(x.get("text") or "").strip():
                continue
            if kind == "image" and not x.get("file"):
                continue
            if kind == "files" and not x.get("paths"):
                continue
            out.append(x)
    return out[:_CLIP_MAX]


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


def _clip_key(item: dict) -> str:
    """判断「是不是同一条」用的键。"""
    kind = str(item.get("kind") or "text")
    if kind == "image":
        return "img:" + str(item.get("hash") or item.get("file") or "")
    if kind == "files":
        return "files:" + "\n".join(str(p) for p in (item.get("paths") or []))
    return "text:" + str(item.get("text") or "")


def _clip_drop_asset(item: dict) -> None:
    """条目被挤出去时，把它的图片文件一起删掉，别越攒越多。"""
    if str(item.get("kind")) != "image":
        return
    name = str(item.get("file") or "")
    if not name:
        return
    try:
        (_clip_img_dir() / name).unlink()
    except OSError:
        pass


def _clip_image_item(img) -> dict:
    """把 PIL 图片存成 PNG，返回历史条目；太大/存不下就返回空 dict。"""
    import io as _io
    try:
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if "A" in img.mode else "RGB")
        if max(img.size) > _CLIP_MAX_EDGE:
            img = img.copy()
            img.thumbnail((_CLIP_MAX_EDGE, _CLIP_MAX_EDGE))
        buf = _io.BytesIO()
        img.save(buf, "PNG")
        blob = buf.getvalue()
    except Exception:                              # noqa: BLE001
        return {}
    if not blob or len(blob) > _CLIP_MAX_IMAGE:
        return {}
    digest = hashlib.sha1(blob).hexdigest()
    path = _clip_img_dir() / (digest + ".png")
    try:
        if not path.exists():
            path.write_bytes(blob)
    except OSError:
        return {}
    return {"kind": "image", "file": path.name, "hash": digest,
            "w": int(img.size[0]), "h": int(img.size[1]),
            "size": len(blob), "ts": time.time()}


def _clip_files_item(paths: list) -> dict:
    clean = []
    for p in paths:
        p = str(p or "")
        if p and p not in clean:
            clean.append(p)
    if not clean:
        return {}
    return {"kind": "files", "paths": clean[:_CLIP_MAX_FILES],
            "ts": time.time()}


def _clip_seq() -> int:
    """系统剪贴板序号：内容每变一次就 +1。

    读它不需要 OpenClipboard、不加锁、几乎零成本，用来判断「这一轮到底
    要不要去碰剪贴板」——避免每秒把一张 4K 截图的 DIB 完整读一遍。
    """
    try:
        return int(ctypes.windll.user32.GetClipboardSequenceNumber())
    except Exception:                              # noqa: BLE001
        return 0


def _clip_formats() -> tuple:
    """一次问清剪贴板里有哪些格式（files, image, text），再决定读什么。"""
    try:
        u = ctypes.windll.user32
        files = bool(u.IsClipboardFormatAvailable(15))          # CF_HDROP
        image = (bool(u.IsClipboardFormatAvailable(8))          # CF_DIB
                 or bool(u.IsClipboardFormatAvailable(2)))      # CF_BITMAP
        text = bool(u.IsClipboardFormatAvailable(13))           # CF_UNICODETEXT
        return files, image, text
    except Exception:                              # noqa: BLE001
        return True, True, True                    # 问不出来就按老办法全试一遍


def _clip_probe():
    """看一眼剪贴板里现在是什么，返回 (kind, payload)。

    图片和文件用 Pillow 的 grabclipboard 识别（它会挑 CF_HDROP / CF_DIB），
    文本自己读 CF_UNICODETEXT——Pillow 不管文本。先按格式判断，只有真有
    图片/文件才去付「读 DIB」那份成本。
    """
    has_files, has_image, has_text = _clip_formats()
    if has_files or has_image:
        got = None
        try:
            from PIL import ImageGrab
            got = ImageGrab.grabclipboard()
        except Exception:                          # noqa: BLE001
            got = None
        if isinstance(got, list):
            if got:
                return "files", got
        elif got is not None:                      # PIL.Image
            return "image", got
        if not has_text:
            return "", None
    if has_text:
        text = _clip_get_text()
        if text and text.strip():
            return "text", text
    return "", None


def _clip_add(item: dict) -> None:
    if not item:
        return
    key = _clip_key(item)
    with _clip_lock:
        items = _clip_read()
        keep = [x for x in items if _clip_key(x) != key]
        keep.insert(0, item)
        for old in keep[_CLIP_MAX:]:
            _clip_drop_asset(old)
        _clip_write(keep[:_CLIP_MAX])


def _clip_watch_loop() -> None:
    """事件门控式轮询：先读剪贴板序号，没变就完全不碰剪贴板。

    序号是一个 DWORD，读它约 1 微秒；只有序号跳变时才走真正的采集
    （读文本 / 解 4K 图片 DIB / 算哈希），所以常态开销接近零。
    """
    last_seq = -1
    last_key = ""
    retry = 0
    while True:
        delay = _CLIP_POLL
        try:
            seq = _clip_seq()
            # 拿不到序号（极少见）时退回每轮都探，别让采集停摆
            changed = (seq == 0) or (seq != last_seq)
            if changed:
                kind, payload = _clip_probe()
                item = {}
                if kind == "text":
                    text = str(payload).strip()[:_CLIP_MAX_CHARS]
                    if text:
                        item = {"kind": "text", "text": text, "ts": time.time()}
                elif kind == "image":
                    item = _clip_image_item(payload)
                elif kind == "files":
                    item = _clip_files_item(payload)
                if item:
                    last_seq = seq
                    retry = 0
                    key = _clip_key(item)
                    if key != last_key:
                        last_key = key
                        ignored = ""
                        try:
                            ignored = _clip_ignore_path().read_text(
                                encoding="utf-8").strip()
                        except Exception:          # noqa: BLE001
                            ignored = ""
                        if ignored and ignored == key:
                            # 是窗口刚写回去的那条，跳过，别挪到最前面
                            try:
                                _clip_ignore_path().unlink()
                            except OSError:
                                pass
                        else:
                            _clip_add(item)
                else:
                    # 序号变了却读不出内容：多半写方还没 CloseClipboard，
                    # 快点再试两次；反复失败就记下序号，别死循环。
                    retry += 1
                    if retry >= 3:
                        last_seq = seq
                        retry = 0
                    else:
                        delay = _CLIP_BUSY_RETRY
        except Exception:                          # noqa: BLE001
            pass
        time.sleep(delay)


# ---------- 爬虫 ----------
def _split_terms(s) -> list:
    return [x for x in re.split(r"[\s,，、;；]+", str(s or "").strip().lower()) if x]


def _filter_crawl(items: list, spec: dict) -> list:
    """按用户需求筛：关键词命中、排除词剔除、条数上限。"""
    kws = _split_terms(spec.get("keywords"))
    exc = _split_terms(spec.get("excludes"))
    try:
        num = max(1, int(spec.get("num") or 20))
    except Exception:                              # noqa: BLE001
        num = 20
    out = []
    for t, u in items:
        low = t.lower()
        if kws and not any(k in low for k in kws):
            continue
        if exc and any(k in low for k in exc):
            continue
        out.append((t, u))
        if len(out) >= num:
            break
    return out


class CrawlPanel(InfoPanel):
    """爬虫栏：爬虫窗口抓下来的条目，右键能重新抓或改规则。"""

    kind = "crawler"
    INTERVAL = 3600000                   # 一小时重抓一次，别给人家站点添麻烦

    def fetch(self) -> list:
        spec = self.spec
        url = str(spec.get("url") or "").strip()
        if spec.get("auto") and url:
            try:
                mode = str(spec.get("mode") or "auto")
                px = str(spec.get("proxy") or "").strip()
                rule = spec.get("rule") or {}
                if mode in ("render", "price", "custom") or spec.get("force_render"):
                    txt = _render_html(url, px, 1.5)
                    if mode == "render":
                        mode = "auto"
                else:
                    txt = _get_text_smart(url, px, 12)
                rows0 = _extract_page(txt, url, mode, rule)
                if rows0 and mode == "custom" and str(rule.get("what") or "text") != "text":
                    try:
                        n = int(str(spec.get("num") or 20))
                    except ValueError:
                        n = 20
                    got = rows0[:max(1, n)]
                else:
                    got = _filter_crawl(rows0, spec)
                if got:
                    spec["items"] = [{"t": t, "u": u} for t, u in got]
                    spec["fetched"] = time.strftime("%m-%d %H:%M")
                    self.panel._save_panels()
            except Exception as exc:               # noqa: BLE001
                # 抓不到就先用旧内容，别把列表清空；但要留痕，否则「栏目一直是
                # 旧的」在日志里完全看不出来是抓取失败还是本来就没更新
                _log("爬虫抓取失败 %s：%r" % (url[:80], exc))
        rows = []
        for it in (spec.get("items") or []):
            t = str(it.get("t") or "")
            if not t:
                continue
            rows.append((t, "", (234, 240, 248, 240), str(it.get("u") or "")))
        if not rows:
            raise RuntimeError("还没有内容，右键「爬虫设置」抓一次")
        return rows

    def status_prefix(self) -> str:
        ts = str(self.spec.get("fetched") or "")
        return "%d 条" % len(self.rows) + ((" 抓于 " + ts) if ts else "")

    def crawl_setup(self) -> None:
        """右键「爬虫设置」：带着现有网址和规则再打开爬虫窗口。"""
        CrawlDialog(self.panel, self, spec=self.spec)


class CrawlDialog(_SafeToplevel):
    """打开爬虫：给个网址 → 抓标题 → 按需求筛 → 输出成一栏。

    登录、翻页、点“展开更多”这类动作程序不代劳：点「在浏览器打开」
    自己操作，另存网页后用「导入网页文件」把结果拿回来，规则还是这一套。
    """

    def __init__(self, panel, master, spec: dict | None = None):
        super().__init__(master)
        self.panel = panel
        self.spec = dict(spec or {})
        self.from_file = False
        self.items: list = [(str(it.get("t") or ""), str(it.get("u") or ""))
                            for it in (self.spec.get("items") or [])
                            if it.get("t")]
        self.title("打开爬虫")
        self._assist = None                       # 用户手动开的浏览器窗口
        self.land = ""                            # 短链跳转后的真实地址
        self.protocol("WM_DELETE_WINDOW", self._on_close_dialog)
        float_dialog(self, master)
        self.resizable(False, False)
        body = tk.Frame(self, padx=12, pady=10)
        body.pack(fill="both", expand=True)
        F = ("Microsoft YaHei", 9)

        r1 = tk.Frame(body)
        r1.pack(fill="x", pady=(0, 6))
        tk.Label(r1, text="网址", font=F).pack(side="left")
        self.e_url = tk.Entry(r1, width=52, font=F)
        self.e_url.pack(side="left", padx=6)
        self.e_url.insert(0, str(self.spec.get("url") or ""))
        tk.Button(r1, text="在浏览器打开", width=12,
                  command=self.open_browser).pack(side="left")

        r2 = tk.Frame(body)
        r2.pack(fill="x", pady=(0, 4))
        tk.Label(r2, text="关键词", font=F).pack(side="left")
        self.e_kw = tk.Entry(r2, width=20, font=F)
        self.e_kw.pack(side="left", padx=(6, 4))
        self.e_kw.insert(0, str(self.spec.get("keywords") or ""))
        tk.Label(r2, text="命中即保留，空=全要", fg="#777777",
                 font=("Microsoft YaHei", 8)).pack(side="left", padx=(0, 8))
        tk.Label(r2, text="排除", font=F).pack(side="left")
        self.e_ex = tk.Entry(r2, width=12, font=F)
        self.e_ex.pack(side="left", padx=6)
        self.e_ex.insert(0, str(self.spec.get("excludes") or ""))

        r3 = tk.Frame(body)
        r3.pack(fill="x", pady=(0, 6))
        tk.Label(r3, text="最多", font=F).pack(side="left")
        self.e_num = tk.Entry(r3, width=5, font=F)
        self.e_num.pack(side="left", padx=(4, 2))
        self.e_num.insert(0, str(self.spec.get("num") or 20))
        tk.Label(r3, text="条", font=F).pack(side="left", padx=(0, 14))
        tk.Label(r3, text="栏目名", font=F).pack(side="left")
        self.e_title = tk.Entry(r3, width=20, font=F)
        self.e_title.pack(side="left", padx=6)
        self.e_title.insert(0, str(self.spec.get("title") or ""))

        r4 = tk.Frame(body)
        r4.pack(fill="x", pady=(0, 4))
        tk.Label(r4, text="抓什么", font=F).pack(side="left")
        self.mode = tk.StringVar(value=str(self.spec.get("mode") or "auto"))
        for label, val in (("自动", "auto"), ("链接标题", "link"),
                           ("正文分段", "section"), ("价格", "price"),
                           ("自定义", "custom")):
            tk.Radiobutton(r4, text=label, value=val, variable=self.mode,
                           font=("Microsoft YaHei", 8)).pack(side="left", padx=(5, 0))
        self.v_render = tk.BooleanVar(
            value=(str(self.spec.get("mode") or "") == "render"))
        tk.Checkbutton(r4, text="强制渲染", variable=self.v_render,
                       font=("Microsoft YaHei", 8)).pack(side="left", padx=(8, 0))
        tk.Label(r4, text="渲染＝先开浏览器跑完 JS",
                 fg="#888888", font=("Microsoft YaHei", 8)).pack(side="left", padx=(6, 0))

        # 通用抽取：选择器 + 取什么 + 可选正则。想抓什么就指什么，
        # 不用为「标题/正文/价格/图片」各写一套规则。
        r5 = tk.Frame(body)
        r5.pack(fill="x", pady=(0, 3))
        self.v_what = tk.StringVar(value="只要文字")
        rule = self.spec.get("rule") or {}
        _wv = str(self.spec.get("what") or "text")
        for _lb, _val in _WHAT_LABELS:
            if _val == _wv:
                self.v_what.set(_lb)
        tk.Label(r5, text="选择器", font=F).pack(side="left")
        self.e_sel = tk.Entry(r5, width=24, font=F)
        self.e_sel.pack(side="left", padx=4)
        self.e_sel.insert(0, str(rule.get("selector") or ""))
        tk.Button(r5, text="点选", width=5,
                  command=self.pick_element).pack(side="left")
        tk.Label(r5, text="取", font=F).pack(side="left", padx=(8, 2))
        om = tk.OptionMenu(r5, self.v_what, *[lb for lb, _v in _WHAT_LABELS])
        om.configure(font=("Microsoft YaHei", 8), width=10)
        om.pack(side="left")
        tk.Label(r5, text="属性", fg="#888888",
                 font=("Microsoft YaHei", 8)).pack(side="left", padx=(4, 0))
        self.e_attr = tk.Entry(r5, width=6, font=F)
        self.e_attr.pack(side="left", padx=(4, 0))
        self.e_attr.insert(0, str(rule.get("attr") or ""))

        # 小白友好：选择器那一行只干一件事；这行是「可选微调」，全留空也能抓
        r5b = tk.Frame(body)
        r5b.pack(fill="x", pady=(0, 5))
        tk.Label(r5b, text="高级（可不填）", fg="#888888",
                 font=("Microsoft YaHei", 8)).pack(side="left")
        tk.Label(r5b, text="只留匹配", font=F).pack(side="left", padx=(6, 2))
        self.e_rx = tk.Entry(r5b, width=18, font=F)
        self.e_rx.pack(side="left", padx=(0, 4))
        self.e_rx.insert(0, str(rule.get("pattern") or ""))
        for _t, _rx in (("只要中文", r"[\u4e00-\u9fa5][\u4e00-\u9fa5·：:！!？?\s]*"),
                        ("去掉括号", r"^(.*?)[（(\[【].*$"),
                        ("只留数字", r"(\d+(?:\.\d+)?)")):
            tk.Button(r5b, text=_t, font=("Microsoft YaHei", 8),
                      command=lambda r=_rx: self._fill_rx(r)).pack(side="left", padx=1)
        tk.Label(r5b, text="留空＝不过滤",
                 fg="#888888", font=("Microsoft YaHei", 8)).pack(side="left", padx=(6, 0))

        r4b = tk.Frame(body)
        r4b.pack(fill="x", pady=(0, 6))
        tk.Button(r4b, text="抓取预览", width=10,
                  command=self.do_fetch).pack(side="left")
        tk.Button(r4b, text="助手窗口", width=9,
                  command=self.assist_window).pack(side="left", padx=(6, 0))
        tk.Button(r4b, text="导入网页文件", width=12,
                  command=self.import_file).pack(side="left", padx=6)
        tk.Button(r4b, text="清空", width=6, command=self.clear).pack(side="left")
        self.lb_info = tk.Label(r4b, text="", fg="#666666", font=("Microsoft YaHei", 8))
        self.lb_info.pack(side="left", padx=8)

        self.listbox = tk.Listbox(body, height=11, width=74, font=("Microsoft YaHei", 9))
        self.listbox.pack(fill="both", expand=True)
        self._refresh()

        bottom = tk.Frame(self, pady=8)
        bottom.pack(fill="x")
        tk.Button(bottom, text="输出到栏目", width=11,
                  command=self.to_panel).pack(side="right", padx=6)
        tk.Button(bottom, text="关闭", width=8,
                  command=self._on_close_dialog).pack(side="right")
        try:
            self.update_idletasks()
            px = master.winfo_rootx() + 40
            py = master.winfo_rooty() + 40
            px = max(10, min(px, self.winfo_screenwidth() - self.winfo_reqwidth() - 10))
            py = max(10, min(py, self.winfo_screenheight() - self.winfo_reqheight() - 40))
            self.geometry("+%d+%d" % (px, py))
        except Exception:                          # noqa: BLE001
            pass

    # ---------- 动作 ----------
    def _refresh(self) -> None:
        self.listbox.delete(0, "end")
        for t, _u in self.items:
            self.listbox.insert("end", t)

    def _say(self, text: str) -> None:
        try:
            self.lb_info.configure(text=text)
        except Exception:                          # noqa: BLE001
            pass

    def _busy(self, on: bool, text: str = "") -> None:
        self._say(text)
        self.configure(cursor="watch" if on else "")

    def do_fetch(self) -> None:
        url = self.e_url.get().strip()
        if not url:
            messagebox.showinfo(APP_NAME, "先填一个网址。", parent=self)
            return
        mode = self.mode.get()
        rule_now = self._rule()
        # 自定义也先走普通 HTTP：多数页面源码里就有目标元素，省下开浏览器的十几秒；
        # 抓不到东西才自动升级成渲染（下面 work() 里的兜底）。
        need_render = self.v_render.get() or mode == "price"
        if need_render:
            self._busy(True, "正在用浏览器渲染（十几秒）…")
        else:
            self._busy(True, "正在抓取…")
        out = {}
        px_in = str(self.spec.get("proxy") or "").strip()

        def work():
            try:
                # 默认跟系统网络走：urllib 会自动用 Windows 的「系统代理」，
                # 也认 HTTP_PROXY/HTTPS_PROXY；开了 TUN 模式则直连即通。
                # 只有在直连也不通、系统代理又没开的时候，才去本机找一个开着的
                # 代理端口借用一下，免得干等十几秒超时（就是「看着卡住不动」）。
                px = px_in
                if not px:
                    try:
                        px = _guess_proxy(url) or ""
                    except Exception:              # noqa: BLE001
                        px = ""
                out["px"] = px
                if need_render:
                    # 渲染：优先用用户自己开的「助手窗口」（里面可能已经
                    # 输了密码/登录过、点开了内容），没有才临时开一个后台窗口。
                    if self._assist:
                        try:
                            out["html"] = _cdp_dom(self._assist, 1.0)
                            out["base"] = _cdp_href(self._assist) or url
                            out["render"] = True
                            return
                        except Exception:          # noqa: BLE001
                            _browser_close(self._assist)
                            self._assist = None
                    html, land = _render_page(url, px, 2.5)
                    out["html"] = html
                    out["base"] = land
                    out["render"] = True
                    return
                got = ""
                if px:
                    try:
                        got = _get_text(url, px, 14)
                    except Exception:              # noqa: BLE001
                        got = ""
                if not got:
                    got = _fetch_html(url, 12)
                out["html"] = got
                out["base"] = url
                # 直接抓回来的东西，对纯前端站点往往只是个空壳或一段 JS 跳转，
                # 提取不出东西（短链尤其典型）。提不出就开浏览器真渲染一遍，
                # 不能因为「HTTP 抓取成功了」就收工。
                if len(_extract_page(got, url, mode, rule_now)) <= 1:
                    try:
                        html2, land = _render_page(url, px, 2.0)
                        if len(_extract_page(html2, land, mode, rule_now)) > 1:
                            out["html"] = html2
                            out["base"] = land
                            out["render"] = True
                    except Exception:              # noqa: BLE001
                        pass
            except Exception as exc:               # noqa: BLE001
                out["err"] = str(exc)[:80]

        th = threading.Thread(target=work, daemon=True)
        th.start()

        def poll():
            if th.is_alive():
                self.after(150, poll)
                return
            if out.get("err"):
                err = out["err"]
                if "timed out" in err or "timeout" in err.lower():
                    err += "（可能要先开代理）"
                self._busy(False, "抓取失败：" + err)
                return
            items = _extract_page(out["html"], out["base"], self.mode.get(),
                                  self._rule())
            lock = _looks_locked(out.get("html") or "")
            if not lock and re.search(r"//(login|passport|signin)\.",
                                      out.get("base") or ""):
                lock = "这个站要先登录"          # 被踢到登录域了
            self.land = out.get("base") or url          # 短链跳转后的真实地址
            if lock and len(items) <= 1:
                self.items = []
                self._refresh()
                self._busy(False, "%s：点「助手窗口」，在那个窗口里登录/输密码，完事再点「抓取预览」" % lock)
                return
            if not items:
                if self.mode.get() == "price":
                    self._busy(False, "没找到价格：要登录/要选规格的页面，点「助手窗口」手动点开商品再抓")
                elif out.get("render"):
                    self._busy(False, "渲染后也没内容：可能要密码/登录，点「助手窗口」手动开一次再抓")
                else:
                    self._busy(False, "没抓到东西：可能是纯 JS 渲染，选「浏览器渲染」再试")
                return
            self.from_file = False
            self.items = self._apply(items)
            self._refresh()
            tip = ""
            if out.get("px"):
                tip = "（经本机代理 %s）" % out["px"].split("//")[-1]
            if out.get("render"):
                tip += "（浏览器渲染）"
            land = out.get("base") or ""
            if land and land.rstrip("/") != url.rstrip("/"):
                tip += "，实际地址 " + land.split("//")[-1][:40]
            self._busy(False, ("抓到 %d 条" % len(self.items) + tip) if self.items
                       else "抓到 0 条：关键词可能太窄，或这页没标题")

        self.after(150, poll)

    def _apply(self, items: list) -> list:
        if self.mode.get() == "custom" and self._what() != "text":
            # 抓的是图片地址/链接，关键词过滤没意义，只按条数截断
            try:
                n = int(self.e_num.get())
            except ValueError:
                n = 20
            return items[:max(1, n)]
        spec = {"keywords": self.e_kw.get(), "excludes": self.e_ex.get(),
                "num": self.e_num.get()}
        return _filter_crawl(items, spec)

    def _what(self) -> str:
        """下拉框显示的是中文，这里换成代码里的值。"""
        return dict(_WHAT_LABELS).get(self.v_what.get(), "text")

    def _fill_rx(self, rx: str) -> None:
        self.e_rx.delete(0, "end")
        self.e_rx.insert(0, rx)

    def _rule(self) -> dict:
        return {"selector": self.e_sel.get().strip(),
                "what": self._what(),
                "attr": self.e_attr.get().strip(),
                "pattern": self.e_rx.get().strip(),
                "num": self.e_num.get().strip()}

    def pick_element(self) -> None:
        """在浏览器窗口里点哪儿就抓哪儿：省得用户去想选择器怎么写。"""
        if not self._assist:
            messagebox.showinfo(
                APP_NAME,
                "先用「助手窗口」把要抓的页面打开，再点「点选」，"
                "然后在那个窗口里点一下你要抓的东西。", parent=self)
            return
        self._say("在浏览器窗口里点一下你要抓的东西（60 秒内有效）…")

        def work():
            try:
                _cdp_call(self._assist["ws"], 801, "Runtime.evaluate",
                          {"expression": _PICK_JS, "returnByValue": True},
                          self._assist.get("sid"), timeout=8)
            except Exception as exc:               # noqa: BLE001
                # exc 在 except 结束后会被删除，必须用默认参数绑定；后台线程
                # 也不能直接调 self.after，统一走主窗口的 root.after。
                msg = "点选没装上：%s" % str(exc)[:60]
                root = getattr(getattr(self, "panel", None), "root", None) or self
                root.after(0, lambda m=msg: self._say(m))
                return
            got, t0 = None, time.time()
            while time.time() - t0 < 60:
                try:
                    r = _cdp_call(self._assist["ws"], 802, "Runtime.evaluate",
                                  {"expression": "JSON.stringify(window.__vstart_pick)",
                                   "returnByValue": True},
                                  self._assist.get("sid"), timeout=6)
                    raw = ((r.get("result") or {}).get("result") or {}).get("value") or ""
                    if raw and raw not in ("null", "\"null\""):
                        got = json.loads(raw)
                        break
                except Exception:                  # noqa: BLE001
                    break
                time.sleep(0.4)
            if got:
                self.after(0, lambda: self._apply_pick(got))
            else:
                self.after(0, lambda: self._say("没点到东西（超时了）"))

        threading.Thread(target=work, daemon=True).start()

    def _apply_pick(self, got: dict) -> None:
        sel = str(got.get("sel") or "").strip()
        tag = str(got.get("tag") or "").lower()
        self.e_sel.delete(0, "end")
        self.e_sel.insert(0, sel)
        if tag == "img":
            self.v_what.set("只要图片")
        elif tag == "a":
            self.v_what.set("标题＋链接")
        else:
            self.v_what.set("只要文字")
        self.mode.set("custom")
        self._say("选择器 %s，取 %s —— 点「抓取预览」试试" % (sel[:40], self.v_what.get()))

    def _on_close_dialog(self) -> None:
        """关窗口时顺手收掉给它开的浏览器，别在后台留一堆进程。"""
        if self._assist:
            _browser_close(self._assist)
            self._assist = None
        threading.Thread(target=_render_release, daemon=True).start()
        try:
            self.destroy()
        except Exception:                          # noqa: BLE001
            pass

    def assist_window(self) -> None:
        """开一个真的浏览器窗口，让用户先在里面输密码/登录/点开内容，再取页面。

        有些站（比如带访问密码的聚合页）后台抓永远是「请先输入密码」，
        与其猜它的表单结构，不如把窗口交给用户，操作完这边直接把 DOM 取回来。
        """
        url = self.e_url.get().strip()
        if not url:
            messagebox.showinfo(APP_NAME, "先填一个网址。", parent=self)
            return
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
        if not _browser_exe():
            messagebox.showwarning(APP_NAME, "没找到 Edge/Chrome，装一个再试。",
                                   parent=self)
            return
        if self._assist:
            try:
                if self._assist["proc"].poll() is None:
                    self._say("助手窗口已经开着，在里面操作完点「抓取预览」")
                    return
            except Exception:                      # noqa: BLE001
                pass
            self._assist = None
        self._say("正在打开浏览器窗口…")
        px = str(self.spec.get("proxy") or "").strip()

        def work():
            try:
                _render_release()                  # 后台实例先收掉，把配置目录腾出来
                ctx = _browser_open(url, proxy=px, visible=True)
            except Exception as exc:               # noqa: BLE001
                msg = str(exc)[:80]
                self.after(0, lambda: self._say("打开失败：" + msg))
                return
            self._assist = ctx
            self.after(0, lambda: self._say(
                "在浏览器窗口里输密码／点开内容，完成后点「抓取预览」"))

        threading.Thread(target=work, daemon=True).start()

    def import_file(self) -> None:
        path = filedialog.askopenfilename(
            parent=self, title="选择另存下来的网页",
            filetypes=[("网页", "*.html;*.htm;*.mhtml"), ("所有文件", "*.*")])
        if not path:
            return
        try:
            if path.lower().endswith(".mhtml"):
                messagebox.showinfo(APP_NAME, "mhtml 暂不支持，请用「网页，仅 HTML」。",
                                    parent=self)
                return
            raw = open(path, "rb").read()
            html = _page_text(raw)
            base = self.e_url.get().strip() or "file:///" + path
            items = _extract_page(html, base, self.mode.get(), self._rule())
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror(APP_NAME, "读取失败：%s" % exc, parent=self)
            return
        if not items:
            self._say("这个文件里没抓到内容")
            return
        self.from_file = True
        self.items = self._apply(items)
        self._refresh()
        self._say("从文件导入 %d 条" % len(self.items))

    def open_browser(self) -> None:
        url = self.e_url.get().strip()
        if not url:
            messagebox.showinfo(APP_NAME, "先填一个网址。", parent=self)
            return
        if not url.lower().startswith(("http://", "https://")):
            url = "https://" + url
            self.e_url.delete(0, "end")
            self.e_url.insert(0, url)
        try:
            open_url_ext(url)          # 登录页也跟随「打开方式」设置
            self._say("已用浏览器打开：登录/点开内容后，另存网页再「导入网页文件」")
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror(APP_NAME, "打开浏览器失败：%s" % exc, parent=self)

    def clear(self) -> None:
        self.items = []
        self._refresh()
        self._say("已清空")

    def to_panel(self) -> None:
        if not self.items:
            messagebox.showinfo(APP_NAME, "先抓一次（或导入网页）再输出。", parent=self)
            return
        url = self.e_url.get().strip()
        if self.land:                              # 短链：存跳转后的真实地址，重抓更快
            url = self.land
        host = ""
        try:
            u = url if url.lower().startswith(("http://", "https://")) else "https://" + url
            host = urllib.parse.urlparse(u).netloc
        except Exception:                          # noqa: BLE001
            pass
        title = self.e_title.get().strip() or ("爬虫·" + (host or "自定义"))
        try:
            num = max(1, int(self.e_num.get() or 20))
        except Exception:                          # noqa: BLE001
            num = 20
        old_id = self.spec.get("id")
        spec = {
            "id": old_id or ("crawler%d" % int(time.time() * 1000)),
            "kind": "crawler",
            "title": title,
            "open": True,
            "items": [{"t": t, "u": u} for t, u in self.items],
            "url": url if (url and not self.from_file) else "",
            "keywords": self.e_kw.get().strip(),
            "excludes": self.e_ex.get().strip(),
            "num": num,
            "mode": self.mode.get(),
            "force_render": bool(self.v_render.get()),
            "what": self._what(),
            "rule": self._rule(),
            "proxy": str(self.spec.get("proxy") or ""),
            "auto": bool(url and not self.from_file),
            "fetched": time.strftime("%m-%d %H:%M"),
        }
        cfg = self.panel.cfg
        panels = list(cfg.get("panels") or [])
        old = next((p for p in panels if p.get("id") == spec["id"]), None)
        if old is not None:
            spec["x"], spec["y"] = old.get("x"), old.get("y")
            spec["w"], spec["h"] = old.get("w"), old.get("h")
            panels[panels.index(old)] = spec
        else:
            try:
                w, h = 300, 340
                x = max(8, self.panel.root.winfo_rootx() - w - 20)
                y = self.panel.root.winfo_rooty() + 60
                spec["x"], spec["y"], spec["w"], spec["h"] = x, y, w, h
            except Exception:                      # noqa: BLE001
                spec.update({"x": 300, "y": 200, "w": 300, "h": 340})
            panels.append(spec)
        cfg["panels"] = panels
        save_cfg(cfg)
        win = self.panel._info_wins.pop(spec["id"], None)
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except Exception:                          # noqa: BLE001
            pass
        self.panel.open_info(spec)
        self.spec = dict(spec)
        self._say("已输出到栏目「%s」" % title)
        # 走同一条关闭路径：否则这个对话框开过的浏览器和 .vstart_ui 标记
        # 会留在后台，之后所有抓取都报「助手窗口正开着」
        self._on_close_dialog()


class _ClickHook:
    """进程级共享的全局低压鼠标钩子。

    以前每个 GlassPanel（主面板 + 每个收纳盒）各装一个 WH_MOUSE_LL。
    同进程装多个低级钩子既浪费，又会互相拖慢每次鼠标移动，钩子句柄还
    跟着窗口各自开关。这里改成一个进程只装一次，各面板共享最近一次点击。
    """

    lock = threading.Lock()
    hook = None
    proc = None
    pos = (0, 0)
    # 点击序号：主面板和收纳盒各自记住"我处理到哪一次点击"，
    # 以前用单一 bool，谁先轮询谁清标志，另一块面板的菜单就收不起来了。
    seq = 0
    users = 0               # 还在用钩子的面板数
    suspended = False       # 启动外部程序期间临时摘钩
    _next = None            # 预先绑定好的 CallNextHookEx，回调里不再查属性

    @classmethod
    def snapshot(cls) -> tuple[int, tuple[int, int]]:
        """取当前点击序号与坐标（线程安全）。"""
        with cls.lock:
            return cls.seq, cls.pos

    @classmethod
    def mark_seen(cls) -> int:
        """返回当前序号，调用方据此跳过"打开菜单那一下"的点击。"""
        with cls.lock:
            return cls.seq

    @classmethod
    def _install_locked(cls) -> None:
        """持锁状态下真正安装钩子。"""
        try:
            HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                          ctypes.c_size_t, ctypes.c_ssize_t)
            if cls.proc is None:
                cls.proc = HOOKPROC(cls._on_mouse)   # 回调对象要活到进程结束
            u = ctypes.windll.user32
            u.SetWindowsHookExW.restype = ctypes.c_void_p
            u.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC,
                                            ctypes.c_void_p, ctypes.c_uint]
            cls._next = u.CallNextHookEx
            cls._next.restype = ctypes.c_ssize_t
            cls._next.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                  ctypes.c_size_t, ctypes.c_ssize_t]
            cls.hook = u.SetWindowsHookExW(14, cls.proc, None, 0)  # WH_MOUSE_LL
        except Exception as exc:              # noqa: BLE001
            cls.hook = None
            _log("安装鼠标钩子失败：%r" % (exc,))

    @classmethod
    def _uninstall_locked(cls) -> None:
        h, cls.hook = cls.hook, None
        if not h:
            return
        try:
            u = ctypes.windll.user32
            u.UnhookWindowsHookEx.restype = ctypes.c_int
            u.UnhookWindowsHookEx.argtypes = [ctypes.c_void_p]
            u.UnhookWindowsHookEx(ctypes.c_void_p(h))
        except Exception:                     # noqa: BLE001
            pass

    @classmethod
    def ensure(cls) -> bool:
        """主线程自检：钩子丢了就装回来（菜单开着时用）。

        只在当前线程就是 Tk 主线程时调用 —— 低级钩子绑定在安装它的线程上，
        从子线程装等于给一个马上要退出的线程挂钩，看着"成功"其实立刻失效。
        """
        if cls.suspended:
            cls.suspended = False
        if cls.users <= 0:
            return False
        with cls.lock:
            if cls.hook:
                return True
            cls._install_locked()
            return bool(cls.hook)

    @classmethod
    def acquire(cls) -> None:
        with cls.lock:
            cls.users += 1
            if cls.hook or cls.suspended:
                return
            cls._install_locked()

    @classmethod
    def release(cls) -> None:
        """面板退出时调用；最后一个使用者走了才真正卸钩。"""
        with cls.lock:
            if cls.users > 0:
                cls.users -= 1
            if cls.users == 0:
                cls._uninstall_locked()

    @classmethod
    def suspend(cls) -> None:
        """启动外部程序之前临时摘钩。

        WH_MOUSE_LL 的回调跑在安装它的线程（Tk 主线程）上：主线程一旦被
        ShellExecute（打开小程序、UAC 确认、启动器初始化）卡住，回调就回
        不去，全系统的鼠标跟着不动。所以启动外部程序前先摘掉。
        """
        with cls.lock:
            cls.suspended = True
            cls._uninstall_locked()

    @classmethod
    def resume(cls) -> None:
        """启动流程走完后把钩子装回来。"""
        with cls.lock:
            cls.suspended = False
            if cls.hook or cls.users <= 0:
                return
            cls._install_locked()

    @classmethod
    def _on_mouse(cls, code, wparam, lparam):
        # 回调必须极快：只记点击，然后立刻交给链上的下一个钩子。
        # 这里绝不能做耗时操作（更不能启动外部程序），否则鼠标会卡住。
        if code >= 0 and wparam in (0x0201, 0x0204) and lparam:
            try:
                ms = ctypes.cast(lparam, ctypes.POINTER(_MSLL)).contents
                cls.pos = (ms.pt.x, ms.pt.y)
                cls.seq += 1
            except Exception:                 # noqa: BLE001
                pass
        try:
            return cls._next(None, code, wparam, lparam)
        except Exception:                     # noqa: BLE001
            try:
                return ctypes.windll.user32.CallNextHookEx(None, code, wparam,
                                                           lparam)
            except Exception:                 # noqa: BLE001
                return 0


def _start_external(target: str, on_done=None, verb: str | None = None) -> None:
    """启动外部程序/文件，别把主线程和鼠标一起卡死。

    os.startfile / ShellExecute 走外壳，打开小程序、UWP 应用、带 UAC 的
    快捷方式时可能阻塞好几秒甚至等用户点确认。而全局低级鼠标钩子的回调
    就在 Tk 主线程上，主线程一卡，整台机器的鼠标都不动。所以：把启动动作
    丢到后台线程（卡的是子线程，主线程和钩子都不受影响）。verb 给定时改走
    ShellExecuteW（例如 "properties"）。

    以前这里还会「先摘钩、1 秒后再装回」，那个 Timer 回调跑在临时线程里，
    SetWindowsHookExW 就把钩子绑到了那个很快结束的线程上，线程一走钩子随之
    失效——表现就是用过「打开程序」之后，点菜单外面再也关不掉菜单，
    只能点中某个选项。钩子必须留在 Tk 主线程上，所以别再摘它。
    """
    def work() -> None:
        err = None
        try:
            if verb:
                ctypes.windll.shell32.ShellExecuteW(None, verb, str(target),
                                                    None, None, 5)
            else:
                os.startfile(target)          # noqa: S606
        except Exception as exc:              # noqa: BLE001
            err = exc
        if on_done is not None:
            try:
                on_done(err)
            except Exception:                 # noqa: BLE001
                pass

    threading.Thread(target=work, daemon=True).start()


class GlassPanel:
    _todo_tick_started = False
    _clip_tick_started = False

    def __init__(self, master=None, box: dict | None = None) -> None:
        self.cfg = load_cfg()
        self._after_ids: set = set()
        self._destroyed = False
        self._scaled_cache: dict = {}
        self._lum_cache = None
        self._base_rgb_cache = {}
        # box 为 None 时是主面板（跟着桌面走）；给一个 dict 就是一个「收纳盒」
        # 窗口——独立的桌面助手面板，装用户自己放进去的东西。
        self.box = box
        self.box_id = (box or {}).get("id")
        # 这几个容器在主面板和收纳盒之间必须共用同一个对象：各存一份副本的话，
        # 谁后保存就把别人刚做的改动整份盖掉。
        self.overrides: dict = self.cfg.get("overrides")
        if not isinstance(self.overrides, dict):
            self.overrides = {}
            self.cfg["overrides"] = self.overrides
        self.hidden: set = {_norm_path(x) for x in (self.cfg.get("hidden") or [])}
        self.items: list[Item] = []
        self.icon_cache: dict = {}
        self._menus: list = []
        self._menu_poll_on = False
        self._menu_poll_id = None
        self._hook = None
        self.hits: list[tuple[int, int, int, int, str, object]] = []
        self.scroll = 0
        self.hover = None
        self._hover_row = None      # 悬停条目键（画 6% 白底药丸）
        self._name_cache: dict = {}  # 像素级省略号缓存
        self._bg_ref = None         # 已贴到底板窗口的 base 对象
        self._bg_size = None
        self._hover_btn = None      # 头部按钮 hover 键（画 8% 白底反馈）
        self._tip_win = None        # 头部按钮悬停提示（Toplevel）
        self._tip_after = None
        self._btn_rects: dict = {}  # key -> (bx, bw)，draw() 时记录，提示定位用
        self.sel_key = None      # 当前单击选中的条目（用 _key 记录，重扫后还能对上）
        self.collapsed = bool(self.cfg.get("collapsed"))
        # 收纳盒读自己那份 locked，不继承主面板的；没存过就是「未锁定」
        self.locked = bool((box if box is not None else self.cfg).get("locked"))
        self.icon_size = int(self.cfg.get("icon_size") or 18)
        if self.icon_size not in (16, 18, 22, 26):
            self.icon_size = 18          # 旧版本存过 32/40，这里统一回落到中号
        # 面板文字缩放（百分比）。主面板和收纳盒共用同一份配置，统一起来。
        try:
            self.font_scale = int(round(float(self.cfg.get("font_scale")
                                              or FONT_SCALE_DEFAULT)))
        except (TypeError, ValueError):
            self.font_scale = FONT_SCALE_DEFAULT
        self.font_scale = max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, self.font_scale))
        _opa = self.cfg.get("opacity")
        # 注意不能用 `or 1.0`：0.0（全透明）是合法值，会被当成假值顶回 1.0，
        # 用户拉到底再重开就变回不透明了
        self.opacity = 1.0 if _opa is None else float(_opa)
        # 透明度现在只作用于底板（0 = 全透，1 = 实心），老配置里的旧含义
        # （整窗 alpha ≥0.9）可以直接沿用，视觉上同样是「几乎不透明」。
        self.opacity = max(0.0, min(1.0, self.opacity))
        # 背景模式：glass=毛玻璃底板，clear=完全透明（只有文字和图标）
        self.bg_mode = str(self.cfg.get("bg") or "clear")
        if self.bg_mode not in ("glass", "clear"):
            self.bg_mode = "clear"
        self.title = str((box or self.cfg).get("title")
                         or ("收纳盒" if box else "桌面"))
        self.view = str((box or self.cfg).get("view") or "list")
        if self.view not in ("list", "icon"):
            self.view = "list"
        self.titles: dict = self.cfg.get("titles")
        if not isinstance(self.titles, dict):
            self.titles = {}
            self.cfg["titles"] = self.titles
        # 待办清单：{清单名: [[文字, 是否完成], ...]}（同样共用一份）
        self.todos: dict = self.cfg.get("todos")
        if not isinstance(self.todos, dict):
            self.todos = {}
            self.cfg["todos"] = self.todos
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
        self.row_h = max(ROW_MIN_H, self.icon_size + 10)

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
        if not _on_screen(x, y, w, h):
            # 位置上已经看不见了（换分辨率 / 被拖出边界）：贴回主面板旁边
            mx, my, mw = 0, 0, 0
            if master is not None:
                try:
                    mx, my = master.winfo_rootx(), master.winfo_rooty()
                    mw = master.winfo_width()
                except Exception:                  # noqa: BLE001
                    pass
            sw, _sh = _screen_box()
            cx = mx + mw + 24
            if cx + w > sw - 4:
                cx = mx - w - 24
            x, y = _fit_on_screen(cx, my, w, h)
        else:
            x, y = _fit_on_screen(x, y, w, h)
        self.root.geometry("%dx%d+%d+%d" % (w, h, x, y))
        # 层级：默认贴着桌面层（不遮挡浏览器等普通窗口），需要置顶可在右键菜单打开
        try:
            self.root.attributes("-topmost", bool(self.cfg.get("always_on_top", False)))
        except Exception:
            pass
        try:
            self.root.configure(bg=KEY_COLOR)
            self.root.attributes("-transparentcolor", KEY_COLOR)
            # 主窗口不再用整窗 alpha：底板拆到下面那层窗口去了，
            # 这样透明度只影响背景，文字/图标保持实心。
            self.root.attributes("-alpha", 1.0)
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
            # 这里以前会「把上次留下的记录全部放回桌面」，依据是旧版设计里
            # 退出时 lib 必然清空。现在 lib 是长期记忆（用户要求启动后保留上次的
            # 应用），这条自检反而把每一次启动都变成「全部放回」——助手看起来
            # 永远是空的、桌面上的东西也收不进去。所以不再执行。
            # 记录丢了也别让文件烂在收纳库里：目录里有、桌面没有的，全部放回
            try:
                self._recover_loose_libs()
            except Exception:                     # noqa: BLE001
                pass
            self._hide_lib_dir()
        try:
            self.root.protocol("WM_DELETE_WINDOW", self.quit)
        except Exception:                         # noqa: BLE001
            pass
        self.scan()
        # 底板窗口：垫在主窗口下面，只负责背景那层（透明度单独调）
        self._make_textwin()
        try:
            self.root.bind("<Configure>", lambda e: self._sync_textwin(), add="+")
        except Exception:                         # noqa: BLE001
            pass
        # 启动时主动对齐一次：窗口尺寸若在 _make_textwin 之前就定了，
        # Configure 不会再触发，透明度就会一直停在默认的 1.0
        if getattr(self, "_textwin", None):
            self._after(30, self._sync_textwin)
        self._drop = _DropTarget(self.root, self.on_drop)
        self._after(200, self._poll_drop)
        self._after(60, self._apply_zorder)
        self._after(80, self.refresh_all)
        self._after(3000, self._watch_start)    # 盯着桌面文件被外面增删改
        self._covered = False
        self._was_covered = False
        self._last_repaint = 0.0
        self._repaint_job = None
        self._after(1500, self._retry_sys_icons)
        # 启动时不再扫描桌面、不再自动收任何应用：面板里只显示用户自己
        # 收进来的（cfg["lib"]）。第一次建立时 lib 是空的，面板就是空的，
        # 想让某个应用进来，拖一下或右键「收进助手」即可。
        # 会话标记：dirty=True 表示本次会话可能持有条目；只有正常退出释放完
        # 才会改回 False。进程被杀/崩溃时它留在 True，下次启动据此还原。
        if self.box is None:
            _session_write(True)
            # 按记录表把上次还回桌面的应用重新收回来（面板显示的就是这一份）
            self._after(1200, self._rehold_lib)
        self._toasts = []
        # 提醒只由一个实例（主面板）来跑，收纳盒是同一个进程里的另外几个 GlassPanel，
        # 不然同一条待办会被弹好几次
        if not GlassPanel._todo_tick_started:
            GlassPanel._todo_tick_started = True
            self._after(3000, self.todo_reminder_tick)
        # 剪贴板历史由后台线程一直记（跟窗口开没开无关），只起一次
        if not GlassPanel._clip_tick_started:
            GlassPanel._clip_tick_started = True
            threading.Thread(target=_clip_watch_loop, daemon=True).start()
        if self.hide_desk:
            self._after(900, self._hide_watch)

    # ---------- 定时器 / 钩子清理 ----------
    def _after(self, ms, func, *args):
        """登记定时器；窗口关闭时统一取消，避免 Tcl 报 invalid command name。"""
        if getattr(self, "_destroyed", False):
            return None
        if not hasattr(self, "_after_ids"):
            self._after_ids = set()
        box = [None]

        def _run():
            try:
                self._after_ids.discard(box[0])
            except Exception:                  # noqa: BLE001
                pass
            if getattr(self, "_destroyed", False):
                return
            try:
                func(*args)
            except tk.TclError:
                pass
        try:
            box[0] = self.root.after(ms, _run)
        except Exception:                      # noqa: BLE001
            return None
        self._after_ids.add(box[0])
        return box[0]

    def _cancel_afters(self) -> None:
        for aid in list(getattr(self, "_after_ids", ()) or ()):
            try:
                self.root.after_cancel(aid)
            except Exception:                  # noqa: BLE001
                pass
        try:
            self._after_ids.clear()
        except Exception:                      # noqa: BLE001
            pass

    def _uninstall_click_hook(self) -> None:
        if getattr(self, "_hook", None) is None:
            return
        self._hook = None
        _ClickHook.release()

    # ---------- 收纳：助手 <-> 桌面 ----------
    def _migrate_lib(self) -> None:
        """收进助手 = 给文件打标记，文件留在桌面原位。

        老版本是真把文件搬进「~VStart收纳」，这里一次性全部搬回桌面原位，
        再改用标记法：之后桌面和助手看到的是同一份文件，不会再两头找。
        """
        recs, legacy = [], False
        for rec in (self.cfg.get("lib") or []):
            if isinstance(rec, dict) and (rec.get("name") or rec.get("src")):
                recs.append(rec)
            elif isinstance(rec, str):
                legacy = True                     # 旧版存的纯路径
                recs.append({"src": rec, "name": Path(rec).name})
        self.lib = recs
        # 用户手动「放回桌面」的项，不再自动收回去（否则一放回又被吃掉）。
        # 存进配置，重启助手也生效；想收回就再拖一次，拖放会主动解除豁免。
        self._no_absorb = {str(x).lower() for x in (self.cfg.get("no_absorb") or [])}
        self._pending_src = []
        if legacy:
            self.cfg["lib"] = recs
        if self.cfg.get("hide_desktop"):
            set_desktop_icons(True)               # 逐项标记替代整层隐藏
            self.hide_desk = False
            self.cfg["hide_desktop"] = False
        if self._lib_mode() == "attr" and desktop_reveals_hidden():
            # 两个"显示隐藏/系统文件"都开着，标记法藏不住，退回搬移
            self.cfg["lib_mode"] = "move"
        try:
            self._lib_to_attr()
        except Exception as exc:                  # noqa: BLE001
            self._lg("lib_to_attr err %r" % (exc,))
        save_cfg(self.cfg)
        # 启动时不再自动隐藏系统图标：那是要改注册表的副作用，用户没点过
        # 「收进助手」就不该动它；桌面和助手谁显谁隐，交给 scan() 跟着实际状态走。
        if not recs and not self.cfg.get("lib_ask_done"):
            # 只问一次：用户点过「不用」就记住，别每次开机都弹
            self.cfg["lib_ask_done"] = True
            self.cfg["lib_ask"] = True
            save_cfg(self.cfg)
            self._after(1200, self._ask_stow_all)

    def _lib_to_attr(self) -> None:
        """把老版本收进「~VStart收纳」的文件搬回桌面原位，改用属性标记。"""
        libs = [lib_dir()] + _legacy_lib_dirs()
        try:
            desk = self._desktop()
        except Exception:                         # noqa: BLE001
            desk = None
        move_mode = self._lib_mode() == "move"
        claimed = set()
        moved = 0
        for rec in list(self.lib):
            src = Path(str(rec.get("src") or ""))
            name = str(rec.get("name") or "")
            old = None
            for d in libs:
                try:
                    cand = d / name if name else None
                    if cand is not None and cand.exists():
                        old = cand
                        break
                except OSError:
                    continue
            if old is None:
                # 文件已经不在收纳目录：只在原位补一下标记
                if src.name and not move_mode:
                    try:
                        if Path(src).exists():
                            hide_on_desktop(src)
                    except OSError:
                        pass
                continue
            if (not src.name) or (not src.parent.exists()):
                src = (desk / old.name) if desk is not None else old
            dst = (src if not src.exists()
                   else unique_path(src.parent, src.stem, src.suffix))
            try:
                _move_path(old, dst)
            except Exception as exc:              # noqa: BLE001
                self._lg("restore fail %r %r" % (str(old), exc))
                continue
            rec["src"] = str(dst)
            rec["name"] = dst.name
            rec["mode"] = "attr"
            claimed.add(str(old).lower())
            if not move_mode:
                try:
                    hide_on_desktop(dst)
                except OSError:
                    pass
            moved += 1
        # 收纳目录里没人认领的：不知道原来放哪，放回桌面根
        if desk is not None and not move_mode:
            for d in libs:
                try:
                    if not d.exists():
                        continue
                    for p in list(d.iterdir()):
                        if str(p).lower() in claimed:
                            continue
                        if p.name.lower() in ("desktop.ini", "thumbs.db"):
                            continue
                        dst = unique_path(desk, p.stem, p.suffix)
                        try:
                            _move_path(p, dst)
                        except Exception as exc:  # noqa: BLE001
                            self._lg("orphan fail %r %r" % (str(p), exc))
                            continue
                        self.lib.append({"src": str(dst), "name": dst.name,
                                         "mode": "attr"})
                        try:
                            hide_on_desktop(dst)
                        except OSError:
                            pass
                        moved += 1
                except OSError:
                    continue
        if moved:
            self.cfg["lib"] = self.lib
            self._lg("lib_to_attr moved=%d" % moved)
            refresh_shell()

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
                if _is_lib_container(p):
                    continue
                if _norm_path(p) in self.hidden:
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
                "（「此电脑 / 网络 / 回收站」需要单独在菜单里「收进助手」，"
                "助手不会擅自改系统设置）"
                % len(files), parent=self.root):
            return
        self.absorb(files)

    def stow_all_lib(self) -> None:
        """菜单入口：桌面上的图标全部收进助手（只打隐藏标记，文件不动）。"""
        files = self._desktop_files()
        if not files:
            messagebox.showinfo(APP_NAME, "桌面上已经没有可收进助手的项目了。",
                                parent=self.root)
            return
        if not messagebox.askyesno(
                APP_NAME,
                "把桌面上的 %d 个图标收进助手？\n\n"
                "文件不会移动，只是让桌面不再显示它；\n"
                "随时可以拖回桌面，或右键「把助手里的东西全部放回桌面」。"
                % len(files), parent=self.root):
            return
        n = self.absorb(files)
        if n > 0:
            messagebox.showinfo(APP_NAME, "已收进 %d 个。" % n, parent=self.root)

    def _lib_path(self, rec: dict) -> Path:
        """记录里的文件到底在哪：新规则就指桌面原位，老数据在收纳目录。"""
        src = str(rec.get("src") or "")
        if src:
            try:
                if Path(src).exists():
                    return Path(src)
            except OSError:
                pass
        return lib_dir() / str(rec.get("name") or "")

    # ---------- 此电脑 / 网络 / 回收站：桌面不画，助手里有 ----------
    def _apply_sys_hidden(self) -> None:
        """按配置同步桌面上的系统图标：助手里有 → 隐藏，放回桌面 → 显示。

        口径只有一份（cfg 里的 sys_in / sys_out），启动、退出、用户操作都走它，
        免得"开机后桌面和助手各一份"。
        """
        try:
            owned = apply_sys_icons(refresh=False)
        except Exception as exc:                  # noqa: BLE001
            self._lg("同步系统图标失败 %r" % (exc,))
            return
        if owned:
            _mark_sys_icons_hidden(owned)
        else:
            _clear_sys_icon_mark()
        try:
            refresh_system_icons()
        except Exception:                         # noqa: BLE001
            pass
        refresh_shell()

    def reapply_sys_icons(self, quiet: bool = True) -> None:
        """菜单用：立刻按「助手里有就桌面隐藏」再对齐一次（排查/修复用）。"""
        self._apply_sys_hidden()
        self.scan()
        self.refresh_all()
        if not quiet:
            try:
                owned = _owned_sys_guids()
            except Exception:                     # noqa: BLE001
                owned = set()
            names = [n for n, g in SHELL_ITEMS if g in owned]
            messagebox.showinfo(
                APP_NAME,
                "已让桌面与助手保持一致。\n\n助手里有（桌面已隐藏）：%s\n"
                % ("、".join(names) if names else "无"),
                parent=self.root)

    def set_sys_out(self, guid: str, out: bool) -> None:
        """out=True 放回桌面（桌面显示、助手移除）；False 收回助手。"""
        if not guid:
            return
        if out:
            self.sys_out.add(guid)
            # 放回桌面 = 也不再算"用户在助手里钉住的项"，下次打开不自动收回
            got = [str(g) for g in (self.cfg.get("sys_in") or [])
                   if str(g).lower() != guid.lower()]
            if len(got) != len(self.cfg.get("sys_in") or []):
                self.cfg["sys_in"] = got
        else:
            self.sys_out.discard(guid)
        self.cfg["sys_out"] = sorted(self.sys_out)
        save_cfg(self.cfg)
        self._apply_sys_hidden()      # 统一走这里：会顺手记/清崩溃恢复标记
        self.scan()
        self.refresh_all()

    def take_sys_back(self) -> None:
        """一键：此电脑/网络/回收站全部收回助手（桌面不再显示）。"""
        self.sys_out = set()
        self.cfg["sys_out"] = []
        self.cfg["sys_in"] = [g for _n, g in SHELL_ITEMS]
        save_cfg(self.cfg)
        self._apply_sys_hidden()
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

    def _rehold_lib(self) -> None:
        """按记录表把应用重新收进助手（桌面图标再隐藏一次）。

        关闭助手时会把条目还回桌面，但记录保留；下次打开就按这份记录表
        重新"持有"，所以面板里看到的就是上次那一份，不多不少。
        """
        if self.box is not None or getattr(self, "_destroyed", False):
            return
        n = 0
        for rec in list(self.lib):
            try:
                p = self._lib_path(rec)
                if not p.exists():
                    continue
                if str(rec.get("mode") or "attr") == "attr":
                    if not _is_hidden(p) and hide_on_desktop(p):
                        n += 1
                elif not _is_hidden(p):
                    n += 1                          # move 模式的图文本就不在桌面
            except Exception as exc:                # noqa: BLE001
                self._lg("rehold err %r" % (exc,))
        if n:
            self._lg("rehold %d 项" % n)
            _session_write(True)
            try:
                self._refresh_desktop_shell()
            except Exception:                       # noqa: BLE001
                pass
            try:
                self.scan()
                self.refresh_all()
            except Exception:                       # noqa: BLE001
                pass

    def _forget_path_everywhere(self, path, keep_box=None, keep_lib=False) -> bool:
        """同一个应用只能待在一个地方：进盒子／进助手都要从别处摘掉。

        以前只在当前容器里查重，同一个快捷方式能同时出现在主列表和两个
        收纳盒里，关掉助手时还会被还原两次。
        keep_lib=True 表示"这条路径刚记进 lib，别把刚写的记录自己删了"。
        """
        key = _norm_path(Path(str(path)))
        changed = False
        for b in list(self.cfg.get("boxes") or []):
            if keep_box is not None and b is keep_box:
                continue
            items = list(b.get("items") or [])
            left = [x for x in items if _norm_path(Path(str(x))) != key]
            if len(left) != len(items):
                b["items"] = left
                changed = True
        if not keep_lib:
            left_lib = [r for r in self.lib
                        if _norm_path(Path(str(r.get("src") or ""))) != key]
            if len(left_lib) != len(self.lib):
                self.lib = left_lib
                self.cfg["lib"] = self.lib
                changed = True
        if changed:
            try:
                save_cfg(self.cfg)
            except Exception:                       # noqa: BLE001
                pass
        return changed

    def _lib_mode(self) -> str:
        """收进助手时怎么让桌面图标消失。

        attr（默认）：文件一动不动，只打「隐藏+系统」标记，撤销即回来。
        move：老办法，把文件真搬进收纳目录（只读盘等改不了属性时的兜底）。
        """
        return "move" if str(self.cfg.get("lib_mode") or "attr") == "move" else "attr"

    def absorb(self, paths, defer_delete=False, manual=False) -> int:
        """把东西收进助手。默认不动文件，只让它从桌面上消失。

        顺序是「先记进 lib 并落盘 → 再隐藏图标」：反过来的话，两步之间被
        任务管理器结束，桌面图标就藏了却没有任何记录，永远回不来。
        """
        if self.box is not None:
            return -1
        self._lg("absorb start %r" % (paths,))
        mode = self._lib_mode()
        known = {str(r.get("src", "")).lower() for r in self.lib}
        n = 0
        for s in paths or []:
            src = Path(s)
            key = _norm_path(src)
            if key in self._no_absorb:
                if not manual:
                    continue                      # 用户放回桌面的，别自动收回
                self._no_absorb.discard(key)       # 用户主动拖进来：解除豁免
                self.cfg["no_absorb"] = sorted(self._no_absorb)
            try:
                if not src.exists() or str(src).lower() in known:
                    continue
            except OSError:
                continue
            rec = {"src": str(src), "name": src.name, "mode": "attr"}
            # 1) 先落盘：这一刻起，无论进程怎么死，下次启动都能按记录还原
            self.lib.append(rec)
            self.cfg["lib"] = self.lib
            save_cfg(self.cfg)
            _session_write(True)
            ok = False
            if mode == "attr":
                # 只改属性：同盘跨盘都快，2 GB 的文件夹也是 0 秒
                try:
                    ok = bool(hide_on_desktop(src))
                except Exception as exc:          # noqa: BLE001
                    self._lg("attr fail %r %r" % (str(src), exc))
            if not ok:
                # 改不了属性（只读介质等）：退回真搬走，记录跟着换成 move
                moved = self._absorb_move(src, defer_delete)
                if moved is None:
                    try:
                        self.lib.remove(rec)
                    except ValueError:
                        pass
                    self.cfg["lib"] = self.lib
                    save_cfg(self.cfg)
                    continue
                rec.update(moved)
                self.cfg["lib"] = self.lib
                save_cfg(self.cfg)
            known.add(str(src).lower())
            # 同一个应用不能同时在收纳盒里：进助手就把盒子里的同名路径摘掉
            self._forget_path_everywhere(src, keep_lib=True)
            n += 1
        self._lg("absorb n=%r" % (n,))
        if n:
            self.cfg["lib"] = self.lib
            save_cfg(self.cfg)
            refresh_shell()
            self.scan()
            self.refresh_all()
        return n

    def _absorb_move(self, src: Path, defer_delete: bool):
        """兜底：真把文件搬进收纳目录（改不了属性的只读介质走这条）。"""
        try:
            lib_dir().mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._lg("mkdir fail %r" % (exc,))
            messagebox.showerror(APP_NAME, "创建收纳目录失败：%s" % exc,
                                 parent=self.root)
            return None
        dst = lib_dir() / src.name
        k = 2
        while dst.exists():
            dst = lib_dir() / ("%s (%d)%s" % (src.stem, k, src.suffix))
            k += 1
        self._lg("move %r -> %r" % (str(src), str(dst)))
        try:
            _move_path(src, dst, delete_src=not defer_delete)
        except Exception as exc:                  # noqa: BLE001
            self._lg("move fail %r" % (exc,))
            messagebox.showwarning(APP_NAME, "「%s」收不进来：%s" % (src.name, exc),
                                   parent=self.root)
            return None
        if defer_delete:
            # 等拖放消息处理完、资源管理器松开源文件，再删桌面那份
            self._pending_src = getattr(self, "_pending_src", [])
            self._pending_src.append(str(src))
        return {"src": str(src), "name": dst.name, "mode": "move"}

    def _mark_no_absorb(self, path) -> None:
        """记下「这项是用户放回桌面的」，别在下一轮自动收回去。"""
        try:
            key = _norm_path(Path(path))
        except (TypeError, ValueError, OSError):
            return
        self._no_absorb.add(key)
        self.cfg["no_absorb"] = sorted(self._no_absorb)

    def _release_one(self, rec: dict) -> bool:
        """把一项还给桌面：撤掉属性标记（老数据先搬回原位）。"""
        cur = self._lib_path(rec)
        src = Path(str(rec.get("src") or ""))
        try:
            exists = cur.exists()
        except OSError:
            exists = False
        if not exists:
            # 文件本身没了（用户自己删了）：记录作废，不算失败
            if rec in self.lib:
                self.lib.remove(rec)
            return True
        in_lib = False
        try:
            in_lib = str(cur.parent).lower() == str(lib_dir()).lower()
        except Exception:                         # noqa: BLE001
            pass
        if in_lib or (src.name and str(cur) != str(src)):
            # 老数据：文件还躺在收纳目录里，先搬回桌面原位
            desk = self._desktop()
            if src.name and src.parent.exists():
                target = src
            elif desk is not None:
                target = desk / cur.name
            else:
                return False
            dst = (target if not target.exists()
                   else unique_path(target.parent, target.stem, target.suffix))
            try:
                _move_path(cur, dst)
            except Exception as exc:              # noqa: BLE001
                messagebox.showwarning(APP_NAME, "「%s」放不回去：%s" % (cur.name, exc),
                                       parent=self.root)
                return False
            cur = dst
            rec["src"] = str(dst)
        show_on_desktop(cur)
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
        # 用户主动「放到桌面」才算豁免：程序退出时的自动放回不登记，
        # 否则下次启动再也不会自动收回，面板就永远空了。
        self._mark_no_absorb(item.path)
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
            try:
                self._mark_no_absorb(self._lib_path(rec))
            except (OSError, ValueError):
                pass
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
                    self._after(500, self.refresh_all)
        except Exception:
            pass
        try:
            self._after(2500, self._hide_watch)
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
            self._after(300, self._hide_watch)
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

    def _settle(self) -> None:
        """保留空实现：层级不自动调整。"""
        return

    def _mark_panel(self) -> None:
        """给主窗口打私有标记，第二次启动时靠它认出真正的面板。

        收纳盒窗口不参与单实例判定，否则「再打开一次」会唤错窗口。
        """
        if self.box is not None:
            return
        hwnd = self._hwnd()
        if not hwnd:
            return
        try:
            u = ctypes.windll.user32
            u.SetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_void_p]
            u.SetPropW(hwnd, _PANEL_PROP, 1)
        except Exception:                     # noqa: BLE001
            pass

    def _apply_zorder(self) -> None:
        """层级：默认贴桌面层（不遮挡浏览器）；打开「总在最前」才浮在最上。"""
        self._mark_panel()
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
                # 置顶要设「最上面那层」（文字层）：只把主窗口设成 topmost，
                # 末尾 _sync_textwin 又会把主窗口摆到非 topmost 的文字层下面，
                # 顺手把 topmost 去掉，「总在最前」等于没开。
                tgt = self._text_hwnd() or hwnd
                u.SetWindowPos(ctypes.c_void_p(tgt), ctypes.c_void_p(-1), 0, 0, 0, 0,
                               0x0002 | 0x0001 | 0x0010)   # NOMOVE|NOSIZE|NOACTIVATE
                try:
                    self.root.lift()
                except Exception:
                    pass
            else:
                want = gwl | 0x08000000                 # WS_EX_NOACTIVATE
                if gwl != want:
                    u.SetWindowLongW(hwnd, -20, want)
                # 沉底要沉"最上面那个窗口"（文字层），主窗口由 _sync_textwin
                # 摆到它下面，两层才不会各沉各的、露出半截浮在半空
                tgt = self._text_hwnd() or hwnd
                if not at_z_bottom(tgt):
                    # 沉到 Z 序最底层：任何应用窗口（浏览器/资源管理器/聊天框）
                    # 都会自动盖住它。仍留在桌面图标层之上，所以点得到、也能接拖放。
                    sink_to_bottom(tgt)
        except Exception:
            pass
        # 文字层跟着主窗口：同位置、同大小、正好压在主窗口上面
        self._sync_textwin()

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
        c.bind("<Leave>", self._on_leave)
        # 不再用 Esc 退出：面板没有焦点时容易误触发，退出请走菜单/关闭按钮

    def _hit(self, x: int, y: int):
        for (x0, y0, x1, y1, kind, obj) in self.hits:
            if x0 <= x <= x1 and y0 <= y <= y1:
                return kind, obj
        return None, None

    def _resize_zone(self, x: int, y: int, w: int, h: int):
        """落在缩放热区就返回 (可拉宽, 可拉高)，否则 None。

        以前只有右下角 16×16 一个点，而圆角那十几像素是透明色（点击会穿透到
        桌面），真正能按到的只剩一条缝，几乎按不中。现在：右下角热区放大到
        26px，并额外允许从右边缘 / 下边缘单独拉宽拉高。
        """
        if self.locked or self.collapsed:
            return None
        in_corner = x >= w - RESIZE_CORNER and y >= h - RESIZE_CORNER
        right = in_corner or x >= w - RESIZE_EDGE
        bottom = in_corner or y >= h - RESIZE_EDGE
        if right or bottom:
            return (right, bottom)
        return None

    def _on_press(self, event) -> None:
        self._moved = False
        self._cancel_tip()
        self._press_at = (event.x, event.y)
        self._press_root = (event.x_root, event.y_root)
        self._drag_item = None
        kind, obj = self._hit(event.x, event.y)
        w, h = self._size()
        zone = self._resize_zone(event.x, event.y, w, h)
        if zone is not None:
            self._resize = (event.x_root, event.y_root, w, h, zone[0], zone[1])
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
            # 系统项（此电脑/网络/回收站）也能拖出去放回桌面。
            if not self.collapsed and obj is not None and (
                    obj.path is not None or obj.system is not None):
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
            self._line_move(event.x_root, event.y_root)
            return
        if self._drag:
            if abs(event.x_root - self._press_root[0]) > 2:
                self._moved = True
            self.root.geometry("+%d+%d" % (event.x_root - self._drag[0],
                                           event.y_root - self._drag[1]))
            return
        if self._resize:
            x0, y0, w0, h0 = self._resize[:4]
            rw, rh = self._resize[4], self._resize[5]
            w = max(MIN_W, w0 + (event.x_root - x0)) if rw else w0
            h = max(MIN_H, h0 + (event.y_root - y0)) if rh else h0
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
            elif item is not None:
                # 松手在面板里 = 插到那条蓝线标出的位置（顺序会存进配置）
                try:
                    idx, _ly = self._drop_target_at(event.x, event.y)
                except Exception:                     # noqa: BLE001
                    idx = None
                if idx is not None:
                    try:
                        self.reorder_to(item, idx)
                    except Exception as exc:          # noqa: BLE001
                        self._lg("reorder err %r" % (exc,))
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
            self._after(120, self.refresh_all, True)
            return
        if was_drag:
            self._save_geom()
            if self._moved:
                # 只调 refresh_bg 的话底板换了、画布上那张旧图还留着，
                # 表现就是移动完"底色还是老地方的画面"，得手动拉一下大小才更新。
                self._after(220, self.refresh_all, True)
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
        """拖动时不再跟着鼠标画放大的图标，只出一条插入线标落地位置。

        图标闸门（放大预览）会把要拖的东西糊住，看不清会插到哪两行之间；
        细线只在面板内部显示，鼠标移出面板就藏起来。
        """
        try:
            g = tk.Toplevel(self.root)
            g.overrideredirect(True)
            g.attributes("-topmost", True)
            try:
                g.attributes("-alpha", 0.95)
            except Exception:
                pass
            g.configure(bg="#FFFFFF")
            g.geometry("0x3+0+0")
            self._ghost = g
            self._line_move(x_root, y_root)
        except Exception:
            self._ghost = None

    def _drop_target_at(self, x: int, y: int):
        """指针落在哪两行之间：返回 (插入下标, 线的 y 坐标)。"""
        rows = [r for r in self.hits if r[4] == "row" and r[5] is not None]
        items = list(self.items)
        if not rows:
            return len(items), HEADER_H + 2
        for (x0, y0, x1, y1, _k, obj) in rows:
            if x0 <= x <= x1 and y0 <= y <= y1:
                try:
                    idx = items.index(obj)
                except ValueError:
                    break
                return idx, y0
        # 没压在某一行上：在最后一条下面 = 排到末尾；在上面 = 排到最前
        if y >= rows[-1][3]:
            return len(items), rows[-1][3]
        if y <= rows[0][1]:
            return 0, rows[0][1]
        # 行间空隙：插到最近那张卡片前面
        for (x0, y0, x1, y1, _k, obj) in rows:
            if y < y0:
                try:
                    return items.index(obj), y0
                except ValueError:
                    break
        return len(items), rows[-1][3]

    def _line_move(self, x_root: int, y_root: int) -> None:
        """把插入线挪到当前落点（面板外就不显示）。"""
        g = getattr(self, "_ghost", None)
        if g is None:
            return
        try:
            if not self._inside_panel(x_root, y_root):
                g.withdraw()
                self._drop_at = (None, None)
                return
            w, h = self._size()
            cx = int(x_root - self.root.winfo_rootx())
            cy = int(y_root - self.root.winfo_rooty())
            idx, ly = self._drop_target_at(cx, cy)
            ly = max(HEADER_H + 1, min(h - 6, int(ly)))
            self._drop_at = (idx, ly)
            g.deiconify()
            g.geometry("%dx3+%d+%d" % (max(24, w - 16),
                                       int(self.root.winfo_rootx()) + 8,
                                       int(self.root.winfo_rooty()) + ly - 2))
        except Exception:
            pass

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
        """悬停反馈：头部按钮 8% 白底 + 提示；条目行 6% 白底药丸（只在换目标时重画一次）。"""
        # 缩放热区的光标提示：没这个提示，用户根本不知道右下角能拉
        try:
            w, h = self._size()
            zone = self._resize_zone(event.x, event.y, w, h)
            if zone == (True, True):
                cur = "size_nw_se"
            elif zone == (True, False):
                cur = "size_we"
            elif zone == (False, True):
                cur = "size_ns"
            else:
                cur = ""
            if self.canvas.cget("cursor") != cur:
                self.canvas.configure(cursor=cur)
        except Exception:                     # noqa: BLE001
            pass
        kind, obj = self._hit(event.x, event.y)
        if kind == "row" and obj is not None:
            row_key = self._key(obj)
        else:
            row_key = None
        dirty = False
        if kind == "btn":
            if self._hover_btn != obj:
                self._hover_btn = obj
                self._cancel_tip()
                self._schedule_tip(obj)
                dirty = True
        elif self._hover_btn is not None:
            self._hover_btn = None
            self._cancel_tip()
            dirty = True
        if row_key != self._hover_row:
            self._hover_row = row_key
            dirty = True
        self.hover = row_key
        if dirty and not getattr(self, "_destroyed", False):
            try:
                self.draw()
            except Exception:                 # noqa: BLE001
                pass

    def _on_leave(self, _event=None) -> None:
        """鼠标离开画布：清掉按钮/条目 hover 与提示，避免高亮/气泡留在屏幕上。"""
        try:
            if self.canvas.cget("cursor"):
                self.canvas.configure(cursor="")
        except Exception:                     # noqa: BLE001
            pass
        changed = False
        if getattr(self, "_hover_btn", None) is not None:
            self._hover_btn = None
            changed = True
        if getattr(self, "_hover_row", None) is not None:
            self._hover_row = None
            changed = True
        self._cancel_tip()
        self.hover = None
        if changed and not getattr(self, "_destroyed", False):
            try:
                self.draw()
            except Exception:                 # noqa: BLE001
                pass

    def _max_scroll(self) -> int:
        """最多能往上推多少：内容全露出来了就一步也不许再滚。"""
        w, h = self._size()
        if self.view == "icon":
            pad = 8
            cell_w = max(66, self.icon_size + 42)
            cols = max(3, (w - pad * 2) // cell_w)      # 和绘制时的列数保持一致
            cell_h = self._grid_cell_h()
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
            step = int(event.delta / 120) * self._grid_cell_h()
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
        elif btn == "more":
            self._more_menu(self.root.winfo_rootx() + self.root.winfo_width() - 170,
                            self.root.winfo_rooty() + HEADER_H)
        elif btn == "fold":
            self.toggle_collapse()
        elif btn == "restore":
            self.toggle_collapse()
        elif btn == "close":
            if self.box is not None:
                self.hide_box(self.box)     # 收纳盒的红 X = 只关窗口，东西留着
            else:
                self.quit()

    # ---------- 尺寸/几何 ----------
    def _size(self) -> tuple[int, int]:
        return self.root.winfo_width(), self.root.winfo_height()

    def _save_geom(self) -> None:
        # 只存屏幕内的坐标：不小心拖出边界也不会写进配置，下次打开还在
        gx, gy = _fit_on_screen(self.root.winfo_x(), self.root.winfo_y(),
                                self.root.winfo_width(), self.root.winfo_height())
        geom = {"x": gx, "y": gy,
                "w": self.root.winfo_width(), "h": self.root.winfo_height()}
        if self.box is not None:
            self.box.update(geom)
            self.box["title"] = self.title
            self.box["locked"] = self.locked
            self._save_boxes()
            return
        self.cfg.update(geom)
        self.cfg.update({"collapsed": self.collapsed, "locked": self.locked,
                         "icon_size": self.icon_size, "opacity": self.opacity,
                         "bg": self.bg_mode, "title": self.title,
                         "view": self.view, "titles": self.titles,
                         "font_scale": self.font_scale})
        save_cfg(self.cfg)

    def _fs(self, px: int) -> int:
        """按「字体大小」百分比换算实际字号（最小 7px，再小就看不清了）。"""
        try:
            pct = int(round(float(self.cfg.get("font_scale") or FONT_SCALE_DEFAULT)))
        except (TypeError, ValueError):
            pct = FONT_SCALE_DEFAULT
        pct = max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, pct))
        self.font_scale = pct
        return max(7, int(round(px * pct / 100.0)))

    def _grid_cell_h(self) -> int:
        """大图标格子高度：字号放大时把名称那一行一起撑高，免得名字被裁。"""
        extra = max(0, self._fs(GRID_TEXT_PX) - GRID_TEXT_PX)
        return self.icon_size + GRID_EXTRA_H + extra

    def set_font_scale(self, pct) -> None:
        """调面板文字大小（百分比），拖动时立即重画。

        配置是全进程共享的一份，所以在这里写进去就等于对主面板和所有
        收纳盒同时生效。
        """
        try:
            p = int(round(float(pct)))
        except (TypeError, ValueError):
            return
        p = max(FONT_SCALE_MIN, min(FONT_SCALE_MAX, p))
        self.font_scale = p
        self.cfg["font_scale"] = p
        self._name_cache.clear()          # 名字是按字号截断后缓存的
        self._save_geom()
        self.draw()
        # 新闻 / 股票 / 商品 / 影视 / 抓取栏都是独立的 Toplevel，读的是同一份
        # 配置，这里主动重画一遍，拖动滑块时它们也跟着实时变大变小。
        for win in list(_WHEEL_PANELS):
            try:
                if win.winfo_exists():
                    win.draw()
            except Exception:                 # noqa: BLE001
                pass

    def _save_boxes(self) -> None:
        """把当前盒子记录写回配置。

        cfg 是全进程共享的一份，boxes 里的 dict 就是各窗口手里那个 box，
        所以这里不再用「自己启动时的旧列表」整份覆盖；只保证自己的盒子
        确实在列表里（新建的盒子补进去），然后落盘。
        """
        boxes = self.cfg.get("boxes")
        if not isinstance(boxes, list):
            boxes = []
            self.cfg["boxes"] = boxes
        if self.box is not None and not any(b is self.box for b in boxes):
            if not any(b.get("id") == self.box.get("id") for b in boxes):
                boxes.append(self.box)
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
        self._after(150, self.refresh_all)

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
        """底板不透明度 0~1，只管背景，文字和图标不受影响。

        0 是合法值（用户要的就是「完全透明」），不能再钳到 0.10 —— 以前
        滑块拉到底也还剩一成实底，跟「全透明」对不上。
        """
        p = max(0.0, min(1.0, float(v)))
        self.opacity = p
        # 文字层自己始终 1.0；这里设的是底板那一层的 alpha。
        # 下限留 1/255：alpha=0 的整窗会被 Windows 当成全透明区域，
        # 鼠标直接穿到底下，面板就点不动了。
        try:
            self.root.attributes("-alpha", max(1.0 / 255.0, p))
        except Exception:                     # noqa: BLE001
            pass
        self._save_geom()
        self._sync_textwin()
        self.draw()

    def ask_opacity(self) -> None:
        """拖进度条调底板透明度，0-100，拖动时实时预览。

        只动底板，不动字：底板 alpha 按百分比缩放，字形和图标始终满不透明，
        所以越往下拉，背景越透、字越清楚，不会出现"字跟着一起糊掉"。
        """
        win = getattr(self, "_opa_win", None)
        try:
            if win is not None and win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                return
        except Exception:                         # noqa: BLE001
            pass
        win = tk.Toplevel(self.root)
        self._opa_win = win
        win.title("底板透明度")
        win.configure(bg="#1B2027")
        win.resizable(False, False)
        try:
            win.attributes("-topmost", True)
        except Exception:                         # noqa: BLE001
            pass
        tk.Label(win, text="底板透明度（文字不变淡）", bg="#1B2027", fg="#E9EDF2",
                 font=("Microsoft YaHei UI", 10)).pack(padx=18, pady=(14, 4))
        lab = tk.Label(win, text="%d%%" % int(round(self.opacity * 100)),
                       bg="#1B2027", fg="#5AA9FF",
                       font=("Microsoft YaHei UI", 12, "bold"))
        lab.pack()

        def on_move(v) -> None:
            try:
                n = int(float(v))
            except Exception:                     # noqa: BLE001
                return
            lab.configure(text="%d%%" % n)
            self.set_opacity(n / 100.0)

        sc = tk.Scale(win, from_=0, to=100, orient="horizontal",
                      showvalue=False, length=250, resolution=1,
                      bg="#1B2027", fg="#E9EDF2", troughcolor="#2C3440",
                      activebackground="#3B424B", highlightthickness=0, bd=0,
                      command=on_move)
        sc.set(int(round(self.opacity * 100)))
        sc.pack(padx=18, pady=8)
        tk.Button(win, text="完成", command=win.destroy, bg="#2C3440", fg="#E9EDF2",
                  relief="flat", activebackground="#3B424B",
                  activeforeground="#FFFFFF", padx=18, pady=2).pack(pady=(0, 14))
        win.update_idletasks()
        try:
            x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_width()) // 2
            y = self.root.winfo_rooty() + 70
            win.geometry("+%d+%d" % (max(0, x), max(0, y)))
        except Exception:                         # noqa: BLE001
            pass

    def ask_font_scale(self) -> None:
        """拖进度条调面板文字大小，70%-150%，拖动时实时预览。"""
        win = getattr(self, "_font_win", None)
        try:
            if win is not None and win.winfo_exists():
                win.deiconify()
                win.lift()
                win.focus_force()
                return
        except Exception:                         # noqa: BLE001
            pass
        win = tk.Toplevel(self.root)
        self._font_win = win
        win.title("字体大小")
        win.configure(bg="#1B2027")
        win.resizable(False, False)
        try:
            win.attributes("-topmost", True)
        except Exception:                         # noqa: BLE001
            pass
        tk.Label(win, text="面板文字大小（%d%% - %d%%）"
                          % (FONT_SCALE_MIN, FONT_SCALE_MAX),
                 bg="#1B2027", fg="#E9EDF2",
                 font=("Microsoft YaHei UI", 10)).pack(padx=18, pady=(14, 4))
        lab = tk.Label(win, text="%d%%" % self.font_scale, bg="#1B2027", fg="#5AA9FF",
                       font=("Microsoft YaHei UI", 12, "bold"))
        lab.pack()

        def on_move(v) -> None:
            try:
                n = int(float(v))
            except Exception:                     # noqa: BLE001
                return
            lab.configure(text="%d%%" % n)
            self.set_font_scale(n)

        sc = tk.Scale(win, from_=FONT_SCALE_MIN, to=FONT_SCALE_MAX, orient="horizontal",
                      showvalue=False, length=250, resolution=5,
                      bg="#1B2027", fg="#E9EDF2", troughcolor="#2C3440",
                      activebackground="#3B424B", highlightthickness=0, bd=0,
                      command=on_move)
        sc.set(self.font_scale)
        sc.pack(padx=18, pady=8)
        tk.Button(win, text="完成", command=win.destroy, bg="#2C3440", fg="#E9EDF2",
                  relief="flat", activebackground="#3B424B",
                  activeforeground="#FFFFFF", padx=18, pady=2).pack(pady=(0, 14))
        win.update_idletasks()
        try:
            x = self.root.winfo_rootx() + (self.root.winfo_width() - win.winfo_width()) // 2
            y = self.root.winfo_rooty() + 70
            win.geometry("+%d+%d" % (max(0, x), max(0, y)))
        except Exception:                         # noqa: BLE001
            pass

    def set_bg_mode(self, mode: str) -> None:
        """切换背景：clear=完全透明，glass=毛玻璃底板。"""
        self.bg_mode = mode if mode in ("glass", "clear") else "clear"
        self._save_geom()
        self.refresh_all(force_bg=True)

    def set_icon_size(self, px: int) -> None:
        self.icon_size = px
        self.row_h = max(ROW_MIN_H, px + 10)
        self.icon_cache.clear()
        self._scaled_cache.clear()
        self._save_geom()
        self.refresh_all()

    # ---------- 数据 ----------
    def _prune_missing(self) -> bool:
        """文件已经不在了，就把助手里的记录一起删掉。

        判据是「文件不存在、但它所在目录还在」——目录都不在了多半是盘没挂上
        （U 盘拔了、网络盘掉线），这种情况先留着记录，别把用户的东西抹掉。
        """
        changed = False

        def alive(target) -> bool:
            try:
                p = Path(str(target))
            except (TypeError, ValueError, OSError):
                return True
            try:
                if p.exists():
                    return True
                return not p.parent.exists()
            except OSError:
                return True

        keep = []
        for rec in (self.lib or []):
            # 目标文件不在了也留着：面板会把它画成「缺失」，
            # 右键「查找路径…」还能手动指回去。只有记录本身坏掉才丢。
            if isinstance(rec, dict):
                keep.append(rec)
        if changed:
            self.lib = keep
            self.cfg["lib"] = keep

        for box in (self.cfg.get("boxes") or []):
            items = list(box.get("items") or [])
            good = [x for x in items if alive(x)]
            if len(good) != len(items):
                box["items"] = good
                changed = True

        if self.hidden:
            gone = {x for x in self.hidden if not alive(x)}
            if gone:
                self.hidden -= gone
                self.cfg["hidden"] = sorted(self.hidden)
                changed = True

        if changed:
            try:
                save_cfg(self.cfg)
            except Exception:                      # noqa: BLE001
                pass
            self._lg("prune missing records")
        return changed

    # ---------- 桌面变化监听 ----------
    def _watch_start(self) -> None:
        """开事件监听（ReadDirectoryChangesW），并挂上低频兜底计时。"""
        try:
            self._watcher = _DesktopWatcher(desktop_dirs()).start()
        except Exception as exc:                   # noqa: BLE001
            self._watcher = None
            self._lg("watcher start err %r" % (exc,))
        self._watch_sig_cache = None
        self._watch_last = 0.0
        self._poll_seq = 0
        self._poll_hb = time.time()
        self._after(30, self._watch_poll)
        self._after(3000, self._watch_tick)
        self._after(2500, self._grab_guard)

    def _grab_guard(self) -> None:
        """把不该存在的 Tk grab 收掉。

        拖条目时会 grab_set 抢鼠标；万一松手事件没收到（切窗口、被别的程序
        抢焦点、拖到一半菜单弹出来），grab 会一直挂着 —— 表现就是面板点哪儿
        都没反应，看着像「死了」。
        """
        try:
            idle = (getattr(self, "_ghost", None) is None
                    and getattr(self, "_drag_item", None) is None
                    and not getattr(self, "_resize", None)
                    and not getattr(self, "_drag", None))
            if idle and self.root.grab_current() is not None:
                self.root.grab_release()
                self._lg("grab released by guard")
        except Exception:                          # noqa: BLE001
            pass
        if not getattr(self, "_destroyed", False):
            self._after(2500, self._grab_guard)

    def _watch_sig(self):
        """桌面内容 + 助手记录压成一个签名，用来判断是不是真的变了。"""
        sig = []
        try:
            for s in self._desktop_files():
                try:
                    st = os.stat(s)
                    sig.append((s, st.st_size, int(st.st_mtime)))
                except OSError:
                    sig.append((s, -1, -1))
        except Exception:                          # noqa: BLE001
            pass
        if self.box is None:
            sig.append(("@lib", tuple(sorted(self.lib))))
        else:
            sig.append(("@box", tuple(self.box.get("items") or [])))
        return tuple(sorted(sig))

    def _watch_poll(self) -> None:
        """每 300ms 看一眼监听线程有没有报变化；真变了才扫描重绘。"""
        seq = getattr(self, "_poll_seq", 0)
        self._poll_hb = time.time()
        try:
            w = self._watcher
            if w is not None and w.event.is_set():
                now = time.time()
                # 一次拖一堆文件进来会连着报几十次，攒够 0.6 秒再统一处理，
                # 期间不清标志，事件不会丢
                if now - self._watch_last >= 0.6:
                    w.take()
                    self._watch_last = now
                    # 桌面变了只重画，不往助手里塞东西：进来什么由用户决定
                    sig = self._watch_sig()
                    if sig != self._watch_sig_cache:
                        self._watch_sig_cache = sig
                        self.scan()
                        self.refresh_all()
        except Exception as exc:                   # noqa: BLE001
            self._lg("watch poll err %r" % (exc,))
        if getattr(self, "_destroyed", False):
            return
        if seq != getattr(self, "_poll_seq", 0):
            return                                 # 这条链已经被新版取代
        self._after(300, self._watch_poll)

    def _watch_tick(self) -> None:
        """兜底：通知万一丢了（网络盘、权限、资源管理器重启），
        每 12 秒对一次签名，顺便确认监听线程还活着。"""
        try:
            if self._watcher is not None and not self._watcher.running():
                self._lg("watcher dead, restart")
                self._watcher = _DesktopWatcher(desktop_dirs()).start()
            # 心跳：300ms 一次的轮询链要是断了（某次回调里抛出 Tcl 异常），
            # 面板就再也不跟着桌面变了。这里发现超过 6 秒没跳就重开一条。
            if time.time() - getattr(self, "_poll_hb", 0) > 6:
                self._poll_seq = getattr(self, "_poll_seq", 0) + 1
                self._lg("watch poll stalled, restart #%d" % self._poll_seq)
                self._after(10, self._watch_poll)
            pruned = self._prune_missing()
            sig = self._watch_sig()
            if pruned or sig != self._watch_sig_cache:
                self._watch_sig_cache = sig
                self.scan()
                self.refresh_all()
        except Exception as exc:                   # noqa: BLE001
            self._lg("watch tick err %r" % (exc,))
        self._after(12000, self._watch_tick)

    def scan(self) -> None:
        self._prune_missing()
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
            self._keep_scroll()
            return
        items: list[Item] = []
        sys_in = {str(g).lower() for g in (self.cfg.get("sys_in") or [])}
        for name, guid in SHELL_ITEMS:
            if guid in self.sys_out:          # 已经放回桌面了，助手这边不重复显示
                continue
            pinned = guid.lower() in sys_in
            if not pinned:
                # 没被用户拖进来过：桌面还在显示它，助手就不重复列一份，
                # 读一次注册表，比在启动时擅自把桌面图标抹掉安全得多。
                try:
                    if not system_icon_hidden(guid):
                        continue
                except Exception:                 # noqa: BLE001
                    pass
            # 不再单独归一类「系统」：和普通应用同一条目、同一套分类与排序，
            # 只有点击时才知道它是 shell 项（item.system 非空）。
            items.append(Item(None, name, "程序", system=guid))
        seen = set()
        desktop = []
        # 只显示收进助手的项：文件留在桌面原位，只是带了隐藏标记，桌面不再显示。
        # 用户后来自己往桌面丢的新文件不会自动进来，拖一下才算。
        source = []
        for rec in self.lib:
            try:
                p = self._lib_path(rec)
                source.append(p)          # 文件不在也列出来（画成「缺失」，可手动指路径）
            except OSError:
                continue
        # 面板只显示「已经收进助手」的项。桌面上还没收的应用不在这儿露脸，
        # 新出现的桌面应用也不会被自动收进来（要靠拖进来或右键「收进助手」）。
        for p in source:
            low = p.name.lower()
            if low in ("desktop.ini", "thumbs.db") or low.startswith("~$"):
                continue
            if low in seen or _norm_path(p) in self.hidden:
                continue
            seen.add(low)
            cat = self.overrides.get(p.name) or auto_cat(p)
            name = p.stem if p.suffix.lower() in (".lnk", ".url") else p.name
            desktop.append(Item(p, name, cat if cat in CATS else "其他"))
        desktop.extend(items)                       # 系统项和普通应用混在同一份列表里排序
        # 导入的应用（来自主程序配置）：路径不存在也留着，画成"缺失"，
        # 右键「查找路径…」可以手动指到真正的位置。
        have = {_norm_path(p) for p in source}
        for rec in (self.cfg.get("imported") or []):
            try:
                p = Path(str(rec.get("path") or ""))
            except (TypeError, ValueError, OSError):
                continue
            if not str(p):
                continue
            key = _norm_path(p)
            if not key or key in have:
                continue
            have.add(key)
            name = str(rec.get("name") or p.stem or "（未命名）")
            cat = str(rec.get("cat") or "程序")
            desktop.append(Item(p, name, cat if cat in CATS else "程序"))
        order = {}
        for i, k in enumerate(self.cfg.get("order") or []):
            order.setdefault(str(k), i)
        desktop.sort(key=lambda it: (order.get(self._uid(it), 10 ** 6),
                                     CATS.index(it.cat) if it.cat in CATS else 99,
                                     it.name.lower()))
        self.items = desktop
        for it in self.items:
            alias = self.titles.get(self._key(it))
            if alias:
                it.name = alias
        self._keep_scroll()

    def _keep_scroll(self) -> None:
        """重扫后保持原来的滚动位置（只把越界的量夹回来）。

        _watch_tick 每 12 秒会无条件扫一次，以前末尾直接 `self.scroll = 0`，
        用户正在往下翻列表时会被硬拽回顶部。
        """
        try:
            self.scroll = max(0, min(self._max_scroll(), int(self.scroll)))
        except Exception:                         # noqa: BLE001
            self.scroll = 0

    @staticmethod
    def _key(item: "Item") -> str:
        return item.path.name if item.path is not None else (item.system or item.name)

    @staticmethod
    def _uid(item: "Item") -> str:
        """排序/去重用的稳定标识：系统项用 guid，文件用规范化全路径。"""
        if item.system:
            return "sys:" + item.system.lower()
        if item.path is not None:
            try:
                return "p:" + _norm_path(item.path).lower()
            except Exception:                     # noqa: BLE001
                return "p:" + str(item.path).lower()
        return "n:" + item.name.lower()

    @staticmethod
    def _shell_guid(text) -> str | None:
        """从拖进来的字符串里认出 shell 项（::{GUID}），认不出返回 None。"""
        s = str(text or "").strip()
        if len(s) < 8 or not s.startswith("::"):
            return None
        core = s[2:].strip("{}").lower()
        for _n, guid in SHELL_ITEMS:
            if core == guid[2:].strip("{}").lower():
                return guid
        return None

    def absorb_sys(self, guid: str) -> bool:
        """把此电脑/网络/回收站收进助手：记一笔，再把桌面那个图标藏起来。"""
        if not guid or self.box is not None:
            return False
        got = [str(g) for g in (self.cfg.get("sys_in") or [])]
        if guid.lower() not in [g.lower() for g in got]:
            got.append(guid)
        self.cfg["sys_in"] = got
        try:
            self.sys_out.discard(guid)
        except Exception:                         # noqa: BLE001
            pass
        self.cfg["sys_out"] = sorted(self.sys_out)
        save_cfg(self.cfg)
        self._apply_sys_hidden()                  # 桌面不再画它
        self.scan()
        self.refresh_all()
        return True

    def reorder_to(self, src: "Item", idx: int) -> None:
        """把 src 插到第 idx 个位置（蓝线标出来的那个空档）。"""
        try:
            items = list(self.items)
            uid = self._uid(src)
            i = next(k for k, it in enumerate(items) if self._uid(it) == uid)
        except (StopIteration, ValueError):
            return
        it = items.pop(i)
        if idx > i:                     # 自己先被摘掉了，后面的下标要往前挪一格
            idx -= 1
        idx = max(0, min(len(items), int(idx)))
        if idx == i:
            self.scan()
            self.refresh_all()
            return
        items.insert(idx, it)
        if self.box is not None:
            self.box["items"] = [str(x.path) for x in items if x.path is not None]
            self._save_boxes()
        else:
            self.cfg["order"] = [self._uid(x) for x in items]
            save_cfg(self.cfg)
        self._lg("reorder %s -> %d" % (src.name, idx))
        self.scan()
        self.refresh_all()

    def reorder_item(self, src: "Item", dst: "Item") -> None:
        """把 src 拖到 dst 的位置上：顺序写进配置，立刻重排重画。"""
        try:
            items = list(self.items)
            su, du = self._uid(src), self._uid(dst)
            i = next(k for k, it in enumerate(items) if self._uid(it) == su)
            it = items.pop(i)
            j = next(k for k, it2 in enumerate(items) if self._uid(it2) == du)
            items.insert(j, it)
        except (StopIteration, ValueError):
            return
        if self.box is not None:
            # 盒子里的顺序就是 items 列表的顺序，直接按新次序回写路径
            self.box["items"] = [str(x.path) for x in items if x.path is not None]
            self._save_boxes()
        else:
            self.cfg["order"] = [self._uid(x) for x in items]
            save_cfg(self.cfg)
        self._lg("reorder %s -> %s" % (src.name, dst.name))
        self.scan()
        self.refresh_all()

    # ---------- 从主程序配置导入应用清单 ----------
    def _import_config(self, quiet: bool = False) -> int:
        """读 launcher.json 里的应用清单，立刻并进助手（不用重启）。

        路径不存在的条目也照样导入，面板里标成「缺失」，右键「查找路径…」
        可以手动指定真实位置，记录会跟着改。
        """
        src = CONFIG_DIR / "launcher.json"
        if not src.exists():
            src = CONFIG_DIR / "config.ini"       # 只有老配置时退一步
        recs = []
        try:
            if src.suffix.lower() == ".json":
                with open(src, "r", encoding="utf-8") as fh:
                    data = json.load(fh)
                for page in (data.get("pages") or []):
                    for cat in (page.get("cats") or []):
                        cat_name = str(cat.get("name") or "程序")
                        for e in (cat.get("entries") or []):
                            path = str(e.get("path") or "").strip()
                            name = str(e.get("name") or "").strip()
                            if not path or path.startswith("#"):
                                continue
                            recs.append({"name": name or Path(path).stem,
                                         "path": path,
                                         "cat": cat_name})
        except Exception as exc:                  # noqa: BLE001
            self._lg("import cfg err %r" % (exc,))
            if not quiet:
                messagebox.showerror(APP_NAME, "读取配置失败：%s" % exc,
                                     parent=self.root)
            return 0
        if not recs:
            if not quiet:
                messagebox.showinfo(
                    APP_NAME,
                    "没读到可导入的应用。\n\n配置文件：%s" % src, parent=self.root)
            return 0
        old = list(self.cfg.get("imported") or [])
        keys = {_norm_path(Path(str(r.get("path") or ""))) for r in old}
        # 已经在助手名单（lib）里的就不用再导一份，否则同一个程序两处出现
        for rec in (self.lib or []):
            try:
                keys.add(_norm_path(self._lib_path(rec)))
            except OSError:
                continue
        missing = 0
        added = 0
        for r in recs:
            k = _norm_path(Path(r["path"]))
            if not k or k in keys:
                continue
            keys.add(k)
            old.append(r)
            added += 1
            try:
                if not Path(r["path"]).exists():
                    missing += 1
            except OSError:
                missing += 1
        self.cfg["imported"] = old
        save_cfg(self.cfg)
        self.scan()
        self.refresh_all()
        self._lg("import cfg added=%d missing=%d" % (added, missing))
        if not quiet:
            messagebox.showinfo(
                APP_NAME,
                "已导入 %d 个应用（配置里共 %d 个）。\n"
                "其中 %d 个路径不存在，会显示成灰色；右键「查找路径…」可以手动指定。"
                % (added, len(recs), missing), parent=self.root)
        return added

    def _is_imported(self, item: "Item") -> bool:
        if item is None or item.path is None:
            return False
        key = _norm_path(item.path)
        return any(_norm_path(Path(str(r.get("path") or ""))) == key
                   for r in (self.cfg.get("imported") or []))

    def forget_imported(self, item: "Item") -> None:
        """把"导入的"这一条从助手去掉（不碰任何真实文件）。"""
        if item is None or item.path is None:
            return
        key = _norm_path(item.path)
        self.cfg["imported"] = [
            r for r in (self.cfg.get("imported") or [])
            if _norm_path(Path(str(r.get("path") or ""))) != key]
        self.cfg["order"] = [x for x in (self.cfg.get("order") or [])
                             if str(x) != "p:" + key.lower()]
        save_cfg(self.cfg)
        self.scan()
        self.refresh_all()

    def relink_item(self, item: "Item") -> None:
        """路径找不到了：手动挑一个文件，把这条记录改指过去。"""
        if item is None or item.path is None:
            return
        old_key = _norm_path(item.path)
        initdir = ""
        try:
            if item.path.parent.exists():
                initdir = str(item.path.parent)
        except OSError:
            initdir = ""
        try:
            picked = filedialog.askopenfilename(
                title="查找「%s」的位置" % item.name,
                initialdir=initdir or None, parent=self.root)
        except Exception as exc:                  # noqa: BLE001
            self._lg("relink dialog err %r" % (exc,))
            return
        if not picked:
            return
        newp = Path(picked)
        hit = False
        for rec in (self.cfg.get("imported") or []):
            if _norm_path(Path(str(rec.get("path") or ""))) == old_key:
                rec["path"] = str(newp)
                hit = True
        for rec in (self.lib or []):
            if _norm_path(Path(str(rec.get("src") or ""))) == old_key:
                rec["src"] = str(newp)
                rec["name"] = newp.name
                hit = True
        for box in (self.cfg.get("boxes") or []):
            vals = list(box.get("items") or [])
            box["items"] = [str(newp) if _norm_path(Path(str(x))) == old_key else x
                            for x in vals]
        # 排序表里那条旧标识也要换成新路径，否则顺序会掉到最后
        if not hit:
            self._lg("relink: 记录里没找到 %s" % old_key)
        old_uid = "p:" + old_key.lower()
        order = [str(x) for x in (self.cfg.get("order") or [])]
        new_uid = "p:" + _norm_path(newp).lower()
        if old_uid in order:
            self.cfg["order"] = [new_uid if x == old_uid else x for x in order]
        save_cfg(self.cfg)
        try:
            self._save_boxes()
        except Exception:                         # noqa: BLE001
            pass
        self.scan()
        self.refresh_all()
        self._lg("relink %s -> %s" % (old_key, new_uid))

    def _icon(self, item: Item):
        if item.icon is not None:
            return item.icon
        if item.system:
            img = system_icon(item.base, 32)
            item.icon = img                # None 时退回矢量线条图标
            return img
        key = str(item.path)
        if key not in self.icon_cache:
            try:
                self.icon_cache[key] = shell_icon(item.path, self.icon_size * 2)
            except Exception:                     # noqa: BLE001
                self.icon_cache[key] = None       # 路径不存在时退回线条图标
        item.icon = self.icon_cache[key]
        return item.icon

    def _scaled_icon(self, icon):
        """按当前图标尺寸缓存缩放结果，避免每帧都对同一张图做 LANCZOS。"""
        sz = self.icon_size
        key = (id(icon), sz)
        hit = self._scaled_cache.get(key)
        if hit is not None and hit[0] is icon:
            return hit[1]
        if len(self._scaled_cache) > 256:
            self._scaled_cache.clear()
        ic = icon.resize((sz, sz), Image.LANCZOS)
        self._scaled_cache[key] = (icon, ic)
        return ic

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
        """画底板：纯绘制，不抓屏（原因见模块里的 _make_base）。

        底板只跟窗口尺寸有关，尺寸没变就直接复用，重绘选中/滚动时不做任何事。
        """
        w, h = self._size()
        if w < 20 or h < 20 or Image is None:
            return
        if (not force and getattr(self, "_base", None) is not None
                and self._base.size == (w, h)):
            return
        self._base = _make_base(w, h, self.bg_mode, 14)

    def _matte_color(self):
        """内容层的底色：取底板中段那块颜色。

        主窗口靠 -transparentcolor 抠图，内容必须先画在一块「和底板同色」
        的底上再抠，否则字形抗锯齿会和色键混成洋红。底板就在正下方同色，
        所以文字边缘那一圈几乎看不出来。
        """
        b = self._base
        if b is None:
            return (22, 27, 34)
        try:
            rgb = b.convert("RGB")
            return tuple(rgb.getpixel((rgb.width // 2, min(rgb.height - 1, 60))))
        except Exception:                     # noqa: BLE001
            return (22, 27, 34)

    @staticmethod
    def _keyout(img, matte, keep_top=0):
        """把等于底色的像素换成色键，别的（字、图标、阴影）原样留着。

        色键区域在 Windows 上是"点得到底"的：鼠标会穿过去落到下面的窗口
        或桌面，主窗口的 canvas 收不到事件。所以面板顶部那条标题栏（放大
        小、折叠、菜单、锁定这些按钮的位置，也是拖动面板的把手）必须保持
        不透明的实心底色，不能抠掉，否则按钮点不着、面板也拖不动。
        """
        if matte == KEY_COLOR:
            return img
        try:
            flat = Image.new("RGB", img.size, matte)
            diff = ImageChops.difference(img, flat).convert("L")
            mask = diff.point(lambda v: 255 if v == 0 else 0)
            if keep_top > 0:
                try:
                    ImageDraw.Draw(mask).rectangle(
                        [0, 0, img.width, min(img.height, keep_top)], fill=0)
                except Exception:             # noqa: BLE001
                    pass
            img.paste(Image.new("RGB", img.size, KEY_COLOR), (0, 0), mask)
        except Exception:                     # noqa: BLE001
            pass
        return img

    def _text_hwnd(self) -> int:
        """文字层窗口的顶层句柄。"""
        if not getattr(self, "_textwin", None):
            return 0
        try:
            u = ctypes.windll.user32
            u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.GetAncestor.restype = ctypes.c_void_p
            return int(u.GetAncestor(self._textwin.winfo_id(), 2) or 0)
        except Exception:                     # noqa: BLE001
            return 0

    def _style_textwin(self) -> None:
        """文字层只负责显字：不接鼠标、不进 Alt+Tab、不抢焦点。

        WS_EX_TRANSPARENT 是整套方案的关键：鼠标一律穿过去，落到底下那层
        主窗口的 canvas 上，所以点按钮、拖面板、双击跟单窗口时一模一样。
        """
        ht = self._text_hwnd()
        if not ht:
            return
        try:
            u = ctypes.windll.user32
            u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
            ex = u.GetWindowLongW(ht, -20) & 0xFFFFFFFF
            want = ex | 0x00000020 | 0x00000080 | 0x08000000
            if ex != want:
                u.SetWindowLongW(ht, -20, want)
        except Exception:                     # noqa: BLE001
            pass

    def _make_textwin(self) -> None:
        """文字/图标单独一层窗口，叠在主窗口上面。

        主窗口整窗 alpha，负责底板（连标题栏一起半透明）；文字层 alpha
        固定 1.0，只把字和图标那些像素画上去，其余用色键抠掉 —— 所以调
        透明度时底板整体变透、字一点不变，而鼠标全穿到下面那层去。
        """
        self._textwin = None
        self._textcv = None
        self._text_item = None
        self._textphoto = None
        try:
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            win.configure(bg=KEY_COLOR)
            cv = tk.Canvas(win, highlightthickness=0, bd=0, bg=KEY_COLOR)
            cv.pack(fill="both", expand=True)
            item = cv.create_image(0, 0, anchor="nw")
            win.update_idletasks()        # 真窗口建出来之后属性才算数
            try:
                win.attributes("-transparentcolor", KEY_COLOR)
            except Exception:                 # noqa: BLE001
                pass
            try:
                win.attributes("-alpha", 1.0)
            except Exception:                 # noqa: BLE001
                pass
            self._textwin, self._textcv, self._text_item = win, cv, item
            self._style_textwin()
        except Exception:                     # noqa: BLE001
            self._textwin = None

    def _show_bg(self, base) -> None:
        """底板贴在主窗口上 —— 这一层整窗 alpha，调透明度只动它。

        底板和窗口尺寸都没变时跳过重贴（draw() 里最贵的几步之一）。
        """
        try:
            w, h = self._size()
            if (getattr(self, "_bg_ref", None) is base
                    and getattr(self, "_bg_size", None) == (w, h)
                    and getattr(self, "_photo", None) is not None):
                return
            # clear 模式底板整张全透明。这时如果照旧拿 KEY_COLOR 打底，整窗
            # 都是色键色，鼠标会被全部放给下层窗口（按钮、拖动、双击统统没
            # 反应）；所以这种情况改用替身色打底，配合 1/255 的窗口 alpha，
            # 观感上依旧全透明，但整块面板都能命中。
            try:
                see_through = (base is None
                               or base.getchannel("A").getextrema()[1] == 0)
            except Exception:                 # noqa: BLE001
                see_through = base is None
            img = Image.new("RGB", (w, h),
                            _HIT_MATTE if see_through else KEY_COLOR)
            if base is not None:
                b = base if base.mode == "RGBA" else base.convert("RGBA")
                img.paste(b, (0, 0), b)
            self._blit(self.canvas, self._img_item, img, "_photo")
            self._bg_ref, self._bg_size = base, (w, h)
        except Exception:                     # noqa: BLE001
            pass

    def _sync_textwin(self) -> None:
        """文字层跟着主窗口走：同位置同大小，紧贴主窗口上面一层。"""
        if not getattr(self, "_textwin", None):
            return
        try:
            w, h = self._size()
            x, y = self.root.winfo_rootx(), self.root.winfo_rooty()
            self._style_textwin()
            u = ctypes.windll.user32
            u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            u.GetAncestor.restype = ctypes.c_void_p
            u.GetWindow.restype = ctypes.c_void_p
            u.SetWindowPos.argtypes = [ctypes.c_void_p, ctypes.c_void_p, ctypes.c_int,
                                       ctypes.c_int, ctypes.c_int, ctypes.c_int,
                                       ctypes.c_uint]
            ht = self._text_hwnd()
            hr = int(u.GetAncestor(ctypes.c_void_p(self.root.winfo_id()), 2) or 0)
            if not ht or not hr:
                return
            # 只挪位置、不动层级
            u.SetWindowPos(ctypes.c_void_p(ht), None, x, y, w, h,
                           0x0004 | 0x0010)          # NOZORDER | NOACTIVATE
            # 把主窗口摆到文字层正下面（反着插，文字层就永远在上面）
            u.SetWindowPos(ctypes.c_void_p(hr), ctypes.c_void_p(ht), 0, 0, 0, 0,
                           0x0001 | 0x0002 | 0x0010)
            # 主窗口必须先带 WS_EX_LAYERED 样式，否则 SetLayeredWindowAttributes
            # 会静默失败、alpha 一直是 255 —— 这就是「每次打开透明度都恢复」的根因。
            # 拖一次滑块会好，是因为 set_opacity 里 Tk 的 -alpha 顺手把这个样式加上了。
            try:
                u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
                u.GetWindowLongW.restype = ctypes.c_long
                u.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.c_long]
                ex = u.GetWindowLongW(ctypes.c_void_p(hr), -20) & 0xFFFFFFFF
                if not ex & 0x00080000:
                    u.SetWindowLongW(ctypes.c_void_p(hr), -20, ex | 0x00080000)
            except Exception:                 # noqa: BLE001
                pass
            # 透明度直接用 Win32 设：Tk 的 -alpha 和 -transparentcolor 一起用
            # 时会被互相覆盖，结果是 alpha 一直是 255（调了等于没调）
            try:
                u.SetLayeredWindowAttributes.argtypes = [
                    ctypes.c_void_p, ctypes.c_uint32, ctypes.c_ubyte, ctypes.c_uint32]
                rgb = int(KEY_COLOR[1:], 16)
                key = ((rgb & 0xFF) << 16) | (rgb & 0xFF00) | ((rgb >> 16) & 0xFF)
                opa = min(1.0, max(0.0, float(self.opacity)))
                try:
                    # 底板本来就全透明（clear 模式 / 透明度 0）时 alpha 只能留
                    # 1/255：再高就会把打底用的替身色显出来，变成「选了全透明
                    # 却透出一块黑底」。1/255 肉眼看不出来，但足以让窗口命中。
                    if (self._base is not None
                            and self._base.getchannel("A").getextrema()[1] == 0):
                        opa = 0.0
                except Exception:             # noqa: BLE001
                    pass
                # 绝不能是 0：整窗 alpha=0 会让鼠标穿透到下层窗口，面板
                # 看着还在、点哪儿都没反应（就是那个「假死」）
                a = max(1, int(round(opa * 255)))
                u.SetLayeredWindowAttributes(ctypes.c_void_p(hr), key, a, 0x3)
            except Exception:                 # noqa: BLE001
                pass
        except Exception:                     # noqa: BLE001
            pass

    def draw(self) -> None:
        if Image is None:
            return
        w, h = self._size()
        if self._base is None or self._base.size != (w, h):
            self.refresh_bg()
        if not self.collapsed:
            self.scroll = max(0, min(self._max_scroll(), self.scroll))
        base = self._base
        # 拆成两层：主窗口只放底板、整窗 alpha 负责半透明；文字和图标单独
        # 一层窗口，永远不透明、并且鼠标穿透。这样调透明度时整块面板（连
        # 标题栏一起）都变透，字一个像素都不变，而点击和拖动照旧有效。
        use_split = bool(getattr(self, "_textwin", None))
        if use_split:
            # 底板交给下面那个独立窗口，主窗口只负责内容（img 用不到，不建）
            self._show_bg(base)
            matte = self._matte_color()
            img = None
        else:
            matte = KEY_COLOR
            img = Image.new("RGB", (w, h), KEY_COLOR)
            if base is not None:
                b = base if base.mode == "RGBA" else base.convert("RGBA")
                img.paste(b, (0, 0), b)
        # 内容画在透明图层上再压回去：半透明选中条、字形抗锯齿都能正确
        # 和底色混合，而不是直接怼掉像素。
        top = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        d = ImageDraw.Draw(top, "RGBA")
        self.hits = []
        # 外描边：两种模式都有底板了，统一画一圈极淡的白边
        d.rounded_rectangle([0, 0, w - 1, h - 1], radius=14,
                            outline=(255, 255, 255, 34), width=1)

        # 顶部按钮：折叠 / 菜单 / 新建 / 锁定 / 切换视图
        # 标题优先：先保证标题至少能显示 4 个汉字，再用剩余宽度排按钮；
        # 5 个按钮最小 18px 仍放不下时，只保留「折叠 / 菜单」，其余收进「更多」，
        # 不再把按钮压到 12px（热区太小点不中）。
        title_min_right = 14 + 4 * 15          # 标题区右边界下限（4 个汉字）
        title_max_right = 120                  # 最多显示 7 个汉字
        right_pad = 14
        keys = ("fold", "menu", "add", "lock", "grid")
        bw, gap = 22, 6
        for cand, cg in ((22, 6), (20, 5)):
            total = len(keys) * cand + (len(keys) - 1) * cg
            if w - right_pad - total - 6 >= title_min_right:
                bw, gap = cand, cg
                break
        else:
            # 5 个按钮压到 20px 仍会挤掉标题 → 只留「折叠 / 菜单」，其余进「更多」
            keys = ("fold", "menu", "more")
            bw, gap = 22, 6
        bx = w - right_pad - bw
        btn_hits = []
        self._btn_rects = {}
        for key in keys:
            if self._hover_btn == key:
                # hover 反馈：8% 白底圆角块（比热区收一圈，不贴边）
                d.rounded_rectangle([bx - 2, 6, bx + bw - 2, 34], radius=6,
                                    fill=(255, 255, 255, 20))
            self._glyph(d, key, bx + max(0, (bw - 16) // 2), 12, 16)
            btn_hits.append((bx - 3, 3, bx + bw - 1, 37, "btn", key))
            self._btn_rects[key] = (bx, bw)
            bx -= bw + gap
        # 按钮命中区先进列表：和标题重叠时按钮优先
        self.hits.extend(btn_hits)

        title_px = self._fs(TITLE_TEXT_PX)
        title_font = _font(title_px, bold=True)
        left_edge = bx + gap              # 最左按钮的左边
        title_right = max(title_min_right, min(title_max_right, left_edge - 6))
        maxchars = max(4, int((title_right - 14) / max(8, title_px)))
        try:
            _asc, _desc = title_font.getmetrics()
            title_y = max(4, (HEADER_H - (_asc + _desc)) // 2)
        except Exception:                     # noqa: BLE001
            title_y = 10
        self._text(d, (14, title_y), self.title[:maxchars], title_font,
                   self._auto_fill(4, HEADER_H))
        self.hits.append((6, 6, title_right, 34, "title", None))

        # 右下角缩放手柄：三根斜线（锁定 / 折叠时不画，因为那时拉不动）
        if not self.collapsed and not self.locked:
            gx0, gy1 = w - 8, h - 8
            for i in range(3):
                off = i * 5
                d.line([gx0 - 13 + off, gy1, gx0, gy1 - 13 + off],
                       fill=(255, 255, 255, 105), width=1)

        if self.collapsed:
            self._finish(matte, use_split, img, top)
            return

        # 条目先画在一张透明图层上，最后只把标题栏以下的部分贴回去：
        # 滚到边上的时候图标会被裁掉，绝不会盖住标题和按钮。
        layer = Image.new("RGBA", (w, h), (0, 0, 0, 0))
        ld = ImageDraw.Draw(layer, "RGBA")

        if not self.items:
            self._draw_empty(ld, w, h)
            self._finish(matte, use_split, img, top, layer)
            return

        if self.view == "icon":
            self._draw_grid(ld, layer, w, h)
            self._finish(matte, use_split, img, top, layer)
            return

        y = HEADER_H + 2 - self.scroll
        bottom = h - 8
        row_px = self._fs(ROW_TEXT_PX)
        nfont = _font(row_px)
        text_right = w - ROW_PAD_R
        for item in self.items:
            if y + self.row_h < HEADER_H:
                y += self.row_h
                continue
            if y > bottom:
                break
            fill = self._auto_fill(y, y + self.row_h)
            dark_text = fill[0] < 128
            key = self._key(item)
            selected = self.sel_key is not None and key == self.sel_key
            hovered = (not selected) and self._hover_row == key
            lit = selected or hovered            # 悬停底与选中底同色，文字一起翻深
            if lit:
                fill = SEL_TEXT_DARK          # 白底上改深色字
            tx = 14 + self.icon_size + 10
            try:
                miss = item.path is not None and not item.path.exists()
            except OSError:
                miss = False
            label = (item.name + "（缺失）") if miss else item.name
            name = self._fit_name(label, nfont, max(24, text_right - tx), row_px)
            try:
                tw = nfont.getlength(name)
            except Exception:                 # noqa: BLE001
                tw = 0
            if lit:
                # 选中 / 悬停底只包住「图标 + 文字」，长度和内容一致
                right = max(tx + tw + 8, 14 + self.icon_size + 8)
                self._row_pill(ld, 8, y + 3, min(w - 10, right),
                               y + self.row_h - 3, lit, dark_text,
                               self._base_rgb(y + 3, y + self.row_h - 3))
            icon = self._icon(item)
            iy = y + (self.row_h - self.icon_size) // 2
            if icon is not None:
                ic = self._scaled_icon(icon)
                layer.alpha_composite(ic, (14, iy))
            else:
                self._sys_glyph(ld, item.base, 14, iy)
            self._text(ld, (tx, y + max(2, (self.row_h - row_px - 5) // 2)),
                       name, nfont,
                       (fill[0], fill[1], fill[2], 132) if miss else fill)
            self.hits.append((6, y, w - 8, y + self.row_h - 2, "row", item))
            y += self.row_h

        self._draw_scrollbar(ld, w, h)
        self._finish(matte, use_split, img, top, layer)

    def _over(self, img, top, layer=None):
        """把标题层和列表层压到底色上；列表层只贴标题栏以下。"""
        try:
            if top is not None:
                img.paste(top, (0, 0), top)
            if layer is not None:
                w, h = img.size
                part = layer.crop((0, HEADER_H, w, h))
                img.paste(part, (0, HEADER_H), part)
        except Exception:                     # noqa: BLE001
            pass
        return img

    def _row_pill(self, ld, x0, y0, x1, y1, selected: bool, dark_text: bool,
                  base=None) -> None:
        """选中 / 悬停底：只包住「图标 + 文字」的圆角块（不铺满整行、无强调条）。

        悬停与选中同色，鼠标划过就预览出选中后的样子。底色按 PILL_ALPHA 与背后
        画面混合成一层薄白雾 —— 比实心白更轻，深色字压在上面更清楚。
        base 是背后那块的平均色，缺省时退回实色。
        """
        if selected:
            bg = SEL_BG_WHITE
        else:
            bg = HOVER_BG_LIGHT if dark_text else HOVER_BG_DARK
        if base is not None:
            a = PILL_ALPHA
            bg = (int(bg[0] * a + base[0] * (1 - a)),
                  int(bg[1] * a + base[1] * (1 - a)),
                  int(bg[2] * a + base[2] * (1 - a)), 255)
        ld.rounded_rectangle([x0, y0, x1, y1], radius=6, fill=bg)

    def _fit_name(self, text: str, font, max_w: float, px: int) -> str:
        """按像素宽度截断加省略号（结果缓存，避免每帧反复测宽）。"""
        cache = self._name_cache
        ck = (text, px, int(max_w))
        hit = cache.get(ck)
        if hit is not None:
            return hit
        try:
            if font.getlength(text) <= max_w:
                out = text
            else:
                lo, hi = 0, len(text)
                while lo < hi:
                    mid = (lo + hi + 1) // 2
                    if font.getlength(text[:mid] + "…") <= max_w:
                        lo = mid
                    else:
                        hi = mid - 1
                out = (text[:lo].rstrip() + "…") if lo > 0 else "…"
        except Exception:                     # noqa: BLE001
            out = text
        if len(cache) >= 512:
            cache.clear()
        cache[ck] = out
        return out

    def _draw_empty(self, ld, w: int, h: int) -> None:
        """空状态：居中两行，告诉用户下一步能做什么。"""
        fill = self._auto_fill(HEADER_H, h)
        title_f = _font(self._fs(13), bold=True)
        hint_f = _font(self._fs(11))
        cy = HEADER_H + max(20, (h - HEADER_H) // 2 - 26)
        for text, font, yy, col in (
                ("这里还没有图标", title_f, cy, fill),
                ("把应用拖进来，退出时会放回桌面", hint_f, cy + max(20, self._fs(26)),
                 fill[:3] + (205,))):
            try:
                tw = font.getlength(text)
            except Exception:                 # noqa: BLE001
                tw = 0
            self._text(ld, (max(8, (w - tw) / 2), yy), text, font, col)

    def _draw_scrollbar(self, ld, w: int, h: int) -> None:
        """内容超出时在右侧画一条 4px 滚动指示条（不占热区，纯视觉提示）。"""
        max_sc = self._max_scroll()
        if max_sc <= 0:
            return
        if self.view == "icon":
            pad = 8
            cw = max(66, self.icon_size + 42)
            cols = max(3, (w - pad * 2) // cw)
            total = ((len(self.items) + cols - 1) // cols) * self._grid_cell_h()
        else:
            total = len(self.items) * self.row_h
        view = max(1, h - HEADER_H - 10)
        ty0, ty1 = HEADER_H + 6, h - 8
        th = max(1, ty1 - ty0)
        bar_h = max(24, min(th, int(th * view / max(1, total))))
        bar_y = ty0 + int((th - bar_h) * (self.scroll / max_sc))
        fill = self._auto_fill(ty0, ty1)
        # 色键透明下同样用实色：浅底灰蓝 / 深底浅灰蓝
        col = (194, 201, 212, 255) if fill[0] < 128 else (74, 85, 99, 255)
        ld.rounded_rectangle([w - 8, bar_y, w - 5, bar_y + bar_h], radius=2, fill=col)

    def _draw_grid(self, d, img, w: int, h: int) -> None:
        """大图标模式：一行若干个格子，图标在上、名字在下。"""
        pad = 8
        cell_w = max(66, self.icon_size + 42)
        cols = max(3, (w - pad * 2) // cell_w)
        cell_w = (w - pad * 2) // cols
        cell_h = self._grid_cell_h()
        top = HEADER_H + 2 - self.scroll
        grid_px = self._fs(GRID_TEXT_PX)
        font = _font(grid_px)
        for idx, item in enumerate(self.items):
            r, c = divmod(idx, cols)
            cx = pad + c * cell_w
            cy = top + r * cell_h
            if cy + cell_h < HEADER_H:
                continue
            if cy > h:
                break
            fill = self._auto_fill(cy, cy + cell_h)
            dark_text = fill[0] < 128
            key = self._key(item)
            selected = self.sel_key is not None and key == self.sel_key
            hovered = (not selected) and self._hover_row == key
            lit = selected or hovered            # 悬停底与选中底同色，文字一起翻深
            if lit:
                fill = SEL_TEXT_DARK          # 白底上改深色字
            name = self._fit_name(item.name, font, max(24, cell_w - 12), grid_px)
            try:
                tw = font.getlength(name)
            except Exception:                 # noqa: BLE001
                tw = 0
            iy = cy + 6
            if lit:
                # 只包住图标与名称本身，不铺满整个格子
                cw = max(self.icon_size, tw)
                px0 = cx + (cell_w - cw) / 2 - 6
                self._row_pill(d, px0, iy - 5, px0 + cw + 12,
                               iy + self.icon_size + 8 + 21, lit, dark_text,
                               self._base_rgb(iy - 5, iy + self.icon_size + 29))
            icon = self._icon(item)
            ix = cx + (cell_w - self.icon_size) // 2
            if icon is not None:
                ic = self._scaled_icon(icon)
                if img.mode == "RGBA":
                    img.alpha_composite(ic, (ix, iy))
                else:
                    img.paste(ic, (ix, iy), ic)
            else:
                self._sys_glyph(d, item.base, ix, iy)
            self._text(d, (cx + (cell_w - tw) / 2, iy + self.icon_size + 8),
                       name, font, fill)
            self.hits.append((cx + 2, cy + 2, cx + cell_w - 2, cy + cell_h - 4,
                              "row", item))
        self._draw_scrollbar(d, w, h)

    def _present(self, img) -> None:
        self._bg_ref = None              # _photo 会被内容覆盖，底板缓存作废
        if img.mode == "RGBA":
            # 回到 Tk 自绘：必须把透明区域填成色键色，否则 convert 会把它们
            # 变成黑色，-transparentcolor 就抠不掉了。
            rgb = Image.new("RGB", img.size, KEY_COLOR)
            rgb.paste(img, (0, 0), img)
        else:
            rgb = img
        self._blit(self.canvas, self._img_item, rgb, "_photo")

    def _present_text(self, img) -> None:
        """把内容层贴到文字窗口上（这个窗口永远不透明，鼠标穿过去）。"""
        self._blit(self._textcv, self._text_item, img, "_textphoto")

    def _put(self, img, use_split: bool) -> None:
        """分层模式：内容进文字层；单窗口模式：整张图直接贴主窗口。"""
        if use_split:
            self._present_text(img)
        else:
            self._present(img)

    @staticmethod
    def _content_rgba(top, layer=None):
        """标题层 + 列表层（只取标题栏以下）合成一张 RGBA。"""
        w, h = top.size
        out = top.copy()
        if layer is not None:
            try:
                full = Image.new("RGBA", (w, h), (0, 0, 0, 0))
                part = layer.crop((0, HEADER_H, w, h))
                full.paste(part, (0, HEADER_H))
                out = Image.alpha_composite(out, full)
            except Exception:                 # noqa: BLE001
                pass
        return out

    @staticmethod
    def _keyout_alpha(rgba, thr=96):
        """按 alpha 抠色键：够实的地方留原色，太淡的地方直接变透明。

        以前是按"和底色相同"来抠，于是图标、文字抗锯齿那一圈（字色与深
        底混合出来的暗色）全被当成内容留下了 —— 在半透明的壁纸上看就是
        一圈黑边。改成看 alpha，边缘干净的像素留下、渐隐的那圈抠掉，字和
        图标周围就干净了。
        """
        try:
            a = rgba.getchannel("A").point(lambda v: 255 if v >= thr else 0)
            rgb = Image.new("RGB", rgba.size, KEY_COLOR)
            rgb.paste(rgba.convert("RGB"), (0, 0), a)
            return rgb
        except Exception:                     # noqa: BLE001
            return Image.new("RGB", rgba.size, KEY_COLOR)

    def _finish(self, matte, use_split, img, top, layer=None) -> None:
        """画完了：分层模式走 alpha 抠图进文字层，否则照旧贴主窗口。"""
        if use_split:
            self._present_text(self._keyout_alpha(self._content_rgba(top, layer)))
        else:
            self._present(self._keyout(self._over(img, top, layer), matte))

    def _blit(self, cv, item, rgb, attr) -> None:
        if cv is None or item is None:
            return
        photo = getattr(self, attr, None)
        if photo is not None:
            try:
                if photo.width() == rgb.width and photo.height() == rgb.height:
                    photo.paste(rgb)          # 复用同一个 Tk 图像对象，省掉重建
                    return
            except Exception:                 # noqa: BLE001
                pass
        setattr(self, attr, ImageTk.PhotoImage(rgb))
        try:
            cv.itemconfigure(item, image=getattr(self, attr))
        except Exception:                     # noqa: BLE001
            pass

    def _text(self, d, xy, text, font, fill) -> None:
        """画一行带 1px 反色阴影的字；优先贴预渲染好的字形贴片（缓存复用）。"""
        if not text:
            return
        tile = _text_tile(text, font, fill)
        img = getattr(d, "_image", None)
        if tile is not None and img is not None and getattr(img, "mode", "") == "RGBA":
            try:
                img.alpha_composite(tile, (int(round(xy[0])) - 1, int(round(xy[1])) - 1))
                return
            except Exception:                 # noqa: BLE001
                pass
        x, y = xy
        # 背景几乎是透明的，字全靠这层反色阴影撑对比度
        dark_text = fill[0] < 128
        shade = (255, 255, 255, 150) if dark_text else (0, 0, 0, 215)
        d.text((x, y + 1), text, font=font, fill=shade)
        d.text((x, y), text, font=font, fill=fill)

    def _row_lum(self):
        """底板每一行的平均亮度（只算一次，底板换了才重算）。

        透明模式没有底板可言：这时如果按色键色算亮度，会得出「背景偏亮」
        的结论，于是把文字全画成深色——深色壁纸上就一片看不见。所以直接
        返回 None，让 _auto_fill 走「白色字 + 黑色阴影」的兜底。
        """
        base = self._base
        if base is None:
            return None
        cache = self._lum_cache
        if cache is not None and cache[0] is base:
            return cache[1]
        try:
            small = base.convert("RGB").resize((1, base.height), Image.BOX)
            lums = [0.299 * r + 0.587 * g + 0.114 * b
                    for (r, g, b) in small.getdata()]
        except Exception:                      # noqa: BLE001
            lums = None
        self._lum_cache = (base, lums)
        self._base_rgb_cache = {}          # 换了底板，取色缓存一起作废
        return lums

    def _base_rgb(self, y0: int, y1: int):
        """取这块区域背后画面的平均颜色，用来把选中底调成半透明白。"""
        key = (int(y0), int(y1))
        hit = self._base_rgb_cache.get(key)
        if hit is not None:
            return hit
        try:
            base = self._base
            if base is None:
                out = (40, 44, 50)
            else:
                a = max(0, key[0])
                b = min(base.height, key[1])
                if b <= a:
                    out = (40, 44, 50)
                else:
                    box = base.crop((0, a, min(80, base.width), b)).convert("RGB")
                    px = list(box.getdata())
                    n = len(px) or 1
                    out = tuple(sum(p[i] for p in px) // n for i in range(3))
        except Exception:                     # noqa: BLE001
            out = (40, 44, 50)
        if len(self._base_rgb_cache) > 256:
            self._base_rgb_cache.clear()
        self._base_rgb_cache[key] = out
        return out

    def _auto_fill(self, y0: int, y1: int):
        """按背后画面的明暗自动选白字或深色字，尽量不糊。"""
        try:
            base = self._base
            if base is None:
                return (255, 255, 255, 238)
            a = max(0, int(y0))
            b = min(base.height, int(y1))
            if b <= a:
                return (255, 255, 255, 238)
            lums = self._row_lum()
            if not lums:
                return (255, 255, 255, 238)
            lum = sum(lums[a:b]) / (b - a)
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
        elif key == "more":
            cy = y + s // 2
            for dx in (3, s // 2, s - 4):
                d.ellipse([x + dx - 1, cy - 1, x + dx + 2, cy + 2], fill=c)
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
        """打开图标对应的程序/文件。

        一律走 _start_external：先摘掉全局鼠标钩子，再交给后台线程启动。
        以前直接在 Tk 主线程 os.startfile，ShellExecute 卡住时钩子回调
        回不去，鼠标就跟着一起不动了。
        """
        if item.system:
            target = item.system
        elif item.path is not None:
            try:
                if not item.path.exists():
                    # 路径没了（盘符变了、程序挪走了）：别报一句"打开失败"就完事，
                    # 直接问要不要手动指个新位置。
                    if messagebox.askyesno(
                            APP_NAME,
                            "找不到这个文件：\n%s\n\n现在手动指定它的位置吗？"
                            % item.path, parent=self.root):
                        self.relink_item(item)
                    return
            except OSError:
                pass
            target = str(item.path)
        else:
            return

        def done(err) -> None:
            def show() -> None:
                if err is not None:
                    messagebox.showerror(APP_NAME, "打开失败：%s" % err,
                                         parent=self.root)
            try:
                self._after(0, show)
            except Exception:                  # noqa: BLE001
                pass

        _start_external(target, done)

    def _menu_run(self, cmd) -> None:
        self._close_menus()
        if cmd is not None:
            self._after(10, cmd)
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
        """全局低压鼠标钩子（进程级共享，见 _ClickHook）。"""
        _ClickHook.acquire()
        self._hook = _ClickHook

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
        """菜单开着时盯鼠标：点到菜单外就全部收起。

        这条轮询链是"点外面关菜单"的唯一推手，断一次菜单就再也关不掉
        （只能点某个选项）。所以整段都包在 try/finally 里：无论中途遇到
        什么异常（窗口刚好被销毁、钩子失效……），只要能续就续上，
        顺手在主线程把失效的钩子补装回来。
        """
        self._menu_poll_id = None
        if not self._menus:
            self._menu_poll_on = False
            return
        try:
            # 钩子没了（被外部程序启动摘过、被系统回收）：这里在主线程补装
            if not _ClickHook.ensure():
                pass
            # 共享钩子：每块面板各自按序号消费，互不"吃"掉对方的点击
            seq, pos = _ClickHook.snapshot()
            if seq != getattr(self, "_hook_seen", seq):
                self._hook_seen = seq
                px, py = pos
                if time.time() >= getattr(self, "_menu_grace", 0) and \
                        not self._inside_menus(px, py):
                    self._close_menus()
                    self._menu_closed()
            else:
                try:
                    if ctypes.windll.user32.GetAsyncKeyState(0x1B) & 0x8000:
                        self._close_menus()
                        self._menu_closed()
                except Exception:                  # noqa: BLE001
                    pass
        except Exception as exc:                   # noqa: BLE001
            self._lg("menu poll err %r" % (exc,))
        finally:
            if self._menus and not getattr(self, "_destroyed", False):
                self._menu_poll_on = True
                self._menu_poll_id = self._after(30, self._menu_poll)
            else:
                self._menu_poll_on = False

    def _popup(self, m, x: int, y: int) -> None:
        # 打开菜单这次点击本身也会被全局钩子记下来，位置还可能落在被挪回屏幕内的菜单外面，
        # 导致菜单刚出来就被自己关掉（点 ≡ 一闪而过）。所以只跳过本面板已发生的点击，
        # 并给一小段豁免期（不能清全局标志，否则会吞掉别的面板的点击）。
        self._hook_seen = _ClickHook.mark_seen()
        self._menu_grace = time.time() + 0.35
        _ClickHook.ensure()
        m.show(x, y)
        # 以"定时器 id 还在不在"判断轮询是否真在跑：只看 _menu_poll_on 的话，
        # 一旦链断过（旧 id 已消失但标志还是 True）就再也不会重启轮询。
        if not getattr(self, "_menu_poll_id", None):
            self._menu_poll_on = True
            self._menu_poll_id = self._after(60, self._menu_poll)

    def _menu_closed(self) -> None:
        """菜单收起后重画面板；等系统把文件操作做完再重扫一遍，避免残影。"""
        def go():
            try:
                self.draw()
            except Exception:                      # noqa: BLE001
                pass
        self._after(15, go)

        def rescan():
            # 原生菜单里的「删除 / 重命名 / 剪切」做完后，面板要跟着变，
            # 否则文件都没了图标还挂在上面，看着就是「删不掉」。
            try:
                self.scan()
                self.refresh_all()
            except Exception as exc:                # noqa: BLE001
                self._lg("rescan after menu err %r" % (exc,))
        self._after(600, rescan)

    def show_properties(self, item: Item) -> None:
        """调系统的“属性”对话框。"""
        target = item.path if item.path is not None else item.system
        if not target:
            return

        def done(err) -> None:
            def show() -> None:
                if err is not None:
                    messagebox.showerror(APP_NAME, "打不开属性：%s" % err,
                                         parent=self.root)
            try:
                self._after(0, show)
            except Exception:                  # noqa: BLE001
                pass

        _start_external(str(target), done, verb="properties")

    def item_menu(self, event, item: Item) -> None:
        # 自己的操作放前面，资源管理器那套收成一项：拖放会被系统挡掉
        # （程序以管理员运行时尤其如此），右键「收进助手」永远能走通。
        target = item.system if item.system else (str(item.path) if item.path else None)
        if item.system:
            # 此电脑／网络／回收站也是系统对象，路径是 ::{GUID}，照样弹原生菜单
            #（回收站会带「清空回收站」，网络会带「映射网络驱动器」）
            try:
                show_shell_menu(item.system, event.x_root, event.y_root,
                                extra=[("放到桌面（拖出面板同效）",
                                        lambda: self.set_sys_out(item.system, True)),
                                       ("刷新", self.refresh_all)])
                self._menu_closed()
                return
            except Exception:
                pass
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
        # 普通文件 / 快捷方式：直接弹资源管理器那套原生右键菜单（打开方式、发送到、
        # 剪切／复制、创建快捷方式、删除、重命名、属性、压缩／杀毒这些扩展项全都在），
        # 助手自己的操作追加在菜单末尾，样式仍是系统菜单。
        if item.path is not None:
            p = str(item.path)
            try:
                exists = item.path.exists()
            except OSError:
                exists = True
            if not exists:
                # 路径已经不在了：原生菜单里能做的都没意义，只给「查找路径」这一条
                m = _PopMenu(self)
                m.add_command(label="查找路径…（手动指定）",
                              command=lambda: self.relink_item(item))
                if self._is_imported(item):
                    m.add_command(label="从助手移除这一条",
                                  command=lambda: self.forget_imported(item))
                m.add_separator()
                m.add_command(label="刷新", command=self.refresh_all)
                self._popup(m, event.x_root, event.y_root)
                return
            extra = []
            if self.box is None:
                extra.append(("收进助手（桌面不再显示）",
                              lambda: self.absorb([p])))
            extra.append(("打开所在位置",
                          lambda: subprocess.Popen(["explorer", "/select," + p])))
            extra.append(("归类到", [(c, lambda c=c: self.set_cat(item, c))
                                     for c in CATS]))
            extra.append(("从助手隐藏（不删文件）", lambda: self.hide_item(item)))
            if self._is_imported(item):
                extra.append(("从助手移除这条导入项",
                              lambda: self.forget_imported(item)))
            extra.append(("重新指定路径…", lambda: self.relink_item(item)))
            # 菜单回调是在 TrackPopupMenuEx 的调用栈里跑的，这里直接弹对话框
            # 会把面板卡在模态状态（点哪儿都没反应）。所以先脱离这次点击，
            # 等菜单彻底收起再删。
            extra.append(("删除（移入回收站）",
                          lambda: self._after(30, lambda: self.recycle_item(item))))
            extra.append(("刷新", self.refresh_all))
            try:
                show_shell_menu(p, event.x_root, event.y_root, extra=extra)
                self._menu_closed()
                return
            except Exception:
                pass                         # 弹不出来就退回下面自绘菜单
        m = _PopMenu(self)
        m.add_command(label="打开", command=lambda: self.open_item(item))
        if item.path is not None:
            m.add_command(label="删除（移入回收站）",
                          command=lambda: self.recycle_item(item))
        if self.box is None and item.path is not None:
            m.add_command(label="收进助手（桌面不再显示）",
                          command=lambda: self.absorb([str(item.path)]),
                          state=("normal" if not self.locked else "disabled"))
        m.add_command(label="打开所在位置",
                      command=lambda: subprocess.Popen(
                          ["explorer", "/select," + str(item.path)]))
        m.add_command(label="属性", command=lambda: self.show_properties(item))
        m.add_command(label="重命名…", command=lambda: self.rename_item(item),
                      state=("normal" if not self.locked else "disabled"))
        if self.box is not None:
            m.add_separator()
            m.add_command(label="从这个收纳盒移除", command=lambda: self.box_remove(item))
            m.add_command(label="添加文件…", command=self.box_add_files)
            m.add_command(label="刷新", command=self.refresh_all)
            m.add_separator()
            m.add_command(label="解散收纳盒（东西放回桌面）",
                          command=lambda: self.dissolve_box(self.box))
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
        m.add_command(label=("收纳方式：改属性（文件不动）"
                             if self._lib_mode() == "attr"
                             else "收纳方式：搬移文件"),
                      command=self.toggle_lib_mode)
        m.add_command(label="全部放回桌面", command=self.release_all)
        m.add_command(label="刷新", command=self.refresh_all)
        self._popup(m, event.x_root, event.y_root)

    def toggle_lib_mode(self) -> None:
        """切换收进助手的办法：改属性（文件不动）/ 搬移文件。"""
        if self._lib_mode() == "attr":
            if not messagebox.askyesno(
                    APP_NAME,
                    "改成「搬移文件」？\n\n"
                    "以后收进助手会把文件搬进桌面下的 ~MStart收纳，"
                    "桌面图标同样消失，但文件换了位置。\n\n"
                    "默认的「改属性」是把文件留在桌面原位，只让它不显示。",
                    parent=self.root):
                return
            self.cfg["lib_mode"] = "move"
            save_cfg(self.cfg)
            messagebox.showinfo(APP_NAME, "已切换：收进助手时搬移文件。",
                                parent=self.root)
            return
        self.cfg["lib_mode"] = "attr"
        save_cfg(self.cfg)
        if desktop_reveals_hidden():
            messagebox.showinfo(
                APP_NAME,
                "已切换：改属性，文件不动。\n\n"
                "不过你同时开着「显示隐藏的文件」和「显示受保护的操作系统文件」，"
                "这两项都打开时，被收起的图标会在桌面上露出来。\n"
                "想藏干净，把其中一项关掉即可。",
                parent=self.root)
        else:
            messagebox.showinfo(APP_NAME,
                                "已切换：改属性。文件留在桌面原位，只是不再显示。",
                                parent=self.root)

    def stow_into(self, box: dict, item: "Item") -> None:
        """把桌面上的条目收进指定收纳盒：打标记隐藏，文件不动。"""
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
        bx = self.root.winfo_rootx() + self.root.winfo_width() + 24
        by = self.root.winfo_rooty()
        sw, _sh = _screen_box()
        if bx + 200 > sw - 4:                      # 右边放不下就摆到面板左侧
            bx = self.root.winfo_rootx() - 200 - 24
        bx, by = _fit_on_screen(bx, by, 200, 300)
        box = {"id": "main", "title": "收纳盒", "open": True, "items": [],
               "x": bx, "y": by, "w": 200, "h": 300}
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
                    if _is_lib_container(p):
                        continue          # 收纳目录本身不能被收走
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
        """只从助手面板里拿掉，桌面上的文件不动（要真删见 recycle_item）。"""
        if item.path is None:
            return
        self.hidden.add(_norm_path(item.path))
        self.cfg["hidden"] = sorted(self.hidden)
        save_cfg(self.cfg)
        self.scan()
        self.draw()

    def recycle_item(self, item: Item) -> None:
        """真删除：文件送进回收站，并从助手列表和记录里去掉。

        不再弹「确定删除吗」：能走到这里说明用户已经在右键菜单里点了删除，
        再拦一道既多余，又容易因为对话框跑到面板后面把整个助手卡成不响应。
        """
        if item.path is None:
            return
        ok, msg = recycle_path(item.path)
        if not ok:
            messagebox.showerror(APP_NAME, "删除失败：%s" % msg, parent=self.root)
            self._lg("recycle fail %r %s" % (str(item.path), msg))
            return
        key = _norm_path(item.path)
        self.hidden.add(key)
        self.cfg["hidden"] = sorted(self.hidden)
        try:
            self.lib = [r for r in self.lib
                        if _norm_path(r.get("src")) != key]
            self.cfg["lib"] = self.lib
        except Exception:                          # noqa: BLE001
            pass
        save_cfg(self.cfg)
        self.scan()
        self.refresh_all()
        refresh_shell()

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
    # ---------- 头部按钮悬停提示 ----------
    _BTN_TIPS = {
        "fold": ("收起", "展开"),
        "menu": ("菜单", "菜单"),
        "add": ("新建", "新建"),
        "lock": ("锁定位置", "解锁位置"),
        "grid": ("切换视图", "切换视图"),
        "more": ("更多", "更多"),
    }

    def _tip_text(self, key: str) -> str:
        pair = self._BTN_TIPS.get(key)
        if not pair:
            return ""
        if key == "fold":
            return pair[1] if self.collapsed else pair[0]
        if key == "lock":
            return pair[1] if self.locked else pair[0]
        return pair[0]

    def _schedule_tip(self, key: str) -> None:
        self._cancel_tip()
        self._tip_after = self._after(420, self._show_tip_for, key)

    def _cancel_tip(self) -> None:
        aid, self._tip_after = getattr(self, "_tip_after", None), None
        if aid is not None:
            try:
                self.root.after_cancel(aid)
            except Exception:                 # noqa: BLE001
                pass
        self._hide_tip()

    def _hide_tip(self) -> None:
        win, self._tip_win = getattr(self, "_tip_win", None), None
        if win is not None:
            try:
                win.destroy()
            except Exception:                 # noqa: BLE001
                pass

    def _show_tip_for(self, key: str) -> None:
        self._tip_after = None
        if getattr(self, "_hover_btn", None) != key or getattr(self, "_destroyed", False):
            return
        text = self._tip_text(key)
        rect = (getattr(self, "_btn_rects", {}) or {}).get(key)
        if not text or not rect:
            return
        self._hide_tip()
        try:
            win = tk.Toplevel(self.root)
            win.overrideredirect(True)
            try:
                win.attributes("-topmost", True)
            except Exception:                 # noqa: BLE001
                pass
            win.configure(bg="#3A414B")
            tk.Label(win, text=text, bg="#1E1E24", fg="#F2F3F5",
                     font=("Microsoft YaHei UI", 9), padx=8, pady=3).pack(padx=1, pady=1)
            win.update_idletasks()
            tw = win.winfo_reqwidth()
            bx, bw = rect
            x = self.root.winfo_rootx() + bx + bw // 2 - tw // 2
            y = self.root.winfo_rooty() + 40
            win.geometry("+%d+%d" % (x, y))
            self._tip_win = win
        except Exception:                     # noqa: BLE001
            self._tip_win = None

    def _more_menu(self, x: int, y: int) -> None:
        """窄面板「更多」：收纳折叠/菜单之外的新建、锁定、切换视图。"""
        m = _PopMenu(self)
        m.add_group("新建")
        m.add_command(label="收纳盒…", command=self.new_box,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="待办清单…", command=self.new_todo)
        m.add_separator()
        m.add_command(label=("解锁位置" if self.locked else "锁定位置"),
                      command=lambda: self.set_locked(not self.locked))
        m.add_command(label=("切换为列表" if self.view == "icon" else "切换为大图标"),
                      command=lambda: self.on_button("grid"))
        self._popup(m, x, y)

    def _menu_refresh(self) -> None:
        """菜单「刷新」：重扫桌面图标 + 重取背景。"""
        try:
            self.scan()
        except Exception:                     # noqa: BLE001
            pass
        self.refresh_all(True)

    def new_menu(self, x: int, y: int) -> None:
        m = _PopMenu(self)
        if self.box is not None:
            m.add_command(label="添加文件…", command=self.box_add_files)
            m.add_command(label="添加文件夹…", command=self.box_add_folder)
            m.add_command(label="重命名收纳盒…", command=self.rename_title,
                          state=("normal" if not self.locked else "disabled"))
            m.add_separator()
            m.add_command(label="关闭收纳盒", command=lambda: self.hide_box(self.box))
            m.add_command(label="解散收纳盒…", command=lambda: self.dissolve_box(self.box))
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
        m.add_command(label="打开爬虫…", command=self.open_crawler)
        boxes = list(self.cfg.get("boxes") or [])
        if boxes:
            m.add_separator()
            for b in boxes[:8]:
                title = b.get("title") or "收纳盒"
                if b.get("open"):
                    m.add_command(label="关闭收纳盒：%s" % title,
                                  command=lambda bb=b: self.hide_box(bb))
                else:
                    m.add_command(label="打开收纳盒：%s" % title,
                                  command=lambda bb=b: self.open_box(bb))
            dsub = _PopMenu(self)
            for _i, _b in enumerate(boxes[:12], 1):
                _nm = (str(_b.get("title") or "").strip() or "收纳盒")
                _cnt = len(_b.get("items") or [])
                # 同名盒子靠坐标区分，否则菜单里几条一模一样
                _pos = "%d,%d" % (int(_b.get("x") or 0), int(_b.get("y") or 0))
                dsub.add_command(
                    label="%d. %s　%s　%s" % (_i, _nm,
                                             ("%d 项" % _cnt) if _cnt else "空",
                                             _pos),
                    command=lambda bb=_b: self.dissolve_box(bb))
            m.add_cascade(label="解散收纳盒…", menu=dsub)
        names = list(self.todos.keys())
        if names:
            m.add_separator()
            for nm in names[:10]:
                w = self._todo_wins.get(nm)
                try:
                    alive = w is not None and w.winfo_exists()
                except Exception:                 # noqa: BLE001
                    alive = False
                if alive:
                    m.add_command(label="关闭待办清单：%s" % nm,
                                  command=lambda n=nm: self._close_todo(n))
                else:
                    m.add_command(label="打开待办清单：%s" % nm,
                                  command=lambda n=nm: self.open_todo(n))
            dsub2 = _PopMenu(self)
            for _i, _nm in enumerate(names[:12], 1):
                _cnt = len(self.todos.get(_nm) or [])
                dsub2.add_command(
                    label="%d. %s　%s" % (_i, _nm,
                                         ("%d 项" % _cnt) if _cnt else "空"),
                    command=lambda n=_nm: self.dissolve_todo(n))
            m.add_cascade(label="解散待办清单…", menu=dsub2)
        self._popup(m, x, y)

    def _selected_item(self):
        if not self.sel_key:
            return None
        for it in self.items:
            if self._key(it) == self.sel_key:
                return it
        return None

    # ---------- 收纳盒 ----------
    def _busy_rects(self) -> list:
        """眼下占着屏幕的面板：主面板、各收纳盒、信息栏。"""
        wins = [self.root]
        for store in (getattr(self, "_box_wins", {}),
                      getattr(self, "_info_wins", {})):
            try:
                for w in list(store.values()):
                    r = getattr(w, "root", None)
                    if r is not None:
                        wins.append(r)
            except Exception:                     # noqa: BLE001
                continue
        rects = []
        for r in wins:
            try:
                if not r.winfo_exists() or r.winfo_width() <= 1:
                    continue
                rects.append((r.winfo_rootx(), r.winfo_rooty(),
                              r.winfo_width(), r.winfo_height()))
            except Exception:                     # noqa: BLE001
                continue
        return rects

    def _find_free_spot(self, w: int, h: int) -> tuple:
        sw, sh = _screen_box()
        return _free_spot(sw, sh, w, h, self._busy_rects())

    def new_box(self) -> None:
        """新建一个收纳盒 = 再开一个桌面助手面板窗口。"""
        name = simpledialog.askstring(APP_NAME, "收纳盒名称：", initialvalue="收纳盒",
                                      parent=self.root)
        if not name or not name.strip():
            return
        w, h = 200, 280
        bx, by = self._find_free_spot(w, h)
        boxes = list(self.cfg.get("boxes") or [])
        box = {"id": "box%d" % int(time.time() * 1000),
               "title": name.strip(), "open": True, "items": [],
               "x": bx, "y": by, "w": w, "h": h,
               "locked": False}      # 新盒子一律不锁定，能直接拖
        boxes.append(box)
        self.cfg["boxes"] = boxes
        save_cfg(self.cfg)
        self.open_box(box)

    def hide_box(self, box: dict) -> None:
        """关闭收纳盒：只把窗口收掉，盒里的东西留着，下次「打开收纳盒」还在。"""
        wid = box.get("id")
        win = self._box_wins.pop(wid, None)
        if win is None and self.box is not None and self.box.get("id") == wid:
            win = self                     # 盒子窗口自己点「关闭」
        if win is not None:
            try:
                win._save_geom()
            except Exception:                     # noqa: BLE001
                pass
            try:
                win._destroyed = True
                win._cancel_afters()
                win._uninstall_click_hook()
            except Exception:                     # noqa: BLE001
                pass
            try:
                win.root.destroy()
            except Exception:                     # noqa: BLE001
                pass
        box["open"] = False
        try:
            self._save_boxes()
        except Exception:                         # noqa: BLE001
            pass
        try:
            self.refresh_all()
        except Exception:                         # noqa: BLE001
            pass

    def dissolve_box(self, box: dict) -> None:
        """解散收纳盒：里面的东西全部放回桌面，盒子记录一起删掉。"""
        if getattr(self, "_dissolving", False):
            return
        self._dissolving = True
        try:
            self._dissolve_now(box)
        finally:
            self._dissolving = False

    def _dissolve_now(self, box: dict) -> None:
        title = box.get("title") or "收纳盒"
        n = len(box.get("items") or [])
        _startup_log("dissolve 开始 id=%r title=%r items=%d" % (box.get("id"), title, n))
        # 不再弹确认框：主面板是无边框窗口，系统对话框挂上去常常不显示，
        # 界面却已经进入模态等待，看着就是"点了解散就卡死"。直接执行。
        self._lg("dissolve 直接执行，不确认")
        wid = box.get("id")
        # 刷新统一交给主面板：从盒子窗口里点解散时，这个实例马上就没了
        panel = self if self.box is None else (getattr(self, "parent", None) or self)
        win = self._box_wins.pop(wid, None)
        if win is None and self.box is not None and self.box.get("id") == wid:
            win = self
        if win is not None:
            try:
                win._destroyed = True
                win._cancel_afters()
                win._uninstall_click_hook()
            except Exception:                     # noqa: BLE001
                pass
            try:
                win.root.destroy()
            except Exception:                     # noqa: BLE001
                pass
        _startup_log("dissolve 窗口已关")
        moved = []
        try:
            moved = _restore_box_items(box, panel._desktop())
        except Exception as exc:                  # noqa: BLE001
            _startup_log("dissolve 搬回失败 %r" % (exc,))
        _startup_log("dissolve 搬回 %d 个" % len(moved))
        self.cfg["boxes"] = [b for b in (self.cfg.get("boxes") or [])
                             if b is not box and (wid is None or b.get("id") != wid)]
        try:
            panel._save_boxes()
        except Exception:                         # noqa: BLE001
            pass
        try:
            d = _box_dir(wid)
            if d.is_dir():
                shutil.rmtree(str(d), ignore_errors=True)
        except Exception:                         # noqa: BLE001
            pass
        if moved:
            try:
                panel._refresh_desktop_shell()
            except Exception:                     # noqa: BLE001
                pass
        _startup_log("dissolve 记录已删，准备刷新")
        # 刷新放到下一轮事件里做：确认框刚关时资源管理器可能还在处理文件，
        # 同一轮里重扫桌面容易互相等待。
        try:
            panel._after(80, panel.scan)
            panel._after(120, panel.refresh_all)
        except Exception:                         # noqa: BLE001
            pass
        _startup_log("dissolve 完成")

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
        """把东西收进盒子：桌面上的原文件打标记隐藏，文件不动。"""
        self._move_into_box(self.box, paths)
        self.scan()
        self.refresh_all()

    def _move_into_box(self, box: dict, paths) -> dict:
        """收进盒子：桌面根下的项目只打隐藏标记，文件留在原位。"""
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
                    if self._lib_mode() == "attr" and hide_on_desktop(src):
                        target = src                 # 属性法：文件一动都不动
                    else:
                        target = unique_path(root, src.stem, src.suffix)
                        shutil.move(str(src), str(target))
            except Exception:                     # noqa: BLE001
                target = src
            if str(target) not in items:
                items.append(str(target))
            # 进盒子就从别的盒子／助手主列表里摘掉，同一个应用只留一处
            self._forget_path_everywhere(target, keep_box=box)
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
            for files in self._drop.take_pending():
                try:
                    self.on_drop(files)
                except Exception as exc:          # noqa: BLE001
                    self._lg("on_drop err %r" % (exc,))
        finally:
            try:
                self._after(200, self._poll_drop)
            except Exception:
                pass

    def on_drop(self, files) -> None:
        """从资源管理器/桌面拖进来的文件：收进助手，桌面那份搬走。"""
        self._lg("on_drop %r" % (files,))
        if not files:
            return
        # 从桌面上把「此电脑 / 回收站 / 网络」拖进来时，拿到的是 ::{GUID}，
        # 不是文件路径；先挑出来单独收，剩下来的才按文件处理。
        sys_ids, plain = [], []
        for f in files:
            g = self._shell_guid(f)
            if g:
                if g not in sys_ids:
                    sys_ids.append(g)
            else:
                plain.append(f)
        if sys_ids and self.box is None:
            for g in sys_ids:
                try:
                    self.absorb_sys(g)
                except Exception as exc:          # noqa: BLE001
                    self._lg("absorb sys err %r" % (exc,))
        files = plain
        if not files:
            return
        try:
            if self.box is not None:
                self.box_add(files)
                return
            n = self.absorb(files, defer_delete=True, manual=True)
            self._lg("absorb -> %r" % (n,))
            if not n:
                messagebox.showinfo(APP_NAME, "这些项目已经在助手或不是有效文件。",
                                    parent=self.root)
                return
            # sel_key 的取值必须和 _key() 一致（都是文件名，不是全路径），
            # 否则拖完之后那一条永远选不中
            self.sel_key = Path(files[0]).name
            self.refresh_all()
            # 拖放刚结束这会儿，资源管理器还拿着源文件句柄，立刻删必然失败；
            # 等 600ms 再删，并允许重试几次。
            if self._pending_src:
                self._after(600, self._flush_pending_src)
        except Exception as exc:                  # noqa: BLE001
            messagebox.showerror(APP_NAME, "拖放处理失败：%s" % exc, parent=self.root)

    def _flush_pending_src(self) -> None:
        """收进助手已经不搬文件了，桌面源文件一个都不删，这里只负责刷新桌面。"""
        left = list(getattr(self, "_pending_src", []) or [])
        self._pending_src = []
        if left:
            self._lg("pending src cleared, no delete: %r" % (left,))
        self._refresh_desktop_shell()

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
        """从盒子拿出来：撤掉隐藏标记，桌面立刻显示（老数据先搬回桌面）。"""
        if self.box is None or item.path is None:
            return
        p = item.path
        orig = p
        root = self._box_root()
        desk = self._desktop()
        try:
            if (desk is not None and p.exists() and
                    str(p.parent).lower() == str(root).lower()):
                dst = unique_path(desk, p.stem, p.suffix)
                shutil.move(str(p), str(dst))
                p = dst
                self._refresh_desktop_shell()
        except Exception:                         # noqa: BLE001
            pass
        try:
            if p.exists():
                show_on_desktop(p)
        except Exception:                         # noqa: BLE001
            pass
        self.box["items"] = [x for x in (self.box.get("items") or [])
                             if Path(x) != orig]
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

    def _close_todo(self, name: str) -> None:
        """关掉待办清单窗口（清单本身和数据都留着，随时能再打开）。"""
        win = self._todo_wins.pop(name, None)
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except Exception:                         # noqa: BLE001
            pass
        try:
            self.forget_todo(name)
        except Exception:                         # noqa: BLE001
            pass

    def dissolve_todo(self, name: str) -> None:
        """解散待办清单：关掉窗口，清单和里面的事项一起删（不弹确认）。"""
        win = self._todo_wins.pop(name, None)
        try:
            if win is not None and win.winfo_exists():
                win.destroy()
        except Exception:                         # noqa: BLE001
            pass
        self.todos.pop(name, None)
        try:
            self.forget_todo(name)
        except Exception:                         # noqa: BLE001
            pass
        self._save_todos()

    def _save_todos(self) -> None:
        self.cfg["todos"] = self.todos
        save_cfg(self.cfg)

    # ---------- 待办提醒 ----------
    def warn_toast(self, text: str, sub: str = "") -> None:
        """右下角弹一条黄色提示（保存失败等），8 秒自己消失，点一下就关。

        提示而不是弹框：磁盘只读 / 写满属于"能继续用但设置保不住"，
        弹个确认框只会打断用户，说一句就够。
        """
        try:
            w, h = 300, 82 if sub else 66
            sw = self.root.winfo_screenwidth()
            sh = self.root.winfo_screenheight()
            alive = []
            for z in list(getattr(self, "_toasts", [])):
                try:
                    if z.winfo_exists():
                        alive.append(z)
                except Exception:                  # noqa: BLE001
                    pass
            self._toasts = alive
            n = len(alive)
            x = max(0, sw - w - 24)
            y = max(0, sh - 110 - n * (h + 10))
            t = tk.Toplevel(self.root)
            t.overrideredirect(True)
            try:
                t.attributes("-topmost", True)
            except Exception:                      # noqa: BLE001
                pass
            t.geometry("%dx%d+%d+%d" % (w, h, x, y))
            t.configure(bg="#241E12")
            tk.Frame(t, bg="#F5A623", height=3).pack(fill="x")
            tk.Label(t, text="⚠ 桌面助手", bg="#241E12", fg="#FFC46B",
                     font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=12, pady=(7, 0))
            tk.Label(t, text=(str(text)[:26] or "出错了"), bg="#241E12", fg="#FFFFFF",
                     font=("Microsoft YaHei UI", 10, "bold")).pack(anchor="w", padx=12)
            if sub:
                tk.Label(t, text=str(sub)[:36], bg="#241E12", fg="#C9B893",
                         font=("Microsoft YaHei UI", 8)).pack(anchor="w", padx=12)
            def close_toast():
                aid = getattr(t, "_bye_id", None)
                if aid is not None:
                    try:
                        t.after_cancel(aid)
                    except Exception:              # noqa: BLE001
                        pass
                    t._bye_id = None
                try:
                    t.destroy()
                except Exception:                  # noqa: BLE001
                    pass
            t.bind("<Button-1>", lambda _e: close_toast())
            self._toasts.append(t)
            t._bye_id = t.after(8000, close_toast)
        except Exception:                          # noqa: BLE001
            pass

    def _on_cfg_save_error(self, exc=None) -> None:
        """save_cfg 重试 3 次还失败时被回调（只回调一次，不刷屏）。"""
        try:
            self._lg("配置保存失败并已提示用户：%r" % (exc,))
        except Exception:                          # noqa: BLE001
            pass
        self.warn_toast("设置没能保存到磁盘", "检查 config 目录是否只读、磁盘是否已满")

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
            def close_toast():
                aid = getattr(t, "_bye_id", None)
                if aid is not None:
                    try:
                        t.after_cancel(aid)
                    except Exception:          # noqa: BLE001
                        pass
                    t._bye_id = None
                try:
                    t.destroy()
                except Exception:              # noqa: BLE001
                    pass
            t.bind("<Button-1>", lambda _e: close_toast())
            self._toasts.append(t)

            def bye():
                close_toast()
            t._bye_id = t.after(6000, bye)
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
            self._after(45000, self.todo_reminder_tick)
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
                "movie": (380, 470), "crawler": (300, 340)}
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
            spec["fx"] = ["fx_susdcny"]      # 默认带一条「美元/人民币」汇率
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

    def open_crawler(self) -> None:
        """打开爬虫：输入网址抓内容，按需求输出成一栏。"""
        CrawlDialog(self, self.root)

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
               "movie": MoviePanel, "crawler": CrawlPanel}.get(spec.get("kind"),
                                                               NewsPanel)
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

        # 新建：收纳盒 / 待办（桌面新建三件套收进级联，原功能不丢）
        m.add_group("新建")
        m.add_command(label="收纳盒…", command=self.new_box,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="待办清单…", command=self.new_todo)
        new_m = _PopMenu(self)
        new_m.add_command(label="新建文件夹", command=self.new_folder)
        new_m.add_command(label="新建文本文档", command=self.new_text)
        new_m.add_command(label="新建快捷方式…", command=self.new_shortcut)
        m.add_cascade(label="桌面上新建", menu=new_m,
                      state=("normal" if not self.locked else "disabled"))

        # 信息栏：新闻 / 股票 / 商品（已有就打开，没有就新建）
        m.add_separator()
        m.add_group("信息栏")
        labels = {"news": "新闻栏", "stock": "股票栏", "market": "商品栏"}
        creators = {"news": self.new_news_panel, "stock": self.new_stock_panel,
                    "market": self.new_market_panel}
        have = {}
        for pnl in (self.cfg.get("panels") or []):
            k = pnl.get("kind")
            if k in labels and k not in have:
                have[k] = pnl
        for k in ("news", "stock", "market"):
            if k in have:
                pnl = have[k]
                prefix = "（已打开）" if pnl.get("open") else "打开"
                m.add_command(
                    label="%s%s：%s" % (prefix, labels[k], pnl.get("title") or ""),
                    command=lambda pp=pnl: self.open_info(pp))
            else:
                m.add_command(label="新建%s…" % labels[k], command=creators[k])
        movie_pnl = None
        for pnl in (self.cfg.get("panels") or []):
            if pnl.get("kind") == "movie":
                movie_pnl = pnl
                break
        if movie_pnl is not None:
            prefix = "（已打开）" if movie_pnl.get("open") else "打开"
            m.add_command(label="%s影视栏：%s" % (prefix, movie_pnl.get("title") or ""),
                          command=lambda pp=movie_pnl: self.open_info(pp))
        else:
            m.add_command(label="打开影视栏", command=self.open_movie_panel)

        # 桌面图标
        m.add_separator()
        m.add_group("桌面图标")
        m.add_command(label="把桌面图标全部收进助手…", command=self.stow_all_lib,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="把桌面图标全部收进收纳盒…", command=self.stow_all_desktop,
                      state=("normal" if not self.locked else "disabled"))
        m.add_command(label="把此电脑/网络/回收站收回助手", command=self.take_sys_back)
        m.add_command(label="让桌面与助手保持一致（隐藏/恢复）",
                      command=lambda: self.reapply_sys_icons(quiet=False))
        m.add_command(label="恢复全部隐藏项", command=self.clear_hidden)
        m.add_separator()
        m.add_command(label="立即导入 Config.ini 设置（应用清单）",
                      command=self._import_config)

        # 面板
        m.add_separator()
        m.add_group("面板")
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
        m.add_command(label="透明度…（0-100）", command=self.ask_opacity)
        m.add_command(label="字体大小…（%d-%d%%）" % (FONT_SCALE_MIN, FONT_SCALE_MAX),
                      command=self.ask_font_scale)

        # 设置：原先平铺在菜单里的开关收进二级菜单
        set_m = _PopMenu(self)
        set_m.add_checkbutton(
            label="桌面图标只在助手里显示" + ("（已开启）" if self.hide_desk else ""),
            command=lambda: self.set_hide_desk(not self.hide_desk))
        set_m.add_checkbutton(label="开机自动启动" + ("（已开启）" if on else ""),
                              command=self.toggle_autostart)
        set_m.add_checkbutton(label="总在最前（浮在其他窗口之上）"
                                    + ("（已开启）" if self.cfg.get("always_on_top", False)
                                       else ""),
                              command=lambda: self.set_always_on_top(
                                  not bool(self.cfg.get("always_on_top", False))))
        set_m.add_checkbutton(label="固定位置（不可拖动/改名/缩放）",
                              command=lambda: self.set_locked(not self.locked))
        bg_m = _PopMenu(self)
        for label, mode in (("完全透明（只有文字图标）", "clear"),
                            ("毛玻璃底板", "glass")):
            bg_m.add_command(label=("✓ " if mode == self.bg_mode else "   ") + label,
                             command=lambda v=mode: self.set_bg_mode(v))
        set_m.add_cascade(label="背景", menu=bg_m)
        set_m.add_separator()
        set_m.add_command(label="重新取背景", command=self.refresh_all)
        set_m.add_command(label="清理抓取缓存…", command=self.clean_browser_cache_ui)

        # 底部固定三项：刷新 / 设置 / 全部放回桌面
        m.add_separator()
        m.add_command(label="刷新", command=self._menu_refresh)
        m.add_cascade(label="设置", menu=set_m)
        m.add_command(label="全部放回桌面", command=self.release_all)
        m.add_separator()
        m.add_command(label="关闭桌面助手", command=self.quit)
        self._popup(m, x, y)

    def clean_browser_cache_ui(self) -> None:
        """菜单入口：清抓取浏览器的网页缓存（不动登录态）。"""
        try:
            before = browser_cache_size()
        except Exception:                          # noqa: BLE001
            before = 0
        if before < 5 * 1024 * 1024:
            messagebox.showinfo(
                APP_NAME,
                "抓取缓存只有 %.0f MB，没什么可清的。" % (before / 1024 / 1024),
                parent=self.root)
            return
        if not messagebox.askyesno(
                APP_NAME,
                "会先关掉抓取用的浏览器窗口，再删除网页缓存。\n"
                "预计释放 %.0f MB。\n\n"
                "登录态和保存的密码都会保留，清完再抓还是登录着的。\n继续吗？"
                % (before / 1024 / 1024), parent=self.root):
            return
        self._lg("开始清理抓取缓存")
        try:
            freed, failed = clean_browser_cache()
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror(APP_NAME, "清理失败：%s" % exc, parent=self.root)
            self._lg("清理抓取缓存失败：%s" % exc)
            return
        msg = "已释放 %.1f MB。" % (freed / 1024 / 1024)
        if failed:
            msg += "\n有 %d 个文件正被占用没删掉，下次再清一次就行。" % len(failed)
        messagebox.showinfo(APP_NAME, msg, parent=self.root)
        self._lg("清理抓取缓存完成，释放 %.1f MB" % (freed / 1024 / 1024))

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
            # Tk 的 filetypes 是「空格分隔的通配符串」，分号只会被当成文件名的一部分
            filetypes=[("程序", "*.exe *.bat *.cmd *.msc"), ("所有文件", "*.*")])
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

    def toggle_autostart(self) -> None:
        on, _ = autostart_state()
        err = set_autostart(not on)
        if err:
            messagebox.showerror(APP_NAME, "写启动项失败：%s" % err, parent=self.root)
        else:
            # 用户亲手关掉就记住「不要再补」，否则下次启动的自检会把它加回来
            if on:
                self.cfg["autostart_off"] = True
            else:
                self.cfg.pop("autostart_off", None)
            try:
                save_cfg(self.cfg)
            except Exception:                      # noqa: BLE001
                pass

    def clear_hidden(self) -> None:
        self.hidden.clear()
        self.cfg["hidden"] = []
        save_cfg(self.cfg)
        self.scan()
        self.draw()

    def _recover_loose_libs(self) -> int:
        """兜底自检：收纳库里「没记录在案」的东西，一律放回桌面。

        记录（cfg.lib）丢了、配置被别处的旧版本覆盖过、老版本的 lib 目录
        还留着货，都会造成「库里有、桌面没有、面板也不显示」——东西明明在
        硬盘上，用户却以为丢了。这里不依赖配置，直接看目录。
        """
        moved = 0
        desk = self._desktop()
        if desk is None:
            return 0
        known = set()
        try:
            libp = lib_dir()
        except Exception:                         # noqa: BLE001
            libp = None
        for rec in self.lib:
            try:
                p = self._lib_path(rec)
                # 只有"文件还躺在收纳目录里"的记录才算库里的货；
                # 标记法下文件在桌面原位，不该拿它挡着库里的同名残留
                if libp is not None and str(p.parent).lower() == str(libp).lower():
                    known.add(p.name.lower())
            except Exception:                     # noqa: BLE001
                pass
        for d in [lib_dir()] + _legacy_lib_dirs():
            try:
                if not d.is_dir():
                    continue
                for p in list(d.iterdir()):
                    if p.name.lower() in known:
                        continue
                    target = unique_path(desk, p.stem if p.is_file() else p.name,
                                         p.suffix if p.is_file() else "")
                    try:
                        _move_path(p, target)
                        moved += 1
                    except Exception:             # noqa: BLE001
                        pass
            except Exception:                     # noqa: BLE001
                continue
        if moved:
            try:
                refresh_shell()
            except Exception:                     # noqa: BLE001
                pass
        return moved

    def _hide_lib_dir(self) -> None:
        """收纳文件夹打了隐藏属性就不显眼，但永远找得到。

        没有收纳过东西时不去创建它 —— 桌面上凭空空出一个文件夹，
        比不放这个东西更让人困惑。
        """
        try:
            d = lib_dir()
            if d.is_dir():
                set_hidden_attr(d, True)
        except Exception:                         # noqa: BLE001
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
        # 文字层是独立窗口，退出时必须一起收掉，否则会留下一个空壳
        try:
            if getattr(self, "_textwin", None) is not None:
                self._textwin.destroy()
                self._textwin = None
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
            self._destroyed = True
            self._cancel_afters()
            self._uninstall_click_hook()
            try:
                self.root.destroy()
            except Exception:                     # noqa: BLE001
                pass
            return

        # 主面板：不问、不等确认——关掉就把框里的东西全部还回桌面。
        # 记录（cfg["lib"] / boxes）保留，下次打开还会按记录表收回来。
        # 1) 所有收纳盒（含还开着的子窗口）
        for wid, win in list(getattr(self, "_box_wins", {}).items()):
            try:
                _restore_box_items(win.box, self._desktop())
            except Exception:                     # noqa: BLE001
                pass
            try:
                win._destroyed = True
                win._cancel_afters()
                win._uninstall_click_hook()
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

        # 2) 助手收着的桌面项目（拖进来的应用/文件）：图标还给桌面，
        #    名单留着——下次打开助手还是这一份，不弹框、不因为某项失败就中断。
        if self.lib:
            for rec in list(self.lib):
                try:
                    _release_record_quiet(rec)
                except Exception:                 # noqa: BLE001
                    pass
            self.cfg["lib"] = self.lib        # 记录全留，下次打开还是这一份
            self.lib = self.cfg["lib"]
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
            _clear_sys_icon_mark()          # 注册表已经还原，记号可以撤掉了
        except Exception:                         # noqa: BLE001
            pass
        # 释放已经走完：会话标记改回干净状态，下次启动不会再做一遍还原
        try:
            _session_write(False)
        except Exception:                         # noqa: BLE001
            pass
        # 5) 清掉子窗口、挂起的定时器和全局鼠标钩子，避免销毁后 Tcl 报失效命令
        for store in (getattr(self, "_todo_wins", {}), getattr(self, "_info_wins", {})):
            for w in list(store.values()):
                try:
                    w.destroy()
                except Exception:                 # noqa: BLE001
                    pass
            try:
                store.clear()
            except Exception:                     # noqa: BLE001
                pass
        for t in list(getattr(self, "_toasts", []) or []):
            try:
                aid = getattr(t, "_bye_id", None)
                if aid is not None:
                    t.after_cancel(aid)
            except Exception:                     # noqa: BLE001
                pass
            try:
                t.destroy()
            except Exception:                     # noqa: BLE001
                pass
        try:
            self._toasts = []
        except Exception:                         # noqa: BLE001
            pass
        try:
            self._hide_tip()
        except Exception:                         # noqa: BLE001
            pass
        try:
            self._close_menus()
        except Exception:                         # noqa: BLE001
            pass
        self._destroyed = True
        self._cancel_afters()
        try:
            if getattr(self, "_watcher", None) is not None:
                self._watcher.stop()
        except Exception:                         # noqa: BLE001
            pass
        self._uninstall_click_hook()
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
            try:
                self.root.update_idletasks()
                # 展开后的真实尺寸立刻写回，否则配置里一直记着 40，看着像"永远收起"
                self._save_geom()
            except Exception:                      # noqa: BLE001
                pass
        self._clamp_to_screen()
        self._after(1500, self._screen_guard)
        self._after(120, self.refresh_all)
        self.root.mainloop()

    def _clamp_to_screen(self) -> None:
        """把窗口夹到它所在显示器的可见区域内，防止上次位置在屏幕外「看不见」。"""
        try:
            self.root.update_idletasks()
        except Exception:                          # noqa: BLE001
            pass
        w, h = self._size()
        if w <= 1 or h <= 1:
            w = int(self.cfg.get("w") or 268)
            h = int(self.cfg.get("h") or 320)
        x, y = self.root.winfo_x(), self.root.winfo_y()
        nx, ny = _fit_on_screen(x, y, w, h)
        if (nx, ny) != (x, y):
            self.root.geometry("%+d%+d" % (nx, ny))

    def _screen_guard(self) -> None:
        """每隔几秒扫一次自己的窗口，跑到屏幕外的自动拉回来。

        拔副屏、改分辨率、拖拽时甩出边界都会造成"窗口还在但看不见"，
        这里兜底，免得用户只能改配置文件才能找回来。
        """
        wins = [self.root]
        for store in (self._box_wins, self._info_wins, self._todo_wins):
            try:
                for obj in list(store.values()):
                    wins.append(getattr(obj, "root", obj))
            except Exception:                      # noqa: BLE001
                pass
        for w in wins:
            try:
                if not w.winfo_exists() or not w.winfo_ismapped():
                    continue
                gx, gy = _fit_on_screen(w.winfo_x(), w.winfo_y(),
                                        w.winfo_width(), w.winfo_height())
                if (gx, gy) != (w.winfo_x(), w.winfo_y()):
                    w.geometry("+%d+%d" % (gx, gy))
            except Exception:                      # noqa: BLE001
                pass
        try:
            self._after(5000, self._screen_guard)
        except Exception:                          # noqa: BLE001
            pass


def _find_healthy_window() -> int:
    """找已在运行的正常面板窗口。

    判据以主窗口的私有标记为主：标题是用户能改的（改了就叫不出旧实例），
    面板折叠后只剩 40px 高（按尺寸判会被当成残窗），都会让单实例保护失效，
    于是又开出一个面板抢同一份配置。老版本没有标记时，退回「标题 + 接受
    拖放」那一组特征。
    """
    try:
        u = ctypes.windll.user32
        u.GetPropW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
        u.GetPropW.restype = ctypes.c_void_p
        u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
        u.GetWindowLongW.restype = ctypes.c_long
        found = []

        WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND,
                                         wintypes.LPARAM)

        def _cb(hwnd, _lp):
            if not u.IsWindowVisible(hwnd):
                return True
            try:
                marked = bool(u.GetPropW(hwnd, _PANEL_PROP))
            except Exception:                     # noqa: BLE001
                marked = False
            if not marked:
                # 老版本没有私有标记：标题 + 「接受拖放」扩展样式区分主窗口
                buf = ctypes.create_unicode_buffer(64)
                u.GetWindowTextW(hwnd, buf, 64)
                if buf.value != APP_NAME:
                    return True
                try:
                    if not (u.GetWindowLongW(hwnd, -20) & 0x10):
                        return True                # 底板：不算已有面板
                except Exception:                 # noqa: BLE001
                    return True
            r = wintypes.RECT()
            u.GetWindowRect(hwnd, ctypes.byref(r))
            w, h = r.right - r.left, r.bottom - r.top
            # 折叠状态只有 40px 高，不能按「太矮就是残窗」丢掉；1px 的空壳才丢
            if w < 120 or h < 24:
                return True
            # 拖到屏幕外面的窗口也算「没有」：否则光唤醒它，人还是看不见
            if not _on_screen(r.left, r.top, w, h):
                _startup_log("忽略屏幕外的旧窗口 %s" % ((r.left, r.top),))
                return True
            found.append(hwnd)
            return True

        u.EnumWindows(WNDENUMPROC(_cb), 0)
        return found[0] if found else 0
    except Exception:                             # noqa: BLE001
        return 0


def _wake_existing() -> None:
    """已有面板时把它叫到最前面。

    原来只 ShowWindow + SetForegroundWindow，但这两个在非前台进程里经常直接
    不生效（Windows 的前台锁），表现就是「点了桌面助手，什么都没发生」。
    先临时顶到最上层、再取消置顶，窗口就被带到最前了。
    """
    try:
        u = ctypes.windll.user32
        hwnd = _find_healthy_window()
        if not hwnd:
            return
        u.ShowWindow(hwnd, 9)                  # SW_RESTORE
        u.SetWindowPos(hwnd, -1, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
        u.SetWindowPos(hwnd, -2, 0, 0, 0, 0, 0x0001 | 0x0002 | 0x0040)
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
        u.SetFocus(hwnd)
    except Exception:
        pass


_BUILD_TAG = "menu-native-fhfix-20261217"


def _startup_log(msg: str) -> None:
    """启动恢复失败时留个痕，免得“面板打不开”查不到原因。"""
    try:
        if getattr(sys, "frozen", False):
            base = Path(sys.executable).parent
        else:
            base = CONFIG_DIR
        base.mkdir(parents=True, exist_ok=True)
        with open(base / "desktoplite-start.log", "a", encoding="utf-8") as f:
            f.write("[%s] cfg=%s %s file=%s tag=%s\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), CONFIG_DIR, msg,
                       globals().get("__file__"), _BUILD_TAG))
    except Exception:
        pass


_MUTEX_HANDLE = None


def _already_running() -> bool:
    """进程级单实例。互斥体比窗口枚举可靠：窗口还没建好时也能拦住。"""
    global _MUTEX_HANDLE
    try:
        k = ctypes.windll.kernel32
        k.CreateMutexW.restype = ctypes.c_void_p
        k.CreateMutexW.argtypes = [ctypes.c_void_p, ctypes.c_bool, ctypes.c_wchar_p]
        h = k.CreateMutexW(None, False, "Local\\VStartDesktopPanel")
        if not h:
            return False
        _MUTEX_HANDLE = h            # 一直握着，进程退出才释放
        return k.GetLastError() == 183        # ERROR_ALREADY_EXISTS
    except Exception:
        return False


# ---------------- 模态对话框 ----------------
_MODAL_PATCHED = False


def _install_modal_fix() -> None:
    """弹系统模态框（messagebox / simpledialog）前临时去掉 WS_EX_NOACTIVATE。

    面板是无边框 + NOACTIVATE 窗口（不抢焦点，点击才不丢第一下），可这种
    窗口弹 messagebox 时，对话框拿不到激活，经常跑到面板后面或者干脆不回
    来 —— 表现就是「点了一下，整个助手不动了」。以前只能在每个调用点手写
    一堆补丁，这里在 Tk 唯一的出口（Dialog.show）统一处理一次。
    """
    global _MODAL_PATCHED
    if _MODAL_PATCHED:
        return
    try:
        from tkinter import commondialog          # noqa: PLC0415
        orig = commondialog.Dialog.show
    except Exception:                             # noqa: BLE001
        return

    def show(self, **kw):
        hwnd, ex, u = 0, 0, None
        try:
            win = self.master
            if win is not None:
                u = ctypes.windll.user32
                u.GetAncestor.restype = ctypes.c_void_p
                u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
                hwnd = int(u.GetAncestor(ctypes.c_void_p(int(win.winfo_id())), 2))
                if hwnd:
                    u.GetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int]
                    u.GetWindowLongW.restype = ctypes.c_long
                    ex = u.GetWindowLongW(ctypes.c_void_p(hwnd), -20)
                    if ex & 0x08000000:           # WS_EX_NOACTIVATE
                        u.SetWindowLongW.argtypes = [ctypes.c_void_p, ctypes.c_int,
                                                     ctypes.c_long]
                        u.SetWindowLongW(ctypes.c_void_p(hwnd), -20,
                                         ex & ~0x08000000)
        except Exception:                         # noqa: BLE001
            hwnd = 0
        try:
            return orig(self, **kw)
        finally:
            if hwnd and ex & 0x08000000:
                try:
                    u.SetWindowLongW(ctypes.c_void_p(hwnd), -20, ex)
                except Exception:                 # noqa: BLE001
                    pass

    try:
        commondialog.Dialog.show = show
        _MODAL_PATCHED = True
    except Exception:                             # noqa: BLE001
        pass


def _install_tk_error_hook(root) -> None:
    """Tk 回调里的异常默认只打到 stderr（打包成无控制台程序就等于丢了）。

    这里改成写日志 + 记一份完整栈，界面上的异常才有据可查。
    """
    def _hook(exc_type, exc, tb):
        try:
            import traceback
            _log("Tk 回调异常 %s\n%s"
                 % (exc_type.__name__ if exc_type else "?",
                    "".join(traceback.format_exception(exc_type, exc, tb))))
        except Exception:                         # noqa: BLE001
            pass
    try:
        root.report_callback_exception = _hook
    except Exception:                             # noqa: BLE001
        pass


def main() -> int:
    # 主程序（MStart）发现助手上次没退干净时会用它来收尾：
    # 只把图标还给桌面，不建窗口、不抢互斥体，跑完立刻退出。
    if "--release" in sys.argv:
        try:
            n = release_leftovers("外部请求")
            try:
                (_log_dir() / "desktoplite.log").open("a", encoding="utf-8").write(
                    "%s [release] 外部请求释放 %d 项\n"
                    % (time.strftime("%Y-%m-%d %H:%M:%S"), n))
            except Exception:                      # noqa: BLE001
                pass
        except Exception:                          # noqa: BLE001
            pass
        return 0
    try:
        import atexit as _atexit
        # 被正常退出（包括未捕获异常）时把注册表里的系统图标还原，
        # 只有硬崩溃才轮到下次启动的 restore_sys_icons_if_marked 兜底
        _atexit.register(restore_sys_icons_atexit)
    except Exception:                             # noqa: BLE001
        pass
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        pass
    try:
        ctypes.windll.ole32.CoInitialize(None)
    except Exception:
        pass
    try:
        _install_modal_fix()
    except Exception:                             # noqa: BLE001
        pass
    if _already_running():
        # 已经有一个实例在跑：叫它出来，本进程立刻退出，绝不再建第二个面板
        # （两个面板抢同一份配置、互相压 Z 序，看着就是「假死」）
        if _find_healthy_window():
            _startup_log("已有实例（互斥体），唤醒后退出")
            _wake_existing()
            return 0
        _startup_log("互斥体在但没找到窗口，仍按新实例启动")
    if _find_healthy_window():
        _startup_log("已有窗口，唤醒后退出（本进程不建面板）")
        _wake_existing()
        return 0
    try:
        _startup_log("启动 pid=%d" % os.getpid())
        # 开机自启：没登记就补（用户手动关过的跳过），保证每次开机助手都在
        ensure_autostart()
        # 此电脑/网络/回收站：助手里有的就藏桌面（口径只看配置，不看上次退出怎么写的）
        try:
            if restore_sys_icons_if_marked():
                _startup_log("桌面系统图标已按助手名单隐藏")
            else:
                _startup_log("桌面系统图标全部显示（助手未接管）")
        except Exception as exc:                  # noqa: BLE001
            _startup_log("同步系统图标失败 %r" % (exc,))
        # 上次是崩溃 / 任务管理器结束 / 关机带走的？cfg["lib"] 里的条目还在，
        # 桌面图标却是藏着的——启动第一件事就是全部还给桌面。
        try:
            _n_left = release_leftovers("上次未释放")
            if _n_left:
                _startup_log("上次异常退出，已把 %d 项还回桌面" % _n_left)
        except Exception as exc:                  # noqa: BLE001
            _startup_log("还原上次条目失败 %r" % (exc,))
        # 被正常结束（含未捕获异常）时补一次释放：atexit 抓不到强杀，
        # 那种情况靠上面的启动还原兜底。
        try:
            import atexit as _atexit2
            _atexit2.register(release_now_quiet)
        except Exception:                          # noqa: BLE001
            pass
        try:
            import signal as _signal
            def _sig(_signum, _frame):
                try:
                    release_now_quiet()
                finally:
                    os._exit(0)
            for _s in (_signal.SIGTERM, _signal.SIGINT):
                try:
                    _signal.signal(_s, _sig)
                except Exception:                  # noqa: BLE001
                    pass
        except Exception:                          # noqa: BLE001
            pass
        try:                                   # 把以前遗留在屏幕外的抓取浏览器收回来
            _sweep_offscreen_browsers()
        except Exception:                      # noqa: BLE001
            pass
        panel = GlassPanel()
        _install_tk_error_hook(panel.root)
        set_cfg_err_hook(panel._on_cfg_save_error)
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

