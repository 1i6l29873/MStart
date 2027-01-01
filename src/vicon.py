# -*- coding: utf-8 -*-
"""原版「音速启动」VIcon 图标库（VIcon.idx + VIcon.VDB）解析器。

格式（实测 453 条，全部可无损还原）：

``VIcon.idx``  GBK 文本，CRLF 分行，每行::

    <数字ID><图标名>|<偏移>

    例如 ``2547Explorer1|3``、``27629981QQProtect0|10243``
    —— ID 是变长十进制，图标名以非数字字符开头，所以用正则
    ``^(\\d+)(\\D.*)\\|(\\d+)$`` 就能无歧义切开。

``VIcon.VDB``  偏移处开始是该图标的像素数据，**平面式 RGBA**：
    4 个平面依次为 **A、R、G、B**，每个平面 ``side × side`` 字节。

    记录长度由相邻偏移之差决定：
      1024 字节 → 16×16（每平面 256 字节）
      4096 字节 → 32×32（每平面 1024 字节）

    命名约定：``Name0`` 是 32×32，``Name1`` 是 16×16
    （如 ``liebao0``=4096 / ``liebao1``=1024）。

    文件开头有 3 字节头，所以第一条记录的偏移是 3。

原版运行时会以独占方式打开 VIcon.VDB，因此这里提供共享读兜底：
普通 ``open`` 失败时用 Win32 ``CreateFileW`` + ``FILE_SHARE_*`` 再试一次。
"""
from __future__ import annotations

import re
import sys
import time
from pathlib import Path

import app_paths

IDX_RE = re.compile(r"^(\d+)(\D.*)\|(\d+)$")
FILE_IDX = "VIcon.idx"
FILE_VDB = "VIcon.VDB"


def _read_bytes(path: Path) -> bytes | None:
    """读文件；被别的进程独占时退回 Win32 共享读。"""
    try:
        return path.read_bytes()
    except OSError:
        pass
    try:
        import ctypes
        from ctypes import wintypes

        GENERIC_READ = 0x80000000
        FILE_SHARE_ALL = 0x7
        OPEN_EXISTING = 3
        FILE_ATTRIBUTE_NORMAL = 0x80
        INVALID_HANDLE = ctypes.c_void_p(-1).value

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.LPVOID, wintypes.DWORD, wintypes.DWORD,
                                    wintypes.HANDLE]
        k32.ReadFile.argtypes = [wintypes.HANDLE, wintypes.LPVOID, wintypes.DWORD,
                                 ctypes.POINTER(wintypes.DWORD), wintypes.LPVOID]
        h = k32.CreateFileW(str(path), GENERIC_READ, FILE_SHARE_ALL, None,
                            OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None)
        if not h or int(h) == INVALID_HANDLE:
            return None
        try:
            size = k32.GetFileSize(h, None)
            buf = ctypes.create_string_buffer(size)
            got = wintypes.DWORD(0)
            if not k32.ReadFile(h, buf, size, ctypes.byref(got), None):
                return None
            return buf.raw[: got.value]
        finally:
            k32.CloseHandle(h)
    except Exception:
        return None


def _own_dir() -> Path:
    """复刻版自己的目录（打包后是 exe 所在目录）。"""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).resolve().parent.parent


def cache_dir(app_dir: Path | str | None = None) -> Path | None:
    """图标库缓存目录：<复刻版目录>/config/vicon。

    原版 VStart.exe 常驻运行时会把 VIcon.VDB 独占打开，复刻版读不到。
    所以第一次成功读到时就复制一份到自己的 config 下，之后优先用副本。
    注意：缓存永远写在复刻版自己的目录，不写进原版安装目录。
    """
    try:
        d = _own_dir() / "config" / "vicon"
        d.mkdir(parents=True, exist_ok=True)
        return d
    except OSError:
        return None


def _has_pair(d: Path) -> bool:
    try:
        return (d / FILE_IDX).is_file() and (d / FILE_VDB).is_file()
    except OSError:
        return False


def find_library(app_dir: Path | str | None = None) -> Path | None:
    """找到含 VIcon.idx + VIcon.VDB 的目录（缓存副本优先）。"""
    cands: list[Path] = []
    cached = cache_dir(app_dir)
    if cached is not None:
        cands.append(cached)
    if app_dir:
        cands.append(Path(app_dir))
    original = app_paths.original_dir()
    if original is not None:
        cands.append(original)
    for d in cands:
        try:
            if _has_pair(d):
                return d
        except OSError:
            continue
    return None


