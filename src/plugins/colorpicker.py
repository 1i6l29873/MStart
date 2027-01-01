# -*- coding: utf-8 -*-
"""取色器（内置小程序）。

功能：
  · 「屏幕取色」——整块虚拟屏幕冻屏截下来铺满全屏，鼠标处跟一个 11×11
    像素的放大镜（最近邻放大，能看清每个像素），左键点哪取哪；
  · 取到的颜色显示在色块上，同时给出 HEX / RGB，点数值即复制；
  · 取色历史保留最近 10 个，点一下就能重新取回并复制；
  · 颜色比对／找相似：A、B 两色（可各自从屏幕取，也可手输 HEX），给出
    CIEDE2000 色差、相似度与「能不能一眼看出差别」的结论，并在取色历史里
    排出最接近的三个颜色；
  · 右键或 Esc 取消取色，窗口顶栏可拖动，右键菜单可置顶/退出。

做法沿用其它小程序的约定：overrideredirect 无边框窗口、自绘深色顶栏、
调用 `MStart --plugin colorpicker` 作为独立进程启动。
"""
from __future__ import annotations

import ctypes
import json
import math
import os
import sys
import time
import tkinter as tk
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont, ImageGrab, ImageTk

# 虚拟屏幕度量（GetSystemMetrics 索引）
SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN = 76, 77
SM_CXVIRTUALSCREEN, SM_CYVIRTUALSCREEN = 78, 79

W = 288                      # 面板宽度
TITLE_H = 26                 # 顶栏高度
TITLE_BG = "#2b3542"
TITLE_LINE = "#4b5a6b"
BODY_BG = "#151c25"
CARD = "#1f2a36"
ACCENT = "#4aa3ff"

FG = "#ffffff"
FG_DIM = "#8fa0b4"
HINT_FG = "#7f8fa3"

FONT = ("Microsoft YaHei UI", 9)
FONT_BOLD = ("Microsoft YaHei UI", 9, "bold")
FONT_SMALL = ("Microsoft YaHei UI", 8)
FONT_TITLE = ("Microsoft YaHei UI", 9, "bold")

HIST_MAX = 10
HIST_SIZE = 22
ZOOM_CELL = 12               # 放大镜里每个像素占多少点
ZOOM_HALF = 5                # 取鼠标周围 (2*half+1) 个像素

DEF_COLOR = (74, 163, 255)


# ---------------------------------------------------------------- 基础工具
def _dpi_aware() -> None:
    """先声明 DPI 感知，否则 125%/150% 缩放下 GetSystemMetrics 和截图坐标对不上。"""
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)   # PER_MONITOR_AWARE
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass


def _virtual_screen() -> tuple[int, int, int, int]:
    u = ctypes.windll.user32
    return (u.GetSystemMetrics(SM_XVIRTUALSCREEN), u.GetSystemMetrics(SM_YVIRTUALSCREEN),
            u.GetSystemMetrics(SM_CXVIRTUALSCREEN), u.GetSystemMetrics(SM_CYVIRTUALSCREEN))


def _force_foreground(w) -> None:
    """把遮罩真正抢到前台并拿到键盘焦点。

    Tk 的 focus_force() 在「本进程不是前台进程」时会被 Windows 直接忽略，
    表现为遮罩铺满屏幕但 Esc / 右键都没反应。用 AttachThreadInput +
    SetForegroundWindow 硬抢（和截图小程序的框选层同一套做法）。
    """
    try:
        u = ctypes.windll.user32
        k32 = ctypes.windll.kernel32
        u.GetAncestor.argtypes = [ctypes.c_void_p, ctypes.c_uint]
        u.GetAncestor.restype = ctypes.c_void_p
        u.SetForegroundWindow.argtypes = [ctypes.c_void_p]
        u.SetFocus.argtypes = [ctypes.c_void_p]
        u.BringWindowToTop.argtypes = [ctypes.c_void_p]
        u.GetForegroundWindow.restype = ctypes.c_void_p
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
        u.GetWindowThreadProcessId.restype = ctypes.c_ulong
        u.AttachThreadInput.argtypes = [ctypes.c_ulong, ctypes.c_ulong, ctypes.c_int]

        w.update_idletasks()
        hwnd = u.GetAncestor(int(w.winfo_id()), 2)          # GA_ROOT
        if not hwnd:
            return
        fg = u.GetForegroundWindow()
        tid_fg = u.GetWindowThreadProcessId(fg, None) if fg else 0
        tid_me = k32.GetCurrentThreadId()
        attached = False
        if tid_fg and tid_fg != tid_me:
            attached = bool(u.AttachThreadInput(tid_fg, tid_me, 1))
        u.BringWindowToTop(hwnd)
        u.SetForegroundWindow(hwnd)
        u.SetFocus(hwnd)
        if attached:
            u.AttachThreadInput(tid_fg, tid_me, 0)
    except Exception:
        pass


def _hex(rgb) -> str:
    return "#%02X%02X%02X" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _rgb_text(rgb) -> str:
    return "%d, %d, %d" % (int(rgb[0]), int(rgb[1]), int(rgb[2]))


def _contrast(rgb) -> str:
    r, g, b = rgb
    luma = 0.299 * r + 0.587 * g + 0.114 * b
    return "#10161d" if luma > 150 else "#ffffff"


def _parse_hex(text: str):
    t = str(text).strip().lstrip("#")
    if len(t) != 6:
        return None
    try:
        return (int(t[0:2], 16), int(t[2:4], 16), int(t[4:6], 16))
    except ValueError:
        return None


def _store_file() -> Path:
    base = os.environ.get("LOCALAPPDATA") or str(Path.home())
    d = Path(base) / "VStartClone"
    try:
        d.mkdir(parents=True, exist_ok=True)
        return d / "colorpicker.json"
    except Exception:
        return Path.cwd() / "colorpicker.json"


