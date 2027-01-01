# -*- coding: utf-8 -*-
"""万年历（内置原生插件，替换原版那个 VB6 小 exe）。

功能
----
* 月历：公历主格 + 农历小字，节气/节日/法定假期（休·班）标记，点格看详情；
* 今日卡：公历、农历、干支、生肖、星座、节气倒计时；
* 黄历：宜 / 忌 / 冲煞 / 值神 / 纳音 / 彭祖百忌 / 吉神宜趋；
* 每日一句：联网取一言，当天固定，离线回落内置语录；
* 历史上的今天：内置 365 天本地数据，不联网；
* 提醒事项：写入主程序「计划任务管理」，用其中的「弹窗提醒」动作触发；
* 倒数日：按天倒计时，可按需在当天生成一条提醒；
* 法定假期：内置近四年数据，按年自动联网补新；
* 托盘常驻：关窗口缩到任务栏托盘，双击图标回来。

数据都在 config/calendar/ 下：reminders.json、countdowns.json、
holidays/<年>.json、quote.json。文件损坏只会丢对应数据，不影响启动。
"""
from __future__ import annotations

import ctypes
import datetime as dt
import json
import queue
import sys
import threading
import tkinter as tk
import tkinter.font as tkfont
import uuid
from ctypes import wintypes
from pathlib import Path
from tkinter import messagebox, ttk

HERE = Path(__file__).resolve().parent
# 注意：不要把 plugins 目录塞进 sys.path。这里有个 calendar.py，
# 一旦它变成可被 `import calendar` 找到的模块，标准库 calendar 就会被顶掉
# （datetime.strptime / task_engine 都会崩）。兄弟模块一律按文件路径加载。
for _cand in (HERE.parent, ):                     # 源码运行时能找到 app_paths / task_engine
    if (_cand / "app_paths.py").exists() and str(_cand) not in sys.path:
        sys.path.insert(0, str(_cand))


