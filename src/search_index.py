# -*- coding: utf-8 -*-
"""本地文件名索引，给主界面的搜索条用。

Everything 靠 NTFS 的 USN 日志秒级建库，Python 做不到，所以这里退一步：
按「常用位置全量 + 各磁盘前几层」建索引，后台线程跑、结果落盘缓存，
启动时直接读缓存，只在缓存过期时才重建。

索引条目只存路径字符串，搜索就是一次子串扫描（30 万条约 40 ms），
对启动器的搜索框来说完全够用。
"""
from __future__ import annotations

import gzip
import os
import string
import threading
import time
from pathlib import Path

from errlog import swallow as _swallow

CACHE_VERSION = "V3"

# 全量遍历的位置（相对路径，%VAR% 会展开）
FULL_ROOTS = [
    r"%USERPROFILE%\Desktop",
    r"%PUBLIC%\Desktop",
    r"%APPDATA%\Microsoft\Windows\Start Menu",
    r"%PROGRAMDATA%\Microsoft\Windows\Start Menu",
    r"%USERPROFILE%\Documents",
    r"%USERPROFILE%\Downloads",
    r"%ProgramFiles%",
    r"%ProgramFiles(x86)%",
]

# 各磁盘只走到这一层，用来兜住 D:\Tools\xx.exe 这类绿色软件
DRIVE_DEPTH = 4

# 这些目录不进去（体积大且没有搜索价值）
SKIP_DIRS = {
    "$recycle.bin", "system volume information", "node_modules", ".git", ".svn",
    ".hg", "__pycache__", "winsxs", "installer", "$windows.~bt", "$windows.~ws",
    "driverstore", "servicing", "assembly", "temp", "tmp", "cache",
    "packages", "windowsapps", "recovery", "msocache",
}

MAX_ENTRIES = 300_000
CACHE_TTL = 24 * 3600


def _expand(p: str) -> str:
    return os.path.expandvars(os.path.expanduser(p))


def _fixed_drives() -> list[str]:
    out = []
    for ch in string.ascii_uppercase:
        root = f"{ch}:\\"
        try:
            if os.path.exists(root):
                # 只取固定磁盘（3 = DRIVE_FIXED）
                import ctypes
                if ctypes.windll.kernel32.GetDriveTypeW(root) == 3:
                    out.append(root)
        except Exception:
            continue
    return out


def build_plan() -> list[tuple[str, int | None]]:
    """返回 [(根目录, 最大深度或 None 表示不限)]。"""
    plan: list[tuple[str, int | None]] = []
    seen: set[str] = set()
    for r in FULL_ROOTS:
        p = _expand(r)
        if os.path.isdir(p) and p.lower() not in seen:
            seen.add(p.lower())
            plan.append((p, None))
    for d in _fixed_drives():
        if d.lower() not in seen:
            seen.add(d.lower())
            plan.append((d, DRIVE_DEPTH))
    return plan


def _walk(root: str, max_depth: int | None, out: list[str], limit: int) -> None:
    """遍历 root，把文件路径塞进 out，超过 limit 就停。"""
    base_depth = root.rstrip("\\").count("\\")
    stack = [root]
    while stack:
        cur = stack.pop()
        try:
            with os.scandir(cur) as it:
                for e in it:
                    try:
                        name = e.name
                        low = name.lower()
                        if e.is_dir(follow_symlinks=False):
                            if low in SKIP_DIRS or low.startswith("$"):
                                continue
                            if max_depth is not None:
                                if cur.rstrip("\\").count("\\") - base_depth + 1 >= max_depth:
                                    continue
                            stack.append(e.path)
                        else:
                            out.append(e.path)
                            if len(out) >= limit:
                                return
                    except OSError:
                        continue
        except OSError:
            continue


