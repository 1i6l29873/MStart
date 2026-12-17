# -*- coding: utf-8 -*-
"""VStart 菜单功能实现。

菜单项清单来自原版 GUI 实测截图（analysis/menu-exact.png / ctx-cat-exact.png /
ctx-app-exact.png）。本模块提供每个菜单项的实际功能逻辑与定义。
"""
from __future__ import annotations

import os
import subprocess
import sys
import webbrowser
from pathlib import Path

import app_paths

from errlog import swallow as _swallow

APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent

# ---------- 主菜单定义 (label, key, kind) ----------
# kind: check=可勾选开关, action=执行命令, dialog=打开对话框, submenu=子菜单
MAIN_MENU = [
    ("总在最上(&T)", "always_on_top", "check"),
    ("钉在桌面(&D)", "desktop_pin", "check"),
    ("禁止移动(&M)", "no_move", "check"),
    None,  # 分隔线
    ("启用列表(&L)", "list_enabled", "check"),
    ("启用热键(&H)", "hotkey_enabled", "check"),
    ("启动锁定(&O)", "lock_start", "check"),
    None,
    ("高级选项(&C)...", "advanced", "dialog"),
    ("热键管理(&K)...", "hotkey_manage", "dialog"),
    ("计划任务管理(&P)...", "task_manage", "dialog"),
    ("飞秋联动(&Q)...", "feiq", "dialog"),
    None,
    ("文件夹保护(&F)...", "folder_guard", "dialog"),
    None,
    ("皮肤管理器(&S)...", "skin_manager", "dialog"),
    None,
    ("退出本程序(&X)", "exit", "action"),
]

# ---------- 栏目右键菜单 ----------
CAT_MENU = [
    ("新栏目(&A)", "new_cat", "action"),
    ("栏目排序(&R)...", "cat_sort", "dialog"),
    ("修改/复制(&C)...", "cat_copy", "dialog"),
    None,
    ("移动标签(&M)", "move_tab", "dialog"),
    ("删除本栏目(&D)", "del_cat", "action"),
    None,
    ("大图标", "big_icon", "check"),
    None,
    ("标签居右", "label_right", "check"),
    ("隐藏/恢复", "hide_cat", "check"),
    ("允许横排", "allow_row", "check"),
    None,
    ("栏目加密", "cat_encrypt", "check"),
    None,
    ("间距调整...", "spacing", "dialog"),
    ("特定视图...", "cat_view", "dialog"),
    None,
    ("更多外观设置(&S)...", "more_appearance", "dialog"),
]

# ---------- 快捷项右键菜单 ----------
APP_MENU = [
    ("添加文件(&1)", "add_file", "action"),
    ("添加目录(&2)", "add_dir", "action"),
    ("添加超级链接(&3)", "add_link", "action"),
    ("添加系统功能(&4)", "add_system", "dialog"),
    ("添加自动登录(&5)", "add_autologin", "dialog"),
    ("自定义添加(&U)...", "add_custom", "dialog"),
    None,
    ("搜索(&E)...", "search", "dialog"),
    None,
    ("特定视图...", "app_view", "dialog"),
    ("外观设定...", "appearance", "dialog"),
    None,
    ("快捷方式排序(&S)...", "app_sort", "dialog"),
    ("导入桌面...", "import_desktop", "action"),
    ("批量/导出/导入...", "batch", "dialog"),
    None,
    ("粘贴(&P)", "paste", "action"),
    ("清空本栏目(&C)", "clear_cat", "action"),
    None,
    ("栏目加密", "cat_encrypt", "check"),
    ("修改栏目标题(&R)", "rename_cat", "dialog"),
    ("删除本栏目(&D)", "del_cat", "action"),
]

# ---------- 系统功能列表（添加系统功能对话框用）----------
SYSTEM_FUNCTIONS = [
    ("控制面板", "control.exe"),
    ("回收站", "explorer.exe shell:RecycleBinFolder"),
    ("我的电脑", "*explorer.exe shell:MyComputerFolder"),
    ("命令提示符", "cmd.exe"),
    ("任务管理器", "taskmgr.exe"),
    ("记事本", "notepad.exe"),
    ("计算器", "calc.exe"),
    ("屏幕保护", "#ScreenSavers"),
    ("休眠", "#Dormancy"),
    ("锁定计算机", "*rundll32.exe user32.dll,LockWorkStation"),
    ("注销", "#LogOff"),
    ("重启", "#ReBoot"),
    ("关机", "#ShutDown"),
    ("添加或删除程序", "?appwiz.cpl"),
    ("关闭显示器", "#MonitorOff"),
    ("音量增加", ">1+"),
    ("音量减少", ">1-"),
    ("系统启动项", "#StartupApps"),
    ("一键清理系统垃圾", "#CleanJunk"),
    ("修改IP地址", "#SetIP"),
]

