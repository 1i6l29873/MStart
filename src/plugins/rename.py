# -*- coding: utf-8 -*-
"""批量重命名（内置小程序）。

参照「菲菲更名宝贝 FFRenamePro」的常用套路，按固定顺序叠加执行，
改之前先给完整预览：

  1. 变量替换（%name% %n% %date% %time% %parent%）
  2. 查找替换（可正则；正则带示例面板和实时匹配提示）
  3. 删除字符（从第 N 个字符起删 M 个）
  4. 插入文本（开头 / 第 N 位 / 末尾）
  5. 清除空格（去首尾 / 去全部 / 连续合一 / 空格转下划线）
  6. 添加前后缀（加在主名后、扩展名前）
  7. 加序编号（起始 / 步长 / 位数 / 前缀或后缀）
  8. 随机命名（替换整名或追加，长度与字符集可选）
  9. 大小写（大写 / 小写 / 首字母大写 / 每词首字母大写）
 10. 扩展名（留空则不动）

其它：
  · 支持把文件/文件夹直接从资源管理器拖进窗口；
  · 列表实时显示「原文件名 → 新文件名」和冲突状态，重名/已存在标红；
  · 真正改名走「先改临时名、再改目标名」两步，名字互换也能正确执行；
  · 每次改名都留撤销记录（config/rename_undo.json），可一键撤销上一次。
"""
from __future__ import annotations

import ctypes
import datetime
import json
import random
import re
import sys
import uuid
import tkinter as tk
from ctypes import wintypes as wt
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

# ---------------------------------------------------------------- 配色（与连点器一致）

TITLE_BG = "#2b3542"
TITLE_LINE = "#4b5a6b"
PANEL_BG = "#1b232d"
LIST_BG = "#0f151d"
BTN_BG = "#37485b"
BTN_HI = "#4a6079"
BTN_GO = "#2e7d52"
BTN_UNDO = "#6b4a2e"
FG = "#e8eef5"
FG_DIM = "#9fb0c2"
WARN = "#e06c6c"
OKC = "#7bc47f"

W = 760
H = 700
TITLE_H = 28

DEFAULTS = {
    "find": "", "repl": "", "use_regex": False, "case_sensitive": False,
    "del_pos": "", "del_cnt": "",
    "insert_text": "", "insert_pos": "",
    "space_mode": "不动",
    "prefix": "", "suffix": "",
    "num_on": False, "num_start": "1", "num_step": "1",
    "num_width": "3", "num_pos": "后缀",
    "rnd_on": False, "rnd_len": "8", "rnd_mode": "替换整名",
    "rnd_digit": True, "rnd_lower": True, "rnd_upper": False,
    "ext": "",
    "case_mode": "原样",
}

SPACE_MODES = ("不动", "去首尾空格", "去全部空格", "连续空格合一", "空格转下划线")
CASE_MODES = ("原样", "大写", "小写", "首字母大写", "每词首字母大写")
RND_MODES = ("替换整名", "追加到末尾")

# 正则示例：给不会写正则的人照着点
REGEX_SAMPLES = [
    (r"\d+", "连续数字，如 20241201"),
    (r"\d{4}", "正好 4 位数字，如年份"),
    (r"\d{2}", "正好 2 位数字"),
    (r"^", "开头位置"),
    (r"$", "结尾位置"),
    (r"^\d+_", "开头的「数字+下划线」"),
    (r"_\d+$", "结尾的「下划线+数字」"),
    (r"\s+", "所有空格，含连续多个"),
    (r"[一二三四五六七八九十]+", "一串中文数字"),
    (r"\(.*?\)", "半角括号及里面的字"),
    (r"[（(].*?[）)]", "中/英文括号及内容"),
    (r"\.(jpg|png)$", "扩展名是 jpg 或 png"),
    (r"^(.+?)-(.+)$", "按 - 分两段，可互换"),
    (r"[^\w.\-]", "各种特殊符号"),
    (r"第\d+章", "「第N章」这种写法"),
]


def _config_path() -> Path:
    try:
        base = Path(__file__).resolve().parent.parent
        if str(base) not in sys.path:
            sys.path.insert(0, str(base))
        import app_paths
        return app_paths.config_dir() / "rename.json"
    except Exception:
        return Path.home() / "vstart_rename.json"


def _undo_path() -> Path:
    return _config_path().with_name("rename_undo.json")


def load_config() -> dict:
    cfg = dict(DEFAULTS)
    try:
        data = json.loads(_config_path().read_text(encoding="utf-8"))
        for k in cfg:
            if k in data:
                cfg[k] = data[k]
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


# ---------------------------------------------------------------- 改名核心

def split_name(name: str, is_dir: bool = False) -> tuple[str, str]:
    """拆成（主名, 扩展名含点）。文件夹不拆扩展名。"""
    if is_dir:
        return name, ""
    i = name.rfind(".")
    if i <= 0:
        return name, ""
    return name[:i], name[i:]


def _safe_int(v, dflt: int) -> int:
    try:
        return int(str(v).strip())
    except Exception:
        return dflt