def _load_sibling(mod_name: str, file_name: str):
    import importlib.util
    path = HERE / file_name
    spec = importlib.util.spec_from_file_location(mod_name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


cd = _load_sibling("mstart_calendar_data", "calendar_data.py")   # noqa: E402

try:
    import task_engine                                # noqa: E402
except Exception:                                     # pragma: no cover
    task_engine = None

FONT = "Microsoft YaHei"
F_TITLE = (FONT, 20, "bold")
F_BIG = (FONT, 34, "bold")
F_DAY = (FONT, 13, "bold")
F_SMALL = (FONT, 8)
F_FEST = (FONT, 8)
F_DOT = (FONT, 7)
F_NORMAL = (FONT, 9)
F_MID = (FONT, 10)
F_SECTION = (FONT, 10, "bold")

BG = "#f3f4f6"
CARD = "#ffffff"
RED = "#b93a2b"
RED_SOFT = "#f7ece9"
TXT = "#262626"
MUT = "#8a8a8a"
GOLD = "#bf8b35"
GREEN = "#1f7a4d"
LINE = "#e3e5e8"
SELECT_BG = "#f4e3dd"

REPEAT_LABELS = [("none", "不重复"), ("yearly", "每年"), ("monthly", "每月"),
                 ("weekly", "每周"), ("daily", "每天")]


# ================================================================ 小工具

def _cfg_root() -> Path:
    return Path(cd.calendar_dir())


def _read_json(path: Path, default):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except Exception:
        return default


def _write_json(path: Path, data) -> str | None:
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(path)
        return None
    except Exception as exc:                       # noqa: BLE001
        return f"{type(exc).__name__}: {exc}"


def _launcher_path() -> Path:
    import app_paths
    return Path(app_paths.config_dir()) / "launcher.json"


def _icon_path() -> Path | None:
    for cand in (HERE.with_name("calendar_assets") / "calendar.ico",
                 Path(calendar_data_app_dir()) / "Plugins" / "万年历" / "Main1.ico"):
        try:
            if cand and Path(cand).exists():
                return Path(cand)
        except Exception:
            continue
    return None


def calendar_data_app_dir() -> str:
    try:
        import app_paths
        return str(app_paths.app_dir())
    except Exception:
        return str(HERE.parent)


def _parse_date(text: str) -> dt.date | None:
    text = (text or "").strip().replace("/", "-").replace(".", "-")
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M", "%m-%d"):
        try:
            got = dt.datetime.strptime(text, fmt)
            if fmt == "%m-%d":
                got = got.replace(year=dt.date.today().year)
            return got.date()
        except ValueError:
            continue
    return None


def _hm(text: str) -> tuple[int, int]:
    try:
        h, m = (text or "").replace("：", ":").split(":")[:2]
        return max(0, min(23, int(h))), max(0, min(59, int(m)))
    except Exception:
        return 9, 0


def _days_left(date_str: str) -> int:
    d = _parse_date(date_str)
    return (d - dt.date.today()).days if d else 0


def _log_bg(where: str, exc=None) -> None:
    try:
        print(f"[calendar] {where}: {exc!r}")
    except Exception:
        pass


# ================================================================ 计划任务桥

class TaskBridge:
    """把日历提醒写进主程序 launcher.json 的 tasks（动作 = 弹窗提醒）。

    主程序每秒会检查 launcher.json 是否被外部改过，发现变化就重载 tasks，
    所以这里写完不需要通知主程序。写入一律临时文件 + 原子替换，避免读到半个文件。
    """

    def __init__(self):
        self.last_error = ""

    # ---- 读写 launcher.json
    def _load(self) -> dict:
        p = _launcher_path()
        for _ in range(3):
            data = _read_json(p, None)
            if isinstance(data, dict):
                return data
        return {}

    def _save(self, cfg: dict) -> bool:
        try:
            p = _launcher_path()
            tmp = p.with_name("launcher.json.tmp")
            tmp.write_text(json.dumps(cfg, ensure_ascii=False, indent=1), encoding="utf-8")
            tmp.replace(p)
            return True
        except Exception as exc:                   # noqa: BLE001
            self.last_error = f"写计划任务失败：{type(exc).__name__}: {exc}"
            return False

    # ---- 触发器
    def build_trigger(self, rec: dict) -> dict | None:
        time_text = rec.get("time") or "09:00"
        repeat = rec.get("repeat") or "none"
        if rec.get("mode") == "lunar":
            target = cd.next_lunar_occurrence(int(rec.get("lm") or 1), int(rec.get("ld") or 1))
            if target is None:
                return None
            if repeat == "none":
                return {"kind": "once", "at": f"{target.isoformat()} {time_text}:00"}
            return {"kind": "yearly", "month": target.month, "day": target.day, "time": time_text}
        d = _parse_date(rec.get("date") or "")
        if d is None:
            return None
        if repeat == "none":
            return {"kind": "once", "at": f"{d.isoformat()} {time_text}:00"}
        if repeat == "daily":
            return {"kind": "daily", "time": time_text}
        if repeat == "weekly":
            return {"kind": "weekly", "days": [d.weekday()], "time": time_text}
        if repeat == "monthly":
            return {"kind": "monthly", "day": d.day, "time": time_text}
        return {"kind": "yearly", "month": d.month, "day": d.day, "time": time_text}

    def _remind_text(self, rec: dict) -> str:
        title = rec.get("title") or "万年历提醒"
        note = (rec.get("note") or "").strip()
        d = _parse_date(rec.get("date") or "")
        head = f"今天是 {d.month}月{d.day}日" if d else "今天"
        return f"{title}\n{head}（{rec.get('time') or '09:00'}）" + (f"\n{note}" if note else "")

    # ---- 同步一条提醒
    def sync(self, rec: dict) -> str | None:
        """成功返回 None；失败返回原因。提醒记录里的 task_id 会被就地更新。"""
        cfg = self._load()
        tasks = cfg.get("tasks")
        if not isinstance(tasks, list):
            tasks = []
            cfg["tasks"] = tasks
        tid = rec.get("task_id") or ""
        task = next((t for t in tasks if isinstance(t, dict) and t.get("id") == tid), None)
        trig = self.build_trigger(rec)
        if rec.get("enabled", True) is False or trig is None:
            if task is not None:
                task["enabled"] = False
                task["next_run"] = ""
            self._save(cfg)
            return None
        if task is None:
            tid = task_engine.new_id() if task_engine else "t-" + uuid.uuid4().hex[:8]
            task = {"id": tid, "name": f"万年历 · {rec.get('title') or '提醒'}",
                    "enabled": True, "created": dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "last_run": "", "run_count": 0}
            tasks.append(task)
            rec["task_id"] = tid
        task["name"] = f"万年历 · {rec.get('title') or '提醒'}"
        task["enabled"] = True
        task["trigger"] = trig
        task["action"] = {"kind": "remind", "title": "万年历提醒",
                          "text": self._remind_text(rec)}
        opts = task.get("options")
        if not isinstance(opts, dict):
            opts = {}
        opts.setdefault("confirm", False)
        opts.setdefault("catch_up", False)
        opts.setdefault("silent", False)
        task["options"] = opts
        if task_engine:
            try:
                task_engine.normalize(task)
                task_engine.refresh_next(task)
            except Exception:
                task["next_run"] = ""
        if not self._save(cfg):
            return self.last_error
        return None

    def remove(self, rec: dict) -> None:
        tid = rec.get("task_id") or ""
        if not tid:
            return
        cfg = self._load()
        tasks = [t for t in (cfg.get("tasks") or [])
                 if not (isinstance(t, dict) and t.get("id") == tid)]
        cfg["tasks"] = tasks
        self._save(cfg)

    def next_run_text(self, task_id: str) -> str:
        cfg = self._load()
        for t in cfg.get("tasks") or []:
            if isinstance(t, dict) and t.get("id") == task_id:
                return t.get("next_run") or ("已停用" if not t.get("enabled", True) else "")
        return ""


# ================================================================ 托盘

class _Tray:
    """ctypes 实现的任务栏托盘图标（项目里没有现成的托盘实现）。

    子线程跑消息循环，事件只往队列里放；Tk 侧每 300ms 取一次，绝不跨线程碰控件。
    """

    WM_TRAY = 0x0400 + 20          # WM_APP + 20
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIF_MESSAGE, NIF_ICON, NIF_TIP = 0x1, 0x2, 0x4
    WM_LBUTTONDBLCLK, WM_RBUTTONUP, WM_LBUTTONUP = 0x0203, 0x0205, 0x0202
    IMAGE_ICON, LR_LOADFROMFILE, LR_DEFAULTSIZE = 1, 0x10, 0x40

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD), ("hWnd", wintypes.HWND), ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT), ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON), ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD), ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256), ("uVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64), ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", wintypes.BYTE * 16), ("hBalloonIcon", wintypes.HICON),
        ]

    def __init__(self, icon: Path | None, tip: str):
        self.events: queue.Queue[str] = queue.Queue()
        self._icon = str(icon) if icon else ""
        self._tip = tip[:120]
        self._thread: threading.Thread | None = None
        self._hwnd = None
        self._nid = None
        self.ok = False

    # ---- 生命周期
    def start(self) -> bool:
        self._thread = threading.Thread(target=self._run, name="calendar-tray", daemon=True)
        self._thread.start()
        return True

    def stop(self) -> None:
        try:
            if self._hwnd:
                ctypes.windll.user32.PostMessageW(self._hwnd, 0x0010, 0, 0)   # WM_CLOSE
        except Exception:
            pass

    def _run(self) -> None:
        user32 = ctypes.windll.user32
        kernel32 = ctypes.windll.kernel32
        shell32 = ctypes.windll.shell32
        WNDPROC = ctypes.WINFUNCTYPE(wintypes.LPARAM, wintypes.HWND, wintypes.UINT,
                                     wintypes.WPARAM, wintypes.LPARAM)

        class WNDCLASSW(ctypes.Structure):
            _fields_ = [("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
                        ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                        ("hInstance", wintypes.HINSTANCE), ("hIcon", wintypes.HICON),
                        ("hCursor", wintypes.HANDLE), ("hbrBackground", wintypes.HBRUSH),
                        ("lpszMenuName", wintypes.LPCWSTR), ("lpszClassName", wintypes.LPCWSTR)]

        tray = self

        def _proc(hwnd, msg, wparam, lparam):
            if msg == tray.WM_TRAY:
                if lparam == tray.WM_LBUTTONDBLCLK:
                    tray.events.put("show")
                elif lparam == tray.WM_RBUTTONUP:
                    tray.events.put("menu")
                return 0
            if msg == 0x0010:                                    # WM_CLOSE
                user32.DestroyWindow(hwnd)
                return 0
            if msg == 0x0002:                                    # WM_DESTROY
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        self._wndproc = WNDPROC(_proc)
        hinst = kernel32.GetModuleHandleW(None)
        cls_name = "MStartCalendarTrayWnd"
        wc = WNDCLASSW()
        wc.lpfnWndProc = self._wndproc
        wc.hInstance = hinst
        wc.lpszClassName = cls_name
        atom = user32.RegisterClassW(ctypes.byref(wc))
        if not atom:
            self.events.put("error")
            return
        # 隐藏的顶层窗口（不设 WS_VISIBLE，不会出现在任务栏/Alt+Tab），
        # 只用来收托盘图标的消息。
        hwnd = user32.CreateWindowExW(0, cls_name, cls_name, 0, 0, 0, 0, 0,
                                      None, None, hinst, None)
        if not hwnd:
            self.events.put("error")
            return
        self._hwnd = hwnd
        nid = self.NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(self.NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = self.NIF_MESSAGE | self.NIF_ICON | self.NIF_TIP
        nid.uCallbackMessage = self.WM_TRAY
        icon_handle = 0
        if self._icon:
            icon_handle = user32.LoadImageW(None, self._icon, self.IMAGE_ICON, 16, 16,
                                            self.LR_LOADFROMFILE | self.LR_DEFAULTSIZE)
        if not icon_handle:
            icon_handle = user32.LoadIconW(None, wintypes.LPCWSTR(32512))   # IDI_APPLICATION
        nid.hIcon = icon_handle
        nid.szTip = self._tip
        self._nid = nid
        if not shell32.Shell_NotifyIconW(self.NIM_ADD, ctypes.byref(nid)):
            self.events.put("error")
            return
        self.ok = True
        self.events.put("ready")
        msg = wintypes.MSG()
        while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
            user32.TranslateMessage(ctypes.byref(msg))
            user32.DispatchMessageW(ctypes.byref(msg))
        try:
            shell32.Shell_NotifyIconW(self.NIM_DELETE, ctypes.byref(nid))
            if icon_handle:
                user32.DestroyIcon(icon_handle)
        except Exception:
            pass
        self._hwnd = None


# ================================================================ 提醒数据

class Store:
    """reminders.json / countdowns.json 的读写，带 schema 兜底。"""

    def __init__(self):
        self.reminders: list[dict] = []
        self.countdowns: list[dict] = []
        self.load()

    @property
    def _rpath(self) -> Path:
        return _cfg_root() / "reminders.json"

    @property
    def _cpath(self) -> Path:
        return _cfg_root() / "countdowns.json"

    def load(self) -> None:
        raw = _read_json(self._rpath, [])
        out = []
        for it in raw if isinstance(raw, list) else []:
            if not isinstance(it, dict):
                continue
            rec = {
                "id": str(it.get("id") or "r-" + uuid.uuid4().hex[:8]),
                "title": str(it.get("title") or "")[:60],
                "mode": "lunar" if it.get("mode") == "lunar" else "solar",
                "date": str(it.get("date") or ""),
                "lm": int(it.get("lm") or 1),
                "ld": int(it.get("ld") or 1),
                "time": str(it.get("time") or "09:00"),
                "repeat": it.get("repeat") if it.get("repeat") in dict(REPEAT_LABELS) else "none",
                "note": str(it.get("note") or ""),
                "task_id": str(it.get("task_id") or ""),
                "enabled": bool(it.get("enabled", True)),
            }
            if rec["title"]:
                out.append(rec)
        self.reminders = out
        raw = _read_json(self._cpath, [])
        cd_out = []
        for it in raw if isinstance(raw, list) else []:
            if not isinstance(it, dict):
                continue
            rec = {
                "id": str(it.get("id") or "c-" + uuid.uuid4().hex[:8]),
                "title": str(it.get("title") or "")[:60],
                "date": str(it.get("date") or ""),
                "note": str(it.get("note") or ""),
            }
            if rec["title"] and _parse_date(rec["date"]):
                cd_out.append(rec)
        self.countdowns = cd_out

    def save_reminders(self) -> str | None:
        return _write_json(self._rpath, self.reminders)

    def save_countdowns(self) -> str | None:
        return _write_json(self._cpath, self.countdowns)


# ================================================================ 提醒编辑窗口

class ReminderDialog(tk.Toplevel):
    def __init__(self, master, rec: dict | None = None):
        super().__init__(master)
        self.result = None
        self.title("编辑提醒" if rec else "新增提醒")
        self.transient(master)
        self.resizable(False, False)
        self.configure(bg=BG)
        self.geometry(f"420x330+{(self.winfo_screenwidth() - 420) // 2}"
                      f"+{(self.winfo_screenheight() - 330) // 2}")
        rec = rec or {}
        body = tk.Frame(self, bg=BG, padx=14, pady=12)
        body.pack(fill="both", expand=True)

        tk.Label(body, text="提醒标题", bg=BG, font=F_NORMAL, anchor="w").grid(
            row=0, column=0, sticky="w")
        self.e_title = tk.Entry(body, font=F_NORMAL, width=34)
        self.e_title.grid(row=1, column=0, columnspan=6, sticky="we", pady=(2, 10))

        self.var_mode = tk.StringVar(value=rec.get("mode") or "solar")
        mode_row = tk.Frame(body, bg=BG)
        mode_row.grid(row=2, column=0, columnspan=6, sticky="w")
        tk.Label(mode_row, text="日期类型", bg=BG, font=F_NORMAL).pack(side="left")
        tk.Radiobutton(mode_row, text="公历", value="solar", variable=self.var_mode, bg=BG,
                       font=F_NORMAL, command=self._mode_changed).pack(side="left", padx=(10, 4))
        tk.Radiobutton(mode_row, text="农历（每年）", value="lunar", variable=self.var_mode, bg=BG,
                       font=F_NORMAL, command=self._mode_changed).pack(side="left")

        self.f_solar = tk.Frame(body, bg=BG)
        tk.Label(self.f_solar, text="日期", bg=BG, font=F_NORMAL).pack(side="left")
        self.e_date = tk.Entry(self.f_solar, font=F_NORMAL, width=14)
        self.e_date.pack(side="left", padx=(6, 6))
        tk.Label(self.f_solar, text="YYYY-MM-DD", bg=BG, fg=MUT, font=F_SMALL).pack(side="left")

        self.f_lunar = tk.Frame(body, bg=BG)
        tk.Label(self.f_lunar, text="农历", bg=BG, font=F_NORMAL).pack(side="left")
        self.sp_lm = tk.Spinbox(self.f_lunar, from_=1, to=12, width=4, font=F_NORMAL)
        self.sp_lm.pack(side="left", padx=(6, 2))
        tk.Label(self.f_lunar, text="月", bg=BG, font=F_NORMAL).pack(side="left")
        self.sp_ld = tk.Spinbox(self.f_lunar, from_=1, to=30, width=4, font=F_NORMAL)
        self.sp_ld.pack(side="left", padx=(6, 2))
        tk.Label(self.f_lunar, text="日", bg=BG, font=F_NORMAL).pack(side="left")
        tk.Label(self.f_lunar, text="（按农历算，遇小月三十自动顺延到廿九）", bg=BG, fg=MUT,
                 font=F_SMALL).pack(side="left", padx=(8, 0))

        row4 = tk.Frame(body, bg=BG)
        row4.grid(row=4, column=0, columnspan=6, sticky="we", pady=(2, 8))
        tk.Label(row4, text="时间", bg=BG, font=F_NORMAL).pack(side="left")
        self.sp_h = tk.Spinbox(row4, from_=0, to=23, width=4, font=F_NORMAL, format="%02.0f")
        self.sp_h.pack(side="left", padx=(6, 2))
        tk.Label(row4, text="时", bg=BG, font=F_NORMAL).pack(side="left")
        self.sp_m = tk.Spinbox(row4, from_=0, to=59, width=4, font=F_NORMAL, format="%02.0f")
        self.sp_m.pack(side="left", padx=(6, 2))
        tk.Label(row4, text="分", bg=BG, font=F_NORMAL).pack(side="left")
        tk.Label(row4, text="    重复", bg=BG, font=F_NORMAL).pack(side="left")
        self.cb_repeat = ttk.Combobox(row4, width=7, state="readonly",
                                      values=[label for _k, label in REPEAT_LABELS])
        self.cb_repeat.pack(side="left", padx=(6, 0))

        tk.Label(body, text="备注（可留空）", bg=BG, font=F_NORMAL, anchor="w").grid(
            row=5, column=0, sticky="w")
        self.e_note = tk.Entry(body, font=F_NORMAL)
        self.e_note.grid(row=6, column=0, columnspan=6, sticky="we", pady=(2, 4))

        tk.Label(body, text="保存后会在主程序「计划任务管理」里生成一条同名任务，"
                            "动作用的是「弹窗提醒」。", bg=BG, fg=MUT, font=F_SMALL,
                 wraplength=380, justify="left").grid(row=7, column=0, columnspan=6,
                                                      sticky="w", pady=(6, 6))

        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=14, pady=(0, 12))
        tk.Button(bar, text="保存", width=9, command=self._ok).pack(side="right", padx=4)
        tk.Button(bar, text="取消", width=9, command=self.destroy).pack(side="right")

        # 填值
        self.e_title.insert(0, rec.get("title") or "")
        self.e_date.insert(0, rec.get("date") or dt.date.today().isoformat())
        self.sp_lm.delete(0, "end"); self.sp_lm.insert(0, str(rec.get("lm") or 1))
        self.sp_ld.delete(0, "end"); self.sp_ld.insert(0, str(rec.get("ld") or 1))
        h, m = _hm(rec.get("time") or "09:00")
        self.sp_h.delete(0, "end"); self.sp_h.insert(0, f"{h:02d}")
        self.sp_m.delete(0, "end"); self.sp_m.insert(0, f"{m:02d}")
        label = dict(REPEAT_LABELS).get(rec.get("repeat") or "none", "不重复")
        self.cb_repeat.set(label)
        self.e_note.insert(0, rec.get("note") or "")
        self._mode_changed()

        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.after(60, lambda: (self.lift(), self.e_title.focus_set()))
        self.grab_set()

    def _mode_changed(self):
        lunar = self.var_mode.get() == "lunar"
        if lunar:
            self.f_solar.grid_remove()
            self.f_lunar.grid(row=3, column=0, columnspan=6, sticky="we", pady=(8, 6))
            self.cb_repeat.set("每年")
            self.cb_repeat.configure(state="disabled")
        else:
            self.f_lunar.grid_remove()
            self.f_solar.grid(row=3, column=0, columnspan=6, sticky="we", pady=(8, 6))
            self.cb_repeat.configure(state="readonly")
            if self.cb_repeat.get() == "每年" and not self.e_date.get().strip():
                self.cb_repeat.set("不重复")

    def _ok(self):
        title = self.e_title.get().strip()
        if not title:
            messagebox.showwarning("万年历", "请填写提醒标题", parent=self)
            return
        mode = self.var_mode.get()
        repeat = "yearly" if mode == "lunar" else \
            dict((v, k) for k, v in REPEAT_LABELS).get(self.cb_repeat.get(), "none")
        date_text = self.e_date.get().strip()
        if mode == "solar" and _parse_date(date_text) is None:
            messagebox.showwarning("万年历", "日期格式应为 2026-12-23", parent=self)
            return
        try:
            hh = int(float(self.sp_h.get()))
            mm = int(float(self.sp_m.get()))
        except Exception:
            hh, mm = 9, 0
        self.result = {
            "title": title,
            "mode": mode,
            "date": _parse_date(date_text).isoformat() if mode == "solar" else "",
            "lm": max(1, min(12, int(float(self.sp_lm.get() or 1)))),
            "ld": max(1, min(30, int(float(self.sp_ld.get() or 1)))),
            "time": f"{max(0, min(23, hh)):02d}:{max(0, min(59, mm)):02d}",
            "repeat": repeat,
            "note": self.e_note.get().strip(),
        }
        self.destroy()


class CountdownDialog(tk.Toplevel):
    def __init__(self, master, rec: dict | None = None):
        super().__init__(master)
        self.result = None
        self.title("编辑倒数日" if rec else "新增倒数日")
        self.transient(master)
        self.resizable(False, False)
        self.configure(bg=BG)
        self.geometry(f"380x240+{(self.winfo_screenwidth() - 380) // 2}"
                      f"+{(self.winfo_screenheight() - 240) // 2}")
        rec = rec or {}
        body = tk.Frame(self, bg=BG, padx=14, pady=12)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="名称", bg=BG, font=F_NORMAL, anchor="w").pack(fill="x")
        self.e_title = tk.Entry(body, font=F_NORMAL)
        self.e_title.pack(fill="x", pady=(2, 8))
        tk.Label(body, text="目标日期（YYYY-MM-DD）", bg=BG, font=F_NORMAL, anchor="w").pack(fill="x")
        self.e_date = tk.Entry(body, font=F_NORMAL)
        self.e_date.pack(fill="x", pady=(2, 8))
        tk.Label(body, text="备注（可留空）", bg=BG, font=F_NORMAL, anchor="w").pack(fill="x")
        self.e_note = tk.Entry(body, font=F_NORMAL)
        self.e_note.pack(fill="x", pady=(2, 8))
        self.e_title.insert(0, rec.get("title") or "")
        self.e_date.insert(0, rec.get("date") or dt.date.today().isoformat())
        self.e_note.insert(0, rec.get("note") or "")
        bar = tk.Frame(self, bg=BG)
        bar.pack(fill="x", padx=14, pady=(0, 12))
        tk.Button(bar, text="保存", width=9, command=self._ok).pack(side="right", padx=4)
        tk.Button(bar, text="取消", width=9, command=self.destroy).pack(side="right")
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.after(60, lambda: (self.lift(), self.e_title.focus_set()))
        self.grab_set()

    def _ok(self):
        title = self.e_title.get().strip()
        d = _parse_date(self.e_date.get().strip())
        if not title or d is None:
            messagebox.showwarning("万年历", "名称和日期都要填（日期如 2027-01-01）", parent=self)
            return
        self.result = {"title": title, "date": d.isoformat(), "note": self.e_note.get().strip()}
        self.destroy()