class VIconLibrary:
    """VIcon 图标库：按名字取图标，返回 PIL RGBA 图像。"""

    def __init__(self, root: Path | str):
        self.root = Path(root)
        self.entries: list[tuple[str, str, int, int]] = []  # (id, name, offset, size)
        self.error: str | None = None
        self._vdb: bytes | None = None
        self._by_name: dict[str, tuple[int, int]] = {}
        self._cache: dict[str, object] = {}
        self._load()

    # ---------- 解析 ----------
    def _load(self) -> None:
        idx_raw = _read_bytes(self.root / FILE_IDX)
        if idx_raw is None:
            self.error = "读不到 VIcon.idx（文件被独占）"
            return
        self._vdb = _read_bytes(self.root / FILE_VDB)
        if self._vdb is None:
            self.error = "读不到 VIcon.VDB（文件被独占）"
            return

        text = idx_raw.decode("gbk", errors="replace")
        rows: list[tuple[str, str, int]] = []
        for line in text.replace("\r\n", "\n").split("\n"):
            line = line.strip()
            if not line:
                continue
            m = IDX_RE.match(line)
            if not m:
                continue
            rows.append((m.group(1), m.group(2), int(m.group(3))))

        offsets = sorted({r[2] for r in rows})
        nxt = {o: (offsets[i + 1] if i + 1 < len(offsets) else len(self._vdb))
               for i, o in enumerate(offsets)}
        for rid, name, off in rows:
            size = nxt[off] - off
            if size <= 0:
                continue
            self.entries.append((rid, name, off, size))
            # 同名以先出现的为准
            self._by_name.setdefault(name.lower(), (off, size))
        self.entries.sort(key=lambda e: e[2])

    # ---------- 查询 ----------
    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.entries)

    def names(self) -> list[str]:
        return [e[1] for e in self.entries]

    def resolve(self, name: str) -> str | None:
        """按名字找最接近的一条（大小写不敏感，支持省略 0/1 后缀）。"""
        key = (name or "").strip().lower()
        if not key:
            return None
        if key in self._by_name:
            return key
        # 省略后缀时优先 16×16 的 Name1
        for suffix in ("1", "0"):
            if key + suffix in self._by_name:
                return key + suffix
        # 前缀匹配
        for n in self._by_name:
            if n.startswith(key):
                return n
        return None

    def size_of(self, name: str) -> int:
        hit = self.resolve(name)
        if not hit:
            return 0
        return self._by_name[hit][1]

    def image(self, name: str):
        """返回 PIL RGBA 图像（16×16 或 32×32），失败返回 None。"""
        hit = self.resolve(name)
        if not hit:
            return None
        if hit in self._cache:
            return self._cache[hit]
        off, size = self._by_name[hit]
        im = self._decode(off, size)
        self._cache[hit] = im
        return im

    def _decode(self, off: int, size: int):
        try:
            from PIL import Image
        except Exception:
            return None
        side = 16 if size < 2048 else 32
        n = side * side
        if off + 4 * n > len(self._vdb or b""):
            return None
        planes = [self._vdb[off + k * n: off + (k + 1) * n] for k in range(4)]
        a, r, g, b = planes
        raw = bytearray(4 * n)
        raw[0::4] = r
        raw[1::4] = g
        raw[2::4] = b
        raw[3::4] = a
        return Image.frombytes("RGBA", (side, side), bytes(raw))

    def to_ico(self, name: str, dst: Path) -> Path | None:
        """把库里的图标导出成 .ico（含 16/32 两种尺寸，尽量贴近原版）。"""
        im = self.image(name)
        if im is None:
            return None
        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            im.save(dst, format="ICO",
                    sizes=[(16, 16), (32, 32), (48, 48)])
            return dst
        except Exception:
            try:
                im.save(dst, format="PNG")
                return dst
            except Exception:
                return None


_lib_cache: dict[str, VIconLibrary | None] = {}
_failed_at: dict[str, float] = {}
# 读取失败（原版独占 VIcon.VDB）后过多久重试；期间复用上次的失败实例，
# 避免每次取图标都重读 800 KB 的索引。
FAIL_RETRY_SEC = 30.0


def get_library(app_dir: Path | str | None = None) -> VIconLibrary | None:
    """按目录缓存图标库实例（解析 800 KB 只需几毫秒，但避免反复读盘）。

    ``ok=False`` 的实例只做短期缓存：原版常驻时会独占 VIcon.VDB，
    永久缓存失败会导致整个会话都拿不到图标。
    """
    root = find_library(app_dir)
    if root is None:
        return None
    key = str(root).lower()
    now = time.monotonic()
    cached = _lib_cache.get(key)
    if cached is not None and cached.ok:
        return cached
    if cached is not None and now - _failed_at.get(key, 0.0) < FAIL_RETRY_SEC:
        return cached
    lib = VIconLibrary(root)
    _lib_cache[key] = lib
    if not lib.ok:
        _failed_at[key] = now
        return lib
    # 读成功且还不是缓存副本时，复制一份备用
    cd = cache_dir(app_dir)
    if cd is not None and root.resolve() != cd.resolve():
        try:
            if not _has_pair(cd):
                import shutil
                shutil.copy2(root / FILE_IDX, cd / FILE_IDX)
                shutil.copy2(root / FILE_VDB, cd / FILE_VDB)
        except OSError:
            pass
    return lib