def expand_vars(text: str, idx: int, opt: dict, name: str, parent: str) -> str:
    """展开 %name% %n% %date% %time% %parent% 这些变量。"""
    if not text or "%" not in text:
        return text
    now = datetime.datetime.now()
    num = _safe_int(opt.get("num_start"), 1) + idx * _safe_int(opt.get("num_step"), 1)
    table = {
        "%name%": name,
        "%n%": str(num),
        "%date%": now.strftime("%Y%m%d"),
        "%time%": now.strftime("%H%M%S"),
        "%year%": now.strftime("%Y"),
        "%month%": now.strftime("%m"),
        "%day%": now.strftime("%d"),
        "%parent%": parent,
    }
    out = text
    for k, v in table.items():
        out = out.replace(k, v)
    return out


def random_token(length: int, pool: str) -> str:
    rnd = random.SystemRandom()
    return "".join(rnd.choice(pool) for _ in range(max(1, length)))


def random_pool(opt: dict) -> str:
    pool = ""
    if opt.get("rnd_digit", True):
        pool += "0123456789"
    if opt.get("rnd_lower", True):
        pool += "abcdefghijklmnopqrstuvwxyz"
    if opt.get("rnd_upper"):
        pool += "ABCDEFGHIJKLMNOPQRSTUVWXYZ"
    return pool or "0123456789"


def new_name_for(name: str, idx: int, opt: dict, is_dir: bool = False,
                 parent: str = "") -> str:
    """对单个名字套用全部规则，返回新名字（不含目录）。"""
    stem, ext = split_name(name, is_dir)
    # %name% 用主名（不含扩展名），免得后半截又拼一次扩展名
    vname = stem

    # 0) 变量展开（只作用于用户填的文本）
    find = expand_vars(str(opt.get("find") or ""), idx, opt, vname, parent)
    repl = expand_vars(str(opt.get("repl") or ""), idx, opt, vname, parent)
    ins = expand_vars(str(opt.get("insert_text") or ""), idx, opt, vname, parent)
    prefix = expand_vars(str(opt.get("prefix") or ""), idx, opt, vname, parent)
    suffix = expand_vars(str(opt.get("suffix") or ""), idx, opt, vname, parent)
    ext_new = expand_vars(str(opt.get("ext") or ""), idx, opt, vname, parent).strip()

    s = stem

    # 1) 查找替换
    if find:
        flags = 0 if opt.get("case_sensitive") else re.IGNORECASE
        if opt.get("use_regex"):
            s = re.sub(find, repl, s, flags=flags)
        elif opt.get("case_sensitive"):
            s = s.replace(find, repl)
        else:
            s = re.sub(re.escape(find), lambda _m: repl, s, flags=flags)

    # 2) 删除字符
    pos = _safe_int(opt.get("del_pos"), 0)
    cnt = _safe_int(opt.get("del_cnt"), 0)
    if pos > 0 and cnt > 0:
        i = pos - 1
        s = s[:i] + s[i + cnt:]

    # 3) 插入文本
    if ins:
        ipos = _safe_int(opt.get("insert_pos"), 0)
        if ipos <= 0:
            s = s + ins
        elif ipos == 1:
            s = ins + s
        else:
            i = min(ipos - 1, len(s))
            s = s[:i] + ins + s[i:]

    # 4) 清除空格
    smode = opt.get("space_mode") or "不动"
    if smode == "去首尾空格":
        s = s.strip()
    elif smode == "去全部空格":
        s = re.sub(r"[ \t\u3000]+", "", s)
    elif smode == "连续空格合一":
        s = re.sub(r"[ \t\u3000]+", " ", s).strip()
    elif smode == "空格转下划线":
        s = re.sub(r"[ \t\u3000]+", "_", s.strip())

    # 5) 前后缀
    s = prefix + s + suffix

    # 6) 编号
    if opt.get("num_on"):
        start = _safe_int(opt.get("num_start"), 1)
        step = _safe_int(opt.get("num_step"), 1)
        width = max(1, _safe_int(opt.get("num_width"), 3))
        token = str(start + idx * step).zfill(width)
        if opt.get("num_pos") == "前缀":
            s = token + s
        else:
            s = s + token

    # 7) 随机命名
    if opt.get("rnd_on"):
        token = random_token(_safe_int(opt.get("rnd_len"), 8), random_pool(opt))
        if opt.get("rnd_mode") == "追加到末尾":
            s = s + token
        else:
            s = token

    # 8) 大小写（大写/小写会连扩展名一起改）
    mode = opt.get("case_mode") or "原样"
    if mode == "首字母大写":
        s = s[:1].upper() + s[1:]
    elif mode == "每词首字母大写":
        s = re.sub(r"(^|[\s_\-])([a-zA-Z])", lambda m: m.group(1) + m.group(2).upper(), s)

    # 9) 扩展名
    if ext_new and not is_dir:
        if ext_new.startswith("*"):
            ext_new = ext_new[1:]
        if not ext_new.startswith("."):
            ext_new = "." + ext_new
        ext = ext_new

    full = s + ext
    if mode == "大写":
        full = full.upper()
    elif mode == "小写":
        full = full.lower()
    return full