# ================================================================ 主窗口

class CalendarApp:
    def __init__(self):
        self.root = tk.Tk()
        self.root.title("万年历")
        self.root.configure(bg=BG)
        self.root.geometry("1000x660")
        self.root.minsize(920, 700)
        icon = _icon_path()
        if icon:
            try:
                self.root.iconbitmap(str(icon))
            except Exception:
                pass
        self.store = Store()
        self.bridge = TaskBridge()
        today = dt.date.today()
        self.view_year, self.view_month = today.year, today.month
        self.selected = today
        self._cell_widgets: list[dict] = []
        self._bgq: queue.Queue = queue.Queue()       # 后台联网结果回到 UI 线程的通道
        self._bg_busy: set[str] = set()
        self._holi_tried: set[int] = set()           # 已试过联网的年份，避免失败后反复重试
        # 字体对象统一在这里建：既给控件用，也用来量文字宽度做省略
        self._f_lunar = tkfont.Font(root=self.root, family=FONT, size=F_SMALL[1])
        self._f_fest = tkfont.Font(root=self.root, family=FONT, size=F_FEST[1])
        self._f_fest9 = tkfont.Font(root=self.root, family=FONT, size=9)
        self._f_fest7 = tkfont.Font(root=self.root, family=FONT, size=7)
        self._f_dot = tkfont.Font(root=self.root, family=FONT, size=F_DOT[1])

        self._build_toolbar()
        self._build_body()
        self._build_status()
        self.render_month()
        self.show_day(today)
        self.refresh_reminders()
        self.refresh_countdowns()
        self.refresh_holidays()

        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self._tray = _Tray(icon, "万年历 — 双击打开")
        self._tray.start()
        self._tray_menu = tk.Menu(self.root, tearoff=0)
        self._tray_menu.add_command(label="显示万年历", command=self.show_window)
        self._tray_menu.add_command(label="今日提醒", command=self._tray_today)
        self._tray_menu.add_separator()
        self._tray_menu.add_command(label="退出", command=self.quit)
        self.root.after(300, self._poll_tray)

        # 内置农历提醒在每年日期会变，打开时校正一次计划任务
        self.root.after(800, self.sync_lunar_reminders)

        # 联网内容一律后台取，界面先渲染本地数据
        self.root.after(150, self._poll_bg)
        self.root.after(400, self._warm_net)

    # ---------------- 后台任务（联网不阻塞界面）
    def _bg(self, name: str, fn, done=None):
        """在守护线程里跑 fn，结果回到 UI 线程交给 done；同名任务不重复排队。"""
        if name in self._bg_busy:
            return
        self._bg_busy.add(name)

        def work():
            try:
                res, err = fn(), None
            except Exception as exc:              # noqa: BLE001
                res, err = None, exc
            self._bgq.put((name, done, res, err))

        threading.Thread(target=work, name=f"cal-bg-{name}", daemon=True).start()

    def _poll_bg(self):
        try:
            while True:
                name, done, res, err = self._bgq.get_nowait()
                self._bg_busy.discard(name)
                if done:
                    try:
                        done(res, err)
                    except Exception as exc:      # noqa: BLE001
                        _log_bg(f"bg callback {name}", exc)
        except queue.Empty:
            pass
        except Exception as exc:                  # noqa: BLE001
            _log_bg("poll_bg", exc)
        self.root.after(200, self._poll_bg)

    def _warm_net(self):
        """预取今日一句 + 今明两年的放假安排（都在后台）。"""
        def got_quote(q, _err):
            if not isinstance(q, dict) or not q.get("text"):
                return
            _QUOTE_HOLDER["data"] = q
            if self.selected == dt.date.today():
                self.lbl_quote.configure(text="“" + q.get("text", "") + "”")
                self.lbl_quote_from.configure(
                    text=("— " + q.get("from", "")) if q.get("from") else "")

        self._bg("quote", lambda: cd.quote(), got_quote)

        def got_hol(year):
            def _cb(_res, _err):
                if self.selected.year == year or self.view_year == year:
                    self.render_month()
                    self.refresh_holidays()
            return _cb

        for y in (self.view_year, dt.date.today().year, self.view_year + 1):
            self._bg(f"holi{y}", lambda y=y: cd.update_holidays(y), got_hol(y))

    # ---------------- 界面骨架
    def _build_toolbar(self):
        bar = tk.Frame(self.root, bg=RED, height=52)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        self.btn_prev = tk.Button(bar, text="‹", font=(FONT, 14, "bold"), bd=0, bg=RED, fg="#ffffff",
                                  activebackground=RED, activeforeground="#ffffff",
                                  command=lambda: self.shift_month(-1))
        self.btn_prev.pack(side="left", padx=(10, 0))
        self.lbl_month = tk.Label(bar, text="", font=(FONT, 15, "bold"), bg=RED, fg="#ffffff")
        self.lbl_month.pack(side="left", padx=8)
        self.btn_next = tk.Button(bar, text="›", font=(FONT, 14, "bold"), bd=0, bg=RED, fg="#ffffff",
                                  activebackground=RED, activeforeground="#ffffff",
                                  command=lambda: self.shift_month(1))
        self.btn_next.pack(side="left")
        tk.Button(bar, text="今天", font=F_NORMAL, bd=0, bg="#a43426", fg="#ffffff",
                  activebackground="#8f2c20", activeforeground="#ffffff",
                  padx=12, command=self.goto_today).pack(side="left", padx=(14, 6))
        tk.Button(bar, text="跳转…", font=F_NORMAL, bd=0, bg="#a43426", fg="#ffffff",
                  activebackground="#8f2c20", activeforeground="#ffffff",
                  padx=10, command=self.jump_dialog).pack(side="left")

        self.lbl_lunar_year = tk.Label(bar, text="", font=F_NORMAL, bg=RED, fg="#ffe9d6")
        self.lbl_lunar_year.pack(side="right", padx=12)

    def _build_body(self):
        body = tk.Frame(self.root, bg=BG)
        body.pack(fill="both", expand=True, padx=10, pady=(10, 4))

        left = tk.Frame(body, bg=CARD, highlightthickness=1, highlightbackground=LINE)
        left.pack(side="left", fill="both", expand=True)
        self.left = left

        head = tk.Frame(left, bg=CARD)
        head.pack(fill="x")
        for i, name in enumerate(cd.WEEK):
            lbl = tk.Label(head, text=name, font=(FONT, 9, "bold"), bg=CARD,
                           fg=RED if i >= 5 else "#555555", pady=6)
            lbl.grid(row=0, column=i, sticky="nsew")
        for i in range(7):
            head.columnconfigure(i, weight=1, uniform="wk")

        grid = tk.Frame(left, bg=LINE)
        grid.pack(fill="both", expand=True)
        self.grid_frame = grid
        for i in range(7):
            grid.columnconfigure(i, weight=1, uniform="cell")
        for r in range(6):
            grid.rowconfigure(r, weight=1, uniform="row")
        for r in range(6):
            for c in range(7):
                cell = tk.Frame(grid, bg=CARD, highlightthickness=1, highlightbackground=LINE)
                cell.grid(row=r, column=c, sticky="nsew", padx=(0, 1), pady=(0, 1))
                num = tk.Label(cell, text="", font=F_DAY, bg=CARD, fg=TXT)
                num.place(x=7, y=4)
                badge = tk.Label(cell, text="", font=F_DOT, bg=CARD, fg=RED)
                badge.place(relx=1.0, x=-5, y=6, anchor="ne")
                lunar = tk.Label(cell, text="", font=self._f_lunar, bg=CARD, fg=MUT)
                lunar.place(relx=0.5, y=33, anchor="n")
                fest = tk.Label(cell, text="", font=self._f_fest, bg=CARD, fg=GOLD)
                fest.place(relx=0.5, y=56, anchor="n")
                dot = tk.Label(cell, text="", font=self._f_dot, bg=CARD, fg=GREEN)
                dot.place(relx=1.0, rely=1.0, x=-6, y=-4, anchor="se")
                info = {"frame": cell, "num": num, "badge": badge,
                        "lunar": lunar, "fest": fest, "dot": dot,
                        "_lunar_full": "", "_fest_full": ""}
                self._cell_widgets.append(info)
                cell.bind("<Configure>", lambda _e, w=info: self._fit_cell(w))

        right = tk.Frame(body, bg=BG, width=340)
        right.pack(side="left", fill="both", padx=(10, 0))
        right.pack_propagate(False)
        self.right = right
        self.nb = ttk.Notebook(right)
        self.nb.pack(fill="both", expand=True)
        self.tab_today = tk.Frame(self.nb, bg=CARD)
        self.tab_history = tk.Frame(self.nb, bg=CARD)
        self.tab_remind = tk.Frame(self.nb, bg=CARD)
        self.tab_count = tk.Frame(self.nb, bg=CARD)
        self.tab_holi = tk.Frame(self.nb, bg=CARD)
        self.nb.add(self.tab_today, text=" 今日 ")
        self.nb.add(self.tab_history, text=" 历史 ")
        self.nb.add(self.tab_remind, text=" 提醒 ")
        self.nb.add(self.tab_count, text=" 倒数 ")
        self.nb.add(self.tab_holi, text=" 假期 ")
        self._build_today_tab()
        self._build_history_tab()
        self._build_remind_tab()
        self._build_count_tab()
        self._build_holi_tab()

    def _build_status(self):
        bar = tk.Frame(self.root, bg=BG)
        bar.pack(fill="x", padx=12, pady=(0, 8))
        self.var_status = tk.StringVar(value="农历/黄历数据：内置计算 · 假期：内置+按年更新")
        tk.Label(bar, textvariable=self.var_status, font=F_SMALL, bg=BG, fg=MUT,
                 anchor="w").pack(side="left")
        tk.Label(bar, text="关闭窗口会缩到托盘，双击托盘图标回来", font=F_SMALL, bg=BG,
                 fg=MUT).pack(side="right")

    # ---------------- 今日页
    def _build_today_tab(self):
        f = self.tab_today
        top = tk.Frame(f, bg=CARD)
        top.pack(fill="x", padx=14, pady=(14, 0))
        self.lbl_big = tk.Label(top, text="", font=F_BIG, bg=CARD, fg=RED)
        self.lbl_big.pack(side="left")
        right = tk.Frame(top, bg=CARD)
        right.pack(side="left", padx=(10, 0), pady=(6, 0))
        self.lbl_solar = tk.Label(right, text="", font=(FONT, 11, "bold"), bg=CARD, fg=TXT,
                                  anchor="w")
        self.lbl_solar.pack(fill="x")
        self.lbl_lunar = tk.Label(right, text="", font=F_MID, bg=CARD, fg="#7a5c2e", anchor="w")
        self.lbl_lunar.pack(fill="x")
        self.lbl_gz = tk.Label(right, text="", font=F_SMALL, bg=CARD, fg=MUT, anchor="w")
        self.lbl_gz.pack(fill="x")
        self.btn_back = tk.Button(f, text="← 回到今天", font=F_SMALL, bd=0, bg=CARD, fg="#3b6ea5",
                                  activebackground=CARD, command=self.goto_today)

        box = tk.Frame(f, bg=RED_SOFT)
        box.pack(fill="x", padx=12, pady=(10, 0))
        self.lbl_yi = tk.Label(box, text="", font=F_NORMAL, bg=RED_SOFT, fg="#7a2a1d",
                               justify="left", anchor="w", wraplength=300)
        self.lbl_yi.pack(fill="x", padx=10, pady=(8, 2))
        self.lbl_ji = tk.Label(box, text="", font=F_NORMAL, bg=RED_SOFT, fg="#404040",
                               justify="left", anchor="w", wraplength=300)
        self.lbl_ji.pack(fill="x", padx=10, pady=(0, 2))
        self.lbl_cha = tk.Label(box, text="", font=F_SMALL, bg=RED_SOFT, fg="#6b5b4b",
                                justify="left", anchor="w", wraplength=300)
        self.lbl_cha.pack(fill="x", padx=10, pady=(0, 8))

        q = tk.Frame(f, bg=CARD)
        q.pack(fill="x", padx=12, pady=(10, 0))
        tk.Label(q, text="每日一句", font=F_SECTION, bg=CARD, fg=TXT).pack(anchor="w")
        self.lbl_quote = tk.Label(q, text="", font=F_NORMAL, bg=CARD, fg="#333333",
                                  justify="left", anchor="w", wraplength=310)
        self.lbl_quote.pack(fill="x", pady=(2, 0))
        self.lbl_quote_from = tk.Label(q, text="", font=F_SMALL, bg=CARD, fg=MUT, anchor="e")
        self.lbl_quote_from.pack(fill="x")
        tk.Button(q, text="换一句", font=F_SMALL, bd=0, bg=CARD, fg="#3b6ea5",
                  activebackground=CARD, command=self.roll_quote).pack(anchor="w")

        ex = tk.Frame(f, bg=CARD)
        ex.pack(fill="x", padx=12, pady=(8, 0))
        self.lbl_extra = tk.Label(ex, text="", font=F_SMALL, bg=CARD, fg="#6b6b6b",
                                  justify="left", anchor="w", wraplength=310)
        self.lbl_extra.pack(fill="x")

        hs = tk.Frame(f, bg=CARD)
        hs.pack(fill="x", padx=12, pady=(8, 6))
        tk.Label(hs, text="历史上的今天", font=F_SECTION, bg=CARD, fg=TXT).pack(anchor="w")
        self.lbl_hist_snip = tk.Label(hs, text="", font=F_SMALL, bg=CARD, fg="#4a4a4a",
                                      justify="left", anchor="w", wraplength=310)
        self.lbl_hist_snip.pack(fill="x", pady=(2, 0))

    def _build_history_tab(self):
        f = self.tab_history
        self.lbl_hist_title = tk.Label(f, text="", font=F_SECTION, bg=CARD, fg=TXT)
        self.lbl_hist_title.pack(anchor="w", padx=12, pady=(12, 2))
        wrap = tk.Frame(f, bg=CARD)
        wrap.pack(fill="both", expand=True, padx=12, pady=(0, 10))
        self.txt_hist = tk.Text(wrap, font=F_NORMAL, bd=0, bg=CARD, fg="#333333",
                                wrap="word", height=20, spacing1=2, spacing3=4,
                                padx=2, pady=2, cursor="arrow")
        sb = ttk.Scrollbar(wrap, command=self.txt_hist.yview)
        self.txt_hist.configure(yscrollcommand=sb.set)
        self.txt_hist.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.txt_hist.tag_configure("year", foreground=RED, font=(FONT, 9, "bold"))
        self.txt_hist.tag_configure("fest", foreground=GOLD)
        self.txt_hist.configure(state="disabled")

    def _build_remind_tab(self):
        f = self.tab_remind
        bar = tk.Frame(f, bg=CARD)
        bar.pack(fill="x", padx=10, pady=(10, 4))
        tk.Button(bar, text="新增", width=6, command=self.add_reminder).pack(side="left")
        tk.Button(bar, text="编辑", width=6, command=self.edit_reminder).pack(side="left", padx=4)
        tk.Button(bar, text="删除", width=6, command=self.del_reminder).pack(side="left")
        tk.Button(bar, text="同步", width=6, command=self.sync_all).pack(side="right")
        cols = ("when", "next")
        self.tv_remind = ttk.Treeview(f, columns=cols, show="tree headings", height=12)
        self.tv_remind.heading("#0", text="提醒")
        self.tv_remind.column("#0", width=126, anchor="w")
        self.tv_remind.heading("when", text="时间 · 重复")
        self.tv_remind.column("when", width=112, anchor="w")
        self.tv_remind.heading("next", text="下次触发")
        self.tv_remind.column("next", width=76, anchor="center")
        self.tv_remind.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        self.tv_remind.bind("<Double-Button-1>", lambda _e: self.edit_reminder())
        tk.Label(f, text="提醒写进主程序「计划任务管理 → 弹窗提醒」，主程序在跑就会准时弹窗。",
                 font=F_SMALL, bg=CARD, fg=MUT, wraplength=300, justify="left").pack(
            anchor="w", padx=10, pady=(0, 8))

    def _build_count_tab(self):
        f = self.tab_count
        bar = tk.Frame(f, bg=CARD)
        bar.pack(fill="x", padx=10, pady=(10, 4))
        tk.Button(bar, text="新增", width=6, command=self.add_count).pack(side="left")
        tk.Button(bar, text="编辑", width=6, command=self.edit_count).pack(side="left", padx=4)
        tk.Button(bar, text="删除", width=6, command=self.del_count).pack(side="left")
        cols = ("date", "days")
        self.tv_count = ttk.Treeview(f, columns=cols, show="tree headings", height=13)
        self.tv_count.heading("#0", text="事件")
        self.tv_count.column("#0", width=150, anchor="w")
        self.tv_count.heading("date", text="日期")
        self.tv_count.column("date", width=88, anchor="center")
        self.tv_count.heading("days", text="还有")
        self.tv_count.column("days", width=70, anchor="center")
        self.tv_count.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        self.tv_count.bind("<Double-Button-1>", lambda _e: self.edit_count())
        tk.Label(f, text="倒数日只是记账；需要当天弹窗，就在「提醒」里建一条同日的提醒。",
                 font=F_SMALL, bg=CARD, fg=MUT, wraplength=300, justify="left").pack(
            anchor="w", padx=10, pady=(0, 8))

    def _build_holi_tab(self):
        f = self.tab_holi
        bar = tk.Frame(f, bg=CARD)
        bar.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(bar, text="年份", font=F_NORMAL, bg=CARD).pack(side="left")
        self.sp_hy = tk.Spinbox(bar, from_=2024, to=2035, width=6, font=F_NORMAL,
                                command=self.refresh_holidays)
        self.sp_hy.delete(0, "end")
        self.sp_hy.insert(0, str(dt.date.today().year))
        self.sp_hy.pack(side="left", padx=(4, 6))
        tk.Button(bar, text="查看", width=6, command=self.refresh_holidays).pack(side="left")
        self.btn_holi_upd = tk.Button(bar, text="联网更新", width=8, command=self.update_holidays)
        self.btn_holi_upd.pack(side="right")
        tk.Button(bar, text="清缓存", width=7, command=self.clear_holiday_cache).pack(
            side="right", padx=(0, 6))
        cols = ("name", "flag")
        self.tv_holi = ttk.Treeview(f, columns=cols, show="tree headings", height=15)
        self.tv_holi.heading("#0", text="日期")
        self.tv_holi.column("#0", width=110, anchor="w")
        self.tv_holi.heading("name", text="假期")
        self.tv_holi.column("name", width=110, anchor="w")
        self.tv_holi.heading("flag", text="休/班")
        self.tv_holi.column("flag", width=56, anchor="center")
        self.tv_holi.pack(fill="both", expand=True, padx=10, pady=(0, 8))

    # ---------------- 月历渲染
    def render_month(self):
        cells = cd.month_cells(self.view_year, self.view_month, network=False)
        info = cd.day_info(dt.date(self.view_year, self.view_month, 1))
        self.lbl_month.configure(text=f"{self.view_year}年 {self.view_month}月")
        self.lbl_lunar_year.configure(
            text=f"{info.get('gz_year', '').rstrip('年')}{info.get('shengxiao', '')}年")
        remind_dates = {r.get("date") for r in self.store.reminders if r.get("mode") == "solar"}
        for w, cell in zip(self._cell_widgets, cells):
            date = dt.date.fromisoformat(cell["date"])
            in_month = cell["in_month"]
            bg = CARD if in_month else "#fafafa"
            fg = TXT
            if not in_month:
                fg = "#c3c3c3"
            elif cell["weekend"]:
                fg = RED
            if cell["today"]:
                bg = "#fdf0ec"
            if date == self.selected:
                bg = SELECT_BG
            w["frame"].configure(bg=bg, highlightbackground=RED if date == self.selected else LINE)
            w["num"].configure(text=str(cell["day"]), bg=bg,
                               fg=RED if cell["today"] else fg,
                               font=(FONT, 13, "bold"))
            badge = cell.get("off") or ""
            w["badge"].configure(text=badge, bg=bg,
                                 fg=RED if badge == "休" else "#7a7a7a")
            lunar_color = RED if cell.get("lunar_is_jieqi") else MUT
            if not in_month:
                lunar_color = "#cfcfcf"
            w["_lunar_full"] = cell["lunar"] or ""
            w["lunar"].configure(bg=bg, fg=lunar_color)
            fest = ""
            if cell["festivals"]:
                fest = cell["festivals"][0]
            if fest and fest == cell["lunar"]:          # 节气已经在农历行显示过，别重复
                fest = cell["festivals"][1] if len(cell["festivals"]) > 1 else ""
            if not fest and cell.get("holiday") and cell.get("off") == "休":
                fest = cell["holiday"]
            if fest == cell["lunar"]:
                fest = ""
            w["_fest_full"] = fest
            w["fest"].configure(bg=bg, fg="#bfbfbf" if not in_month else GOLD)
            dot = "●" if cell["date"] in remind_dates else ""
            w["dot"].configure(text=dot, bg=bg, fg=GREEN)
            self._fit_cell(w)
            for key in ("frame", "num", "badge", "lunar", "fest", "dot"):
                w[key].bind("<Button-1>", lambda _e, d=date: self.select_day(d))
        return cells

    # ---------------- 格子内文字自适应（避免黄色节日字被裁掉/压成一条线）
    def _ellipsize(self, text: str, font, width: int) -> str:
        if not text:
            return ""
        if width <= 8:
            return ""
        if font.measure(text) <= width:
            return text
        s = text
        while s and font.measure(s + "…") > width:
            s = s[:-1]
        return (s + "…") if s else ""

    def _fit_cell(self, w: dict):
        fr = w["frame"]
        cw, ch = fr.winfo_width(), fr.winfo_height()
        if cw <= 1 or ch <= 1:
            return
        txt_w = max(12, cw - 10)
        w["lunar"].configure(text=self._ellipsize(w.get("_lunar_full", ""), self._f_lunar, txt_w))
        num_h = w["num"].winfo_reqheight()
        lunar_h = w["lunar"].winfo_reqheight()
        top = 3
        lunar_y = top + num_h + 1
        fest_y = lunar_y + lunar_h

        full = w.get("_fest_full", "")
        # 节日行：优先 9pt，放不下退 8pt，再放不下退 7pt；宽度超了自动省略
        for size in (9, F_FEST[1], 7):
            f = self._f_fest9 if size == 9 else (self._f_fest if size == F_FEST[1] else self._f_fest7)
            w["fest"].configure(font=f)
            text = self._ellipsize(full, f, txt_w)
            w["fest"].configure(text=text)
            if not text or fest_y + w["fest"].winfo_reqheight() <= ch - 2:
                break
        else:
            w["fest"].configure(text="")
        w["lunar"].place_configure(y=lunar_y)
        w["fest"].place_configure(y=fest_y)

    def select_day(self, date: dt.date):
        self.selected = date
        if date.month != self.view_month or date.year != self.view_year:
            self.view_year, self.view_month = date.year, date.month
        self.render_month()
        self.show_day(date)
        self.nb.select(self.tab_today)

    def shift_month(self, delta: int):
        y, m = self.view_year, self.view_month + delta
        if m < 1:
            y, m = y - 1, 12
        elif m > 12:
            y, m = y + 1, 1
        self.view_year, self.view_month = y, m
        self.render_month()

    def goto_today(self):
        today = dt.date.today()
        self.view_year, self.view_month = today.year, today.month
        self.select_day(today)

    def jump_dialog(self):
        d = tk.Toplevel(self.root)
        d.title("跳转")
        d.configure(bg=BG)
        d.transient(self.root)
        d.resizable(False, False)
        d.geometry(f"300x150+{(d.winfo_screenwidth() - 300) // 2}"
                   f"+{(d.winfo_screenheight() - 150) // 2}")
        body = tk.Frame(d, bg=BG, padx=12, pady=10)
        body.pack(fill="both", expand=True)
        tk.Label(body, text="年份", bg=BG, font=F_NORMAL).grid(row=0, column=0)
        sp_y = tk.Spinbox(body, from_=1901, to=2099, width=8, font=F_NORMAL)
        sp_y.delete(0, "end")
        sp_y.insert(0, str(self.view_year))
        sp_y.grid(row=0, column=1, padx=8, pady=6)
        tk.Label(body, text="月份", bg=BG, font=F_NORMAL).grid(row=0, column=2)
        sp_m = tk.Spinbox(body, from_=1, to=12, width=5, font=F_NORMAL)
        sp_m.delete(0, "end")
        sp_m.insert(0, str(self.view_month))
        sp_m.grid(row=0, column=3, padx=8, pady=6)

        def go():
            try:
                y = max(1901, min(2099, int(float(sp_y.get()))))
                m = max(1, min(12, int(float(sp_m.get()))))
            except Exception:
                return
            self.view_year, self.view_month = y, m
            self.render_month()
            d.destroy()

        tk.Button(body, text="跳转", width=8, command=go).grid(row=1, column=1, pady=8)
        tk.Button(body, text="取消", width=8, command=d.destroy).grid(row=1, column=3)
        d.bind("<Return>", lambda _e: go())
        d.bind("<Escape>", lambda _e: d.destroy())
        d.after(60, lambda: (d.lift(), d.grab_set(), sp_y.focus_set()))

    # ---------------- 今日/历史/黄历
    def show_day(self, date: dt.date):
        info = cd.day_info(date)
        self.lbl_big.configure(text=f"{date.day}")
        self.lbl_solar.configure(text=f"{info['solar_text']} {info['weekday']}")
        lunar_line = info.get("lunar_full", "")
        if info.get("festivals"):
            lunar_line += "  ·  " + "  ".join(info["festivals"][:2])
        self.lbl_lunar.configure(text=lunar_line)
        gz = " ".join(x for x in (
            info.get("gz_year", ""), info.get("gz_month", ""), info.get("gz_day", ""),
            info.get("xing_zuo", "")) if x)
        if info.get("jieqi"):
            gz += f"  ·  今日{info['jieqi']}"
        elif info.get("jieqi_next"):
            gz += f"  ·  距{info['jieqi_next']} {info['jieqi_next_days']} 天"
        self.lbl_gz.configure(text=gz)
        if self.selected != dt.date.today():
            self.btn_back.pack(anchor="e", padx=14, pady=(2, 0))
        else:
            self.btn_back.pack_forget()
        yi = info.get("yi") or []
        ji = info.get("ji") or []
        self.lbl_yi.configure(text="宜　" + ("  ".join(yi[:8]) if yi else "—"))
        self.lbl_ji.configure(text="忌　" + ("  ".join(ji[:8]) if ji else "—"))
        extra = []
        if info.get("chong"):
            extra.append(f"冲{info['chong']}")
        if info.get("sha"):
            extra.append(f"煞{info['sha']}方")
        if info.get("tian_shen"):
            extra.append(f"值神{info['tian_shen']}")
        if info.get("zhi_xing"):
            extra.append(f"十二神·{info['zhi_xing']}日")
        if info.get("na_yin"):
            extra.append(f"{info['na_yin']}")
        self.lbl_cha.configure(text="　".join(extra))
        ex_lines = []
        if info.get("ji_shen"):
            ex_lines.append("吉神宜趋　" + "  ".join(info["ji_shen"]))
        if info.get("xiong_sha"):
            ex_lines.append("凶煞宜忌　" + "  ".join(info["xiong_sha"]))
        if info.get("peng_zu"):
            ex_lines.append("彭祖百忌　" + info["peng_zu"])
        if info.get("tian_shen"):
            ex_lines.append(f"值神　{info['tian_shen']}（{info.get('tian_shen_type', '')}"
                            f"·{info.get('tian_shen_luck', '')}）")
        self.lbl_extra.configure(text="\n".join(ex_lines))
        q = _current_quote()
        self.lbl_quote.configure(text="“" + q.get("text", "") + "”")
        self.lbl_quote_from.configure(text=("— " + q.get("from", "")) if q.get("from") else "")
        hist = cd.history(f"{date.month:02d}-{date.day:02d}")
        snips = [f"· {it.get('y', '')}年 {it.get('t', '')}" for it in hist["e"][:3]]
        self.lbl_hist_snip.configure(text="\n".join(snips) or "（本地没有这一天的词条）")
        self._render_history(date)

    def _render_history(self, date: dt.date):
        key = f"{date.month:02d}-{date.day:02d}"
        data = cd.history(key)
        self.lbl_hist_title.configure(text=f"{date.month}月{date.day}日 · 历史上的今天")
        self.txt_hist.configure(state="normal")
        self.txt_hist.delete("1.0", "end")
        if data["f"]:
            self.txt_hist.insert("end", "  ".join(data["f"]) + "\n\n", "fest")
        if not data["e"]:
            self.txt_hist.insert("end", "本地没有这一天的词条（02-29 借 02-28 的量）。\n")
        for it in data["e"]:
            self.txt_hist.insert("end", f"{it.get('y', '')}年  ", "year")
            self.txt_hist.insert("end", f"{it.get('t', '')}\n")
        self.txt_hist.configure(state="disabled")

    def roll_quote(self):
        self.lbl_quote_from.configure(text="正在取新的一句…")

        def done(q, err):
            if not isinstance(q, dict) or not q.get("text"):
                self.lbl_quote_from.configure(text="没取到，稍后再试")
                return
            _QUOTE_HOLDER["data"] = q
            self.lbl_quote.configure(text="“" + q.get("text", "") + "”")
            self.lbl_quote_from.configure(
                text=("— " + q.get("from", "")) if q.get("from") else "")

        self._bg("quote", lambda: cd.quote(force=True), done)

    # ---------------- 提醒
    def refresh_reminders(self):
        for iid in self.tv_remind.get_children():
            self.tv_remind.delete(iid)
        rows = []
        for rec in self.store.reminders:
            when = rec.get("time") or ""
            if rec.get("mode") == "lunar":
                when = f"农历{rec.get('lm')}月{rec.get('ld')}日 {when}"
            else:
                when = f"{rec.get('date')} {when}"
            repeat = dict(REPEAT_LABELS).get(rec.get("repeat"), "不重复")
            nxt = self.bridge.next_run_text(rec.get("task_id") or "") if rec.get("task_id") else ""
            rows.append((nxt or "9999", rec, f"{when} · {repeat}", nxt))
        rows.sort(key=lambda r: r[0])
        for _key, rec, when, nxt in rows:
            self.tv_remind.insert("", "end", iid=rec["id"], text=rec.get("title", ""),
                                  values=(when, nxt[5:16] if len(nxt) > 8 else "—"))
        if not self.store.reminders:
            self.tv_remind.insert("", "end", iid="__empty__", text="点「新增」建第一条",
                                  values=("", ""))

    def _selected_reminder(self) -> dict | None:
        sel = self.tv_remind.selection()
        if not sel or sel[0] == "__empty__":
            return None
        rid = sel[0]
        return next((r for r in self.store.reminders if r["id"] == rid), None)

    def add_reminder(self):
        dlg = ReminderDialog(self.root)
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        rec = dict(dlg.result)
        rec.update({"id": "r-" + uuid.uuid4().hex[:8], "task_id": "", "enabled": True})
        err = self.bridge.sync(rec)
        if err:
            messagebox.showerror("万年历", err, parent=self.root)
            return
        self.store.reminders.append(rec)
        self.store.save_reminders()
        self.refresh_reminders()
        self.render_month()
        self.var_status.set(f"已写入计划任务：{rec['title']}")

    def edit_reminder(self):
        rec = self._selected_reminder()
        if rec is None:
            return
        dlg = ReminderDialog(self.root, rec)
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        old_task = rec.get("task_id") or ""
        rec.update(dlg.result)
        rec["task_id"] = old_task
        err = self.bridge.sync(rec)
        if err:
            messagebox.showerror("万年历", err, parent=self.root)
            return
        self.store.save_reminders()
        self.refresh_reminders()
        self.render_month()
        self.var_status.set(f"已更新计划任务：{rec['title']}")

    def del_reminder(self):
        rec = self._selected_reminder()
        if rec is None:
            return
        if not messagebox.askyesno("万年历", f"删除提醒「{rec.get('title')}」？\n"
                                            "对应的计划任务也会一起删掉。", parent=self.root):
            return
        self.bridge.remove(rec)
        self.store.reminders = [r for r in self.store.reminders if r["id"] != rec["id"]]
        self.store.save_reminders()
        self.refresh_reminders()
        self.render_month()

    def sync_all(self):
        done = 0
        errs = []
        for rec in self.store.reminders:
            if not rec.get("enabled", True):
                continue
            err = self.bridge.sync(rec)
            if err:
                errs.append(f"{rec.get('title')}：{err}")
            else:
                done += 1
        self.store.save_reminders()
        self.refresh_reminders()
        self.var_status.set(f"已同步 {done} 条提醒到计划任务"
                            + (f"，{len(errs)} 条失败" if errs else ""))
        if errs:
            messagebox.showwarning("万年历", "\n".join(errs[:6]), parent=self.root)

    def sync_lunar_reminders(self):
        """农历提醒每年的公历日期会变，程序起来后校正一次（静默）。"""
        changed = 0
        for rec in self.store.reminders:
            if rec.get("mode") != "lunar" or not rec.get("enabled", True):
                continue
            if self.bridge.sync(rec) is None:
                changed += 1
        if changed:
            self.store.save_reminders()
            self.refresh_reminders()

    # ---------------- 倒数日
    def refresh_countdowns(self):
        for iid in self.tv_count.get_children():
            self.tv_count.delete(iid)
        rows = sorted(self.store.countdowns,
                      key=lambda r: (_days_left(r["date"]) < 0, abs(_days_left(r["date"]))))
        for rec in rows:
            left = _days_left(rec["date"])
            text = f"{left} 天" if left >= 0 else f"已过 {-left} 天"
            self.tv_count.insert("", "end", iid=rec["id"], text=rec.get("title", ""),
                                 values=(rec.get("date", ""), text))
        if not self.store.countdowns:
            self.tv_count.insert("", "end", iid="__empty__", text="（还没有倒数日）",
                                 values=("", ""))

    def _selected_count(self):
        sel = self.tv_count.selection()
        if not sel or sel[0] == "__empty__":
            return None
        return next((r for r in self.store.countdowns if r["id"] == sel[0]), None)

    def add_count(self):
        dlg = CountdownDialog(self.root)
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        rec = dict(dlg.result)
        rec["id"] = "c-" + uuid.uuid4().hex[:8]
        self.store.countdowns.append(rec)
        self.store.save_countdowns()
        self.refresh_countdowns()

    def edit_count(self):
        rec = self._selected_count()
        if rec is None:
            return
        dlg = CountdownDialog(self.root, rec)
        self.root.wait_window(dlg)
        if not dlg.result:
            return
        rec.update(dlg.result)
        self.store.save_countdowns()
        self.refresh_countdowns()

    def del_count(self):
        rec = self._selected_count()
        if rec is None:
            return
        if not messagebox.askyesno("万年历", f"删除倒数日「{rec.get('title')}」？", parent=self.root):
            return
        self.store.countdowns = [r for r in self.store.countdowns if r["id"] != rec["id"]]
        self.store.save_countdowns()
        self.refresh_countdowns()

    # ---------------- 假期
    def refresh_holidays(self, year: int | None = None, allow_fetch: bool = True):
        try:
            year = int(float(self.sp_hy.get()))
        except Exception:
            year = dt.date.today().year
        for iid in self.tv_holi.get_children():
            self.tv_holi.delete(iid)
        rows = cd.year_holidays(year, network=False)
        if not rows:
            txt = ("本地没有这一年的数据，正在后台联网更新…"
                   if year not in self._holi_tried
                   else "本地没有这一年的数据，联网也没取到（发布会偏晚，每年 10 月后才有）")
            if not allow_fetch:
                txt = "本地没有这一年的数据（缓存已清），可点「联网更新」再取"
            self.tv_holi.insert("", "end", text="—", values=(txt, ""))
            if allow_fetch and year not in self._holi_tried:
                self._holi_tried.add(year)

                def done(_res, _err, y=year):
                    self.refresh_holidays(y)

                self._bg(f"holi{year}", lambda y=year: cd.update_holidays(y), done)
            return
        for it in rows:
            self.tv_holi.insert("", "end", text=it["date"],
                                values=(it["name"], "休" if it["off"] else "班"))

    def clear_holiday_cache(self):
        try:
            year = int(float(self.sp_hy.get()))
        except Exception:
            year = dt.date.today().year
        ans = messagebox.askyesnocancel(
            "万年历",
            f"清除假期缓存？\n\n是：只清 {year} 年\n否：清全部年份\n取消：什么都不做",
            parent=self.root)
        if ans is None:
            return
        n = cd.clear_holiday_cache(year if ans else None)
        self._holi_tried.clear()                      # 允许之后再联网补
        self.refresh_holidays(allow_fetch=False)
        self.render_month()
        scope = f"{year} 年" if ans else "全部年份"
        self.var_status.set(f"已清除 {scope} 假期缓存：{n} 个文件，当前显示内置数据")

    def update_holidays(self):
        try:            year = int(float(self.sp_hy.get()))
        except Exception:
            year = dt.date.today().year
        self.var_status.set(f"正在后台联网更新 {year} 年放假安排…")
        self.btn_holi_upd.configure(state="disabled", text="更新中…")

        def done(res, err):
            self.btn_holi_upd.configure(state="normal", text="联网更新")
            ok, n = (res if isinstance(res, tuple) else (False, 0))
            self.refresh_holidays()
            if ok:
                self.render_month()
                self.var_status.set(f"{year} 年放假安排已更新：{n} 天记录")
            else:
                self.var_status.set(
                    f"{year} 年联网没取到，继续用本地数据"
                    + ("（网络或代理不通）" if err else "（发布会偏晚，每年 10 月后才有）"))

        self._bg(f"holi{year}", lambda: cd.update_holidays(year), done)

    # ---------------- 托盘
    def _poll_tray(self):
        try:
            while True:
                ev = self._tray.events.get_nowait()
                if ev == "show":
                    self.show_window()
                elif ev == "menu":
                    self._popup_tray_menu()
                elif ev == "error":
                    self.var_status.set("托盘图标没建成：关窗口后程序仍在后台，"
                                        "可用任务管理器结束 万年历 后重开")
                elif ev == "ready":
                    pass
        except queue.Empty:
            pass
        except Exception:
            pass
        self.root.after(300, self._poll_tray)

    def _popup_tray_menu(self):
        try:
            pt = wintypes.POINT()
            ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
            self._tray_menu.tk_popup(pt.x, pt.y)
        except Exception:
            pass
        finally:
            try:
                self._tray_menu.grab_release()
            except Exception:
                pass

    def _tray_today(self):
        self.show_window()
        self.goto_today()
        self.nb.select(self.tab_remind)

    def hide_to_tray(self):
        self.root.withdraw()
        self.var_status.set("已缩到托盘，双击托盘图标恢复")

    def show_window(self):
        try:
            self.root.deiconify()
            self.root.lift()
            self.root.focus_force()
        except Exception:
            pass

    def quit(self):
        try:
            self._tray.stop()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass

    def run(self):
        self.root.protocol("WM_DELETE_WINDOW", self.hide_to_tray)
        self.root.mainloop()


_QUOTE_HOLDER: dict = {}


def _current_quote() -> dict:
    """先给离线语录秒开，联网版由后台线程稍后替换。"""
    if "data" not in _QUOTE_HOLDER:
        _QUOTE_HOLDER["data"] = cd.quote(network=False)
    return _QUOTE_HOLDER["data"]


def _acquire_single_instance() -> bool:
    """命名互斥体：同一个日历只开一个窗口，重复启动提示看托盘。"""
    try:
        handle = ctypes.windll.kernel32.CreateMutexW(
            None, False, "Local\\MStart.Calendar.Plugin.v1")
        if not handle:
            return True
        if ctypes.windll.kernel32.GetLastError() == 183:      # ERROR_ALREADY_EXISTS
            return False
        globals()["_CAL_MUTEX"] = handle
        return True
    except Exception:
        return True


def main() -> int:
    if not _acquire_single_instance():
        try:
            import tkinter as _tk
            from tkinter import messagebox as _mb
            r = _tk.Tk()
            r.withdraw()
            _mb.showinfo("万年历", "万年历已经在运行。\n双击任务栏托盘上的日历图标就能打开。")
            r.destroy()
        except Exception:
            pass
        return 0
    app = CalendarApp()
    app.run()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
