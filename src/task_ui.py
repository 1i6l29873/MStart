# -*- coding: utf-8 -*-
"""计划任务管理界面（对标 zTasker）。

* :class:`TaskDialog`     —— 任务列表 + 工具栏
* :class:`TaskEditDialog` —— 三页编辑（任务 / 计划 / 选项），参数区随类型动态重建

本模块只依赖 tkinter 与 :mod:`task_engine`，通过回调与主程序交互，
方便脱离主窗口单独测试。
"""
from __future__ import annotations

import copy
import datetime as dt
import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import task_engine as E
import ui_tokens as T

from errlog import swallow as _swallow

FONT = T.FONT_UI


# ---------------------------------------------------------------- 小工具

def _labeled(parent, text: str, row: int, width: int = 10):
    tk.Label(parent, text=text, font=FONT, anchor="e", width=width).grid(
        row=row, column=0, sticky="e", padx=(8, 4), pady=4)
    f = tk.Frame(parent)
    f.grid(row=row, column=1, sticky="we", padx=(0, 8), pady=4)
    parent.columnconfigure(1, weight=1)
    return f


def _entry(parent, value="", width=28):
    v = tk.StringVar(value=str(value or ""))
    e = tk.Entry(parent, textvariable=v, font=FONT, width=width)
    e.pack(side="left", fill="x", expand=True)
    return v, e


def _browse(parent, var, mode="file", title="选择"):
    def go():
        if mode == "dir":
            p = filedialog.askdirectory(title=title, parent=parent)
        else:
            p = filedialog.askopenfilename(title=title, parent=parent)
        if p:
            var.set(p.replace("/", "\\"))
    tk.Button(parent, text="…", width=3, font=FONT, command=go).pack(side="left", padx=(4, 0))


def _combo(parent, value, choices, width=24, readonly=True):
    """只创建 Combobox，不摆放（由调用方 grid/pack），避免 pack 与 grid 混用报错。"""
    v = tk.StringVar(value=str(value or ""))
    c = ttk.Combobox(parent, textvariable=v, values=choices, width=width, font=FONT,
                     state="readonly" if readonly else "normal")
    return v, c


def _named_combo(parent, value, pairs, width=14):
    """pairs=[(key, 显示名)]：变量里放显示名，返回 name→key 映射给收集时还原。"""
    name2key = {n: k for k, n in pairs}
    key2name = {k: n for k, n in pairs}
    v, c = _combo(parent, key2name.get(value, pairs[0][1]),
                  [n for _k, n in pairs], width=width)
    return v, c, name2key


# ---------------------------------------------------------------- 编辑对话框