def build_plan(paths: list[Path], opt: dict) -> list[dict]:
    """生成预览计划：每项含 path / old / new / status / is_dir。"""
    plan = []
    for i, p in enumerate(paths):
        is_dir = p.is_dir()
        try:
            new = new_name_for(p.name, i, opt, is_dir, p.parent.name)
        except re.error as exc:
            plan.append({"path": p, "old": p.name, "new": p.name, "is_dir": is_dir,
                         "status": f"正则错误：{exc}"})
            continue
        status = "未改变" if new == p.name else ""
        plan.append({"path": p, "old": p.name, "new": new, "is_dir": is_dir,
                     "status": status})

    # 冲突检查：同目录重名 / 目标已存在（且不在本批次的旧名里）
    olds = {(str(x["path"].parent).lower(), x["old"].lower()) for x in plan}
    seen: dict[tuple[str, str], int] = {}
    for it in plan:
        if it["status"].startswith("正则错误") or it["new"] == it["old"]:
            continue
        key = (str(it["path"].parent).lower(), it["new"].lower())
        if key in seen:
            it["status"] = "重名冲突"
            continue
        seen[key] = 1
        target = it["path"].with_name(it["new"])
        if target.exists() and key not in olds:
            it["status"] = "目标已存在"
        elif not it["status"]:
            it["status"] = "待改"
    return plan


def execute_plan(plan: list[dict]) -> tuple[int, list[str]]:
    """两阶段执行改名，返回（成功数, 错误列表）。"""
    todo = [it for it in plan if it["new"] != it["old"] and it["status"] in ("待改", "")]
    errors: list[str] = []
    stage: list[tuple[Path, Path, Path]] = []
    for it in todo:
        src: Path = it["path"]
        tmp = src.with_name(f"~vstmp~{uuid.uuid4().hex[:8]}")
        try:
            src.rename(tmp)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{src.name}：{exc}")
            continue
        stage.append((src, tmp, src.with_name(it["new"])))

    done = 0
    undo: list[dict] = []
    for src, tmp, dst in stage:
        try:
            tmp.rename(dst)
            done += 1
            undo.append({"from": str(dst), "to": str(src)})
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{src.name} → {dst.name}：{exc}")
            try:
                tmp.rename(src)
            except Exception:
                pass
    if undo:
        try:
            p = _undo_path()
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(json.dumps(undo, ensure_ascii=False, indent=2), encoding="utf-8")
        except Exception:
            pass
    return done, errors


def undo_last() -> tuple[int, list[str], list[Path]]:
    """撤销上一次改名（按记录反向改回）。"""
    try:
        items = json.loads(_undo_path().read_text(encoding="utf-8"))
    except Exception:
        return 0, ["没有可撤销的记录"], []
    done = 0
    errors: list[str] = []
    restored: list[Path] = []
    for rec in items:
        cur, back = Path(rec["from"]), Path(rec["to"])
        try:
            if cur.exists():
                cur.rename(back)
                done += 1
                restored.append(back)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{cur.name}：{exc}")
    try:
        _undo_path().unlink()
    except Exception:
        pass
    return done, errors, restored


# ---------------------------------------------------------------- 拖放支持

