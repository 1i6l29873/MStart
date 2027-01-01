"""局域网互通 · 打印机小工具界面。

一个窗口四个页签：共享 / 连接 / 修复 / 驱动。
所有判断都来自 printer_reg 的探测结果，界面不含任何型号或 IP 假设。
"""

from __future__ import annotations

import os
import platform
import threading
import time
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import printer_reg as P

FONT = ("Microsoft YaHei UI", 9)
FONT_S = ("Microsoft YaHei UI", 8)
FONT_B = ("Microsoft YaHei UI", 9, "bold")

ROLE_TEXT = {
    "host": "本机带打印机 → 共享端",
    "client": "本机没打印机 → 客户端",
    "both": "本机既有打印机又连着别人的 → 共享端 + 客户端",
    "none": "本机没有打印机 → 先插上打印机或先连接对方的共享",
}


def _arch() -> str:
    m = (platform.machine() or "").upper()
    if "ARM" in m:
        return "ARM64"
    if m in ("AMD64", "X86_64", "X64"):
        return "x64"
    if m in ("X86", "I386", "I686"):
        return "x86"
    return m or "未知"


class PrinterDialog(tk.Toplevel):
    def __init__(self, app):
        super().__init__(app.root)
        self.app = app
        self.title("打印机 - 局域网互通")
        self.transient(app.root)
        self.resizable(True, True)
        self.geometry("960x640")
        self.minsize(840, 540)
        self.data: dict = {}
        self._pending = None
        self._remote_rows: list[dict] = []
        self._build()
        self.refresh()

    # ------------------------------------------------------------ 骨架
    def _build(self):
        head = tk.Frame(self)
        head.pack(fill="x", padx=10, pady=(10, 2))
        tk.Label(head, text="打印机", anchor="w",
                 font=("Microsoft YaHei UI", 12, "bold"), fg="#004080").pack(side="left")
        self.lbl_env = tk.Label(head, text="正在探测…", anchor="e", font=FONT_S, fg="#606060")
        self.lbl_env.pack(side="right")

        self.status = tk.Label(self, text="", anchor="w", font=FONT_S, fg="#404040",
                               bd=1, relief="sunken")
        self.status.pack(fill="x", side="bottom")

        self.nb = ttk.Notebook(self)
        self.nb.pack(fill="both", expand=True, padx=8, pady=(4, 6))
        self.tab_share = tk.Frame(self.nb)
        self.tab_conn = tk.Frame(self.nb)
        self.tab_fix = tk.Frame(self.nb)
        self.tab_drv = tk.Frame(self.nb)
        self.nb.add(self.tab_share, text=" 共享 ")
        self.nb.add(self.tab_conn, text=" 连接 ")
        self.nb.add(self.tab_fix, text=" 修复 ")
        self.nb.add(self.tab_drv, text=" 驱动 ")
        self._build_share()
        self._build_conn()
        self._build_fix()
        self._build_drv()

    def _say(self, text: str):
        self.status.configure(text=text)

    # ------------------------------------------------------------ 共享页
    def _build_share(self):
        f = self.tab_share
        self.lbl_role = tk.Label(f, anchor="w", justify="left", font=FONT, fg="#004080",
                                 text="正在判断角色…")
        self.lbl_role.pack(fill="x", padx=8, pady=(8, 2))
        tk.Label(f, anchor="w", justify="left", font=FONT_S, fg="#505050",
                 text=("一键共享会给这台打印机开共享、设一个纯英文短名，"
                       "并给 Everyone 只加「打印」权限（不给管理权）。\n"
                       "共享完把下面的连接地址发给对方，对方在「连接」页粘贴即可。"
                       "（PDF/传真/XPS 这类虚拟打印机已自动隐藏）")
                 ).pack(fill="x", padx=8, pady=(0, 4))

        box = tk.Frame(f, bd=1, relief="groove")
        box.pack(fill="both", expand=True, padx=8)
        cols = (("name", "打印机", 210), ("port", "端口", 110), ("kind", "类型", 70),
                ("driver", "驱动", 210), ("share", "共享名", 110),
                ("perm", "Everyone 打印", 100))
        self.tv_share = ttk.Treeview(box, columns=[c[0] for c in cols],
                                     show="headings", selectmode="browse")
        for cid, text, width in cols:
            self.tv_share.heading(cid, text=text)
            self.tv_share.column(cid, width=width, anchor="w")
        sb = tk.Scrollbar(box, orient="vertical", command=self.tv_share.yview)
        self.tv_share.configure(yscrollcommand=sb.set)
        self.tv_share.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv_share.bind("<<TreeviewSelect>>", lambda _e: self._show_share_hint())

        bar = tk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        for text, cmd in (("一键共享选中…", self.do_share),
                          ("取消共享", self.do_unshare),
                          ("补 Everyone 打印权限", self.do_grant),
                          ("复制连接地址", self.copy_unc),
                          ("发到飞秋会话", self.send_unc),
                          ("打印测试页", self.do_test_page),
                          ("撤销上次修改", self.do_restore),
                          ("刷新", lambda: self.refresh(force=True))):
            tk.Button(bar, text=text, font=FONT, command=cmd).pack(side="left", padx=3)

        self.lbl_hint = tk.Label(f, anchor="w", justify="left", font=FONT_S, fg="#a04000",
                                 text="")
        self.lbl_hint.pack(fill="x", padx=8, pady=(0, 6))

    def _sel_share(self) -> dict | None:
        sel = self.tv_share.selection()
        if not sel:
            return None
        name = self.tv_share.item(sel[0], "values")[0]
        return next((p for p in self.data.get("printers", []) if p["name"] == name), None)

    def _show_share_hint(self):
        p = self._sel_share()
        if not p:
            self.lbl_hint.configure(text="")
            return
        if p["network"]:
            self.lbl_hint.configure(
                text="这是别人机器上的共享，属于「连接」不是「共享」，去「连接」页处理。")
        elif p["virtual"]:
            self.lbl_hint.configure(
                text="虚拟打印机（PDF/传真类）共享给别人没有意义，看起来像打印机但不出纸。")
        elif p["shared"]:
            self.lbl_hint.configure(
                text="已共享：%s    对方连接地址：\\\\%s\\%s"
                     % (p["share_name"] or "(无共享名)", P.main_ip(),
                        p["share_name"] or ""))
        else:
            self.lbl_hint.configure(text="未共享。点「一键共享选中…」即可。")

    def do_share(self):
        p = self._sel_share()
        if not p:
            messagebox.showinfo("打印机", "先在列表里选一台打印机。", parent=self)
            return
        if p["virtual"]:
            messagebox.showwarning("打印机", "虚拟打印机不用共享，选了也不会真的出纸。",
                                   parent=self)
            return
        if p["network"]:
            messagebox.showinfo("打印机", "这是已连接的别人的打印机，不能再共享一层。",
                                parent=self)
            return
        taken = [x["share_name"] for x in self.data.get("local", []) if x["share_name"]]
        want = P.share_name_for(p["name"], taken)
        win = _ShareNameDialog(self, p["name"], want)
        self.wait_window(win)
        if not win.result:
            return
        self._say("正在共享（可能会弹管理员授权）…")
        self.update_idletasks()
        ok, msg = P.act_share(p["name"], win.result)
        self._say(("共享成功 · %s" if ok else "共享失败 · %s") % msg)
        if not ok:
            messagebox.showerror("打印机", "共享失败：\n%s" % msg, parent=self)
        self.refresh(force=True, sync=True)

    def do_unshare(self):
        p = self._sel_share()
        if not p or not p["shared"]:
            messagebox.showinfo("打印机", "先选一台已共享的打印机。", parent=self)
            return
        if not messagebox.askyesno("打印机", "取消「%s」的共享？" % p["name"], parent=self):
            return
        ok, msg = P.act_unshare(p["name"])
        self._say(("已取消共享" if ok else "取消失败 · %s") % ("" if ok else msg))
        self.refresh(force=True, sync=True)

    def do_grant(self):
        p = self._sel_share()
        if not p:
            messagebox.showinfo("打印机", "先选一台打印机。", parent=self)
            return
        self._say("正在补权限…")
        self.update_idletasks()
        ok, msg = P.act_grant_print(p["name"])
        self._say(msg)
        if not ok:
            messagebox.showerror("打印机", msg, parent=self)
        self.refresh(force=True, sync=True)

    def _unc(self) -> str:
        p = self._sel_share()
        if not p or not p["shared"]:
            return ""
        return "\\\\%s\\%s" % (P.main_ip(), p["share_name"] or p["name"])

    def copy_unc(self):
        unc = self._unc()
        if not unc:
            messagebox.showinfo("打印机", "先选一台已共享的打印机。", parent=self)
            return
        self.clipboard_clear()
        self.clipboard_append(unc)
        self._say("已复制：%s" % unc)

    def send_unc(self):
        unc = self._unc()
        if not unc:
            messagebox.showinfo("打印机", "先选一台已共享的打印机。", parent=self)
            return
        try:
            self.app.deiconify()
            self.app.input.insert("end", "打印机共享地址：%s（资源管理器地址栏粘贴即可连接）" % unc)
            self.app.input.focus_set()
            self._say("已填到飞秋输入框，选个好友发出去即可")
        except Exception:                                # noqa: BLE001
            self.clipboard_clear()
            self.clipboard_append(unc)
            self._say("已复制到剪贴板：%s" % unc)

    def do_test_page(self):
        p = self._sel_share()
        if not p:
            messagebox.showinfo("打印机", "先选一台打印机。", parent=self)
            return
        self._say("正在发送测试页…")
        self.update_idletasks()
        ok, msg = P.act_test_page(p["name"])
        self._say(msg if ok else "测试页失败：%s" % msg)

    def do_restore(self):
        p = self._sel_share()
        if not p:
            messagebox.showinfo("打印机", "先选一台打印机。", parent=self)
            return
        if not messagebox.askyesno("打印机",
                                   "把「%s」的共享状态和权限恢复成上一次修改前的样子？"
                                   % p["name"], parent=self):
            return
        ok, msg = P.act_restore_printer(p["name"])
        self._say(msg)
        if not ok:
            messagebox.showwarning("打印机", msg, parent=self)
        self.refresh(force=True, sync=True)

    # ------------------------------------------------------------ 连接页
    def _build_conn(self):
        f = self.tab_conn
        tk.Label(f, anchor="w", justify="left", font=FONT_S, fg="#505050",
                 text=("不依赖「网上邻居」：填对方的 IP 或完整地址都行，"
                       "公用网络下网络发现是关的，但直连照样通。")
                 ).pack(fill="x", padx=8, pady=(8, 4))

        top = tk.Frame(f)
        top.pack(fill="x", padx=8)
        tk.Label(top, text="对方 IP / 地址：", font=FONT).pack(side="left")
        self.var_host = tk.StringVar()
        tk.Entry(top, textvariable=self.var_host, font=FONT, width=32).pack(side="left")
        self.cmb_friend = ttk.Combobox(top, font=FONT, width=22, state="readonly")
        self.cmb_friend.pack(side="left", padx=(6, 0))
        self.cmb_friend.bind("<<ComboboxSelected>>", self._pick_friend)
        for text, cmd in (("列出他的打印机", self.list_remote), ("连接选中", self.connect_remote)):
            tk.Button(top, text=text, font=FONT, command=cmd).pack(side="left", padx=4)

        box1 = tk.Frame(f, bd=1, relief="groove")
        box1.pack(fill="both", expand=True, padx=8, pady=(6, 2))
        cols = (("name", "打印机", 260), ("share", "共享名", 150), ("driver", "对方驱动", 260))
        self.tv_remote = ttk.Treeview(box1, columns=[c[0] for c in cols], show="headings",
                                      selectmode="browse", height=5)
        for cid, text, width in cols:
            self.tv_remote.heading(cid, text=text)
            self.tv_remote.column(cid, width=width, anchor="w")
        self.tv_remote.pack(fill="both", expand=True)
        self.tv_remote.bind("<Double-1>", lambda _e: self.connect_remote())

        tk.Label(f, text="本机已有的共享连接（打不通的会标出来）", anchor="w",
                 font=FONT_B, fg="#004080").pack(fill="x", padx=8, pady=(6, 0))
        box2 = tk.Frame(f, bd=1, relief="groove")
        box2.pack(fill="both", expand=True, padx=8, pady=(2, 2))
        cols2 = (("name", "连接名", 300), ("unc", "地址", 300), ("state", "状态", 90))
        self.tv_conn = ttk.Treeview(box2, columns=[c[0] for c in cols2], show="headings",
                                    selectmode="browse", height=4)
        for cid, text, width in cols2:
            self.tv_conn.heading(cid, text=text)
            self.tv_conn.column(cid, width=width, anchor="w")
        self.tv_conn.pack(fill="both", expand=True)

        bar = tk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        for text, cmd in (("检查连接状态", self.probe_conns), ("删除选中连接", self.del_conn),
                          ("重建选中连接", self.remake_conn),
                          ("打开系统打印机界面", self.open_sys_ui)):
            tk.Button(bar, text=text, font=FONT, command=cmd).pack(side="left", padx=3)

    def _refresh_friends(self):
        items = []
        try:
            for ip, info in (self.app.contacts or {}).items():
                name = (info or {}).get("name") or ip
                items.append("%s (%s)" % (name, ip))
        except Exception:                                # noqa: BLE001
            pass
        self.cmb_friend.configure(values=items)
        if items and not self.cmb_friend.get():
            self.cmb_friend.set(items[0])
            self._pick_friend()

    def _pick_friend(self, _evt=None):
        text = self.cmb_friend.get() or ""
        if "(" in text and text.endswith(")"):
            self.var_host.set(text.rsplit("(", 1)[1][:-1].strip())

    def _host_input(self) -> str:
        return (self.var_host.get() or "").strip().lstrip("\\").split("\\")[0]

    def _bg(self, label: str, fn, done):
        """网络/系统类动作丢到后台线程，主线程轮询，窗口不假死。"""
        self._say(label)
        self.update_idletasks()
        box: dict = {}

        def work():
            try:
                box["r"] = fn()
            except Exception as exc:                     # noqa: BLE001
                box["r"] = (False, str(exc))

        threading.Thread(target=work, daemon=True, name="printer-action").start()

        def poll():
            if "r" in box:
                done(box["r"])
                return
            try:
                self.after(150, poll)
            except Exception:                            # noqa: BLE001
                pass

        poll()

    def list_remote(self):
        host = self._host_input()
        if not host:
            messagebox.showinfo("打印机", "先填对方 IP，或从右边的飞秋好友里选一个。",
                                parent=self)
            return

        def done(res):
            ok, rows = res
            self._remote_rows = rows
            self.tv_remote.delete(*self.tv_remote.get_children())
            for r in rows:
                self.tv_remote.insert("", "end", values=(r.get("name", ""),
                                                         r.get("share", ""),
                                                         r.get("driver", "")))
            if ok:
                self._say("对方有 %d 台共享打印机 · 选中后点「连接选中」" % len(rows))
            else:
                self._say("取不到列表：可以直接按 \\\\%s\\共享名 连接" % host)

        self._bg("正在问 %s 有哪些共享打印机…" % host,
                 lambda: P.act_list_remote(host), done)

    def connect_remote(self):
        host = self._host_input()
        sel = self.tv_remote.selection()
        if sel:
            vals = self.tv_remote.item(sel[0], "values")
            share = vals[1] or vals[0]
            unc = "\\\\%s\\%s" % (host, share)
        elif host:
            messagebox.showinfo("打印机", "先在列表里选一台打印机；或者把完整地址写成 "
                                          "\\\\IP\\共享名 再点列表按钮。", parent=self)
            return
        else:
            messagebox.showinfo("打印机", "先填对方 IP 并列出他的打印机。", parent=self)
            return

        def done(res):
            ok, msg = res
            self._say(("连接成功 · %s" if ok else "连接失败 · %s") % msg)
            if ok:
                self.refresh(force=True, sync=True)
            else:
                messagebox.showerror("打印机", msg, parent=self)
                self.nb.select(self.tab_fix)

        self._bg("正在连接 %s（最长等 45 秒）…" % unc, lambda: P.act_connect(unc), done)

    def _sel_conn(self) -> dict | None:
        sel = self.tv_conn.selection()
        if not sel:
            return None
        name = self.tv_conn.item(sel[0], "values")[0]
        return next((c for c in self.data.get("connections", []) if c["name"] == name), None)

    def del_conn(self):
        c = self._sel_conn()
        if not c:
            messagebox.showinfo("打印机", "先在下面的列表里选一个连接。", parent=self)
            return
        if not messagebox.askyesno("打印机", "删除连接「%s」？打印机本身不会被卸载。"
                                   % c["name"], parent=self):
            return
        ok, msg = P.act_remove_connection(c["name"])
        self._say(msg)
        self.refresh(force=True, sync=True)

    def remake_conn(self):
        c = self._sel_conn()
        if not c:
            messagebox.showinfo("打印机", "先在下面的列表里选一个连接。", parent=self)
            return
        unc = "\\\\%s\\%s" % (c["host"], c["leaf"])

        def work():
            P.act_remove_connection(c["name"])
            return P.act_connect(unc)

        def done(res):
            ok, msg = res
            self._say(("重建成功 · %s" % unc) if ok else ("重建失败 · %s" % msg))
            if ok:
                self.refresh(force=True, sync=True)
            else:
                messagebox.showerror("打印机", msg, parent=self)

        self._bg("正在重建 %s（最长等 45 秒）…" % unc, work, done)

    def probe_conns(self):
        conns = list(self.data.get("connections", []))
        if not conns:
            self._say("本机还没有任何共享连接。")
            return
        self._say("正在探测 %d 个连接的主机…" % len(conns))
        self.update_idletasks()

        def work():
            seen: dict[str, bool] = {}
            for c in conns:
                h = c.get("host") or ""
                if h not in seen:
                    seen[h] = P.host_reachable(h)
                c["host_ok"] = seen[h]
            self.after(0, lambda: (self._render_conns(), self._say("探测完成")))

        threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ 修复页
    def _build_fix(self):
        f = self.tab_fix
        top = tk.Frame(f)
        top.pack(fill="x", padx=8, pady=(8, 4))
        tk.Label(top, text="症状 / 错误码：", font=FONT).pack(side="left")
        self.symptoms = {s[1]: s[0] for s in P.SYMPTOMS}
        self.cmb_sym = ttk.Combobox(top, font=FONT, width=44, state="readonly",
                                    values=[s[1] for s in P.SYMPTOMS])
        self.cmb_sym.current(0)
        self.cmb_sym.pack(side="left")
        for text, cmd in (("诊断", self.do_diagnose), ("一键修复", self.do_repair),
                          ("复制报告", self.copy_report), ("清空", self.clear_log)):
            tk.Button(top, text=text, font=FONT, command=cmd).pack(side="left", padx=4)

        tk.Label(f, anchor="w", font=FONT_S, fg="#505050", justify="left",
                 text=("「一键修复」只做这一步能判断出来的事：服务没起来就起、防火墙没放行就放行、"
                       "RPC 隐私认证不一致就关、队列卡住才清队列；每步都会告诉你改了没有。\n"
                       "不知道该选哪个就留「自动判断」。")
                 ).pack(fill="x", padx=8, pady=(0, 4))

        box = tk.Frame(f, bd=1, relief="groove")
        box.pack(fill="both", expand=True, padx=8)
        self.txt = tk.Text(box, font=FONT, wrap="word", bg="#fbfcfe", padx=8, pady=6,
                           state="disabled")
        sb = tk.Scrollbar(box, orient="vertical", command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.txt.tag_configure("bad", foreground="#b00000")
        self.txt.tag_configure("warn", foreground="#a05000")
        self.txt.tag_configure("info", foreground="#305070")
        self.txt.tag_configure("ok", foreground="#006000")
        self.txt.tag_configure("head", foreground="#004080",
                               font=("Microsoft YaHei UI", 9, "bold"))
        self._log_lines: list[str] = []

    def _write(self, text: str, tag: str | None = None):
        self.txt.configure(state="normal")
        self.txt.insert("end", text + "\n", tag or ())
        self.txt.see("end")
        self.txt.configure(state="disabled")
        self._log_lines.append(text)

    def clear_log(self):
        self.txt.configure(state="normal")
        self.txt.delete("1.0", "end")
        self.txt.configure(state="disabled")
        self._log_lines = []

    def _symptom_key(self) -> str:
        return self.symptoms.get(self.cmb_sym.get() or "", "auto")

    def do_diagnose(self):
        key = self._symptom_key()
        data = self.data or P.snapshot(force=True)
        self.clear_log()
        self._write("诊断：%s" % (self.cmb_sym.get() or "自动判断"), "head")
        for item in P.diagnose(key, data):
            prefix = {"bad": "✗ ", "warn": "! ", "info": "· ", "ok": "✓ "}.get(item["level"], "")
            self._write(prefix + item["text"], item["level"])
        self._write("")
        self._write("机器事实：角色 %s · 服务 %s · 防火墙 %s 条放行 · RPC %s · 队列残留 %d"
                    % (ROLE_TEXT.get(data.get("role", ""), "?"),
                       data.get("spooler", {}).get("state", "?"),
                       data.get("fw", {}).get("on", 0),
                       data.get("rpc", {}).get("text", "?"),
                       data.get("spool_files", 0)), "info")

    def do_repair(self):
        key = self._symptom_key()
        self.clear_log()
        self._write("开始修复：%s" % (self.cmb_sym.get() or "自动判断"), "head")
        self._say("正在修复…")
        self.update_idletasks()

        def log(title: str, ok: bool, msg: str):
            self.after(0, lambda: self._write(("✓ %s：%s" if ok else "✗ %s：%s")
                                              % (title, msg), "ok" if ok else "bad"))

        try:
            results = P.repair(key, log=log)
        except Exception as exc:                         # noqa: BLE001
            self._write("修复过程中出错：%s" % exc, "bad")
            results = []
        bad = [r for r in results if not r[1]]
        self._write("")
        self._write("完成：%d 步，%d 步失败" % (len(results), len(bad)),
                    "bad" if bad else "ok")
        self._say("修复完成" + ("（有失败项，看日志）" if bad else "，全部通过"))
        self.refresh(force=True, sync=True)

    def copy_report(self):
        text = "\n".join(self._log_lines) if self._log_lines else P.report_text()
        self.clipboard_clear()
        self.clipboard_append(text)
        self._say("报告已复制到剪贴板（可以直接发到飞秋里）")

    # ------------------------------------------------------------ 驱动页
    def _build_drv(self):
        f = self.tab_drv
        self.lbl_drv = tk.Label(f, anchor="w", justify="left", font=FONT_S, fg="#505050",
                               wraplength=910, text="正在统计驱动…")
        self.lbl_drv.pack(fill="x", padx=8, pady=(8, 2))

        self.lbl_miss = tk.Label(f, anchor="w", justify="left", font=FONT_S, fg="#b00000",
                                 wraplength=880,
                                 text="")
        self.lbl_miss.pack(fill="x", padx=8, pady=(0, 2))

        box = tk.Frame(f, bd=1, relief="groove")
        box.pack(fill="both", expand=True, padx=8)
        cols = (("name", "驱动", 300), ("arch", "架构", 70), ("ver", "版本", 60),
                ("vendor", "厂商", 150), ("used", "本机在用", 90))
        self.tv_drv = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings")
        for cid, text, width in cols:
            self.tv_drv.heading(cid, text=text)
            self.tv_drv.column(cid, width=width, anchor="w")
        sb = tk.Scrollbar(box, orient="vertical", command=self.tv_drv.yview)
        self.tv_drv.configure(yscrollcommand=sb.set)
        self.tv_drv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        bar = tk.Frame(f)
        bar.pack(fill="x", padx=8, pady=6)
        for text, cmd in (("导入 INF 驱动…", self.import_inf),
                          ("驱动下载…", self.open_downloads),
                          ("打开驱动文件夹", self.open_driver_folder),
                          ("发给飞秋好友（驱动文件夹）", self.send_driver_folder),
                          ("打开系统打印机界面", self.open_sys_ui),
                          ("刷新", lambda: self.refresh(force=True))):
            tk.Button(bar, text=text, font=FONT, command=cmd).pack(side="left", padx=2)

        tk.Label(f, anchor="w", justify="left", font=FONT_S, fg="#a04000", wraplength=880,
                 text=("新版 Win11 默认不允许客户端从共享打印机自动装驱动（0x00000bc4）：\n"
                       "① 让共享端换厂商「通用驱动」→ 客户端几乎不用装；"
                       "② 客户端先在「驱动」页导入 INF，再连接；"
                       "③ 直接把这台机器的驱动文件夹发给对方导入；"
                       "④ 打印机有网口就按 IP 直连，完全绕开共享。\n"
                       "没有驱动时点「驱动下载…」：按型号一键打开厂商驱动页或微软更新目录"
                       "（那里能直接下 CAB/INF，任何厂商都有）。")
                 ).pack(fill="x", padx=8, pady=(0, 6))

    def import_inf(self):
        path = filedialog.askopenfilename(parent=self, title="选择打印机驱动 INF",
                                          filetypes=[("驱动信息文件", "*.inf")])
        if not path:
            return
        self._say("正在导入驱动（可能要几十秒）…")
        self.update_idletasks()
        ok, msg = P.act_import_driver(path)
        self._say(("驱动导入成功" if ok else "驱动导入失败 · ") + msg[:200])
        if ok:
            self.refresh(force=True, sync=True)

    def open_sys_ui(self):
        """打开系统打印机界面，并把结果（有没有真的打开）回报到状态栏。"""
        self._say("正在打开系统打印机界面…")
        name = ""
        try:
            sel = self.tv_share.selection()
            if sel:
                name = str(self.tv_share.item(sel[0], "values")[0] or "")
        except Exception:                                # noqa: BLE001
            name = ""

        def work():
            ok, msg = P.act_open_printer_ui(name)
            try:
                self.after(0, lambda: self._say(msg))
            except Exception:                            # noqa: BLE001
                pass

        threading.Thread(target=work, daemon=True, name="open-printer-ui").start()

    def open_driver_folder(self):
        """打开本机打印机的驱动文件夹（默认定位到在用驱动那一层）。"""
        path = P.default_driver_folder()
        if not path or not os.path.isdir(path):
            self._say("没找到驱动文件夹：%s" % (path or "（空）"))
            return
        self._say("驱动文件夹：%s" % path)
        if not P.open_path(path):
            self.clipboard_clear()
            self.clipboard_append(path)
            self._say("打不开资源管理器，路径已复制：%s" % path)

    def send_driver_folder(self):
        """发给飞秋好友：默认就落在本机打印机的驱动文件夹上，不用一层层找。"""
        default = self.data.get("driver_default_dir") or P.default_driver_folder()
        path = filedialog.askdirectory(parent=self, title="选择要发送的驱动文件夹",
                                       initialdir=default, mustexist=True)
        if not path:
            return
        try:
            self.app.deiconify()
            self.app.input.insert(
                "end", "打印机驱动文件夹在本机：%s（装不上的那台机器需要它）" % path)
            self.app.input.focus_set()
            self._say("已填到飞秋输入框；驱动文件夹本身请用「文件」按钮发过去（建议先打包成 zip）")
        except Exception:                                # noqa: BLE001
            self.clipboard_clear()
            self.clipboard_append(path)
            self._say("路径已复制：%s" % path)

    def open_downloads(self):
        rows = self.data.get("downloads") or P.driver_downloads()
        if not rows:
            self._say("本机没有实体打印机，先把打印机接上；对方的驱动让对方在自己的机器上点这个按钮")
            return
        _DownloadDialog(self, rows)

    # ------------------------------------------------------------ 数据刷新
    def refresh(self, force: bool = False, sync: bool = False):
        self._say("正在读取打印机状态…")
        self._refresh_friends()
        if sync:
            try:
                data = P.snapshot(force=force, probe_hosts=True)
            except Exception as exc:                     # noqa: BLE001
                data = {"error": str(exc)}
            self._apply(data)
            return
        self._pending = None

        def work():
            try:
                self._pending = P.snapshot(force=force, probe_hosts=True)
            except Exception as exc:                     # noqa: BLE001
                self._pending = {"error": str(exc)}

        threading.Thread(target=work, daemon=True, name="printer-refresh").start()
        self._poll()

    def _poll(self):
        data = self._pending
        if data is not None:
            self._pending = None
            self._apply(data)
            return
        try:
            self.after(50, self._poll)
        except Exception:                                # noqa: BLE001
            pass

    def _apply(self, data: dict):
        self.data = data
        if "error" in data:
            self._say("读取失败：%s" % data["error"])
            return
        self._render_env(data)
        self._render_share(data)
        self._render_conns(data)
        self._render_drv(data)
        ms = data.get("elapsed") or 0
        hidden = len(data.get("virtual") or [])
        self._say("共 %d 台打印机（%d 台实体 / %d 个连接）%s · 读取 %s"
                  % (len(data.get("printers", [])), len(data.get("local", [])),
                     len(data.get("connections", [])),
                     ("· 已隐藏 %d 台虚拟打印机" % hidden) if hidden else "",
                     "缓存" if ms <= 0 else ("%.2fs" % (ms / 1000) if ms >= 1000
                                             else "%.0fms" % ms)))

    def _render_env(self, d: dict):
        role = ROLE_TEXT.get(d.get("role", ""), "未知")
        self.lbl_env.configure(
            text="%s · %s · 本机 %s · %s" % (
                os.environ.get("COMPUTERNAME") or "", role, P.main_ip(),
                "已提权" if d.get("admin") else "普通权限（改系统会弹 UAC）"))
        sp = d.get("spooler", {})
        fw = d.get("fw", {})
        fw_txt = ("已放行 %d 条（%s）" % (fw.get("on"), fw.get("profiles") or "-")
                  if fw.get("ok") else "未知")
        self.lbl_role.configure(
            text="%s　|　后台打印程序：%s　|　防火墙共享规则：%s　|　RPC 隐私认证：%s"
                 % (role, sp.get("state", "?"), fw_txt, d.get("rpc", {}).get("text", "?")))

    def _render_share(self, d: dict):
        rows = d.get("printers", [])
        want = {r["name"]: r for r in rows}
        for iid in list(self.tv_share.get_children()):
            if self.tv_share.item(iid, "values")[0] not in want:
                self.tv_share.delete(iid)
        index = {self.tv_share.item(iid, "values")[0]: iid
                 for iid in self.tv_share.get_children()}
        for pos, r in enumerate(rows):
            kind = "共享连接" if r["network"] else r["port_kind"]
            share = (r["share_name"] or "—") if r["shared"] else "—"
            perm = "可以" if r["everyone_print"] else ("缺权限" if r["shared"] else "—")
            vals = (r["name"], r["port"], kind, r["driver"], share, perm)
            iid = index.get(r["name"])
            if iid is None:
                self.tv_share.insert("", pos, values=vals)
                continue
            if tuple(str(v) for v in self.tv_share.item(iid, "values")) != tuple(vals):
                self.tv_share.item(iid, values=vals)
            self.tv_share.move(iid, "", pos)

    def _render_conns(self, d: dict | None = None):
        d = d or self.data
        rows = d.get("connections", [])
        self.tv_conn.delete(*self.tv_conn.get_children())
        for c in rows:
            state = {True: "在线", False: "打不通", None: "未探测"}.get(c.get("host_ok"), "未探测")
            self.tv_conn.insert("", "end", values=(c["name"],
                                                   "\\\\%s\\%s" % (c["host"], c["leaf"]),
                                                   state))

    def _render_drv(self, d: dict):
        drvs = d.get("drivers", [])
        hidden_drv = d.get("drivers_hidden", [])
        used = {p["driver"] for p in d.get("printers", []) if p["driver"]}
        self.tv_drv.delete(*self.tv_drv.get_children())
        for r in drvs:
            self.tv_drv.insert("", "end", values=(r["name"], r["arch"], r["version"],
                                                  r["manufacturer"],
                                                  "是" if r["name"] in used else ""))
        mine = _arch()
        arcs = sorted({r["arch"] for r in drvs})
        miss = [p for p in d.get("printers", []) if p["driver"] and p["driver"] not in
                {r["name"] for r in drvs}]
        bits = ["本机架构 %s · 已注册驱动 %d 个（%s）" % (mine, len(drvs),
                                                        "/".join(arcs) or "无")]
        if hidden_drv:
            bits.append("已排除 %d 个虚拟打印机驱动：%s"
                        % (len(hidden_drv),
                           "、".join(sorted({r["name"] for r in hidden_drv}))))
        if len(arcs) > 1:
            bits.append("本机同时注册了多种架构驱动，接别人的共享时注意对方架构是否一致")
        lines = [" · ".join(bits)]
        folder = d.get("driver_default_dir") or ""
        if folder:
            lines.append("驱动文件夹：%s（「发给飞秋好友」默认就打开这里）" % folder)
        self.lbl_drv.configure(text="\n".join(lines))

        if not drvs or miss:
            names = "、".join((p["name"] for p in miss[:3])) or "本机还没有任何可用驱动"
            self.lbl_miss.configure(
                text="缺少驱动（%s）：点下面「驱动下载…」，按型号一键打开厂商驱动页"
                     "或微软更新目录；下完用「导入 INF 驱动…」装上，或让对方照同样方式装。"
                     % names)
        else:
            self.lbl_miss.configure(text="")


class _DownloadDialog(tk.Toplevel):
    """驱动下载：按本机打印机给厂商官方页 + 微软更新目录，也支持手填型号搜。"""

    def __init__(self, master, rows: list[dict]):
        super().__init__(master)
        self.title("驱动下载")
        self.transient(master)
        self.geometry("720x420")
        self.rows = rows

        tk.Label(self, anchor="w", justify="left", font=FONT_S, fg="#505050", wraplength=680,
                 text=("「Windows 更新目录」能搜到几乎所有厂商的 INF 驱动，下载后是 CAB："
                       "解压出 INF 再回来点「导入 INF 驱动…」即可。\n"
                       "厂商官方页适合装完整安装包（扫描、双面、传真这些功能才全）。")
                 ).pack(fill="x", padx=10, pady=(8, 4))

        box = tk.Frame(self, bd=1, relief="groove")
        box.pack(fill="both", expand=True, padx=10)
        cols = (("printer", "打印机", 300), ("vendor", "厂商", 200),
                ("driver", "当前驱动", 200))
        self.tv = ttk.Treeview(box, columns=[c[0] for c in cols], show="headings",
                               selectmode="browse")
        for cid, text, width in cols:
            self.tv.heading(cid, text=text)
            self.tv.column(cid, width=width, anchor="w")
        sb = tk.Scrollbar(box, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for r in rows:
            self.tv.insert("", "end", values=(r["printer"], r["vendor"],
                                              r.get("driver") or "（没有）"))
        if rows:
            self.tv.selection_set(self.tv.get_children()[0])
        self.tv.bind("<Double-1>", lambda _e: self.open_catalog())

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=10, pady=6)
        tk.Button(bar, text="厂商驱动页", font=FONT,
                  command=self.open_vendor).pack(side="left", padx=2)
        tk.Button(bar, text="微软更新目录（可直接下载）", font=FONT,
                  command=self.open_catalog).pack(side="left", padx=2)
        tk.Button(bar, text="复制型号", font=FONT,
                  command=self.copy_model).pack(side="left", padx=2)
        tk.Button(bar, text="打开驱动文件夹", font=FONT,
                  command=lambda: P.open_path(P.default_driver_folder())
                  ).pack(side="left", padx=2)

        frm = tk.Frame(self)
        frm.pack(fill="x", padx=10, pady=(0, 8))
        tk.Label(frm, text="没在列表里？手填型号：", font=FONT_S).pack(side="left")
        self.var = tk.StringVar()
        ent = tk.Entry(frm, textvariable=self.var, font=FONT, width=26)
        ent.pack(side="left", padx=4)
        ent.bind("<Return>", lambda _e: self.search_custom())
        tk.Button(frm, text="在更新目录搜索", font=FONT,
                  command=self.search_custom).pack(side="left", padx=2)
        tk.Button(frm, text="关闭", font=FONT, command=self.destroy).pack(side="right")

    def _current(self) -> dict | None:
        sel = self.tv.selection()
        if not sel:
            return None
        idx = self.tv.index(sel[0])
        return self.rows[idx] if 0 <= idx < len(self.rows) else None

    def open_vendor(self):
        row = self._current()
        if not row:
            return
        url = row.get("page") or P.GENERIC_DRIVER_PAGE
        P.open_url(url)

    def open_catalog(self):
        row = self._current()
        if not row:
            return
        P.open_url(row.get("catalog") or P.GENERIC_DRIVER_PAGE)

    def copy_model(self):
        row = self._current()
        if not row:
            return
        self.clipboard_clear()
        self.clipboard_append(row["printer"])

    def search_custom(self):
        model = (self.var.get() or "").strip()
        if not model:
            return
        P.open_url(P.catalog_url(model))


class _ShareNameDialog(tk.Toplevel):
    """共享名确认：默认给一个纯英文短名，允许改，实时校验。"""

    def __init__(self, master, printer: str, suggest: str):
        super().__init__(master)
        self.title("共享名")
        self.transient(master)
        self.resizable(False, False)
        self.result = ""
        frm = tk.Frame(self, padx=12, pady=10)
        frm.pack(fill="both", expand=True)
        tk.Label(frm, text="打印机：%s" % printer, font=FONT, anchor="w").pack(fill="x")
        tk.Label(frm, text="共享名（建议纯英文、不超过 8 位，兼容老系统）：",
                 font=FONT_S, fg="#505050", anchor="w").pack(fill="x", pady=(6, 2))
        self.var = tk.StringVar(value=suggest)
        tk.Entry(frm, textvariable=self.var, font=FONT, width=28).pack(fill="x")
        self.lbl = tk.Label(frm, text="", font=FONT_S, fg="#b00000", anchor="w")
        self.lbl.pack(fill="x", pady=(4, 0))
        bar = tk.Frame(frm)
        bar.pack(fill="x", pady=(8, 0))
        tk.Button(bar, text="确定共享", font=FONT, command=self.ok).pack(side="right")
        tk.Button(bar, text="取消", font=FONT, command=self.destroy).pack(side="right", padx=6)
        self.bind("<Return>", lambda _e: self.ok())
        self.grab_set()

    def ok(self):
        name = (self.var.get() or "").strip()
        if not name:
            self.lbl.configure(text="不能为空")
            return
        if any(ch in name for ch in "\\/:*?\"<>| "):
            self.lbl.configure(text="不能包含空格或 \\ / : * ? \" < > |")
            return
        if len(name) > 15:
            self.lbl.configure(text="超过 15 位，老系统可能认不出")
            return
        self.result = name
        self.destroy()


def open_dialog(app):
    """给 feiq 主窗口调用：同一时间只留一个打印机窗口。"""
    win = getattr(app, "_printer_win", None)
    try:
        if win is not None and win.winfo_exists():
            win.deiconify()
            win.lift()
            win.focus_force()
            win.refresh()
            return win
    except Exception:                                    # noqa: BLE001
        pass
    app._printer_win = PrinterDialog(app)
    return app._printer_win
