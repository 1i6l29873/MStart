# -*- coding: utf-8 -*-
"""截图工具（内置小程序）。

功能：
  · 区域截图（拖拽框选，可多屏）
  · 全屏截图（所有显示器合并）
  · 窗口截图（隐藏本工具后抓当前前台窗口，按 DWM 真实边框裁剪）
  · 长截图（框选滚动区域，自动滚屏并把多屏拼成一张长图）
  · 固定区域截图（记住上一次的框选位置，下次一键再抓）
  · 延时截图（0/1/3/5 秒）
  · 标注编辑：矩形、椭圆、箭头、画笔、文字、马赛克，支持撤销
  · 保存 PNG/JPG、复制到剪贴板、Ctrl+Alt+A 全局热键

实现只用 ctypes + Pillow + tkinter，不依赖 pywin32。
配置保存在 config/screenshot.json。
"""
from __future__ import annotations

import ctypes
import ctypes.wintypes as wt
import datetime
import io
import json
import os
import queue
import sys
import threading
import time
import tkinter as tk
from pathlib import Path
from tkinter import colorchooser, filedialog, messagebox, simpledialog, ttk

from PIL import (Image, ImageChops, ImageDraw, ImageFont, ImageGrab,
                 ImageStat, ImageTk)

SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

MOD_ALT, MOD_CONTROL, MOD_SHIFT, MOD_NOREPEAT = 0x0001, 0x0002, 0x0004, 0x4000

MOD_WIN = 0x0008

# 依次尝试的全局热键，被占用就换下一个（QQ / 微信 / 豆包的截图都爱占 Ctrl+Alt+A）
HOTKEY_CANDIDATES = [
    ("Ctrl+Alt+X", MOD_CONTROL | MOD_ALT, ord("X")),
    ("Ctrl+Shift+X", MOD_CONTROL | MOD_SHIFT, ord("X")),
    ("Ctrl+Alt+Q", MOD_CONTROL | MOD_ALT, ord("Q")),
    ("Ctrl+Shift+A", MOD_CONTROL | MOD_SHIFT, ord("A")),
    ("Ctrl+Alt+S", MOD_CONTROL | MOD_ALT, ord("S")),
    ("Ctrl+Shift+S", MOD_CONTROL | MOD_SHIFT, ord("S")),
    ("Alt+Shift+S", MOD_ALT | MOD_SHIFT, ord("S")),
    ("Ctrl+Alt+P", MOD_CONTROL | MOD_ALT, ord("P")),
]
HOTKEYS = HOTKEY_CANDIDATES          # 兼容旧引用
# 默认不再用 Ctrl+Alt+A —— 360、QQ、微信的截图都抢这个组合，
# 抢不过就表现为"按了没反应"。想用 A 可以在界面里自己改。
DEFAULT_HOTKEY = "Ctrl+Alt+X"

# 单实例之间的唤醒信号（“把窗口拿出来”），由窗口所属进程自己 deiconify
SHOW_EVENT_NAME = "Local\\VStartScreenshot.Show.v1"

# 热键由常驻的主程序（VStart）持有：按下时主程序 SetEvent 这里，直接进框选。
# 这样“截图工具根本没打开”时全局热键照样能用——本工具点 X 是真退出，
# 热键跟着进程一起注销，只靠自己注册就必然出现“不开工具按了没反应”。
QUICK_EVENT_NAME = "Local\\VStartScreenshot.QuickShot.v1"

WH_KEYBOARD_LL = 13
WM_KEYDOWN, WM_SYSKEYDOWN = 0x0100, 0x0104


class _KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_void_p)]


def parse_hotkey(text):
    """把 "Ctrl+Alt+S" 解析成 (mods, vk)；写错了返回 None。"""
    s = str(text or "").replace(" ", "").replace("＋", "+").upper()
    parts = [p for p in s.split("+") if p]
    if not parts:
        return None
    mods, vk = 0, None
    for p in parts:
        if p in ("CTRL", "CONTROL", "CTRL"):
            mods |= MOD_CONTROL
        elif p in ("ALT", "MENU"):
            mods |= MOD_ALT
        elif p == "SHIFT":
            mods |= MOD_SHIFT
        elif p in ("WIN", "WINDOWS", "META"):
            mods |= MOD_WIN
        elif len(p) == 1 and ("A" <= p <= "Z" or "0" <= p <= "9"):
            vk = ord(p)
        elif p.startswith("F") and p[1:].isdigit() and 1 <= int(p[1:]) <= 24:
            vk = 0x70 + int(p[1:]) - 1
        else:
            return None
    if vk is None or mods == 0:
        return None
    return mods, vk


def hotkey_label(mods, vk):
    out = []
    if mods & MOD_CONTROL:
        out.append("Ctrl")
    if mods & MOD_ALT:
        out.append("Alt")
    if mods & MOD_SHIFT:
        out.append("Shift")
    if mods & MOD_WIN:
        out.append("Win")
    out.append(chr(vk) if 0x30 <= vk <= 0x5A else "F%d" % (vk - 0x70 + 1))
    return "+".join(out)
WM_HOTKEY, WM_QUIT = 0x0312, 0x0012
CF_DIB = 8
GMEM_MOVEABLE = 0x0002


# ---------------------------------------------------------------- 基础工具

