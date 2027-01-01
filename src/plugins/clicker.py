# -*- coding: utf-8 -*-
"""连点器（内置小程序）。

功能：
  · 连点对象可选鼠标左键 / 右键 / 中键，也可以自己按一个键盘按键；
  · 连点间隔可调（毫秒，10 ~ 600000）；
  · 一个全局开关热键（默认 F6），在任意窗口里按下都能开始 / 停止，
    不用切回本窗口；
  · 关掉窗口自动停止，不会在后台偷偷点。

实现要点：
  · 发送输入用 SendInput（和真实硬件事件同一条通道），兼容绝大多数游戏/程序；
  · 热键用 WH_KEYBOARD_LL 全局低级键盘钩子捕获，回调里只置标志，
    由 Tk 主线程轮询处理，避免跨线程操作界面；
  · 钩子会收到自己注入的事件，给自发按键打上 SELF_TAG 标记过滤掉，
    并且禁止把热键设成连点键本身。
"""
from __future__ import annotations

import ctypes
import json
import sys
import threading
import time
import tkinter as tk
from ctypes import wintypes as wt
from pathlib import Path

KEY = "#000000"

TITLE_BG = "#2b3542"
TITLE_LINE = "#4b5a6b"
PANEL_BG = "#1b232d"
BTN_BG = "#37485b"
BTN_HI = "#4a6079"
BTN_ON = "#2e7d52"
BTN_OFF = "#a03a3a"
FG = "#e8eef5"
FG_DIM = "#9fb0c2"

W = 288
H = 232
TITLE_H = 28

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ---------------------------------------------------------------- 输入注入

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1
MOUSEEVENTF = {
    "left": (0x0002, 0x0004),
    "right": (0x0008, 0x0010),
    "middle": (0x0020, 0x0040),
}
KEYEVENTF_KEYUP = 0x0002
# 自己发的键带上这个标记，全局钩子靠它把“自己点的”排除掉，
# 别的程序（模拟器、脚本工具）发的键仍然能触发热键。
SELF_TAG = 0x56535441    # b"VSTA"


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [("dx", wt.LONG), ("dy", wt.LONG), ("mouseData", wt.DWORD),
                ("dwFlags", wt.DWORD), ("time", wt.DWORD),
                ("dwExtraInfo", ctypes.c_size_t)]


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [("wVk", wt.WORD), ("wScan", wt.WORD), ("dwFlags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


class HARDWAREINPUT(ctypes.Structure):
    _fields_ = [("uMsg", wt.DWORD), ("wParamL", wt.WORD), ("wParamH", wt.WORD)]


class _U(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT), ("hi", HARDWAREINPUT)]


class INPUT(ctypes.Structure):
    _anonymous_ = ("u",)
    _fields_ = [("type", wt.DWORD), ("u", _U)]


class KBDLLHOOKSTRUCT(ctypes.Structure):
    _fields_ = [("vkCode", wt.DWORD), ("scanCode", wt.DWORD), ("flags", wt.DWORD),
                ("time", wt.DWORD), ("dwExtraInfo", ctypes.c_size_t)]


def _send(inp: INPUT) -> None:
    user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))


def click_mouse(which: str) -> None:
    down, up = MOUSEEVENTF[which]
    for flag in (down, up):
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi = MOUSEINPUT(0, 0, 0, flag, 0, 0)
        _send(inp)


def press_key(vk: int) -> None:
    for flags in (0, KEYEVENTF_KEYUP):
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(vk, 0, flags, 0, SELF_TAG)
        _send(inp)


# ---------------------------------------------------------------- 全局热键

WH_KEYBOARD_LL = 13
WM_KEYDOWN = 0x0100
WM_SYSKEYDOWN = 0x0104

_HOOKPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, ctypes.c_int, wt.WPARAM, wt.LPARAM)


