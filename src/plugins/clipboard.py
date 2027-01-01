# -*- coding: utf-8 -*-
"""剪贴板历史（内置小程序）。

文本、图片、复制的文件三种都能记：采集由桌面助手的后台线程负责（窗口关着
也在记），这里只负责展示、预览和回写回剪贴板。

历史保存在 config/clipboard.json；图片另存 config/clipboard_img/*.png。
"""
from __future__ import annotations

import base64
import ctypes
import io
import json
import os
import time
import tkinter as tk
from pathlib import Path
from tkinter import messagebox, ttk

MAX_ITEMS = 60
CF_UNICODETEXT = 13
CF_DIB = 8
CF_HDROP = 15

KIND_NAME = {"text": "文本", "image": "图片", "files": "文件"}


# ---------------------------------------------------------------- 存储
def _config_dir() -> Path:
    try:
        import app_paths
        return Path(app_paths.config_dir())
    except Exception:                              # noqa: BLE001
        base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
        return Path(base) / "MStart" / "config"


def _store_path() -> Path:
    return _config_dir() / "clipboard.json"


def _img_dir() -> Path:
    return _config_dir() / "clipboard_img"


def _ignore_path() -> Path:
    return _config_dir() / "clipboard_ignore.txt"


def _load() -> list:
    try:
        data = json.loads(_store_path().read_text(encoding="utf-8"))
    except Exception:                              # noqa: BLE001
        return []
    if not isinstance(data, list):
        return []
    out = []
    for x in data:
        if isinstance(x, str):
            if x.strip():
                out.append({"kind": "text", "text": x})
        elif isinstance(x, dict):
            kind = str(x.get("kind") or "text")
            if kind == "text" and not str(x.get("text") or "").strip():
                continue
            if kind == "image" and not x.get("file"):
                continue
            if kind == "files" and not x.get("paths"):
                continue
            out.append(x)
    return out[:MAX_ITEMS]


def _save(items: list) -> None:
    try:
        p = _store_path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(items[:MAX_ITEMS], ensure_ascii=False, indent=1),
                       encoding="utf-8")
        os.replace(str(tmp), str(p))
    except Exception:                              # noqa: BLE001
        pass


def _key(item: dict) -> str:
    kind = str(item.get("kind") or "text")
    if kind == "image":
        return "img:" + str(item.get("hash") or item.get("file") or "")
    if kind == "files":
        return "files:" + "\n".join(str(p) for p in (item.get("paths") or []))
    return "text:" + str(item.get("text") or "")


# ---------------------------------------------------------------- 写回剪贴板
def _put_bytes(fmt: int, data: bytes) -> bool:
    """把一段字节按指定剪贴板格式放进去（所有权交给系统，失败自己回收）。"""
    u = ctypes.windll.user32
    k = ctypes.windll.kernel32
    k.GlobalAlloc.restype = ctypes.c_void_p
    k.GlobalLock.restype = ctypes.c_void_p
    k.GlobalFree.argtypes = [ctypes.c_void_p]
    u.SetClipboardData.restype = ctypes.c_void_p
    u.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]
    if not u.OpenClipboard(None):
        return False
    try:
        u.EmptyClipboard()
        size = len(data)
        handle = k.GlobalAlloc(0x0042, size)        # GMEM_MOVEABLE | GMEM_ZEROINIT
        if not handle:
            return False
        ptr = k.GlobalLock(ctypes.c_void_p(handle))
        if not ptr:
            k.GlobalFree(ctypes.c_void_p(handle))
            return False
        try:
            ctypes.memmove(ptr, data, size)
        finally:
            k.GlobalUnlock(ctypes.c_void_p(handle))
        if not u.SetClipboardData(fmt, ctypes.c_void_p(handle)):
            k.GlobalFree(ctypes.c_void_p(handle))
            return False
        return True
    finally:
        u.CloseClipboard()


def _put_text(text: str) -> bool:
    return _put_bytes(CF_UNICODETEXT, text.encode("utf-16-le") + b"\x00\x00")


def _put_files(paths: list) -> bool:
    if not paths:
        return False
    # DROPFILES: pFiles=20, pt=(0,0), fNC=0, fWide=1，后面跟 UTF-16LE 路径 + 双 null
    head = (20).to_bytes(4, "little") + b"\x00" * 12 + (1).to_bytes(4, "little")
    body = "\x00".join(str(p) for p in paths) + "\x00\x00"
    return _put_bytes(CF_HDROP, head + body.encode("utf-16-le"))


def _put_image(png: Path) -> bool:
    """PNG → 24 位 DIB → CF_DIB（大多数程序认这个格式）。"""
    try:
        from PIL import Image
        img = Image.open(str(png))
        img.load()
    except Exception:                              # noqa: BLE001
        return False
    try:
        if img.mode in ("RGBA", "LA") or (img.mode == "P"
                                         and "transparency" in img.info):
            img = img.convert("RGBA")
            flat = Image.new("RGB", img.size, (255, 255, 255))
            flat.paste(img, mask=img.split()[-1])
            img = flat
        elif img.mode != "RGB":
            img = img.convert("RGB")
        buf = io.BytesIO()
        img.save(buf, "BMP")
        dib = buf.getvalue()[14:]                  # 去掉 14 字节 BMP 文件头
    except Exception:                              # noqa: BLE001
        return False
    return _put_bytes(CF_DIB, dib)