def _dpi_aware() -> None:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def virtual_screen() -> tuple[int, int, int, int]:
    u = ctypes.windll.user32
    return (u.GetSystemMetrics(SM_XVIRTUALSCREEN), u.GetSystemMetrics(SM_YVIRTUALSCREEN),
            u.GetSystemMetrics(SM_CXVIRTUALSCREEN), u.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def _dbg(msg: str) -> None:
    if not os.environ.get("VSTART_SHOT_DEBUG"):
        return
    try:
        p = _cfg_path().parent / "shot_dbg.log"
        with open(p, "a", encoding="utf-8") as f:
            f.write(time.strftime("%H:%M:%S ") + msg + "\n")
    except Exception:
        pass


def grab_all() -> tuple[Image.Image, tuple[int, int]]:
    """抓整个虚拟桌面，返回 (图, 屏幕原点)。"""
    vx, vy, vw, vh = virtual_screen()
    try:
        img = ImageGrab.grab(bbox=(vx, vy, vx + vw, vy + vh), all_screens=True)
    except Exception as exc:
        _dbg("grab bbox failed: %r" % (exc,))
        img = ImageGrab.grab()
    if img.mode != "RGB":
        img = img.convert("RGB")
    _dbg("grab size=%s origin=%s extrema=%s" % (img.size, (vx, vy), img.getextrema()))
    return img, (vx, vy)


def _cfg_path() -> Path:
    import app_paths
    return Path(app_paths.config_dir()) / "screenshot.json"


def _default_dir() -> str:
    """默认保存到桌面（按系统的桌面真实路径，兼容 OneDrive 重定向）。"""
    try:
        buf = ctypes.create_unicode_buffer(260)
        if ctypes.windll.shell32.SHGetFolderPathW(None, 0x10, None, 0, buf) == 0 and buf.value:
            return buf.value
    except Exception:
        pass
    return str(Path(os.path.expanduser("~")) / "Desktop")


def load_cfg() -> dict:
    data = {"delay": 0, "edit": True, "copy": True, "save": True,
            "dir": _default_dir(), "hotkey": True, "rect": None}
    try:
        raw = json.loads(_cfg_path().read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            data.update({k: v for k, v in raw.items() if k in data})
    except Exception:
        pass
    if not data.get("dir"):
        data["dir"] = _default_dir()
    return data


def save_cfg(cfg: dict) -> None:
    try:
        p = _cfg_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:
        pass


def copy_image(img: Image.Image) -> bool:
    """把 PIL 图片写进 Windows 剪贴板（CF_DIB）。"""
    if img.mode != "RGB":
        img = img.convert("RGB")
    buf = io.BytesIO()
    img.save(buf, "BMP")
    data = buf.getvalue()[14:]  # 去掉 BMP 文件头，剩 DIB
    try:
        k32 = ctypes.windll.kernel32
        u32 = ctypes.windll.user32
        k32.GlobalAlloc.restype = wt.HGLOBAL
        k32.GlobalLock.restype = ctypes.c_void_p
        k32.GlobalLock.argtypes = [wt.HGLOBAL]
        h = k32.GlobalAlloc(GMEM_MOVEABLE, len(data))
        if not h:
            return False
        ptr = k32.GlobalLock(h)
        ctypes.memmove(ptr, data, len(data))
        k32.GlobalUnlock(h)
        if not u32.OpenClipboard(0):
            return False
        try:
            u32.EmptyClipboard()
            u32.SetClipboardData(CF_DIB, h)
        finally:
            u32.CloseClipboard()
        return True
    except Exception:
        return False


def foreground_rect() -> tuple[int, int, int, int] | None:
    """当前前台窗口的屏幕矩形（优先 DWM 真实边框）。"""
    return window_rect(ctypes.windll.user32.GetForegroundWindow())


def window_rect(hwnd) -> tuple[int, int, int, int] | None:
    """指定窗口的屏幕矩形；优先 DWM 真实边框（不含阴影）。"""
    if not hwnd:
        return None
    u = ctypes.windll.user32
    rect = wt.RECT()
    ok = False
    try:
        ok = ctypes.windll.dwmapi.DwmGetWindowAttribute(
            wt.HWND(hwnd), ctypes.c_uint(9), ctypes.byref(rect), ctypes.sizeof(rect)) == 0
    except Exception:
        ok = False
    if not ok:
        u.GetWindowRect(wt.HWND(hwnd), ctypes.byref(rect))
    x0, y0, x1, y1 = rect.left, rect.top, rect.right, rect.bottom
    if x1 - x0 < 30 or y1 - y0 < 30:
        return None
    return (x0, y0, x1, y1)


SKIP_TITLES = ("Program Manager", "Microsoft Text Input Application",
               "Windows 输入体验", "Default IME", "MSCTFIME UI")
SKIP_CLASSES = ("Progman", "WorkerW", "Shell_TrayWnd", "Windows.UI.Core.CoreWindow")


def window_class(hwnd) -> str:
    u = ctypes.windll.user32
    buf = ctypes.create_unicode_buffer(256)
    try:
        u.GetClassNameW(hwnd, buf, 256)
    except Exception:
        return ""
    return buf.value


def list_windows() -> list[tuple[int, str]]:
    """列出当前所有可见的、有标题的窗口（排除本进程和桌面/输入法这类假窗口）。"""
    u = ctypes.windll.user32
    own = os.getpid()
    found: list[tuple[int, str]] = []
    EnumProc = ctypes.WINFUNCTYPE(wt.BOOL, wt.HWND, wt.LPARAM)

    def _cb(hwnd, _lp):
        try:
            if not u.IsWindowVisible(hwnd):
                return True
            n = u.GetWindowTextLengthW(hwnd)
            if n <= 0:
                return True
            buf = ctypes.create_unicode_buffer(n + 1)
            u.GetWindowTextW(hwnd, buf, n + 1)
            title = buf.value.strip()
            if not title or title in SKIP_TITLES:
                return True
            if window_class(hwnd) in SKIP_CLASSES:
                return True
            pid = wt.DWORD()
            u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if int(pid.value) == own:
                return True
            if window_rect(hwnd) is None:
                return True
            found.append((int(hwnd), title))
        except Exception:
            pass
        return True

    try:
        u.EnumWindows(EnumProc(_cb), 0)
    except Exception:
        pass
    return found


class WindowPicker(tk.Toplevel):
    """列出所有窗口让用户挑一个，而不是盲截“最前面那个”。"""

    def __init__(self, master):
        super().__init__(master)
        self.title("选择要截取的窗口")
        self.result = None
        self.transient(master)
        self.geometry("460x360")
        self.resizable(False, False)
        body = tk.Frame(self, padx=10, pady=8)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="点选一个窗口，然后按「截取」（或直接双击）：",
                 anchor="w", fg="#555555",
                 font=("Microsoft YaHei UI", 9)).pack(fill="x", pady=(0, 4))
        wrap = tk.Frame(body)
        wrap.pack(fill="both", expand=True)
        self.lb = tk.Listbox(wrap, font=("Microsoft YaHei UI", 9), activestyle="none")
        sb = tk.Scrollbar(wrap, command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        bar = tk.Frame(self)
        bar.pack(fill="x", padx=10, pady=(0, 8))
        tk.Button(bar, text="刷新", width=8, command=self.reload).pack(side="left")
        tk.Button(bar, text="取消", width=8, command=self.destroy).pack(side="right")
        tk.Button(bar, text="截取", width=8, command=self._ok).pack(side="right", padx=6)
        self.lb.bind("<Double-Button-1>", lambda _e: self._ok())
        self.lb.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.wins: list[tuple[int, str]] = []
        self.reload()
        self.after(80, self._focus)

    def _focus(self):
        try:
            self.lift()
            self.focus_force()
            self.lb.focus_set()
        except Exception:
            pass

    def reload(self):
        self.lb.delete(0, "end")
        self.wins = list_windows()
        for _hwnd, title in self.wins:
            self.lb.insert("end", "  " + title[:70])
        if self.wins:
            self.lb.selection_set(0)
        else:
            self.lb.insert("end", "（没有找到可截取的窗口）")

    def _ok(self):
        se = self.lb.curselection()
        if not se or not self.wins:
            return
        i = se[0]
        if i >= len(self.wins):
            return
        self.result = self.wins[i]
        self.destroy()


MOUSEEVENTF_WHEEL = 0x0800
VK_ESCAPE = 0x1B


def settle_frame(rect, tries: int = 24, gap: float = 0.07) -> Image.Image:
    """等画面滚稳了再交回来：连续两次抓到的图完全一样才算这一帧到位。

    Chrome / Edge 的平滑滚动要持续几百毫秒，滚动途中抓帧会截到上下两屏
    半透明叠在一起的花屏，拼进长图就变成一段重影。
    """
    time.sleep(0.18)
    prev = None
    img = grab_rect(rect)
    for _ in range(tries):
        img = grab_rect(rect)
        sig = img.resize((32, 24)).convert("L").tobytes()
        if prev is not None and sig == prev:
            break
        prev = sig
        time.sleep(gap)
    return img


def grab_rect(rect) -> Image.Image:
    img = ImageGrab.grab(bbox=tuple(int(v) for v in rect), all_screens=True)
    return img.convert("RGB")


def target_window_at(x: int, y: int) -> int:
    """取光标下真正能接收鼠标/滚轮的窗口。

    桌面上常挂着全屏的「鼠标穿透」悬浮层（例如 360 的悬挂窗，窗口矩形铺满全屏、
    带 WS_EX_TRANSPARENT）。WindowFromPoint 会返回它，但它根本不吃滚轮，
    所以按 Z 序往下跳过这类窗口，再取根窗口。
    """
    u = ctypes.windll.user32
    hwnd = u.WindowFromPoint(wt.POINT(int(x), int(y)))
    guard = 0
    while hwnd and guard < 64:
        ex = u.GetWindowLongW(hwnd, -20)  # GWL_EXSTYLE
        if not (ex & 0x20):               # WS_EX_TRANSPARENT
            return u.GetAncestor(hwnd, 2) or hwnd  # GA_ROOT
        hwnd = u.GetWindow(hwnd, 2)       # GW_HWNDNEXT
        guard += 1
    return u.GetForegroundWindow() or 0


def focus_at(x: int, y: int) -> bool:
    """把光标下的窗口真正激活。

    Windows 只允许「前台进程」调用 SetForegroundWindow，面板是隐藏的、
    已经不算前台，所以要先 AttachThreadInput 借用前台线程的权限。
    """
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    target = target_window_at(x, y)
    if not target:
        return False
    if u.GetForegroundWindow() == target:
        return True
    tid_me = k.GetCurrentThreadId()
    fg = u.GetForegroundWindow()
    tid_fg = u.GetWindowThreadProcessId(fg, None) if fg else 0
    tid_t = u.GetWindowThreadProcessId(target, None)
    attached = []
    for tid in (tid_fg, tid_t):
        if tid and tid != tid_me:
            if u.AttachThreadInput(tid_me, tid, True):
                attached.append(tid)
    ok = False
    try:
        u.BringWindowToTop(target)
        ok = bool(u.SetForegroundWindow(target))
        u.SetFocus(target)
    except Exception:
        pass
    finally:
        for tid in attached:
            u.AttachThreadInput(tid_me, tid, False)
    return ok


def wheel_at(x: int, y: int, notches: int = 1) -> None:
    """向下滚动若干格。

    双保险：先发真实滚轮事件（走系统的真实命中测试，能自动穿过鼠标穿透层），
    再给命中的真实窗口补一条 WM_MOUSEWHEEL。
    """
    u = ctypes.windll.user32
    delta = int(notches) * -120
    try:
        u.mouse_event(MOUSEEVENTF_WHEEL, 0, 0, ctypes.c_ulong(delta & 0xFFFFFFFF), 0)
    except Exception:
        pass
    hwnd = target_window_at(x, y)
    if hwnd:
        u.PostMessageW(hwnd, 0x020A, (delta & 0xFFFF) << 16,
                       ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF))


def esc_pressed() -> bool:
    return bool(ctypes.windll.user32.GetAsyncKeyState(VK_ESCAPE) & 0x8000)


def _gray_cols(img: Image.Image, width: int = 200) -> Image.Image:
    """压窄列宽但保留行号，方便按行做匹配。"""
    return img.convert("L").resize((width, img.height), Image.BILINEAR)


def stitch(prev: Image.Image, frame: Image.Image, expected: int | None = None):
    """把新一屏拼到已拼图下方。

    返回 (新图, 本帧实际滚动像素)；找不到可靠重叠时返回 None。
    expected 是上一帧的滚动量，用来在重复图案里挑对位置。
    """
    if frame.width != prev.width or frame.height < 40:
        return None
    width = min(420, frame.width)
    pg = _gray_cols(prev, width)
    fg = _gray_cols(frame, width)

    for sh in (max(60, frame.height // 3), 110, 80, 56, 38):
        sh = min(sh, frame.height - 4)
        if prev.height <= sh + 4:
            continue
        top = fg.crop((0, 0, width, sh))
        hi = prev.height - sh
        if hi < 0:
            continue
        # 只在「画布底部一屏」范围内找重叠：往更上面找容易匹配到老内容，
        # 一匹配错就把已经拼过的段重复贴一遍。
        lo = 0
        if expected is not None:
            lo = max(0, prev.height - frame.height - 200)
        diffs = []
        for y in range(lo, hi + 1):
            diffs.append((y, ImageStat.Stat(ImageChops.difference(
                pg.crop((0, y, width, y + sh)), top)).mean[0]))
        best_d = min(d for _, d in diffs)
        if best_d > 3.0:
            continue
        near = [(y, d) for y, d in diffs if d <= best_d + 0.5]
        if expected:
            pool = [(y, d) for y, d in near if abs(y - expected) <= max(160, expected)]
            if pool:
                near = pool
        # 同等差异时取更靠下的位置（等于少重叠），避免把内容重复贴一遍
        best_y = min(near, key=lambda t: (round(t[1], 2), -t[0]))[0]
        # frame 的第 0 行对应 prev 的第 best_y 行，所以 prev 之后的新内容
        # 从 frame 的 (prev.height - best_y) 行开始
        cut = prev.height - best_y
        if cut < 12 or cut >= frame.height - 4:
            continue
        # 只信一条窄带容易错位，重叠够大时用整块重叠区复核一遍
        if 60 <= cut <= prev.height - 60:
            a = pg.crop((0, best_y, width, prev.height))
            b = fg.crop((0, 0, width, cut))
            if ImageStat.Stat(ImageChops.difference(a, b)).mean[0] > 8.0:
                continue
        out = Image.new("RGB", (prev.width, prev.height + frame.height - cut))
        out.paste(prev, (0, 0))
        out.paste(frame.crop((0, cut, frame.width, frame.height)), (0, prev.height))
        return out, best_y
    return None


def _font(size: int) -> ImageFont.ImageFont:
    for name in ("msyh.ttc", "msyhbd.ttc", "arial.ttf"):
        try:
            return ImageFont.truetype(name, size)
        except Exception:
            continue
    return ImageFont.load_default()


# ---------------------------------------------------------------- 区域框选

def _force_foreground(w: tk.Misc) -> None:
    """把窗口真正抢到前台并拿到键盘焦点（跨进程 / 从托盘热键唤出时必须用）。

    Tk 自己的 focus_force() 在"调用进程不是前台进程"时会被 Windows 忽略，
    表现为遮罩出来了但 Esc、右键都没反应。
    """
    try:
        u = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        u.GetAncestor.argtypes = [wt.HWND, ctypes.c_uint]
        u.GetAncestor.restype = wt.HWND
        u.SetForegroundWindow.argtypes = [wt.HWND]
        u.SetForegroundWindow.restype = wt.BOOL
        u.SetFocus.argtypes = [wt.HWND]
        u.BringWindowToTop.argtypes = [wt.HWND]
        u.GetForegroundWindow.restype = wt.HWND
        u.GetWindowThreadProcessId.argtypes = [wt.HWND, ctypes.c_void_p]
        u.GetWindowThreadProcessId.restype = wt.DWORD
        u.AttachThreadInput.argtypes = [wt.DWORD, wt.DWORD, wt.BOOL]

        w.update_idletasks()
        hwnd = u.GetAncestor(int(w.winfo_id()), 2)      # GA_ROOT
        if not hwnd:
            return
        fg = u.GetForegroundWindow()
        tid_fg = u.GetWindowThreadProcessId(fg, None) if fg else 0
        tid_me = k32.GetCurrentThreadId()
        attached = False
        if tid_fg and tid_fg != tid_me:
            attached = bool(u.AttachThreadInput(tid_fg, tid_me, True))
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
        u.SetFocus(hwnd)
        if attached:
            u.AttachThreadInput(tid_fg, tid_me, False)
    except Exception:
        pass


class RegionOverlay:
    """全屏暗化遮罩，拖拽框选区域；松开即确认，Esc/右键取消。

    注意：从后台按热键唤出时，Windows 默认不让新窗口拿键盘焦点，
    结果就是遮罩铺满屏幕但 Esc / 右键都进不来，看起来像"卡死"。
    所以创建后必须用 AttachThreadInput + SetForegroundWindow 硬抢前台。
    """
    current = None      # 当前正在显示的框选层，供热键二次按下时取消

    def __init__(self, master: tk.Misc, img: Image.Image, origin: tuple[int, int],
                 on_done, preset: tuple[int, int, int, int] | None = None):
        self.img = img
        self.origin = origin
        self.on_done = on_done
        self.cancelled = True
        self.start: tuple[int, int] | None = None
        self.sel = None

        vx, vy, vw, vh = virtual_screen()
        self.top = tk.Toplevel(master)
        self.top.overrideredirect(True)
        self.top.geometry(f"{vw}x{vh}+{vx}+{vy}")
        self.top.attributes("-topmost", True)
        try:
            self.top.attributes("-alpha", 1.0)
        except Exception:
            pass
        self.top.configure(cursor="crosshair")
        self.canvas = tk.Canvas(self.top, width=vw, height=vh, highlightthickness=0,
                                bd=0, bg="#000000")
        self.canvas.pack()
        self.photo = ImageTk.PhotoImage(img)
        self.canvas.create_image(0, 0, anchor="nw", image=self.photo)

        # 四块暗化遮罩（用点阵模拟半透明，省性能）
        self.masks = [self.canvas.create_rectangle(0, 0, 0, 0, fill="#000000",
                                                   outline="", stipple="gray50")
                      for _ in range(4)]
        self.border = self.canvas.create_rectangle(0, 0, 0, 0, outline="#42A5F5",
                                                   width=2, state="hidden")
        self.info = self.canvas.create_text(0, 0, anchor="nw", text="", fill="#FFFFFF",
                                            font=("Microsoft YaHei UI", 11, "bold"),
                                            state="hidden")
        self.hint = self.canvas.create_text(
            vw // 2, 46, text="拖拽框选截图区域     Esc / 右键 取消",
            fill="#FFFFFF", font=("Microsoft YaHei UI", 13),
            tags="hint")

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.canvas.bind("<Button-3>", lambda e: self._cancel())
        self.top.bind("<Escape>", lambda e: self._cancel())
        self.top.focus_force()
        self.canvas.focus_set()
        _force_foreground(self.top)
        RegionOverlay.current = self
        self._dim(0, 0, vw, vh)

        if preset:
            self.top.after(60, lambda: self._apply_preset(preset))

    # -- 绘制
    def _dim(self, x0: int, y0: int, x1: int, y1: int) -> None:
        vx, vy, vw, vh = virtual_screen()
        boxes = [(0, 0, vw, max(0, y0)), (0, min(vh, y1), vw, vh),
                 (0, max(0, y0), max(0, x0), min(vh, y1)),
                 (min(vw, x1), max(0, y0), vw, min(vh, y1))]
        for item, box in zip(self.masks, boxes):
            if box[2] <= box[0] or box[3] <= box[1]:
                self.canvas.coords(item, 0, 0, 0, 0)
            else:
                self.canvas.coords(item, *box)

    def _apply_preset(self, rect) -> None:
        vx, vy, vw, vh = virtual_screen()
        x0, y0, x1, y1 = rect
        self._show(x0 - vx, y0 - vy, x1 - vx, y1 - vy)

    def _show(self, x0: int, y0: int, x1: int, y1: int) -> None:
        x0, x1 = sorted((x0, x1))
        y0, y1 = sorted((y0, y1))
        self.sel = (x0, y0, x1, y1)
        self._dim(x0, y0, x1, y1)
        self.canvas.coords(self.border, x0, y0, x1, y1)
        self.canvas.itemconfigure(self.border, state="normal")
        self.canvas.coords(self.info, x0 + 4, max(2, y0 - 22))
        self.canvas.itemconfigure(self.info, state="normal",
                                  text=f"{x1 - x0} × {y1 - y0}")
        self.canvas.itemconfigure(self.hint, state="hidden")

    # -- 事件
    def _press(self, event) -> None:
        self.start = (event.x, event.y)
        self.canvas.itemconfigure(self.hint, state="hidden")
        self._show(event.x, event.y, event.x, event.y)

    def _drag(self, event) -> None:
        if not self.start:
            return
        self._show(self.start[0], self.start[1], event.x, event.y)

    def _release(self, event) -> None:
        if not self.start:
            return
        x0, y0 = self.start
        x1, y1 = event.x, event.y
        self.start = None
        if abs(x1 - x0) < 4 or abs(y1 - y0) < 4:
            self._cancel()
            return
        self._finish()

    def _finish(self) -> None:
        if not self.sel:
            self._cancel()
            return
        x0, y0, x1, y1 = self.sel
        vx, vy, _, _ = virtual_screen()
        rect = (x0 + vx, y0 + vy, x1 + vx, y1 + vy)
        img = self.img.crop((x0, y0, x1, y1))
        self.cancelled = False
        self._destroy()
        self.on_done(img, rect)

    def _cancel(self) -> None:
        self.cancelled = True
        self._destroy()
        self.on_done(None, None)

    def _destroy(self) -> None:
        try:
            if RegionOverlay.current is self:
                RegionOverlay.current = None
        except Exception:
            pass
        try:
            self.top.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------- 标注编辑

TOOLS = [("rect", "矩形"), ("ellipse", "椭圆"), ("arrow", "箭头"),
         ("pen", "画笔"), ("text", "文字"), ("mosaic", "马赛克")]


class Editor:
    """标注窗口：直接把画笔触烤进 PIL 图，撤销用快照栈。"""

    def __init__(self, master: tk.Misc, img: Image.Image, on_done, cfg: dict):
        self.img = img
        self.orig = img.copy()
        self.on_done = on_done
        self.cfg = cfg
        self.tool = tk.StringVar(value="rect")
        self.color = (255, 64, 64)
        self.width = tk.IntVar(value=4)
        self.hist: list[Image.Image] = []
        self.pts: list[tuple[float, float]] = []
        self.start: tuple[float, float] | None = None
        self.preview = None
        self.done = False

        sw, sh = master.winfo_screenwidth(), master.winfo_screenheight()
        self.scale = min(1.0, (sw * 0.84) / img.width, (sh * 0.78) / img.height)
        self.dw = max(120, int(img.width * self.scale))
        self.dh = max(80, int(img.height * self.scale))

        self.top = tk.Toplevel(master)
        self.top.title("截图编辑")
        self.top.configure(bg="#2B2F36")
        self.top.attributes("-topmost", True)

        bar = tk.Frame(self.top, bg="#2B2F36")
        bar.pack(fill="x", padx=6, pady=(6, 2))
        for key, label in TOOLS:
            tk.Radiobutton(bar, text=label, value=key, variable=self.tool, indicatoron=False,
                           width=6, bd=0, relief="flat", bg="#3A4048", fg="#E9EDF2",
                           selectcolor="#42A5F5", activebackground="#4A515B",
                           activeforeground="#FFFFFF", font=("Microsoft YaHei UI", 9),
                           command=self._pick).pack(side="left", padx=2)
        tk.Button(bar, text="颜色", bd=0, bg="#3A4048", fg="#E9EDF2",
                  font=("Microsoft YaHei UI", 9), command=self._pick_color
                  ).pack(side="left", padx=(10, 2))
        self.swatch = tk.Label(bar, width=3, bg="#FF4040", relief="flat")
        self.swatch.pack(side="left")
        tk.Label(bar, text="粗细", bg="#2B2F36", fg="#C9D1DA",
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 2))
        tk.Spinbox(bar, from_=1, to=24, width=3, textvariable=self.width,
                   font=("Microsoft YaHei UI", 9)).pack(side="left")

        right = tk.Frame(self.top, bg="#2B2F36")
        right.pack(fill="x", padx=6, pady=(0, 6))
        tk.Button(right, text="撤销", bd=0, bg="#3A4048", fg="#E9EDF2",
                  font=("Microsoft YaHei UI", 9), command=self.undo).pack(side="left", padx=2)
        tk.Button(right, text="保存为…", bd=0, bg="#3A4048", fg="#E9EDF2",
                  font=("Microsoft YaHei UI", 9), command=self.save_as).pack(side="left", padx=2)
        tk.Button(right, text="复制", bd=0, bg="#3A4048", fg="#E9EDF2",
                  font=("Microsoft YaHei UI", 9), command=self.copy).pack(side="left", padx=2)
        tk.Button(right, text="完成", bd=0, bg="#42A5F5", fg="#FFFFFF",
                  font=("Microsoft YaHei UI", 9, "bold"),
                  command=self.finish).pack(side="right", padx=2)
        tk.Button(right, text="丢弃", bd=0, bg="#3A4048", fg="#E9EDF2",
                  font=("Microsoft YaHei UI", 9), command=self.cancel).pack(side="right", padx=2)
        self.status = tk.Label(right, text=f"{img.width}×{img.height}", bg="#2B2F36",
                               fg="#8F98A3", font=("Consolas", 9))
        self.status.pack(side="right", padx=8)

        self.canvas = tk.Canvas(self.top, width=self.dw, height=self.dh, bg="#111417",
                                highlightthickness=0, bd=0,
                                cursor="crosshair")
        self.canvas.pack(padx=6, pady=(0, 6))
        self._refresh()

        self.canvas.bind("<ButtonPress-1>", self._press)
        self.canvas.bind("<B1-Motion>", self._drag)
        self.canvas.bind("<ButtonRelease-1>", self._release)
        self.top.bind("<Escape>", lambda e: self.cancel())
        self.top.bind("<Control-z>", lambda e: self.undo())
        self.top.bind("<Control-s>", lambda e: self.save_as())
        self.top.bind("<Control-c>", lambda e: self.copy())
        self.top.protocol("WM_DELETE_WINDOW", self.cancel)
        self._place()
        self.top.focus_force()

    def _place(self) -> None:
        self.top.update_idletasks()
        w = self.top.winfo_reqwidth()
        h = self.top.winfo_reqheight()
        sx = (self.top.winfo_screenwidth() - w) // 2
        sy = max(20, (self.top.winfo_screenheight() - h) // 2)
        self.top.geometry(f"+{sx}+{sy}")

    def _pick(self) -> None:
        pass

    def _pick_color(self) -> None:
        rgb, _hex = colorchooser.askcolor(color="#%02X%02X%02X" % self.color,
                                          parent=self.top, title="选择颜色")
        if rgb:
            self.color = tuple(int(v) for v in rgb)
            self.swatch.configure(bg="#%02X%02X%02X" % self.color)

    # -- 显示
    def _refresh(self) -> None:
        disp = self.img if self.scale >= 1 else self.img.resize((self.dw, self.dh),
                                                               Image.LANCZOS)
        self.photo = ImageTk.PhotoImage(disp)
        if getattr(self, "_item", None) is None:
            self._item = self.canvas.create_image(0, 0, anchor="nw", image=self.photo)
        else:
            self.canvas.itemconfigure(self._item, image=self.photo)

    def _snap(self) -> None:
        self.hist.append(self.img.copy())
        del self.hist[:-12]

    def undo(self) -> None:
        if self.hist:
            self.img = self.hist.pop()
            self._refresh()

    # -- 坐标换算
    def _to_img(self, x: float, y: float) -> tuple[float, float]:
        return (x / self.scale, y / self.scale)

    def _press(self, event) -> None:
        if self.tool.get() == "text":
            self._text(event.x, event.y)
            return
        self.start = (event.x, event.y)
        self.pts = [(event.x, event.y)]
        self.preview = None

    def _drag(self, event) -> None:
        if self.start is None:
            return
        x0, y0 = self.start
        x1, y1 = event.x, event.y
        t = self.tool.get()
        if self.preview:
            self.canvas.delete(self.preview)
        col = "#%02X%02X%02X" % self.color
        if t == "rect":
            self.preview = self.canvas.create_rectangle(x0, y0, x1, y1, outline=col,
                                                        width=self.width.get())
        elif t == "ellipse":
            self.preview = self.canvas.create_oval(x0, y0, x1, y1, outline=col,
                                                   width=self.width.get())
        elif t == "arrow":
            self.preview = self.canvas.create_line(x0, y0, x1, y1, fill=col,
                                                   width=self.width.get(),
                                                   arrow="last", arrowshape=(14, 16, 5))
        elif t == "mosaic":
            self.preview = self.canvas.create_rectangle(x0, y0, x1, y1, outline="#FFFFFF",
                                                        dash=(4, 3))
        elif t == "pen":
            self.pts.append((x1, y1))
            self.preview = self.canvas.create_line(*[c for p in self.pts for c in p],
                                                   fill=col, width=self.width.get(),
                                                   capstyle="round", smooth=True)

    def _release(self, event) -> None:
        if self.start is None:
            return
        x0, y0 = self._to_img(*self.start)
        x1, y1 = self._to_img(event.x, event.y)
        t = self.tool.get()
        if abs(x1 - x0) < 2 and abs(y1 - y0) < 2:
            self.start = None
            self.canvas.delete(self.preview) if self.preview else None
            self.preview = None
            return
        self.start = None
        if self.preview:
            self.canvas.delete(self.preview)
            self.preview = None
        self._snap()
        d = ImageDraw.Draw(self.img)
        w = max(1, int(self.width.get() / max(self.scale, 0.01)))
        if t in ("rect", "ellipse"):
            box = [min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1)]
            (d.rectangle if t == "rect" else d.ellipse)(box, outline=self.color, width=w)
        elif t == "arrow":
            self._arrow(d, x0, y0, x1, y1, w)
        elif t == "pen":
            pts = [self._to_img(px, py) for px, py in self.pts] or [(x0, y0), (x1, y1)]
            d.line(pts, fill=self.color, width=w, joint="curve")
        elif t == "mosaic":
            self._mosaic(x0, y0, x1, y1)
        self._refresh()

    def _arrow(self, d: ImageDraw.ImageDraw, x0, y0, x1, y1, w: int) -> None:
        d.line([x0, y0, x1, y1], fill=self.color, width=w)
        ang = __import__("math").atan2(y1 - y0, x1 - x0)
        ln = max(12, 5 * w)
        import math
        for s in (+1, -1):
            a = ang + s * 0.42
            d.line([x1, y1, x1 - ln * math.cos(a), y1 - ln * math.sin(a)],
                   fill=self.color, width=w)

    def _mosaic(self, x0, y0, x1, y1) -> None:
        box = (int(min(x0, x1)), int(min(y0, y1)), int(max(x0, x1)), int(max(y0, y1)))
        if box[2] - box[0] < 2 or box[3] - box[1] < 2:
            return
        part = self.img.crop(box)
        k = max(2, 16)
        small = part.resize((max(1, part.width // k), max(1, part.height // k)),
                            Image.BILINEAR)
        self.img.paste(small.resize(part.size, Image.NEAREST), box)

    def _text(self, cx: float, cy: float) -> None:
        txt = simpledialog.askstring("文字标注", "输入要写上的文字：", parent=self.top)
        if not txt:
            return
        self._snap()
        x, y = self._to_img(cx, cy)
        f = _font(max(14, int(24 / max(self.scale, 0.01))))
        d = ImageDraw.Draw(self.img)
        d.multiline_text((x, y), txt, font=f, fill=self.color, spacing=4)
        self._refresh()

    # -- 输出
    def _name(self) -> str:
        return "截图_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + ".png"

    def save_as(self) -> None:
        directory = self.cfg.get("dir") or _default_dir()
        Path(directory).mkdir(parents=True, exist_ok=True)
        path = filedialog.asksaveasfilename(
            parent=self.top, title="保存截图", initialdir=directory,
            initialfile=self._name(), defaultextension=".png",
            filetypes=[("PNG 图片", "*.png"), ("JPEG 图片", "*.jpg"), ("BMP 图片", "*.bmp")])
        if not path:
            return
        try:
            self.img.save(path)
        except Exception as exc:
            messagebox.showerror("截图保存失败", str(exc), parent=self.top)
            return
        self.status.configure(text="已保存 " + Path(path).name)

    def copy(self) -> None:
        if copy_image(self.img):
            self.status.configure(text="已复制到剪贴板")
        else:
            self.status.configure(text="复制失败")

    def finish(self) -> None:
        self.done = True
        img = self.img.copy()
        self._destroy()
        self.on_done(img)

    def cancel(self) -> None:
        self.done = True
        self._destroy()
        self.on_done(None)

    def _destroy(self) -> None:
        try:
            self.top.destroy()
        except Exception:
            pass


# ---------------------------------------------------------------- 主窗口

class _Progress:
    """长截图时的小提示条，尽量放在选区外面避免被拍进去。"""

    def __init__(self, master: tk.Misc, rect, text: str):
        self.top = tk.Toplevel(master)
        self.top.overrideredirect(True)
        self.top.attributes("-topmost", True)
        self.lbl = tk.Label(self.top, text=text, bg="#1F2328", fg="#FFFFFF",
                            font=("Microsoft YaHei UI", 9), padx=10, pady=4)
        self.lbl.pack()
        vx, vy, vw, vh = virtual_screen()
        h = 30
        y = rect[3] + 8
        if y + h > vy + vh:
            y = rect[1] - h - 8
        if y < vy:
            y = vy + 4
        self.top.geometry(f"+{max(vx + 4, rect[0])}+{max(vy, y)}")

    def set(self, text: str) -> None:
        try:
            self.lbl.configure(text=text)
        except Exception:
            pass

    def close(self) -> None:
        try:
            self.top.destroy()
        except Exception:
            pass


class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_cfg()
        self.hot_q: queue.Queue[int] = queue.Queue()
        self.busy = False
        self.last_path = ""

        root.title("截图工具")
        root.configure(bg="#F3F4F6")
        root.geometry("452x402")
        root.resizable(False, False)

        head = tk.Frame(root, bg="#F3F4F6")
        head.pack(fill="x", padx=14, pady=(12, 4))
        tk.Label(head, text="截图工具", bg="#F3F4F6", fg="#1F2328",
                 font=("Microsoft YaHei UI", 13, "bold")).pack(side="left")
        self.hot_label = tk.Label(head, text="热键未启用", bg="#F3F4F6",
                                  fg="#7A828C", font=("Microsoft YaHei UI", 9))
        self.hot_label.pack(side="right")

        grid = tk.Frame(root, bg="#F3F4F6")
        grid.pack(fill="x", padx=12, pady=4)
        buttons = [("区域截图", "region", "拖拽框选任意区域"),
                   ("长截图", "long", "滚动页面自动拼接"),
                   ("全屏截图", "full", "抓取所有显示器"),
                   ("窗口截图", "window", "先选窗口再截"),
                   ("上次区域", "fixed", "重复上一次框选的位置"),
                   ("延时截图", "delay", "按设定的秒数延迟"),
                   ("截图文件夹", "open", "在资源管理器里打开保存位置")]
        for i, (label, key, hint) in enumerate(buttons):
            b = tk.Button(grid, text=label, bd=0, relief="flat", bg="#FFFFFF", fg="#1F2328",
                          font=("Microsoft YaHei UI", 10), height=2, cursor="hand2",
                          activebackground="#E8F1FC", command=lambda k=key: self.on_button(k))
            b.grid(row=i // 3, column=i % 3, sticky="nsew", padx=3, pady=3)
            grid.grid_columnconfigure(i % 3, weight=1)

        opts = tk.LabelFrame(root, text=" 选项 ", bg="#F3F4F6", fg="#454C55",
                             font=("Microsoft YaHei UI", 9), bd=1, relief="groove")
        opts.pack(fill="x", padx=12, pady=(8, 4))

        row1 = tk.Frame(opts, bg="#F3F4F6")
        row1.pack(fill="x", padx=8, pady=(8, 2))
        tk.Label(row1, text="延时", bg="#F3F4F6", fg="#454C55",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.delay = tk.IntVar(value=int(self.cfg.get("delay") or 0))
        ttk.Combobox(row1, textvariable=self.delay, values=(0, 1, 3, 5), width=4,
                     state="readonly").pack(side="left", padx=(4, 12))
        tk.Label(row1, text="秒", bg="#F3F4F6", fg="#7A828C",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")

        self.v_copy = tk.BooleanVar(value=bool(self.cfg.get("copy", True)))
        self.v_save = tk.BooleanVar(value=bool(self.cfg.get("save", True)))
        self.v_edit = tk.BooleanVar(value=bool(self.cfg.get("edit", True)))
        self.v_hot = tk.BooleanVar(value=bool(self.cfg.get("hotkey", True)))
        for var, text in ((self.v_copy, "复制到剪贴板"), (self.v_save, "自动保存文件"),
                          (self.v_edit, "截图后编辑标注")):
            tk.Checkbutton(row1, text=text, variable=var, bg="#F3F4F6", fg="#454C55",
                           activebackground="#F3F4F6", font=("Microsoft YaHei UI", 9),
                           command=self.persist).pack(side="left", padx=(0, 10))

        row2 = tk.Frame(opts, bg="#F3F4F6")
        row2.pack(fill="x", padx=8, pady=(2, 8))
        tk.Label(row2, text="保存目录", bg="#F3F4F6", fg="#454C55",
                 font=("Microsoft YaHei UI", 9)).pack(side="left")
        self.dir_var = tk.StringVar(value=self.cfg.get("dir") or _default_dir())
        tk.Entry(row2, textvariable=self.dir_var, font=("Microsoft YaHei UI", 9),
                 bd=1, relief="solid").pack(side="left", fill="x", expand=True, padx=6)
        tk.Button(row2, text="…", bd=0, bg="#E4E7EB", width=3,
                  command=self.browse).pack(side="left")

        # 热键统一在 VStart 的「设置热键」里管，这里只显示状态，不再给输入框
        hotrow = tk.Frame(opts, bg="#F3F4F6")
        hotrow.pack(fill="x", padx=8, pady=(0, 8))
        tk.Label(hotrow, text="热键在 VStart「设置热键」里改（找「截图」那条）",
                 bg="#F3F4F6", fg="#7A828C",
                 font=("Microsoft YaHei UI", 8)).pack(side="left")

        self.status = tk.Label(root, text="就绪", anchor="w", bg="#F3F4F6", fg="#7A828C",
                               font=("Microsoft YaHei UI", 9))

        sbar = tk.Frame(root, bg="#F3F4F6")
        sbar.pack(fill="x", padx=16, pady=(2, 10))
        self.status = tk.Label(sbar, text="就绪", anchor="w", bg="#F3F4F6", fg="#7A828C",
                               font=("Microsoft YaHei UI", 9))
        self.status.pack(side="left", fill="x", expand=True)
        tk.Button(sbar, text="退出程序", bd=0, bg="#E4E7EB", padx=8,
                  font=("Microsoft YaHei UI", 8),
                  command=self.quit_app).pack(side="right")

        # 任何选项改动都立刻落盘，下次打开就是上次的样子
        self.delay.trace_add("write", lambda *a: self.persist())
        self.dir_var.trace_add("write", lambda *a: self.persist())

        root.protocol("WM_DELETE_WINDOW", self.on_close)
        self._place()
        # 单实例之间的“请把窗口显示出来”信号：外部用 SetEvent 通知，
        # 由本进程自己 deiconify，避免外面直接 ShowWindow 把 Tk 窗口弄成一条细缝。
        self._wake = None
        self._quick = None
        try:
            k32 = ctypes.windll.kernel32
            k32.CreateEventW.restype = ctypes.c_void_p
            self._wake = k32.CreateEventW(None, False, False, SHOW_EVENT_NAME)
            self._quick = k32.CreateEventW(None, False, False, QUICK_EVENT_NAME)
        except Exception:
            self._wake = None
            self._quick = None
        # 由主程序托管热键时（VStart 用 --plugin 拉起本进程），自己别再抢注册：
        # 抢不到会退化成键盘钩子，一次按键被两边同时接住。
        _mk = os.environ.get("VSTART_HOTKEY_MANAGED")
        self._managed_hot = (__name__ != "__main__") if _mk is None else (_mk == "1")
        self._shot_mode = "--shot" in sys.argv[1:]
        if self.v_hot.get() and not self._managed_hot:
            self.start_hotkey()
        elif self._managed_hot:
            self.hot_label.configure(text="热键由 VStart 托管", fg="#1F7A3C")
            self.status.configure(text="就绪 · 热键在 VStart「设置热键」里，按一下即可框选")
        root.after(120, self._poll_hot)
        if not self._shot_mode:
            root.after(200, self._ensure_visible)
        root.after(400, self._poll_wake)
        root.after(100, self._poll_quick)

    def _ensure_visible(self) -> None:
        """把窗口恢复成正常大小。被任务栏/外部 ShowWindow 弄坏时自愈。"""
        try:
            self.root.deiconify()
            w = self.root.winfo_width()
            h = self.root.winfo_height()
            if w < 300 or h < 300:
                sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
                self.root.geometry("%dx%d+%d+%d" % (452, 402, (sw - 452) // 2, (sh - 402) // 2))
                self.root.update_idletasks()
            self.root.lift()
        except Exception:
            pass

    def _poll_wake(self) -> None:
        """等另一个实例喊“打开窗口”。"""
        try:
            if self._wake:
                k32 = ctypes.windll.kernel32
                k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
                if k32.WaitForSingleObject(self._wake, 0) == 0:
                    self._ensure_visible()
                    self.root.focus_force()
        except Exception:
            pass
        try:
            self.root.after(400, self._poll_wake)
        except Exception:
            pass

    def _poll_quick(self) -> None:
        """主程序按了全局热键会 SetEvent，这里接住直接进框选。"""
        try:
            if self._quick:
                k32 = ctypes.windll.kernel32
                k32.WaitForSingleObject.argtypes = [ctypes.c_void_p, wt.DWORD]
                if k32.WaitForSingleObject(self._quick, 0) == 0 and not self.busy:
                    try:
                        _force_foreground(self.root)
                    except Exception:
                        pass
                    self.start("region")
        except Exception:
            pass
        try:
            self.root.after(100, self._poll_quick)
        except Exception:
            pass

    def _place(self) -> None:
        self.root.update_idletasks()
        w, h = self.root.winfo_reqwidth(), self.root.winfo_reqheight()
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        self.root.geometry(f"{max(452, w)}x{max(402, h)}+{(sw - max(452, w)) // 2}+{(sh - max(402, h)) // 2}")

    # -- 配置
    def persist(self) -> None:
        self.cfg.update({"delay": int(self.delay.get()), "copy": self.v_copy.get(),
                         "save": self.v_save.get(), "edit": self.v_edit.get(),
                         "dir": self.dir_var.get(), "hotkey": self.v_hot.get()})
        save_cfg(self.cfg)

    def browse(self) -> None:
        d = filedialog.askdirectory(parent=self.root, initialdir=self.dir_var.get(),
                                    title="选择截图保存目录")
        if d:
            self.dir_var.set(d)
            self.persist()

    # -- 热键
    def start_hotkey(self) -> None:
        """注册全局热键。优先用用户自己填的组合，失败再按候选表逐个试。"""
        if getattr(self, "hot_thread", None) and self.hot_thread.is_alive():
            return

        def worker() -> None:
            u = ctypes.windll.user32
            k32 = ctypes.windll.kernel32
            msg = wt.MSG()
            # 先建消息队列，否则 RegisterHotKey 可能直接失败
            u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            self.hot_tid = k32.GetCurrentThreadId()
            got = None
            want = parse_hotkey(self.cfg.get("hotkey_key") or DEFAULT_HOTKEY)
            tries = []
            if want:
                tries.append((hotkey_label(*want), want[0], want[1]))
            for label, mods, vk in HOTKEY_CANDIDATES:
                if want and (mods, vk) == want:
                    continue
                tries.append((label, mods, vk))
            for i, (label, mods, vk) in enumerate(tries, start=1):
                if u.RegisterHotKey(None, i, mods | MOD_NOREPEAT, vk):
                    got = (i, label)
                    break
            if got is None:
                # 常见情况：上一个实例刚退出、或者刚切换过组合，系统还没放开，
                # 稍微等一下再试一轮，避免"点了应用却没生效"。
                time.sleep(0.4)
                for i, (label, mods, vk) in enumerate(tries, start=1):
                    if u.RegisterHotKey(None, i, mods | MOD_NOREPEAT, vk):
                        got = (i, label)
                        break

            # ---- 兜底：低级键盘钩子
            # RegisterHotKey 只是"排队要"这个组合，360/QQ/微信当年的截图热键
            # 抢到了注册权，或者用的是钩子方式拦键，我们就注册不上、或者注册上了
            # 却收不到 WM_HOTKEY。低级键盘钩子在更底层拿到每一次按键，
            # 所以哪怕注册失败，按用户设定的组合依然能唤醒截图。
            tmods, tvk = (want if want else (HOTKEY_CANDIDATES[0][1], HOTKEY_CANDIDATES[0][2]))
            tlabel = hotkey_label(tmods, tvk)
            last = [0.0]

            def _mods_ok() -> bool:
                def down(vk: int) -> bool:
                    return bool(u.GetAsyncKeyState(vk) & 0x8000)
                ctrl, alt, shift = down(0x11), down(0x12), down(0x10)
                win = down(0x5B) or down(0x5C)
                if bool(tmods & MOD_CONTROL) != ctrl:
                    return False
                if bool(tmods & MOD_ALT) != alt:
                    return False
                if bool(tmods & MOD_SHIFT) != shift:
                    return False
                if bool(tmods & MOD_WIN) != win:
                    return False
                return True

            hook_proc = None
            hook = None

            def _hook_cb(n_code, w_param, l_param):
                try:
                    if n_code == 0 and w_param in (WM_KEYDOWN, WM_SYSKEYDOWN):
                        kb = ctypes.cast(l_param, ctypes.POINTER(_KBDLLHOOKSTRUCT)).contents
                        if kb.vkCode == tvk and _mods_ok():
                            now = time.time()
                            if now - last[0] > 0.8:
                                last[0] = now
                                self.hot_q.put((2, tlabel))
                except Exception:
                    pass
                return u.CallNextHookEx(None, n_code, w_param, l_param)

            try:
                hook_proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int,
                                               wt.WPARAM, wt.LPARAM)(_hook_cb)
                hook = u.SetWindowsHookExW(WH_KEYBOARD_LL, hook_proc,
                                           k32.GetModuleHandleW(None), 0)
            except Exception:
                hook = None

            if got is None and not hook:
                self.hot_q.put((-1, ""))
                self.hot_tid = 0
                return
            label = got[1] if got else tlabel
            self.hot_q.put((1, label if got else (tlabel + "（钩子模式）")))
            hid = got[0] if got else None
            while True:
                r = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if r <= 0:
                    break
                if hid and msg.message == WM_HOTKEY and msg.wParam == hid:
                    self.hot_q.put((2, label))
            if hid:
                u.UnregisterHotKey(None, hid)
            if hook:
                u.UnhookWindowsHookEx(hook)
            self.hot_tid = 0

        self.hot_tid = 0
        self.hot_thread = threading.Thread(target=worker, daemon=True)
        self.hot_thread.start()

    def stop_hotkey(self) -> None:
        """真正注销热键：给消息循环发 WM_QUIT，线程自己 UnregisterHotKey。"""
        tid = getattr(self, "hot_tid", 0) or 0
        th = getattr(self, "hot_thread", None)
        if tid and th and th.is_alive():
            try:
                ctypes.windll.user32.PostThreadMessageW(tid, WM_QUIT, 0, 0)
            except Exception:
                pass
            th.join(timeout=1.0)
        self.hot_tid = 0

    def toggle_hotkey(self) -> None:
        self.persist()
        if self._managed_hot:
            # 从 VStart 打开时热键归 VStart 管，这里自己再注册就会一次按键触发两遍
            self.hot_label.configure(text="热键在 VStart「设置热键」里管理", fg="#1F7A3C")
            self.status.configure(text="热键由 VStart 管理：菜单「设置热键(&K)」里可以改组合或禁用")
            return
        if self.v_hot.get():
            self.stop_hotkey()
            self.hot_label.configure(text="正在注册热键…")
            self.start_hotkey()
        else:
            self.stop_hotkey()
            self.hot_label.configure(text="全局热键已关闭")
            self.status.configure(text="全局热键已关闭，可用按钮截图")

    def apply_hotkey_text(self) -> None:
        """热键已并入 VStart「设置热键」，本工具不再提供输入框。"""
        self.status.configure(text="热键在 VStart 菜单「设置热键(&K)」里改（找到「截图」那条）")

    def _poll_hot(self) -> None:
        try:
            while True:
                code, label = self.hot_q.get_nowait()
                if code == -1:
                    self.hot_label.configure(text="热键注册失败", fg="#C00000")
                    self.status.configure(
                        text="热键都被占用了：可能是另一个截图工具还在后台（去任务栏恢复它并点「退出程序」），"
                             "或者换个组合再点「应用」")
                elif code == 1:
                    self.hot_label.configure(text=f"全局热键 {label} ✓", fg="#1F7A3C")
                    # 记下真正生效的组合：主程序要按它来注册托管的全局热键
                    try:
                        if self.cfg.get("hotkey_label") != label:
                            self.cfg["hotkey_label"] = label
                            save_cfg(self.cfg)
                    except Exception:
                        pass
                    self.status.configure(
                        text=f"就绪 · 按 {label} 随时唤出框选（最小化后仍有效；关掉窗口＝退出）")
                elif code == 2:
                    # 注册热键与键盘钩子可能同时收到同一次按键，做个去抖
                    now = time.time()
                    if now - getattr(self, "_last_fire", 0.0) < 0.8:
                        continue
                    self._last_fire = now
                    if not self.busy:
                        # 热键是从后台按下的，得先把窗口抢到前台，
                        # 否则框选层可能弹在被挡住的程序后面，看起来像"没反应"
                        try:
                            self._ensure_visible()
                            _force_foreground(self.root)
                        except Exception:
                            pass
                        self.start("region")
                    elif RegionOverlay.current is not None:
                        # 框选层已经开着：再按一次热键等于取消，
                        # 这样即使键盘焦点被别的程序抢走也退得出来
                        try:
                            RegionOverlay.current._cancel()
                        except Exception:
                            pass
        except queue.Empty:
            pass
        self.root.after(120, self._poll_hot)

    # -- 动作
    def on_button(self, key: str) -> None:
        if key == "open":
            d = Path(self.dir_var.get() or _default_dir())
            d.mkdir(parents=True, exist_ok=True)
            os.startfile(str(d))  # noqa: S606
            return
        self.start(key)

    def start(self, mode: str) -> None:
        if self.busy:
            return
        self.busy = True
        self.persist()
        self.root.withdraw()
        delay = 0.0
        if mode == "delay":
            delay = max(1, int(self.delay.get() or 3))
        elif mode != "region":
            delay = float(self.delay.get() or 0)
        if mode == "long":
            delay = max(1.0, float(self.delay.get() or 0))
        self.root.after(int(delay * 1000) + 240, lambda: self._capture(mode))

    def _capture(self, mode: str) -> None:
        try:
            if mode == "window":
                self._pick_window()
                return
            vx, vy, vw, vh = virtual_screen()
            rect = None
            img, origin = grab_all()

            if mode == "full":
                self._deliver(img, (vx, vy, vx + vw, vy + vh))
                return
            if mode == "long":
                RegionOverlay(self.root, img, origin, self._on_long_region)
                return
            if mode == "fixed":
                saved = self.cfg.get("rect")
                if saved and len(saved) == 4:
                    x0, y0, x1, y1 = saved
                    box = (max(0, x0 - origin[0]), max(0, y0 - origin[1]),
                           min(img.width, x1 - origin[0]), min(img.height, y1 - origin[1]))
                    if box[2] - box[0] > 8 and box[3] - box[1] > 8:
                        self._deliver(img.crop(box), tuple(saved))
                        return
                    self._done(False, "上次的框选位置已经失效，请用「区域截图」重新框一次")
                    return
                self._done(False, "还没有框选记录：先用「区域截图」框一次，之后才能重复同一位置")
                return
            RegionOverlay(self.root, img, origin, self._on_region)
        except Exception as exc:
            self._done(False, f"截图失败：{exc}")

    def _pick_window(self) -> None:
        """先让用户挑窗口，再等选择框关掉后才抓图，免得把选择框自己截进去。"""
        try:
            self.root.deiconify()
            self.root.lift()
        except Exception:
            pass
        d = WindowPicker(self.root)
        self.root.wait_window(d)
        if not d.result:
            self._done(False, "已取消")
            return
        hwnd, title = d.result
        try:
            self.root.withdraw()
        except Exception:
            pass
        self.root.after(220, lambda: self._snap_window(hwnd, title))

    def _snap_window(self, hwnd, title: str) -> None:
        try:
            rect = window_rect(hwnd)
            if not rect:
                self._done(False, f"窗口已关闭或不可见：{title}")
                return
            img, origin = grab_all()
            x0, y0, x1, y1 = rect
            box = (max(0, x0 - origin[0]), max(0, y0 - origin[1]),
                   min(img.width, x1 - origin[0]), min(img.height, y1 - origin[1]))
            if box[2] - box[0] < 8 or box[3] - box[1] < 8:
                self._done(False, "窗口区域无效（可能最小化了）")
                return
            self._deliver(img.crop(box), (x0, y0, x1, y1))
        except Exception as exc:
            self._done(False, f"截图失败：{exc}")

    def _on_region(self, img, rect) -> None:
        if img is None:
            self._done(False, "已取消")
            return
        self.cfg["rect"] = list(rect)
        save_cfg(self.cfg)
        self._deliver(img, rect)

    # -- 长截图：框选区域 → 用户自己滚 → 双击屏幕收工
    def _on_long_region(self, img, rect) -> None:
        if img is None or not rect:
            self._done(False, "已取消")
            return
        self.long_rect = tuple(int(v) for v in rect)
        self.long_img = None
        self.long_sig = None
        self.long_fail = 0
        self.long_count = 0
        self.long_last_y = None
        self.btn_down = False
        self.click_time = 0.0
        self.click_pos = (0, 0)
        self.long_stop = threading.Event()
        # 面板已隐藏、遮罩已退出：屏幕交还用户，自己滚，滚到哪拼到哪。
        self.progress = _Progress(self.root, self.long_rect,
                                  "请用滚轮往下滚，双击屏幕完成 · Esc 取消")
        # 抓帧放后台线程：主线程必须空着，不然鼠标事件会被慢抓帧挤掉。
        self.long_thread = threading.Thread(target=self._long_worker, daemon=True)
        self.long_thread.start()
        self.root.after(260, self._long_poll)

    def _long_worker(self) -> None:
        """后台循环：一直抓帧，画面一变就尝试拼上去。"""
        try:
            frame = grab_rect(self.long_rect)
            self.long_img = frame
            self.long_sig = frame.resize((48, 36)).convert("L").tobytes()
            self.long_count = 1
            while not self.long_stop.is_set():
                time.sleep(0.09)
                frame = grab_rect(self.long_rect)
                sig = frame.resize((48, 36)).convert("L").tobytes()
                if sig == self.long_sig:
                    continue
                merged = stitch(self.long_img, frame, self.long_last_y)
                if merged is None:
                    self.long_fail += 1
                    if self.long_fail >= 8:   # 连续拼不上就把基准挪到当前帧
                        self.long_sig = sig
                        self.long_fail = 0
                else:
                    merged, self.long_last_y = merged
                    self.long_img = merged
                    self.long_sig = sig
                    self.long_count += 1
                    self.long_fail = 0
        except Exception:
            pass

    def _long_poll(self) -> None:
        """主线程 30ms 轮询：Esc 取消、双击完成、刷新提示。"""
        if self.long_stop.is_set():
            return
        if esc_pressed():
            self._long_finish("已取消" if self.long_img is None else "已停止（Esc）")
            return
        u = ctypes.windll.user32
        down = bool(u.GetAsyncKeyState(0x01) & 0x8000)
        if down and not self.btn_down:
            pt = wt.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            now = time.time()
            if (now - self.click_time < 0.80
                    and abs(pt.x - self.click_pos[0]) < 60
                    and abs(pt.y - self.click_pos[1]) < 60):
                if self.long_img is None:
                    self._done(False, "没有抓到内容")
                else:
                    self._long_finish("拼接完成")
                return
            self.click_time = now
            self.click_pos = (pt.x, pt.y)
        self.btn_down = down
        if self.progress and self.long_img is not None:
            self.progress.set(f"已拼 {self.long_count} 帧 · 高 "
                              f"{self.long_img.height}px · 双击屏幕完成")
        self.root.after(30, self._long_poll)

    def _long_finish(self, msg: str) -> None:
        ev = getattr(self, "long_stop", None)
        if ev is not None:
            ev.set()
            th = getattr(self, "long_thread", None)
            if th is not None and th.is_alive():
                th.join(timeout=1.5)
        if self.progress:
            self.progress.close()
            self.progress = None
        try:
            ctypes.windll.user32.SetCursorPos(self._cursor_backup.x, self._cursor_backup.y)
        except Exception:
            pass
        img = self.long_img
        self.long_img = None
        if img is None:
            self._done(False, "没有抓到内容")
            return
        self.status.configure(text=f"{msg} · 共 {img.height}px 高")
        self._deliver(img, self.long_rect)

    def _deliver(self, img: Image.Image, rect) -> None:
        if self.v_edit.get():
            Editor(self.root, img, self._after_edit, self.cfg)
            self.status.configure(text=f"已截取 {img.width}×{img.height}，正在标注")
            self.busy = False
            return
        self._output(img)

    def _after_edit(self, img) -> None:
        if img is None:
            self._done(False, "已取消")
            return
        self._output(img)

    def _output(self, img: Image.Image) -> None:
        msgs = []
        if self.v_save.get():
            directory = Path(self.dir_var.get() or _default_dir())
            try:
                directory.mkdir(parents=True, exist_ok=True)
                path = directory / ("截图_" + datetime.datetime.now().strftime("%Y%m%d_%H%M%S") + ".png")
                img.save(path)
                self.last_path = str(path)
                msgs.append("已保存 " + path.name)
            except Exception as exc:
                msgs.append(f"保存失败：{exc}")
        if self.v_copy.get():
            msgs.append("已复制到剪贴板" if copy_image(img) else "复制失败")
        self._done(True, " · ".join(msgs) or f"截取完成 {img.width}×{img.height}")

    def _done(self, ok: bool, text: str) -> None:
        self.busy = False
        self.persist()
        self._ensure_visible()
        self.status.configure(text=text)

    def on_close(self) -> None:
        """点 X = 退出程序，和普通软件一致。

        旧行为是「最小化到任务栏不退出」，本意是让热键继续挂着，但结果就是
        点了叉窗口消失、进程还在，用户认为「关不掉」。现在改成真退出：
        热键随进程注销，下次从 VStart 打开时按保存的配置自动重新注册。
        """
        _dbg("on-close")
        self.quit_app()

    def quit_app(self) -> None:
        _dbg("quit-app")
        try:
            self.persist()
        except Exception:
            pass
        try:
            self.stop_hotkey()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass
        # 兜底：Tk 偶尔会在 destroy 时卡在 grab / after 回调上，窗口没了进程还在。
        # 这里直接结束进程，保证「点 X = 退出」不会退化成“关不掉”。
        try:
            os._exit(0)
        except Exception:
            pass


def _take_single_instance():
    """只允许一个截图工具进程，否则第二个实例的热键注册不上（表现为热键时好时坏）。"""
    try:
        k32 = ctypes.windll.kernel32
        h = k32.CreateMutexW(None, False, "Local\\VStartScreenshot.SingleInstance.v1")
        if not h:
            return True, None
        if k32.GetLastError() == 183:        # ERROR_ALREADY_EXISTS
            return False, h
        return True, h
    except Exception:
        return True, None


def _activate_existing() -> None:
    """已有实例时把它的窗口叫到前台，而不是再开一个。

    关键：不能直接 ShowWindow——Tk 窗口被 iconify 之后由外部恢复，
    Tk 内部状态不知道，窗口会缩成一条细缝（16×28），看起来就是“打不开”。
    所以先给已有实例发唤醒事件，让它自己 deiconify。
    """
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenEventW.restype = ctypes.c_void_p
        k32.OpenEventW.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_wchar_p]
        k32.SetEvent.argtypes = [ctypes.c_void_p]
        k32.SetEvent.restype = ctypes.c_int
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.restype = ctypes.c_int
    except Exception:
        pass

    for _ in range(6):
        try:
            ev = ctypes.windll.kernel32.OpenEventW(0x0002, False, SHOW_EVENT_NAME)
        except Exception:
            ev = 0
        if ev:
            try:
                ctypes.windll.kernel32.SetEvent(ctypes.c_void_p(ev))
            except Exception:
                pass
            try:
                ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(ev))
            except Exception:
                pass
            return
        time.sleep(0.25)     # 对方可能刚启动，事件还没建出来

    # 事件这条路走不通时才退回 Win32 恢复
    try:
        u = ctypes.windll.user32
        hwnd = u.FindWindowW(None, "截图工具")
        if hwnd:
            u.ShowWindow(hwnd, 9)            # SW_RESTORE
            u.SetForegroundWindow(hwnd)
    except Exception:
        pass


def _exe_dir() -> str:
    """真实 exe 所在目录。

    打包后 sys.executable 可能指向 PyInstaller 的解包临时目录，拿它算路径
    会把日志写进随时会被删掉的 _MEIxxxx；GetModuleFileNameW 一定返回真身。
    """
    try:
        buf = ctypes.create_unicode_buffer(1024)
        ctypes.windll.kernel32.GetModuleFileNameW(None, buf, 1024)
        if buf.value:
            return os.path.dirname(buf.value)
    except Exception:
        pass
    return os.path.dirname(os.path.abspath(sys.executable))


def _dbg(tag: str) -> None:
    """把关键节点写进 config/logs/screenshot.log。

    打包成 exe 后没有控制台，窗口悄悄消失时无从查起，所以留个足迹。
    首选 config/logs；写不了就退到 exe 目录，保证一定留得下。
    """
    line = "%s [%s] pid=%d\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), tag, os.getpid())
    base = _exe_dir()
    paths = [os.path.join(base, "config", "logs", "screenshot.log"),
             os.path.join(base, "shot-debug.txt")]
    for p in paths:
        try:
            d = os.path.dirname(p)
            if d and not os.path.isdir(d):
                os.makedirs(d, exist_ok=True)
            with open(p, "a", encoding="utf-8") as f:
                f.write(line)
            return
        except Exception:
            continue


def main() -> int:
    _dbg("start")
    try:
        _dpi_aware()
        ok, _handle = _take_single_instance()
        if not ok:
            _dbg("already-running")
            _activate_existing()
            return 0
        root = tk.Tk()
        shot = "--shot" in sys.argv[1:]
        if shot:
            # 主程序拉起本进程只为截一张：别让主窗口先闪一下
            try:
                root.withdraw()
            except Exception:
                pass
        app = App(root)
        if shot:
            root.after(260, lambda: app.start("region"))
        _dbg("mainloop-enter")
        root.mainloop()
        _dbg("mainloop-exit")
        return 0
    except SystemExit:
        raise
    except BaseException:
        import traceback
        try:
            import app_paths
            d = Path(app_paths.config_dir()) / "logs"
            d.mkdir(parents=True, exist_ok=True)
            with open(d / "screenshot.log", "a", encoding="utf-8") as f:
                f.write("%s [FATAL] pid=%d\n%s\n"
                        % (time.strftime("%Y-%m-%d %H:%M:%S"), os.getpid(),
                           traceback.format_exc()))
        except Exception:
            pass
        raise


if __name__ == "__main__":
    raise SystemExit(main())