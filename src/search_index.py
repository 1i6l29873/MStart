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
        # 文件名拼音首字母表（与 paths 等长，纯英文文件名为空串）。
        # 只在用户输入纯字母查询时按需后台构建，构建前/中就退化成普通匹配。
        self.py_initials: list[str] = []
        self.pinyin_building = False
        self._py_done = False
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None

    def _set(self, paths: list[str]) -> None:
        names = [p.rsplit("\\", 1)[-1].lower() for p in paths]
        with self._lock:
            self.paths = paths
            self.lower = [p.lower() for p in paths]
            self.names = names

    def _publish(self, paths: list[str], lower: list[str], names: list[str]) -> None:
        """直接发布算好的三张表（调用方增量维护，避免每次整表重算）。"""
        with self._lock:
            self.paths = paths
            self.lower = lower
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
        # 旧条目的小写路径/文件名只算一次；以前每走完一个根目录就把
        # 全部路径（含 10 万级旧条目）重新 lower() + rsplit() 一遍，
        # 8 个根目录就是 8 次全表重算，重建索引时白烧上秒 CPU。
        prev_low = [p.lower() for p in prev]
        prev_names = [p.rsplit("\\", 1)[-1].lower() for p in prev]
        collected: list[str] = []
        all_paths: list[str] = []
        all_lower: list[str] = []
        all_names: list[str] = []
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
                    all_lower.append(k)
                    all_names.append(p.rsplit("\\", 1)[-1].lower())
                done = len(collected)
                if keep_existing:
                    # 重建期间旧条目继续顶着（Everything 也是这样），
                    # 新扫到的逐步并入
                    extra = [j for j, low in enumerate(prev_low) if low not in seen]
                    self._publish(
                        all_paths + [prev[j] for j in extra],
                        all_lower + [prev_low[j] for j in extra],
                        all_names + [prev_names[j] for j in extra],
                    )
                else:
                    self._publish(list(all_paths), list(all_lower), list(all_names))
                if len(collected) >= MAX_ENTRIES:
                    break
            self.built_at = time.time()
            # 扫完了，用全新结果替换掉旧条目
            self._publish(all_paths, all_lower, all_names)
            self.save()
        finally:
            self.progress = 1.0
            self.building = False

    # ---------- 拼音首字母 ----------
    def ensure_pinyin(self) -> None:
        """按需在后台建「文件名 → 拼音首字母」表（只算含中文的文件名）。"""
        if self._py_done or self.pinyin_building:
            return
        try:
            from pypinyin import lazy_pinyin
        except Exception:
            self._py_done = True
            return
        if not self.names:
            return
        self.pinyin_building = True
        threading.Thread(target=self._build_pinyin, args=(lazy_pinyin,),
                         name="pinyin-index", daemon=True).start()

    def _build_pinyin(self, lazy_pinyin) -> None:
        try:
            with self._lock:
                names = list(self.names)
            out: list[str] = []
            cache: dict[str, str] = {}
            for nm in names:
                if nm.isascii():
                    out.append("")
                    continue
                stem = nm.rsplit(".", 1)[0] if "." in nm else nm
                got = cache.get(stem)
                if got is None:
                    try:
                        parts = lazy_pinyin(stem)
                        got = "".join(p[0] for p in parts if p).lower()
                    except Exception:
                        got = ""
                    cache[stem] = got
                out.append(got)
            with self._lock:
                self.py_initials = out
        finally:
            self.pinyin_building = False
            self._py_done = True

    def _pinyin_matches(self, q: str, limit: int) -> list[str]:
        self.ensure_pinyin()
        with self._lock:
            paths, py = self.paths, self.py_initials
        if not py or len(py) != len(paths):
            return []
        out: list[str] = []
        for p, ini in zip(paths, py):
            if ini and ini.startswith(q):
                out.append(p)
                if len(out) >= limit * 3:
                    break
        out.sort(key=lambda s: (len(s), s.lower()))
        return out[:limit]

    # ---------- 搜索 ----------
    def search(self, query: str, limit: int = 80) -> list[str]:
        q = query.strip().lower()
        if not q:
            return []
        path_mode = ("\\" in q) or ("/" in q)
        with self._lock:
            paths, lower, names = self.paths, self.lower, self.names
        cap = limit * 3
        if path_mode:
            b2: list[str] = []
            for p, low in zip(paths, lower):
                if q in low:
                    b2.append(p)
                    if len(b2) >= cap:
                        break
            b2.sort(key=lambda s: (len(s), s.lower()))
            return b2[:limit]
        # 第一遍只扫文件名（绝大多数命中在这里）。以前每个不命中文件名的条目
        # 还要再对完整路径做一次子串查找，10 万条就是 10 万次多余的查找；
        # 现在拆成两遍：文件名没凑够 limit 条时才回头扫完整路径。
        # 注意：精确匹配（b0）优先级最高，前缀/包含凑够 cap 条也不能提前结束扫描，
        # 否则排在后面的精确同名文件会被丢掉；只有精确匹配已凑满 limit 条才提前返回。
        b0: list[str] = []
        b1: list[str] = []
        b2 = []
        for p, name in zip(paths, names):
            if name == q:
                b0.append(p)
                if len(b0) >= limit:
                    break
            elif q in name:
                if name.startswith(q):
                    if len(b1) < cap:
                        b1.append(p)
                elif len(b2) < cap:
                    b2.append(p)
        out: list[str] = []
        for b in (b0, b1, b2):
            b.sort(key=lambda s: (len(s), s.lower()))
            out.extend(b)
        if len(out) < limit:
            b3: list[str] = []
            for p, low, name in zip(paths, lower, names):
                if q not in name and q in low:
                    b3.append(p)
            b3.sort(key=lambda s: (len(s), s.lower()))
            out.extend(b3)
        # 拼音首字母：wyy → 网易云（仅纯字母短查询，避免拖慢普通搜索）
        if len(out) < limit and 2 <= len(q) <= 12 and q.isascii() and q.isalpha():
            seen = {p.lower() for p in out}
            for p in self._pinyin_matches(q, limit):
                if p.lower() not in seen:
                    out.append(p)
                    seen.add(p.lower())
                    if len(out) >= limit:
                        break
        return out[:limit]
