# -*- coding: utf-8 -*-
"""MStart 插件宿主。

原版“音速启动”的插件是 Plugins 目录下各自独立的 exe（天气预报、万年历、
液晶时钟、壁纸随意换、简易收集面板）。主程序只负责把它们列进插件菜单并启动，
因此复刻版同样直接启动这些 exe，即可获得与原版一致的行为。

如果某个插件 exe 不存在，则回退到复刻版自带的原生 Python 实现
（src/plugins/<key>.py，通过 `MStart --plugin <key>` 启动）。
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass, field
from pathlib import Path

import app_paths

# 原生兜底实现：(key, 显示名)
# 液晶时钟 / 壁纸随意换 已按用户要求下线，不再出现在菜单里
NATIVE_PLUGINS = [
    ("weather", "天气预报"),
    ("calendar", "万年历"),
    ("easy_panel", "简易收集面板"),
    ("clipboard", "剪贴板历史"),
    ("phrases", "快捷短语"),
    ("sysmon", "系统监控"),
    ("clicker", "连点器"),
    ("rename", "批量重命名"),
    ("fileorg", "文件分类"),
    ("screenshot", "截图工具"),
    ("colorpicker", "取色器"),
    ("feiq", "局域网互通"),
    ("desktoplite", "桌面助手"),
    ("github", "GitHub 一键访问"),
    ("lyrics", "歌词下载器"),
    ("phone", "手机互传"),
]

# 按用户要求下线的插件（目录名/显示名小写）。原版安装目录里还有副本，
# 只删复刻版自己的目录不够，这里在发现阶段统一过滤掉。
# 原版把插件做成 WebApp 容器（Plugins\webapp1\webapp1.exe）这类：
# 它没有原版主程序的本地服务就只是个空窗口，导入过来只会多一行点开没反应的
# 空白项，所以整类放弃导入。
UNSUPPORTED_PREFIX = ("webapp", "web_")

HIDDEN_PLUGINS = {
    "lcdclock", "lcd_clock", "液晶时钟",
    "slideshow", "壁纸随意换",
}

# 强制用原生实现覆盖原版 exe 的插件：
#   myweather —— 原版服务器早就停了
#   github一键访问 —— 原版只按 HTTP 状态判线路，把已停服的 kkgithub.com 当最快
NATIVE_OVERRIDE = {"myweather", "weather", "github一键访问", "github"}

# 这些插件不管目录里放的是什么 exe 都走原生实现。
# GitHub一键访问.exe 是个 10MB 的第三方包（体积判定会被当成“我们自己打的”），
# 但它的线路判定有缺陷，必须顶掉。
# 万年历原版是个 VB6 小 exe，功能只有翻月看农历，已用原生实现整体替换。
NATIVE_ALWAYS = {"github一键访问", "github", "万年历", "calendar"}

# 插件目录名 -> 原生 key，用于 exe 缺失时回退
FOLDER_TO_NATIVE = {
    "myweather": "weather",
    "weather": "weather",
    "万年历": "calendar",
    "calendar": "calendar",
    "lcdclock": "lcd_clock",
    "lcd_clock": "lcd_clock",
    "slideshow": "slideshow",
    "easypanel": "easy_panel",
    "easy_panel": "easy_panel",
    "github一键访问": "github",
    "github": "github",
}


@dataclass
class Plugin:
    key: str                 # 唯一标识（目录名或原生 key）
    name: str                # 菜单显示名
    path: Path | None = None  # 插件 exe
    folder: Path | None = None
    icon: Path | None = None
    native: str | None = None


def _read_explain(ini: Path) -> str | None:
    """读取 explain.ini 的 [main] explain="..."，原版为 GBK。"""
    try:
        raw = ini.read_bytes()
    except OSError:
        return None
    for enc in ("gbk", "utf-8-sig", "utf-8", "latin-1"):
        try:
            text = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        m = re.search(r'explain\s*=\s*"([^"]*)"', text)
        if m and m.group(1).strip():
            return m.group(1).strip()
    return None


def _pick_exe(folder: Path) -> Path | None:
    try:
        exes = [p for p in folder.iterdir() if p.is_file() and p.suffix.lower() == ".exe"]
    except OSError:
        return None
    if not exes:
        return None
    # 优先与目录同名的 exe，其次文件名最短的
    for p in exes:
        if p.stem.lower() == folder.name.lower():
            return p
    exes.sort(key=lambda p: len(p.name))
    return exes[0]


def _is_slow_drive(path: Path) -> bool:
    """目录落在可移动盘 / 网络盘上就认为“可能是慢盘”。

    掉线的映射盘、读卡器里的卡，`iterdir()` 能卡上几十秒——插件扫描在点击
    路径上是不行的，所以这类根目录直接跳过，宁可不列也不假死。
    """
    try:
        import ctypes
        drive = os.path.splitdrive(str(Path(path).resolve()))[0]
        if not drive:
            return False
        kind = ctypes.windll.kernel32.GetDriveTypeW(drive + "\\")
        return kind in (2, 4)      # DRIVE_REMOVABLE / DRIVE_REMOTE
    except Exception:              # noqa: BLE001 - 判定失败就当正常盘
        return False


def _iter_subdirs(root: Path) -> list[Path]:
    """列出 root 下的子目录；读不动（权限/IO）就返回空，不抛异常。"""
    if _is_slow_drive(root):
        return []
    try:
        items = sorted(root.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    out: list[Path] = []
    for p in items:
        try:
            if p.is_dir():
                out.append(p)
        except OSError:
            continue
    return out


def discover(roots: list[Path]) -> list[Plugin]:
    """扫描插件根目录，返回插件列表（保持目录顺序）。

    多个根目录里可能有同名插件（程序目录 Plugins 与原版安装目录各一份），
    这里按「目录名」去重，先出现的根目录优先，避免菜单里出现重复项。
    """
    found: list[Plugin] = []
    seen_exe: set[str] = set()
    seen_key: set[str] = set()
    for root in roots:
        try:
            if not root.is_dir():
                continue
        except OSError:
            continue
        for folder in _iter_subdirs(root):
            low = folder.name.lower()
            if low in HIDDEN_PLUGINS:
                continue
            # WebApp 容器插件（webapp1 / webapp2 …）：没有原版主程序的本地服务
            # 就是个空窗口，直接不收，免得菜单里多一行点开全白的条目。
            if low.startswith(UNSUPPORTED_PREFIX):
                continue
            name = _read_explain(folder / "explain.ini") or folder.name
            if name.lower() in HIDDEN_PLUGINS:
                continue
            key = low
            if key in seen_key:
                continue
            icon = None
            for cand in ("Main2.ico", "Main1.ico"):
                p = folder / cand
                if p.exists():
                    icon = p
                    break
            native = FOLDER_TO_NATIVE.get(low)
            # 强制原生的插件（万年历、GitHub 一键访问）：
            # 目录里放的是什么都不跑，图标/菜单名仍取目录里的，
            # 所以把原版 exe 删掉、只留 explain.ini + Main1.ico 也能正常工作。
            if native and low in NATIVE_ALWAYS and _native_script_exists(native):
                seen_key.add(key)
                found.append(Plugin(key=native, name=name, path=None, folder=folder,
                                    icon=icon, native=native))
                continue
            exe = _pick_exe(folder)
            if exe is None:
                continue
            if str(exe).lower() in seen_exe:
                continue
            seen_key.add(key)
            seen_exe.add(str(exe).lower())
            # 原版 MyWeather.exe 的服务器早停了，所以默认用原生实现顶上。
            # 但如果目录里放的是我们自己打的独立小程序（onefile ~9.7 MB，
            # 原版才 139 KB），那就直接跑它——它本来就是 weather.py 打的包。
            if native and low in NATIVE_OVERRIDE and _native_script_exists(native):
                if not _is_native_build(exe):
                    found.append(Plugin(key=native, name=name, path=None, folder=folder,
                                        icon=icon, native=native))
                    continue
            found.append(Plugin(key=folder.name, name=name, path=exe, folder=folder,
                                icon=icon, native=native))

    # 补齐缺失的原生插件
    have = {p.native for p in found if p.native}
    have_names = {p.name for p in found}
    for key, name in NATIVE_PLUGINS:
        if key in have or name in have_names:
            continue
        if _native_script_exists(key):
            found.append(Plugin(key=key, name=name, native=key))

    return found


def _native_dir() -> Path:
    here = Path(__file__).resolve().parent
    return here / "plugins"


def _is_native_build(exe: Path | None) -> bool:
    """这个 exe 是不是我们用 PyInstaller 打的独立小程序（而不是原版那个小 exe）。

    原版插件 exe 都是几十~一百多 KB 的 VB6 程序；我们的 onefile 包 9 MB 起步。
    """
    if exe is None:
        return False
    try:
        return exe.stat().st_size > 1_000_000
    except OSError:
        return False


def _native_script_exists(key: str) -> bool:
    return (_native_dir() / f"{key}.py").exists()


def native_argv(key: str) -> list[str]:
    """构造启动原生插件子进程的命令行。"""
    script = _native_dir() / f"{key}.py"
    if getattr(sys, "frozen", False):
        return [sys.executable, "--plugin", key]
    main_py = Path(__file__).resolve().parent / "vstart_clone.py"
    return [sys.executable, str(main_py), "--plugin", key, str(script)]


def launch(plugin: Plugin) -> str | None:
    """启动插件，成功返回 None，失败返回错误文本。"""
    try:
        if plugin.path is not None and plugin.path.exists():
            subprocess.Popen([str(plugin.path)], cwd=str(plugin.folder or plugin.path.parent),
                             close_fds=True)
            return None
        if plugin.native:
            subprocess.Popen(native_argv(plugin.native), cwd=str(_native_dir().parent))
            return None
        return "插件文件不存在"
    except Exception as exc:  # noqa: BLE001 - 需要把失败原因显示给用户
        return str(exc)


def default_roots(app_dir: Path) -> list[Path]:
    """插件搜索路径：程序目录\Plugins 优先，其次原版安装目录。"""
    roots = [Path(app_dir) / "Plugins"]
    env = os.environ.get("VSTART_PLUGINS")
    if env:
        roots.insert(0, Path(env))
    original = app_paths.original_dir()
    if original is not None:
        candidate = original / "Plugins"
        if candidate not in roots:
            roots.append(candidate)
    return roots
