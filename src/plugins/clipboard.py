# -*- coding: utf-8 -*-
"""剪贴板历史（内置小程序）。

轮询系统剪贴板，保留最近 60 条文本；双击条目把内容写回剪贴板。
历史保存在 config/clipboard.json，退出后仍在。
"""
from __future__ import annotations

import json
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

MAX_ITEMS = 60


def _store_path() -> Path:
    import app_paths
    return Path(app_paths.config_dir()) / "clipboard.json"


def _load() -> list[str]:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
        return [str(x) for x in data if str(x).strip()][:MAX_ITEMS]
    except Exception:
        return []


def _save(items: list[str]) -> None:
    try:
        _store_path().write_text(json.dumps(items[:MAX_ITEMS], ensure_ascii=False, indent=1),
                                  encoding="utf-8")
    except Exception:
        pass


def main() -> int:
    root = tk.Tk()
    root.title("剪贴板历史")
    root.geometry("420x360")
    root.minsize(320, 240)

    items = _load()
    frame = ttk.Frame(root, padding=6)
    frame.pack(fill="both", expand=True)

    lb = tk.Listbox(frame, font=("Microsoft YaHei", 9))
    sb = ttk.Scrollbar(frame, orient="vertical", command=lb.yview)
    lb.configure(yscrollcommand=sb.set)
    lb.pack(side="left", fill="both", expand=True)
    sb.pack(side="right", fill="y")

    def refresh(select: int = 0) -> None:
        lb.delete(0, "end")
        for it in items:
            lb.insert("end", it.replace("\r", " ").replace("\n", " ")[:120])
        if items:
            lb.selection_clear(0, "end")
            idx = max(0, min(select, len(items) - 1))
            lb.selection_set(idx)
            lb.see(idx)

    def copy_back(_event=None) -> None:
        sel = lb.curselection()
        if not sel:
            return
        try:
            root.clipboard_clear()
            root.clipboard_append(items[sel[0]])
        except Exception as exc:
            messagebox.showerror("剪贴板历史", f"写回剪贴板失败：{exc}", parent=root)

    def remove_sel() -> None:
        sel = lb.curselection()
        if not sel:
            return
        del items[sel[0]]
        _save(items)
        refresh(sel[0])

    def clear_all() -> None:
        if items and messagebox.askyesno("剪贴板历史", "清空全部历史？", parent=root):
            items.clear()
            _save(items)
            refresh()

    bar = ttk.Frame(root, padding=(6, 0, 6, 6))
    bar.pack(fill="x")
    ttk.Button(bar, text="复制回剪贴板", command=copy_back).pack(side="left")
    ttk.Button(bar, text="删除选中", command=remove_sel).pack(side="left", padx=4)
    ttk.Button(bar, text="清空", command=clear_all).pack(side="right")

    lb.bind("<Double-Button-1>", copy_back)
    refresh()

    # 采集由桌面助手后台线程负责（窗口关着也在记），这里只盯文件变化。
    seen = {"mtime": None, "n": len(items)}

    def poll() -> None:
        try:
            mt = _store_path().stat().st_mtime
        except Exception:
            mt = None
        if mt != seen["mtime"]:
            seen["mtime"] = mt
            fresh = _load()
            if fresh != items:
                sel = lb.curselection()
                keep = sel[0] if sel else 0
                items[:] = fresh
                refresh(keep)
        root.after(1000, poll)

    root.after(1000, poll)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())