class TaskEditDialog(tk.Toplevel):
    """新建 / 修改一个任务。"""

    def __init__(self, master, task: dict | None, apps: list[tuple] | None = None):
        super().__init__(master)
        self.title("编辑任务" if task else "新建任务")
        self.transient(master)
        self.resizable(True, False)
        self.result: dict | None = None
        self.apps = apps or []

        self.task = E.normalize(copy.deepcopy(task) if task else {"name": "新任务"})

        nb = ttk.Notebook(self)
        nb.pack(fill="both", expand=True, padx=8, pady=(8, 4))
        tab_task = tk.Frame(nb)
        tab_trig = tk.Frame(nb)
        tab_opt = tk.Frame(nb)
        nb.add(tab_task, text="  任务  ")
        nb.add(tab_trig, text="  自动触发  ")
        nb.add(tab_opt, text="  选项  ")

        self._build_task_tab(tab_task)
        self._build_trigger_tab(tab_trig)
        self._build_options_tab(tab_opt)

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=8, pady=(0, 8))
        tk.Button(bar, text="确定", width=10, font=FONT, command=self._ok).pack(side="right")
        tk.Button(bar, text="取消", width=10, font=FONT,
                  command=self.destroy).pack(side="right", padx=(0, 6))

        self.update_idletasks()
        self._center(master)
        self.grab_set()

    def _center(self, master):
        try:
            x = master.winfo_rootx() + (master.winfo_width() - self.winfo_width()) // 2
            y = master.winfo_rooty() + (master.winfo_height() - self.winfo_height()) // 3
            self.geometry(f"+{max(0, x)}+{max(0, y)}")
        except Exception as exc:
            _swallow('task_ui._center', exc)

    # ---------- 任务页 ----------

    def _build_task_tab(self, tab):
        f_name = _labeled(tab, "任务名称：", 0)
        self.v_name, _ = _entry(f_name, self.task.get("name", ""), 34)

        self.v_enabled = tk.BooleanVar(value=bool(self.task.get("enabled", True)))
        tk.Checkbutton(tab, text="启用该任务", variable=self.v_enabled, font=FONT).grid(
            row=1, column=1, sticky="w", padx=(0, 8))

        # 动作类型
        labels, self._act_label2key = [], {}
        for group, items in E.ACTION_GROUPS.items():
            for key, name in items:
                lab = f"{group} / {name}"
                labels.append(lab)
                self._act_label2key[lab] = key
        self._act_key2label = {v: k for k, v in self._act_label2key.items()}

        tk.Label(tab, text="任务类型：", font=FONT, anchor="e", width=17).grid(
            row=2, column=0, sticky="e", padx=(8, 4), pady=6)
        cur = self._act_key2label.get(self.task["action"].get("kind", "program"), labels[0])
        self.v_act, _ = _combo(tab, cur, labels, width=34)
        _.grid(row=2, column=1, sticky="w", padx=(0, 8), pady=6)
        _.bind("<<ComboboxSelected>>", lambda _e: self._rebuild_action())

        tk.Label(tab, text="参数：", font=FONT, anchor="ne", width=17).grid(
            row=3, column=0, sticky="ne", padx=(8, 4), pady=(2, 6))
        self.act_area = tk.Frame(tab, bd=1, relief="groove")
        self.act_area.grid(row=3, column=1, sticky="we", padx=(0, 8), pady=(2, 8))
        self._rebuild_action()

    def _act_kind(self) -> str:
        return self._act_label2key.get(self.v_act.get(), "program")

    def _rebuild_action(self):
        for w in self.act_area.winfo_children():
            w.destroy()
        kind = self._act_kind()
        act = self.task["action"]
        act["kind"] = kind
        self.act_vars: dict[str, tk.Variable] = {}
        self.act_extra: dict[str, tk.Variable] = {}
        self._act_maps: dict[str, dict] = {}
        r = 0

        def line(label, key, value, browse=None, width=30):
            nonlocal r
            tk.Label(self.act_area, text=label, font=FONT, anchor="e", width=17).grid(
                row=r, column=0, sticky="e", padx=(6, 4), pady=3)
            f = tk.Frame(self.act_area)
            f.grid(row=r, column=1, sticky="we", padx=(0, 6), pady=3)
            self.act_area.columnconfigure(1, weight=1)
            v, _e = _entry(f, value, width)
            self.act_vars[key] = v
            if browse:
                _browse(f, v, browse[0], browse[1])
            r += 1
            return v

        if kind in ("program", "open"):
            line("程序路径：" if kind == "program" else "文件路径：",
                 "path", act.get("path", ""),
                 ("dir" if kind == "open" else "file", "选择文件"))
            if kind == "program":
                line("参数：", "args", act.get("args", ""))
                line("工作目录：", "cwd", act.get("cwd", ""), ("dir", "选择工作目录"))
                self.act_extra["admin"] = tk.BooleanVar(value=bool(act.get("admin")))
                tk.Checkbutton(self.act_area, text="以管理员身份运行",
                               variable=self.act_extra["admin"], font=FONT).grid(
                    row=r, column=1, sticky="w", padx=(0, 6))
                r += 1
                # 也可以直接指向复刻版列表里的某个快捷方式
                names = [a[3] for a in self.apps]
                if names:
                    tk.Label(self.act_area, text="或快捷方式：", font=FONT, anchor="e",
                             width=17).grid(row=r, column=0, sticky="e", padx=(6, 4), pady=3)
                    cur = (act.get("vstart_ref") or {}).get("name", "")
                    v, c = _combo(self.act_area, cur or "（不使用）",
                                  ["（不使用）"] + names, width=28)
                    c.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=3)
                    self.act_vars["vstart_name"] = v
                    r += 1
        elif kind == "url":
            line("网址：", "url", act.get("url", "https://"))
        elif kind == "vstart":
            names = [a[3] for a in self.apps] or ["（列表为空）"]
            tk.Label(self.act_area, text="快捷方式：", font=FONT, anchor="e", width=17).grid(
                row=0, column=0, sticky="e", padx=(6, 4), pady=3)
            v, c = _combo(self.act_area, act.get("name", names[0]), names, width=28)
            c.grid(row=0, column=1, sticky="w", padx=(0, 6), pady=3)
            self.act_vars["name"] = v
        elif kind == "kill":
            line("进程名称：", "process", act.get("process", "notepad.exe"))
        elif kind == "restart_process":
            line("程序路径：", "path", act.get("path", ""), ("file", "选择程序"))
            line("参数：", "args", act.get("args", ""))
        elif kind == "service":
            line("服务名称：", "name", act.get("name", ""))
            tk.Label(self.act_area, text="操作：", font=FONT, anchor="e", width=17).grid(
                row=r, column=0, sticky="e", padx=(6, 4), pady=3)
            v, c, m = _named_combo(self.act_area, act.get("op", "start"),
                                   [("start", "启动"), ("stop", "停止")], width=12)
            c.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=3)
            self.act_vars["op"] = v
            self._act_maps["op"] = m
            r += 1
            tk.Label(self.act_area, text="提示：启停服务需要管理员权限。",
                     font=FONT, fg=T.TEXT_SECONDARY, wraplength=330, justify="left").grid(row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
        elif kind == "sendkeys":
            line("按键序列：", "keys", act.get("keys", "^s"))
            tk.Label(self.act_area,
                     text="语法：^=Ctrl +=Shift %=Alt，{ENTER}/{TAB}/{F4} 这类用花括号",
                     font=FONT, fg=T.TEXT_SECONDARY, wraplength=330, justify="left").grid(row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
        elif kind == "wallpaper":
            line("图片路径：", "path", act.get("path", ""), ("file", "选择图片"))
            tk.Label(self.act_area, text="铺放方式：", font=FONT, anchor="e", width=17).grid(
                row=r, column=0, sticky="e", padx=(6, 4), pady=3)
            v, c, m = _named_combo(self.act_area, act.get("mode", "fill"),
                                   [("fill", "填充"), ("fit", "适应"), ("stretch", "拉伸"),
                                    ("center", "居中"), ("tile", "平铺")], width=12)
            c.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=3)
            self.act_vars["mode"] = v
            self._act_maps["mode"] = m
            r += 1
        elif kind == "clean_temp":
            line("清理几天前的：", "days", act.get("days", 7), width=8)
            tk.Label(self.act_area, text="只清 %TEMP% 下的文件，不动子目录。",
                     font=FONT, fg=T.TEXT_SECONDARY, wraplength=330, justify="left").grid(row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
        elif kind == "break_remind":
            line("休息时长(分)：", "minutes", act.get("minutes", 5), width=8)
            line("提示语：", "text", act.get("text", "该休息一下了，看看远处。"))
        elif kind == "script":
            tk.Label(self.act_area, text="类型：", font=FONT, anchor="e", width=17).grid(
                row=0, column=0, sticky="e", padx=(6, 4), pady=3)
            v, c = _combo(self.act_area, act.get("lang", "bat"),
                          ["bat", "ps1", "python", "vbs"], width=12)
            c.grid(row=0, column=1, sticky="w", padx=(0, 6), pady=3)
            self.act_vars["lang"] = v
            tk.Label(self.act_area, text="脚本内容：", font=FONT, anchor="ne", width=17).grid(
                row=1, column=0, sticky="ne", padx=(6, 4), pady=3)
            self.txt_code = tk.Text(self.act_area, height=7, width=40,
                                    font=("Consolas", 9), wrap="none")
            self.txt_code.grid(row=1, column=1, sticky="we", padx=(0, 6), pady=3)
            self.txt_code.insert("1.0", act.get("code", ""))
            self.act_area.columnconfigure(1, weight=1)
        elif kind == "remind":
            line("标题：", "title", act.get("title", "计划任务"))
            line("内容：", "text", act.get("text", ""))
        elif kind == "sound":
            line("声音文件：", "path", act.get("path", ""), ("file", "选择声音文件"))
        elif kind == "tts":
            line("朗读内容：", "text", act.get("text", ""))
        elif kind == "volume":
            tk.Label(self.act_area, text="方式：", font=FONT, anchor="e", width=17).grid(
                row=0, column=0, sticky="e", padx=(6, 4), pady=3)
            v, c, m = _named_combo(self.act_area, act.get("mode", "up"),
                                   list(E.VOLUME_MODES), width=14)
            c.grid(row=0, column=1, sticky="w", padx=(0, 6), pady=3)
            self.act_vars["mode"] = v
            self._act_maps["mode"] = m
            line("步长(2%=1)：", "step", act.get("step", 2))
        elif kind == "screenshot":
            line("保存目录：", "folder", act.get("folder", ""), ("dir", "选择保存目录"))
        elif kind in ("shutdown", "restart", "logoff", "sleep", "hibernate", "lock"):
            # 电源类动作共用一项：执行前先把显示器关掉（关机过程中屏幕不亮）
            self.act_extra["monitor_first"] = tk.BooleanVar(
                value=bool(act.get("monitor_first")))
            tk.Checkbutton(self.act_area, text="执行前先关闭显示器（屏幕立刻黑）",
                           variable=self.act_extra["monitor_first"],
                           font=FONT).grid(row=r, column=0, columnspan=2,
                                           sticky="w", padx=(8, 6), pady=(4, 2))
            r += 1
            tk.Label(self.act_area,
                     text="关机后显示器本来就会失去信号而待机；勾上这项会在执行动作前"
                          "先发一次关屏命令，省得关机过程中屏幕还亮着。",
                     font=FONT, fg=T.TEXT_SECONDARY, wraplength=330,
                     justify="left").grid(row=r, column=0, columnspan=2,
                                          sticky="w", padx=(8, 6))
            r += 1
        else:
            tk.Label(self.act_area, text="该任务类型无需额外参数。",
                     font=FONT, fg=T.TEXT_SECONDARY).grid(row=0, column=0, columnspan=2,
                                                   sticky="w", padx=8, pady=8)
        self._fit()

    def _fit(self):
        """按内容定宽高，并锁住最小宽度。

        以前只设固定 700 宽、不设 minsize：窗口一旦被拖窄，左边那列中文标签
        就会被压出可视区（表现是「启动后延迟」显示成「加后延迟」），所以这里
        按内容算最小宽度并锁住。
        """
        try:
            self.update_idletasks()
            need_w = max(760, int(self.winfo_reqwidth()))
            h = max(440, int(self.winfo_reqheight()))
            self.minsize(need_w, 440)
            self.geometry(f"{need_w}x{h}")
        except Exception as exc:
            _swallow('task_ui._fit', exc)

    # ---------- 计划页 ----------

    def _build_trigger_tab(self, tab):
        tab.columnconfigure(1, weight=1)
        tab.rowconfigure(0, weight=1)

        left = tk.Frame(tab, bd=1, relief="groove")
        left.grid(row=0, column=0, sticky="ns", padx=(8, 4), pady=8)
        self.trig_tree = ttk.Treeview(left, show="tree", selectmode="browse",
                                      height=20)
        tsb = tk.Scrollbar(left, orient="vertical", command=self.trig_tree.yview)
        self.trig_tree.configure(yscrollcommand=tsb.set)
        self.trig_tree.column("#0", width=175, minwidth=155, stretch=True)
        self.trig_tree.pack(side="left", fill="y")
        tsb.pack(side="right", fill="y")
        self.trig_tree.bind("<<TreeviewSelect>>", self._on_tree_select)

        right = tk.Frame(tab)
        right.grid(row=0, column=1, sticky="nsew", padx=(4, 8), pady=8)
        self.lbl_trig = tk.Label(right, text="", font=FONT, fg="#004080", anchor="w")
        self.lbl_trig.pack(fill="x", pady=(0, 4))
        self.trig_area = tk.Frame(right, bd=1, relief="groove")
        self.trig_area.pack(fill="both", expand=True)

        self._build_trigger_tree()
        self._rebuild_trigger()
        self._sync_tree()

    def _build_trigger_tree(self):
        """左侧触发方式树，按 zTasker 的分组方式排列。"""
        tv = self.trig_tree
        tree = (
            ("g:time", "时间计划", (
                ("k:once", "一次性"), ("k:daily", "每天"), ("k:weekly", "每周"),
                ("k:monthly", "每月"), ("k:yearly", "每年"), ("k:interval", "间隔循环"),
                ("k:hourly", "整点/半点"), ("k:countdown", "倒计时"))),
            ("g:sys", "系统事件", (
                ("k:startup", "开机启动后"), ("k:resume", "待机恢复后"),
                ("k:idle", "系统空闲"), ("k:lock", "锁定时"),
                ("k:unlock", "解锁后"), ("k:screensaver", "屏保启动时"),
                ("k:session_end", "关机时"))),
            ("g:power", "关机 / 重启", (
                ("k:pre_shutdown", "关机前（本软件发起）"),
                ("k:pre_restart", "重启前（本软件发起）"))),
            ("g:hw", "硬件监控", (
                ("m:cpu", "CPU 占用"), ("m:gpu", "N卡占用"),
                ("m:gpu_mem", "N卡显存"), ("m:gpu_temp", "N卡温度"),
                ("m:mem", "内存占用"), ("m:disk_usage", "磁盘占用率"),
                ("m:disk_space", "磁盘剩余空间"))),
            ("g:mon", "程序 / 文件 / 网络", (
                ("m:process", "进程监测"), ("m:file_watch", "文件监控"),
                ("m:file_text", "文本文件内容"), ("m:net_speed", "网速"),
                ("m:internet", "互联网状态"), ("m:net_conn", "网络连接数"),
                ("m:ping", "Ping"), ("m:port", "端口"),
                ("m:web_page", "网页监控"), ("m:usb", "U 盘"))),
        )
        self._tree_items = {}
        for gid, gname, items in tree:
            tv.insert("", "end", iid=gid, text=gname, open=True)
            for iid, name in items:
                tv.insert(gid, "end", iid=iid, text="  " + name)
                self._tree_items[iid] = name

    def _sync_tree(self):
        """把当前任务使用的触发方式选中。"""
        trig = self.task["trigger"]
        kind = trig.get("kind", "daily")
        iid = f"m:{trig.get('type')}" if kind == "monitor" else f"k:{kind}"
        if iid not in self._tree_items:
            iid = "k:daily"
        if self.trig_tree.selection() != (iid,):
            self.trig_tree.selection_set(iid)
            self.trig_tree.see(iid)

    def _on_tree_select(self, _e=None):
        sel = self.trig_tree.selection()
        if not sel:
            return
        iid = sel[0]
        if iid.startswith("g:"):
            return
        trig = self.task["trigger"]
        if iid.startswith("m:"):
            typ = iid[2:]
            if trig.get("kind") != "monitor" or trig.get("type") != typ:
                spec = E.MONITOR_SPECS.get(typ, {})
                trig.clear()
                trig.update({"kind": "monitor", "type": typ, "target": "",
                             "op": "on" if spec.get("kind") == "bool" else ">",
                             "value": 0, "interval": 5, "cooldown": 60})
        else:
            kind = iid[2:]
            if trig.get("kind") != kind:
                trig.clear()
                trig["kind"] = kind
                if kind in ("daily", "weekly", "monthly", "yearly"):
                    trig["time"] = "09:00"
                if kind == "weekly":
                    trig["days"] = [0]
                if kind == "monthly":
                    trig["day"] = 1
                if kind == "yearly":
                    trig["month"] = 1
                    trig["day"] = 1
                if kind == "interval":
                    trig["every"] = 30
                    trig["unit"] = "minute"
                if kind == "hourly":
                    trig["minutes"] = [0, 30]
                if kind == "startup":
                    trig["delay"] = 30
                if kind == "resume":
                    trig["delay"] = 5
                if kind == "countdown":
                    trig["minutes"] = 5
                    trig["seconds"] = 0
                if kind == "idle":
                    trig["minutes"] = 5
        self._rebuild_trigger()

    def _trig_kind(self) -> str:
        return (self.task.get("trigger") or {}).get("kind", "daily")

    def _rebuild_trigger(self):
        for w in self.trig_area.winfo_children():
            w.destroy()
        kind = self._trig_kind()
        trig = self.task["trigger"]
        trig["kind"] = kind
        if hasattr(self, "lbl_trig"):
            label = E.TRIGGER_NAMES.get(kind, kind)
            if kind == "monitor":
                label = E.MONITOR_SPECS.get(trig.get("type", ""), {}).get(
                    "name", "监控触发")
                label = "硬件监控 · " + label if trig.get("type") in (
                    "cpu", "gpu", "gpu_mem", "gpu_temp", "mem",
                    "disk_usage", "disk_space") else "监控 · " + label
            self.lbl_trig.configure(text="当前触发：" + label)
        self.trig_vars: dict[str, tk.Variable] = {}
        self.trig_extra: dict[str, tk.Variable] = {}
        self._trig_maps: dict[str, dict] = {}
        r = 0

        def line(label, key, value, width=22):
            nonlocal r
            tk.Label(self.trig_area, text=label, font=FONT, anchor="e", width=17).grid(
                row=r, column=0, sticky="e", padx=(6, 4), pady=4)
            f = tk.Frame(self.trig_area)
            f.grid(row=r, column=1, sticky="we", padx=(0, 6), pady=4)
            self.trig_area.columnconfigure(1, weight=1)
            v, _e = _entry(f, value, width)
            self.trig_vars[key] = v
            r += 1
            return v

        if kind == "once":
            line("执行时间：", "at", trig.get("at") or
                 (dt.datetime.now() + dt.timedelta(minutes=10)).strftime("%Y-%m-%d %H:%M:%S"))
            tk.Label(self.trig_area, text="格式：2026-12-09 15:30:00",
                     font=FONT, fg=T.TEXT_SECONDARY).grid(row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
        elif kind in ("daily", "weekly", "monthly", "yearly"):
            line("时间：", "time", trig.get("time", "09:00"))
            tk.Label(self.trig_area, text="格式：时:分，例如 09:30",
                     font=FONT, fg=T.TEXT_SECONDARY).grid(row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
            if kind == "weekly":
                tk.Label(self.trig_area, text="星期：", font=FONT, anchor="e", width=17).grid(
                    row=r, column=0, sticky="e", padx=(6, 4), pady=4)
                box = tk.Frame(self.trig_area)
                box.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
                days = set(trig.get("days") or [0])
                self.trig_extra["days"] = []
                for i, nm in enumerate(E.WEEKDAY_NAMES):
                    # 一行 4 个，避免第 7 个被窗口右边缘切掉
                    v = tk.BooleanVar(value=i in days)
                    tk.Checkbutton(box, text=nm, variable=v, font=FONT).grid(
                        row=i // 4, column=i % 4, sticky="w", padx=(0, 2))
                    self.trig_extra["days"].append((i, v))
                r += 1
            if kind == "monthly":
                line("每月几日：", "day", trig.get("day", 1), width=8)
            if kind == "yearly":
                line("几月：", "month", trig.get("month", 1), width=8)
                line("几日：", "day", trig.get("day", 1), width=8)
        elif kind == "interval":
            tk.Label(self.trig_area, text="每隔：", font=FONT, anchor="e", width=17).grid(
                row=r, column=0, sticky="e", padx=(6, 4), pady=4)
            f = tk.Frame(self.trig_area)
            f.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
            v, _e = _entry(f, trig.get("every", 30), 8)
            self.trig_vars["every"] = v
            unit = tk.StringVar(value="分钟" if trig.get("unit", "minute") == "minute" else "小时")
            ttk.Combobox(f, textvariable=unit, values=["分钟", "小时"], width=6,
                         font=FONT, state="readonly").pack(side="left", padx=(6, 0))
            self.trig_extra["unit"] = unit
            r += 1
        elif kind == "hourly":
            tk.Label(self.trig_area, text="每小时的第：", font=FONT, anchor="e", width=17).grid(
                row=r, column=0, sticky="e", padx=(6, 4), pady=4)
            f = tk.Frame(self.trig_area)
            f.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
            mins = set(trig.get("minutes") or [0, 30])
            self.trig_extra["minutes"] = []
            for m in (0, 15, 30, 45):
                v = tk.BooleanVar(value=m in mins)
                tk.Checkbutton(f, text=f"{m:02d} 分", variable=v, font=FONT).pack(side="left")
                self.trig_extra["minutes"].append((m, v))
            r += 1
        elif kind == "startup":
            line("启动后延迟(秒)：", "delay", trig.get("delay", 30), width=10)
        elif kind == "resume":
            line("唤醒后延迟(秒)：", "delay", trig.get("delay", 5), width=10)
            tk.Label(self.trig_area, text="系统从待机/休眠恢复后执行一次。",
                     font=FONT, fg=T.TEXT_SECONDARY).grid(row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
        elif kind == "countdown":
            line("倒计时(分钟)：", "minutes", trig.get("minutes", 5), width=10)
            line("额外秒数：", "seconds", trig.get("seconds", 0), width=10)
        elif kind == "idle":
            line("空闲满(分钟)：", "minutes", trig.get("minutes", 5), width=10)
        elif kind in ("lock", "unlock", "screensaver", "session_end",
                      "pre_shutdown", "pre_restart"):
            text = {
                "lock": "锁屏时执行一次（Win+L 或系统自动锁定）",
                "unlock": "解锁回到桌面后执行一次",
                "screensaver": "屏保启动时执行一次",
                "session_end": "系统真正关机的那一刻执行一次（注销不触发）。\n"
                               "从开始菜单、Alt+F4、关机命令关掉的都会走这里。\n\n"
                               "⚠ Windows 对「关机」和「重启」发的是同一条系统消息，\n"
                               "程序拿不到区别，所以重启前也会执行。\n"
                               "需要精确区分请用下面两项「关机前 / 重启前」。",
                "pre_shutdown": "只有从本软件里发起「关机」时才触发，能 100% 确定是关机。\n"
                                "顺序：先把这类任务全部跑完，再真正关机。\n\n"
                                "入口有三个：栏目里的「关机」快捷项、\n"
                                "托盘菜单「关机」、右键「系统功能 → 关机」。\n\n"
                                "从开始菜单关机不会走这里（只会触发上面的「关机时」）。",
                "pre_restart": "只有从本软件里发起「重启」时才触发，能 100% 确定是重启。\n"
                               "顺序：先把这类任务全部跑完，再真正重启。\n\n"
                               "入口有三个：栏目里的「重启」快捷项、\n"
                               "托盘菜单「重启」、右键「系统功能 → 重启」。\n\n"
                               "从开始菜单重启不会走这里（只会触发上面的「关机时」）。",
            }[kind]
            tk.Label(self.trig_area, text=text, font=FONT, fg="#404040",
                     wraplength=330, justify="left").grid(
                row=r, column=0, columnspan=2, sticky="w", padx=8, pady=8)
            r += 1
        elif kind == "monitor":
            r = self._build_monitor(trig, r)

        # 实时预览下次运行时间
        self.lbl_preview = tk.Label(self.trig_area, text="", font=FONT, fg="#006000",
                                    anchor="w", justify="left")
        self.lbl_preview.grid(row=r + 1, column=0, columnspan=2, sticky="we",
                              padx=8, pady=(4, 8))
        self._update_preview()
        self._fit()
        if hasattr(self, "trig_tree"):
            self._sync_tree()

    def _update_preview(self):
        try:
            t = self._collect(quiet=True)
            if (t.get("trigger") or {}).get("kind") == "monitor":
                self.lbl_preview.configure(
                    text="条件满足时立即执行：" + E.describe_trigger(t))
                return
            kind = (t.get("trigger") or {}).get("kind")
            if kind == "session_end":
                self.lbl_preview.configure(
                    text="事件：系统关机时立即执行（没有固定时间，注销不触发）")
                return
            if kind == "pre_shutdown":
                self.lbl_preview.configure(
                    text="事件：本软件发起关机时，任务跑完才关机")
                return
            if kind == "pre_restart":
                self.lbl_preview.configure(
                    text="事件：本软件发起重启时，任务跑完才重启")
                return
            nxt = E.compute_next(t)
            self.lbl_preview.configure(
                text="下次运行：" + (nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else "不会触发"))
        except Exception:
            self.lbl_preview.configure(text="")

    def _on_monitor_type(self):
        lab = self.trig_vars.get("__type_label")
        typ = self._mon_label2key.get(lab.get() if lab else "", "cpu")
        trig = self.task["trigger"]
        trig["kind"] = "monitor"
        trig["type"] = typ
        spec = E.MONITOR_SPECS.get(typ, {})
        trig["op"] = "on" if spec.get("kind") == "bool" else ">"
        trig["target"] = ""
        self._rebuild_trigger()

    def _build_monitor(self, trig, start_row: int) -> int:
        """监控触发的参数区。返回下一个可用行号。"""
        area = self.trig_area
        r = start_row

        def label(text, row, sticky="e"):
            tk.Label(area, text=text, font=FONT, anchor=sticky, width=17).grid(
                row=row, column=0, sticky=sticky, padx=(6, 4), pady=4)

        # —— 监控项目 ——
        labels, self._mon_label2key = [], {}
        for g, items in E.MONITOR_GROUPS.items():
            for k, n in items:
                lab = f"{g} / {n}"
                labels.append(lab)
                self._mon_label2key[lab] = k
        self._mon_key2label = {v: k for k, v in self._mon_label2key.items()}
        cur_key = trig.get("type") if trig.get("type") in E.MONITOR_SPECS else "cpu"
        label("监控项目：", r)
        v_type, c = _combo(area, self._mon_key2label.get(cur_key, labels[0]),
                           labels, width=22)
        c.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
        c.bind("<<ComboboxSelected>>", lambda _e: self._on_monitor_type())
        self.trig_vars["__type_label"] = v_type
        r += 1
        spec = E.MONITOR_SPECS[cur_key]

        # —— 目标 ——
        tgt_label = spec.get("target", "目标")
        choices = spec.get("target_choices")
        if choices:
            label(tgt_label + "：", r)
            v_t, c, m = _named_combo(area, trig.get("target") or choices[0][0],
                                     list(choices), width=12)
            c.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
            self.trig_vars["target"] = v_t
            self._trig_maps["target"] = m
            r += 1
        elif tgt_label not in ("（自动）",):
            label(tgt_label + "：", r)
            f = tk.Frame(area)
            f.grid(row=r, column=1, sticky="we", padx=(0, 6), pady=4)
            area.columnconfigure(1, weight=1)
            v_t, _e = _entry(f, trig.get("target", ""), 24)
            self.trig_vars["target"] = v_t
            if spec.get("browse"):
                _browse(f, v_t, spec["browse"], "选择")
            r += 1

        # —— 端口 / 关键字 / 监控方式 ——
        if cur_key == "port":
            label("端口：", r)
            f = tk.Frame(area)
            f.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
            v_p, _e = _entry(f, trig.get("port", 80), 8)
            self.trig_vars["port"] = v_p
            r += 1
        if cur_key in ("web_page", "file_text"):
            label("关键字：", r)
            f = tk.Frame(area)
            f.grid(row=r, column=1, sticky="we", padx=(0, 6), pady=4)
            area.columnconfigure(1, weight=1)
            v_k, _e = _entry(f, trig.get("keyword", ""), 22)
            self.trig_vars["keyword"] = v_k
            r += 1
        if cur_key == "file_watch":
            label("监控方式：", r)
            v_f, c, m = _named_combo(area, trig.get("field", "exists"),
                                     list(E.FILE_WATCH_FIELDS), width=16)
            c.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
            self.trig_vars["field"] = v_f
            self._trig_maps["field"] = m
            r += 1

        # —— 条件 ——
        ops = [(k, n) for k, n, a in E.MONITOR_OPS
               if a in ("any", spec["kind"])]
        self._mon_op_label2key = {n: k for k, n in ops}
        label("条件：", r)
        box = tk.Frame(area)
        box.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
        cur_op = trig.get("op") if trig.get("op") in dict(ops) else ops[0][0]
        v_op, c = _combo(box, dict((k, n) for k, n in ops).get(cur_op, ops[0][1]),
                         [n for _k, n in ops], width=10)
        c.pack(side="left")
        self.trig_vars["__op_label"] = v_op
        self.trig_extra["__oval"] = tk.StringVar(
            value=f"{float(trig.get('value') or 0):g}")
        e_val = tk.Entry(box, textvariable=self.trig_extra["__oval"], width=8, font=FONT)
        e_val.pack(side="left", padx=(6, 2))
        unit = spec.get("unit") or ""
        if unit:
            tk.Label(box, text=unit, font=FONT).pack(side="left")
        if spec["kind"] == "bool":
            e_val.configure(state="disabled")
        r += 1

        # —— 检测间隔 / 冷却 ——
        label("检测间隔(秒)：", r)
        f = tk.Frame(area)
        f.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
        v_i, _e = _entry(f, trig.get("interval", 5), 8)
        self.trig_vars["interval"] = v_i
        r += 1

        label("冷却(秒)：", r)
        f = tk.Frame(area)
        f.grid(row=r, column=1, sticky="w", padx=(0, 6), pady=4)
        v_c, _e = _entry(f, trig.get("cooldown", 60), 8)
        self.trig_vars["cooldown"] = v_c
        r += 1

        hint = {
            "gpu": "N 卡通过 nvidia-smi 读取，多卡取占用最高的一张。",
            "gpu_mem": "N 卡显存占用，多卡按已用/总量合计。",
            "gpu_temp": "N 卡温度，多卡取最高温度。",
            "usb": "选「发生变化」= 插拔 U 盘时触发；选数值 = 盘数达到阈值时触发。",
            "net_speed": "网速按每秒流量换算，方向可选下行/上行/合计。",
            "ping": "不通时按 99999 参与比较，可用「大于 1000」判断断网。",
            "process": "进程名可带或不带 .exe。",
            "file_watch": "「文件存在」是成立/不成立，其余按数值比较。",
        }.get(cur_key)
        if hint:
            tk.Label(area, text=hint, font=FONT, fg=T.TEXT_SECONDARY,
                     wraplength=330, justify="left").grid(
                row=r, column=1, sticky="w", padx=(0, 6))
            r += 1
        return r


        try:
            t = self._collect(quiet=True)
            nxt = E.compute_next(t)
            self.lbl_preview.configure(
                text="下次运行：" + (nxt.strftime("%Y-%m-%d %H:%M:%S") if nxt else "不会触发"))
        except Exception:
            self.lbl_preview.configure(text="")

    # ---------- 选项页 ----------

    def _build_options_tab(self, tab):
        opt = self.task.get("options") or {}
        self.v_confirm = tk.BooleanVar(value=bool(opt.get("confirm")))
        self.v_silent = tk.BooleanVar(value=bool(opt.get("silent")))
        self.v_catch_up = tk.BooleanVar(value=bool(opt.get("catch_up")))
        tk.Checkbutton(tab, text="执行前弹出提示确认", variable=self.v_confirm,
                       font=FONT).pack(anchor="w", padx=12, pady=(12, 4))
        tk.Checkbutton(tab, text="不写入任务日志", variable=self.v_silent,
                       font=FONT).pack(anchor="w", padx=12, pady=4)
        tk.Checkbutton(tab, text="错过预定时间后补跑（下次启动时提示执行）", variable=self.v_catch_up,
                       font=FONT).pack(anchor="w", padx=12, pady=4)
        tk.Label(tab, text="提示：定时/手动关机类任务建议开启「执行前确认」，避免误触发。\n"
                           "「关机时」触发器的任务不会弹确认框——关机流程不会等你点确定。\n"
                           "不勾选「错过补跑」时，关机期间错过的定时任务会直接跳过，等下一个时间点。",
                 font=FONT, fg=T.TEXT_SECONDARY, wraplength=420, justify="left").pack(
            anchor="w", padx=12, pady=(12, 0))

    # ---------- 收集 ----------

    def _collect(self, quiet: bool = False) -> dict:
        t = copy.deepcopy(self.task)
        t["name"] = (self.v_name.get() or "").strip() or "未命名任务"
        t["enabled"] = bool(self.v_enabled.get())
        kind = self._act_kind()
        act = {"kind": kind}
        for k, v in getattr(self, "act_vars", {}).items():
            val = v.get()
            if k in self._act_maps:
                # 下拉里存的是中文显示名，收集时换回内部键
                val = self._act_maps[k].get(str(val), str(val))
            elif k in ("step", "days", "minutes"):
                try:
                    val = int(val)
                except (TypeError, ValueError):
                    val = 1
            act[k] = val
        for k, v in getattr(self, "act_extra", {}).items():
            act[k] = bool(v.get())
        if kind == "program":
            name = act.pop("vstart_name", "（不使用）")
            if name and name != "（不使用）":
                m = next((a for a in self.apps if a[3] == name), None)
                if m:
                    act["vstart_ref"] = {"page": m[0], "cat": m[1], "idx": m[2], "name": m[3]}
        if kind == "script" and hasattr(self, "txt_code"):
            act["code"] = self.txt_code.get("1.0", "end").rstrip("\n")
        if kind == "volume":
            try:
                act["step"] = max(1, int(act.get("step", 2)))
            except (TypeError, ValueError):
                act["step"] = 2
        t["action"] = act

        trig = {"kind": self._trig_kind()}
        for k, v in getattr(self, "trig_vars", {}).items():
            val = v.get()
            if k == "__type_label":
                trig["type"] = self._mon_label2key.get(str(val), str(val))
                continue
            if k == "__op_label":
                trig["op"] = self._mon_op_label2key.get(str(val), str(val))
                continue
            if k in getattr(self, "_trig_maps", {}):
                val = self._trig_maps[k].get(str(val), str(val))
            elif k in ("every", "day", "month", "delay", "minutes", "seconds"):
                try:
                    val = int(val)
                except (TypeError, ValueError):
                    val = 1
            trig[k] = val
        ex = getattr(self, "trig_extra", {})
        if "__oval" in ex:
            try:
                trig["value"] = float(ex["__oval"].get())
            except (TypeError, ValueError):
                trig["value"] = 0.0
        if "days" in ex:
            trig["days"] = [i for i, v in ex["days"] if v.get()] or [0]
        if "minutes" in ex:
            trig["minutes"] = [m for m, v in ex["minutes"] if v.get()] or [0]
        if "unit" in ex:
            trig["unit"] = "minute" if ex["unit"].get() == "分钟" else "hour"
        t["trigger"] = trig

        t["options"] = {"confirm": bool(self.v_confirm.get()),
                        "silent": bool(self.v_silent.get()),
                        "catch_up": bool(self.v_catch_up.get())}
        t = E.normalize(t)
        E.refresh_next(t)
        return t

    def _ok(self):
        t = self._collect()
        if t["trigger"].get("kind") == "weekly" and not t["trigger"].get("days"):
            messagebox.showwarning("计划", "请至少选择一个星期。", parent=self)
            return
        self.result = t
        self.destroy()


# ---------------------------------------------------------------- 任务列表

class TaskDialog(tk.Toplevel):
    """计划任务管理主窗口。"""

    COLS = (("state", "状态", 54), ("name", "任务名称", 150),
            ("action", "执行类型", 150), ("trigger", "计划", 150),
            ("next", "下次运行", 130), ("last", "最后运行", 130))

    def __init__(self, master, cfg: dict, save, apps: list[tuple] | None = None,
                 on_change=None):
        super().__init__(master)
        self.title("计划任务管理")
        self.transient(master)
        self.geometry("880x460")
        self.minsize(720, 380)
        self.cfg = cfg
        self.save = save
        self.apps = apps or []
        self.on_change = on_change
        self._tasks = E.normalize_all(cfg.get("tasks") or [])

        self._build_toolbar()
        self._build_table()
        self._build_footer()
        self._reload()
        self.grab_set()

    # ---------- 布局 ----------

    def _build_toolbar(self):
        bar = tk.Frame(self, bd=1, relief="groove")
        bar.pack(fill="x", padx=6, pady=(6, 0))
        row1 = tk.Frame(bar)
        row1.pack(fill="x", padx=4, pady=(4, 2))
        row2 = tk.Frame(bar)
        row2.pack(fill="x", padx=4, pady=(0, 4))
        for parent, spec in (
            (row1, (("＋ 新建", self._add, "#006000"),
                    ("✎ 编辑", self._edit, "#2060a0"),
                    ("▶ 运行", self._run_now, "#804000"),
                    ("🗑 删除", self._del, "#c00000"),
                    ("⧉ 复制", self._dup, "#404040"))),
            (row2, (("✓ 启用", lambda: self._enable(True), "#006000"),
                    ("✗ 禁用", lambda: self._enable(False), "#a00000"),
                    ("↑ 上移", lambda: self._move(-1), "#404040"),
                    ("↓ 下移", lambda: self._move(1), "#404040"),
                    ("📋 日志", self._show_log, "#404040"))),
        ):
            for text, cmd, color in spec:
                tk.Button(parent, text=text, command=cmd, width=9, font=FONT,
                          fg=color).pack(side="left", padx=3)

    def _build_table(self):
        wrap = tk.Frame(self)
        wrap.pack(fill="both", expand=True, padx=6, pady=6)
        self.tv = ttk.Treeview(wrap, columns=[c[0] for c in self.COLS],
                               show="headings", selectmode="browse")
        for key, text, width in self.COLS:
            self.tv.heading(key, text=text, anchor="w")
            self.tv.column(key, width=width, anchor="w", stretch=(key == "name"))
        sb = tk.Scrollbar(wrap, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv.bind("<Double-Button-1>", lambda _e: self._edit())
        self.tv.tag_configure("off", foreground=T.TEXT_DISABLED)

    def _build_footer(self):
        foot = tk.Frame(self)
        foot.pack(fill="x", padx=6, pady=(0, 6))
        self.lbl_stat = tk.Label(foot, text="", font=FONT, anchor="w")
        self.lbl_stat.pack(side="left")
        self.lbl_mon = tk.Label(foot, text="正在读取硬件状态…", font=FONT,
                                fg="#004080", anchor="w")
        self.lbl_mon.pack(side="left", padx=(16, 0))
        tk.Button(foot, text="关闭", width=10, font=FONT,
                  command=self.destroy).pack(side="right")
        self._mon_job = self.after(200, self._update_monitor)

    def _update_monitor(self):
        """底栏实时显示 CPU / GPU / 内存 / C 盘占用，和 zTasker 的传感器栏一致。"""
        try:
            cpu, _ = E.probe_monitor({"type": "cpu"})
            mem, _ = E.probe_monitor({"type": "mem"})
            disk, _ = E.probe_monitor({"type": "disk_usage", "target": "C:"})
            gpu, _ = E.probe_monitor({"type": "gpu"})
            gpu_mem, _ = E.probe_monitor({"type": "gpu_mem"})
            gpu_temp, _ = E.probe_monitor({"type": "gpu_temp"})
            parts = []
            if isinstance(cpu, (int, float)):
                parts.append(f"CPU {cpu:.0f}%")
            if gpu is not None:
                extra = ""
                if gpu_mem is not None:
                    extra += f" 显存{gpu_mem:.0f}%"
                if gpu_temp is not None:
                    extra += f" {gpu_temp:.0f}℃"
                parts.append(f"GPU {gpu:.0f}%{extra}")
            if isinstance(mem, (int, float)):
                parts.append(f"内存 {mem:.0f}%")
            if isinstance(disk, (int, float)):
                parts.append(f"C盘 {disk:.0f}%")
            parts.append("监控任务 " + str(sum(
                1 for t in self._tasks
                if (t.get("trigger") or {}).get("kind") == "monitor"
                and t.get("enabled", True))) + " 个")
            self.lbl_mon.configure(text="　".join(parts))
        except Exception as exc:
            _swallow('task_ui._update_monitor', exc)
        try:
            self._mon_job = self.after(3000, self._update_monitor)
        except Exception as exc:
            _swallow('task_ui._update_monitor', exc)

    def destroy(self):
        try:
            if getattr(self, "_mon_job", None):
                self.after_cancel(self._mon_job)
        except Exception as exc:
            _swallow('task_ui.destroy', exc)
        super().destroy()

    # ---------- 数据 ----------

    def _reload(self):
        for i in self.tv.get_children():
            self.tv.delete(i)
        on = sum(1 for t in self._tasks if t.get("enabled", True))
        for n, t in enumerate(self._tasks):
            E.refresh_next(t)
            kind = (t.get("trigger") or {}).get("kind")
            nxt = t.get("next_run", "")
            if kind == "idle":
                nxt = "空闲时触发"
            elif kind == "monitor":
                nxt = "条件触发"
            elif kind in ("lock", "unlock", "screensaver"):
                nxt = "等待系统事件"
            elif not nxt:
                nxt = "等待唤醒" if kind == "resume" else "—"
            self.tv.insert(
                "", "end", iid=str(n),
                values=("启用" if t.get("enabled", True) else "暂停",
                        t.get("name", ""), E.describe_action(t),
                        E.describe_trigger(t), nxt,
                        t.get("last_run", "") or "—"),
                tags=() if t.get("enabled", True) else ("off",))
        self.lbl_stat.configure(
            text=f"共 {len(self._tasks)} 个任务，{on} 个启用，"
                 f"{len(self._tasks) - on} 个暂停")

    def _persist(self):
        self.cfg["tasks"] = self._tasks
        try:
            self.save(self.cfg)
        except Exception as exc:
            _swallow('task_ui._persist', exc)
        if self.on_change:
            try:
                self.on_change()
            except Exception as exc:
                _swallow('task_ui._persist', exc)
        self._reload()

    def _sel(self) -> int | None:
        s = self.tv.selection()
        return int(s[0]) if s else None

    # ---------- 操作 ----------

    def _add(self):
        d = TaskEditDialog(self, None, self.apps)
        self.wait_window(d)
        if d.result:
            self._tasks.append(d.result)
            self._persist()

    def _edit(self):
        i = self._sel()
        if i is None or i >= len(self._tasks):
            return
        d = TaskEditDialog(self, self._tasks[i], self.apps)
        self.wait_window(d)
        if d.result:
            self._tasks[i] = d.result
            self._persist()

    def _del(self):
        i = self._sel()
        if i is None:
            return
        if not messagebox.askyesno("删除", f"确定删除任务「{self._tasks[i].get('name','')}」？",
                                   parent=self):
            return
        self._tasks.pop(i)
        self._persist()

    def _dup(self):
        i = self._sel()
        if i is None:
            return
        t = copy.deepcopy(self._tasks[i])
        t["id"] = E.new_id()
        t["name"] = t.get("name", "") + " - 副本"
        t["last_run"] = ""
        t["run_count"] = 0
        self._tasks.insert(i + 1, E.normalize(t))
        self._persist()

    def _enable(self, flag: bool):
        i = self._sel()
        if i is None:
            return
        self._tasks[i]["enabled"] = flag
        self._persist()

    def _move(self, delta: int):
        i = self._sel()
        if i is None:
            return
        j = i + delta
        if not (0 <= j < len(self._tasks)):
            return
        self._tasks[i], self._tasks[j] = self._tasks[j], self._tasks[i]
        self._persist()
        self.tv.selection_set(str(j))

    def _run_now(self):
        i = self._sel()
        if i is None:
            return
        t = self._tasks[i]
        if (t.get("options") or {}).get("confirm"):
            if not messagebox.askyesno("执行确认", f"确定立即执行「{t.get('name','')}」？",
                                       parent=self):
                return
        # 优先走主窗口的 _run_task：会写任务日志、推进 next_run
        runner = getattr(self.master, "_run_task", None)
        try:
            if callable(runner):
                ok, msg = runner(t)
            else:
                ok, msg = E.run_action(t)
        except Exception as exc:                  # noqa: BLE001
            ok, msg = False, f"{type(exc).__name__}: {exc}"
        t["last_run"] = dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        t["run_count"] = int(t.get("run_count", 0)) + 1
        E.refresh_next(t)
        self._persist()
        (messagebox.showinfo if ok else messagebox.showwarning)(
            "执行结果", f"{'成功' if ok else '失败'}：{msg}", parent=self)

    def _show_log(self):
        win = tk.Toplevel(self)
        win.title("任务日志")
        win.transient(self)
        win.geometry("640x380")
        txt = tk.Text(win, font=("Consolas", 9), wrap="none")
        sb = tk.Scrollbar(win, orient="vertical", command=txt.yview)
        txt.configure(yscrollcommand=sb.set)
        txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        getter = getattr(self.master, "_task_log_records", None)
        recs = getter() if callable(getter) else []
        if not recs:
            txt.insert("end", "（暂无日志）\n")
        for r in recs:
            txt.insert("end", f"{r.get('time','')}  [{'OK ' if r.get('ok') else 'ERR'}]  "
                              f"{r.get('task','')}  {r.get('action','')}\n    {r.get('message','')}\n")
        txt.configure(state="disabled")

    def show(self):
        self.wait_window()