class FileIndex:
    """后台建的本地文件索引。"""

    def __init__(self, cache_file: Path):
        self.cache_file = Path(cache_file)
        self.paths: list[str] = []
        self.lower: list[str] = []
        self.names: list[str] = []
        self.building = False
        self.progress = 0.0
        self.built_at = 0.0
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _set(self, paths: list[str]) -> None:
        names = [p.rsplit("\\", 1)[-1].lower() for p in paths]
        with self._lock:
            self.paths = paths
            self.lower = [p.lower() for p in paths]
            self.names = names

    # ---------- 缓存 ----------
    def load(self) -> bool:
        try:
            if not self.cache_file.exists():
                return False
            with gzip.open(self.cache_file, "rt", encoding="utf-8", errors="replace") as f:
                head = f.readline().strip().split("\t")
                if not head or head[0] != CACHE_VERSION:
                    return False
                self.built_at = float(head[1]) if len(head) > 1 else 0.0
                paths = [ln.rstrip("\n") for ln in f if ln.strip()]
            self._set(paths)
            return True
        except Exception:
            self._set([])
            return False

    def save(self) -> None:
        try:
            self.cache_file.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cache_file.with_suffix(".tmp")
            with gzip.open(tmp, "wt", encoding="utf-8", errors="replace") as f:
                f.write(f"{CACHE_VERSION}\t{self.built_at:.0f}\n")
                for p in self.paths:
                    f.write(p)
                    f.write("\n")
            os.replace(tmp, self.cache_file)
        except Exception as exc:
            _swallow('search_index.save', exc)

    def is_stale(self) -> bool:
        return (time.time() - self.built_at) > CACHE_TTL or not self.paths

    # ---------- 建库 ----------
    def start_build(self, keep_existing: bool = False) -> None:
        if self.building:
            return
        self.building = True
        self._thread = threading.Thread(target=self._build, args=(keep_existing,),
                                        name="file-index", daemon=True)
        self._thread.start()

    def rebuild(self) -> None:
        """用户手动「重建索引」：后台重扫。

        重建期间旧条目继续服务（Everything 也是这样），新扫到的结果逐步并入，
        全量扫完后再用新结果整体替换。
        """
        if self.building:
            return
        self.built_at = 0.0
        self.progress = 0.0
        self.start_build(keep_existing=True)

    def _build(self, keep_existing: bool = False) -> None:
        plan = build_plan()
        prev = list(self.paths) if keep_existing else []
        prev_low = {p.lower() for p in prev}
        collected: list[str] = []
        all_paths: list[str] = []
        seen: set[str] = set()
        done = 0
        try:
            for i, (root, depth) in enumerate(plan):
                self.progress = i / max(1, len(plan))
                _walk(root, depth, collected, MAX_ENTRIES)
                # 每走完一个根目录就刷新一次可搜索集合，
                # 这样启动菜单/桌面建好的那一刻就能搜到东西了
                for p in collected[done:]:
                    k = p.lower()
                    if k in seen:
                        continue
                    seen.add(k)
                    all_paths.append(p)
                done = len(collected)
                self._set(all_paths + [p for p in prev if p.lower() not in seen]
                          if keep_existing else all_paths)
                if len(collected) >= MAX_ENTRIES:
                    break
            self.built_at = time.time()
            self._set(all_paths)      # 扫完了，用全新结果替换掉旧条目
            self.save()
        finally:
            self.progress = 1.0
            self.building = False

    # ---------- 搜索 ----------
    def search(self, query: str, limit: int = 80) -> list[str]:
        q = query.strip().lower()
        if not q:
            return []
        path_mode = ("\\" in q) or ("/" in q)
        with self._lock:
            paths, lower, names = self.paths, self.lower, self.names
        buckets: list[list[str]] = [[], [], [], []]
        if path_mode:
            for p, low in zip(paths, lower):
                if q in low:
                    buckets[2].append(p)
                    if len(buckets[2]) >= limit * 3:
                        break
        else:
            for p, low, name in zip(paths, lower, names):
                if name == q:
                    buckets[0].append(p)
                elif name.startswith(q):
                    buckets[1].append(p)
                elif q in name:
                    buckets[2].append(p)
                elif q in low:
                    buckets[3].append(p)
                if len(buckets[1]) >= limit * 3 and len(buckets[2]) >= limit * 3:
                    break
        out: list[str] = []
        for b in buckets:
            b.sort(key=lambda s: (len(s), s.lower()))
            out.extend(b)
            if len(out) >= limit:
                break
        return out[:limit]