def _load_history() -> list:
    try:
        raw = json.loads(_store_file().read_text("utf-8"))
        out = []
        for item in raw.get("history") or []:
            rgb = _parse_hex(item)
            if rgb and rgb not in out:
                out.append(rgb)
        return out[:HIST_MAX]
    except Exception:
        return []


def _save_history(hist: list) -> None:
    try:
        _store_file().write_text(
            json.dumps({"history": [_hex(c) for c in hist]}, ensure_ascii=False),
            "utf-8")
    except Exception:
        pass


def _tk_font(size: int, bold: bool = False):
    for fam in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\msyhbd.ttc"):
        try:
            return ImageFont.truetype(fam, size)
        except Exception:
            continue
    return ImageFont.load_default()


# ---------------------------------------------------------------- 色差
def _rgb_to_lab(rgb) -> tuple[float, float, float]:
    """sRGB -> CIE L*a*b*（D65）。色差要在感知空间里算，RGB 相减没意义。"""
    def lin(c):
        c /= 255.0
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = lin(rgb[0]), lin(rgb[1]), lin(rgb[2])
    x = (0.4124564 * r + 0.3575761 * g + 0.1804375 * b) / 0.95047
    y = (0.2126729 * r + 0.7151522 * g + 0.0721750 * b) / 1.00000
    z = (0.0193339 * r + 0.1191920 * g + 0.9503041 * b) / 1.08883

    def f(t):
        return t ** (1 / 3) if t > 0.008856 else 7.787 * t + 16 / 116

    fx, fy, fz = f(x), f(y), f(z)
    return (116 * fy - 16, 500 * (fx - fy), 200 * (fy - fz))


def delta_e(rgb1, rgb2) -> float:
    """CIEDE2000 色差（业界通用标准，ΔE 越小越像）。"""
    l1, a1, b1 = _rgb_to_lab(rgb1)
    l2, a2, b2 = _rgb_to_lab(rgb2)
    c1, c2 = math.hypot(a1, b1), math.hypot(a2, b2)
    cb = (c1 + c2) / 2.0
    g = 0.5 * (1 - math.sqrt(cb ** 7 / (cb ** 7 + 25.0 ** 7))) if cb else 0.5
    a1p, a2p = (1 + g) * a1, (1 + g) * a2
    c1p, c2p = math.hypot(a1p, b1), math.hypot(a2p, b2)
    h1p = math.degrees(math.atan2(b1, a1p)) % 360 if (a1p or b1) else 0.0
    h2p = math.degrees(math.atan2(b2, a2p)) % 360 if (a2p or b2) else 0.0

    dlp = l2 - l1
    dcp = c2p - c1p
    if c1p * c2p == 0:
        dhp = 0.0
    else:
        dhp = h2p - h1p
        if dhp > 180:
            dhp -= 360
        elif dhp < -180:
            dhp += 360
    dhp_big = 2 * math.sqrt(c1p * c2p) * math.sin(math.radians(dhp) / 2)

    lbp = (l1 + l2) / 2.0
    cbp = (c1p + c2p) / 2.0
    if c1p * c2p == 0:
        hbp = h1p + h2p
    elif abs(h1p - h2p) <= 180:
        hbp = (h1p + h2p) / 2.0
    elif h1p + h2p < 360:
        hbp = (h1p + h2p + 360) / 2.0
    else:
        hbp = (h1p + h2p - 360) / 2.0

    t = (1 - 0.17 * math.cos(math.radians(hbp - 30))
         + 0.24 * math.cos(math.radians(2 * hbp))
         + 0.32 * math.cos(math.radians(3 * hbp + 6))
         - 0.20 * math.cos(math.radians(4 * hbp - 63)))
    d_theta = 30 * math.exp(-(((hbp - 275) / 25.0) ** 2))
    rc = 2 * math.sqrt(cbp ** 7 / (cbp ** 7 + 25.0 ** 7)) if cbp else 0.0
    sl = 1 + (0.015 * (lbp - 50) ** 2) / math.sqrt(20 + (lbp - 50) ** 2)
    sc = 1 + 0.045 * cbp
    sh = 1 + 0.015 * cbp * t
    rt = -math.sin(math.radians(2 * d_theta)) * rc
    return math.sqrt((dlp / sl) ** 2 + (dcp / sc) ** 2 + (dhp_big / sh) ** 2
                     + rt * (dcp / sc) * (dhp_big / sh))


def similarity(de: float) -> float:
    """把 ΔE 折算成 0~100 的相似度（ΔE=0 → 100，越大掉得越快）。"""
    return max(0.0, min(100.0, 100.0 * math.exp(-de / 20.0)))


def verdict(de: float) -> tuple[str, str]:
    """返回（结论文字, 颜色）。阈值按 CIEDE2000 的常用经验值。"""
    if de < 1.0:
        return "几乎完全一样", "#8ee6a8"
    if de < 2.3:
        return "肉眼基本分不出", "#8ee6a8"
    if de < 5.0:
        return "非常接近", "#c9e26b"
    if de < 10.0:
        return "相近（同一色系）", "#ffd166"
    if de < 20.0:
        return "同色系，但看得出差别", "#ffb454"
    return "差别明显", "#ff7a7a"


def _gradient(a, b, w: int, h: int) -> Image.Image:
    img = Image.new("RGB", (w, 1))
    px = img.load()
    for x in range(w):
        k = x / max(1, w - 1)
        px[x, 0] = (int(a[0] + (b[0] - a[0]) * k),
                    int(a[1] + (b[1] - a[1]) * k),
                    int(a[2] + (b[2] - a[2]) * k))
    return img.resize((w, h), Image.BILINEAR)