# 系统功能用哪个内置图标（对应 assets/icons/System_*.png）
# 以前只映射了两项，其余一律落到 "#System"（没有子键名），图标解析必然失败，
# 于是「添加系统功能」加进来的条目全是空白图标。这里逐项补齐。
SYSTEM_ICONS = {
    "控制面板": "#System\\ControlPanel",
    "回收站": "#System\\Recycle",
    "我的电脑": "#System\\DeskTop",
    "命令提示符": "#System\\Program",
    "任务管理器": "#System\\TaskBar",
    "记事本": "#System\\Program",
    "计算器": "#System\\Program",
    "屏幕保护": "#System\\ScreenSavers",
    "休眠": "#System\\Suspend",
    "锁定计算机": "#System\\LockMe",
    "注销": "#System\\LogOut",
    "重启": "#System\\ReBoot",
    "关机": "#System\\ShutDown",
    "添加或删除程序": "#System\\appwiz",
    "关闭显示器": "#System\\Monitor",
    "音量增加": "#System\\MMSYS",
    "音量减少": "#System\\MMSYS",
    "系统启动项": "#System\\TaskBar",
    "一键清理系统垃圾": "#System\\Recycle",
    "修改IP地址": "#System\\NetWork",
}

# ---------- 检查升级地址（原版字符串证据）----------
SKIN_LIST_URL = "http://www.3lsoft.com/Skin/list3.txt"
SUPPORT_URL = "http://www.3lsoft.com/"


def open_help(url: str) -> None:
    try:
        webbrowser.open(url)
    except Exception as exc:
        _swallow('menu_features.open_help', exc)


def skin_dir(name: str) -> Path:
    """返回皮肤的目录（本地优先，其次原版）。找不到时返回本地路径便于报错。"""
    roots = [APP_DIR / "Skin"]
    original = app_paths.original_dir()
    if original is not None:
        roots.append(original / "Skin")
    for root in roots:
        p = root / name
        if p.is_dir():
            return p
    return APP_DIR / "Skin" / name


def list_skins() -> list[str]:
    """列出可用皮肤：优先复刻版自己的 Skin 目录，其次原版安装目录。"""
    names: list[str] = []
    roots = [APP_DIR / "Skin"]
    original = app_paths.original_dir()
    if original is not None:
        roots.append(original / "Skin")
    for root in roots:
        if not root.is_dir():
            continue
        for p in sorted(root.iterdir()):
            if p.is_dir() and any(p.glob("*.bmp")) and p.name not in names:
                names.append(p.name)
    return names


def import_desktop_shortcuts(target_cat: dict) -> int:
    """从桌面导入 .lnk/.url 快捷方式，返回导入数量。"""
    desktop = Path(os.path.join(os.environ.get("USERPROFILE", ""), "Desktop"))
    if not desktop.exists():
        return 0
    count = 0
    for p in desktop.iterdir():
        if p.suffix.lower() not in (".lnk", ".url"):
            continue
        target_cat.setdefault("entries", []).append({
            "name": p.stem,
            "path": str(p),
            "icon": "",
            "param": "",
            "workdir": "",
        })
        count += 1
    return count


# 主菜单 check 项：全局开关，存 cfg["options"]
MAIN_OPTION_KEYS = {item[1] for item in MAIN_MENU if item and item[2] == "check"}
# 栏目级 check 项：存到当前栏目的字典里（大图标/标签居右/隐藏/横排/加密）
CAT_OPTION_KEYS = {item[1] for item in CAT_MENU if item and item[2] == "check"} | \
                  {item[1] for item in APP_MENU if item and item[2] == "check"}
# 兼容旧引用
OPTION_KEYS = MAIN_OPTION_KEYS | CAT_OPTION_KEYS