class HotkeyHook:
    """全局低级键盘钩子，只负责把“按下了某键”通知出去。"""

    def __init__(self, on_hotkey) -> None:
        self.on_hotkey = on_hotkey
        self.vk = 0
        self.handle = None
        self._proc = _HOOKPROC(self._callback)   # 必须保留引用，否则被回收
        self._thread = None
        self._tid = 0

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()

    def _run(self) -> None:
        self._tid = kernel32.GetCurrentThreadId()
        self.handle = user32.SetWindowsHookExW(WH_KEYBOARD_LL, self._proc, None, 0)
        if not self.handle:
            return
        msg = wt.MSG()
        # 钩子需要在本线程的消息循环里才收得到回调
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))

    def _callback(self, code, wparam, lparam):
        try:
            if code == 0 and wparam in (WM_KEYDOWN, WM_SYSKEYDOWN):
                info = ctypes.cast(lparam, ctypes.POINTER(KBDLLHOOKSTRUCT)).contents
                if info.vkCode == self.vk and info.dwExtraInfo != SELF_TAG:
                    self.on_hotkey()
        except Exception:
            pass
        return user32.CallNextHookEx(None, code, wparam, lparam)

    def stop(self) -> None:
        try:
            if self.handle:
                user32.UnhookWindowsHookEx(self.handle)
                self.handle = None
            if self._tid:
                user32.PostThreadMessageW(self._tid, 0x0012, 0, 0)   # WM_QUIT
        except Exception:
            pass


# ---------------------------------------------------------------- 配置

DEFAULTS = {
    "target": "left",        # left / right / middle / key
    "key_vk": 0,
    "key_name": "",
    "interval": 100,
    "hotkey_vk": 0x75,       # F6
    "hotkey_name": "F6",
}


def _config_path() -> Path:
    try:
        base = Path(__file__).resolve().parent.parent
        if str(base) not in sys.path:
            sys.path.insert(0, str(base))
        import app_paths
        return app_paths.config_dir() / "clicker.json"
    except Exception:
        return Path.home() / "vstart_clicker.json"


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
        for k, v in data.items():
            if k in cfg and isinstance(v, type(cfg[k]) if cfg[k] else True):
                cfg[k] = v
            elif k in cfg:
                cfg[k] = v
    except Exception:
        pass
    return cfg


def save_config(cfg: dict) -> None:
    try:
        p = _config_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 界面

MOUSE_LABEL = {"left": "鼠标左键", "right": "鼠标右键", "middle": "鼠标中键"}
MOUSE_VK = {"left": 1, "right": 2, "middle": 4}   # 仅用于和热键做冲突判断


