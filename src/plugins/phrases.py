# -*- coding: utf-8 -*-
"""快捷短语（内置小程序）。

常用回复/地址/账号名等存成短语，单击即复制，方便直接 Ctrl+V。
数据保存在 config/phrases.json。
"""
from __future__ import annotations

import json
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

FONT = ("Microsoft YaHei", 9)


def _store_path() -> Path:
    import app_paths
    return Path(app_paths.config_dir()) / "phrases.json"


def _load() -> list[dict]:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
        out = []
        for it in data:
            if isinstance(it, dict) and str(it.get("text", "")).strip():
                out.append({"title": str(it.get("title") or it["text"])[:40], "text": str(it["text"])})
        return out
    except Exception:
        return []


def _save(items: list[dict]) -> str | None:
    """写盘；成功返回 None，失败返回原因（不再静默失败）。"""
    try:
        p = _store_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(items, ensure_ascii=False, indent=1), encoding="utf-8")
        return None
    except Exception as exc:
        return str(exc)


class _EditDialog(tk.Toplevel):
    """一个窗口同时填名称和内容，避免两段式弹窗丢失焦点。"""

    def __init__(self, master, title="新增短语", name: str = "", text: str = ""):
        super().__init__(master)
        self.title(title)
        self.result = None
        self.transient(master)
        self.resizable(False, False)
        self.geometry(f"420x290+{(self.winfo_screenwidth() - 420) // 2}"
                      f"+{(self.winfo_screenheight() - 290) // 2}")
        body = tk.Frame(self, padx=12, pady=10)
        body.pack(fill="both", expand=True)

        tk.Label(body, text="名称（可留空，默认用短语内容）", font=FONT, anchor="w").pack(fill="x")
        self.e_name = tk.Entry(body, font=FONT)
        self.e_name.pack(fill="x", pady=(2, 8))
        if name:
            self.e_name.insert(0, name)

        tk.Label(body, text="短语内容（不能为空）", font=FONT, anchor="w").pack(fill="x")
        wrap = tk.Frame(body, bd=1, relief="sunken")
        wrap.pack(fill="both", expand=True, pady=(2, 8))
        self.txt = tk.Text(wrap, font=FONT, height=6, wrap="word", bd=0)
        sb = tk.Scrollbar(wrap, command=self.txt.yview)
        self.txt.configure(yscrollcommand=sb.set)
        self.txt.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        if text:
            self.txt.insert("1.0", text)

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=12, pady=(0, 10))
        tk.Button(bar, text="确定", width=9, command=self._ok).pack(side="right", padx=4)
        tk.Button(bar, text="取消", width=9, command=self.destroy).pack(side="right", padx=4)
        tk.Label(bar, text="Ctrl+Enter 确定", fg="#888888",
                 font=("Microsoft YaHei", 8)).pack(side="left")

        self.bind("<Control-Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.after(60, self._focus)
        self.grab_set()

    def _focus(self):
        try:
            self.lift()
            self.focus_force()
            (self.txt if not self.e_name.get() else self.txt).focus_set()
        except Exception:
            pass

    def _ok(self):
        text = self.txt.get("1.0", "end-1c").strip()
        if not text:
            messagebox.showwarning("快捷短语", "短语内容不能为空。", parent=self)
            self.txt.focus_set()
            return
        name = self.e_name.get().strip()
        self.result = (name or text[:40], text)
        self.destroy()


def main() -> int:
    root = tk.Tk()
    root.title("快捷短语")
    root.geometry("430x400")
    root.minsize(340, 300)

    items = _load()
    frame = ttk.Frame(root, padding=6)
    frame.pack(fill="both", expand=True)

    lb = tk.Listbox(frame, font=FONT)
    sb = ttk.Scrollbar(frame, orient="vertical", command=lb.yview)
    lb.configure(yscrollcommand=sb.set)
    lb.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    status = tk.StringVar(value=f"共 {len(items)} 条 · 单击或双击即复制到剪贴板")

    def tell(msg: str) -> None:
        status.set(msg)

    def refresh(select: int = 0) -> None:
        lb.delete(0, "end")
        for it in items:
            lb.insert("end", it["title"])
        if items:
            idx = max(0, min(select, len(items) - 1))
            lb.selection_clear(0, "end")
            lb.selection_set(idx)
            lb.see(idx)
        tell(f"共 {len(items)} 条 · 单击或双击即复制到剪贴板")

    def commit(action: str, select: int = 0) -> None:
        err = _save(items)
        if err:
            messagebox.showerror("快捷短语", f"保存失败：{err}", parent=root)
            return
        refresh(select)
        tell(f"{action}成功 · 共 {len(items)} 条")

    def copy_sel(_event=None) -> None:
        sel = lb.curselection()
        if not sel:
            tell("请先选中一条短语")
            return
        try:
            root.clipboard_clear()
            root.clipboard_append(items[sel[0]]["text"])
            tell(f"已复制：{items[sel[0]]['title']}")
        except Exception as exc:
            tell(f"复制失败：{exc}")

    def add_item() -> None:
        d = _EditDialog(root, "新增短语")
        root.wait_window(d)
        if not d.result:
            return
        title, text = d.result
        items.append({"title": title[:40], "text": text})
        commit("新增", len(items) - 1)

    def edit_item() -> None:
        sel = lb.curselection()
        if not sel:
            tell("请先选中一条短语")
            return
        it = items[sel[0]]
        d = _EditDialog(root, "编辑短语", it["title"], it["text"])
        root.wait_window(d)
        if not d.result:
            return
        title, text = d.result
        it["title"] = title[:40]
        it["text"] = text
        commit("修改", sel[0])

    def del_item() -> None:
        sel = lb.curselection()
        if not sel:
            tell("请先选中一条短语")
            return
        if messagebox.askyesno("快捷短语", f"删除“{items[sel[0]]['title']}”？", parent=root):
            del items[sel[0]]
            commit("删除", sel[0])

    bar = ttk.Frame(root, padding=(6, 0, 6, 2))
    bar.pack(fill="x")
    ttk.Button(bar, text="新增", command=add_item).pack(side="left")
    ttk.Button(bar, text="编辑", command=edit_item).pack(side="left", padx=4)
    ttk.Button(bar, text="删除", command=del_item).pack(side="left")
    ttk.Button(bar, text="复制", command=copy_sel).pack(side="right")

    ttk.Label(root, textvariable=status, padding=(8, 0, 8, 6),
              foreground="#555555").pack(fill="x")

    lb.bind("<<ListboxSelect>>", lambda _e: None)
    lb.bind("<Double-Button-1>", copy_sel)
    lb.bind("<Return>", copy_sel)
    refresh()
    # 主程序本身置顶，插件窗口要自己抬上来，否则会被盖住
    root.lift()
    root.attributes("-topmost", True)
    root.after(400, lambda: root.attributes("-topmost", False))
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())