def enable_drop(widget: tk.Misc, on_files) -> dict:
    """让窗口接受资源管理器拖入（WM_DROPFILES），文件进主线程队列。"""
    ctx = {"queue": [], "hwnd": 0, "old": None, "ref": None}
    try:
        raw = widget.winfo_id()
        child = int(raw, 16) if isinstance(raw, str) else int(raw)
        user32 = ctypes.windll.user32
        top = child
        for _ in range(8):
            parent = user32.GetParent(top)
            if not parent:
                break
            top = parent
        ctx["hwnd"] = top
        shell32 = ctypes.windll.shell32
        shell32.DragAcceptFiles(wt.HWND(top), True)
        shell32.DragQueryFileW.restype = wt.UINT
        shell32.DragQueryFileW.argtypes = None
        shell32.DragFinish.argtypes = None

        LRESULT = getattr(wt, "LRESULT", ctypes.c_ssize_t)
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        def wndproc(h, msg, wp, lp):
            if msg == 0x0233:  # WM_DROPFILES
                try:
                    hdrop = wt.HANDLE(wp)
                    n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                    files = []
                    for i in range(n):
                        length = shell32.DragQueryFileW(hdrop, i, None, 0)
                        buf = ctypes.create_unicode_buffer(length + 1)
                        shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                        files.append(buf.value)
                    shell32.DragFinish(hdrop)
                    ctx["queue"].extend(files)
                except Exception:
                    pass
                return 0
            return user32.CallWindowProcW(ctx["old"], h, msg, wp, lp)

        ctx["ref"] = WNDPROC(wndproc)
        user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.CallWindowProcW.argtypes = [ctypes.c_ssize_t, wt.HWND,
                                           wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.CallWindowProcW.restype = LRESULT
        ctx["old"] = user32.SetWindowLongPtrW(
            wt.HWND(top), -4, ctypes.cast(ctx["ref"], ctypes.c_void_p))
    except Exception:
        pass
    return ctx


# ---------------------------------------------------------------- 正则示例面板

class RegexHelp(tk.Toplevel):
    """正则示例：点一行就把表达式填进“查找”，小白照着选就行。"""

    def __init__(self, master, on_pick):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.configure(bg=TITLE_LINE)
        self.on_pick = on_pick
        w, h = 430, 470
        self.geometry(f"{w}x{h}+{master.winfo_rootx() + 60}+{master.winfo_rooty() + 70}")

        body = tk.Frame(self, bg=PANEL_BG)
        body.pack(fill="both", expand=True, padx=1, pady=1)

        bar = tk.Canvas(body, width=w - 2, height=TITLE_H, bg=TITLE_BG,
                        highlightthickness=0, bd=0)
        bar.pack(fill="x")
        bar.create_text(12, TITLE_H // 2, text="正则示例（点一行即可填入）", anchor="w",
                        fill=FG, font=("Microsoft YaHei UI", 9, "bold"))
        cx, cy = w - 18, TITLE_H // 2
        for a, b, c, d in ((cx - 5, cy - 5, cx + 5, cy + 5), (cx - 5, cy + 5, cx + 5, cy - 5)):
            bar.create_line(a, b, c, d, fill="#dfe7f1", width=2, capstyle="round",
                            tags=("close",))
        bar.tag_bind("close", "<Button-1>", lambda _e: self.destroy())
        self.bind("<Escape>", lambda _e: self.destroy())

        tip = ("不用懂正则：下面点一行就填进「查找」框。\n"
               "替换框写 $1 或 \\1，可引用括号里的内容。")
        tk.Label(body, text=tip, bg=PANEL_BG, fg=FG_DIM, justify="left",
                 font=("Microsoft YaHei UI", 9)).pack(anchor="w", padx=12, pady=(8, 6))

        box = tk.Frame(body, bg=PANEL_BG)
        box.pack(fill="both", expand=True, padx=10)
        self.lb = tk.Listbox(box, bg=LIST_BG, fg=FG, relief="flat", bd=0,
                             highlightthickness=0, selectbackground=BTN_HI,
                             font=("Consolas", 9), exportselection=False,
                             activestyle="none")
        sb = tk.Scrollbar(box, command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for pat, desc in REGEX_SAMPLES:
            self.lb.insert("end", f"{pat}    —— {desc}")
        self.lb.bind("<<ListboxSelect>>", self._preview)
        self.lb.bind("<Double-Button-1>", lambda _e: self._pick())
        self.lb.bind("<Return>", lambda _e: self._pick())

        self.prev = tk.Label(body, text="", bg=PANEL_BG, fg=FG_DIM,
                             font=("Microsoft YaHei UI", 8), wraplength=w - 40,
                             justify="left", anchor="w")
        self.prev.pack(fill="x", padx=12, pady=(6, 0))

        row = tk.Frame(body, bg=PANEL_BG)
        row.pack(fill="x", padx=10, pady=8)
        tk.Button(row, text="填入查找框", command=self._pick, bg=BTN_GO, fg=FG,
                  relief="flat", bd=0, highlightthickness=0, width=12,
                  font=("Microsoft YaHei UI", 9), cursor="hand2").pack(side="right")
        tk.Button(row, text="关闭", command=self.destroy, bg=BTN_BG, fg=FG,
                  relief="flat", bd=0, highlightthickness=0, width=8,
                  font=("Microsoft YaHei UI", 9), cursor="hand2").pack(side="right", padx=8)

        self.lb.selection_set(0)
        self._preview()

    def _selected(self):
        sel = self.lb.curselection()
        if not sel:
            return None
        return REGEX_SAMPLES[sel[0]]

    def _preview(self, _e=None):
        item = self._selected()
        if not item:
            return
        pat, desc = item
        self.prev.config(text=f"说明：{desc}")

    def _pick(self):
        item = self._selected()
        if not item:
            return
        self.on_pick(item[0])
        self.destroy()


# ---------------------------------------------------------------- 界面

def main(argv: list[str] | None = None) -> int:
    opt = load_config()
    paths: list[Path] = []
    plan: list[dict] = []

    root = tk.Tk()
    root.title("批量重命名")
    root.overrideredirect(True)
    root.configure(bg=TITLE_LINE)
    root.geometry(f"{W}x{H}+{max(0, (root.winfo_screenwidth() - W) // 2)}+"
                  f"{max(0, (root.winfo_screenheight() - H) // 3)}")

    body = tk.Frame(root, bg=PANEL_BG)
    body.pack(fill="both", expand=True, padx=1, pady=1)

    # ---------- 标题条 ----------
    bar = tk.Canvas(body, width=W - 2, height=TITLE_H, bg=TITLE_BG,
                    highlightthickness=0, bd=0)
    bar.pack(fill="x")
    bar.create_text(12, TITLE_H // 2, text="批量重命名", anchor="w",
                    fill=FG, font=("Microsoft YaHei UI", 10, "bold"))
    cx, cy = W - 20, TITLE_H // 2
    for a, b, c, d in ((cx - 5, cy - 5, cx + 5, cy + 5), (cx - 5, cy + 5, cx + 5, cy - 5)):
        bar.create_line(a, b, c, d, fill="#dfe7f1", width=2, capstyle="round", tags=("close",))
    drag = {"x": 0, "y": 0}
    bar.bind("<Button-1>", lambda e: drag.update(x=e.x_root - root.winfo_x(),
                                                 y=e.y_root - root.winfo_y()))
    bar.bind("<B1-Motion>",
             lambda e: root.geometry(f"+{e.x_root - drag['x']}+{e.y_root - drag['y']}"))

    # ---------- 列表 ----------
    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except Exception:
        pass
    style.configure("VST.Treeview", background=LIST_BG, fieldbackground=LIST_BG,
                    foreground=FG, rowheight=21, borderwidth=0,
                    font=("Microsoft YaHei UI", 9))
    style.configure("VST.Treeview.Heading", background=BTN_BG, foreground=FG,
                    relief="flat", font=("Microsoft YaHei UI", 9, "bold"))
    style.map("VST.Treeview", background=[("selected", "#2e5a86")],
              foreground=[("selected", "#ffffff")])
    style.map("VST.Treeview.Heading", background=[("active", BTN_HI)])
    # 去掉 clam 主题树控件自带的边框槽（否则底部会出现一条像滚动条的灰条）
    try:
        style.layout("VST.Treeview", [("VST.Treeview.treearea", {"sticky": "nswe"})])
    except Exception:
        pass

    # 顶部工具条
    tools = tk.Frame(body, bg=PANEL_BG)
    tools.pack(fill="x", padx=10, pady=(8, 6))

    def mkbtn(parent, text, cmd, bg=BTN_BG, width=9):
        b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=FG,
                      activebackground=BTN_HI, activeforeground=FG,
                      relief="flat", bd=0, highlightthickness=0, width=width,
                      font=("Microsoft YaHei UI", 9), cursor="hand2")
        b.pack(side="left", padx=(0, 6))
        return b

    sub_var = tk.BooleanVar(value=False)
    chk_sub = tk.Checkbutton(tools, text="含子文件夹", variable=sub_var, bg=PANEL_BG,
                             fg=FG_DIM, selectcolor=LIST_BG, activebackground=PANEL_BG,
                             activeforeground=FG, bd=0, highlightthickness=0,
                             font=("Microsoft YaHei UI", 9))

    # 文件列表
    lf = tk.Frame(body, bg=PANEL_BG)
    lf.pack(fill="both", expand=True, padx=10)
    cols = ("old", "new", "st")
    tree = ttk.Treeview(lf, columns=cols, show="headings", height=8,
                        style="VST.Treeview", selectmode="extended")
    tree.heading("old", text="原文件名")
    tree.heading("new", text="新文件名")
    tree.heading("st", text="状态")
    tree.column("old", width=295, anchor="w")
    tree.column("new", width=295, anchor="w")
    tree.column("st", width=96, anchor="center")
    tree.tag_configure("warn", foreground=WARN)
    tree.tag_configure("ok", foreground=OKC)
    tree.tag_configure("dim", foreground=FG_DIM)
    sb = ttk.Scrollbar(lf, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=sb.set)
    tree.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    # ---------- 规则区 ----------
    rules = tk.Frame(body, bg=PANEL_BG)
    rules.pack(fill="x", padx=10, pady=(8, 0))
    for i in (0, 1, 2):
        rules.columnconfigure(i, weight=0)
    rules.columnconfigure(3, weight=1)

    def rowlabel(r, text, c=0):
        tk.Label(rules, text=text, bg=PANEL_BG, fg=FG_DIM, anchor="w",
                 font=("Microsoft YaHei UI", 9)).grid(row=r, column=c, sticky="w",
                                                     padx=(0, 6), pady=3)

    def mkentry(parent, var, width=18):
        return tk.Entry(parent, textvariable=var, width=width, bg=LIST_BG, fg=FG,
                        insertbackground=FG, relief="flat", bd=0,
                        font=("Microsoft YaHei UI", 9))

    # 各变量
    v_find = tk.StringVar(value=opt.get("find", ""))
    v_repl = tk.StringVar(value=opt.get("repl", ""))
    v_regex = tk.BooleanVar(value=bool(opt.get("use_regex")))
    v_case = tk.BooleanVar(value=bool(opt.get("case_sensitive")))
    v_delpos = tk.StringVar(value=str(opt.get("del_pos", "")))
    v_delcnt = tk.StringVar(value=str(opt.get("del_cnt", "")))
    v_ins = tk.StringVar(value=opt.get("insert_text", ""))
    v_inspos = tk.StringVar(value=str(opt.get("insert_pos", "")))
    v_space = tk.StringVar(value=opt.get("space_mode", "不动"))
    v_prefix = tk.StringVar(value=opt.get("prefix", ""))
    v_suffix = tk.StringVar(value=opt.get("suffix", ""))
    v_numon = tk.BooleanVar(value=bool(opt.get("num_on")))
    v_numstart = tk.StringVar(value=str(opt.get("num_start", "1")))
    v_numstep = tk.StringVar(value=str(opt.get("num_step", "1")))
    v_numwidth = tk.StringVar(value=str(opt.get("num_width", "3")))
    v_numpos = tk.StringVar(value=opt.get("num_pos", "后缀"))
    v_rndon = tk.BooleanVar(value=bool(opt.get("rnd_on")))
    v_rndlen = tk.StringVar(value=str(opt.get("rnd_len", "8")))
    v_rndmode = tk.StringVar(value=opt.get("rnd_mode", "替换整名"))
    v_rnddigit = tk.BooleanVar(value=bool(opt.get("rnd_digit", True)))
    v_rndlower = tk.BooleanVar(value=bool(opt.get("rnd_lower", True)))
    v_rndupper = tk.BooleanVar(value=bool(opt.get("rnd_upper", False)))
    v_ext = tk.StringVar(value=opt.get("ext", ""))
    v_casemode = tk.StringVar(value=opt.get("case_mode", "原样"))

    def mkopt(parent, var, values, width=9):
        om = tk.OptionMenu(parent, var, *values)
        om.config(bg=BTN_BG, fg=FG, activebackground=BTN_HI, activeforeground=FG,
                  relief="flat", bd=0, highlightthickness=0, width=width,
                  indicatoron=False, font=("Microsoft YaHei UI", 9))
        om["menu"].config(bg=PANEL_BG, fg=FG, activebackground=BTN_HI,
                          activeforeground=FG)
        return om

    def mkcheck(parent, text, var):
        return tk.Checkbutton(parent, text=text, variable=var, bg=PANEL_BG,
                              fg=FG_DIM, selectcolor=LIST_BG, activebackground=PANEL_BG,
                              activeforeground=FG, bd=0, highlightthickness=0,
                              font=("Microsoft YaHei UI", 9))

    # 行 0：替换
    rowlabel(0, "查找替换")
    f_find = tk.Frame(rules, bg=PANEL_BG)
    f_find.grid(row=0, column=1, columnspan=2, sticky="w", pady=3)
    mkentry(f_find, v_find, 20).pack(side="left", ipady=3)
    tk.Label(f_find, text="→", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left", padx=6)
    mkentry(f_find, v_repl, 20).pack(side="left", ipady=3)
    help_btn = tk.Button(f_find, text="示例", command=lambda: RegexHelp(root, fill_find),
                         bg=BTN_BG, fg=FG, activebackground=BTN_HI, activeforeground=FG,
                         relief="flat", bd=0, highlightthickness=0, width=6,
                         font=("Microsoft YaHei UI", 9), cursor="hand2")
    help_btn.pack(side="left", padx=(6, 0))
    cb_regex = mkcheck(rules, "正则", v_regex)
    cb_regex.grid(row=0, column=3, sticky="w")
    cb_case = mkcheck(rules, "区分大小写", v_case)
    cb_case.grid(row=0, column=4, sticky="w", padx=(6, 0))

    # 行 1：删除 + 空格
    rowlabel(1, "删除字符")
    f_del = tk.Frame(rules, bg=PANEL_BG)
    f_del.grid(row=1, column=1, sticky="w", pady=3)
    tk.Label(f_del, text="第", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    mkentry(f_del, v_delpos, 4).pack(side="left", padx=3, ipady=3)
    tk.Label(f_del, text="字起删", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    mkentry(f_del, v_delcnt, 4).pack(side="left", padx=3, ipady=3)
    tk.Label(f_del, text="字", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")

    tk.Label(rules, text="空格", bg=PANEL_BG, fg=FG_DIM, anchor="w",
             font=("Microsoft YaHei UI", 9)).grid(row=1, column=2, sticky="w", padx=(10, 6))
    mkopt(rules, v_space, SPACE_MODES, 12).grid(row=1, column=3, sticky="w", pady=3)

    # 行 2：插入 + 前后缀
    rowlabel(2, "插入文本")
    f_ins = tk.Frame(rules, bg=PANEL_BG)
    f_ins.grid(row=2, column=1, sticky="w", pady=3)
    mkentry(f_ins, v_ins, 14).pack(side="left", ipady=3)
    tk.Label(f_ins, text="第", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(6, 3))
    mkentry(f_ins, v_inspos, 4).pack(side="left", ipady=3)
    tk.Label(f_ins, text="位(空=末尾)", bg=PANEL_BG, fg="#6d7f92",
             font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(3, 0))

    tk.Label(rules, text="添加", bg=PANEL_BG, fg=FG_DIM, anchor="w",
             font=("Microsoft YaHei UI", 9)).grid(row=2, column=2, sticky="w", padx=(10, 6))
    f_add = tk.Frame(rules, bg=PANEL_BG)
    f_add.grid(row=2, column=3, columnspan=2, sticky="w", pady=3)
    tk.Label(f_add, text="前缀", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    mkentry(f_add, v_prefix, 9).pack(side="left", padx=(4, 8), ipady=3)
    tk.Label(f_add, text="后缀", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left")
    mkentry(f_add, v_suffix, 9).pack(side="left", padx=(4, 0), ipady=3)

    # 行 3：编号
    rowlabel(3, "加序编号")
    f_num = tk.Frame(rules, bg=PANEL_BG)
    f_num.grid(row=3, column=1, columnspan=2, sticky="w", pady=3)
    mkcheck(f_num, "启用", v_numon).pack(side="left")

    def small(parent, txt, var, w=4):
        tk.Label(parent, text=txt, bg=PANEL_BG, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 4))
        mkentry(parent, var, w).pack(side="left", ipady=2)

    small(f_num, "起始", v_numstart, 5)
    small(f_num, "步长", v_numstep, 4)
    small(f_num, "位数", v_numwidth, 3)
    mkopt(f_num, v_numpos, ("前缀", "后缀"), 6).pack(side="left", padx=(12, 0))

    tk.Label(rules, text="扩展名", bg=PANEL_BG, fg=FG_DIM, anchor="w",
             font=("Microsoft YaHei UI", 9)).grid(row=3, column=3, sticky="w", padx=(10, 6))
    mkentry(rules, v_ext, 10).grid(row=3, column=4, sticky="w", pady=3, ipady=3)

    # 行 4：随机命名
    rowlabel(4, "随机命名")
    f_rnd = tk.Frame(rules, bg=PANEL_BG)
    f_rnd.grid(row=4, column=1, columnspan=3, sticky="w", pady=3)
    mkcheck(f_rnd, "启用", v_rndon).pack(side="left")
    tk.Label(f_rnd, text="长度", bg=PANEL_BG, fg=FG_DIM,
             font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(10, 4))
    mkentry(f_rnd, v_rndlen, 4).pack(side="left", ipady=2)
    mkcheck(f_rnd, "数字", v_rnddigit).pack(side="left", padx=(12, 0))
    mkcheck(f_rnd, "小写", v_rndlower).pack(side="left", padx=(6, 0))
    mkcheck(f_rnd, "大写", v_rndupper).pack(side="left", padx=(6, 0))
    mkopt(f_rnd, v_rndmode, RND_MODES, 10).pack(side="left", padx=(12, 0))

    tk.Label(rules, text="大小写", bg=PANEL_BG, fg=FG_DIM, anchor="w",
             font=("Microsoft YaHei UI", 9)).grid(row=4, column=4, sticky="w", padx=(6, 0))
    mkopt(rules, v_casemode, CASE_MODES, 12).grid(row=4, column=5, sticky="w", pady=3)

    # 行 5：变量提示 + 正则提示
    hint = tk.Label(rules, text="", bg=PANEL_BG, fg="#6d7f92", anchor="w",
                    font=("Microsoft YaHei UI", 8))
    hint.grid(row=5, column=0, columnspan=6, sticky="w", pady=(4, 2))
    rules.columnconfigure(5, weight=0)

    # ---------- 底部 ----------
    bottom = tk.Frame(body, bg=PANEL_BG)
    bottom.pack(fill="x", padx=10, pady=(4, 10))

    status = tk.Label(bottom, text="拖入文件或文件夹，或用上面的按钮添加",
                      bg=PANEL_BG, fg=FG_DIM, anchor="w",
                      font=("Microsoft YaHei UI", 9))
    status.pack(side="left", fill="x", expand=True)

    def fill_find(pattern: str):
        v_find.set(pattern)
        v_regex.set(True)

    def collect_opt() -> dict:
        return {
            "find": v_find.get(), "repl": v_repl.get(),
            "use_regex": v_regex.get(), "case_sensitive": v_case.get(),
            "del_pos": v_delpos.get(), "del_cnt": v_delcnt.get(),
            "insert_text": v_ins.get(), "insert_pos": v_inspos.get(),
            "space_mode": v_space.get(),
            "prefix": v_prefix.get(), "suffix": v_suffix.get(),
            "num_on": v_numon.get(), "num_start": v_numstart.get(),
            "num_step": v_numstep.get(), "num_width": v_numwidth.get(),
            "num_pos": v_numpos.get(),
            "rnd_on": v_rndon.get(), "rnd_len": v_rndlen.get(),
            "rnd_mode": v_rndmode.get(), "rnd_digit": v_rnddigit.get(),
            "rnd_lower": v_rndlower.get(), "rnd_upper": v_rndupper.get(),
            "ext": v_ext.get(), "case_mode": v_casemode.get(),
        }

    def refresh(*_a):
        nonlocal plan
        cur = collect_opt()
        plan = build_plan(paths, cur)
        tree.delete(*tree.get_children())
        for it in plan:
            st = it["status"]
            tag = "warn" if st in ("重名冲突", "目标已存在") or st.startswith("正则") else \
                  ("dim" if st == "未改变" else ("ok" if st == "待改" else ""))
            tree.insert("", "end", values=(it["old"], it["new"], st), tags=(tag,))

        n = sum(1 for it in plan if it["status"] == "待改")
        bad = sum(1 for it in plan if it["status"] in ("重名冲突", "目标已存在")
                  or it["status"].startswith("正则"))
        txt = f"共 {len(plan)} 项，待改 {n} 项"
        if bad:
            txt += f"，冲突 {bad} 项（先处理冲突再执行）"
        status.config(text=txt, fg=WARN if bad else FG_DIM)
        update_hint()

    def update_hint():
        """底部提示：正则对不对、变量怎么用，都直接说清楚。"""
        parts = []
        pat = v_find.get()
        if pat:
            sample = paths[0].name if paths else "20241201_会议纪要.docx"
            if v_regex.get():
                try:
                    flags = 0 if v_case.get() else re.IGNORECASE
                    cnt = len(re.findall(pat, sample, flags))
                    if cnt:
                        parts.append(f"正则匹配正常：在「{sample}」里命中 {cnt} 处")
                    else:
                        parts.append(f"正则能编译，但在「{sample}」里没匹配到")
                except re.error as exc:
                    parts.append(f"正则写错了：{exc}（点「正则?」看示例）")
            else:
                cnt = (sample.count(pat) if v_case.get() else
                       sample.lower().count(pat.lower()))
                parts.append(f"普通查找：在该文件名里出现 {cnt} 次")
        else:
            parts.append("可用变量：%name% 原名  %n% 序号  %date% 日期  %time% 时间  %parent% 文件夹名")
        if v_rndon.get() and v_rndmode.get() == "替换整名":
            parts.append("随机命名会连前缀编号一起替换掉整名")
        hint.config(text="   ".join(parts),
                    fg=WARN if any("错" in p for p in parts) else "#6d7f92")

    def add_paths(items: list[Path]):
        for p in items:
            try:
                rp = p.resolve()
            except Exception:
                continue
            if rp not in paths:
                paths.append(rp)
        refresh()

    def add_files():
        sel = filedialog.askopenfilenames(title="选择要改名的文件", parent=root)
        if sel:
            add_paths([Path(s) for s in sel])

    def add_folder():
        folder = filedialog.askdirectory(title="选择文件夹", parent=root)
        if not folder:
            return
        base = Path(folder)
        found: list[Path] = []
        try:
            if sub_var.get():
                for p in sorted(base.rglob("*")):
                    if p.is_file():
                        found.append(p)
                for p in sorted(base.rglob("*")):
                    if p.is_dir():
                        found.append(p)
            else:
                found = list(sorted(base.iterdir()))
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("添加文件夹", f"读取失败：{exc}", parent=root)
            return
        add_paths(found)

    def remove_sel():
        for iid in tree.selection():
            idx = tree.index(iid)
            if 0 <= idx < len(paths):
                paths.pop(idx)
        refresh()

    def do_rename():
        if not plan:
            return
        todo = [it for it in plan if it["new"] != it["old"] and it["status"] == "待改"]
        if not todo:
            messagebox.showinfo("批量重命名", "没有需要修改的项目。", parent=root)
            return
        if not messagebox.askyesno("批量重命名",
                                   f"即将重命名 {len(todo)} 个对象，确定执行？",
                                   parent=root):
            return
        done, errors = execute_plan(plan)
        new_paths = []
        for it in plan:
            if it["new"] != it["old"] and it["status"] == "待改":
                new_paths.append(it["path"].with_name(it["new"]))
            else:
                new_paths.append(it["path"])
        paths[:] = new_paths
        refresh()
        msg = f"完成 {done} 项。"
        if errors:
            msg += "\n\n失败：\n" + "\n".join(errors[:8])
        messagebox.showinfo("批量重命名", msg + "\n\n（可用「撤销」还原这一次）", parent=root)

    def do_undo():
        if not _undo_path().exists():
            messagebox.showinfo("撤销", "没有可撤销的改名记录。", parent=root)
            return
        if not messagebox.askyesno("撤销", "把上一次改名还原成原名？", parent=root):
            return
        done, errors, restored = undo_last()
        paths[:] = restored
        refresh()
        msg = f"已还原 {done} 项。"
        if errors:
            msg += "\n\n" + "\n".join(errors[:8])
        messagebox.showinfo("撤销", msg, parent=root)

    mkbtn(tools, "添加文件", add_files, width=9)
    mkbtn(tools, "添加文件夹", add_folder, width=10)
    chk_sub.pack(side="left", padx=(0, 12))
    mkbtn(tools, "移除选中", remove_sel, width=9)
    mkbtn(tools, "清空", lambda: (paths.clear(), refresh()), width=6)
    tk.Label(tools, text="支持从资源管理器直接拖入", bg=PANEL_BG, fg="#6d7f92",
             font=("Microsoft YaHei UI", 8)).pack(side="right")

    mkbtn(bottom, "执行重命名", do_rename, bg=BTN_GO, width=12)
    mkbtn(bottom, "撤销上次", do_undo, bg=BTN_UNDO, width=10)

    # 控件变化 → 刷新预览
    for v in (v_find, v_repl, v_delpos, v_delcnt, v_ins, v_inspos, v_prefix, v_suffix,
              v_numstart, v_numstep, v_numwidth, v_ext, v_numpos, v_casemode,
              v_space, v_rndlen, v_rndmode):
        v.trace_add("write", lambda *_: refresh())
    for v in (v_regex, v_case, v_numon, v_rndon, v_rnddigit, v_rndlower, v_rndupper):
        v.trace_add("write", lambda *_: refresh())

    def save_and_close(_e=None):
        opt.update(collect_opt())
        save_config(opt)
        try:
            root.destroy()
        except Exception:
            pass

    bar.tag_bind("close", "<Button-1>", save_and_close)
    root.bind("<Escape>", save_and_close)

    # 拖放
    drop = enable_drop(root, None)

    def drain():
        if drop["queue"]:
            items = [Path(p) for p in drop["queue"]]
            drop["queue"].clear()
            add_paths(items)
        try:
            root.after(200, drain)
        except Exception:
            pass

    root.after(200, drain)

    # 命令行/拖到 exe 上的参数
    raw = list(argv) if argv is not None else sys.argv[1:]
    if "--plugin" in raw:
        # 由主程序以 --plugin rename 拉起时，别把插件 key 当文件名加进列表
        raw = []
    raw = [a for a in raw if not a.startswith("-")]
    if raw:
        add_paths([Path(a) for a in raw])

    refresh()
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())