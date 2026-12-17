# -*- coding: utf-8 -*-
"""GitHub 一键访问（原生实现）。

替代 Plugins\\GitHub一键访问\\GitHub一键访问.exe：原版只按 HTTP 状态码判线路，
kkgithub.com 已经停服（返回 200 的“网站维护中”页面）却被判成最快，于是点开就是维护页。

这里改成「状态码 + 正文校验」双重判定：
  - 必须拿到 200；
  - 正文里要出现 GitHub 的真实内容特征（trending 页面结构 / github 字样）；
  - 正文里不能出现「网站维护」「暂停访问」「停止服务」这类停服提示。
检测完自动用最快线路打开；也可以双击某行改用指定线路。
"""
from __future__ import annotations

import json
import os
import threading
import time
import tkinter as tk
from tkinter import messagebox, ttk
from urllib.parse import quote
from urllib.request import Request, urlopen

APP_NAME = "GitHub 一键访问"
PROBE_PATH = "/trending"
TIMEOUT = 6

# (显示名, 类型, 站点根, 代理前缀)
# 只放“能整站浏览”的线路：gh-proxy / ghfast / gitmirror 这类是文件下载代理，
# 拿它开网页会直接 404，旧版把这类混进来才导致"一键访问"经常打开坏页面。
SITES = [
    ("github.com", "官方", "https://github.com", ""),
    ("kkgithub.com", "整站镜像", "https://kkgithub.com", ""),
    ("bgithub.xyz", "整站镜像", "https://bgithub.xyz", ""),
]

BAD_WORDS = ("网站维护", "暂停访问", "停止服务", "暂时停止", "域名已过期", "已停止")

_last_ok_file = os.path.join(
    os.environ.get("LOCALAPPDATA", os.path.expanduser("~")),
    "GitHubOneKey", "last_ok.json")


def build_url(site, path="/", rest=""):
    name, kind, root, prefix = site
    if prefix:
        return prefix + root + path + rest
    return root + path + rest


def probe(site):
    """返回 (ok, ms, 说明)。"""
    url = build_url(site, PROBE_PATH)
    t0 = time.time()
    try:
        req = Request(url, headers={
            "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/120.0 Safari/537.36"),
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
        })
        with urlopen(req, timeout=TIMEOUT) as resp:
            code = getattr(resp, "status", 200)
            body = resp.read(200000).decode("utf-8", "ignore")
        ms = int((time.time() - t0) * 1000)
    except Exception as exc:  # noqa: BLE001
        return False, int((time.time() - t0) * 1000), _short_err(exc)

    if code != 200:
        return False, ms, "HTTP %d" % code
    low = body.lower()
    for w in BAD_WORDS:
        if w in body:
            return False, ms, "已停服：%s" % w
    if "github" not in low:
        return False, ms, "返回的不是 GitHub 页面"
    if "trending" not in low and "repositories" not in low:
        return False, ms, "页面内容异常"
    return True, ms, "可用"


def _short_err(exc):
    text = str(exc)
    if "timed out" in text.lower() or "timeout" in text.lower():
        return "超时"
    if "getaddrinfo" in text.lower() or "name or service" in text.lower():
        return "域名解析失败"
    if "certificate" in text.lower():
        return "证书错误"
    if "tlsv" in text.lower() or "ssl" in text.lower():
        return "连接被拒（TLS）"
    if "refused" in text.lower():
        return "连接被拒绝"
    if "404" in text:
        return "HTTP 404"
    if "403" in text:
        return "HTTP 403"
    return text[:40] or "失败"


def _save_last(name):
    try:
        os.makedirs(os.path.dirname(_last_ok_file), exist_ok=True)
        with open(_last_ok_file, "w", encoding="utf-8") as fh:
            json.dump({"site": name, "time": time.time()}, fh, ensure_ascii=False)
    except OSError:
        pass


def _load_last():
    try:
        with open(_last_ok_file, encoding="utf-8") as fh:
            return (json.load(fh) or {}).get("site")
    except Exception:  # noqa: BLE001
        return None


def open_url(url):
    try:
        os.startfile(url)  # noqa: S606 - Windows 下用默认浏览器
        return True
    except Exception:  # noqa: BLE001
        try:
            os.system('start "" "%s"' % url)
            return True
        except Exception:  # noqa: BLE001
            return False