# ---------------------------------------------------------------- 主窗口
class Picker:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.color = DEF_COLOR
        self.history = _load_history()
        self._overlay = None
        self._flash_job = None
        self._drag = (0, 0)
        self._cmp = None
        self._hdrag = None

        root.title("取色器")
        root.overrideredirect(True)
        root.configure(bg=BODY_BG)
        try:
            root.attributes("-topmost", True)
        except Exception:
            pass
        self._build()

        try:
            sw = root.winfo_screenwidth()
            sh = root.winfo_screenheight()
            root.update_idletasks()
            w = max(root.winfo_reqwidth(), W)
            h = root.winfo_reqheight()
            root.geometry(f"+{max(20, sw - w - 120)}+{max(20, (sh - h) // 3)}")
        except Exception:
            pass

    # ------------------------------------------------------------ 构建界面
    def _build(self) -> None:
        bar = tk.Canvas(self.root, width=W, height=TITLE_H, bg=TITLE_BG,
                        highlightthickness=0, bd=0, cursor="fleur")
        bar.pack(fill="x")
        bar.create_text(11, TITLE_H // 2, anchor="w", text="取色器",
                        fill=FG, font=FONT_TITLE)
        bar.create_line(0, TITLE_H - 1, W, TITLE_H - 1, fill=TITLE_LINE)
        cx, cy = W - 15, TITLE_H // 2
        # 关闭按钮用两条线画（✕ 字符在某些字体里会变成方框）
        bar.create_line(cx - 4, cy - 4, cx + 4, cy + 4, fill="#dfe7f1", width=2,
                        capstyle="round", tags=("close",))
        bar.create_line(cx - 4, cy + 4, cx + 4, cy - 4, fill="#dfe7f1", width=2,
                        capstyle="round", tags=("close",))
        bar.tag_bind("close", "<Button-1>", lambda _e: self.close())
        bar.tag_bind("close", "<Enter>", lambda _e: bar.configure(cursor="hand2"))
        bar.tag_bind("close", "<Leave>", lambda _e: bar.configure(cursor="fleur"))
        bar.bind("<Button-1>", self._drag_start)
        bar.bind("<B1-Motion>", self._drag_move)
        bar.bind("<Button-3>", self._menu)

        body = tk.Frame(self.root, bg=BODY_BG)
        body.pack(fill="both", expand=True, padx=12, pady=(10, 12))

        # 色块：取到的颜色铺满整块，HEX 直接压在颜色上（自动选黑/白字）
        self.swatch = tk.Frame(body, bg=_hex(self.color), height=64,
                               highlightthickness=1, highlightbackground="#3c4d60")
        self.swatch.pack(fill="x")
        self.swatch.pack_propagate(False)
        self.swatch_txt = tk.Label(self.swatch, text=_hex(self.color).upper(),
                                   bg=_hex(self.color), fg=_contrast(self.color),
                                   font=("Microsoft YaHei UI", 15, "bold"))
        self.swatch_txt.place(relx=0.5, rely=0.5, anchor="center")
        for w in (self.swatch, self.swatch_txt):
            w.bind("<Button-1>", lambda _e: self._copy_hex())

        info = tk.Frame(body, bg=BODY_BG)
        info.pack(fill="x", pady=(8, 0))
        self.hex_lbl = self._value_row(info, "HEX")
        self.rgb_lbl = self._value_row(info, "RGB")

        acts = tk.Frame(body, bg=BODY_BG)
        acts.pack(fill="x", pady=(2, 0))
        pick = tk.Button(acts, text="屏幕取色", command=self.pick, bd=0, relief="flat",
                         bg=ACCENT, fg="#08131f", activebackground="#7cc0ff",
                         activeforeground="#08131f", font=FONT_BOLD, cursor="hand2")
        pick.pack(side="left", fill="x", expand=True, ipady=6)
        cmp_btn = tk.Button(acts, text="比对", command=self.compare, bd=0, relief="flat",
                            bg=CARD, fg=FG, activebackground="#2a3949",
                            activeforeground=FG, font=FONT, cursor="hand2")
        cmp_btn.pack(side="left", padx=(6, 0), ipady=6, ipadx=8)
        copy = tk.Button(acts, text="复制", command=self._copy_hex, bd=0, relief="flat",
                         bg=CARD, fg=FG, activebackground="#2a3949",
                         activeforeground=FG, font=FONT, cursor="hand2")
        copy.pack(side="left", padx=(6, 0), ipady=6, ipadx=10)

        tk.Label(body, text="取色历史", bg=BODY_BG, fg=HINT_FG,
                 font=FONT_SMALL).pack(anchor="w", pady=(10, 4))
        self.hist_row = tk.Frame(body, bg=BODY_BG, height=HIST_SIZE)
        self.hist_row.pack(fill="x")

        self.hint = tk.Label(body, text="左键取色 · 右键/Esc 取消 · 点数值可复制",
                             bg=BODY_BG, fg=HINT_FG, font=FONT_SMALL, anchor="w")
        self.hint.pack(fill="x", pady=(10, 0))

        self.root.bind("<Escape>", lambda _e: self.close())
        self.root.bind("<F3>", lambda _e: self.pick())
        self.root.bind("<Control-c>", lambda _e: self._copy_hex())
        self.root.bind("<Control-d>", lambda _e: self.compare())
        self._render_history()
        self._apply(self.color, remember=False, copy=False, flash=False)

    def compare(self) -> None:
        """打开颜色比对窗口（和当前色比对；再开只把窗口拉到前面）。"""
        if getattr(self, "_cmp", None) is not None:
            try:
                if self._cmp.top.winfo_exists():
                    self._cmp.top.deiconify()
                    self._cmp.top.lift()
                    self._cmp.set_a(self.color)
                    return
            except Exception:
                pass
        self._cmp = CompareWindow(self)

    def _value_row(self, parent: tk.Frame, name: str) -> tk.Label:
        row = tk.Frame(parent, bg=CARD, height=28)
        row.pack(fill="x", pady=(0, 6))
        row.pack_propagate(False)
        tk.Label(row, text=name, bg=CARD, fg=FG_DIM, font=FONT).pack(side="left", padx=(10, 0))
        val = tk.Label(row, text="—", bg=CARD, fg=FG, font=FONT_BOLD, cursor="hand2")
        val.pack(side="right", padx=(0, 10))
        for w in (row, val):
            w.bind("<Button-1>", lambda _e, n=name: self._copy(n))
            w.bind("<Enter>", lambda _e: row.configure(bg="#243040"))
            w.bind("<Leave>", lambda _e: row.configure(bg=CARD))
        return val

    def _render_history(self) -> None:
        for child in self.hist_row.winfo_children():
            child.destroy()
        if not self.history:
            tk.Label(self.hist_row, text="（还没有取过色）", bg=BODY_BG, fg=HINT_FG,
                     font=FONT_SMALL).pack(side="left")
            return
        for rgb in self.history[:HIST_MAX]:
            box = tk.Frame(self.hist_row, bg=_hex(rgb), width=HIST_SIZE, height=HIST_SIZE,
                           highlightthickness=1, highlightbackground="#3c4d60",
                           cursor="hand2")
            box.pack(side="left", padx=(0, 4))
            box.pack_propagate(False)
            # 单击 = 取回并复制；按住拖到「颜色比对」窗口 = 丢进 A/B
            box.bind("<Button-1>", lambda e, c=rgb: self._hist_press(e, c))
            box.bind("<B1-Motion>", self._hist_motion)
            box.bind("<ButtonRelease-1>", self._hist_release)
            box.bind("<Enter>", lambda _e, b=box: b.configure(highlightbackground="#ffffff"))
            box.bind("<Leave>", lambda _e, b=box: b.configure(
                highlightbackground="#ffffff" if self._hdrag and self._hdrag.get("ghost")
                else "#3c4d60"))

    def remove_history(self, rgb) -> None:
        """从取色历史里删掉一个颜色（比对窗口的 × 调这个）。"""
        target = tuple(rgb)
        self.history = [c for c in self.history if tuple(c) != target]
        _save_history(self.history)
        self._render_history()

    def clear_history(self) -> None:
        self.history = []
        _save_history(self.history)
        self._render_history()

    # ------------------------------------------------------------ 拖拽入比对
    def _hist_press(self, e, rgb) -> str:
        self._hdrag = {"rgb": tuple(rgb), "sx": e.x_root, "sy": e.y_root,
                       "moved": False, "ghost": None}
        return "break"

    def _hist_motion(self, e) -> None:
        st = self._hdrag
        if not st:
            return
        if not st["moved"] and abs(e.x_root - st["sx"]) + abs(e.y_root - st["sy"]) < 6:
            return
        if not st["moved"]:
            st["moved"] = True
            # 比对窗口没开就先开一个，不然拖出去没地方放
            if getattr(self, "_cmp", None) is None:
                try:
                    self.compare()
                except Exception:
                    pass
        if st["ghost"] is None:
            g = tk.Toplevel(self.root)
            g.overrideredirect(True)
            try:
                g.attributes("-topmost", True)
            except Exception:
                pass
            g.geometry(f"26x26+{e.x_root - 13}+{e.y_root - 13}")
            tk.Frame(g, bg=_hex(st["rgb"]), highlightthickness=2,
                     highlightbackground="#ffffff").pack(fill="both", expand=True)
            st["ghost"] = g
        else:
            st["ghost"].geometry(f"+{e.x_root - 13}+{e.y_root - 13}")
        cmpw = getattr(self, "_cmp", None)
        if cmpw is not None:
            try:
                cmpw.hover_at(e.x_root, e.y_root)
            except Exception:
                pass

    def _hist_release(self, e) -> None:
        st = self._hdrag
        self._hdrag = None
        if not st:
            return
        ghost = st.get("ghost")
        if ghost is not None:
            try:
                ghost.destroy()
            except Exception:
                pass
        cmpw = getattr(self, "_cmp", None)
        if st["moved"]:
            dropped = False
            if cmpw is not None:
                try:
                    dropped = cmpw.drop_at(e.x_root, e.y_root, st["rgb"])
                    cmpw.hover_at(None, None)
                except Exception:
                    dropped = False
            if dropped:
                self._flash(f"已拖入比对：{_hex(st['rgb'])}")
            return
        self._apply(st["rgb"], remember=False, copy=True)

    # ------------------------------------------------------------ 通用动作
    def _clipboard(self, text: str) -> None:
        try:
            self.root.clipboard_clear()
            self.root.clipboard_append(text)
            self.root.update_idletasks()
        except Exception:
            pass

    def _flash(self, text: str) -> None:
        try:
            self.hint.configure(text=text, fg="#8ee6a8")
        except Exception:
            return
        if self._flash_job is not None:
            try:
                self.root.after_cancel(self._flash_job)
            except Exception:
                pass
        self._flash_job = self.root.after(
            1400, lambda: (self.hint.configure(
                text="左键取色 · 右键/Esc 取消 · 点数值可复制", fg=HINT_FG),
                setattr(self, "_flash_job", None)))

    def _copy(self, name: str, silent: bool = False) -> None:
        if str(name).upper().startswith("RGB"):
            text = _rgb_text(self.color)
            tag = "RGB"
        else:
            text = _hex(self.color)
            tag = "HEX"
        self._clipboard(text)
        if not silent:
            self._flash(f"已复制 {tag}：{text}")

    def _copy_hex(self) -> None:
        self._copy("HEX")

    def _apply(self, rgb, remember: bool = True, copy: bool = False,
               flash: bool = True) -> None:
        rgb = (int(rgb[0]), int(rgb[1]), int(rgb[2]))
        self.color = rgb
        fill = _hex(rgb)
        try:
            self.swatch.configure(bg=fill)
            self.swatch_txt.configure(bg=fill, fg=_contrast(rgb), text=fill.upper())
            self.hex_lbl.configure(text=fill)
            self.rgb_lbl.configure(text=_rgb_text(rgb))
        except Exception:
            pass
        if remember:
            self.history = [rgb] + [c for c in self.history if c != rgb]
            del self.history[HIST_MAX:]
            _save_history(self.history)
            self._render_history()
        if copy:
            self._clipboard(fill)
        if flash:
            self._flash(f"已取色 {fill}（HEX 已复制）" if copy else f"已取色 {fill}")

    # ------------------------------------------------------------ 拖动 / 菜单
    def _drag_start(self, e) -> None:
        self._drag = (e.x_root - self.root.winfo_x(), e.y_root - self.root.winfo_y())

    def _drag_move(self, e) -> None:
        dx, dy = self._drag
        self.root.geometry(f"+{e.x_root - dx}+{e.y_root - dy}")

    def _menu(self, e) -> None:
        m = tk.Menu(self.root, tearoff=0)
        m.add_command(label="屏幕取色", command=self.pick)
        m.add_command(label="复制 HEX", command=self._copy_hex)
        m.add_command(label="颜色比对 / 找相似", command=self.compare)
        m.add_separator()
        m.add_command(label="置顶显示",
                      command=lambda: self.root.attributes(
                          "-topmost", not bool(self.root.attributes("-topmost"))))
        m.add_separator()
        m.add_command(label="退出", command=self.close)
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def close(self) -> None:
        try:
            self.root.destroy()
        except Exception:
            pass

    # ------------------------------------------------------------ 屏幕取色
    def pick(self) -> None:
        """主窗口的取色：取到就上色、记历史、复制 HEX。"""
        self._screen_pick(lambda rgb: self._apply(rgb, remember=True, copy=True))

    def _screen_pick(self, on_done, hide=None) -> None:
        """整屏冻屏 + 放大镜取色；取到后回调 on_done(rgb)。

        hide：取色期间要藏起来的窗口（默认主窗口），不然会把自己也截进去。
        """
        if self._overlay is not None:
            return
        hider = hide if hide is not None else self.root
        try:
            hider.withdraw()
            self.root.update_idletasks()
            time.sleep(0.12)          # 等窗口真的从屏幕上消失，别把自己截进去
            vx, vy, vw, vh = _virtual_screen()
            try:
                shot = ImageGrab.grab(bbox=(vx, vy, vx + vw, vy + vh), all_screens=True)
            except Exception:
                shot = ImageGrab.grab()
                vx = vy = 0
            shot = shot.convert("RGB")
            vw, vh = shot.size
        except Exception as exc:      # 截屏失败就别把窗口藏起来
            try:
                hider.deiconify()
                self._flash(f"截屏失败：{exc}")
            except Exception:
                pass
            return

        ov = tk.Toplevel(self.root)
        ov.overrideredirect(True)
        try:
            ov.attributes("-topmost", True)
        except Exception:
            pass
        ov.geometry(f"{vw}x{vh}+{vx}+{vy}")
        cv = tk.Canvas(ov, width=vw, height=vh, bg="#000000",
                       highlightthickness=0, bd=0, cursor="crosshair")
        cv.pack(fill="both", expand=True)

        bg_img = ImageTk.PhotoImage(shot)
        cv.create_image(0, 0, anchor="nw", image=bg_img)
        vline = cv.create_line(0, 0, 0, vh, fill="#ff3b30", width=1)
        hline = cv.create_line(0, 0, vw, 0, fill="#ff3b30", width=1)
        mag = cv.create_image(0, 0, anchor="nw")

        size = ZOOM_HALF * 2 + 1
        mag_px = size * ZOOM_CELL
        panel_w = 178                       # 比放大区宽一截，下面那行 HEX/RGB 才放得下
        pad_x = (panel_w - mag_px) // 2
        caption_h = 24
        state = {"pos": None, "keep": [bg_img], "overlay": ov}

        def mag_image(px: int, py: int) -> ImageTk.PhotoImage:
            x0 = max(0, min(vw - size, px - ZOOM_HALF))
            y0 = max(0, min(vh - size, py - ZOOM_HALF))
            crop = shot.crop((x0, y0, min(vw, x0 + size), min(vh, y0 + size)))
            big = crop.resize((crop.width * ZOOM_CELL, crop.height * ZOOM_CELL),
                              Image.NEAREST)
            d = ImageDraw.Draw(big)
            for i in range(1, size):
                d.line([(i * ZOOM_CELL, 0), (i * ZOOM_CELL, big.height)],
                       fill=(30, 38, 48), width=1)
                d.line([(0, i * ZOOM_CELL), (big.width, i * ZOOM_CELL)],
                       fill=(30, 38, 48), width=1)
            cx = (px - x0) * ZOOM_CELL
            cy = (py - y0) * ZOOM_CELL
            d.rectangle([cx, cy, cx + ZOOM_CELL - 1, cy + ZOOM_CELL - 1],
                        outline=(255, 255, 255), width=2)
            d.rectangle([cx + 2, cy + 2, cx + ZOOM_CELL - 3, cy + ZOOM_CELL - 3],
                        outline=(0, 0, 0), width=1)
            rgb = shot.getpixel((px, py))
            out = Image.new("RGB", (panel_w, mag_px + caption_h), (12, 18, 24))
            out.paste(big, (pad_x, 0))
            d = ImageDraw.Draw(out)
            d.rectangle([0, 0, panel_w - 1, mag_px + caption_h - 1], outline=(75, 90, 107))
            d.rectangle([pad_x - 1, 0, pad_x + mag_px, mag_px], outline=(46, 58, 72))
            d.rectangle([1, mag_px, panel_w - 2, mag_px + caption_h - 2], fill=(21, 28, 37))
            d.rectangle([6, mag_px + 6, 17, mag_px + 17], fill=rgb, outline=(255, 255, 255))
            text = f"{_hex(rgb)}  {_rgb_text(rgb)}"
            font = _tk_font(12)
            for pt in (12, 11, 10):
                font = _tk_font(pt)
                if font.getlength(text) <= panel_w - 32:
                    break
            d.text((24, mag_px + 4), text, font=font, fill=(235, 242, 250))
            ph = ImageTk.PhotoImage(out)
            state["keep"].append(ph)
            return ph

        def follow(px: int, py: int) -> None:
            px = max(0, min(vw - 1, px))
            py = max(0, min(vh - 1, py))
            if state.get("pos") == (px, py):
                return
            state["pos"] = (px, py)
            cv.coords(vline, px, 0, px, vh)
            cv.coords(hline, 0, py, vw, py)
            cv.itemconfigure(mag, image=mag_image(px, py))
            mx, my = px + 26, py + 26
            if mx + panel_w > vw:
                mx = px - 26 - panel_w
            if my + mag_px + caption_h > vh:
                my = py - 26 - mag_px - caption_h
            mx = max(0, min(vw - panel_w, mx))
            my = max(0, min(vh - mag_px - caption_h, my))
            cv.coords(mag, mx, my)
            cv.tag_raise(mag)

        def on_motion(e) -> None:
            follow(e.x_root - vx, e.y_root - vy)

        def finish(rgb) -> None:
            state.clear()
            self._overlay = None
            try:
                ov.destroy()
            except Exception:
                pass
            try:
                hider.deiconify()
                hider.lift()
            except Exception:
                pass
            try:
                self.root.lift()
            except Exception:
                pass
            on_done(rgb)

        def cancel(_e=None) -> None:
            state.clear()
            self._overlay = None
            try:
                ov.destroy()
            except Exception:
                pass
            try:
                hider.deiconify()
            except Exception:
                pass

        def on_click(e):
            px = max(0, min(vw - 1, e.x_root - vx))
            py = max(0, min(vh - 1, e.y_root - vy))
            finish(shot.getpixel((px, py)))

        cv.bind("<Motion>", on_motion)
        cv.bind("<Button-1>", on_click)
        cv.bind("<Button-3>", cancel)
        ov.bind("<Escape>", cancel)
        cv.bind("<Escape>", cancel)
        self._overlay = ov
        try:
            ov.focus_force()
        except Exception:
            pass
        _force_foreground(ov)     # 从托盘/后台拉起时，Esc 能不能用全靠这一步
        # 先把放大镜摆到当前鼠标位置，用户一进来看得到提示
        try:
            follow(ov.winfo_pointerx() - vx, ov.winfo_pointery() - vy)
        except Exception:
            follow(vw // 2, vh // 2)


# ---------------------------------------------------------------- 比对窗口
class CompareWindow:
    """A / B 两个颜色比对：CIEDE2000 色差 + 相似度 + 结论，并在取色历史里找最像的。"""

    ROW_H = 44

    def __init__(self, app: Picker):
        self.app = app
        self.root = app.root
        self.color_a = tuple(app.color)
        self.color_b = self._default_b()
        self._keep = []
        self._drag = (0, 0)

        top = tk.Toplevel(app.root)
        top.title("颜色比对")
        self.top = top
        top.overrideredirect(True)
        top.configure(bg=BODY_BG)
        try:
            top.attributes("-topmost", True)
        except Exception:
            pass
        self._build()
        self._place()
        top.bind("<Escape>", lambda _e: self.close())

    def _default_b(self):
        for rgb in self.app.history:
            if tuple(rgb) != tuple(self.color_a):
                return tuple(rgb)
        a = self.color_a
        return (255 - a[0], 255 - a[1], 255 - a[2])

    # ------------------------------------------------------------ 界面
    def _build(self) -> None:
        top = self.top
        bar = tk.Canvas(top, width=W, height=TITLE_H, bg=TITLE_BG,
                        highlightthickness=0, bd=0, cursor="fleur")
        bar.pack(fill="x")
        bar.create_text(11, TITLE_H // 2, anchor="w", text="颜色比对 · 找相似",
                        fill=FG, font=FONT_TITLE)
        bar.create_line(0, TITLE_H - 1, W, TITLE_H - 1, fill=TITLE_LINE)
        cx, cy = W - 15, TITLE_H // 2
        bar.create_line(cx - 4, cy - 4, cx + 4, cy + 4, fill="#dfe7f1", width=2,
                        capstyle="round", tags=("close",))
        bar.create_line(cx - 4, cy + 4, cx + 4, cy - 4, fill="#dfe7f1", width=2,
                        capstyle="round", tags=("close",))
        bar.tag_bind("close", "<Button-1>", lambda _e: self.close())
        bar.bind("<Button-1>", self._drag_start)
        bar.bind("<B1-Motion>", self._drag_move)

        body = tk.Frame(top, bg=BODY_BG)
        body.pack(fill="both", expand=True, padx=12, pady=(10, 12))

        self.sw_a, self.en_a = self._color_row(body, "A")
        self.sw_b, self.en_b = self._color_row(body, "B")

        # 结果：ΔE + 结论
        res = tk.Frame(body, bg=CARD)
        res.pack(fill="x", pady=(2, 0))
        self.de_lbl = tk.Label(res, text="ΔE —", bg=CARD, fg=FG,
                               font=("Microsoft YaHei UI", 13, "bold"))
        self.de_lbl.pack(side="left", padx=(10, 0), pady=6)
        self.ver_lbl = tk.Label(res, text="", bg=CARD, fg=FG_DIM, font=FONT_SMALL)
        self.ver_lbl.pack(side="right", padx=(0, 10))

        # 相似度：A→B 渐变条 + 白色游标
        self.bar = tk.Canvas(body, width=W - 24, height=10, bg=BODY_BG,
                             highlightthickness=0, bd=0)
        self.bar.pack(fill="x", pady=(6, 0))
        self.sim_lbl = tk.Label(body, text="相似度 —", bg=BODY_BG, fg=FG_DIM,
                                font=FONT_SMALL, anchor="w")
        self.sim_lbl.pack(fill="x", pady=(4, 0))

        head = tk.Frame(body, bg=BODY_BG)
        head.pack(fill="x", pady=(8, 4))
        tk.Label(head, text="取色历史（按接近程度排序）", bg=BODY_BG, fg=HINT_FG,
                 font=FONT_SMALL).pack(side="left")
        clr = tk.Label(head, text="清空", bg=BODY_BG, fg=FG_DIM, font=FONT_SMALL,
                       cursor="hand2")
        clr.pack(side="right")
        clr.bind("<Button-1>", lambda _e: self._clear_history())
        clr.bind("<Enter>", lambda _e: clr.configure(fg="#ff9b9b"))
        clr.bind("<Leave>", lambda _e: clr.configure(fg=FG_DIM))
        self.near_row = tk.Frame(body, bg=BODY_BG)
        self.near_row.pack(fill="x")

        tip = tk.Label(body, text="色块取色 · HEX 回车即算 · 历史色可拖进 A/B，× 删掉",
                       bg=BODY_BG, fg=HINT_FG, font=FONT_SMALL, anchor="w",
                       justify="left", wraplength=W - 30)
        tip.pack(fill="x", pady=(10, 0))

        self._refresh()

    def _color_row(self, parent: tk.Frame, tag: str):
        row = tk.Frame(parent, bg=BODY_BG)
        row.pack(fill="x", pady=(0, 6))
        sw = tk.Frame(row, bg="#000000", width=self.ROW_H, height=self.ROW_H,
                      highlightthickness=1, highlightbackground="#3c4d60", cursor="hand2")
        sw.pack(side="left")
        sw.pack_propagate(False)
        tk.Label(row, text=tag, bg=BODY_BG, fg=FG_DIM, width=2,
                 font=FONT_BOLD).pack(side="left", padx=(8, 6))
        btn = tk.Button(row, text="取色", bd=0, relief="flat", bg=CARD, fg=FG,
                        activebackground="#2a3949", activeforeground=FG,
                        font=FONT_SMALL, cursor="hand2")
        btn.pack(side="right", ipady=4, ipadx=8)
        en = tk.Entry(row, width=9, bg=CARD, fg=FG, insertbackground=FG,
                      justify="center", relief="flat", font=FONT_BOLD,
                      highlightthickness=1, highlightbackground="#3c4d60",
                      highlightcolor=ACCENT, disabledbackground=CARD,
                      disabledforeground=FG_DIM)
        en.pack(side="left", ipady=3)
        which = tag.upper()
        en.bind("<Return>", lambda _e, w=which: self._from_entry(w))
        en.bind("<FocusOut>", lambda _e, w=which: self._from_entry(w))
        sw.bind("<Button-1>", lambda _e, w=which: self._pick_for(w))
        btn.configure(command=lambda w=which: self._pick_for(w))
        return sw, en

    def _place(self) -> None:
        try:
            self.root.update_idletasks()
            self.top.update_idletasks()
            # 必须显式给宽高：只给 "+x+y" 时 Tk 会沿用创建那一刻的尺寸，
            # 后面加进来的按钮/提示会被直接切掉。
            w = max(self.top.winfo_reqwidth(), W)
            h = self.top.winfo_reqheight()
            rx, ry = self.root.winfo_x(), self.root.winfo_y()
            sw = self.root.winfo_screenwidth()
            x = rx - w - 10
            if x < 8:
                x = min(sw - w - 8, rx + self.root.winfo_width() + 10)
            self.top.geometry(f"{w}x{h}+{x}+{ry}")
        except Exception:
            pass

    # ------------------------------------------------------------ 拖动 / 关闭
    def _drag_start(self, e) -> None:
        self._drag = (e.x_root - self.top.winfo_x(), e.y_root - self.top.winfo_y())

    def _drag_move(self, e) -> None:
        dx, dy = self._drag
        self.top.geometry(f"+{e.x_root - dx}+{e.y_root - dy}")

    def close(self) -> None:
        try:
            self.top.destroy()
        except Exception:
            pass
        try:
            self.app._cmp = None
        except Exception:
            pass

    # ------------------------------------------------------------ 取值
    def set_a(self, rgb) -> None:
        self.color_a = tuple(rgb)
        self._refresh()

    def _pick_for(self, which: str) -> None:
        def done(rgb):
            if which == "A":
                self.color_a = tuple(rgb)
            else:
                self.color_b = tuple(rgb)
            self.top.deiconify()
            self.top.lift()
            self._refresh()

        self.app._screen_pick(done, hide=self.top)

    def _from_entry(self, which: str) -> None:
        entry = self.en_a if which == "A" else self.en_b
        rgb = _parse_hex(entry.get())
        if rgb is None:
            self._refresh()          # 输入不合法就还原成当前值
            return
        if which == "A":
            self.color_a = rgb
        else:
            self.color_b = rgb
        self._refresh()

    # ------------------------------------------------------------ 刷新
    def _refresh(self) -> None:
        a, b = self.color_a, self.color_b
        for sw, rgb in ((self.sw_a, a), (self.sw_b, b)):
            sw.configure(bg=_hex(rgb))
        for en, rgb in ((self.en_a, a), (self.en_b, b)):
            en.delete(0, "end")
            en.insert(0, _hex(rgb))

        de = delta_e(a, b)
        sim = similarity(de)
        text, color = verdict(de)
        self.de_lbl.configure(text=f"ΔE {de:.1f}")
        self.ver_lbl.configure(text=f"{_rgb_text(a)}  ↔  {_rgb_text(b)}", fg=FG_DIM)
        self.sim_lbl.configure(text=f"相似度 {sim:.0f}% · {text}", fg=color)
        self._draw_bar(a, b, sim)

        self._render_near(a)
        self._fit()

    def _fit(self) -> None:
        """内容变了就按需重算窗口尺寸（显式 geometry 之后 Tk 不再自动长高）。"""
        try:
            self.top.update_idletasks()
            w = max(self.top.winfo_reqwidth(), W)
            h = self.top.winfo_reqheight()
            if (w, h) != (self.top.winfo_width(), self.top.winfo_height()):
                self.top.geometry(f"{w}x{h}")
        except Exception:
            pass

    def _draw_bar(self, a, b, sim: float) -> None:
        w = W - 24
        h = 10
        self.bar.delete("all")
        img = _gradient(a, b, w, h)
        ph = ImageTk.PhotoImage(img)
        self._keep.append(ph)
        self.bar.create_image(0, 0, anchor="nw", image=ph)
        self.bar.create_rectangle(0, 0, w - 1, h - 1, outline="#3c4d60")
        x = int(max(0, min(w - 1, round(sim / 100.0 * (w - 1)))))
        self.bar.create_line(x, 0, x, h, fill="#ffffff", width=2)

    def _render_near(self, base) -> None:
        for child in self.near_row.winfo_children():
            child.destroy()
        hist = [tuple(c) for c in self.app.history]
        if not hist:
            tk.Label(self.near_row, text="（历史里还没有颜色，先取几次色）",
                     bg=BODY_BG, fg=HINT_FG, font=FONT_SMALL).pack(anchor="w")
            return
        scored = sorted((delta_e(base, c), c) for c in hist)[:HIST_MAX]
        for de, rgb in scored:
            cell = tk.Frame(self.near_row, bg=BODY_BG)
            cell.pack(fill="x", pady=(0, 4))
            sw = tk.Frame(cell, bg=_hex(rgb), width=18, height=18,
                          highlightthickness=1, highlightbackground="#3c4d60",
                          cursor="hand2")
            sw.pack(side="left")
            sw.pack_propagate(False)
            # × 删除：把这个颜色从取色历史里去掉（主窗口的历史条同步消失）
            kill = tk.Label(cell, text="✕", bg=BODY_BG, fg=HINT_FG,
                            font=FONT_SMALL, cursor="hand2")
            kill.pack(side="right", padx=(6, 0))
            kill.bind("<Button-1>", lambda _e, c=rgb: self._delete(c))
            kill.bind("<Enter>", lambda _e, w=kill: w.configure(fg="#ff9b9b"))
            kill.bind("<Leave>", lambda _e, w=kill: w.configure(fg=HINT_FG))
            de_lbl = tk.Label(cell, text=f"ΔE {de:.1f}", bg=BODY_BG, fg=HINT_FG,
                              font=FONT_SMALL, cursor="hand2")
            de_lbl.pack(side="right", padx=(0, 4))
            hex_lbl = tk.Label(cell, text=_hex(rgb), bg=BODY_BG, fg=FG,
                               font=FONT_SMALL, cursor="hand2")
            hex_lbl.pack(side="left", padx=(6, 0))
            for w in (sw, hex_lbl, de_lbl):
                w.bind("<Button-1>", lambda _e, c=rgb: self._use_as_b(c))

    def _use_as_b(self, rgb) -> None:
        self.color_b = tuple(rgb)
        self._refresh()

    def _delete(self, rgb) -> None:
        self.app.remove_history(rgb)
        self._refresh()

    def _clear_history(self) -> None:
        self.app.clear_history()
        self._refresh()

    # ------------------------------------------------------------ 拖入落点
    @staticmethod
    def _inside(rect, x, y) -> bool:
        return rect[0] <= x <= rect[2] and rect[1] <= y <= rect[3]

    @staticmethod
    def _rect_of(widget):
        return (widget.winfo_rootx(), widget.winfo_rooty(),
                widget.winfo_rootx() + widget.winfo_width(),
                widget.winfo_rooty() + widget.winfo_height())

    def _target_at(self, x: int, y: int):
        """拖拽落点：A 色块 → 'A'，B 色块 → 'B'，窗口其它地方 → 'B'。"""
        try:
            if not self.top.winfo_exists():
                return None
            if self._inside(self._rect_of(self.sw_a), x, y):
                return "A"
            if self._inside(self._rect_of(self.sw_b), x, y):
                return "B"
            if self._inside(self._rect_of(self.top), x, y):
                return "B"
        except Exception:
            return None
        return None

    def hover_at(self, x, y) -> None:
        """拖动经过时把 A / B 色块描边点亮，松手前就知道会落到哪。"""
        tgt = None if x is None else self._target_at(int(x), int(y))
        for tag, sw in (("A", self.sw_a), ("B", self.sw_b)):
            try:
                sw.configure(highlightbackground=(ACCENT if tgt == tag else "#3c4d60"),
                             highlightthickness=(2 if tgt == tag else 1))
            except Exception:
                pass

    def drop_at(self, x: int, y: int, rgb) -> bool:
        tgt = self._target_at(int(x), int(y))
        if tgt is None:
            return False
        if tgt == "A":
            self.color_a = tuple(rgb)
        else:
            self.color_b = tuple(rgb)
        self.hover_at(None, None)
        self._refresh()
        return True


def main(argv: list[str] | None = None) -> int:
    _dpi_aware()
    root = tk.Tk()
    try:
        Picker(root)
    except Exception:
        try:
            root.destroy()
        except Exception:
            pass
        raise
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))