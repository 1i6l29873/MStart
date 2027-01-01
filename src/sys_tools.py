# -*- coding: utf-8 -*-
"""MStart 系统工具。

这里放三类和 Windows 打交道的功能：

* 文件占用解锁（Restart Manager 查占用进程 → 结束进程释放句柄）
* 端口与连接查看（netstat 解析 + 结束进程）
* 垃圾深度清理（空目录 / 零字节文件 / 超长路径，供「一键清理系统垃圾」调用）
* 健康中心（日志 / 诊断 / 备份 / 更新 + 一键体检 + 一键修复）

主程序（vstart_clone.py）只在系统功能分发处调用本模块，避免主文件继续膨胀。
所有对话框都在调用方传入的 master 上创建，不自行 mainloop。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes
import json
import os
import shutil
import string
import subprocess
import sys
import time
import tkinter as tk
import traceback
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

from errlog import swallow as _swallow
import app_paths
import logpaths

NO_WINDOW = 0x08000000
MAX_PATH = 260
FONT = ("Microsoft YaHei", 9)
FONT_SMALL = ("Microsoft YaHei", 8)


def _config_dir() -> Path:
    try:
        return Path(app_paths.config_dir())
    except Exception:
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return Path(base) / "MStart" / "config"


def _fmt_size(n: float) -> str:
    try:
        n = float(n)
    except Exception:
        return "?"
    if n >= 1024 ** 3:
        return "%.2f GB" % (n / 1024 ** 3)
    if n >= 1024 ** 2:
        return "%.1f MB" % (n / 1024 ** 2)
    if n >= 1024:
        return "%d KB" % (n // 1024)
    return "%d B" % n


def _dir_size(path: Path, limit_files: int = 20000) -> tuple[int, int]:
    """目录里所有文件的 (总字节, 文件数)，超过 limit_files 就停。"""
    total = count = 0
    try:
        stack = [str(path)]
        while stack and count < limit_files:
            cur = stack.pop()
            try:
                with os.scandir(cur) as it:
                    for de in it:
                        try:
                            if de.is_dir(follow_symlinks=False):
                                stack.append(de.path)
                            else:
                                total += de.stat(follow_symlinks=False).st_size
                                count += 1
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception as exc:
        _swallow("sys_tools._dir_size", exc)
    return total, count


def _proc_name(pid: int) -> str:
    """进程名：优先 psutil，其次 QueryFullProcessImageNameW。"""
    if pid <= 0:
        return "System Idle" if pid == 0 else "System"
    if pid == 4:
        return "System"
    try:
        import psutil
        try:
            return psutil.Process(pid).name()
        except Exception:
            return "（已退出）"
    except Exception:
        pass
    try:
        k32 = ctypes.windll.kernel32
        PROC_QUERY_LIMITED = 0x1000
        h = k32.OpenProcess(PROC_QUERY_LIMITED, False, int(pid))
        if not h:
            return "（无权限读取）"
        try:
            buf = ctypes.create_unicode_buffer(1024)
            size = wintypes.DWORD(1024)
            k32.QueryFullProcessImageNameW.argtypes = [
                wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                ctypes.POINTER(wintypes.DWORD)]
            if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                return os.path.basename(buf.value)
        finally:
            k32.CloseHandle(h)
    except Exception as exc:
        _swallow("sys_tools._proc_name", exc)
    return "?"


def kill_process(pid: int, tree: bool = False) -> str | None:
    """结束一个进程，成功返回 None，失败返回命令输出。"""
    try:
        pid = int(pid)
    except Exception:
        return "无效的 PID"
    if pid in (0, 4):
        return "系统进程不能结束"
    cmd = ["taskkill", "/PID", str(pid), "/F"]
    if tree:
        cmd.append("/T")
    try:
        r = subprocess.run(cmd, capture_output=True, creationflags=NO_WINDOW,
                           timeout=15)
        text = (r.stdout or b"").decode("mbcs", "replace") + \
               (r.stderr or b"").decode("mbcs", "replace")
        if r.returncode == 0:
            return None
        return (text or f"taskkill 返回 {r.returncode}").strip()
    except Exception as exc:
        return str(exc)


# ============================================================
# 1. 文件占用解锁
# ============================================================
class _RM_UNIQUE_PROCESS(ctypes.Structure):
    _fields_ = [("dwProcessId", wintypes.DWORD),
                ("ProcessStartTime", wintypes.FILETIME)]


class _RM_PROCESS_INFO(ctypes.Structure):
    _fields_ = [("Process", _RM_UNIQUE_PROCESS),
                ("strAppName", wintypes.WCHAR * 256),
                ("strServiceShortName", wintypes.WCHAR * 64),
                ("ApplicationType", wintypes.ULONG),
                ("AppStatus", wintypes.ULONG),
                ("TSSessionId", wintypes.DWORD),
                ("bRestartable", wintypes.BOOL)]


_ERROR_MORE_DATA = 234
_APP_TYPES = {0: "未知", 1: "程序", 2: "服务", 3: "驱动", 4: "程序", 5: "服务"}


def find_file_lockers(path: str) -> list[dict]:
    """用 Windows Restart Manager 查询正在占用 path 的进程。"""
    path = os.path.abspath(path)
    if not os.path.exists(path):
        raise FileNotFoundError(path)
    rm = ctypes.windll.rstrtmgr
    rm.RmStartSession.argtypes = [ctypes.POINTER(wintypes.DWORD), wintypes.DWORD,
                                  wintypes.LPWSTR]
    rm.RmStartSession.restype = wintypes.DWORD
    rm.RmRegisterResources.argtypes = [wintypes.DWORD, wintypes.UINT,
                                       ctypes.POINTER(wintypes.LPCWSTR),
                                       wintypes.UINT, ctypes.c_void_p,
                                       wintypes.UINT, ctypes.c_void_p]
    rm.RmRegisterResources.restype = wintypes.DWORD
    rm.RmGetList.argtypes = [wintypes.DWORD, ctypes.POINTER(wintypes.UINT),
                             ctypes.POINTER(wintypes.UINT),
                             ctypes.POINTER(_RM_PROCESS_INFO),
                             ctypes.POINTER(wintypes.DWORD)]
    rm.RmGetList.restype = wintypes.DWORD
    rm.RmEndSession.argtypes = [wintypes.DWORD]
    rm.RmEndSession.restype = wintypes.DWORD

    handle = wintypes.DWORD(0)
    key = ctypes.create_unicode_buffer(64)
    rc = rm.RmStartSession(ctypes.byref(handle), 0, key)
    if rc != 0:
        raise OSError(f"RmStartSession 失败（{rc}）")
    try:
        files = (wintypes.LPCWSTR * 1)(path)
        rc = rm.RmRegisterResources(handle, 1, files, 0, None, 0, None)
        if rc != 0:
            raise OSError(f"RmRegisterResources 失败（{rc}）")
        needed = wintypes.UINT(0)
        count = wintypes.UINT(0)
        reasons = wintypes.DWORD(0)
        rc = rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count),
                          None, ctypes.byref(reasons))
        if rc not in (0, _ERROR_MORE_DATA):
            raise OSError(f"RmGetList 失败（{rc}）")
        total = needed.value or count.value
        if total <= 0:
            return []
        arr = (_RM_PROCESS_INFO * total)()
        count = wintypes.UINT(total)
        rc = rm.RmGetList(handle, ctypes.byref(needed), ctypes.byref(count),
                          arr, ctypes.byref(reasons))
        if rc != 0:
            raise OSError(f"RmGetList 失败（{rc}）")
        out = []
        for i in range(count.value):
            info = arr[i]
            pid = int(info.Process.dwProcessId)
            app = (info.strAppName or "").strip()
            if not app:
                app = _proc_name(pid)
            out.append({
                "pid": pid,
                "name": app,
                "service": (info.strServiceShortName or "").strip(),
                "type": _APP_TYPES.get(int(info.ApplicationType), "未知"),
                "restartable": bool(info.bRestartable),
            })
        return out
    finally:
        try:
            rm.RmEndSession(handle)
        except Exception as exc:
            _swallow("sys_tools.find_file_lockers.end", exc)


def _expand_lock_targets(path: str, cap: int = 300) -> list[str]:
    """用户选目录时，把目录下两层内的文件摊平成待检测列表。"""
    if not os.path.isdir(path):
        return [path]
    out: list[str] = []
    base_depth = path.rstrip("\\").count("\\")
    stack = [path]
    while stack and len(out) < cap:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for de in it:
                    try:
                        if de.is_dir(follow_symlinks=False):
                            if cur.rstrip("\\").count("\\") - base_depth < 2:
                                stack.append(de.path)
                        else:
                            out.append(de.path)
                            if len(out) >= cap:
                                break
                    except OSError:
                        continue
        except OSError:
            continue
    return out or [path]


class FileUnlockDialog(tk.Toplevel):
    """文件占用解锁：查出占用进程，结束进程后文件即可删除/改名。"""

    def __init__(self, master):
        super().__init__(master)
        self.title("文件占用解锁")
        self.transient(master)
        self.resizable(True, True)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry("700x430+%d+%d" % (max(0, (sw - 700) // 2),
                                         max(0, (sh - 430) // 2)))
        self.rows: list[dict] = []
        self._build()

    def _build(self) -> None:
        top = tk.Frame(self)
        top.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(top, text="文件/目录：", font=FONT).pack(side="left")
        self.var_path = tk.StringVar()
        ent = tk.Entry(top, textvariable=self.var_path, font=FONT)
        ent.pack(side="left", fill="x", expand=True, padx=(0, 4))
        tk.Button(top, text="选择文件", width=9,
                  command=self._pick_file).pack(side="left", padx=2)
        tk.Button(top, text="选择目录", width=9,
                  command=self._pick_dir).pack(side="left", padx=2)

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=10, pady=(0, 4))
        self.btn_detect = tk.Button(bar, text="检测占用", width=10,
                                    command=self.detect)
        self.btn_detect.pack(side="left")
        tk.Button(bar, text="结束全部占用进程", width=16,
                  command=self._kill_all).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="结束选中进程", width=12,
                  command=self._kill_selected).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="打开所在目录", width=12,
                  command=self._open_dir).pack(side="left", padx=(6, 0))

        box = tk.Frame(self)
        box.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        cols = ("file", "proc", "pid", "type", "restart")
        self.tree = ttk.Treeview(box, columns=cols, show="headings",
                                 selectmode="extended")
        for col, text, width, anchor in (
                ("file", "文件", 190, "w"), ("proc", "占用进程", 190, "w"),
                ("pid", "PID", 60, "center"), ("type", "类型", 60, "center"),
                ("restart", "可重启", 60, "center")):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=width, anchor=anchor,
                             stretch=(col in ("file", "proc")))
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        self.status = tk.StringVar(
            value="选择要删除/改名的文件，点「检测占用」查出是谁锁着它。")
        tk.Label(self, textvariable=self.status, anchor="w", fg="#555555",
                 font=FONT_SMALL).pack(fill="x", padx=10)
        tk.Button(self, text="关闭", width=8,
                  command=self.destroy).pack(anchor="e", padx=10, pady=(0, 8))

    # ---------- 选择 ----------
    def _pick_file(self) -> None:
        p = filedialog.askopenfilename(parent=self, title="选择被占用的文件")
        if p:
            self.var_path.set(os.path.normpath(p))

    def _pick_dir(self) -> None:
        p = filedialog.askdirectory(parent=self, title="选择被占用的目录")
        if p:
            self.var_path.set(os.path.normpath(p))

    def _open_dir(self) -> None:
        p = self.var_path.get().strip().strip('"')
        if not p:
            return
        target = p if os.path.isdir(p) else os.path.dirname(p)
        try:
            os.startfile(target or ".")
        except Exception as exc:
            messagebox.showerror("文件占用解锁", f"打不开目录：\n{exc}", parent=self)

    # ---------- 检测 ----------
    def detect(self) -> None:
        p = self.var_path.get().strip().strip('"')
        if not p:
            messagebox.showinfo("文件占用解锁", "请先选择要检测的文件或目录。",
                                parent=self)
            return
        if not os.path.exists(p):
            messagebox.showwarning("文件占用解锁", "路径不存在：\n" + p, parent=self)
            return
        targets = _expand_lock_targets(p)
        self.tree.delete(*self.tree.get_children())
        self.rows = []
        errors = 0
        self.status.set("正在检测 %d 个文件的占用情况…" % len(targets))
        self.update_idletasks()
        for f in targets:
            try:
                lockers = find_file_lockers(f)
            except Exception:
                errors += 1
                continue
            for info in lockers:
                self.rows.append({"file": f, **info})
        for i, r in enumerate(self.rows):
            self.tree.insert("", "end", iid=str(i), values=(
                os.path.basename(r["file"]) or r["file"],
                r["name"] or _proc_name(r["pid"]), r["pid"], r["type"],
                "是" if r["restartable"] else ""))
        if self.rows:
            pids = {r["pid"] for r in self.rows if r["pid"] > 4}
            self.status.set("检测到 %d 个进程占用 %d 个文件（共 %d 个不同 PID）。"
                            % (len(self.rows), len({r['file'] for r in self.rows}),
                               len(pids)))
        elif errors and errors == len(targets):
            self.status.set("检测失败：Restart Manager 不可用（%d 个文件）。" % errors)
            messagebox.showerror(
                "文件占用解锁",
                "检测失败：当前系统无法使用 Restart Manager。\n"
                "常见原因是系统服务 RPC 异常，重启后再试。", parent=self)
        else:
            self.status.set("没有检测到占用进程。文件可能已被释放，"
                            "或被系统/驱动占用（这类占用无法用本工具结束）。")

    # ---------- 结束 ----------
    def _selected_pids(self) -> list[int]:
        pids = []
        for iid in self.tree.selection():
            try:
                r = self.rows[int(iid)]
            except Exception:
                continue
            if r["pid"] > 4 and r["pid"] not in pids:
                pids.append(r["pid"])
        return pids

    def _kill_selected(self) -> None:
        pids = self._selected_pids()
        if not pids:
            messagebox.showinfo("文件占用解锁", "请先在列表里选中要结束的进程。",
                                parent=self)
            return
        self._kill_pids(pids)

    def _kill_all(self) -> None:
        pids = []
        for r in self.rows:
            if r["pid"] > 4 and r["pid"] not in pids:
                pids.append(r["pid"])
        if not pids:
            messagebox.showinfo("文件占用解锁", "还没有检测到占用进程。\n"
                                              "请先点「检测占用」。", parent=self)
            return
        self._kill_pids(pids)

    def _kill_pids(self, pids: list[int]) -> None:
        names = "、".join(_proc_name(p) for p in pids[:5])
        if len(pids) > 5:
            names += " 等"
        if not messagebox.askyesno(
                "结束占用进程",
                "将强制结束以下进程：\n%s\n\n未保存的数据会丢失，确定继续？" % names,
                parent=self, default=messagebox.NO):
            return
        fails = []
        for pid in pids:
            err = kill_process(pid)
            if err:
                fails.append(f"PID {pid}（{_proc_name(pid)}）：{err}")
        if fails:
            messagebox.showwarning(
                "文件占用解锁",
                "部分进程未能结束：\n" + "\n".join(fails[:8]) +
                ("\n…" if len(fails) > 8 else "") +
                "\n\n管理员权限的进程需要以管理员身份运行本程序才能结束。",
                parent=self)
        self.detect()


def open_file_unlock_dialog(master) -> None:
    FileUnlockDialog(master)


# ============================================================
# 2. 端口与连接查看
# ============================================================
def _split_addr(text: str) -> tuple[str, str]:
    """把 '0.0.0.0:135' / '[::]:135' / '*:*' 拆成 (地址, 端口)。"""
    if not text:
        return "", ""
    host, sep, port = text.rpartition(":")
    if not sep:
        return text, ""
    return host.strip("[]"), port


def _netstat_rows() -> list[dict]:
    """读取 netstat -ano，返回 [{proto, local, lport, remote, rport, state, pid}]。"""
    try:
        r = subprocess.run(["netstat", "-ano"], capture_output=True,
                           creationflags=NO_WINDOW, timeout=25)
        raw = r.stdout or b""
    except Exception:
        return []
    text = ""
    for enc in ("mbcs", "gbk", "utf-8"):
        try:
            text = raw.decode(enc)
            break
        except Exception:
            continue
    rows: list[dict] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 4:
            continue
        proto = parts[0].upper()
        if proto not in ("TCP", "UDP"):
            continue
        local, remote = parts[1], parts[2]
        if proto == "TCP":
            if len(parts) < 5:
                continue
            state, pid_s = parts[3], parts[4]
        else:
            if len(parts) < 4:
                continue
            state, pid_s = "", parts[3]
        try:
            pid = int(pid_s)
        except Exception:
            pid = -1
        lhost, lport = _split_addr(local)
        rhost, rport = _split_addr(remote)
        rows.append({"proto": proto, "local": local, "lhost": lhost,
                     "lport": lport, "remote": remote, "rhost": rhost,
                     "rport": rport, "state": state or "-", "pid": pid})
    return rows


def _split_port_key(port: str) -> tuple[int, str]:
    try:
        return (int(port), "")
    except Exception:
        return (1 << 30, str(port))


class PortsDialog(tk.Toplevel):
    """端口与连接查看：列出 TCP/UDP 连接，可直接结束对应进程。"""

    def __init__(self, master):
        super().__init__(master)
        self.title("端口与连接查看")
        self.transient(master)
        self.resizable(True, True)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry("900x540+%d+%d" % (max(0, (sw - 900) // 2),
                                         max(0, (sh - 540) // 2)))
        self.rows: list[dict] = []
        self._proc_cache: dict[int, str] = {}
        self._auto_id = None
        self._build()
        self.refresh()

    def _build(self) -> None:
        top = tk.Frame(self)
        top.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(top, text="过滤：", font=FONT).pack(side="left")
        self.var_kw = tk.StringVar()
        ent = tk.Entry(top, textvariable=self.var_kw, font=FONT, width=22)
        ent.pack(side="left", padx=(0, 6))
        ent.bind("<KeyRelease>", lambda _e: self._fill())
        tk.Label(top, text="协议：", font=FONT).pack(side="left")
        self.var_proto = tk.StringVar(value="全部")
        cb = ttk.Combobox(top, textvariable=self.var_proto, width=6,
                          state="readonly", values=("全部", "TCP", "UDP"))
        cb.pack(side="left", padx=(0, 6))
        cb.bind("<<ComboboxSelected>>", lambda _e: self._fill())
        self.var_listen = tk.BooleanVar(value=False)
        tk.Checkbutton(top, text="只看监听", variable=self.var_listen,
                       command=self._fill, font=FONT).pack(side="left")
        self.var_auto = tk.BooleanVar(value=False)
        tk.Checkbutton(top, text="自动刷新(4s)", variable=self.var_auto,
                       command=self._toggle_auto, font=FONT).pack(side="left",
                                                                 padx=(8, 0))
        tk.Button(top, text="刷新", width=6,
                  command=self.refresh).pack(side="right")

        box = tk.Frame(self)
        box.pack(fill="both", expand=True, padx=10, pady=(0, 4))
        cols = ("proto", "local", "remote", "state", "pid", "proc")
        self.tree = ttk.Treeview(box, columns=cols, show="headings",
                                 selectmode="browse")
        for col, text, width, anchor in (
                ("proto", "协议", 55, "center"), ("local", "本地地址", 210, "w"),
                ("remote", "远程地址", 210, "w"), ("state", "状态", 100, "center"),
                ("pid", "PID", 60, "center"), ("proc", "进程", 160, "w")):
            self.tree.heading(col, text=text, anchor=anchor)
            self.tree.column(col, width=width, anchor=anchor,
                             stretch=(col in ("local", "remote", "proc")))
        sb = ttk.Scrollbar(box, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tree.bind("<Double-Button-1>", lambda _e: self._kill_selected())

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=10, pady=(0, 4))
        tk.Button(bar, text="结束选中进程", width=13,
                  command=self._kill_selected).pack(side="left")
        tk.Button(bar, text="复制本行", width=9,
                  command=self._copy_row).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="复制全部", width=9,
                  command=self._copy_all).pack(side="left", padx=(6, 0))
        self.status = tk.StringVar(value="")
        tk.Label(bar, textvariable=self.status, fg="#555555",
                 font=FONT_SMALL).pack(side="left", padx=10)
        tk.Button(bar, text="关闭", width=8,
                  command=self.destroy).pack(side="right")

    # ---------- 数据 ----------
    def _proc_label(self, pid: int) -> str:
        if pid not in self._proc_cache:
            self._proc_cache[pid] = _proc_name(pid)
        return self._proc_cache[pid]

    def refresh(self) -> None:
        self.rows = _netstat_rows()
        self._proc_cache.clear()
        self._fill()

    def _visible(self) -> list[dict]:
        kw = self.var_kw.get().strip().lower()
        proto = self.var_proto.get()
        listen = bool(self.var_listen.get())
        out = []
        for r in self.rows:
            if proto != "全部" and r["proto"] != proto:
                continue
            if listen and r["state"] != "LISTENING" and r["proto"] == "TCP":
                continue
            if kw:
                hay = " ".join((r["local"], r["remote"], r["state"],
                                str(r["pid"]), self._proc_label(r["pid"]))).lower()
                if kw not in hay:
                    continue
            out.append(r)
        out.sort(key=lambda x: (x["proto"], _split_port_key(x["lport"]),
                                x["local"]))
        return out

    def _fill(self) -> None:
        self._proc_cache.clear()
        self.tree.delete(*self.tree.get_children())
        vis = self._visible()
        for i, r in enumerate(vis):
            self.tree.insert("", "end", iid=str(i), values=(
                r["proto"], r["local"], r["remote"], r["state"], r["pid"],
                self._proc_label(r["pid"])))
        listen_n = sum(1 for r in vis if r["state"] == "LISTENING")
        self.status.set("共 %d 条（监听 %d）；双击一行可结束对应进程。"
                        % (len(vis), listen_n))

    # ---------- 动作 ----------
    def _selected_row(self) -> dict | None:
        sel = self.tree.selection()
        if not sel:
            return None
        vis = self._visible()
        try:
            return vis[int(sel[0])]
        except Exception:
            return None

    def _kill_selected(self) -> None:
        r = self._selected_row()
        if not r:
            messagebox.showinfo("端口与连接查看", "请先选中一行连接。", parent=self)
            return
        pid = r["pid"]
        if pid <= 4:
            messagebox.showinfo("端口与连接查看", "这一行属于系统进程，不能结束。",
                                parent=self)
            return
        name = self._proc_label(pid)
        if not messagebox.askyesno(
                "结束进程",
                "结束 %s（PID %d）？\n\n该进程的所有端口都会释放，"
                "未保存的数据会丢失。" % (name, pid),
                parent=self, default=messagebox.NO):
            return
        err = kill_process(pid)
        if err:
            messagebox.showerror("结束进程失败",
                                 f"{name}（PID {pid}）未能结束：\n{err}\n\n"
                                 "系统/管理员进程需要以管理员身份运行本程序。",
                                 parent=self)
        self.refresh()

    def _copy_row(self) -> None:
        r = self._selected_row()
        if not r:
            return
        text = "%s %s -> %s %s PID=%s %s" % (
            r["proto"], r["local"], r["remote"], r["state"], r["pid"],
            self._proc_label(r["pid"]))
        self._copy(text)

    def _copy_all(self) -> None:
        lines = ["%s %s -> %s %s PID=%s %s" % (
            r["proto"], r["local"], r["remote"], r["state"], r["pid"],
            self._proc_label(r["pid"])) for r in self._visible()]
        self._copy("\n".join(lines))

    def _copy(self, text: str) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
            self.status.set("已复制到剪贴板。")
        except Exception as exc:
            _swallow("sys_tools.PortsDialog._copy", exc)

    def _toggle_auto(self) -> None:
        if self._auto_id:
            try:
                self.after_cancel(self._auto_id)
            except Exception:
                pass
            self._auto_id = None
        if self.var_auto.get():
            self._tick_auto()

    def _tick_auto(self) -> None:
        self._auto_id = None
        if not self.winfo_exists():
            return
        if self.var_auto.get():
            self.refresh()
            self._auto_id = self.after(4000, self._tick_auto)

    def destroy(self) -> None:
        if self._auto_id:
            try:
                self.after_cancel(self._auto_id)
            except Exception:
                pass
            self._auto_id = None
        super().destroy()


def open_ports_dialog(master) -> None:
    PortsDialog(master)


# ============================================================
# 3. 垃圾深度清理：空目录 / 零字节 / 超长路径
# ============================================================
def _long_path(path: str) -> str:
    if path.startswith("\\\\?\\"):
        return path
    return "\\\\?\\" + os.path.abspath(path)


def _short_path(path: str) -> str:
    return path[4:] if path.startswith("\\\\?\\") else path


def _norm_path(path: str) -> str:
    return os.path.normcase(os.path.normpath(_short_path(path)))


def _is_reparse(entry) -> bool:
    try:
        st = entry.stat(follow_symlinks=False)
    except OSError:
        return True
    return bool(getattr(st, "st_file_attributes", 0) & 0x400)


def clean_extra_junk(roots, exclude=()) -> dict:
    """清理空目录 / 零字节文件 / 超长路径文件，只动传入的 roots。

    超长路径（>260 字符）用 ``\\\\?\\`` 前缀访问，普通 API 到不了那里。
    返回统计：empty_dirs / zero_files / long_files / freed / skipped。
    """
    stats = {"empty_dirs": 0, "zero_files": 0, "long_files": 0,
             "freed": 0, "skipped": 0}
    ex = [_norm_path(p) for p in exclude if p]

    def excluded(real: str) -> bool:
        low = _norm_path(real)
        for e in ex:
            if low == e or low.startswith(e + os.sep):
                return True
        return False

    def visit(root_real: str) -> None:
        # 后序处理：先把子目录清完，回来再判断父目录是否已空
        stack: list[tuple[str, bool]] = [(root_real, False)]
        while stack:
            real, done = stack.pop()
            if done:
                if real != root_real:
                    try:
                        os.rmdir(_long_path(real))
                        stats["empty_dirs"] += 1
                    except Exception:
                        pass
                continue
            try:
                entries = list(os.scandir(_long_path(real)))
            except Exception:
                stats["skipped"] += 1
                continue
            stack.append((real, True))
            for de in entries:
                try:
                    child = _short_path(de.path)
                    if excluded(child) or _is_reparse(de):
                        continue
                    if de.is_dir(follow_symlinks=False):
                        stack.append((child, False))
                        continue
                    size = de.stat(follow_symlinks=False).st_size
                    if size == 0:
                        os.remove(_long_path(child))
                        stats["zero_files"] += 1
                    elif len(child) >= MAX_PATH:
                        os.remove(_long_path(child))
                        stats["long_files"] += 1
                        stats["freed"] += size
                except Exception:
                    stats["skipped"] += 1

    for root in roots or ():
        rp = os.path.abspath(os.path.expandvars(str(root)))
        try:
            if os.path.isdir(rp) and not excluded(rp):
                visit(rp)
        except Exception:
            stats["skipped"] += 1
    return stats


# ============================================================
# 4. 失效条目定位：按文件名重新扫描
# ============================================================
_SKIP_WALK = {
    "$recycle.bin", "system volume information", "windows", "programdata",
    "recovery", "perflogs", "$windows.~bt", "$windows.~ws", "node_modules",
    ".git", "__pycache__", "winsxs", "installer", "driverstore",
}


def _fixed_drives() -> list[str]:
    out = []
    try:
        k32 = ctypes.windll.kernel32
    except Exception:
        return out
    for ch in string.ascii_uppercase:
        root = f"{ch}:\\"
        try:
            if k32.GetDriveTypeW(root) == 3:
                out.append(root)
        except Exception:
            continue
    return out


def locate_files(names, index=None, time_budget: float = 25.0,
                 should_stop=None, progress=None) -> dict[str, str]:
    """按文件名（含扩展名）在本机找文件，返回 {小写文件名: 新路径}。

    先查主程序已有的搜索索引（毫秒级），索引里没有的再扫固定磁盘，
    扫描有总时间预算，且每扫完一层都会检查 should_stop()。
    """
    wanted = {str(n).lower(): str(n) for n in (names or []) if n}
    found: dict[str, str] = {}
    if not wanted:
        return found
    paths = list(getattr(index, "paths", None) or [])
    lnames = list(getattr(index, "names", None) or [])
    for p, nm in zip(paths, lnames):
        if nm in wanted and nm not in found:
            found[nm] = p
    remaining = set(wanted) - set(found)
    if not remaining:
        return found
    deadline = time.monotonic() + max(2.0, float(time_budget or 0))
    scanned = 0
    for drive in _fixed_drives():
        if not remaining or time.monotonic() > deadline:
            break
        stack: list[tuple[str, int]] = [(drive, 0)]
        while stack and remaining:
            if time.monotonic() > deadline or (should_stop and should_stop()):
                return found
            cur, depth = stack.pop()
            try:
                entries = list(os.scandir(cur))
            except OSError:
                continue
            scanned += 1
            if progress is not None and scanned % 400 == 0:
                try:
                    progress(len(found), len(wanted))
                except Exception:
                    pass
            for de in entries:
                try:
                    nm = de.name.lower()
                    if de.is_dir(follow_symlinks=False):
                        if depth < 8 and nm not in _SKIP_WALK and not nm.startswith("$"):
                            stack.append((de.path, depth + 1))
                    elif nm in remaining:
                        found[nm] = de.path
                        remaining.discard(nm)
                        if not remaining:
                            break
                except OSError:
                    continue
    return found


# ============================================================
# 5. 健康中心：日志 / 诊断 / 备份 / 更新 + 体检 + 修复
# ============================================================
def _tail_text(path: Path, max_bytes: int = 96 * 1024) -> str:
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - max_bytes))
            data = f.read()
        text = data.decode("utf-8", "replace")
        return text
    except Exception as exc:
        return f"（读取失败：{exc}）"


def _count_log_errors(path: Path) -> int:
    """粗数日志里的错误行：Traceback / [已忽略] / ERROR / 失败。"""
    try:
        text = _tail_text(path)
    except Exception:
        return 0
    n = 0
    for line in text.splitlines():
        low = line.lower()
        if ("traceback" in low or "[已忽略]" in line
                or " error" in low or "失败" in line or "exception" in low):
            n += 1
    return n


class HealthCenterDialog(tk.Toplevel):
    """健康中心：把日志、诊断、备份、更新合成一页，附一键体检 / 一键修复。"""

    LOG_NAMES = ("crash.log", "error.log", "drop-debug.log",
                 "desktoplite-error.log")

    def __init__(self, master, app):
        super().__init__(master)
        self.app = app
        self.title("健康中心")
        self.transient(master)
        self.resizable(True, True)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry("820x600+%d+%d" % (max(0, (sw - 820) // 2),
                                         max(0, (sh - 600) // 2)))
        self.cfg_dir = _config_dir()
        self.log_dir = logpaths.log_dir()
        self._logs: list[Path] = []
        self._diags: list[Path] = []
        self._backups: list[Path] = []
        self._build()
        self.after(200, self.run_check)

    # ---------- 骨架 ----------
    def _build(self) -> None:
        head = tk.Frame(self)
        head.pack(fill="x", padx=10, pady=(10, 4))
        tk.Label(head, text="MStart 健康中心", font=("Microsoft YaHei", 12, "bold")
                 ).pack(side="left")
        tk.Button(head, text="关闭", width=8,
                  command=self.destroy).pack(side="right")
        tk.Button(head, text="一键修复", width=10,
                  command=self.run_fix).pack(side="right", padx=(0, 6))
        tk.Button(head, text="一键体检", width=10,
                  command=self.run_check).pack(side="right", padx=(0, 6))

        self.summary = tk.StringVar(value="点「一键体检」检查配置、日志、索引、备份与磁盘状态。")
        tk.Label(self, textvariable=self.summary, anchor="w", font=FONT,
                 fg="#205080").pack(fill="x", padx=12)

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=10, pady=(4, 10))
        self._tab_report()
        self._tab_logs()
        self._tab_diag()
        self._tab_backup()
        self._tab_update()

    def _tab_report(self) -> None:
        f = tk.Frame(self.nb)
        self.nb.add(f, text="体检报告")
        self.report = tk.Text(f, wrap="word", font=FONT, relief="flat",
                              bg="#fbfbfb", height=16)
        sb = ttk.Scrollbar(f, orient="vertical", command=self.report.yview)
        self.report.configure(yscrollcommand=sb.set)
        self.report.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.report.tag_configure("ok", foreground="#1f7a1f")
        self.report.tag_configure("warn", foreground="#a86400")
        self.report.tag_configure("fail", foreground="#b00020")
        self.report.tag_configure("info", foreground="#333333")
        self.report.tag_configure("head", foreground="#205080",
                                  font=("Microsoft YaHei", 10, "bold"))
        self.report.configure(state="disabled")

    def _tab_logs(self) -> None:
        f = tk.Frame(self.nb)
        self.nb.add(f, text="日志")
        left = tk.Frame(f)
        left.pack(side="left", fill="y", padx=(6, 4), pady=6)
        tk.Label(left, text="日志文件", font=FONT_SMALL).pack(anchor="w")
        self.log_list = tk.Listbox(left, width=22, font=FONT,
                                   exportselection=False)
        self.log_list.pack(fill="both", expand=True)
        self.log_list.bind("<<ListboxSelect>>", lambda _e: self._show_log())
        bar = tk.Frame(left)
        bar.pack(fill="x", pady=(4, 0))
        tk.Button(bar, text="打开目录", width=8,
                  command=lambda: self._open_dir(self.log_dir)).pack(side="left")
        tk.Button(bar, text="清空", width=6,
                  command=self._clear_log).pack(side="left", padx=(4, 0))
        right = tk.Frame(f)
        right.pack(side="left", fill="both", expand=True, padx=(0, 6), pady=6)
        self.log_text = tk.Text(right, wrap="none", font=("Consolas", 9),
                                relief="flat", bg="#fbfbfb")
        sb = ttk.Scrollbar(right, orient="vertical", command=self.log_text.yview)
        self.log_text.configure(yscrollcommand=sb.set)
        self.log_text.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

    def _tab_diag(self) -> None:
        f = tk.Frame(self.nb)
        self.nb.add(f, text="诊断")
        bar = tk.Frame(f)
        bar.pack(fill="x", padx=8, pady=8)
        tk.Button(bar, text="导出诊断报告", width=13,
                  command=self._export_diag).pack(side="left")
        tk.Button(bar, text="打开诊断目录", width=12,
                  command=lambda: self._open_dir(self.cfg_dir / "diagnostics")
                  ).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="刷新列表", width=9,
                  command=self._reload_diag).pack(side="left", padx=(6, 0))
        self.diag_list = tk.Listbox(f, font=FONT)
        self.diag_list.pack(fill="both", expand=True, padx=8, pady=(0, 8))
        self.diag_list.bind("<Double-Button-1>", lambda _e: self._open_diag())
        tk.Label(f, text="双击报告用记事本打开；出问题把它发给作者即可。",
                 fg="#666666", font=FONT_SMALL).pack(anchor="w", padx=8,
                                                    pady=(0, 6))

    def _tab_backup(self) -> None:
        f = tk.Frame(self.nb)
        self.nb.add(f, text="备份")
        bar = tk.Frame(f)
        bar.pack(fill="x", padx=8, pady=8)
        tk.Button(bar, text="立即备份", width=10,
                  command=self._do_backup).pack(side="left")
        tk.Button(bar, text="恢复所选", width=10,
                  command=self._restore_backup).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="打开备份目录", width=12,
                  command=lambda: self._open_dir(self.cfg_dir / "backup")
                  ).pack(side="left", padx=(6, 0))
        tk.Button(bar, text="刷新列表", width=9,
                  command=self._reload_backups).pack(side="left", padx=(6, 0))
        cols = ("file", "time", "size")
        self.bk_tree = ttk.Treeview(f, columns=cols, show="headings",
                                    selectmode="browse")
        for col, text, width, anchor in (("file", "备份文件", 320, "w"),
                                         ("time", "修改时间", 160, "center"),
                                         ("size", "大小", 90, "center")):
            self.bk_tree.heading(col, text=text, anchor=anchor)
            self.bk_tree.column(col, width=width, anchor=anchor,
                                stretch=(col == "file"))
        self.bk_tree.pack(fill="both", expand=True, padx=8, pady=(0, 4))
        tk.Label(f, text="恢复会覆盖当前 config/launcher.json，恢复后请重启 MStart。",
                 fg="#666666", font=FONT_SMALL).pack(anchor="w", padx=8,
                                                    pady=(0, 6))

    def _tab_update(self) -> None:
        f = tk.Frame(self.nb)
        self.nb.add(f, text="更新")
        box = tk.Frame(f)
        box.pack(fill="x", padx=12, pady=12)
        try:
            exe = Path(sys.executable)
            mtime = time.strftime("%Y-%m-%d %H:%M:%S",
                                  time.localtime(exe.stat().st_mtime))
            size = _fmt_size(exe.stat().st_size)
        except Exception:
            mtime, size = "?", "?"
        cfg_ver = (self.app.cfg or {}).get("version", "?") if self.app else "?"
        try:
            import menu_features
            app_ver = menu_features.APP_VERSION
        except Exception:
            app_ver = "?"
        lines = [
            ("程序路径", str(Path(sys.executable))),
            ("运行方式", "打包 exe" if getattr(sys, "frozen", False) else "源码"),
            ("程序版本", f"v{app_ver}（配置版本 {cfg_ver}）"),
            ("程序大小", size),
            ("程序修改时间", mtime),
            ("项目地址", "https://github.com/1i6l29873/MStart"),
        ]
        for k, v in lines:
            row = tk.Frame(box)
            row.pack(fill="x", pady=2)
            tk.Label(row, text=k + "：", width=12, anchor="e",
                     font=FONT).pack(side="left")
            tk.Label(row, text=v, anchor="w", font=FONT).pack(side="left")
        self.var_auto_update = tk.BooleanVar(
            value=bool((self.app.cfg.get("options") or {}).get("auto_check_update"))
            if self.app else False)
        tk.Checkbutton(box, text="启动时自动检查更新", font=FONT,
                       variable=self.var_auto_update,
                       command=self._save_auto_update).pack(anchor="w", pady=(8, 0))
        bar = tk.Frame(f)
        bar.pack(fill="x", padx=12, pady=(0, 8))
        tk.Button(bar, text="检查更新", width=10,
                  command=self._check_update).pack(side="left")
        tk.Label(bar, text="升级地址：github.com/1i6l29873/MStart/releases；下载后覆盖 exe 即可。",
                 fg="#666666", font=FONT_SMALL).pack(side="left", padx=10)

    # ---------- 体检 ----------
    def _write_report(self, blocks: list[tuple[str, str, str]]) -> None:
        self.report.configure(state="normal")
        self.report.delete("1.0", "end")
        for level, name, detail in blocks:
            tag = {"ok": "ok", "warn": "warn", "fail": "fail"}.get(level, "info")
            mark = {"ok": "[正常]", "warn": "[注意]", "fail": "[异常]"}.get(level, "[信息]")
            self.report.insert("end", f"{mark} {name}\n", tag)
            if detail:
                self.report.insert("end", f"       {detail}\n", "info")
        self.report.configure(state="disabled")

    def run_check(self) -> None:
        blocks: list[tuple[str, str, str]] = []
        fails = warns = 0
        try:
            cdir = self.cfg_dir
            cfg_file = cdir / "launcher.json"
            # 1) 配置文件
            if not cfg_file.is_file():
                blocks.append(("fail", "配置文件", f"不存在：{cfg_file}"))
                fails += 1
            else:
                try:
                    data = json.loads(cfg_file.read_text(encoding="utf-8"))
                    pages = data.get("pages") or []
                    n = sum(len(c.get("entries") or []) for p in pages
                            for c in (p.get("cats") or []))
                    blocks.append(("ok", "配置文件",
                                   f"{cfg_file}（{_fmt_size(cfg_file.stat().st_size)}，"
                                   f"{len(pages)} 个分页 / {n} 个条目）"))
                except Exception as e:
                    blocks.append(("fail", "配置文件", f"解析失败：{e}"))
                    fails += 1
            # 2) 配置目录可写
            try:
                probe = cdir / ".health_probe"
                cdir.mkdir(parents=True, exist_ok=True)
                probe.write_text("ok", encoding="utf-8")
                probe.unlink()
                blocks.append(("ok", "配置目录权限", "可读写"))
            except Exception as e:
                blocks.append(("fail", "配置目录权限", f"不可写：{e}"))
                fails += 1
            # 3) 备份
            baks = sorted(cdir.glob("launcher.json.bak*"))
            daily = sorted((cdir / "backup").glob("launcher-*.json"))
            if baks or daily:
                newest = max(baks + daily, key=lambda p: p.stat().st_mtime)
                newest_t = time.strftime("%Y-%m-%d %H:%M",
                                         time.localtime(newest.stat().st_mtime))
                blocks.append(("ok", "配置备份",
                               f"自动备份 {len(baks)} 份，每日快照 {len(daily)} 份，"
                               f"最近 {newest_t}"))
            else:
                blocks.append(("warn", "配置备份", "没有找到任何备份"))
                warns += 1
            # 4) 日志
            log_dir = self.log_dir
            total = bad = 0
            for name in self.LOG_NAMES:
                p = log_dir / name
                if p.is_file():
                    total += p.stat().st_size
                    bad += _count_log_errors(p)
            if bad:
                blocks.append(("warn", "日志",
                               f"共 {_fmt_size(total)}，最近日志里有 {bad} 行错误/已忽略记录"
                               "（详见「日志」页）"))
                warns += 1
            else:
                blocks.append(("ok", "日志", f"共 {_fmt_size(total)}，没有明显错误记录"))
            # 5) 搜索索引
            idx = getattr(self.app, "search_index", None) if self.app else None
            if idx is None:
                blocks.append(("info", "搜索索引", "主程序未提供索引对象"))
            else:
                n = len(getattr(idx, "paths", []) or [])
                cache = getattr(idx, "cache_file", None)
                aging = ""
                if cache is not None and Path(cache).is_file():
                    try:
                        aging = "，缓存 " + time.strftime(
                            "%Y-%m-%d %H:%M",
                            time.localtime(Path(cache).stat().st_mtime))
                    except Exception:
                        aging = ""
                if n == 0:
                    blocks.append(("warn", "搜索索引",
                                   "还没有索引（首次搜索时才建），可点「一键修复」重建"))
                    warns += 1
                else:
                    stale = False
                    try:
                        stale = bool(idx.is_stale())
                    except Exception:
                        stale = False
                    blocks.append(("warn" if stale else "ok", "搜索索引",
                                   f"{n:,} 个文件{aging}" + ("，已过期" if stale else "")))
                    if stale:
                        warns += 1
            # 6) 图标缓存
            icons = cdir / "icons"
            if icons.is_dir():
                size, count = _dir_size(icons)
                level = "warn" if size > 200 * 1024 * 1024 else "ok"
                blocks.append((level, "图标缓存",
                               f"{_fmt_size(size)} / {count} 个文件"))
                if level == "warn":
                    warns += 1
            else:
                blocks.append(("ok", "图标缓存", "尚未生成（首次启动程序后自动创建）"))
            # 7) 磁盘空间
            try:
                drive = os.path.splitdrive(str(cdir))[0] + "\\"
                usage = shutil.disk_usage(drive)
                free = usage.free
                level = "fail" if free < 1024 ** 3 else (
                    "warn" if free < 5 * 1024 ** 3 else "ok")
                blocks.append((level, "磁盘空间",
                               f"{drive} 剩余 {_fmt_size(free)} / 共 "
                               f"{_fmt_size(usage.total)}"))
                if level == "fail":
                    fails += 1
                elif level == "warn":
                    warns += 1
            except Exception as e:
                blocks.append(("info", "磁盘空间", f"读取失败：{e}"))
            # 8) 开机自启一致性
            if self.app:
                on = bool((self.app.cfg.get("options") or {}).get("autostart"))
                try:
                    import winreg
                    with winreg.OpenKey(
                            winreg.HKEY_CURRENT_USER,
                            r"Software\Microsoft\Windows\CurrentVersion\Run") as k:
                        try:
                            val = str(winreg.QueryValueEx(k, "MStart")[0])
                        except OSError:
                            val = ""
                except Exception:
                    val = ""
                if on and not val:
                    blocks.append(("warn", "开机自启", "设置里开着，但注册表没有自启项"))
                    warns += 1
                elif not on and val:
                    blocks.append(("warn", "开机自启", "注册表有自启项，但设置里是关闭的"))
                    warns += 1
                else:
                    blocks.append(("ok", "开机自启", "开启" if on else "关闭"))
            # 9) 插件目录
            plugins = Path(app_paths.app_dir()) / "Plugins"
            if plugins.is_dir():
                cnt = len([p for p in plugins.iterdir() if p.is_dir()])
                blocks.append(("ok", "插件目录", f"{plugins}（{cnt} 个插件）"))
            else:
                blocks.append(("info", "插件目录", "没有 Plugins 目录，插件菜单只列内置小程序"))
        except Exception as e:
            blocks.append(("fail", "体检过程", f"{e}\n{traceback.format_exc(limit=2)}"))
            fails += 1
        self._write_report(blocks)
        self.summary.set(
            "体检完成：%d 项正常，%d 项注意，%d 项异常。" %
            (len([b for b in blocks if b[0] == "ok"]), warns, fails))
        self._reload_logs()
        self._reload_diag()
        self._reload_backups()

    # ---------- 修复 ----------
    def run_fix(self) -> None:
        if not messagebox.askyesno(
                "一键修复",
                "将执行：\n"
                "1. 重建文件搜索索引\n"
                "2. 清理图标缓存（下次启动自动重建）\n"
                "3. 重新写入配置文件\n"
                "4. 清理过多的崩溃快照与诊断报告\n\n"
                "不会删除你的快捷方式。确定继续？", parent=self):
            return
        done: list[str] = []
        failed: list[str] = []
        app = self.app
        # 1) 索引
        try:
            app._ensure_index()
            app._rebuild_index()
            done.append("已重建文件搜索索引")
        except Exception as e:
            failed.append(f"重建索引失败：{e}")
        # 2) 图标缓存
        try:
            icons = self.cfg_dir / "icons"
            n = 0
            if icons.is_dir():
                for p in icons.iterdir():
                    try:
                        if p.is_file():
                            p.unlink()
                            n += 1
                    except OSError:
                        pass
            done.append(f"已清理图标缓存 {n} 个文件")
        except Exception as e:
            failed.append(f"清理图标缓存失败：{e}")
        # 3) 重写配置
        try:
            if hasattr(app, "save"):
                app.save()
                done.append("已重新写入配置文件")
        except Exception as e:
            failed.append(f"写入配置失败：{e}")
        # 4) 清理旧快照 / 诊断
        try:
            snaps = sorted((self.cfg_dir / "crash_snapshots").glob("*.json"),
                           key=lambda p: p.stat().st_mtime)
            removed = 0
            for p in snaps[:-5]:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
            diags = sorted((self.cfg_dir / "diagnostics").glob("diag_*.txt"),
                           key=lambda p: p.stat().st_mtime)
            for p in diags[:-20]:
                try:
                    p.unlink()
                    removed += 1
                except OSError:
                    pass
            done.append(f"已清理旧快照/诊断报告 {removed} 个")
        except Exception as e:
            failed.append(f"清理旧报告失败：{e}")
        msg = "修复完成：\n· " + "\n· ".join(done)
        if failed:
            msg += "\n\n未完成：\n· " + "\n· ".join(failed)
        messagebox.showinfo("一键修复", msg, parent=self)
        self.run_check()

    # ---------- 日志页 ----------
    def _reload_logs(self) -> None:
        self._logs = []
        for name in self.LOG_NAMES:
            p = self.log_dir / name
            if p.is_file():
                self._logs.append(p)
        self.log_list.delete(0, "end")
        for p in self._logs:
            self.log_list.insert("end", f"{p.name}  ({_fmt_size(p.stat().st_size)})")
        if self._logs:
            self.log_list.selection_set(0)
            self._show_log()

    def _show_log(self) -> None:
        sel = self.log_list.curselection()
        if not sel or sel[0] >= len(self._logs):
            return
        p = self._logs[sel[0]]
        text = _tail_text(p)
        lines = text.splitlines()[-400:]
        self.log_text.delete("1.0", "end")
        self.log_text.insert("1.0", "\n".join(lines) or "（空文件）")

    def _clear_log(self) -> None:
        sel = self.log_list.curselection()
        if not sel or sel[0] >= len(self._logs):
            return
        p = self._logs[sel[0]]
        if not messagebox.askyesno("清空日志", f"清空 {p.name}？", parent=self):
            return
        try:
            p.write_text("", encoding="utf-8")
        except Exception as e:
            messagebox.showerror("清空日志", f"失败：{e}", parent=self)
        self._reload_logs()

    # ---------- 诊断页 ----------
    def _reload_diag(self) -> None:
        d = self.cfg_dir / "diagnostics"
        self._diags = sorted(d.glob("diag_*.txt"),
                             key=lambda p: p.stat().st_mtime, reverse=True) \
            if d.is_dir() else []
        self.diag_list.delete(0, "end")
        for p in self._diags:
            try:
                mt = time.strftime("%Y-%m-%d %H:%M",
                                   time.localtime(p.stat().st_mtime))
            except Exception:
                mt = "?"
            self.diag_list.insert("end", f"{p.name}    {mt}")

    def _open_diag(self) -> None:
        sel = self.diag_list.curselection()
        if not sel or sel[0] >= len(self._diags):
            return
        try:
            os.startfile(str(self._diags[sel[0]]))
        except Exception as e:
            messagebox.showerror("诊断", f"打开失败：{e}", parent=self)

    def _export_diag(self) -> None:
        try:
            if self.app is not None and hasattr(self.app, "_export_diag"):
                self.app._export_diag()
            else:
                messagebox.showinfo("诊断", "主程序没有提供诊断导出接口。", parent=self)
        finally:
            self._reload_diag()

    # ---------- 备份页 ----------
    def _reload_backups(self) -> None:
        cdir = self.cfg_dir
        items: list[Path] = []
        items += sorted(cdir.glob("launcher.json.bak*"))
        bdir = cdir / "backup"
        if bdir.is_dir():
            items += sorted(bdir.glob("launcher-*.json"))
        snaps = cdir / "crash_snapshots"
        if snaps.is_dir():
            items += sorted(snaps.glob("*.json"))
        self._backups = items
        self.bk_tree.delete(*self.bk_tree.get_children())
        for i, p in enumerate(items):
            try:
                st = p.stat()
                mt = time.strftime("%Y-%m-%d %H:%M:%S",
                                   time.localtime(st.st_mtime))
                size = _fmt_size(st.st_size)
            except Exception:
                mt, size = "?", "?"
            try:
                label = str(p.relative_to(cdir))
            except Exception:
                label = p.name
            self.bk_tree.insert("", "end", iid=str(i),
                                values=(label, mt, size))

    def _do_backup(self) -> None:
        cfg_file = self.cfg_dir / "launcher.json"
        if not cfg_file.is_file():
            messagebox.showwarning("备份", "还没有配置文件，无法备份。", parent=self)
            return
        bdir = self.cfg_dir / "backup"
        try:
            bdir.mkdir(parents=True, exist_ok=True)
            dst = bdir / f"launcher-manual-{time.strftime('%Y%m%d_%H%M%S')}.json"
            shutil.copy2(cfg_file, dst)
            messagebox.showinfo("备份", f"已备份到：\n{dst}", parent=self)
        except Exception as e:
            messagebox.showerror("备份", f"备份失败：{e}", parent=self)
        self._reload_backups()

    def _restore_backup(self) -> None:
        sel = self.bk_tree.selection()
        if not sel or int(sel[0]) >= len(self._backups):
            messagebox.showinfo("恢复备份", "请先在列表里选一个备份文件。",
                                parent=self)
            return
        src = self._backups[int(sel[0])]
        cfg_file = self.cfg_dir / "launcher.json"
        if not messagebox.askyesno(
                "恢复备份",
                f"用下面的备份覆盖当前配置？\n\n{src}\n\n"
                "恢复后请重启 MStart 生效。", parent=self, default=messagebox.NO):
            return
        try:
            if cfg_file.is_file():
                shutil.copy2(cfg_file, cfg_file.with_name(
                    "launcher.json.before_restore"))
            shutil.copy2(src, cfg_file)
            messagebox.showinfo("恢复备份",
                                "已恢复。请退出并重新打开 MStart 让配置生效。",
                                parent=self)
        except Exception as e:
            messagebox.showerror("恢复备份", f"恢复失败：{e}", parent=self)

    # ---------- 更新页 ----------
    def _save_auto_update(self) -> None:
        try:
            self.app.cfg.setdefault("options", {})["auto_check_update"] = \
                bool(self.var_auto_update.get())
            if hasattr(self.app, "save"):
                self.app.save()
        except Exception as exc:
            _swallow("sys_tools.HealthCenter._save_auto_update", exc)

    def _check_update(self) -> None:
        try:
            import menu_features
            menu_features.open_help(menu_features.UPDATE_URL)
        except Exception as e:
            messagebox.showerror("检查更新", f"打开升级地址失败：{e}", parent=self)

    # ---------- 通用 ----------
    def _open_dir(self, path) -> None:
        try:
            p = Path(path)
            p.mkdir(parents=True, exist_ok=True)
            os.startfile(str(p))
        except Exception as e:
            messagebox.showerror("健康中心", f"打不开目录：\n{e}", parent=self)


def open_health_center(master, app) -> None:
    HealthCenterDialog(master, app)