def _mark_ignored(item: dict) -> None:
    """告诉后台采集：这条是刚写回去的，别当成新内容再收一遍。"""
    try:
        _ignore_path().write_text(_key(item), encoding="utf-8")
    except OSError:
        pass


# ---------------------------------------------------------------- 界面
def _row_text(item: dict) -> tuple:
    kind = str(item.get("kind") or "text")
    if kind == "image":
        w, h = item.get("w") or 0, item.get("h") or 0
        size = int(item.get("size") or 0)
        txt = "%d×%d   %s" % (w, h, _fmt_size(size))
    elif kind == "files":
        paths = [str(p) for p in (item.get("paths") or [])]
        names = ", ".join(Path(p).name or p for p in paths[:3])
        more = "" if len(paths) <= 3 else " 等 %d 个" % len(paths)
        txt = "%d 个：%s%s" % (len(paths), names, more)
    else:
        txt = str(item.get("text") or "")
    return KIND_NAME.get(kind, kind), txt.replace("\r", " ").replace("\n", " ")[:160]


def _fmt_size(n: int) -> str:
    if n >= 1024 * 1024:
        return "%.1f MB" % (n / 1048576.0)
    if n >= 1024:
        return "%d KB" % (n // 1024)
    return "%d B" % n


def main() -> int:
    root = tk.Tk()
    root.title("剪贴板历史")
    root.geometry("720x560")
    root.minsize(560, 420)

    items = _load()
    status = tk.StringVar(value="共 %d 条" % len(items))

    # ---- 列表
    top = ttk.Frame(root, padding=(8, 8, 8, 0))
    top.pack(fill="both", expand=True)

    cols = ("no", "kind", "content")
    tree = ttk.Treeview(top, columns=cols, show="headings", height=12)
    tree.heading("no", text="#")
    tree.heading("kind", text="类型")
    tree.heading("content", text="内容")
    tree.column("no", width=34, anchor="center", stretch=False)
    tree.column("kind", width=56, anchor="center", stretch=False)
    tree.column("content", width=470, anchor="w", stretch=True)
    tsb = ttk.Scrollbar(top, orient="vertical", command=tree.yview)
    tree.configure(yscrollcommand=tsb.set)
    tree.pack(side="left", fill="both", expand=True)
    tsb.pack(side="right", fill="y")

    # ---- 预览
    pv = ttk.LabelFrame(root, text="预览", padding=6)
    pv.pack(fill="both", expand=True, padx=8, pady=(6, 0))

    text_view = tk.Text(pv, height=6, wrap="word", font=("Microsoft YaHei", 9),
                        state="disabled", relief="flat", bg="#fbfbfb")
    img_view = tk.Label(pv, text="", anchor="center", bg="#fbfbfb")
    file_view = tk.Label(pv, text="", anchor="nw", justify="left", bg="#fbfbfb",
                         font=("Microsoft YaHei", 9))
    for w in (text_view, img_view, file_view):
        w.pack_forget()

    _photo = {"img": None}                          # 必须留住引用，否则图不显示

    def show_preview(item: dict) -> None:
        text_view.pack_forget()
        img_view.pack_forget()
        file_view.pack_forget()
        _photo["img"] = None
        if not item:
            return
        kind = str(item.get("kind") or "text")
        if kind == "text":
            text_view.configure(state="normal")
            text_view.delete("1.0", "end")
            text_view.insert("1.0", str(item.get("text") or ""))
            text_view.configure(state="disabled")
            text_view.pack(fill="both", expand=True)
        elif kind == "image":
            path = _img_dir() / str(item.get("file") or "")
            photo = _thumb(path, (300, 200))
            if photo is None:
                img_view.configure(text="（图片文件不在了，无法预览）", image="")
            else:
                _photo["img"] = photo
                img_view.configure(text="", image=photo)
            img_view.pack(fill="both", expand=True)
        else:
            paths = [str(p) for p in (item.get("paths") or [])]
            file_view.configure(text="\n".join(paths[:12]) or "（空）")
            file_view.pack(fill="both", expand=True, anchor="w")

    def _thumb(path: Path, box: tuple):
        try:
            from PIL import Image
            img = Image.open(str(path))
            img.thumbnail(box)
            buf = io.BytesIO()
            if img.mode not in ("RGB", "RGBA"):
                img = img.convert("RGBA" if "A" in img.mode else "RGB")
            img.save(buf, "PNG")
            data = base64.b64encode(buf.getvalue())
            return tk.PhotoImage(data=data)
        except Exception:                          # noqa: BLE001
            return None

    # ---- 刷新
    def current_item():
        sel = tree.selection()
        if not sel:
            return None
        try:
            idx = int(sel[0])
        except ValueError:
            return None
        return items[idx] if 0 <= idx < len(items) else None

    def refresh(keep_key: str = "") -> None:
        tree.delete(*tree.get_children())
        for i, it in enumerate(items):
            kind, content = _row_text(it)
            # 前 10 条标上序号，进入窗口后按 1-9 / 0 可直接写回；
            # 第 10 条的快捷键是 0，序号列也写 0，避免看成要按「10」
            no = "0" if i == 9 else (str(i + 1) if i < 9 else "")
            tree.insert("", "end", iid=str(i), values=(no, kind, content))
        status.set("共 %d 条（文本 / 图片 / 文件都会记）；按 1-9、0 可直接写回前 10 条"
                   % len(items))
        if not items:
            show_preview({})
            return
        target = 0
        if keep_key:
            for i, it in enumerate(items):
                if _key(it) == keep_key:
                    target = i
                    break
        iid = str(target)
        if tree.exists(iid):
            tree.selection_set(iid)
            tree.see(iid)
            show_preview(items[target])

    def on_select(_event=None):
        show_preview(current_item())

    # ---- 动作
    def copy_back(_event=None) -> None:
        item = current_item()
        if not item:
            return
        kind = str(item.get("kind") or "text")
        ok = False
        if kind == "text":
            ok = _put_text(str(item.get("text") or ""))
        elif kind == "image":
            ok = _put_image(_img_dir() / str(item.get("file") or ""))
        else:
            ok = _put_files([str(p) for p in (item.get("paths") or [])])
        if ok:
            _mark_ignored(item)
            status.set("已写回剪贴板：%s" % KIND_NAME.get(kind, kind))
        else:
            messagebox.showerror("剪贴板历史",
                                 "写回剪贴板失败（剪贴板可能正被别的程序占用）",
                                 parent=root)

    def remove_sel() -> None:
        item = current_item()
        if not item:
            return
        key = _key(item)
        if str(item.get("kind")) == "image":
            try:
                (_img_dir() / str(item.get("file") or "")).unlink()
            except OSError:
                pass
        items[:] = [x for x in items if _key(x) != key]
        _save(items)
        refresh()

    def clear_all() -> None:
        if not items:
            return
        if not messagebox.askyesno("剪贴板历史", "清空全部历史？图片文件也会删掉。",
                                   parent=root):
            return
        for it in items:
            if str(it.get("kind")) == "image":
                try:
                    (_img_dir() / str(it.get("file") or "")).unlink()
                except OSError:
                    pass
        items.clear()
        _save(items)
        refresh()

    def open_image() -> None:
        item = current_item()
        if not item or str(item.get("kind")) != "image":
            return
        path = _img_dir() / str(item.get("file") or "")
        if not path.exists():
            messagebox.showinfo("剪贴板历史", "图片文件不在了。", parent=root)
            return
        try:
            os.startfile(str(path))
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror("剪贴板历史", "打开失败：%s" % exc, parent=root)

    bar = ttk.Frame(root, padding=(8, 6, 8, 8))
    bar.pack(fill="x")
    ttk.Button(bar, text="写回剪贴板", command=copy_back).pack(side="left")
    ttk.Button(bar, text="删除选中", command=remove_sel).pack(side="left", padx=4)
    ttk.Button(bar, text="打开图片", command=open_image).pack(side="left", padx=4)
    ttk.Button(bar, text="清空", command=clear_all).pack(side="right")
    ttk.Label(bar, textvariable=status, foreground="#666666").pack(side="left", padx=10)

    tree.bind("<<TreeviewSelect>>", on_select)
    tree.bind("<Double-Button-1>", copy_back)
    tree.bind("<Delete>", lambda e: remove_sel())

    def digit_pick(event):
        """进入窗口后按 1-9、0 直接写回第 1-10 条。"""
        ch = event.char
        if len(ch) != 1 or ch not in "1234567890":
            return None
        idx = 9 if ch == "0" else int(ch) - 1
        if idx >= len(items) or not tree.exists(str(idx)):
            return "break"
        tree.selection_set(str(idx))
        tree.see(str(idx))
        show_preview(items[idx])
        copy_back()
        return "break"

    root.bind("<Key>", digit_pick)
    tree.bind("<Key>", digit_pick, add="+")

    refresh()

    # 采集在桌面助手那边跑，这里只盯文件变化
    seen = {"mtime": None}

    def poll() -> None:
        try:
            mt = _store_path().stat().st_mtime
        except Exception:                          # noqa: BLE001
            mt = None
        if mt != seen["mtime"]:
            seen["mtime"] = mt
            fresh = _load()
            if [_key(x) for x in fresh] != [_key(x) for x in items]:
                keep = _key(current_item()) if current_item() else ""
                items[:] = fresh
                refresh(keep)
        root.after(1000, poll)

    root.after(1000, poll)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())