def main(argv: list[str] | None = None) -> int:
    cfg = load_config()

    root = tk.Tk()
    root.title("连点器")
    root.overrideredirect(True)
    root.attributes("-topmost", True)
    root.configure(bg=TITLE_LINE)     # 外框颜色

    body = tk.Frame(root, bg=PANEL_BG)
    body.pack(fill="both", expand=True, padx=1, pady=1)

    # ---------- 标题条 ----------
    bar = tk.Canvas(body, width=W - 2, height=TITLE_H, bg=TITLE_BG,
                    highlightthickness=0, bd=0)
    bar.pack(fill="x")
    bar.create_text(12, TITLE_H // 2, text="连点器", anchor="w",
                    fill=FG, font=("Microsoft YaHei UI", 10, "bold"))
    cx = W - 20
    cy = TITLE_H // 2
    for a, b, c, d in ((cx - 5, cy - 5, cx + 5, cy + 5), (cx - 5, cy + 5, cx + 5, cy - 5)):
        bar.create_line(a, b, c, d, fill="#dfe7f1", width=2, capstyle="round", tags=("close",))

    drag = {"x": 0, "y": 0}
    bar.bind("<Button-1>", lambda e: drag.update(x=e.x_root - root.winfo_x(),
                                                 y=e.y_root - root.winfo_y()))
    bar.bind("<B1-Motion>",
             lambda e: root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}"))

    state = {"running": False, "stop": threading.Event(), "thread": None,
             "capturing": None, "pending": False}

    def destroy_all(_e=None):
        state["stop"].set()
        hook.stop()
        save_config(cfg)
        try:
            root.destroy()
        except Exception:
            pass

    bar.tag_bind("close", "<Button-1>", destroy_all)
    root.bind("<Escape>", destroy_all)

    def on_hotkey():
        # 钩子线程里只置标志，交给主线程处理
        state["pending"] = True

    hook = HotkeyHook(on_hotkey)
    hook.vk = int(cfg.get("hotkey_vk") or 0)
    hook.start()

    # ---------- 行 1：连点对象 ----------
    row = tk.Frame(body, bg=PANEL_BG)
    row.pack(fill="x", padx=12, pady=(10, 4))
    tk.Label(row, text="对象", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    target_var = tk.StringVar(value=MOUSE_LABEL.get(cfg["target"], "鼠标左键"))
    if cfg["target"] == "key" and cfg.get("key_name"):
        target_var.set("键盘：" + cfg["key_name"])

    om = tk.OptionMenu(row, target_var, "鼠标左键", "鼠标右键", "鼠标中键", "键盘按键…",
                       command=lambda v: on_target_change(v))
    om.config(bg=BTN_BG, fg=FG, activebackground=BTN_HI, activeforeground=FG,
              relief="flat", bd=0, highlightthickness=0, width=14,
              indicatoron=False,
              font=("Microsoft YaHei UI", 9))
    om["menu"].config(bg=PANEL_BG, fg=FG, activebackground=BTN_HI,
                      activeforeground=FG, bd=0)
    om.pack(side="left", padx=(10, 0))

    # ---------- 行 2：间隔 ----------
    row2 = tk.Frame(body, bg=PANEL_BG)
    row2.pack(fill="x", padx=12, pady=4)
    tk.Label(row2, text="间隔", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    interval_var = tk.StringVar(value=str(cfg.get("interval", 100)))
    ent = tk.Entry(row2, textvariable=interval_var, width=8, bg="#0f151d", fg=FG,
                   insertbackground=FG, relief="flat", justify="center",
                   font=("Consolas", 10))
    ent.pack(side="left", padx=(10, 6), ipady=3)
    tk.Label(row2, text="毫秒", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")

    # ---------- 行 3：热键 ----------
    row3 = tk.Frame(body, bg=PANEL_BG)
    row3.pack(fill="x", padx=12, pady=4)
    tk.Label(row3, text="热键", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    hot_var = tk.StringVar(value=str(cfg.get("hotkey_name") or "F6"))
    hot_lbl = tk.Label(row3, textvariable=hot_var, bg="#0f151d", fg=FG, width=8,
                       font=("Consolas", 10))
    hot_lbl.pack(side="left", padx=(10, 6), ipady=3)

    def begin_hotkey_capture():
        state["capturing"] = "hotkey"
        hot_var.set("按一下…")
        root.focus_force()

    tk.Button(row3, text="更改", bg=BTN_BG, fg=FG, activebackground=BTN_HI,
              activeforeground=FG, relief="flat", bd=0, padx=10,
              font=("Microsoft YaHei UI", 9),
              command=begin_hotkey_capture).pack(side="left")

    # ---------- 开始 / 停止 ----------
    start_btn = tk.Button(body, text="开始连点", bg=BTN_ON, fg="#ffffff",
                          activebackground="#3c9b66", activeforeground="#ffffff",
                          relief="flat", bd=0, font=("Microsoft YaHei UI", 10, "bold"))
    start_btn.pack(fill="x", padx=12, pady=(10, 4), ipady=6)

    status = tk.Label(body, text="已停止", bg=PANEL_BG, fg=FG_DIM,
                      font=("Microsoft YaHei UI", 9))
    status.pack(pady=(0, 8))

    # ---------- 连点线程 ----------
    def worker(which: str, vk: int, delay: float, stop: threading.Event) -> None:
        while not stop.is_set():
            if which == "key":
                press_key(vk)
            else:
                click_mouse(which)
            if stop.wait(delay):
                break

    def current_target() -> tuple[str, int]:
        label = target_var.get()
        for key, name in MOUSE_LABEL.items():
            if label == name:
                return key, 0
        return "key", int(cfg.get("key_vk") or 0)

    def parse_interval() -> float | None:
        try:
            ms = int(str(interval_var.get()).strip())
        except Exception:
            return None
        if ms < 10 or ms > 600000:
            return None
        return ms / 1000.0

    def update_ui(running: bool) -> None:
        state["running"] = running
        if running:
            start_btn.config(text="停止连点", bg=BTN_OFF, activebackground="#c04a4a")
            status.config(text="运行中… 再按一次热键停止", fg="#8fe0b0")
            ent.config(state="disabled")
            om.config(state="disabled")
        else:
            start_btn.config(text="开始连点", bg=BTN_ON, activebackground="#3c9b66")
            status.config(text="已停止", fg=FG_DIM)
            ent.config(state="normal")
            om.config(state="normal")

    def stop_clicking() -> None:
        state["stop"].set()
        state["thread"] = None
        update_ui(False)

    def start_clicking() -> None:
        which, vk = current_target()
        delay = parse_interval()
        if delay is None:
            status.config(text="间隔需在 10 ~ 600000 毫秒之间", fg="#ff9f9f")
            return
        if which == "key" and not vk:
            status.config(text="请先在“对象”里按一个键盘按键", fg="#ff9f9f")
            begin_key_capture()
            return
        if which == "key" and vk == hook.vk:
            status.config(text="连点键不能和热键相同", fg="#ff9f9f")
            return
        cfg["interval"] = int(delay * 1000)
        cfg["target"] = which
        save_config(cfg)
        state["stop"] = threading.Event()
        t = threading.Thread(target=worker, args=(which, vk, delay, state["stop"]),
                             daemon=True)
        state["thread"] = t
        t.start()
        update_ui(True)

    def toggle() -> None:
        if state["running"]:
            stop_clicking()
        else:
            start_clicking()

    start_btn.config(command=toggle)

    # ---------- 键盘捕获 ----------
    def begin_key_capture():
        state["capturing"] = "key"
        target_var.set("按一下要连点的键…")
        root.focus_force()

    def on_key(e):
        mode = state["capturing"]
        if not mode:
            return
        vk = int(e.keycode)
        name = e.keysym
        if name in ("Escape",):
            state["capturing"] = None
            if mode == "hotkey":
                hot_var.set(cfg.get("hotkey_name") or "F6")
            else:
                target_var.set(MOUSE_LABEL.get(cfg.get("target", "left"), "鼠标左键"))
            return
        if mode == "hotkey":
            cfg["hotkey_vk"] = vk
            cfg["hotkey_name"] = name
            hook.vk = vk
            hot_var.set(name)
            state["capturing"] = None
            status.config(text=f"热键已设为 {name}", fg=FG_DIM)
        else:
            cfg["target"] = "key"
            cfg["key_vk"] = vk
            cfg["key_name"] = name
            target_var.set("键盘：" + name)
            state["capturing"] = None
            status.config(text=f"连点键已设为 {name}", fg=FG_DIM)
        save_config(cfg)

    root.bind("<KeyPress>", on_key)

    def on_target_change(_value=None):
        label = target_var.get()
        if label == "键盘按键…":
            begin_key_capture()
            return
        for key, name in MOUSE_LABEL.items():
            if label == name:
                cfg["target"] = key
                save_config(cfg)
                return

    # ---------- 轮询热键 ----------
    def poll():
        if state["pending"]:
            state["pending"] = False
            toggle()
        root.after(30, poll)

    poll()

    def check_hook():
        if state["capturing"]:
            return
        if getattr(hook, "handle", None) is None:
            status.config(text="全局热键没挂上，请用按钮开始/停止", fg="#ff9f9f")

    root.after(900, check_hook)

    try:
        root.update_idletasks()
        w, h = root.winfo_width(), root.winfo_height()
        x = root.winfo_screenwidth() - w - 60
        y = 220
        root.geometry(f"+{x}+{y}")
    except Exception:
        pass

    root.mainloop()
    hook.stop()
    save_config(cfg)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))