class App:
    def __init__(self, root):
        self.root = root
        self.results = {}      # name -> (ok, ms, note)
        self.busy = False
        self.auto_opened = False

        root.title(APP_NAME)
        root.geometry("560x360")
        root.minsize(520, 320)
        try:
            root.iconbitmap(default="")
        except Exception:  # noqa: BLE001
            pass

        top = tk.Frame(root, padx=12, pady=10)
        top.pack(fill="x")
        self.tip = tk.Label(top, text="正在测速…", anchor="w", font=("Microsoft YaHei UI", 10))
        self.tip.pack(side="left")

        body = tk.Frame(root, padx=12)
        body.pack(fill="both", expand=True)
        cols = ("site", "kind", "ms", "note")
        self.tree = ttk.Treeview(body, columns=cols, show="headings", height=8)
        for c, t, w in (("site", "线路", 170), ("kind", "类型", 90),
                        ("ms", "耗时", 80), ("note", "状态", 170)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="w" if c != "ms" else "e")
        self.tree.pack(side="left", fill="both", expand=True)
        sb = ttk.Scrollbar(body, orient="vertical", command=self.tree.yview)
        sb.pack(side="right", fill="y")
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.bind("<Double-1>", self._open_selected)
        self.tree.tag_configure("ok", foreground="#0a7d32")
        self.tree.tag_configure("bad", foreground="#999999")

        bar = tk.Frame(root, padx=12, pady=10)
        bar.pack(fill="x")
        self.btn_open = ttk.Button(bar, text="打开最快线路", command=self._open_best)
        self.btn_open.pack(side="left")
        self.btn_re = ttk.Button(bar, text="重新检测", command=lambda: self.start(False))
        self.btn_re.pack(side="left", padx=6)
        self.btn_copy = ttk.Button(bar, text="复制链接", command=self._copy)
        self.btn_copy.pack(side="left")
        ttk.Button(bar, text="关闭", command=root.destroy).pack(side="right")

        for name, kind, _root, _pfx in SITES:
            self.tree.insert("", "end", iid=name, values=(name, kind, "-", "等待检测"))

        self.start(True)

    # ---- 检测 ----
    def start(self, auto):
        if self.busy:
            return
        self.busy = True
        self.auto_opened = not auto
        self.tip.configure(text="正在测速…")
        for name, _k, _r, _p in SITES:
            self.tree.item(name, values=(name, _k, "-", "等待检测"), tags=())
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        results = {}

        def work(site):
            results[site[0]] = probe(site)

        threads = [threading.Thread(target=work, args=(s,), daemon=True) for s in SITES]
        for t in threads:
            t.start()
        # 到点就先把结果画出来：个别线路的 DNS 会卡十几秒，不该让整个窗口干等
        deadline = time.time() + TIMEOUT + 1
        for t in threads:
            t.join(max(0.05, deadline - time.time()))
        snapshot = dict(results)
        try:
            self.root.after(0, lambda: self._show(snapshot))
        except Exception:  # noqa: BLE001
            pass

    def _show(self, results):
        self.results = results
        self.busy = False
        for name, kind, _r, _p in SITES:
            ok, ms, note = results.get(name, (False, 0, "超时"))
            self.tree.item(name, values=(name, kind, "%d ms" % ms if ok else "-", note),
                           tags=("ok" if ok else "bad",))
        avail = [(results[n][1], n) for n, _k, _r, _p in SITES
                 if results.get(n, (False,))[0]]
        if avail:
            avail.sort()
            best = avail[0][1]
            self.tip.configure(text="最快：%s（%d ms），共 %d 条线路可用"
                                    % (best, avail[0][0], len(avail)))
            self.tree.selection_set(best)
            if not self.auto_opened:
                self.auto_opened = True
                self._open_site(best)
        else:
            last = _load_last()
            self.tip.configure(text="全部线路都不通" + ("，可试上次可用的 %s" % last if last else ""))

    # ---- 动作 ----
    def _open_site(self, name):
        site = next((s for s in SITES if s[0] == name), None)
        if not site:
            return
        url = build_url(site)
        if open_url(url):
            _save_last(name)
            self.tip.configure(text="已用 %s 打开 GitHub" % name)
        else:
            messagebox.showwarning(APP_NAME, "无法唤起浏览器。\n%s" % url, parent=self.root)

    def _open_best(self):
        avail = [(self.results[n][1], n) for n, _k, _r, _p in SITES
                 if self.results.get(n, (False,))[0]]
        if not avail:
            messagebox.showinfo(APP_NAME, "还没有可用线路，先点“重新检测”。", parent=self.root)
            return
        avail.sort()
        self._open_site(avail[0][1])

    def _open_selected(self, _evt=None):
        sel = self.tree.selection()
        if not sel:
            return
        name = sel[0]
        if not self.results.get(name, (False,))[0]:
            messagebox.showinfo(APP_NAME, "%s 当前不可用。" % name, parent=self.root)
            return
        self._open_site(name)

    def _copy(self):
        sel = self.tree.selection()
        name = sel[0] if sel else None
        if not name:
            avail = [(self.results[n][1], n) for n, _k, _r, _p in SITES
                     if self.results.get(n, (False,))[0]]
            if not avail:
                return
            avail.sort()
            name = avail[0][1]
        site = next((s for s in SITES if s[0] == name), None)
        if not site:
            return
        url = build_url(site)
        self.root.clipboard_clear()
        self.root.clipboard_append(url)
        self.tip.configure(text="已复制：%s" % url)


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:  # noqa: BLE001
        pass
    App(root)
    root.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())