# -*- coding: utf-8 -*-
r"""MStart 桌面启动器 —— 独立实现，自带界面与配置体系。

窗口外壳、菜单外观取自原版精确截图；栏目/应用默认由用户自己建立。
"""
from __future__ import annotations

import copy
import ctypes
from ctypes import wintypes
import datetime
import functools
import hashlib
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import threading
import time
import tkinter as tk
import traceback
import urllib.request
import winreg
import winsound
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tkinter import filedialog, messagebox, ttk, simpledialog

from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageTk

try:  # 拼音首字母搜索；没装依赖时自动降级为纯名称匹配
    from pypinyin import lazy_pinyin
except Exception:  # pragma: no cover
    lazy_pinyin = None

from vst_codec import parse_vst, write_vst, Shortcut, VstFile
import config_ini
import menu_features
import pathres
import plugin_host
import security
import skin_codec
import app_paths
import vicon
import gdi_text
import search_index
import syslinks
import task_engine
import task_ui
import ui_tokens as T
import vbak_import
import web_link
import sys_tools

import errlog
from errlog import swallow as _swallow
import logpaths

APP_DIR = Path(sys.executable).parent if getattr(sys, "frozen", False) else Path(__file__).resolve().parent.parent
ASSETS = Path(getattr(sys, "_MEIPASS", APP_DIR)) / "assets"
CONFIG_DIR = APP_DIR / "config"
CONFIG_FILE = CONFIG_DIR / "launcher.json"
CHROME = ASSETS / "chrome"
MENUS = ASSETS / "menus"
ICONS = ASSETS / "icons"

# 产品名与出处。改名只影响显示与产物文件名，配置目录、互斥体、模块名保持原样，
# 免得老用户的配置和单实例逻辑跟着一起变。
APP_TITLE = "MStart"
APP_TAGLINE = "MStart · Windows 桌面启动器"
PROJECT_URL = "https://github.com/1i6l29873/MStart"
AUTOSTART_NAME = "MStart"
AUTOSTART_LEGACY = ("VStartClone",)

# 日志固定写用户目录，跟 exe 放哪无关：程序被挪走/换盘符，以前的记录还在原处
LOG_DIR = logpaths.log_dir()


def _pid_alive(pid: int) -> bool:
    """进程还在不在：OpenProcess + GetExitCodeProcess(STILL_ACTIVE)。

    用 pid 判活而不是按名字找窗口——桌面助手的窗口可能收进托盘/贴边隐藏，
    用窗口判断会把活着的实例误判成已退出，然后反复触发释放。
    """
    if pid <= 0:
        return False
    try:
        k = ctypes.windll.kernel32
        h = k.OpenProcess(0x1000, False, pid)      # PROCESS_QUERY_LIMITED_INFORMATION
        if not h:
            return False
        try:
            code = ctypes.c_ulong()
            if not k.GetExitCodeProcess(h, ctypes.byref(code)):
                return False
            return code.value == 259                # STILL_ACTIVE
        finally:
            k.CloseHandle(h)
    except Exception:
        return True                                 # 判断失败按“还活着”处理，宁可不释放
logpaths.migrate_legacy(CONFIG_DIR)

# 让 errlog 写同一个 error.log，避免两套实现各写各的
errlog.set_log_path(LOG_DIR / "error.log")

# 后台线程请求「执行前确认」时，等待主线程弹窗结果的上限（秒）。超时按拒绝处理。
_TASK_CONFIRM_TIMEOUT = 300.0

W, H = 232, 569
MIN_H = 420      # 再小就把「新建栏目」和底部栏挤掉，界面上不允许拖到这么矮
CONTENT_TOP, CONTENT_BOTTOM = 92, 514
# 原版实测：栏目行 20 px、应用行 24 px（高截图里选中条目蓝色高亮正好 24 行）
CAT_H = 20
ENTRY_H = 25
ROW_H = ENTRY_H          # 兼容旧代码里按单一行高算容量的地方
# 切换栏目时列表内容的过渡位移（像素）。整行高（ENTRY_H）动起来幅度太大，
# 这里只给一小段，交代“换了栏目”即可。
SHIFT_ANIM = 7
TITLE_H = 20
# 列表区左边界（皮肤 Setup.ini 的 ListLeft=5）
LIST_LEFT = 5
# 分页栏（皮肤 Setup.ini 的 ClassBFirstTop/FirstLeft/Width/Sub/IconLeft/IconTop）
TAB_Y, TAB_H = 68, 24
TAB_X = (5, 29, 53)
TAB_W = 24
TAB_ICON_DX, TAB_ICON_DY = 4, 4
# 皮肤下带（底部两条工具条）在窗口内的起始行；Vista-Black 实测 569-54=515
BOTTOM_BAND_TOP = 515
# 默认外壳的底部区块：类别条 30px + 空隙 7px + 菜单条 27px = 64px。
# 原版 bars.png 实测（3 倍图）就是这个结构，空隙是整条满宽的纯 #282828。
BAR_BLOCK_H = 64
BAR_GAP_TOP = 34          # 空隙上沿距窗口底部的行数（= 27 + 7）
BAR_GAP_COLOR = "#282828"
# 图标层左右两段的宽度：中间没有图标，窗口变宽时只拉伸中间
OVERLAY_LEFT, OVERLAY_RIGHT = 152, 80
# 搜索条：放在三个分页图标的上方（原版工具栏行右侧，邮件图标那块位置）
SEARCH_BOX = (80, 45, 228, 67)
SEARCH_ROW_H = 34
# IE 搜索行：紧贴在文件搜索条下面，占分页图标右侧那段空白（TAB_Y..TAB_Y+TAB_H 里取 20px）
IE_BOX = (80, 70, 228, 90)
IE_BTN_W = 44                    # 左边「引擎名 ▾」按钮的宽度
# 默认搜索引擎；%s 是关键词占位符（和 Everything 的 %s、浏览器的 %s 一致）
IE_ENGINES_DEFAULT = [
    ("百度", "https://www.baidu.com/s?wd=%s"),
    ("必应", "https://cn.bing.com/search?q=%s"),
    ("谷歌", "https://www.google.com/search?q=%s"),
    ("搜狗", "https://www.sogou.com/web?query=%s"),
    ("360", "https://www.so.com/s?q=%s"),
    ("知乎", "https://www.zhihu.com/search?type=content&q=%s"),
    ("淘宝", "https://s.taobao.com/search?q=%s"),
    ("GitHub", "https://github.com/search?q=%s"),
    # ——— 视频网站 ———
    ("B站", "https://search.bilibili.com/all?keyword=%s"),
    ("抖音", "https://www.douyin.com/search/%s"),
    ("爱奇艺", "https://so.iqiyi.com/so/q_%s"),
    ("腾讯视频", "https://v.qq.com/x/search/?q=%s"),
    ("优酷", "https://so.youku.com/search_video/q_%s"),
    ("芒果TV", "https://so.mgtv.com/so?k=%s"),
    ("YouTube", "https://www.youtube.com/results?search_query=%s"),
    # ——— AI 对话：这些站的网页版不读 URL 参数，只能打开首页（关键词会自动进剪贴板）
    ("豆包", "https://www.doubao.com/chat/"),
    ("DeepSeek", "https://chat.deepseek.com/"),
    ("Kimi", "https://kimi.moonshot.cn/"),
    ("通义千问", "https://www.tongyi.com/"),
    # ——— AI 搜索：链接能直接带词
    ("秘塔AI", "https://metaso.cn/?q=%s"),
    ("ChatGPT", "https://chatgpt.com/?q=%s"),
    ("Perplexity", "https://www.perplexity.ai/search?q=%s"),
    # ——— 网盘：直接搜各网盘里的分享内容（不是拿搜索引擎绕）
    ("全网盘搜索", "https://panhunt.com/search?q=%s"),
    ("盘搜搜", "https://www.pansousou.org/search?q=%s"),
    ("夸克盘搜", "https://quarkpanso.com/search?q=%s"),
    ("阿里盘搜", "https://www.alipansou.com/search?k=%s"),
]
# 下拉菜单的分组顺序（不在表里的、用户自己加的，排在最后）
IE_ENGINE_GROUPS = [
    ("网页", ["百度", "必应", "谷歌", "搜狗", "360", "知乎", "淘宝", "GitHub"]),
    ("视频", ["B站", "抖音", "爱奇艺", "腾讯视频", "优酷", "芒果TV", "YouTube"]),
    ("AI 对话", ["豆包", "DeepSeek", "Kimi", "通义千问"]),
    ("AI 搜索", ["秘塔AI", "ChatGPT", "Perplexity"]),
    ("网盘", ["全网盘搜索", "盘搜搜", "夸克盘搜", "阿里盘搜"]),
]
# 这些站点的 ?q= 未必会自动填词，打开时把关键词放进剪贴板，Ctrl+V 就能粘
IE_AI_ENGINES = {"豆包", "DeepSeek", "Kimi", "通义千问", "秘塔AI",
                 "ChatGPT", "Perplexity"}
# 分组也是用户可编辑的，存 options["ie_engine_groups"] = [[组名, [引擎名…]], …]
IE_GROUPS_CFG_KEY = "ie_engine_groups"
# 添加引擎时「从预设选择」用的候选（名称, 网址）
IE_PRESETS = [
    ("百度", "https://www.baidu.com/s?wd=%s"),
    ("必应", "https://cn.bing.com/search?q=%s"),
    ("谷歌", "https://www.google.com/search?q=%s"),
    ("搜狗", "https://www.sogou.com/web?query=%s"),
    ("知乎", "https://www.zhihu.com/search?type=content&q=%s"),
    ("微博", "https://s.weibo.com/weibo?q=%s"),
    ("淘宝", "https://s.taobao.com/search?q=%s"),
    ("京东", "https://search.jd.com/Search?keyword=%s"),
    ("豆瓣", "https://www.douban.com/search?q=%s"),
    ("小红书", "https://www.xiaohongshu.com/search_result?keyword=%s"),
    ("B站", "https://search.bilibili.com/all?keyword=%s"),
    ("抖音", "https://www.douyin.com/search/%s"),
    ("腾讯视频", "https://v.qq.com/x/search/?q=%s"),
    ("YouTube", "https://www.youtube.com/results?search_query=%s"),
    ("GitHub", "https://github.com/search?q=%s"),
    ("豆包", "https://www.doubao.com/chat/"),
    ("DeepSeek", "https://chat.deepseek.com/"),
    ("秘塔AI", "https://metaso.cn/?q=%s"),
    ("Perplexity", "https://www.perplexity.ai/search?q=%s"),
    ("全网盘搜索", "https://panhunt.com/search?q=%s"),
]
# 引擎按钮只有 44px 宽，长名字要缩成能塞下的短名
IE_ENGINE_SHORT = {
    "腾讯视频": "腾讯",
    "芒果TV": "芒果",
    "Perplexity": "PPLX",
    "秘塔AI": "秘塔",
    "通义千问": "通义",
    "DeepSeek": "DS",
    "ChatGPT": "GPT",
    "YouTube": "油管",
    "全网盘搜索": "全网盘",
    "盘搜搜": "盘搜搜",
    "夸克盘搜": "夸克盘",
    "阿里盘搜": "阿里盘",
}
# 引擎表版本：v2 补视频站；v3 换掉百度AI/夸克AI；v4 修正 AI 站 URL；
# v5 网盘改成真·盘搜站（不再借百度绕）
IE_ENGINES_VER = 5
# 迁移时要从老配置里剔掉的引擎（名字对上、且 URL 不在当前默认表里才删）
IE_ENGINES_DROPPED = {"百度AI", "夸克AI", "百度网盘", "阿里云盘",
                      "迅雷云盘", "天翼云盘"}
# 时钟文字墨迹左上角（原版实测：宋体 12px，墨迹 x=51..174, y=28..39）
CLOCK_X, CLOCK_Y = 51, 28
CLOCK_FONT_PX = 12
PAGE_LABELS = ["我的程序", "我的文件夹", "网址"]

# ---------- 颜色：与原版 Config.ini 的 COLORREF (0x00BBGGRR) 完全一致 ----------
# 原版 BackColor/BarFontColor/DefFontColor 都是 VB6 的 OLE_COLOR 整数，
# 因此复刻版内部也统一用同一个整数表示，才能双向互通。
COLOR_PRESETS = [
    ("黑色", 0x000000),
    ("白色", 0xFFFFFF),
    ("灰色", 0x808080),
    ("深蓝", 0x800000),
    ("蓝色", 0xFF0000),
    ("绿色", 0x008000),
    ("红色", 0x0000FF),
    ("橙色", 0x0080FF),
]
COLOR_NAME_TO_REF = dict(COLOR_PRESETS)
# 允许修改列表背景色的皮肤（原版其余皮肤会显示“该皮肤不允许修改背景色”）
BG_COLOR_SKINS = {"默认", ""}


def colorref_to_hex(value) -> str:
    """COLORREF(0x00BBGGRR) -> '#rrggbb'。"""
    try:
        v = int(value) & 0xFFFFFF
    except Exception:
        v = 0
    return "#%02x%02x%02x" % (v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF)


def hex_to_colorref(text: str) -> int:
    """'#rrggbb' -> COLORREF(0x00BBGGRR)。"""
    h = str(text).lstrip("#")
    try:
        r, g, b = int(h[0:2], 16), int(h[2:4], 16), int(h[4:6], 16)
    except Exception:
        return 0
    return r | (g << 8) | (b << 16)


def colorref_to_name(value) -> str:
    v = int(value or 0) & 0xFFFFFF
    for name, ref in COLOR_PRESETS:
        if ref == v:
            return name
    return "自定义"


def skin_allows_bg_color(skin: str) -> bool:
    return (skin or "").strip() in BG_COLOR_SKINS

@functools.lru_cache(maxsize=4096)
def _pinyin_keys_cached(name: str) -> tuple[str, str]:
    try:
        parts = lazy_pinyin(name)
    except Exception:
        return "", ""
    full = "".join(parts).lower()
    initials = "".join(p[0] for p in parts if p).lower()
    return full, initials


def pinyin_keys(name: str) -> tuple[str, str]:
    """返回（中文全拼，首字母）。没有 pypinyin 时返回空串。

    结果按名字缓存：每次搜索都会把全部分页的条目过一遍，同一个名字
    反复转拼音纯属浪费（一次全表扫描约 1.3 万次调用）。
    """
    if lazy_pinyin is None or not name:
        return "", ""
    return _pinyin_keys_cached(name)


# ---------- 时钟文字 ----------
def format_clock_text(fmt: str, now=None) -> str:
    """按原版风格的时间格式生成文字。

    支持记号：yyyy/yy、mm、dd、hh、nn、ss、week、time、m、d。
    ``hh:mm`` 里的 mm 按“分钟”解释，其余位置按“月”解释。
    """
    now = now or time.localtime()
    week = "一二三四五六日"[now.tm_wday]
    s = str(fmt or "m月d日 week time")
    s = s.replace("HH:mm", f"{now.tm_hour:02d}:{now.tm_min:02d}")
    s = s.replace("hh:mm", f"{now.tm_hour:02d}:{now.tm_min:02d}")
    s = s.replace("week", f"星期{week}")
    s = s.replace("yyyy", f"{now.tm_year:04d}")
    s = s.replace("yy", f"{now.tm_year % 100:02d}")
    s = s.replace("time", f"{now.tm_hour}:{now.tm_min:02d}")
    s = s.replace("dd", f"{now.tm_mday:02d}")
    s = s.replace("mm", f"{now.tm_mon:02d}")
    s = s.replace("hh", f"{now.tm_hour:02d}")
    s = s.replace("nn", f"{now.tm_min:02d}")
    s = s.replace("ss", f"{now.tm_sec:02d}")
    # 单字母 d/m 只替换独立记号：两边不能是英文字母，
    # 否则 "hh:mm am/pm" 里的 m 会被换成月份，"day" 里的 d 会被换成日。
    s = re.sub(r"(?<![A-Za-z])d(?![A-Za-z])", str(now.tm_mday), s)
    s = re.sub(r"(?<![A-Za-z])m(?![A-Za-z])", str(now.tm_mon), s)
    return s


# 默认皮肤：「默认」= Vista-Black（用户要求把 Vista-Black 定为默认皮肤）
DEFAULT_SKIN = "Vista-Black"

# 配置结构的版本号。以后字段语义变了就 +1，在 load_cfg 里按版本补迁移。
CFG_VERSION = 1

DEFAULT = {
    "pages": [{"name": n, "cats": []} for n in PAGE_LABELS],
    "current": 0,
    "expanded": None,
    # 原版 [LastBar] CLass1/2/3：每个分页各自记住展开的栏目
    "page_cat": [None, None, None],
    # 原版 Recent_Title/Recent_Icon/Recent_Link/LockRecent：工具栏右侧「最近使用」按钮
    "recent": {"title": "", "path": "", "icon": "", "page": -1, "cat": -1, "idx": -1},
    # 左上齿轮（系统快捷方式）：原版「设置最近使用按钮」+「修改快捷方式」
    "gear": {
        "mode": "shortcut",              # shortcut=自定义的快捷方式 / weather=实时天气预报
        "title": "启用/禁用热键",
        "link": "/SWHotKey/",
        "icon": "#VStart",
        "color": 0,
        "param": "",
        "start": "",
        "hotkey": "",
        "minimize": False,
        "note": "",
        "prov": "北京市",
        "city": "北京",
        "alert_rain_snow": True,
    },
    # 原版 RunTimes/RunCount：累计启动次数 / 累计点击次数
    "stats": {"run_count": 0, "click_count": 0},
    "options": {
        "always_on_top": True,
        "desktop_pin": False,
        "no_move": False,
        "list_enabled": True,
        "hotkey_enabled": False,
        "lock_start": False,
        "relock_on_show": False,  # 从托盘/隐藏状态唤出时也验登录口令（默认关，同原版）
        "folder_guard": False,
        "lock_recent": False,  # 原版 LockRecent：锁定「最近使用」按钮，不随启动变化
        "lock_syslink": False,  # 左上齿轮（系统快捷方式）锁定：锁上后不允许置空/修改
        "big_icon": False,
        "label_right": False,
        "hide_cat": False,
        "allow_row": False,
        "cat_encrypt": False,
        # 高级设置 - 程序相关（与原版 Advanced Options 基本设置页一致）
        "autostart": False,
        "auto_hide_edge": True,
        "show_list_on_start": True,
        "stretch_on_edge": False,
        "sort_by_frequency": False,
        "sound_effect": True,
        "sound_file": "经典音效",
        "focus_on_main": False,
        "middle_click_toggle": True,
        "hotkey_enabled": True,
        "hk_ctrl": False,
        "hk_alt": False,
        "hk_shift": False,
        "hk_rbutton": False,
        "hk_at_mouse": False,
        "lock_time_no_exit": False,
        # 默认「点关闭键缩到托盘」，而不是直接退出——原版也是这个意思，
        # 之前默认「不显示」会让点 X 直接关掉程序，很容易被当成「无故退出」
        "tray_mode": "点击关闭按钮仅最小化",
        "tray_click_activate": False,
        "popup_delay": "0",
        "popin_delay": "0",
        # 高级设置 - 其他页
        "single_click_launch": True,
        "width": W,  # 窗口宽度（右边缘拖动调整）
        "win_x": None,  # 窗口左上角 X（原版 Config.ini [XList] left，单位 twips）
        "win_y": None,  # 窗口左上角 Y（原版 Config.ini [XList] Top，单位 twips）
        "show_icons": True,
        "show_names": True,
        "font_size": "9",
        "tray_start_enable": False,
        "tray_start_hide": False,
        # 原版 TrayStartFile：托盘菜单要列出的类别文件（= 三个分页名）
        "traystart_cats": ["我的文件夹"],
        "write_log": False,
        # --- 以下为与原版 Config.ini 一一对应的选项（此前只存在于 launcher.json，缺省缺失）---
        "double_click_link": False,
        "open_dir_explorer": False,
        "drag_to_icon_open": True,
        "wheel_switch_cat": False,
        "hover_switch_cat": False,
        "hover_delay": "0",
        "hide_low_res": False,
        "after_launch_min": False,
        "after_launch_hide": False,
        "folder_third_party": False,
        "folder_app": "",
        "browser_mode": "系统默认浏览器",
        "browser_path": "",
        # IE 主页锁定（杂项 → IE主页锁定设置）
        "ie_home_url": "about:blank",
        "ie_home_policy": False,
        "ie_home_allusers": False,
        "read_lnk_source": False,
        "read_url_target": False,
        "confirm_delete": True,
        "relative_path": False,
        "no_exe_icon": False,
        "no_icon_cache": False,
        "web_icon": False,
        "web_icon_cache": False,
        "confirm_sys_danger": False,
        "confirm_disconnect": False,
        "lock_on_screensaver": False,
        "cdrom_delay": "0",
        "volume_no_bar": False,
        "volume_step": "2",
        # 清空回收站默认三项全开（不提示、不显示进度、不响），点一下就清完，
        # 和原版一致。以前默认 False，会弹系统确认框，框被主窗口挡住就像“没反应”。
        "recycle_no_prompt": True,
        "recycle_no_progress": True,
        "recycle_no_sound": True,
        "skin": DEFAULT_SKIN,
        # IE 搜索行：搜索引擎表（名称 + 带 %s 的网址模板）与当前选中项
        "ie_engines": [[n, u] for n, u in IE_ENGINES_DEFAULT],
        "ie_engine": "百度",
        "hide_cat_title": False,
        "anim_autohide": False,
        "anim_minimize": False,
        "scrollbar_mode": False,
        "vista_mask": False,
        "hide_search_btn": False,
        "list_alpha": 100,
        "list_bg": "",
        "time_format": "m月d日 week time",
        "auto_check_update": False,
        "silent_update": False,
        "auto_backup": True,
        "process_priority": "标准",
        "mem_limit": "1 MB",
        # 文件夹保护：folder_unlocked 只表示「本次运行已验过口令」，启动时强制复位
        "folder_unlocked": False,
        "protected_folders": [],
        "protected_files": [],
        # 原版存在但复刻版暂无独立界面/行为的开关：保留键位，保证 Config.ini 互通不丢设置
        "use_simple_tip": True,
        "no_run_miniclock": False,
        "no_use_vicon": False,
        "allow_wicon": False,
        "run_min_xlist": False,
        "ask_for_handup": False,
        "auto_get_focus": False,
        "auto_ask_pw": False,
        "tray_start_file": "我的文件夹",
        "list_bg_color": 16777215,
        "cat_font_color": 0,
        "def_font_color": 0,
        "weather_city": "",
        "weather_province": "",
        # 与原版共用 Files\Config.ini（读写同一份设置），默认开启；
        # 找不到该文件时所有同步动作自动变成空操作。
        "share_config_ini": True,
    },
    "hotkeys": {},
    "tasks": [],
    "clipboard": None,
}


def _as_int(v, default: int) -> int:
    try:
        return int(float(v))
    except Exception:
        return default


def _as_bool(v, default: bool) -> bool:
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return bool(v)
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on", "开", "是")
    return default


def _norm_entry(e) -> dict | None:
    """单条目归一化：坏字段转成能用的默认值，别让一个脏字段把整页带崩。"""
    if not isinstance(e, dict):
        return None
    item = dict(e)
    item["name"] = str(e.get("name") or "")
    item["path"] = str(e.get("path") or "")
    for k in ("icon", "param", "workdir"):
        item[k] = str(e.get(k) or "")
    return item if (item["name"] or item["path"]) else None


def _norm_cfg(cfg: dict) -> dict:
    """把配置文件按「能渲染」的标准洗一遍。

    launcher.json 是手改/同步/旧版本混着来的，任何一个 section 类型错了
    （比如 cats 被写成 dict）都会让整个界面渲染失败。这里逐层兜底：
    结构不对就换空结构，字段类型不对就换默认值，坏的那一条丢掉，其余照常。
    """
    if not isinstance(cfg, dict):
        cfg = {}
    # ---- pages ----
    pages = cfg.get("pages")
    if not isinstance(pages, list):
        pages = []
    clean_pages = []
    for p in pages:
        if not isinstance(p, dict):
            continue
        cats = p.get("cats")
        if not isinstance(cats, list):
            cats = []
        clean_cats = []
        for c in cats:
            if isinstance(c, str):
                c = {"name": c, "entries": []}
            if not isinstance(c, dict):
                continue
            entries = c.get("entries")
            if not isinstance(entries, list):
                entries = []
            c = dict(c)
            c["name"] = str(c.get("name") or "")
            c["entries"] = [x for x in (_norm_entry(e) for e in entries) if x]
            clean_cats.append(c)
        p = dict(p)
        p["cats"] = clean_cats
        clean_pages.append(p)
    if not clean_pages and isinstance(DEFAULT.get("pages"), list):
        clean_pages = json.loads(json.dumps(DEFAULT["pages"]))
    cfg["pages"] = clean_pages
    # ---- 顶层类型 ----
    cfg["current"] = max(0, min(len(clean_pages) - 1, _as_int(cfg.get("current"), 0)))
    if not isinstance(cfg.get("page_cat"), list):
        cfg["page_cat"] = [None] * len(clean_pages)
    for key, default in (("hotkeys", []), ("tasks", [])):
        if not isinstance(cfg.get(key), list):
            cfg[key] = json.loads(json.dumps(default))
    if not isinstance(cfg.get("gear"), dict):
        cfg["gear"] = json.loads(json.dumps(DEFAULT["gear"]))
    # expanded 允许 None，其余非法值一律当「没展开」
    exp = cfg.get("expanded")
    if exp is not None:
        exp = _as_int(exp, -1)
        ncat = len(clean_pages[cfg["current"]].get("cats") or []) if clean_pages else 0
        cfg["expanded"] = exp if 0 <= exp < ncat else None
    # ---- options：按默认值的类型逐项对齐 ----
    if not isinstance(cfg.get("options"), dict):
        cfg["options"] = {}
    opt = cfg["options"]
    for k, dv in DEFAULT["options"].items():
        v = opt.get(k, dv)
        if isinstance(dv, bool):
            opt[k] = _as_bool(v, dv)
        elif isinstance(dv, int):
            opt[k] = _as_int(v, dv)
        elif isinstance(dv, str):
            opt[k] = v if isinstance(v, str) else ("" if v is None else str(v))
        elif isinstance(dv, list):
            opt[k] = v if isinstance(v, list) else json.loads(json.dumps(dv))
    opt["width"] = max(180, min(600, _as_int(opt.get("width"), W)))
    opt["height"] = max(MIN_H, min(1200, _as_int(opt.get("height"), H)))
    opt["list_alpha"] = max(10, min(100, _as_int(opt.get("list_alpha"), 100)))
    cfg["version"] = CFG_VERSION
    return cfg


def _merge_defaults(d: dict) -> dict:
    cfg = json.loads(json.dumps(DEFAULT))
    cfg.update(d)
    for k, v in DEFAULT.items():
        if k not in cfg:
            cfg[k] = json.loads(json.dumps(v))
    for k, v in DEFAULT["options"].items():
        cfg["options"].setdefault(k, v)
    if isinstance(cfg.get("gear"), dict):
        for k, v in DEFAULT["gear"].items():
            cfg["gear"].setdefault(k, v)
    else:
        cfg["gear"] = json.loads(json.dumps(DEFAULT["gear"]))
    return cfg


LAST_LOAD_WARNING: str | None = None


SOUNDS = ASSETS / "sounds"
# 原版是两声固定音效（不是可选项）：
#   Start.wav  —— 启动程序时
#   Change.wav —— 切换分页 / 展开切换栏目时（原版 Change 的引用就落在 mnuBar 那一组字符串里）
# 这里多给两个备选音色，选「原版音效」时就完全照原版这一套走。
SOUND_PRESETS = {
    "经典音效": ("Start.wav", "Change.wav"),
    "Mac 点击音": ("mac.wav", "mac.wav"),
    "系统提示音": ("", ""),
}
# 旧版本存过单声名字，映射回新的组合
_SOUND_ALIAS = {
    "原版音效": "经典音效",
    "开始音（原版）": "经典音效",
    "切换音（原版）": "经典音效",
}


def _sound_pair(name: str | None) -> tuple[str, str]:
    key = _SOUND_ALIAS.get(str(name or ""), str(name or ""))
    return SOUND_PRESETS.get(key, SOUND_PRESETS["经典音效"])


def play_effect(name: str | None = None) -> None:
    """「允许声音效果」的音效：优先原版自带的 wav，其次系统提示音。

    以前只播系统别名 SystemAsterisk —— 声音方案设成「无声」、或该事件被关掉的
    机器上就一声都没有，所以用户会觉得「没有音效」。原版是自带 wav，
    这里改为播 assets/sounds 里的文件（随 exe 打包），听感与原版一致。
    """
    if name is None:
        name = "Start.wav"
    path = SOUNDS / name if name else None
    if path is not None and path.is_file():
        try:
            # 必须异步：Change.wav 是 2 秒多的 ADPCM，同步播放会把界面卡住，
            # 换页/点程序就会出现「慢半拍」。异步发出去立刻返回。
            winsound.PlaySound(str(path),
                               winsound.SND_FILENAME | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
            return
        except Exception as exc:
            _swallow('vstart_clone.play_effect', exc)
    try:
        winsound.PlaySound("SystemAsterisk",
                           winsound.SND_ALIAS | winsound.SND_ASYNC | winsound.SND_NODEFAULT)
        return
    except Exception as exc:
        _swallow('vstart_clone.play_effect', exc)
    try:
        winsound.MessageBeep(winsound.MB_ICONASTERISK)
    except Exception as exc:
        _swallow('vstart_clone.play_effect', exc)


def _blank_first_run(cfg: dict) -> dict:
    """首次运行（找不到任何配置文件）时给一份「空」的初始状态。

    以前这里会往三个分页里塞 18 条示例（记事本/计算器/此电脑/百度…），
    一进来全是别人的东西，删起来比加上还麻烦。现在一律不预置任何应用：
    只保留三个空分页骨架（分页名沿用原版），栏目和条目全空，
    由用户自己添加（后续的首次设置向导也走同一份空配置）。
    """
    cfg["pages"] = [{"name": n, "cats": []} for n in PAGE_LABELS]
    cfg["current"] = 0
    cfg["expanded"] = None
    cfg["page_cat"] = [None] * len(PAGE_LABELS)
    # 首次启动给完整窗口，别一上来就是贴边折叠条（用户会以为程序只显示一条）
    cfg["options"]["auto_hide_edge"] = False
    return cfg


def load_cfg() -> dict:
    """读取配置；主文件损坏时按 bak1→bak2→bak3 回退，并记录可展示的警告。"""
    global LAST_LOAD_WARNING
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    candidates = [CONFIG_FILE] + [
        CONFIG_FILE.with_name(f"launcher.json.bak{i}") for i in range(1, 4)
    ]
    for index, path in enumerate(candidates):
        if not path.exists():
            continue
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(d, dict) or not isinstance(d.get("pages"), list) or not d["pages"]:
                raise ValueError("配置结构不完整")
        except Exception as exc:  # noqa: BLE001
            if index == 0:
                try:
                    broken = CONFIG_FILE.with_name(
                        "launcher.json.corrupt-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S"))
                    shutil.copy2(path, broken)
                except Exception as exc:
                    _swallow('vstart_clone.load_cfg', exc)
                _log_error(f"配置损坏：{exc}")
            continue
        cfg = _norm_cfg(_merge_defaults(d))
        # 老版本把 _unlocked 写进了配置，加载时一律清掉，保证每次启动都重新验口令
        try:
            for _page in cfg.get("pages") or []:
                for _cat in (_page.get("cats") or []) if isinstance(_page, dict) else []:
                    if isinstance(_cat, dict):
                        _cat.pop("_unlocked", None)
        except Exception as exc:  # noqa: BLE001
            _swallow('vstart_clone.load_cfg', exc)
        # 一次性迁移：早期版本把 share_config_ini 默认成了 False，导致配置根本不互通。
        if not cfg.get("_ini_share_migrated"):
            cfg["options"]["share_config_ini"] = True
            cfg["_ini_share_migrated"] = True
        if index > 0:
            LAST_LOAD_WARNING = (
                f"launcher.json 无法读取，已自动从备份 bak{index} 恢复。\n"
                "损坏的文件已另存为 launcher.json.corrupt-*。")
        return cfg
    if any(p.exists() for p in candidates):
        LAST_LOAD_WARNING = (
            "所有配置文件都无法读取，已使用默认配置。\n"
            "损坏文件已保留，可从 BackUp 目录的备份恢复。")
    return _norm_cfg(_blank_first_run(json.loads(json.dumps(DEFAULT))))


def _log_error(msg: str) -> None:
    """写 error.log。实现已统一到 errlog，这里只做转发，保持既有调用点不变。"""
    errlog.log_error(msg)


def _strip_runtime_flags(cfg: dict) -> dict:
    """返回一份可直接落盘的副本：去掉栏目上的运行时下划线标记（如 _unlocked）。

    只沿 pages → page → cat 这条路径做浅拷贝，其余嵌套结构共享引用——
    json.dumps 只读不写，没必要像以前那样整份 json.loads(json.dumps(cfg))
    深拷贝一遍（配置大时这一下就占掉一次保存 1/3 的时间）。
    """
    try:
        out = dict(cfg)
        pages = cfg.get("pages")
        if not isinstance(pages, list):
            return out
        new_pages = []
        for page in pages:
            cats = page.get("cats") if isinstance(page, dict) else None
            if not isinstance(cats, list):
                new_pages.append(page)
                continue
            new_cats = []
            for cat in cats:
                if isinstance(cat, dict) and any(
                        isinstance(k, str) and k.startswith("_") for k in cat):
                    cat = {k: v for k, v in cat.items()
                           if not (isinstance(k, str) and k.startswith("_"))}
                new_cats.append(cat)
            page = dict(page)
            page["cats"] = new_cats
            new_pages.append(page)
        out["pages"] = new_pages
        return out
    except Exception as exc:  # noqa: BLE001
        _swallow('vstart_clone._strip_runtime_flags', exc)
        return cfg


# 配置落盘：串行化 + 内容未变则跳过 + 可异步。
# 一次 save_cfg 约 45ms（fsync 约 20ms、JSON 约 15ms），全部压在主线程上，
# 点一下栏目 350ms 后就会卡一下。现在：
#   · 序列化只在主线程做一次（不再先深拷贝再序列化两遍）；
#   · 文本和上次写盘内容一样就直接返回（切来切去没改东西时不白写）；
#   · 防抖触发的保存走后台线程写盘，主线程不等 fsync。
# 所有写盘都在 _SAVE_LOCK 内串行执行，退出时的同步保存会等后台那次写完再写，
# 保证最后落盘的一定是最新状态。
_SAVE_LOCK = threading.Lock()
_SAVE_PENDING: tuple[str, bool] | None = None
_SAVE_WORKER: threading.Thread | None = None
_LAST_SAVED_TEXT: str | None = None


def _remember_page_cat(cfg: dict) -> None:
    """记住「每页展开的栏目」（原版 [LastBar]）：任何一次保存都把当前展开栏目写进 page_cat，
    这样用户点了别的栏目直接关掉程序，下次启动也能回到那一栏。"""
    try:
        cur = cfg.get("current")
        pc = cfg.get("page_cat")
        pages = cfg.get("pages") or []
        if isinstance(cur, int) and 0 <= cur < len(pages):
            if not isinstance(pc, list):
                pc = []
            # 只补/裁到当前分页数，保留其它页已经记住的栏目：
            # 以前整体重置成 [None]*n，新增一页就把所有页的展开记忆清掉了
            if len(pc) < len(pages):
                pc = pc + [None] * (len(pages) - len(pc))
            elif len(pc) > len(pages):
                pc = pc[:len(pages)]
            cfg["page_cat"] = pc
            exp = cfg.get("expanded")
            ncats = len(pages[cur].get("cats") or [])
            pc[cur] = exp if isinstance(exp, int) and 0 <= exp < ncats else (0 if ncats else None)
    except Exception as exc:  # noqa: BLE001
        _swallow('vstart_clone.save_cfg', exc)


def _cfg_text(cfg: dict) -> str:
    """把配置序列化成要落盘的文本（去掉运行时标记）。"""
    return json.dumps(_strip_runtime_flags(cfg), ensure_ascii=False, indent=2)


def _write_cfg_text_locked(text: str, auto_backup: bool) -> None:
    """调用方必须已持有 _SAVE_LOCK。"""
    global _LAST_SAVED_TEXT
    if _LAST_SAVED_TEXT == text and CONFIG_FILE.exists():
        return
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    # 栏目上的 "_unlocked" 只是本次运行的内存状态，绝不能写进配置，
    # 否则加密栏目下次启动还是解锁的，看起来就像"加密没用"。
    tmp = CONFIG_FILE.with_name("launcher.json.tmp")
    try:
        if CONFIG_FILE.exists():
            for i in range(3, 1, -1):
                src = CONFIG_FILE.with_name(f"launcher.json.bak{i - 1}")
                dst = CONFIG_FILE.with_name(f"launcher.json.bak{i}")
                if src.exists():
                    try:
                        os.replace(src, dst)
                    except OSError:
                        shutil.copy2(src, dst)
            try:
                shutil.copy2(CONFIG_FILE, CONFIG_FILE.with_name("launcher.json.bak1"))
            except OSError:
                pass
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, CONFIG_FILE)
        _LAST_SAVED_TEXT = text
        if auto_backup:
            _daily_snapshot()
    except Exception as exc:  # noqa: BLE001
        _log_error(f"保存配置失败：{exc}")
        raise


def _cfg_writer_loop() -> None:
    global _SAVE_PENDING, _SAVE_WORKER
    while True:
        with _SAVE_LOCK:
            job = _SAVE_PENDING
            _SAVE_PENDING = None
            if job is None:
                # 退出前先在锁内把自己摘掉：否则 is_alive() 还有一小段为真，
                # 这期间新来的修改不会启新线程，最后那次修改就永远不落盘。
                if _SAVE_WORKER is threading.current_thread():
                    _SAVE_WORKER = None
                return
            text, auto_backup = job
            try:
                _write_cfg_text_locked(text, auto_backup)
            except Exception as exc:  # noqa: BLE001
                _swallow('vstart_clone._cfg_writer', exc)


def save_cfg(cfg: dict) -> None:
    """同步保存（退出、改关键设置时用）：返回时已经落盘。"""
    global _SAVE_PENDING
    _remember_page_cat(cfg)
    text = _cfg_text(cfg)
    auto_backup = bool(cfg.get("options", {}).get("auto_backup", True))
    with _SAVE_LOCK:
        # 还没写的异步任务直接作废：这次同步写的是更新后的状态
        _SAVE_PENDING = None
        _write_cfg_text_locked(text, auto_backup)


def save_cfg_async(cfg: dict) -> None:
    """主线程只序列化，写盘/fsync 交给后台线程（防抖保存用）。"""
    global _SAVE_PENDING, _SAVE_WORKER
    _remember_page_cat(cfg)
    text = _cfg_text(cfg)
    auto_backup = bool(cfg.get("options", {}).get("auto_backup", True))
    with _SAVE_LOCK:
        _SAVE_PENDING = (text, auto_backup)
        if _SAVE_WORKER is None or not _SAVE_WORKER.is_alive():
            _SAVE_WORKER = threading.Thread(target=_cfg_writer_loop, name="cfg-save",
                                            daemon=True)
            _SAVE_WORKER.start()


def _cfg_file_sig() -> tuple | None:
    """launcher.json 的文件指纹，用来发现外部进程（插件）改过配置。"""
    try:
        st = CONFIG_FILE.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _tasks_key(tasks) -> list:
    """只比"任务定义"，不比 last_run/next_run 这类运行态。"""
    out = []
    for t in tasks or []:
        if not isinstance(t, dict):
            continue
        out.append((t.get("id"), bool(t.get("enabled", True)),
                    json.dumps(t.get("trigger") or {}, sort_keys=True, ensure_ascii=False),
                    json.dumps(t.get("action") or {}, sort_keys=True, ensure_ascii=False)))
    return out


def _daily_snapshot() -> None:
    """每天保留一份配置快照，最多 14 份。"""
    try:
        bdir = CONFIG_DIR / "backup"
        bdir.mkdir(exist_ok=True)
        dst = bdir / f"launcher-{datetime.date.today():%Y%m%d}.json"
        if not dst.exists() and CONFIG_FILE.exists():
            shutil.copy2(CONFIG_FILE, dst)
        snaps = sorted(bdir.glob("launcher-*.json"))
        for old in snaps[:-14]:
            try:
                old.unlink()
            except OSError:
                pass
    except Exception as exc:
        _swallow('vstart_clone._daily_snapshot', exc)


# ---------- 真实文件图标提取（SHGetFileInfo -> HICON -> PIL）----------
_ICON_CACHE_DIR = CONFIG_DIR / "icons"


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [("biSize", ctypes.c_uint32), ("biWidth", ctypes.c_int32),
                ("biHeight", ctypes.c_int32), ("biPlanes", ctypes.c_uint16),
                ("biBitCount", ctypes.c_uint16), ("biCompression", ctypes.c_uint32),
                ("biSizeImage", ctypes.c_uint32), ("biXPelsPerMeter", ctypes.c_int32),
                ("biYPelsPerMeter", ctypes.c_int32), ("biClrUsed", ctypes.c_uint32),
                ("biClrImportant", ctypes.c_uint32)]


class _BITMAP(ctypes.Structure):
    _fields_ = [("bmType", ctypes.c_long), ("bmWidth", ctypes.c_long),
                ("bmHeight", ctypes.c_long), ("bmWidthBytes", ctypes.c_long),
                ("bmPlanes", ctypes.c_uint16), ("bmBitsPixel", ctypes.c_uint16),
                ("bmBits", ctypes.c_void_p)]


class _ICONINFO(ctypes.Structure):
    _fields_ = [("fIcon", ctypes.c_int), ("xHotspot", ctypes.c_uint32),
                ("yHotspot", ctypes.c_uint32), ("hbmMask", ctypes.c_void_p),
                ("hbmColor", ctypes.c_void_p)]


class _SHFILEINFOW(ctypes.Structure):
    _fields_ = [("hIcon", ctypes.c_void_p), ("iIcon", ctypes.c_int),
                ("dwAttributes", ctypes.c_uint32),
                ("szDisplayName", ctypes.c_wchar * 260),
                ("szTypeName", ctypes.c_wchar * 80)]


class _MRECT(ctypes.Structure):
    _fields_ = [("left", ctypes.c_long), ("top", ctypes.c_long),
                ("right", ctypes.c_long), ("bottom", ctypes.c_long)]


class _MMONITORINFO(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_ulong), ("rcMonitor", _MRECT),
                ("rcWork", _MRECT), ("dwFlags", ctypes.c_ulong)]


def _primary_work_area() -> tuple[int, int, int, int]:
    """主屏工作区（不含任务栏）；取不到就退回整块屏幕。"""
    r = _MRECT()
    try:
        if ctypes.windll.user32.SystemParametersInfoW(0x0030, 0, ctypes.byref(r), 0):
            return r.left, r.top, r.right, r.bottom
    except Exception as exc:                     # noqa: BLE001
        _swallow('vstart_clone._primary_work_area', exc)
    try:
        u = ctypes.windll.user32
        u.GetSystemMetrics.restype = ctypes.c_int
        return 0, 0, u.GetSystemMetrics(0), u.GetSystemMetrics(1)
    except Exception:
        return 0, 0, 1920, 1080


def _work_area_for(x: int, y: int, w: int, h: int) -> tuple[int, int, int, int]:
    """离这个矩形最近的那块显示器的工作区（不含任务栏）。

    多屏用户把窗口放到副屏后，判断越界/吸附必须按那块屏的尺寸，
    不能一律用主屏（否则副屏右侧的位置会被判成"越界"拉回主屏）。
    """
    try:
        u = ctypes.windll.user32
        r = _MRECT(int(x), int(y), int(x) + max(1, int(w)), int(y) + max(1, int(h)))
        u.MonitorFromRect.restype = ctypes.c_void_p
        u.MonitorFromRect.argtypes = [ctypes.POINTER(_MRECT), ctypes.c_ulong]
        hmon = u.MonitorFromRect(ctypes.byref(r), 2)   # MONITOR_DEFAULTTONEAREST
        if hmon:
            mi = _MMONITORINFO()
            mi.cbSize = ctypes.sizeof(_MMONITORINFO)
            u.GetMonitorInfoW.restype = ctypes.c_int
            u.GetMonitorInfoW.argtypes = [ctypes.c_void_p,
                                          ctypes.POINTER(_MMONITORINFO)]
            if u.GetMonitorInfoW(ctypes.c_void_p(hmon), ctypes.byref(mi)):
                rc = mi.rcWork
                if rc.right > rc.left and rc.bottom > rc.top:
                    return rc.left, rc.top, rc.right, rc.bottom
    except Exception as exc:                     # noqa: BLE001
        _swallow('vstart_clone._work_area_for', exc)
    return _primary_work_area()


class _NOTIFYICONDATAW(ctypes.Structure):
    """Shell_NotifyIconW 托盘图标数据结构。"""
    _fields_ = [("cbSize", ctypes.c_uint32), ("hWnd", ctypes.c_void_p),
                ("uID", ctypes.c_uint32), ("uFlags", ctypes.c_uint32),
                ("uCallbackMessage", ctypes.c_uint32), ("hIcon", ctypes.c_void_p),
                ("szTip", ctypes.c_wchar * 128), ("dwState", ctypes.c_uint32),
                ("dwStateMask", ctypes.c_uint32), ("szInfo", ctypes.c_wchar * 256),
                ("uTimeout", ctypes.c_uint32), ("szInfoTitle", ctypes.c_wchar * 64),
                ("dwInfoFlags", ctypes.c_uint32), ("guidItem", ctypes.c_byte * 16),
                ("hBalloonIcon", ctypes.c_void_p)]


WM_TRAYICON = 0x0800 + 1  # WM_USER + 1


# ---------------------------------------------------------------- 任务栏按钮开关
# overrideredirect 的无边框窗口本来不该出现在任务栏，但 Windows 有时会留下一个
# 残留按钮（尤其是窗口创建时先以普通样式映射过一次的情况）。收进托盘后调
# ITaskbarList::DeleteTab 能把它清掉，避免「明明缩到托盘了，任务栏还挂着一条」。

class _GUID_RAW(ctypes.Structure):
    _fields_ = [("Data1", ctypes.c_uint32), ("Data2", ctypes.c_uint16),
                ("Data3", ctypes.c_uint16), ("Data4", ctypes.c_ubyte * 8)]


_CLSID_TASKBARLIST = _GUID_RAW(0x56FDF344, 0xFD6D, 0x11D0,
                               (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90))
_IID_ITASKBARLIST = _GUID_RAW(0x56FDF342, 0xFD6D, 0x11D0,
                              (ctypes.c_ubyte * 8)(0x95, 0x8A, 0x00, 0x60, 0x97, 0xC9, 0xA0, 0x90))


def _top_hwnd(widget) -> int:
    """Tk 控件 → 顶层 HWND（overrideredirect 窗口外面还套着一层 wrapper）。"""
    try:
        raw = widget.winfo_id()
        hwnd = int(raw, 16) if isinstance(raw, str) else int(raw)
        user32 = ctypes.windll.user32
        user32.GetAncestor.restype = ctypes.c_void_p
        root = user32.GetAncestor(ctypes.c_void_p(hwnd), 2)  # GA_ROOT
        return int(root) if root else hwnd
    except Exception:
        return 0


def _taskbar_tab(action: str, widget) -> None:
    """把窗口从任务栏按钮里摘掉（action='delete'）或加回去（action='add'）。"""
    hwnd = _top_hwnd(widget)
    if not hwnd:
        return
    try:
        ole32 = ctypes.windll.ole32
        ole32.CoInitialize(None)
        obj = ctypes.c_void_p()
        hr = ole32.CoCreateInstance(ctypes.byref(_CLSID_TASKBARLIST), None, 1,
                                    ctypes.byref(_IID_ITASKBARLIST), ctypes.byref(obj))
        if hr != 0 or not obj:
            return
        vtbl = ctypes.cast(obj, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        hr_init = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p)(vtbl[3])
        add_tab = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND)(vtbl[4])
        del_tab = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, wintypes.HWND)(vtbl[5])
        hr_init(obj)
        if action == "add":
            add_tab(obj, wintypes.HWND(hwnd))
        else:
            del_tab(obj, wintypes.HWND(hwnd))
    except Exception as exc:
        _swallow('vstart_clone._taskbar_tab', exc)

# 热键文本里的按键名 → 虚拟键码（模块级常量，轮询时不再每次重建字典）
_HOTKEY_VK = {
    "ctrl": 0x11, "alt": 0x12, "shift": 0x10, "win": 0x5B,
    "lbutton": 0x01, "rbutton": 0x02, "mbutton": 0x04,
    "space": 0x20, "enter": 0x0D, "tab": 0x09, "esc": 0x1B,
    "del": 0x2E, "backspace": 0x08, "home": 0x24, "end": 0x23,
    "pgup": 0x21, "pgdn": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
}
for _i in range(1, 13):
    _HOTKEY_VK[f"f{_i}"] = 0x70 + _i - 1
for _c in "abcdefghijklmnopqrstuvwxyz":
    _HOTKEY_VK[_c] = 0x41 + ord(_c) - ord("a")
for _d in "0123456789":
    _HOTKEY_VK[_d] = 0x30 + int(_d)
# 标点键：键帽上印哪个符号随键盘/输入法变（中文键盘那颗键印的是 · 和 ~），
# 这里按物理键位收全，同一个键的几种写法都指到同一个虚拟键码。
_HOTKEY_VK.update({
    "`": 0xC0, "~": 0xC0, "·": 0xC0, "•": 0xC0, "～": 0xC0, "`": 0xC0,
    "-": 0xBD, "_": 0xBD, "－": 0xBD,
    "=": 0xBB, "＝": 0xBB,
    "[": 0xDB, "{": 0xDB, "【": 0xDB,
    "]": 0xDD, "}": 0xDD, "】": 0xDD,
    "\\": 0xDC, "|": 0xDC, "、": 0xDC,
    ";": 0xBA, ":": 0xBA, "；": 0xBA, "：": 0xBA,
    "'": 0xDE, '"': 0xDE, "‘": 0xDE, "’": 0xDE, "“": 0xDE, "”": 0xDE,
    ",": 0xBC, "<": 0xBC, "，": 0xBC,
    ".": 0xBE, ">": 0xBE, "。": 0xBE,
    "/": 0xBF, "?": 0xBF, "？": 0xBF, "／": 0xBF,
})


def _vk_of_token(tok: str) -> int:
    """按键名 → 虚拟键码。表里没有的单个字符，交给系统按当前键盘布局换算。"""
    c = _HOTKEY_VK.get(tok)
    if c:
        return c
    if len(tok) == 1:
        try:
            v = ctypes.windll.user32.VkKeyScanW(ord(tok)) & 0xFF
            if v and v != 0xFF:
                return v
        except Exception:                      # noqa: BLE001
            pass
    return 0


def _setup_gdi_signatures():
    """为 64 位句柄设置正确的 ctypes 签名，避免指针被截断。"""
    u32, g32, s32 = ctypes.windll.user32, ctypes.windll.gdi32, ctypes.windll.shell32
    u32.GetIconInfo.argtypes = [wintypes.HICON, ctypes.POINTER(_ICONINFO)]
    u32.GetIconInfo.restype = wintypes.BOOL
    u32.GetDC.argtypes = [wintypes.HWND]
    u32.GetDC.restype = wintypes.HDC
    u32.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
    u32.DestroyIcon.argtypes = [wintypes.HICON]
    g32.GetObjectW.argtypes = [wintypes.HGDIOBJ, ctypes.c_int, ctypes.c_void_p]
    g32.CreateCompatibleDC.argtypes = [wintypes.HDC]
    g32.CreateCompatibleDC.restype = wintypes.HDC
    g32.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
    g32.SelectObject.restype = wintypes.HGDIOBJ
    g32.GetDIBits.argtypes = [wintypes.HDC, wintypes.HBITMAP, wintypes.UINT, wintypes.UINT,
                              ctypes.c_void_p, ctypes.POINTER(_BITMAPINFOHEADER), wintypes.UINT]
    g32.GetDIBits.restype = ctypes.c_int
    g32.DeleteDC.argtypes = [wintypes.HDC]
    g32.DeleteObject.argtypes = [wintypes.HGDIOBJ]
    s32.ExtractIconExW.argtypes = [wintypes.LPCWSTR, ctypes.c_int,
                                   ctypes.POINTER(wintypes.HICON),
                                   ctypes.POINTER(wintypes.HICON), wintypes.UINT]
    s32.ExtractIconExW.restype = wintypes.UINT
    s32.SHGetFileInfoW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_void_p,
                                   wintypes.UINT, wintypes.UINT]
    s32.SHGetFileInfoW.restype = ctypes.c_ssize_t


_setup_gdi_signatures()


def _hicon_to_pil(hicon) -> Image.Image | None:
    """把 HICON 转成 RGBA PIL 图（含透明通道）。"""
    u32, g32 = ctypes.windll.user32, ctypes.windll.gdi32
    info = _ICONINFO()
    if not u32.GetIconInfo(hicon, ctypes.byref(info)):
        return None
    hbm = info.hbmColor or info.hbmMask
    bm = _BITMAP()
    g32.GetObjectW(hbm, ctypes.sizeof(bm), ctypes.byref(bm))
    w, h = bm.bmWidth, abs(bm.bmHeight)
    if not w or not h:
        return None
    hdc = u32.GetDC(0)
    memdc = g32.CreateCompatibleDC(hdc)
    old = g32.SelectObject(memdc, hbm)
    bi = _BITMAPINFOHEADER()
    bi.biSize = ctypes.sizeof(bi)
    bi.biWidth = w
    bi.biHeight = -h  # top-down
    bi.biPlanes = 1
    bi.biBitCount = 32
    bi.biCompression = 0  # BI_RGB
    buf = ctypes.create_string_buffer(w * h * 4)
    got = g32.GetDIBits(memdc, hbm, 0, h, buf, ctypes.byref(bi), 0)
    g32.SelectObject(memdc, old)
    g32.DeleteDC(memdc)
    u32.ReleaseDC(0, hdc)
    if info.hbmColor:
        g32.DeleteObject(info.hbmColor)
    if info.hbmMask:
        g32.DeleteObject(info.hbmMask)
    if not got:
        return None
    return Image.frombuffer("RGBA", (w, h), buf.raw, "raw", "BGRA", 0, 1)


_ICON_MEM: dict[tuple[str, int], Path | None] = {}


def _remember_icon(key: tuple[str, int], value: Path | None) -> None:
    if len(_ICON_MEM) >= 8192:
        _ICON_MEM.clear()
    _ICON_MEM[key] = value


def extract_file_icon(path: str, size: int = 16) -> Path | None:
    """提取文件/文件夹/快捷方式的系统图标，缓存为 PNG，返回路径。"""
    path = (path or "").strip()
    if not path:
        return None
    raw = os.path.expandvars(path)
    if path.lower().startswith(("http://", "https://", "www.")) or path.startswith("#"):
        return None
    # 内存里再记一层：每次调用都要 md5 + 建目录 + stat 缓存文件，而同一个条目
    # 在列表里会被反复取图标。命中的（含「取不到」）直接返回，不再碰磁盘。
    mem_key = (raw, size)
    if mem_key in _ICON_MEM:
        return _ICON_MEM[mem_key]
    key = hashlib.md5((raw + f"|{size}").encode("utf-8")).hexdigest()[:16]
    if not _ICON_CACHE_DIR.is_dir():
        _ICON_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    out = _ICON_CACHE_DIR / f"{key}.png"
    if out.exists():
        _remember_icon(mem_key, out)
        return out
    img = None
    hicon = None
    try:
        shell32, u32 = ctypes.windll.shell32, ctypes.windll.user32
        # 路径一：SHGetFileInfoW（支持文件夹、快捷方式、任意扩展名）
        fi = _SHFILEINFOW()
        flags = 0x100 | (0x1 if size <= 16 else 0x0)  # SHGFI_ICON | SMALL/LARGE
        ret = shell32.SHGetFileInfoW(raw, 0, ctypes.byref(fi), ctypes.sizeof(fi), flags)
        if ret and fi.hIcon:
            hicon = fi.hIcon
    except Exception as exc:
        _swallow('vstart_clone.extract_file_icon', exc)
    if hicon is None:
        try:
            # 路径二：ExtractIconExW（exe/dll 内嵌图标）
            large, small = wintypes.HICON(), wintypes.HICON()
            cnt = ctypes.windll.shell32.ExtractIconExW(raw, 0, ctypes.byref(large), ctypes.byref(small), 1)
            if cnt and (small.value or large.value):
                hicon = small.value if size <= 16 else large.value
                if not hicon:
                    hicon = large.value or small.value
        except Exception as exc:
            _swallow('vstart_clone.extract_file_icon', exc)
    if hicon is None:
        _remember_icon(mem_key, None)
        return None
    try:
        img = _hicon_to_pil(hicon)
    finally:
        try:
            ctypes.windll.user32.DestroyIcon(hicon)
        except Exception as exc:
            _swallow('vstart_clone.extract_file_icon', exc)
    if img is None:
        _remember_icon(mem_key, None)
        return None
    try:
        img = img.resize((size, size), Image.Resampling.LANCZOS)
        img.save(out)
        _remember_icon(mem_key, out)
        return out
    except Exception:
        _remember_icon(mem_key, None)
        return None


# ---------- 启动逻辑 ----------
SYSTEM_COMMANDS = {
    # 带参数的命令一律用 * 前缀走命令行启动：ShellExecuteW 只接受「一个文件」，
    # 把 "explorer.exe shell:RecycleBinFolder" 整串丢进去会直接失败（点了没反应）。
    "控制面板": "control.exe",
    "回收站": "*explorer.exe shell:RecycleBinFolder",
    "命令提示符": "cmd.exe",
    "任务管理器": "taskmgr.exe",
    "记事本": "notepad.exe",
    "计算器": "calc.exe",
    "关闭显示器": "#MonitorOff",
    "屏幕保护": "*control.exe desk.cpl,,@screensaver",
    "屏幕保护程序": "*control.exe desk.cpl,,@screensaver",
    "休眠": "*rundll32.exe powrprof.dll,SetSuspendState 0,1,0",
    "锁定计算机": "*rundll32.exe user32.dll,LockWorkStation",
    "注销": "#Logoff",
    "重启": "#Reboot",
    "关机": "#Shutdown",
    "我的电脑": "*explorer.exe shell:MyComputerFolder",
    "我的文档": "*explorer.exe shell:Personal",
    "网上邻居": "*explorer.exe shell:NetworkPlacesFolder",
    "Internet": "*explorer.exe https://www.baidu.com",
    "运行": "*explorer.exe shell:AppsFolder",
    "添加或删除程序": "*control.exe appwiz.cpl",
    "音量增加": ">1+",
    "音量减小": ">1-",
    "系统启动项": "#StartupApps",
    "一键清理系统垃圾": "#CleanJunk",
    "文件占用解锁": "#UnlockFile",
    "端口与连接查看": "#PortView",
    "健康中心": "#HealthCenter",
}


def _volume_step(delta: int) -> None:
    """模拟按音量键；每次 2% 左右（系统默认步长）。"""
    vk = 0xAF if delta > 0 else 0xAE  # VK_VOLUME_UP / VK_VOLUME_DOWN
    for _ in range(max(1, abs(delta))):
        ctypes.windll.user32.keybd_event(vk, 0, 0, 0)
        ctypes.windll.user32.keybd_event(vk, 0, 2, 0)


def _monitor_off() -> None:
    ctypes.windll.user32.PostMessageW(0xFFFF, 0x0112, 0xF170, 2)


def _local_drives() -> list[str]:
    """本机所有本地磁盘根目录（固定盘 + 可移动盘），形如 ``C:\\``。"""
    out = []
    try:
        k32 = ctypes.windll.kernel32
    except Exception:
        return out
    for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
        root = f"{letter}:\\"
        try:
            if not os.path.exists(root):
                continue
            if int(k32.GetDriveTypeW(root)) not in (2, 3):   # 可移动 / 固定
                continue
        except Exception:
            continue
        out.append(root)
    return out


def _recycle_stats() -> tuple[int, int]:
    """数回收站里“看得见的条目”，返回 (条目数, 总字节)。

    刻意不用 SHQueryRecycleBinW：某个盘回收站索引损坏时它会一直返回 0 项，
    「清空回收站」就会误以为没东西可清而直接跳过（点了没反应的元凶之一）。

    也不用简单地数 $R 文件：回收站目录里常残留只有 $R 没有 $I 的半截项
    （索引损坏留下的孤儿，资源管理器里根本不显示，还往往删不掉）。
    这里只认 $I/$R 成对的条目，和资源管理器看到的保持一致。
    """
    items = size = 0
    for root in _local_drives():
        bin_dir = os.path.join(root, "$Recycle.Bin")
        try:
            if not os.path.isdir(bin_dir):
                continue
            sids = os.listdir(bin_dir)
        except Exception:
            continue
        for sid in sids:
            sid_dir = os.path.join(bin_dir, sid)
            try:
                if not os.path.isdir(sid_dir):
                    continue
                names = os.listdir(sid_dir)
            except Exception:
                continue
            lower = {n.lower(): n for n in names}
            for name in names:
                if not name.lower().startswith("$i"):
                    continue
                pair = "$r" + name[2:]
                real = lower.get(pair.lower())
                if not real:
                    continue
                items += 1
                try:
                    size += os.path.getsize(os.path.join(sid_dir, real))
                except Exception as exc:
                    _swallow('vstart_clone._recycle_stats', exc)
    return items, size


def _force_remove_file(path: str) -> None:
    """删单个文件：先去掉只读/隐藏/系统属性，再删。"""
    try:
        ctypes.windll.kernel32.SetFileAttributesW(path, 0x80)   # FILE_ATTRIBUTE_NORMAL
    except Exception as exc:
        _swallow('vstart_clone._force_remove_file', exc)
    os.remove(path)


def _force_remove_tree(path: str) -> None:
    """删目录：先把里面每个文件的属性清干净，再整棵删掉。"""
    for base, _dirs, files in os.walk(path):
        for name in files:
            try:
                ctypes.windll.kernel32.SetFileAttributesW(os.path.join(base, name), 0x80)
            except Exception as exc:
                _swallow('vstart_clone._force_remove_tree', exc)
    shutil.rmtree(path, ignore_errors=False)


def _clear_recycle_manual() -> tuple[int, list[str]]:
    """绕开 Shell API，直接清 $Recycle.Bin 下各 SID 目录的内容。

    有些机器上 SHEmptyRecycleBinW 会直接返回错误码（0x80270000 /
    0x8000FFFF），回收站纹丝不动。那就自己删：只删 SID 目录里的
    $R/$I 文件，保留 SID 目录和 desktop.ini，Windows 会自动重建索引。
    """
    removed = 0
    errors: list[str] = []
    for root in _local_drives():
        bin_dir = os.path.join(root, "$Recycle.Bin")
        try:
            if not os.path.isdir(bin_dir):
                continue
            sids = os.listdir(bin_dir)
        except Exception:
            continue
        for sid in sids:
            sid_dir = os.path.join(bin_dir, sid)
            try:
                if not os.path.isdir(sid_dir) or os.path.islink(sid_dir):
                    continue
                children = os.listdir(sid_dir)
            except Exception:
                continue
            for name in children:
                if name.lower() == "desktop.ini":
                    continue
                path = os.path.join(sid_dir, name)
                try:
                    if os.path.isdir(path) and not os.path.islink(path):
                        _force_remove_tree(path)
                    else:
                        _force_remove_file(path)
                    removed += 1
                except Exception as exc:   # 被占用的文件删不掉，跳过继续
                    errors.append(f"{path}：{exc}")
    return removed, errors


def _recycle_sid_dirs() -> list[str]:
    """各盘回收站下的用户目录（只认严格形态 ``X:\\$Recycle.Bin\\<子目录>``）。"""
    out: list[str] = []
    for root in _local_drives():
        bin_dir = os.path.join(root, "$Recycle.Bin")
        try:
            if not os.path.isdir(bin_dir):
                continue
            names = os.listdir(bin_dir)
        except Exception:
            continue
        for name in names:
            path = os.path.join(bin_dir, name)
            try:
                if not os.path.isdir(path):
                    continue
            except Exception:
                continue
            norm = os.path.normpath(os.path.abspath(path))
            parent = os.path.dirname(norm)
            # 安全校验：父目录必须是回收站，且不能落到盘根
            if os.path.basename(parent).lower() != "$recycle.bin":
                continue
            if norm.endswith(":\\") or len(norm) < 16:
                continue
            out.append(norm)
    return out


def _clear_recycle_via_task() -> bool:
    """以 SYSTEM 身份删回收站。

    实测某些机器上（装了桌面安全类软件时）普通/管理员进程对
    ``$Recycle.Bin`` 一律“拒绝访问”，连自己刚建的空文件都删不掉，
    但 SYSTEM 令牌可以。所以这里写一个只含绝对路径的批处理，
    交给一次性计划任务以 SYSTEM 跑一遍，跑完立刻注销任务。
    """
    if not _is_admin():
        return False
    targets = _recycle_sid_dirs()
    if not targets:
        return True
    import tempfile
    import subprocess
    import time
    import uuid

    bat = os.path.join(tempfile.gettempdir(),
                       "vstart_rc_%s.bat" % uuid.uuid4().hex[:8])
    name = "VStartEmptyRecycle"
    no_win = 0x08000000
    try:
        with open(bat, "w", encoding="ascii", errors="ignore") as fh:
            fh.write("@echo off\r\n")
            for t in targets:
                if '"' in t or "%" in t:
                    continue
                # 只删 SID 目录里的东西，目录本身留着 ——
                # 连目录一起删掉会让资源管理器的“回收站”打不开
                try:
                    kids = os.listdir(t)
                except Exception:
                    continue
                for kid in kids:
                    if kid.lower() == "desktop.ini":
                        continue
                    p = os.path.join(t, kid)
                    if '"' in p or "%" in p:
                        continue
                    if os.path.isdir(p) and not os.path.islink(p):
                        fh.write('rd /s /q "%s"\r\n' % p)
                    else:
                        fh.write('del /f /q "%s"\r\n' % p)
        ps = (
            '$a = New-ScheduledTaskAction -Execute "cmd.exe" -Argument \'/c "%s"\';'
            '$p = New-ScheduledTaskPrincipal -UserId "SYSTEM" '
            '-LogonType ServiceAccount -RunLevel Highest;'
            'Register-ScheduledTask -TaskName "%s" -Action $a -Principal $p '
            '-Force | Out-Null;'
            'Start-ScheduledTask -TaskName "%s"' % (bat, name, name))
        subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy",
                        "Bypass", "-WindowStyle", "Hidden", "-Command", ps],
                       capture_output=True, timeout=60, creationflags=no_win)
        # 等任务跑完（最多约 12 秒），期间文件数不再变化就算结束
        last = -1
        for _ in range(24):
            time.sleep(0.5)
            cur = _recycle_stats()[0]
            if cur == 0 or cur == last:
                break
            last = cur
    except Exception:
        return False
    finally:
        try:
            subprocess.run(["powershell", "-NoProfile", "-Command",
                            'Unregister-ScheduledTask -TaskName "%s" '
                            '-Confirm:$false' % name],
                           capture_output=True, timeout=30,
                           creationflags=no_win)
        except Exception as exc:
            _swallow('vstart_clone._clear_recycle_via_task', exc)
        try:
            os.remove(bat)
        except Exception as exc:
            _swallow('vstart_clone._clear_recycle_via_task', exc)
    return _recycle_stats()[0] == 0


def _is_admin() -> bool:
    try:
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _run_empty_recycle_elevated() -> bool:
    """用管理员权限重新拉起自己，只做清空回收站。成功发起返回 True。"""
    try:
        exe = sys.executable
        if getattr(sys, "frozen", False):
            params = "--empty-recycle"
        else:
            params = f'"{os.path.abspath(__file__)}" --empty-recycle'
        ret = ctypes.windll.shell32.ShellExecuteW(None, "runas", exe, params, None, 0)
        return int(ret) > 32
    except Exception:
        return False


def _empty_recycle(opt: dict) -> str | None:
    """清空回收站：先走系统 API，没清干净就自己动手。

    以前只调 SHEmptyRecycleBinW 且不看返回值，它在这台机器上返回
    0x80270000（清空失败），界面上就表现成“点了没反应”。
    """
    # 固定「不提示、不显示进度、没声效」。这三个开关原来读配置，但开启
    # 「与原版共用设置」后每次启动都会被原版 Config.ini 覆盖回 false，
    # 从而弹出被主窗遮住的系统确认框（表现就是“点了没反应”），所以这里写死。
    flags = 0x7

    before, _ = _recycle_stats()
    if before == 0:
        return None

    try:
        shell32 = ctypes.windll.shell32
        shell32.SHEmptyRecycleBinW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.DWORD]
        shell32.SHEmptyRecycleBinW.restype = ctypes.c_long
        shell32.SHEmptyRecycleBinW(None, None, flags)
    except Exception as exc:
        _swallow('vstart_clone._empty_recycle', exc)

    after, _ = _recycle_stats()
    if after == 0:
        return None

    # 系统 API 没清掉（有的机器上它直接失败），改为直接删回收站目录内容。
    _clear_recycle_manual()
    after, _ = _recycle_stats()
    if after == 0:
        return None
    # 有些机器上普通/管理员进程对 $Recycle.Bin 一律拒绝访问，
    # 但 SYSTEM 令牌能删 —— 借一次性计划任务跑一遍。
    if _clear_recycle_via_task():
        return None
    after, _ = _recycle_stats()
    if after == 0:
        return None
    # 还不够权限就请管理员权限重来一次（会弹 UAC）
    if not _is_admin() and _run_empty_recycle_elevated():
        return None
    return (f"回收站没有完全清空，还剩 {after} 项。\n\n"
            "这些文件多半正被其他程序占用（或被安全软件锁着），"
            "关掉相关程序或重启电脑后再清空即可。\n\n"
            "也可以打开回收站，右键“清空回收站”手动清理。")


def _hibernate() -> None:
    # 有休眠文件就休眠，没有则由系统退化为睡眠
    ctypes.windll.powrprof.SetSuspendState(True, False, False)


def _open_startup_apps() -> str | None:
    """打开「系统启动项」管理。

    Win10/11 用设置里的「启动应用」页（能直接开关自启项）；老系统退回到
    启动文件夹（当前用户 + 所有用户各一个），至少能看到和增删自启项。
    """
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "open", "ms-settings:startupapps", None, None, 1)
        if int(ret) > 32:
            return None
    except Exception as exc:
        _swallow('vstart_clone._open_startup_apps', exc)
    try:
        subprocess.Popen(["explorer.exe", "shell:startup"])
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc)


# ---------- 修改IP地址 ----------

def _ip_ok(text: str) -> bool:
    """粗校验 IPv4：四段 0-255，不联网、不依赖第三方库。"""
    parts = str(text or "").strip().split(".")
    if len(parts) != 4:
        return False
    for p in parts:
        if not p.isdigit() or not 0 <= int(p) <= 255:
            return False
    return True


def _ip_mask_from_prefix(prefix) -> str:
    try:
        p = max(0, min(32, int(prefix)))
    except Exception:
        p = 24
    bits = (0xFFFFFFFF << (32 - p)) & 0xFFFFFFFF if p else 0
    return ".".join(str((bits >> s) & 0xFF) for s in (24, 16, 8, 0))


def _ip_prefix_from_mask(mask: str) -> int:
    try:
        n = 0
        for part in str(mask).split("."):
            n = (n << 8) | (int(part) & 0xFF)
        return bin(n).count("1")
    except Exception:
        return 24


def _ip_read_adapters():
    """读当前处于连接状态的网卡及其 IPv4 配置。返回 (列表, 错误文本)。"""
    ps = (
        "$OutputEncoding=[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
        "$a=@{};"
        "Get-CimInstance Win32_NetworkAdapter | "
        "  Where-Object { $_.NetConnectionStatus -eq 2 } | "
        "  ForEach-Object { $a[[int]$_.InterfaceIndex] = $_.NetConnectionID };"
        "Get-CimInstance Win32_NetworkAdapterConfiguration -Filter 'IPEnabled=True' | "
        "ForEach-Object {"
        "  [pscustomobject]@{"
        "    name=[string]$a[[int]$_.InterfaceIndex];"
        "    ip=[string](($_.IPAddress | Where-Object { $_ -match '^\\d+\\.' }) | "
        "        Select-Object -First 1);"
        "    mask=[string](($_.IPSubnet | Where-Object { $_ -match '^\\d+\\.' }) | "
        "        Select-Object -First 1);"
        "    gw=[string](($_.DefaultIPGateway | Where-Object { $_ -match '^\\d+\\.' }) | "
        "        Select-Object -First 1);"
        "    dns=[string](($_.DNSServerSearchOrder | "
        "        Where-Object { $_ -match '^\\d+\\.' }) -join ',');"
        "    dhcp=[bool]$_.DHCPEnabled"
        "  }"
        "} | Where-Object { $_.name } | ConvertTo-Json -Compress"
    )
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, encoding="utf-8",
                           errors="replace", timeout=25,
                           creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as exc:
        return [], "读取网卡信息失败：%s" % exc
    out = (r.stdout or "").strip()
    if not out:
        return [], "没有读到处于连接状态的网卡"
    try:
        data = json.loads(out)
    except Exception:
        return [], "网卡信息解析失败"
    if isinstance(data, dict):
        data = [data]
    rows = []
    for it in data if isinstance(data, list) else []:
        try:
            name = str(it.get("name") or "").strip()
            if not name:
                continue
            rows.append({
                "name": name,
                "ip": str(it.get("ip") or "").strip(),
                "mask": str(it.get("mask") or "").strip() or "255.255.255.0",
                "gw": str(it.get("gw") or "").strip(),
                "dns": [x.strip() for x in str(it.get("dns") or "").split(",") if x.strip()],
                "dhcp": bool(it.get("dhcp")),
            })
        except Exception as exc:
            _swallow('vstart_clone._ip_read_adapters.row', exc)
    return rows, "" if rows else "没有读到处于连接状态的网卡"


def _ip_apply(cmds: list) -> str | None:
    """执行 netsh 命令序列。非管理员时整体提权到管理员窗口里跑。"""
    def _is_admin() -> bool:
        try:
            return bool(ctypes.windll.shell32.IsUserAnAdmin())
        except Exception:
            return False

    if _is_admin():
        for c in cmds:
            try:
                r = subprocess.run(c, shell=True, capture_output=True, text=True,
                                   encoding="gbk", errors="replace", timeout=30,
                                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            except Exception as exc:
                return "执行失败：%s" % exc
            if r.returncode != 0:
                msg = (r.stdout or "") + (r.stderr or "")
                return "命令被拒绝：%s" % (msg.strip()[:200] or "未知原因")
        return None

    # 没有管理员权限：写一个临时 bat，用 runas 拉起，用户点一下 UAC 即可
    try:
        bat = Path(os.environ.get("TEMP", ".")) / ("vstart_setip_%d.bat" % os.getpid())
        body = ["@echo off", "chcp 936 >nul"] + list(cmds) + ["exit /b 0"]
        with open(bat, "w", encoding="gbk", errors="replace", newline="\r\n") as fh:
            fh.write("\n".join(body))
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "runas", "cmd.exe", '/c "%s"' % bat, None, 1)
        if int(ret) <= 32:
            return "提权被取消，IP 没有改动"
        return None
    except Exception as exc:
        return "提权失败：%s" % exc


def _open_ip_dialog() -> str | None:
    """「修改IP地址」：列出活动网卡，可切自动获取(DHCP)或填静态地址。"""
    root = getattr(tk, "_default_root", None)
    if root is None:
        return "没有可用的窗口"
    fnt = ("Microsoft YaHei UI", 9)
    d = tk.Toplevel(root)
    d.title("修改IP地址")
    # 父窗口要是收起状态（比如被误 withdraw），transient 会把本窗口一起藏掉
    try:
        if root.winfo_viewable():
            d.transient(root)
    except Exception:
        pass
    d.resizable(False, False)
    d.configure(bg="#F3F4F6")

    state = {"rows": [], "i": 0, "busy": False}
    var_adapt = tk.StringVar()
    var_dhcp = tk.BooleanVar(value=True)
    var_ip = tk.StringVar(); var_mask = tk.StringVar()
    var_gw = tk.StringVar(); var_dns1 = tk.StringVar(); var_dns2 = tk.StringVar()
    var_now = tk.StringVar(value="正在读取网卡…")
    var_msg = tk.StringVar(value="")

    head = tk.Frame(d, bg="#F3F4F6")
    head.pack(fill="x", padx=14, pady=(12, 4))
    tk.Label(head, text="网卡", bg="#F3F4F6", fg="#454C55", font=fnt).pack(side="left")
    combo = ttk.Combobox(head, textvariable=var_adapt, state="readonly", width=34)
    combo.pack(side="left", padx=(8, 0), fill="x", expand=True)

    nowbox = tk.Frame(d, bg="#F3F4F6")
    nowbox.pack(fill="x", padx=14, pady=(2, 6))
    tk.Label(nowbox, textvariable=var_now, bg="#F3F4F6", fg="#7A828C", font=("Microsoft YaHei UI", 8),
             justify="left", anchor="w", wraplength=420).pack(fill="x")

    mode = tk.Frame(d, bg="#F3F4F6")
    mode.pack(fill="x", padx=14)
    tk.Radiobutton(mode, text="自动获取（DHCP）", variable=var_dhcp, value=True,
                   bg="#F3F4F6", fg="#1F2328", font=fnt, activebackground="#F3F4F6",
                   command=lambda: _sync_enable()).pack(side="left")
    tk.Radiobutton(mode, text="手动设置", variable=var_dhcp, value=False,
                   bg="#F3F4F6", fg="#1F2328", font=fnt, activebackground="#F3F4F6",
                   command=lambda: _sync_enable()).pack(side="left", padx=(14, 0))

    grid = tk.Frame(d, bg="#F3F4F6")
    grid.pack(fill="x", padx=14, pady=(6, 4))
    fields = []
    for r, (label, var, hint) in enumerate((
            ("IP 地址", var_ip, "如 192.168.0.50"),
            ("子网掩码", var_mask, "如 255.255.255.0"),
            ("默认网关", var_gw, "如 192.168.0.1"),
            ("首选 DNS", var_dns1, "可留空"),
            ("备用 DNS", var_dns2, "可留空"))):
        tk.Label(grid, text=label, bg="#F3F4F6", fg="#454C55", font=fnt,
                 width=8, anchor="e").grid(row=r, column=0, sticky="e", pady=2)
        ent = tk.Entry(grid, textvariable=var, font=fnt, width=22, bd=1, relief="solid")
        ent.grid(row=r, column=1, sticky="w", padx=6, pady=2)
        tk.Label(grid, text=hint, bg="#F3F4F6", fg="#9AA1AA",
                 font=("Microsoft YaHei UI", 8)).grid(row=r, column=2, sticky="w")
        fields.append(ent)
    grid.grid_columnconfigure(2, weight=1)

    msg = tk.Label(d, textvariable=var_msg, bg="#F3F4F6", fg="#1F7A3C",
                   font=("Microsoft YaHei UI", 8), justify="left", anchor="w", wraplength=420)
    msg.pack(fill="x", padx=14)

    bar = tk.Frame(d, bg="#F3F4F6")
    bar.pack(fill="x", padx=14, pady=(4, 12))
    btn_apply = tk.Button(bar, text="应用", bd=0, bg="#0A84FF", fg="#FFFFFF", padx=16,
                          font=fnt, cursor="hand2", command=lambda: _apply())
    btn_apply.pack(side="left")
    tk.Button(bar, text="打开网络连接", bd=0, bg="#E4E7EB", padx=10, font=("Microsoft YaHei UI", 8),
              command=lambda: subprocess.Popen(["control.exe", "ncpa.cpl"],
                                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
              ).pack(side="left", padx=8)
    tk.Button(bar, text="关闭", bd=0, bg="#E4E7EB", padx=10, font=("Microsoft YaHei UI", 8),
              command=d.destroy).pack(side="right")

    def _sync_enable() -> None:
        st = "disabled" if var_dhcp.get() else "normal"
        for e in fields:
            e.configure(state=st)

    def _show(i: int) -> None:
        rows = state["rows"]
        if not 0 <= i < len(rows):
            return
        state["i"] = i
        a = rows[i]
        var_adapt.set(a["name"])
        var_dhcp.set(bool(a["dhcp"]))
        var_ip.set(a["ip"])
        var_mask.set(a["mask"] or "255.255.255.0")
        var_gw.set(a["gw"])
        dns = a["dns"] if isinstance(a["dns"], list) else []
        var_dns1.set(dns[0] if dns else "")
        var_dns2.set(dns[1] if len(dns) > 1 else "")
        var_now.set("当前：%s · IP %s / %s · 网关 %s · DNS %s" % (
            "自动获取" if a["dhcp"] else "手动设置",
            a["ip"] or "-", a["mask"] or "-", a["gw"] or "-",
            "、".join(dns) if dns else "-"))
        _sync_enable()

    def _reload(done_text: str = "") -> None:
        """读一次网卡配置并刷新界面。查询约 0.5~1 秒，直接同步做，
        比跨线程 after 更稳（Tk 的 after 在别的线程里偶尔不触发）。"""
        var_msg.set(done_text or "")
        var_now.set("正在读取网卡…")
        try:
            btn_apply.configure(state="disabled")
            d.update_idletasks()
        except Exception:
            pass
        rows, err = ([], "读取失败")
        try:
            rows, err = _ip_read_adapters()
        except Exception as exc:
            err = "读取网卡失败：%s" % exc
        state["rows"] = rows
        combo.configure(values=[r["name"] for r in rows])
        if rows:
            _show(0)
            if done_text:
                var_msg.set(done_text)
        else:
            var_now.set(err or "没有可用网卡")
            var_msg.set("")
        state["busy"] = False
        try:
            btn_apply.configure(state="normal")
        except Exception:
            pass

    def _apply() -> None:
        rows = state["rows"]
        if not 0 <= state["i"] < len(rows):
            return
        name = rows[state["i"]]["name"]
        cmds = []
        if var_dhcp.get():
            cmds.append('netsh interface ipv4 set address name="%s" source=dhcp' % name)
            cmds.append('netsh interface ipv4 set dnsservers name="%s" source=dhcp' % name)
        else:
            ip, mask = var_ip.get().strip(), var_mask.get().strip()
            gw = var_gw.get().strip()
            d1, d2 = var_dns1.get().strip(), var_dns2.get().strip()
            if not _ip_ok(ip):
                var_msg.set("IP 地址格式不对"); msg.configure(fg="#C00000"); return
            if not _ip_ok(mask):
                var_msg.set("子网掩码格式不对"); msg.configure(fg="#C00000"); return
            if gw and not _ip_ok(gw):
                var_msg.set("默认网关格式不对"); msg.configure(fg="#C00000"); return
            for tag, v in (("首选 DNS", d1), ("备用 DNS", d2)):
                if v and not _ip_ok(v):
                    var_msg.set("%s 格式不对" % tag); msg.configure(fg="#C00000"); return
            cmds.append('netsh interface ipv4 set address name="%s" static %s %s %s'
                        % (name, ip, mask, gw or "none"))
            if d1:
                cmds.append('netsh interface ipv4 set dnsservers name="%s" static %s primary'
                            % (name, d1))
                if d2:
                    cmds.append('netsh interface ipv4 add dnsservers name="%s" %s index=2'
                                % (name, d2))
            else:
                cmds.append('netsh interface ipv4 set dnsservers name="%s" source=dhcp' % name)
        err = _ip_apply(cmds)
        if err:
            var_msg.set(err); msg.configure(fg="#C00000"); return
        msg.configure(fg="#1F7A3C")
        _reload("已提交修改，正在刷新状态…")
        try:
            d.after(2500, lambda: _reload("已应用"))
        except Exception:
            pass

    combo.bind("<<ComboboxSelected>>",
               lambda _e: _show(list(combo["values"]).index(var_adapt.get())
                                if var_adapt.get() in list(combo["values"]) else 0))

    d.update_idletasks()
    try:
        w = max(470, d.winfo_reqwidth())
        h = max(430, d.winfo_reqheight())
        x = root.winfo_rootx() + 80
        y = root.winfo_rooty() + 60
        d.geometry("%dx%d+%d+%d" % (w, h, x, y))
    except Exception:
        pass
    d.bind("<Escape>", lambda _e: d.destroy())
    d.grab_set()
    _reload()
    d.wait_window()
    return None


# 一键清理只动这些白名单目录，别的地方一概不碰
JUNK_DIRS = (
    "%TEMP%",
    r"%SystemRoot%\Temp",
    r"%SystemRoot%\Prefetch",
    r"%SystemRoot%\SoftwareDistribution\Download",
    r"%LOCALAPPDATA%\Microsoft\Windows\INetCache",
    r"%LOCALAPPDATA%\Microsoft\Windows\Explorer",
)


def _clean_junk(opt: dict) -> str | None:
    """一键清理系统垃圾：临时文件、更新缓存、缩略图缓存 + 清空回收站。

    只删白名单目录里的文件；占用中/无权限的直接跳过（不报错、不中断）。
    另外做一轮深度清理：空目录、零字节文件、超长路径文件（>260 字符）。
    打完收工弹一个「删了多少、释放多少」的统计。
    """
    if opt.get("confirm_sys_danger", True):
        if not messagebox.askyesno(
                "一键清理系统垃圾",
                "将清理临时文件、系统更新缓存、缩略图缓存，并清空回收站。\n"
                "同时清理临时目录里的空目录、零字节文件、超长路径文件。\n"
                "正在被程序占用的文件会自动跳过。\n\n确定继续？"):
            return None

    freed = files = skipped = 0
    # onefile 版 exe 自己就解压在 %TEMP%\_MEIxxxx 里，删掉它等于自杀
    meipass = str(getattr(sys, "_MEIPASS", "") or "")

    def purge(root: Path) -> None:
        nonlocal freed, files, skipped
        try:
            entries = list(os.scandir(root))
        except Exception:
            return
        for de in entries:
            try:
                if meipass and os.path.normcase(de.path).startswith(
                        os.path.normcase(meipass)):
                    continue
                st = de.stat(follow_symlinks=False)
                # 不跟符号链接 / 目录联接走，避免清到别处去
                if getattr(st, "st_file_attributes", 0) & 0x400:
                    continue
                if de.is_dir(follow_symlinks=False):
                    purge(Path(de.path))
                    try:
                        os.rmdir(de.path)      # 只删空目录
                    except Exception as exc:
                        _swallow('vstart_clone.purge', exc)
                    continue
                size = st.st_size
                os.remove(de.path)
                freed += size
                files += 1
            except Exception:
                skipped += 1

    # 深度清理先跑：空目录 / 零字节文件 / 超长路径。只动同一批白名单目录，
    # 超长路径用 \\?\ 前缀访问，普通 API 到不了 260 字符以上。
    # 放在普通清理之前，统计数字才是「这三类各有多少」，不会被普通清理先删掉。
    extra = {}
    try:
        extra = sys_tools.clean_extra_junk(
            [os.path.expandvars(d) for d in JUNK_DIRS],
            exclude=[meipass] if meipass else ())
        freed += int(extra.get("freed", 0) or 0)
    except Exception as exc:
        _swallow('vstart_clone._clean_junk.extra', exc)

    for d in JUNK_DIRS:
        p = Path(os.path.expandvars(d))
        if p.is_dir():
            purge(p)
    try:
        _empty_recycle(opt)
    except Exception as exc:
        _swallow('vstart_clone._clean_junk', exc)
    detail = ""
    if extra:
        detail = (f"\n深度清理：空目录 {extra.get('empty_dirs', 0)} 个，"
                  f"零字节文件 {extra.get('zero_files', 0)} 个，"
                  f"超长路径 {extra.get('long_files', 0)} 个。")
    messagebox.showinfo(
        "一键清理系统垃圾",
        f"已删除 {files} 个文件，释放 {freed / 1048576:.1f} MB。\n"
        f"跳过 {skipped} 个正在使用或无权限的文件。" + detail)
    return None


def _run_command_line(command: str, workdir: str | None = None) -> str | None:
    """把 ``rundll32.exe a.dll,Func`` 这类命令行拆成 argv 直接启动。"""
    import shlex
    try:
        parts = [p.strip('"') for p in shlex.split(command, posix=False) if p.strip()]
    except ValueError:
        parts = command.split()
    if not parts:
        return "空命令"
    try:
        subprocess.Popen(parts, cwd=workdir or None, close_fds=True)
        return None
    except Exception as exc:  # noqa: BLE001
        return str(exc)


def _shell_open(target: str, params: str | None = None) -> bool:
    """ShellExecuteW 打开，成功返回 True。"""
    try:
        se = ctypes.windll.shell32.ShellExecuteW
        se.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                       wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
        se.restype = ctypes.c_void_p
        ret = se(None, "open", target, params, None, 1)
        return int(ret or 0) > 32
    except Exception:
        return False


def _ie_exe() -> list[str]:
    """系统里所有 iexplore.exe 候选路径（Win10/11 一般只有第一条存在）。"""
    out = []
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if base:
            out.append(os.path.join(base, "Internet Explorer", "iexplore.exe"))
    out.append(os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                            "System32", "iexplore.exe"))
    return [p for p in out if os.path.isfile(p)]


_BROWSER_EXES = ("chrome.exe", "msedge.exe", "firefox.exe", "360se.exe",
                 "360chrome.exe", "qqbrowser.exe", "opera.exe", "brave.exe")


def _looks_like_real_browser(path: str) -> bool:
    """几百 KB 的那种「Chrome.exe」是绿色版的启动壳，不转发 URL 参数，
    真身（App\\chrome.exe）一般有 2 MB 以上。"""
    try:
        return bool(path) and os.path.isfile(path) and \
            os.path.getsize(path) >= 500 * 1024
    except OSError:
        return False


def _registered_browser() -> str:
    """从注册表 App Paths 里找真正注册过的浏览器（Chrome/Edge/Firefox…）。"""
    try:
        import winreg
        for name in _BROWSER_EXES:
            sub = r"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\%s" % name
            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                try:
                    with winreg.OpenKey(hive, sub) as key:
                        p = str(winreg.QueryValue(key, None) or "").strip('"')
                    if p and os.path.isfile(p) and _looks_like_real_browser(p):
                        return p
                except OSError:
                    continue
    except Exception as exc:                    # noqa: BLE001
        _swallow('vstart_clone._registered_browser', exc)
    return ""


def _find_browser_near(path: str) -> str:
    """配置的路径是启动器壳时，在它旁边的目录（最多往下 3 层）找真身。

    绿色版 Chrome 的布局通常是 `<目录>\Chrome.exe`（壳）+
    `<目录>\App\chrome.exe`（真身）。换一台机器、浏览器还没启动时，
    「正在运行的进程」这条路走不通，就靠这里把它翻出来。
    """
    try:
        root = os.path.dirname(os.path.abspath(path))
        if not root or not os.path.isdir(root):
            return ""
        base_depth = root.rstrip("\\/").count(os.sep)
        hits: list[str] = []
        for dirpath, dirnames, filenames in os.walk(root):
            if dirpath.rstrip("\\/").count(os.sep) - base_depth > 3:
                dirnames[:] = []
                continue
            if len(dirnames) > 60:
                dirnames[:] = dirnames[:60]
            for f in filenames:
                if f.lower() in _BROWSER_EXES:
                    p = os.path.join(dirpath, f)
                    if _looks_like_real_browser(p):
                        hits.append(p)
            if len(hits) > 4:
                break
        if not hits:
            return ""
        want = os.path.basename(path).lower()
        for p in hits:
            if os.path.basename(p).lower() == want:
                return p
        return hits[0]
    except Exception as exc:                    # noqa: BLE001
        _swallow('vstart_clone._find_browser_near', exc)
        return ""


def _running_browser_exe() -> str:
    """从正在运行的浏览器进程里取 exe 路径。

    绿色版 / 便携版浏览器（exe 与 App 子目录那种布局）注册表里只写了半套 URL 关联，
    ShellExecuteW 会返回成功但桌面上什么都不弹——「搜索没反应」就是这么来的。
    进程自己跑着，路径不会骗人，直接拿它开新标签最靠得住。
    """
    try:
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        TH32CS_SNAPPROCESS = 0x00000002

        class PROCESSENTRY32(ctypes.Structure):
            _fields_ = [("dwSize", wintypes.DWORD),
                        ("cntUsage", wintypes.DWORD),
                        ("th32ProcessID", wintypes.DWORD),
                        ("th32DefaultHeapID", ctypes.POINTER(ctypes.c_ulong)),
                        ("th32ModuleID", wintypes.DWORD),
                        ("cntThreads", wintypes.DWORD),
                        ("th32ParentProcessID", wintypes.DWORD),
                        ("pcPriClassBase", ctypes.c_long),
                        ("dwFlags", wintypes.DWORD),
                        ("szExeFile", ctypes.c_char * 260)]

        qfpi = ctypes.windll.kernel32.QueryFullProcessImageNameW
        qfpi.argtypes = [wintypes.HANDLE, wintypes.DWORD,
                         wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
        qfpi.restype = wintypes.BOOL

        snap = k32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
        if not snap or int(snap) == -1:
            return ""
        found: list[str] = []
        try:
            pe = PROCESSENTRY32()
            pe.dwSize = ctypes.sizeof(PROCESSENTRY32)
            ok = k32.Process32First(snap, ctypes.byref(pe))
            while ok:
                name = pe.szExeFile.decode("mbcs", "ignore").lower()
                if name in _BROWSER_EXES:
                    h = k32.OpenProcess(0x1000, False, pe.th32ProcessID)
                    if h:
                        try:
                            buf = ctypes.create_unicode_buffer(1024)
                            n = wintypes.DWORD(1024)
                            if qfpi(h, 0, buf, ctypes.byref(n)) and buf.value:
                                found.append(buf.value)
                        finally:
                            k32.CloseHandle(h)
                ok = k32.Process32Next(snap, ctypes.byref(pe))
        finally:
            k32.CloseHandle(snap)
        for pref in ("chrome.exe", "msedge.exe", "firefox.exe"):
            for p in found:
                if p.lower().endswith(pref) and os.path.isfile(p):
                    return p
        for p in found:
            if os.path.isfile(p):
                return p
        return ""
    except Exception as exc:                    # noqa: BLE001
        _swallow('vstart_clone._running_browser_exe', exc)
        return ""


def open_url(url: str, opt: dict | None = None) -> str | None:
    """按高级设置「打开方式」打开网址，返回错误文字或 None。

    以前网址条目一律走 launch_entry 的 ShellExecute 分支，导致「使用 IE /
    使用自定义浏览器」两个选项形同虚设——不管你选哪个都用系统默认浏览器打开。
    现在所有网址入口（快捷方式、系统功能、托盘菜单）都汇到这里。
    """
    opt = opt or {}
    mode = str(opt.get("browser_mode") or "系统默认浏览器").strip()
    custom = str(opt.get("browser_path") or "").strip()
    if mode == "使用 IE":
        for exe in _ie_exe():
            if _shell_open(exe, url):
                return None
            try:
                subprocess.Popen([exe, url])
                return None
            except Exception:
                continue
        return ("没有找到 iexplore.exe（这台机器可能已经卸载 Internet Explorer），\n"
                "请在「设置 - 打开方式」里改回系统默认浏览器。")
    if mode == "使用自定义浏览器":
        # 绿色版浏览器常见一个几百 KB 的启动器壳（如 F:\Chrome\Chrome.exe），
        # 它是 2021 年的引导程序，启动后根本不转发命令行 URL——「搜索没反应」
        # 就是它。真身一般在同一目录的 App\ 下。所以壳不当作浏览器，往后让。
        cands: list[str] = []
        if _looks_like_real_browser(custom):
            cands.append(custom)
        live = _running_browser_exe()
        if live and live not in cands:
            cands.append(live)
        if custom and os.path.isfile(custom) and not _looks_like_real_browser(custom):
            # 配置的是启动器壳：先找真身，壳放最后兜底
            near = _find_browser_near(custom)
            if near and near not in cands:
                cands.append(near)
        if custom and os.path.isfile(custom) and custom not in cands:
            cands.append(custom)
        if not cands:
            return f"自定义浏览器路径无效：{custom or '（未填写）'}"
        last_err = ""
        for exe in cands:
            if _shell_open(exe, url):
                if exe != custom:
                    opt["browser_path"] = exe        # 顺手把配置改对
                return None
            try:
                subprocess.Popen([exe, url])
                if exe != custom:
                    opt["browser_path"] = exe
                return None
            except Exception as exc:            # noqa: BLE001
                last_err = str(exc)
                continue
        return last_err or f"自定义浏览器路径无效：{custom}"
    # 系统默认浏览器：绿色版浏览器的 URL 关联常常是坏的，ShellExecute 会
    # 「假成功」。先用正在运行的浏览器进程自己的 exe 开，实在没有才交给系统。
    exe = _running_browser_exe() or _registered_browser()
    if exe:
        try:
            subprocess.Popen([exe, url])
            return None
        except Exception as exc:                # noqa: BLE001
            _swallow('vstart_clone.open_url', exc)
    if _shell_open(url):
        return None
    try:
        os.startfile(url)                      # noqa: S606
        return None
    except Exception as exc:
        return str(exc)


# 由主窗口注册的「软件内关机/重启」接管钩子。
#
# 为什么需要它：Windows 在关机前只发一条 WM_QUERYENDSESSION，关机、重启、
# 关闭电源共用同一条消息，用户态拿不到区别。所以想吃准「关机」和「重启」，
# 只能从**发起端**下手——软件自己点的关机/重启，这里天然知道是哪一种，
# 于是可以先跑「关机前 / 重启前」任务，再调 shutdown.exe。
# 签名：(kind, opt) -> bool，kind ∈ {"shutdown","restart"}，返回 True 表示已处理。
_POWER_HOOK = None


def set_power_hook(fn) -> None:
    global _POWER_HOOK
    _POWER_HOOK = fn


# 主窗口引用：系统功能里的「文件占用解锁 / 端口查看 / 健康中心」需要父窗口，
# 而 launch_entry 是模块级函数，只能从这里拿。
_MAIN_WINDOW = None


def set_main_window(win) -> None:
    global _MAIN_WINDOW
    _MAIN_WINDOW = win


def _dialog_master():
    win = _MAIN_WINDOW
    if win is not None:
        try:
            if win.winfo_exists():
                return win
        except Exception:
            pass
    root = getattr(tk, "_default_root", None)
    if root is None:
        raise RuntimeError("主窗口还没准备好，请从 MStart 界面里打开这个功能")
    return root


def _health_app():
    """健康中心要读配置、重建索引，优先给主窗口本体。"""
    return _MAIN_WINDOW if hasattr(_MAIN_WINDOW, "cfg") else None


def launch_entry(entry: dict, opt: dict | None = None) -> str | None:
    """启动一个应用。使用 ShellExecuteW 直接执行（与原版一致，开销最小），返回错误或 None。

    opt 传入当前选项时，会遵守“相对路径 / 资源管理器打开目录 / 第三方程序打开文件夹 /
    窗口状态”等设置；不传则保持旧的默认行为。
    """
    opt = opt or {}
    target = (entry.get("path") or "").strip()
    icon = (entry.get("icon") or "").strip()
    name = (entry.get("name") or "").strip()
    params = (entry.get("param") or "").strip()
    workdir = (entry.get("workdir") or "").strip()
    if not target:
        target = SYSTEM_COMMANDS.get(name, "")
    if not target:
        return "未设置启动目标"
    is_url = target.lower().startswith(("http://", "https://", "www."))
    # 网址一律交给 open_url：它会按「打开方式」决定用 IE、自定义浏览器还是系统默认
    if is_url:
        if target.lower().startswith("www."):
            target = "https://" + target
        return open_url(target, opt)
    if (opt.get("relative_path") and not is_url and not target.startswith("#")
            and not os.path.isabs(target)):
        target = str((APP_DIR / target).resolve())
    # U盘/移动盘盘符漂移：原路径没了就按卷序列号把当前盘符找回来
    if not target.startswith("#") and not target.startswith(">"):
        fixed, why = pathres.fix(entry)
        if fixed and fixed != target:
            target = fixed
            entry["path"] = fixed           # 顺手把新盘符写回，下次更快
        elif why:
            return why
    # 原版系统功能的特殊写法（#ShutDown、>1+ 等）
    low = target.lower()
    if low in ("#monitoroff", "#monitor"):
        try:
            _monitor_off()
            return None
        except Exception as exc:
            return str(exc)
    if low in ("#screensavers", "#screensaver"):
        return _run_command_line("control.exe desk.cpl,,@screensaver")
    if low in ("#dormancy", "#suspend", "#sleep", "#hibernate"):
        try:
            _hibernate()
            return None
        except Exception as exc:
            return str(exc)
    if low in ("#emptyrecycle", "#recyclebin", "#emptyrecyclebin"):
        try:
            return _empty_recycle(opt)
        except Exception as exc:
            return str(exc)
    if low in ("#startupapps", "#startup", "#startupitems"):
        return _open_startup_apps()
    if low in ("#cleanjunk", "#cleanup", "#cleantemp", "#cleansystem"):
        return _clean_junk(opt)
    if low in ("#unlockfile", "#filelock", "#unlockhandle"):
        try:
            sys_tools.open_file_unlock_dialog(_dialog_master())
            return None
        except Exception as exc:
            return str(exc)
    if low in ("#portview", "#ports", "#netstat", "#connections"):
        try:
            sys_tools.open_ports_dialog(_dialog_master())
            return None
        except Exception as exc:
            return str(exc)
    if low in ("#healthcenter", "#health", "#healthcheck"):
        try:
            sys_tools.open_health_center(_dialog_master(), _health_app())
            return None
        except Exception as exc:
            return str(exc)
    if low in ("#setip", "#ipconfig", "#ipaddress", "#modifyip"):
        return _open_ip_dialog()
    if low in ("#shutdown", "#reboot", "#restart", "#logoff", "#logout"):
        flag = {"#shutdown": "/s", "#reboot": "/r", "#restart": "/r",
                "#logoff": "/l", "#logout": "/l"}[low]
        # 关机 / 重启先交给主窗口：它会跑完「关机前 / 重启前」计划任务再执行。
        # 注销不经过这条路（注销没有「注销前任务」的语义需求，保持原样）。
        if low != "#logoff" and low != "#logout" and callable(_POWER_HOOK):
            kind = "shutdown" if low == "#shutdown" else "restart"
            try:
                if _POWER_HOOK(kind, opt):
                    return None
            except Exception as exc:
                _swallow('vstart_clone.launch_entry.power', exc)
        if low in ("#shutdown", "#reboot", "#restart") and opt.get("confirm_sys_danger", True):
            if not messagebox.askyesno("系统功能", "确定要执行关机/重启吗？"):
                return None
        try:
            subprocess.Popen(["shutdown.exe", flag, "/t", "0"])
            return None
        except Exception as exc:
            return str(exc)
    if low.startswith(">1"):
        try:
            _volume_step(2 if low.endswith("+") else -2)
            return None
        except Exception as exc:
            return str(exc)
    if target.startswith("?"):
        target = "control.exe " + target[1:]
        return _run_command_line(target)
    for k, v in {"#ControlPanel": "control.exe",
                 "#RecycleBin": "explorer.exe shell:RecycleBinFolder"}.items():
        if k.lower() == low:
            target = v
            break
    for var, val in (("%systempath%", os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32")),
                     ("%windir%", os.environ.get("WINDIR", r"C:\Windows")),
                     ("%systemroot%", os.environ.get("SystemRoot", r"C:\Windows"))):
        target = target.replace(var, val)
    target = os.path.expandvars(target)
    if target.startswith("*"):
        # 原版 * 前缀 = 直接命令行执行（可带参数），不能整串丢给 ShellExecute
        return _run_command_line(target[1:].strip(), workdir or None)
    for ch in ("?", ">"):
        if target.startswith(ch):
            target = target[1:]
            break
    if target.startswith("www."):
        target = "https://" + target
    # 文件夹：按用户选择的方式打开
    if os.path.isdir(target):
        third = str(opt.get("folder_app") or "").strip()
        if opt.get("folder_third_party") and third and os.path.isfile(third):
            try:
                subprocess.Popen([third, target], cwd=os.path.dirname(third) or None)
                return None
            except Exception as exc:  # noqa: BLE001
                return str(exc)
        if opt.get("open_dir_explorer"):
            try:
                subprocess.Popen(["explorer", "/e,", os.path.normpath(target)])
                return None
            except Exception as exc:  # noqa: BLE001
                return str(exc)
    # 一格写「程序 参数」的条目（系统功能里的回收站就是
    # explorer.exe shell:RecycleBinFolder）：整串当文件名丢给 ShellExecuteW
    # 必然失败，表现就是「点了没反应 / 提示找不到文件」。这里统一把首段
    # 拆出来当可执行文件，剩下的当参数——用户自己这么写也能用。
    if (not params and " " in target
            and not os.path.isfile(target) and not os.path.isdir(target)):
        _head, _, _rest = target.partition(" ")
        _head = _head.strip().strip('"')
        _rest = _rest.strip()
        _exe = _head if os.path.isfile(_head) else (shutil.which(_head) or "")
        if _exe and _rest:
            target, params = _exe, _rest
    # 窗口状态：1 正常 / 2 最小化 / 3 最大化
    show = {"2": 7, "3": 3}.get(str(entry.get("window") or "1"), 1)
    try:
        ret = ctypes.windll.shell32.ShellExecuteW(
            None, "open", target, params or None, workdir or None, show)
        if int(ret) <= 32:
            return f"ShellExecute 失败（代码 {ret}）"
        return None
    except Exception as exc:
        return str(exc)


# ---------- 原版外观菜单 ----------
def _mn(label: str) -> dict:
    """把 Delphi 风格 "删除(&D)" 转成 Tk 支持的下划线写法。

    Tk 的 Menu 不认 &，直接把 & 留着会显示成 "(&D)"。这里去掉 &，
    并把 underline 指到括号里的字母上，视觉上就是「下划线 + 字母」。
    """
    m = re.search(r"\(&(.)\)", label)
    if not m:
        return {"label": label}
    clean = label[:m.start()] + "(" + m.group(1) + ")" + label[m.end():]
    return {"label": clean, "underline": m.start() + 1}


MENU_SPECS = {
    "main": {"file": MENUS / "main.png", "separators": [68, 140, 236, 260, 284], "bottom": 312,
             "checks": True,
             # 分隔线颜色（底图里不再画线，见 PopupMenu._make_base）
             "sep": (176, 176, 176), "sep_hi": (241, 241, 241),
             "items": [i for i in menu_features.MAIN_MENU if i]},
    "cat": {"file": MENUS / "cat.png", "separators": [72, 120, 144, 216, 240, 288], "bottom": 311,
            "sep": (128, 128, 128), "sep_hi": (255, 255, 255),
            "items": [i for i in menu_features.CAT_MENU if i],
            # 原版截图里没有的命令，接在菜单底部（见 PopupMenu._append_extra）
            "extra": [("从浏览器导入书签…", "import_bookmarks")]},
    "app": {"file": MENUS / "app.png", "separators": [140, 164, 212, 284, 332], "bottom": 403,
            "sep": (128, 128, 128), "sep_hi": (255, 255, 255),
            "items": [i for i in menu_features.APP_MENU if i],
            # 最上方两条本程序新增的命令：扫盘里的 exe / 失效条目处理
            "pre": [("扫描指定盘符的 exe…", "scan_drives"),
                    ("失效处理", "fix_invalid")],
            # 空白栏目里右键（没有条目可点时）也要能进导入，否则新栏目里根本找不到入口
            "extra": [("从浏览器导入书签…", "import_bookmarks")]},
}


# 二级菜单入口表（当前没有菜单项需要展开二级，留空）。
# 原来这里挂的是「软件更新 ▸ 检查更新/自动更新」，原版没有这个二级菜单，
# 已改回原版那一条「检查升级(&U)...」，见 MENU_INSERTS。
SUBMENUS = {}

# 原版主菜单里「检查升级(&U)...」夹在「文件夹保护」和「皮肤管理器」之间。
# 本程序的菜单是一整张截图，新增项写不进图里，所以这里记下「插在哪一项之后」，
# PopupMenu 运行时把这行真的画进底图，并把下面的行整体下移 —— 位置与原版一致。
MENU_ROW_H = 24
MENU_INSERTS = {
    "main": [("folder_guard", "检查升级(&U)...", "check_update")],
}


def _menu_text_font():
    """菜单行文字字体：底图上的字是宋体 12，扩展区也跟它保持一致。"""
    for p in ("C:/Windows/Fonts/simsun.ttc", "C:/Windows/Fonts/msyh.ttc"):
        try:
            return ImageFont.truetype(p, 12)
        except Exception as exc:
            _swallow('vstart_clone._menu_text_font', exc)
    return ImageFont.load_default()


def _mnemonic_text(label: str) -> str:
    """"检查升级(&U)..." → "检查升级(U)..."，与底图上其它行的写法一致。"""
    m = re.search(r"\(&(.)\)", label)
    if not m:
        return label
    return label[:m.start()] + "(" + m.group(1) + ")" + label[m.end():]


def _menu_strip_color(im: Image.Image) -> tuple:
    """左图标栏的底色：整张菜单里出现最多的那个灰，避免撞上图标颜色。"""
    w, h = im.size
    counts: dict[tuple, int] = {}
    for y in range(2, h - 2, 2):
        for x in (2, 19):
            px = im.getpixel((x, y))[:3]
            if max(px) - min(px) <= 6:      # 只要近似中性灰，跳过彩色图标
                counts[px] = counts.get(px, 0) + 1
    if not counts:
        return (192, 192, 192)
    return max(counts.items(), key=lambda kv: kv[1])[0]


def _splice_menu_row(im: Image.Image, y: int, label: str) -> Image.Image:
    """在菜单底图的第 y 行位置插入一行条目，返回加高后的新图。"""
    w, h = im.size
    row = Image.new("RGBA", (w, MENU_ROW_H), (255, 255, 255, 255))
    d = ImageDraw.Draw(row)
    strip = _menu_strip_color(im)
    edge = im.getpixel((0, max(0, min(h - 1, y - 2))))[:3]
    d.rectangle((0, 0, 20, MENU_ROW_H - 1), fill=strip + (255,))
    d.line((0, 0, 0, MENU_ROW_H - 1), fill=edge + (255,))
    d.line((w - 1, 0, w - 1, MENU_ROW_H - 1), fill=edge + (255,))
    d.text((30, 5), _mnemonic_text(label), font=_menu_text_font(), fill=(0, 0, 0, 255))
    new = Image.new("RGBA", (w, h + MENU_ROW_H), (255, 255, 255, 255))
    new.paste(im.crop((0, 0, w, y)), (0, 0))
    new.paste(row, (0, y))
    new.paste(im.crop((0, y, w, h)), (0, y + MENU_ROW_H))
    return new


def _spec_with_inserts(name: str) -> tuple[dict, list[tuple[int, str, str]]]:
    """按 MENU_INSERTS 算出插入后的分隔线/总高，返回 (spec, [(y, label, key), ...])。"""
    spec = MENU_SPECS[name]
    rows = MENU_INSERTS.get(name) or []
    if not rows:
        return spec, []
    seps = list(spec["separators"])
    bottom = spec["bottom"]
    inserts: list[tuple[int, str, str]] = []
    base_bands = _menu_bands(spec, name)
    for after_key, label, key in rows:
        band = next((b for b in base_bands if b[2] == after_key), None)
        if band is None:
            continue
        y = band[1] + 1 + MENU_ROW_H * len(inserts)
        inserts.append((y, label, key))
        # 插入点下面的分隔线/底边一起跟着下移，行高与像素位置才对得上
        seps = [s + MENU_ROW_H if s >= band[1] else s for s in seps]
        bottom += MENU_ROW_H
    if not inserts:
        return spec, []
    out = dict(spec)
    out["separators"] = seps
    out["bottom"] = bottom
    return out, inserts


def _menu_bands(spec: dict, name: str = "main") -> list[tuple[int, int, str]]:
    """按截图分隔线把菜单项分配到可点击行。"""
    groups: list[list[str]] = [[]]
    for item in menu_features.MAIN_MENU if name == "main" else (
        menu_features.CAT_MENU if name == "cat" else menu_features.APP_MENU
    ):
        if item is None:
            groups.append([])
        else:
            groups[-1].append(item[1])
    groups = [g for g in groups if g]

    ranges: list[tuple[int, int]] = []
    start = spec.get("pad_top", 0)
    for sep in spec["separators"]:
        ranges.append((start, sep - 1))
        start = sep + 1
    ranges.append((start, spec["bottom"]))

    bands: list[tuple[int, int, str]] = []
    row_h = spec.get("row_h", 24)
    for (y0, y1), keys in zip(ranges, groups):
        # 底图里每行是固定 row_h 等距排的，不能按组高平均分：组高不是行的
        # 整数倍时（比如 3 项挤在 68px 里），平均分会让点击区一路偏下去，
        # 最多偏到 8px，点文字上沿会命中上一项。
        y = y0
        for i, key in enumerate(keys):
            b0 = y
            b1 = min(y + row_h - 1, y1)
            if b1 < b0:
                break
            bands.append((b0, b1, key))
            y += row_h
    return bands


# 以前这里有一个 _ClickOutsideHook（WH_MOUSE_LL 全局鼠标钩子），用来实现
# 「点菜单外面就关掉」。已删除：低级鼠标钩子的回调必须由本进程尽快返回，而回调
# 要抢 GIL，主线程一忙（扫插件目录、取图标、重绘）整机鼠标事件就排队卡死，
# 慢机器/装了安全软件的机器上会卡到必须结束进程。
# 现在只保留主窗口 25ms 的 GetAsyncKeyState 轮询（_watch_popup_outside），
# 效果一样，且不会碰系统输入链路。


class PopupMenu(tk.Toplevel):
    """用原版菜单截图绘制的弹出菜单，保留勾选状态。"""

    def __init__(self, master, name: str, handler, cfg: dict, x: int, y: int):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.cfg = cfg
        # 主菜单要补回原版的「检查升级(&U)...」：spec 换成插入后的分隔线/总高，
        # 底图在 _make_base 里同步插一行，两边位置才不会差一行。
        self.spec, self.inserts = _spec_with_inserts(name)
        self.bands = _menu_bands(self.spec, name)
        self.pre_rows = self._resolve_rows(self.spec.get("pre") or [])
        self.extra_rows = self._resolve_rows(self.spec.get("extra") or [])
        self.handler = handler
        self.hover = -1
        self.submenu = None
        self.submenu_key = ""
        self._check_font = self._load_check_font()

        base = self._make_base()
        if self.pre_rows:
            base, self.bands = self._prepend_rows(base, self.bands, self.pre_rows)
        if self.extra_rows:
            base, self.bands = self._append_extra(base, self.bands, self.extra_rows)
        self.hl_images = [self._make_highlight(i, base) for i in range(len(self.bands))]
        self.base_image = ImageTk.PhotoImage(base)

        w, h = base.size
        sx, sy = master.winfo_screenwidth(), master.winfo_screenheight()
        if name == "main":
            # 主菜单从底部「类别」栏往上长：最后一项「退出本程序」压在类别那一行上。
            # 菜单图底部自带约半行高的留白，直接 bottom-h 会让最后一项比类别行高一格，
            # 所以补半个行高把它顶下去。
            try:
                bottom = master.winfo_rooty() + master.winfo_height()
            except Exception:
                bottom = y
            row_h = h / max(1, len(self.bands))
            y = max(0, bottom - h - int(row_h * 1.5))
        elif y + h > sy - 2 and y - h >= 0:
            # 其他菜单：下方放不下才翻到按钮上方展开
            y = y - h
        x = max(0, min(x, sx - w - 2))
        y = max(0, min(y, sy - h - 2))
        self.geometry(f"{w}x{h}+{x}+{y}")
        self._rect = (x, y, x + w, y + h)

        self.canvas = tk.Canvas(self, width=w, height=h, highlightthickness=0, bd=0)
        self.canvas.pack()
        self.canvas.create_image(0, 0, anchor="nw", image=self.base_image)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<ButtonPress-1>", self._on_click)
        self.canvas.bind("<ButtonPress-3>", self._close)
        self.bind("<Escape>", self._close)
        self.focus_set()
        try:
            # 用真实窗口矩形，避免高 DPI 下逻辑坐标与鼠标物理坐标不一致。
            self.update_idletasks()
            _r = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(self.winfo_id(), ctypes.byref(_r))
            self._rect = (_r.left, _r.top, _r.right, _r.bottom)
        except Exception as exc:
            _swallow('vstart_clone.__init__', exc)
        self._rect_main = self._rect
        # 「点菜单外就关闭」统一由主窗口的 25ms 轮询负责（_watch_popup_outside）：
        # 它不看菜单窗自己的消息循环，点桌面、任务栏、别的程序都有效。
        # 这里不再各挂一套钩子/定时器，省掉一半调度，也避免了钩子线程泄漏。

    def destroy(self):
        sub, self.submenu = getattr(self, "submenu", None), None
        if sub is not None:
            try:
                sub.destroy()
            except Exception as exc:
                _swallow('vstart_clone.destroy', exc)
        super().destroy()

    @staticmethod
    def _load_check_font():
        for p in ("C:/Windows/Fonts/msyh.ttc", "C:/Windows/Fonts/simsun.ttc"):
            try:
                return ImageFont.truetype(p, 12)
            except Exception as exc:
                _swallow('vstart_clone._load_check_font', exc)
        return ImageFont.load_default()

    def _make_base(self) -> Image.Image:
        im = Image.open(self.spec["file"]).convert("RGBA")
        # 先把原版有、底图里缺的行（「检查升级」）插进去，后面的分隔线、
        # 勾选框都按插入后的新坐标画。
        for y, label, _key in getattr(self, "inserts", []):
            im = _splice_menu_row(im, y, label)
        w, h = im.size
        d = ImageDraw.Draw(im)
        # 分隔线不再烘进底图，改为这里按 MENU_SPECS["separators"] 现画：
        # 底图里画死的线在增删菜单项后必然错位，代码画则永远跟着配置走。
        sep = tuple(self.spec.get("sep", (176, 176, 176)))
        sep_hi = tuple(self.spec.get("sep_hi", (241, 241, 241)))
        for y in self.spec["separators"]:
            if not (0 <= y < h - 1):
                continue
            d.line((34, y, w - 5, y), fill=sep + (255,))
            d.line((34, y + 1, w - 5, y + 1), fill=sep_hi + (255,))
        # 只有主菜单在原版里有勾选框（Delphi 主菜单的复选标记）；
        # 栏目/快捷项弹窗菜单的原版截图里没有勾选列，保持原样最一致。
        if not self.spec.get("checks"):
            return im
        opts = self.cfg.get("options", {})
        # 勾选框直接搬用底图像素：左侧图标栏上的 16×16 白底方块 + 灰色对勾。
        _b0 = self.bands[0][0] if self.bands else 0
        mark = im.crop((1, _b0 + 1, 17, _b0 + 17))
        for y0, y1, key in self.bands:
            if key not in menu_features.MAIN_OPTION_KEYS:
                continue
            # 抹掉这一行的勾选框区域：只在图标栏内填底色，不越过栏边，
            # 颜色逐行取自身底图，这样换了皮肤也不会露出一块旧灰。
            c = im.getpixel((18, min(y0 + 2, h - 1)))
            d.rectangle((1, y0, 18, y1), fill=(c[0], c[1], c[2], 255))
            if opts.get(key):
                im.paste(mark, (1, y0 + 2), mark)
        return im

    EXTRA_H = 22
    EXTRA_GAP = 7

    def _append_extra(self, base: Image.Image, bands: list, rows: list) -> tuple:
        """在截图菜单底部接一块「扩展区」，放本程序新增的命令。

        原版菜单是整张截图贴上去的，每项位置写死在像素里，直接在中间插一行会让
        下面所有项错位。所以新增命令只往底部接，原版像素一个不碰。
        """
        w, h = base.size
        add = self.EXTRA_GAP + self.EXTRA_H * len(rows) + 1
        new = Image.new("RGBA", (w, h + add), (255, 255, 255, 255))
        new.paste(base.convert("RGBA"), (0, 0))
        d = ImageDraw.Draw(new)
        # 底部底色沿用原菜单最下方的浅色像素；最下面是深灰描边，
        # 直接采样会把扩展区刷成深灰、黑字全看不见，所以往上找第一个浅色
        rgb = base.convert("RGB")
        edge = (240, 240, 240)
        for yy in range(h - 1, max(h - 14, 0) - 1, -1):
            px = rgb.getpixel((w // 2, yy))
            if sum(px) / 3 > 200:
                edge = px
                break
        d.rectangle((0, h, w - 1, h + add - 2), fill=edge)
        # 左栏底色跟着底图取，不再写死 188 灰
        strip_c = rgb.getpixel((18, max(0, h - 3)))
        d.rectangle((0, h, 20, h + add - 2), fill=strip_c)
        d.line((22, h + self.EXTRA_GAP // 2, w - 5, h + self.EXTRA_GAP // 2),
               fill=tuple(self.spec.get("sep", (150, 150, 150))))
        font = self._load_check_font()
        # 菜单宽度由原截图定死，字太长就缩一号，避免末尾被切
        for size in (12, 11, 10):
            try:
                f = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", size)
            except Exception:
                break
            try:
                widest = max(d.textlength(lb, font=f) for lb, _k in rows)
            except Exception:
                widest = 0
            font = f
            if not widest or widest <= w - 42:
                break
        out = list(bands)
        y = h + self.EXTRA_GAP
        for label, key in rows:
            d.text((30, y + 4), label, font=font, fill=(16, 16, 16))
            out.append((y, y + self.EXTRA_H - 1, key))
            y += self.EXTRA_H
        d.line((0, h + add - 1, w, h + add - 1), fill=(110, 110, 110))
        return new, out

    def _resolve_rows(self, rows: list) -> list:
        """扩展菜单项按当前上下文过滤。

        「从浏览器导入书签」只在“网址”这一页有意义，别的栏目里摆着只会误点，
        所以按当前分页名判断是否显示。
        """
        out = []
        for label, key in rows:
            if key == "import_bookmarks" and not self._is_url_page():
                continue
            out.append((label, key))
        return out

    def _is_url_page(self) -> bool:
        try:
            pages = self.cfg.get("pages") or []
            cur = self.cfg.get("current", 0)
            name = str(pages[cur].get("name") or "")
        except Exception:
            return False
        return "网址" in name

    def _prepend_rows(self, base: Image.Image, bands: list, rows: list) -> tuple:
        """在截图菜单顶部接一块「扩展区」（本程序新增的命令放这里）。

        和 _append_extra 同理：原版菜单像素一个不碰，只在最上面加高度。
        顶部那块自带一条分隔线，所以原来第一项（添加文件）自然落在线下面。
        """
        w, h = base.size
        add = self.EXTRA_GAP + self.EXTRA_H * len(rows) + 1
        new = Image.new("RGBA", (w, h + add), (255, 255, 255, 255))
        d = ImageDraw.Draw(new)
        rgb = base.convert("RGB")
        # 主体底色：取菜单顶部靠右的浅色像素，贴着原图不会出现色块
        edge = (240, 240, 240)
        for yy in range(1, min(h, 20)):
            px = rgb.getpixel((w - 8, yy))
            if sum(px) / 3 > 200:
                edge = px
                break
        d.rectangle((0, 0, w - 1, add - 2), fill=edge)
        strip = rgb.getpixel((18, min(h - 1, 30)))
        d.rectangle((0, 0, 20, add - 2), fill=strip)
        # 顶部与左右描边，视觉上跟原图边框接上
        d.line((0, 0, w - 1, 0), fill=(160, 160, 160))
        d.line((0, 0, 0, add - 1), fill=(160, 160, 160))
        d.line((w - 1, 0, w - 1, add - 1), fill=(160, 160, 160))
        font = self._load_check_font()
        for size in (12, 11, 10):
            try:
                f = ImageFont.truetype("C:/Windows/Fonts/msyh.ttc", size)
            except Exception:
                break
            try:
                widest = max(d.textlength(lb, font=f) for lb, _k in rows)
            except Exception:
                widest = 0
            font = f
            if not widest or widest <= w - 42:
                break
        out = []
        y = 1
        # 左栏配一个「我的电脑」小图标，别留一块空白；主菜单的「软件更新」
        # 是二级菜单入口，用一个小箭头提示更合适，不贴图标。
        drive_icon = None
        if self.spec is MENU_SPECS["app"]:
            try:
                p = ICONS / "System_DeskTop.png"
                if p.exists():
                    src = Image.open(p).convert("RGBA")
                    try:
                        resample = Image.LANCZOS
                    except AttributeError:
                        resample = Image.Resampling.LANCZOS
                    drive_icon = src.resize((16, 16), resample)
            except Exception as exc:
                _swallow('vstart_clone._prepend_rows', exc)
        for label, key in rows:
            text = label + "  ▸" if key in SUBMENUS else label
            d.text((30, y + 4), text, font=font, fill=(16, 16, 16))
            if drive_icon is not None:
                new.paste(drive_icon, (3, y + 3), drive_icon)
            out.append((y, y + self.EXTRA_H - 1, key))
            y += self.EXTRA_H
        d.line((22, y + self.EXTRA_GAP // 2, w - 5, y + self.EXTRA_GAP // 2),
               fill=tuple(self.spec.get("sep", (150, 150, 150))))
        new.paste(base.convert("RGBA"), (0, add))
        shifted = [(y0 + add, y1 + add, key) for y0, y1, key in bands]
        return new, out + shifted

    def _make_highlight(self, index: int, base: Image.Image) -> ImageTk.PhotoImage:
        # 只合成这一行的高度（157×24 左右），不上整张菜单图：
        # 16 项各做一张全尺寸 RGBA 是菜单打开慢的主因（首开 83ms）。
        y0, y1, _ = self.bands[index]
        w, _h = base.size
        piece = base.crop((0, y0, w, y1 + 1)).convert("RGBA")
        overlay = Image.new("RGBA", piece.size, (0, 0, 0, 0))
        d = ImageDraw.Draw(overlay)
        d.rectangle((1, 1, w - 2, piece.size[1] - 2),
                    fill=(134, 165, 196, 90), outline=(134, 165, 196, 220))
        return ImageTk.PhotoImage(Image.alpha_composite(piece, overlay).convert("RGB"))

    def _band_at(self, y: int) -> int | None:
        for i, (y0, y1, _) in enumerate(self.bands):
            if y0 <= y <= y1:
                return i
        return None

    # ---------- 二级菜单 ----------
    def _open_submenu(self, key: str) -> None:
        """在「软件更新」这一行右侧展开子菜单。"""
        if self.submenu is not None and self.submenu_key == key:
            return
        self._close_submenu()
        rows = SUBMENUS.get(key) or []
        band = next((b for b in self.bands if b[2] == key), None)
        if not rows or band is None:
            return
        x = self.winfo_rootx() + self.winfo_width() - 3
        y = self.winfo_rooty() + band[0] - SubMenu.PAD
        try:
            self.submenu = SubMenu(self, rows, self._submenu_pick, self.cfg, x, y)
            self.submenu_key = key
            self._refresh_rect()
        except Exception as exc:
            _swallow('vstart_clone._open_submenu', exc)
            self.submenu = None

    def _close_submenu(self) -> None:
        sub, self.submenu = self.submenu, None
        self.submenu_key = ""
        if sub is not None:
            try:
                sub.destroy()
            except Exception as exc:
                _swallow('vstart_clone._close_submenu', exc)
        self._refresh_rect()

    def _submenu_pick(self, key: str) -> None:
        handler = self.handler
        self._close()
        if handler:
            handler(key)

    def _refresh_rect(self) -> None:
        """把「菜单+子菜单」的外接矩形写回 _rect，点外关闭才不会误伤子菜单。"""
        rect = getattr(self, "_rect_main", self._rect)
        sub = self.submenu
        if sub is not None:
            try:
                sub.update_idletasks()
                _r = wintypes.RECT()
                ctypes.windll.user32.GetWindowRect(sub.winfo_id(), ctypes.byref(_r))
                rect = (min(rect[0], _r.left), min(rect[1], _r.top),
                        max(rect[2], _r.right), max(rect[3], _r.bottom))
            except Exception as exc:
                _swallow('vstart_clone._refresh_rect', exc)
        self._rect = rect

    def _on_motion(self, event):
        idx = self._band_at(event.y)
        if idx != self.hover:
            self.hover = idx
            self.canvas.delete("hl")
            if idx is not None:
                self.canvas.create_image(0, self.bands[idx][0], anchor="nw",
                                         image=self.hl_images[idx], tags="hl")
        key = self.bands[idx][2] if idx is not None else None
        if key in SUBMENUS:
            self._open_submenu(key)
        elif self.submenu is not None:
            self._close_submenu()

    def _on_click(self, event):
        idx = self._band_at(event.y)
        key = self.bands[idx][2] if idx is not None else None
        if key in SUBMENUS:
            self._open_submenu(key)
            return
        # 先销毁菜单并清除主窗口引用，再执行处理器（退出处理器会销毁主窗口）。
        self._close()
        if key is not None:
            self.handler(key)

    def _close(self, _event=None):
        try:
            self.master._close_popup()
        except Exception:
            try:
                self.master._popup_win = None
            except Exception as exc:
                _swallow('vstart_clone._close', exc)
            try:
                self.destroy()
            except Exception as exc:
                _swallow('vstart_clone._close', exc)


class SubMenu(tk.Toplevel):
    """PopupMenu 的二级菜单（「软件更新」展开用）。

    原版菜单是整张截图贴上去的，屏幕像素里没法再贴一张子菜单图，
    所以子菜单用 Canvas 现画：行高与一级菜单接近，勾选状态跟着 cfg 走。
    """

    ROW_H = 22
    PAD = 5
    WIDTH = 132

    def __init__(self, master, rows: list, handler, cfg: dict, x: int, y: int):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.rows = rows
        self.handler = handler
        opts = (cfg or {}).get("options", {})
        self.checked = [kind == "check" and bool(opts.get(key))
                        for _label, key, kind in rows]
        self.hover = -1
        h = self.PAD * 2 + self.ROW_H * len(rows)
        self._h = h
        sx, sy = master.winfo_screenwidth(), master.winfo_screenheight()
        if x + self.WIDTH > sx - 2:
            x = master.winfo_rootx() - self.WIDTH + 3
        x = max(0, min(x, sx - self.WIDTH - 2))
        y = max(0, min(y, sy - h - 2))
        self.geometry(f"{self.WIDTH}x{h}+{x}+{y}")
        self.canvas = tk.Canvas(self, width=self.WIDTH, height=h, highlightthickness=0,
                                bd=0, bg="#f5f6f8")
        self.canvas.pack()
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<ButtonPress-1>", self._on_click)
        self.canvas.bind("<ButtonPress-3>", lambda _e: master._close())
        self._draw()

    def _row_at(self, y: int) -> int | None:
        i = (y - self.PAD) // self.ROW_H
        return int(i) if 0 <= i < len(self.rows) else None

    def _draw(self) -> None:
        self.canvas.delete("all")
        self.canvas.create_rectangle(0, 0, self.WIDTH - 1, self._h - 1,
                                     outline="#8a8a8a")
        for i, (label, _key, _kind) in enumerate(self.rows):
            y0 = self.PAD + i * self.ROW_H
            if i == self.hover:
                self.canvas.create_rectangle(1, y0, self.WIDTH - 2, y0 + self.ROW_H - 1,
                                             fill="#dbe6f3", outline="#86a5c4")
            if self.checked[i]:
                self.canvas.create_text(13, y0 + self.ROW_H // 2, text="✓",
                                        fill="#333333", font=("Microsoft YaHei", 9))
            self.canvas.create_text(28, y0 + self.ROW_H // 2, text=label, anchor="w",
                                    fill="#101010", font=("Microsoft YaHei", 9))

    def _on_motion(self, event):
        i = self._row_at(event.y)
        if i != self.hover:
            self.hover = i
            self._draw()

    def _on_click(self, event):
        i = self._row_at(event.y)
        if i is None:
            return
        self.handler(self.rows[i][1])


class PluginMenu(tk.Toplevel):
    """插件菜单：列出 Plugins 目录里的插件（原版即插件 exe），点击启动。"""

    ROW_H = 22
    PAD = 6
    WIDTH = 178

    def __init__(self, master, plugins, handler, x: int, y: int):
        super().__init__(master)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.plugins = plugins
        self.handler = handler
        self.hover = -1
        self._imgs: list[ImageTk.PhotoImage] = []
        self._icons: list[ImageTk.PhotoImage | None] = []
        # 上次启动过的小程序：菜单重开时仍然高亮（选中标签）
        _key = getattr(master, "_plugin_sel_key", None)
        self.selected = next((i for i, p in enumerate(plugins)
                              if getattr(p, "key", None) == _key), None)

        rows = len(plugins) if plugins else 1
        h = self.PAD * 2 + self.ROW_H * rows
        self._h = h
        sx, sy = master.winfo_screenwidth(), master.winfo_screenheight()
        x = max(0, min(x, sx - self.WIDTH - 2))
        y = max(0, min(y, sy - h - 2))
        self.geometry(f"{self.WIDTH}x{h}+{x}+{y}")

        self.canvas = tk.Canvas(self, width=self.WIDTH, height=h, highlightthickness=0,
                                bd=0, bg="#f5f6f8")
        self.canvas.pack()
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<ButtonPress-1>", self._on_click)
        self.canvas.bind("<ButtonPress-3>", self._close)
        self.bind("<Escape>", self._close)
        self._draw()
        self._watch_outside_setup(x, y, h)

    def _watch_outside_setup(self, x: int, y: int, h: int) -> None:
        """点菜单以外的任何地方（桌面、别的程序）都立即关闭。

        主窗口只收得到本程序内的事件，所以靠主窗口那一路 25ms 的
        GetAsyncKeyState 轮询（`_watch_popup_outside`）判断“在菜单外按下”。
        这里只记下自身矩形，供那个轮询做命中判断，不再装系统级鼠标钩子。
        """
        self._outside_click = False
        self._rect = (x, y, x + self.WIDTH, y + h)
        try:
            self.update_idletasks()
            _r = wintypes.RECT()
            ctypes.windll.user32.GetWindowRect(self.winfo_id(), ctypes.byref(_r))
            self._rect = (_r.left, _r.top, _r.right, _r.bottom)
        except Exception as exc:
            _swallow('vstart_clone._watch_outside_setup', exc)
        self._watch_outside()

    def _watch_outside(self):
        try:
            if self._outside_click:
                self._close()
                return
            import ctypes as _ct
            if _ct.windll.user32.GetAsyncKeyState(0x01) & 0x8000 or \
                    _ct.windll.user32.GetAsyncKeyState(0x02) & 0x8000:
                px, py = self.winfo_pointerxy()
                if not (self.winfo_rootx() <= px < self.winfo_rootx() + self.winfo_width()
                        and self.winfo_rooty() <= py < self.winfo_rooty() + self.winfo_height()):
                    self._close()
                    return
        except Exception as exc:
            _swallow('vstart_clone._watch_outside', exc)
        try:
            self._watch_id = self.after(40, self._watch_outside)
        except Exception:
            self._watch_id = None

    def destroy(self):
        try:
            if getattr(self, "_watch_id", None):
                self.after_cancel(self._watch_id)
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        self._watch_id = None
        super().destroy()

    def _icon_for(self, plugin) -> ImageTk.PhotoImage | None:
        src = plugin.icon
        if src is None:
            # 内置小程序（剪贴板历史/快捷短语/系统监控）没有 exe 图标，
            # 用自带的 16px PNG，和万年历等插件一样在菜单左侧显示。
            key = getattr(plugin, "native", None) or getattr(plugin, "key", "")
            cand = ICONS / f"Plugin_{key}.png"
            if cand.exists():
                src = cand
        if src is None:
            return None
        try:
            im = Image.open(src).convert("RGBA").resize((16, 16), Image.LANCZOS)
            ph = ImageTk.PhotoImage(im)
            self._imgs.append(ph)
            return ph
        except Exception:
            return None

    def _draw(self):
        c = self.canvas
        c.delete("all")
        self._icons.clear()
        c.create_rectangle(0, 0, self.WIDTH - 1, self._h - 1,
                           outline="#8d8d8d", fill="#f5f6f8")
        if not self.plugins:
            c.create_text(self.PAD + 4, self.PAD + self.ROW_H // 2, anchor="w",
                          text="（未找到插件）", fill=T.TEXT_SECONDARY, font=("SimSun", 9))
            return
        # 选中标签：鼠标经过的那一行优先，其次是上次启动过的小程序。
        # 必须在图标/文字之前画，否则会把它们盖掉（之前 tag_lower 到最底层，
        # 结果连底色都盖不住，等于永远看不见）。
        cur = self.hover if 0 <= self.hover < len(self.plugins) else self.selected
        if cur is not None and 0 <= cur < len(self.plugins):
            y0 = self.PAD + cur * self.ROW_H
            hot = cur == self.hover
            c.create_rectangle(1, y0, self.WIDTH - 2, y0 + self.ROW_H - 1,
                               fill=("#dbe7f6" if hot else "#cfe0f5"),
                               outline=("#7ea6d8" if hot else "#5b8bc9"))
        for i, p in enumerate(self.plugins):
            y0 = self.PAD + i * self.ROW_H
            ic = self._icon_for(p)
            self._icons.append(ic)
            if ic is not None:
                c.create_image(self.PAD + 2, y0 + 3, anchor="nw", image=ic)
            c.create_text(self.PAD + 24, y0 + self.ROW_H // 2, anchor="w",
                          text=p.name, fill="#1a1a1a", font=("SimSun", 11))

    def _row_at(self, y: int) -> int | None:
        if not self.plugins:
            return None
        idx = (y - self.PAD) // self.ROW_H
        return int(idx) if 0 <= idx < len(self.plugins) else None

    def _on_motion(self, event):
        idx = self._row_at(event.y)
        if idx is None:
            idx = -1
        if idx != self.hover:
            self.hover = idx
            self._draw()

    def _on_click(self, event):
        idx = self._row_at(event.y)
        plugin = self.plugins[idx] if idx is not None else None
        if plugin is not None:
            self.selected = idx
            try:
                self.master._plugin_sel_key = getattr(plugin, "key", None)
            except Exception as exc:
                _swallow('vstart_clone._on_click', exc)
            self._draw()
            self.update_idletasks()
        self._close()
        if plugin is not None:
            self.handler(plugin)

    def _close(self, _event=None):
        try:
            master = self.master
        except Exception:
            master = None
        try:
            self.destroy()
        except Exception as exc:
            _swallow('vstart_clone._close', exc)
        if master is not None:
            try:
                if getattr(master, "_popup_win", None) is not None:
                    master._popup_win = None
            except Exception as exc:
                _swallow('vstart_clone._close', exc)


class VStartClone(tk.Tk):
    def __init__(self):
        super().__init__()
        set_main_window(self)
        self.cfg = load_cfg()
        # 文件夹保护每次启动都重新上锁（原版 AutoPW 语义）：
        # 上次运行留下的「已解锁」只对那次会话有效，不能跨启动沿用。
        try:
            self.cfg["options"]["folder_unlocked"] = False
        except Exception as exc:
            _swallow('vstart_clone.__init__', exc)
        # 与原版共用 Config.ini：只有原版那份确实比我们的配置更新时才导进来。
        # 以前每次启动都无条件导入，等于把刚在「高级设置」里改好的选项又冲回旧值，
        # 用户看到的就是“设置保存不住”。
        if self.cfg["options"].get("share_config_ini"):
            try:
                if self._ini_is_newer():
                    self._import_ini(persist=True)
            except Exception as exc:
                _swallow('vstart_clone.__init__', exc)
        self.images: dict[str, ImageTk.PhotoImage] = {}
        self._volatile_images: list[ImageTk.PhotoImage] = []
        # 各类记忆化缓存：标签截断、应用图标解析、最近使用图标、插件发现
        self._fit_cache: dict[tuple, str] = {}
        self._icon_cache: dict[tuple, object] = {}
        self._recent_cache: dict[tuple, object] = {}
        self._plugins_cache: tuple[float, list] | None = None
        self._render_idle_id = None
        self.selected: tuple[int, int] | None = None
        self.hit: list[tuple[int, int, int, int, str, object]] = []
        self.scroll = 0
        # ---- 搜索条 ----
        self.search_query = ""
        self.search_results: list[str] = []
        self.search_sel = -1
        self.search_scroll = 0
        self.search_focused = False
        self.search_entry: tk.Entry | None = None
        self.search_index = search_index.FileIndex(CONFIG_DIR / "search_index.txt.gz")
        # ---- IE 搜索行 ----
        self.ie_query = ""
        self.ie_focused = False
        self.ie_entry: tk.Entry | None = None
        # 索引不在这里读：缓存里 11 万条路径解压后要常驻 40~60MB 内存，
        # 而很多人开机到关机都不会搜文件。改成真正的懒加载——第一次在搜索框
        # 里输入内容时才在后台读缓存（约 0.25 秒，读的时候界面照常可用）。
        self._idx_loading = False
        self._idx_ready = False
        self._drag_x = self._drag_y = 0
        self._last_click = (0, 0, 0)
        self._popup_win: PopupMenu | None = None
        self.title("MStart")
        # 标题栏 / 任务栏图标：与原版 exe 同一枚 V 标
        try:
            _ico = ICONS / "app.ico"
            if _ico.exists():
                self.iconbitmap(default=str(_ico))
        except Exception as exc:
            _swallow('vstart_clone.__init__', exc)
        # 窗口宽度可由用户在右边缘拖动调整，持久化到 options.width。
        try:
            self.cur_w = max(180, min(600, int(self.cfg["options"].get("width", W))))
        except Exception:
            self.cur_w = W
        self._resizing = False
        self._resizing_h = False
        self._resizing_corner = False
        self._resize_start_w = 0
        self._resize_start_x = 0
        self._resize_start_h = 0
        self._resize_start_y = 0
        # 窗口高度同样可拖动调整，默认 569，持久化到 options.height。
        try:
            self.cur_h = max(MIN_H, min(1200, int(self.cfg["options"].get("height", H))))
        except Exception:
            self.cur_h = H
        self._sync_metrics()
        self._geom_dirty = False
        # 窗口位置持久化（对应原版 Config.ini [XList] Top/left）；首次运行落到 120,80。
        pos = self._restore_geometry()
        self.geometry(f"{self.cur_w}x{self.cur_h}+{pos[0]}+{pos[1]}")
        self.resizable(False, False)
        self.overrideredirect(True)
        self.attributes("-topmost", True)
        self.canvas = tk.Canvas(self, width=self.cur_w, height=self.cur_h, highlightthickness=0, bd=0, bg="#010203")
        # 皮肤外框四角是圆角透明区，画布默认背景会从圆角处露出来形成白点。
        # 用一个正文绝不会用到的颜色做透明色，四角直接透出桌面。
        try:
            self.attributes("-transparentcolor", "#010203")
        except Exception:
            try:
                self.canvas.configure(bg="#2b2b2b")
            except Exception as exc:
                _swallow('vstart_clone.__init__', exc)
        self.canvas.pack(fill="both", expand=True)
        self.canvas.bind("<ButtonPress-1>", self._on_press)
        self.canvas.bind("<B1-Motion>", self._on_drag)
        self.canvas.bind("<ButtonRelease-1>", self._on_drag_end)
        # 中键统一由 _tick_middle 全局轮询处理（窗口内外一致，不会双触发）
        # self.canvas.bind("<Button-2>", self._on_middle_click)
        self.canvas.bind("<Button-3>", self._on_right_click)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Motion>", self._on_motion)
        self.canvas.bind("<Leave>", self._on_leave)
        # 键盘操作：Ctrl+F 搜索、上下选择、回车启动、F2 编辑、Delete 删除
        self.bind("<Control-f>", lambda _e: (self._focus_search(), "break")[1])
        self.bind("<Control-F>", lambda _e: (self._focus_search(), "break")[1])
        self.bind("<Up>", lambda _e: self._key(lambda: self._move_selection(-1)))
        self.bind("<Down>", lambda _e: self._key(lambda: self._move_selection(1)))
        self.bind("<Return>", lambda _e: self._key(self._launch_selected))
        self.bind("<F2>", lambda _e: self._key(self._edit_selected))
        self.bind("<Delete>", lambda _e: self._key(self._delete_selected))
        self._tip_win = None
        self._tip_after = None
        self._tip_key = None
        # "shutdown" / "restart"：本次关机/重启是本软件发起的（已跑过前置任务）
        self._self_power = None
        self.hover_entry = None
        self._shift = 0            # 列表内容的过渡位移（像素），切换类别时用
        self._anim_after = None
        self.canvas.bind("<Leave>", self._on_canvas_leave)
        self._hover_after = None
        self._hover_page = None
        self.bind("<Enter>", self._on_edge_enter)
        self.bind("<Map>", self._on_map)
        self._mbtn_last = False
        self._taskbar_min = False
        self._edge_popup_id = None
        self._toggle_after = None
        self._edge_hidden = False
        self._dock_side = None
        self._anim_id = None
        self._autohide_id = None
        self._edge_wait_leave = False
        self._menu_open = False
        self._enable_drop_target()
        self._refresh_clock()
        self._apply_options(render=False)
        self._last_hotkeys: set[str] = set()
        # 计划任务：zTasker 式引擎。旧格式（type/time/name）在这里一次性迁移到
        # trigger/action 结构，之后统一由 task_engine.Scheduler 驱动。
        self._task_started_at = datetime.datetime.now()
        self._task_log = task_engine.TaskLog(CONFIG_DIR / "task_log.jsonl")
        try:
            old = self.cfg.get("tasks")
            if isinstance(old, list) and old:
                self.cfg["tasks"] = task_engine.normalize_all(old)
                if any("trigger" not in t for t in old):
                    save_cfg(self.cfg)
        except Exception:
            self.cfg["tasks"] = []
        self._sched = task_engine.Scheduler(
            self.cfg.setdefault("tasks", []),
            ctx=self._task_ctx(),
            log=self._task_log,
        )
        # 外部进程（万年历插件等）会直接改 launcher.json 的 tasks，
        # 这里记住当前文件的指纹，轮询时发现变了就重载，见 _reload_external_tasks。
        self._cfg_disk_sig = _cfg_file_sig()
        self._tasks_reload_tick = 0
        self._tick_scheduled_id = self.after(1200, self._startup_task_guard)
        self._tick_hotkeys_id = self.after(500, self._tick_hotkeys)
        # 窗口尺寸自检：外部程序（或系统）把窗口改小时，底栏会被切掉，这里按内部尺寸纠回来
        self._geom_guard_id = self.after(1200, self._tick_geom_guard)
        # 菜单弹出期间常驻盯全局左键：点到菜单外（含桌面、其他程序）立刻收起
        self._lbtn_prev = False
        self._outside_watch_id = self.after(150, self._watch_popup_outside)
        # 卷信息不在这里扫：由用户在「其他 → 检查U盘路径」里自己触发
        # 登录验证：设置过登录口令时必须先通过
        if not security.startup_gate(self):
            self.destroy()
            return
        # 文件夹保护：上次运行崩溃/未勾自动上锁时，这里按设置把锁补回来
        try:
            security.relock_if_needed(self)
        except Exception as exc:
            _swallow('vstart_clone.__init__', exc)
        # 原版 [EnFolder] AutoPW：启动时自动询问受保护文件夹口令
        try:
            self._auto_ask_folder_pwd()
        except Exception as exc:
            _swallow('vstart_clone.__init__', exc)
        # 原版 [XList] Show / 高级设置「启动时显示列表」：
        # 勾选=启动时展开上次的栏目；不勾选=启动时列表保持折叠
        if self.cfg.pop("_first_run_seeded", False):
            # 老配置残留的标记：早期版本首次运行塞过示例，这里只清标记。
            # 现在首次运行是空配置，落到下面的通用分支（空栏目自然不展开）。
            self.cfg["expanded"] = 0
        else:
            pc = self.cfg.get("page_cat") or []
            cur = self.cfg.get("current", 0)
            cats = self._cur_page()["cats"]
            remembered = pc[cur] if 0 <= cur < len(pc) else None
            if not isinstance(remembered, int):
                # 兼容老配置：page_cat 还没写过时退回 cfg["expanded"]
                remembered = self.cfg.get("expanded")
            if not self.cfg["options"].get("show_list_on_start", True):
                # 不记住上次栏目：每次打开都直接展开第一栏
                remembered = None
            if not (isinstance(remembered, int) and 0 <= remembered < len(cats)):
                # 启动默认展开第一个可见栏目，中间不留空白
                remembered = next((i for i, c in enumerate(cats)
                                   if not c.get("hide_cat")), None)
            self.cfg["expanded"] = remembered
        self._render()
        if LAST_LOAD_WARNING:
            self.after(300, lambda: messagebox.showwarning("配置恢复", LAST_LOAD_WARNING, parent=self))
        if self.cfg["options"].get("ask_for_handup"):
            try:
                if messagebox.askyesno("MStart", "是否让 MStart 窗口总在最上面？", parent=self):
                    self.cfg["options"]["always_on_top"] = True
                    save_cfg(self.cfg)
                    self._apply_options()
            except Exception as exc:
                _swallow('vstart_clone.__init__', exc)
        # 原版 AutoGetFocus：启动后自动抢到焦点
        if self.cfg["options"].get("auto_get_focus"):
            self.after(120, self._grab_focus)
        # 原版 TrayStart + “启动时隐藏主界面”
        if (self.cfg["options"].get("tray_start_enable")
                and self.cfg["options"].get("tray_start_hide")):
            self.after(200, self.withdraw)
        self._log("启动")
        # 插件清单启动后就在后台预热，第一次点手柄/插件菜单时不用现扫盘
        self.after(800, self._plugins_refresh_async)
        # 系统托盘图标：由 _apply_options 按 tray_mode 同步注册

    def _grab_focus(self) -> None:
        """原版 AutoGetFocus：把主界面提到前台并取得焦点。"""
        try:
            self.deiconify()
            self.lift()
            self.focus_force()
        except Exception as exc:
            _swallow('vstart_clone._grab_focus', exc)

    def _log(self, msg: str) -> None:
        """原版 WriteLog：把运行记录追加到 config\\run.log。"""
        if not self.cfg["options"].get("write_log"):
            return
        try:
            import datetime
            CONFIG_DIR.mkdir(parents=True, exist_ok=True)
            with (CONFIG_DIR / "run.log").open("a", encoding="utf-8") as f:
                f.write(f"[{datetime.datetime.now():%Y-%m-%d %H:%M:%S}] {msg}\n")
        except Exception as exc:
            _swallow('vstart_clone._log', exc)

    def _auto_ask_folder_pwd(self) -> None:
        """原版 [EnFolder] AutoPW：启动时一次性询问受保护文件夹口令，答对就解锁。"""
        opt = self.cfg["options"]
        if not (opt.get("auto_ask_pw") and opt.get("folder_guard")):
            return
        if opt.get("folder_unlocked"):
            return
        if not (opt.get("protected_folders") or opt.get("protected_files")):
            return
        if not security.locked_paths(self):
            return                          # 没有真正锁着的，不用问
        digest = opt.get("folder_pwd_hash") or security.hash_pwd("12345")
        pwd = security.ask_password(self, "文件夹保护", "请输入口令（默认口令为 12345）：", digest)
        if pwd is not None:
            security.unlock_all(self)
            opt["folder_unlocked"] = True
            save_cfg(self.cfg)

    # ---------- 悬停提示条（原版 UseSimpleTip）----------
    def _on_motion(self, event):
        kind, data = self._hit_at(event.x, event.y)
        # 左上齿轮设成「实时天气预报」时，悬停弹出半透明天气卡片
        if kind == "syslink_menu":
            if self._gear().get("mode") == "weather":
                if getattr(self, "_wtip", None) is None and getattr(self, "_wtip_pending", None) is None:
                    self._wtip_pending = self.after(350, self._gear_weather_show)
            return
        if getattr(self, "_wtip", None) is not None or getattr(self, "_wtip_pending", None) is not None:
            self._gear_weather_forget()
        # 鼠标经过应用：显示一条跟随鼠标的浅色悬停条（原版行为）
        if getattr(self, "hover_entry", None) != (data if kind == "entry" else None):
            self.hover_entry = data if kind == "entry" else None
            self._render_soon()
        # 悬停切换（原版 AutoChangeClass）：分页图标切分页，栏目条切栏目。
        # 鼠标要停在同一个目标上满「延时」才动作，扫过去不会误切。
        opt_now = self.cfg["options"]
        if opt_now.get("hover_switch_cat") and kind in ("page", "cat"):
            try:
                delay = int(opt_now.get("hover_delay", "500") or 500)
            except Exception:
                delay = 500
            key = (kind, data)
            if getattr(self, "_hover_key", None) != key:
                self._cancel_hover()
                self._hover_key = key
                if kind == "page":
                    self._hover_page = data
                self._hover_after = self.after(
                    delay, lambda k=kind, d=data: self._hover_apply(k, d))
        else:
            self._cancel_hover()
        if kind != "entry":
            self._hide_tip()
            return
        if self._tip_key == data:
            return
        self._hide_tip()
        self._tip_key = data
        self._tip_after = self.after(600, lambda d=data: self._show_tip(d))

    def _on_canvas_leave(self, event=None):
        """鼠标离开画布：先清悬停条，再走原来的离开逻辑（漏掉会把自动隐藏搞坏）。"""
        self._clear_hover_entry()
        try:
            self._on_leave(event)
        except Exception as exc:
            _swallow('vstart_clone._on_canvas_leave', exc)

    def _clear_hover_entry(self):
        # 鼠标真的离开列表才清悬停条：提示框弹出时 canvas 也会收到 <Leave>，
        # 那时指针其实还在列表上，要保留悬停条。
        if getattr(self, "hover_entry", None) is None:
            return
        try:
            px, py = self.winfo_pointerxy()
            cx = px - self.canvas.winfo_rootx()
            cy = py - self.canvas.winfo_rooty()
            if 0 <= cx < self.canvas.winfo_width() and 0 <= cy < self.canvas.winfo_height():
                return
        except Exception as exc:
            _swallow('vstart_clone._clear_hover_entry', exc)
        self.hover_entry = None
        self._render_soon()

    def _cancel_hover(self):
        if getattr(self, "_hover_after", None):
            try:
                self.after_cancel(self._hover_after)
            except Exception as exc:
                _swallow('vstart_clone._cancel_hover', exc)
            self._hover_after = None
        self._hover_page = None
        self._hover_key = None

    def _hover_apply(self, kind, data) -> None:
        """悬停计时到点：切分页 / 切栏目。"""
        self._hover_after = None
        self._hover_key = None
        self._hover_page = None
        if not self.cfg["options"].get("hover_switch_cat"):
            return
        if kind == "page":
            self._switch_page(data)
            return
        if kind == "cat":
            cats = self._cur_page().get("cats", [])
            if isinstance(data, int) and 0 <= data < len(cats) \
                    and self.cfg.get("expanded") != data:
                self.cfg["expanded"] = data
                self.scroll = 0
                self.selected = None
                self._save_soon()
                self._sound("change")
                self._render()

    def _hide_tip(self):
        if self._tip_after is not None:
            try:
                self.after_cancel(self._tip_after)
            except Exception as exc:
                _swallow('vstart_clone._hide_tip', exc)
            self._tip_after = None
        if self._tip_win is not None:
            try:
                self._tip_win.destroy()
            except Exception as exc:
                _swallow('vstart_clone._hide_tip', exc)
            self._tip_win = None
        self._tip_key = None

    def _show_tip(self, data):
        """原版提示条：简单模式只显示名称，详细模式附上目标路径。"""
        self._tip_after = None
        ci, ei = data
        try:
            e = self._cur_page()["cats"][ci]["entries"][ei]
        except Exception:
            return
        name = str(e.get("name", ""))
        path = str(e.get("path", ""))
        simple = bool(self.cfg["options"].get("use_simple_tip", True))
        text = name if (simple or not path) else f"{name}\n{path}"
        try:
            win = tk.Toplevel(self)
            win.overrideredirect(True)
            win.attributes("-topmost", True)
            tk.Label(win, text=text, justify="left", bg="#ffffe1", fg="#000000",
                     relief="solid", bd=1, padx=4, pady=2,
                     font=("Microsoft YaHei", 8)).pack()
            x, y = self.winfo_pointerxy()
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            win.geometry(f"+{min(x + 14, sw - 200)}+{min(y + 18, sh - 60)}")
            self._tip_win = win
        except Exception:
            self._tip_win = None

    # ---------- 与原版共用 Files\Config.ini ----------
    def _ini_path(self):
        return config_ini.find_ini(APP_DIR)

    def _original_running(self) -> bool:
        """检测原版 VStart.exe 是否在运行——同时写 Config.ini 会互相覆盖。"""
        try:
            out = subprocess.run(["tasklist", "/FI", "IMAGENAME eq VStart.exe", "/NH"],
                                 capture_output=True, text=True, timeout=5,
                                 creationflags=0x08000000)
            return "vstart.exe" in (out.stdout or "").lower()
        except Exception:
            return False

    def _ini_is_newer(self) -> bool:
        """原版 Config.ini 是否比我们的 launcher.json 更新（更晚改过）。"""
        path = self._ini_path()
        if path is None:
            return False
        try:
            ini_t = path.stat().st_mtime
            cfg_t = CONFIG_FILE.stat().st_mtime if CONFIG_FILE.exists() else 0
            return ini_t > cfg_t + 3
        except OSError:
            return False

    def _export_ini_silent(self) -> bool:
        """保存设置后顺手把值写回原版 Config.ini，两边保持一致，避免下次启动互相覆盖。"""
        if not self.cfg["options"].get("share_config_ini"):
            return False
        path = self._ini_path()
        if path is None:
            return False
        if self._original_running():
            return False
        try:
            ini = config_ini.ConfigIni(path)
            cfg = copy.deepcopy(self.cfg)
            for k in ("win_x", "win_y", "width", "height"):
                cfg["options"].pop(k, None)
            config_ini.export_options(ini, cfg)
            ini.save()
            # 回写后让 ini 不比 json 新，免得下次启动反过来覆盖
            try:
                t = CONFIG_FILE.stat().st_mtime
                os.utime(path, (t, t))
            except OSError:
                pass
            return True
        except Exception:                         # noqa: BLE001
            return False

    def _import_ini(self, persist: bool = True) -> int:
        """把原版 Config.ini 读进当前配置，返回生效键数。"""
        path = self._ini_path()
        if path is None:
            if persist:
                messagebox.showinfo("共用配置", "未找到共用配置文件：\nFiles\\Config.ini", parent=self)
            return 0
        ini = config_ini.ConfigIni(path)
        applied = config_ini.import_options(ini, self.cfg)
        if persist:
            save_cfg(self.cfg)
        return len(applied)

    def _export_ini_on_exit(self) -> None:
        """退出时回写 Config.ini（原版若在运行，它退出时会覆盖——这是双向共用的固有冲突）。

        只有在用户真的拖动/调宽过窗口时才回写几何，避免仅仅启动一下就改掉
        原版记录的窗口位置。
        """
        if not self.cfg["options"].get("share_config_ini"):
            return
        path = self._ini_path()
        if path is None:
            return
        cfg = self.cfg
        if not getattr(self, "_geom_dirty", False):
            cfg = copy.deepcopy(self.cfg)
            for k in ("win_x", "win_y", "width", "height"):
                cfg["options"].pop(k, None)
        ini = config_ini.ConfigIni(path)
        config_ini.export_options(ini, cfg)
        ini.save()

    def _toggle_share_ini(self, on: bool) -> None:
        """托盘菜单里切换「与原版共用设置」。"""
        self.cfg["options"]["share_config_ini"] = bool(on)
        save_cfg(self.cfg)
        if on:
            n = self._import_ini()
            self._geom_dirty = False
            self._apply_options()
            if n:
                messagebox.showinfo("共用配置", f"已开启共用，并导入 {n} 项设置。", parent=self)

    def _do_import_ini(self) -> None:
        """高级设置里点「立即导入」。"""
        n = self._import_ini()
        if n:
            # 导入后要把值真正落到当前运行的界面上（透明度/置顶/托盘/开机启动/
            # 皮肤颜色），否则用户点完看到的还是旧样子，会以为没导入。
            self._geom_dirty = False
            self._apply_options()
            messagebox.showinfo("共用配置",
                                f"已导入并应用 {n} 项设置。\n窗口尺寸/位置在下次启动时生效。",
                                parent=self)

    def _export_ini(self) -> bool:
        """把当前配置写回原版 Config.ini。"""
        path = self._ini_path()
        if path is None:
            messagebox.showinfo("共用配置", "未找到共用配置文件：\nFiles\\Config.ini", parent=self)
            return False
        if self._original_running():
            if not messagebox.askyesno(
                    "共用配置",
                    "检测到 VStart.exe 正在运行。\n"
                    "现在写回 Config.ini，它退出时可能覆盖你的设置。\n\n仍要继续吗？",
                    parent=self):
                return False
        ini = config_ini.ConfigIni(path)
        config_ini.export_options(ini, self.cfg)
        ini.save()
        return True

    # ---------- 窗口位置持久化 ----------
    def _restore_geometry(self) -> tuple[int, int]:
        """恢复上次的窗口位置；越界（比如换了显示器）则回落到默认位置。"""
        opt = self.cfg["options"]
        try:
            x = int(opt.get("win_x"))
            y = int(opt.get("win_y"))
        except (TypeError, ValueError):
            return (120, 80)
        # 按窗口附近那块显示器的可用区域判断（副屏上的位置不能拿主屏尺寸卡）
        try:
            w = int(self.cur_w)
            h = int(self.cur_h)
        except Exception:
            w, h = 360, 520
        left, top, right, bottom = _work_area_for(x, y, w, h)
        if not (left - 4 <= x <= right - 40 and top <= y <= bottom - 40):
            return (120, 80)
        return (x, y)

    def _remember_geometry(self) -> None:
        """把当前左上角写回配置（原版 [XList] left/Top 的等价物）。"""
        if getattr(self, "_edge_hidden", False):
            return
        opt = self.cfg["options"]
        opt["win_x"] = int(self.winfo_x())
        opt["win_y"] = int(self.winfo_y())
        opt["height"] = int(self.cur_h)
        save_cfg(self.cfg)

    # ---------- 拖放添加（Win32 WM_DROPFILES）----------
    def _enable_drop_target(self):
        """让无边框窗口接受资源管理器拖入的文件/文件夹。"""
        self._old_wndproc = None
        self._drop_wndproc_ref = None
        self._drop_queue = []
        self._tray_queue = []          # WndProc 只往这里塞，主线程轮询执行
        self._drop_id = self.after(200, self._drain_drop_queue)
        try:
            raw = self.winfo_id()
            child = int(raw, 16) if isinstance(raw, str) else int(raw)
            user32 = ctypes.windll.user32
            # winfo_id 是 Tk 的子窗口；拖放消息投递到顶层窗口。
            top = child
            for _ in range(8):
                parent = user32.GetParent(top)
                if not parent:
                    break
                top = parent
            hwnd = wintypes.HWND(top)
            self._drop_hwnd = top
            shell32 = ctypes.windll.shell32
            shell32.DragAcceptFiles(hwnd, True)
            shell32.DragQueryFileW.restype = wintypes.UINT
            shell32.DragQueryFileW.argtypes = None
            shell32.DragFinish.argtypes = None

            app = self
            LRESULT = getattr(wintypes, "LRESULT", ctypes.c_ssize_t)
            WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND,
                                         wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

            def wndproc(h, msg, wp, lp):
                if msg == WM_TRAYICON:
                    # 托盘图标消息：lp = 事件类型
                    event = lp & 0xFFFF
                    # 这里绝对不能碰 Tk（after_idle / 弹菜单 / deiconify 都不行）：
                    # 这个回调不是从 Python 主线程进的，调 Tk 会直接把进程搞崩
                    # （Fatal Python error: PyEval_RestoreThread ... GIL）。
                    # 只往纯 Python 队列里塞，主线程的 _drain_drop_queue 会来取。
                    if event == 0x0202:  # WM_LBUTTONUP，只有真正单击才切换窗口
                        app._tray_queue.append("click")
                    elif event == 0x0205:  # WM_RBUTTONUP
                        app._tray_queue.append("menu")
                    return 0
                if msg == 0x0233:  # WM_DROPFILES
                    try:
                        if os.environ.get("VSTART_DEBUG_DROP"):
                            print("[drop] WM_DROPFILES received", flush=True)
                        hdrop = wintypes.HANDLE(wp)
                        n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                        files = []
                        for i in range(n):
                            length = shell32.DragQueryFileW(hdrop, i, None, 0)
                            buf = ctypes.create_unicode_buffer(length + 1)
                            shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                            files.append(buf.value)
                        shell32.DragFinish(hdrop)
                        if os.environ.get("VSTART_DEBUG_DROP"):
                            print("[drop] files:", files, flush=True)
                        # WndProc 回调中 Tk 的 GIL 状态不稳定，不能直接调 app.after()；
                        # 先放入队列，由主线程轮询处理。
                        app._drop_queue.extend(files)
                    except Exception as exc:
                        if os.environ.get("VSTART_DEBUG_DROP"):
                            print("[drop] read failed:", exc, flush=True)
                    return 0
                return user32.CallWindowProcW(app._old_wndproc, h, msg, wp, lp)

            self._drop_wndproc_ref = WNDPROC(wndproc)
            user32.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
            user32.CallWindowProcW.argtypes = [ctypes.c_ssize_t, wintypes.HWND,
                                               wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.CallWindowProcW.restype = LRESULT
            self._old_wndproc = user32.SetWindowLongPtrW(
                hwnd, -4, ctypes.cast(self._drop_wndproc_ref, ctypes.c_void_p))
        except Exception as exc:
            if os.environ.get("VSTART_DEBUG_DROP"):
                print("[drop] enable failed:", exc, flush=True)
        # 托盘图标改用自己的隐藏窗口：不挂在 Tk 窗口上，
        # 免得 Tk 重建窗口/切状态时把 WndProc 冲掉，托盘消息收不到。
        self._tray_added = False
        if not self._create_tray_window():
            self._tray_hwnd = getattr(self, "_drop_hwnd", 0)

    def _create_tray_window(self):
        """建一个独立隐藏窗口专门收托盘消息。成功返回 True。"""
        if getattr(self, "_tray_hwnd", 0) and getattr(self, "_tray_wndproc", None):
            return True
        try:
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            # 模块句柄同样是 64 位指针，必须声明返回类型，否则被截断
            kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
            kernel32.GetModuleHandleW.restype = wintypes.HMODULE
            user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
            user32.RegisterWindowMessageW.restype = wintypes.UINT
            WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND,
                                         wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
            try:
                tb_msg = int(user32.RegisterWindowMessageW("TaskbarCreated"))
            except Exception:
                tb_msg = 0
            app = self
            # 类名必须唯一：同名类在进程里只注册一次，旧的回调指针被回收后
            # 窗口会调用到已释放的内存，直接 0xC000041D 崩掉。
            cls_name = "VStartTrayWnd_%x" % id(self)
            hinst = kernel32.GetModuleHandleW(None)

            def wndproc(h, msg, wp, lp):
                # 这里只能碰纯 Python 对象，任何 Tk 调用都会崩（GIL）
                if tb_msg and msg == tb_msg:
                    app._tray_queue.append("readd")
                    return 0
                if msg == WM_TRAYICON:
                    ev = lp & 0xFFFF
                    if ev == 0x0202:      # 左键单击
                        app._tray_queue.append("click")
                    elif ev == 0x0205:    # 右键单击
                        app._tray_queue.append("menu")
                    return 0
                return user32.DefWindowProcW(h, msg, wp, lp)

            class WNDCLASSW(ctypes.Structure):
                _fields_ = [("style", wintypes.UINT),
                            ("lpfnWndProc", WNDPROC),
                            ("cbClsExtra", ctypes.c_int),
                            ("cbWndExtra", ctypes.c_int),
                            ("hInstance", wintypes.HINSTANCE),
                            ("hIcon", wintypes.HICON),
                            ("hCursor", wintypes.HANDLE),
                            ("hbrBackground", wintypes.HBRUSH),
                            ("lpszMenuName", wintypes.LPCWSTR),
                            ("lpszClassName", wintypes.LPCWSTR)]

            proc_ref = WNDPROC(wndproc)
            wc = WNDCLASSW()
            wc.style = 0
            wc.lpfnWndProc = proc_ref
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            # 64 位下句柄必须按指针传：不声明 argtypes/restype 会被截成 32 位，
            # hInstance 被砍掉高位后 RegisterClassW / CreateWindowExW 直接访问越界，
            # 打包版一启动就 access violation（用户看到的「程序无故退出」）。
            user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
            user32.RegisterClassW.restype = ctypes.c_ushort
            user32.CreateWindowExW.argtypes = [
                wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
                ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
                wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID]
            user32.CreateWindowExW.restype = wintypes.HWND
            user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT,
                                              wintypes.WPARAM, wintypes.LPARAM]
            user32.DefWindowProcW.restype = ctypes.c_ssize_t
            user32.RegisterClassW(ctypes.byref(wc))
            hwnd = user32.CreateWindowExW(0, cls_name, "VStartTray", 0,
                                          0, 0, 0, 0, None, None, hinst, None)
            if not hwnd:
                return False
            self._tray_wndproc = proc_ref
            # 保留所有窗口过程引用，绝不让 ctypes 回调对象被回收
            procs = getattr(self, "_tray_procs", None)
            if procs is None:
                procs = []
                self._tray_procs = procs
            procs.append(proc_ref)
            self._tray_hwnd = int(hwnd)
            return True
        except Exception as exc:
            _crash_write("tray-window", "创建托盘窗口失败: %r" % (exc,))
            return False

    # ---------- 系统托盘图标（Shell_NotifyIconW）----------
    def _tray_getrect_hr(self):
        """当前 hWnd+uID 在 shell 里的状态：0=可见，1=已登记但折叠在溢出区，
        其它=没有这个图标；探测本身失败返回 None。"""
        try:
            class _NID_ID(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint32), ("hWnd", ctypes.c_void_p),
                            ("uID", ctypes.c_uint32), ("guidItem", ctypes.c_byte * 16)]

            ident = _NID_ID()
            ident.cbSize = ctypes.sizeof(ident)
            ident.hWnd = ctypes.c_void_p(int(getattr(self, "_tray_hwnd", 0)))
            ident.uID = getattr(self, "_tray_uid", 1)
            rc = wintypes.RECT()
            fn = ctypes.windll.shell32.Shell_NotifyIconGetRect
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
            fn.restype = ctypes.c_long
            return int(fn(ctypes.byref(ident), ctypes.byref(rc))) & 0xFFFFFFFF
        except Exception:
            return None

    def _tray_exists(self) -> bool:
        """shell 里到底有没有这个图标（折叠进溢出区也算有）。"""
        return self._tray_getrect_hr() in (0, 1)

    def _tray_delete_raw(self) -> None:
        """直接按 hWnd+uID 删一次，用来清理上一次没删干净的孤儿条目。"""
        try:
            nid = getattr(self, "_tray_nid", None)
            if nid is None:
                nid = _NOTIFYICONDATAW()
                nid.cbSize = ctypes.sizeof(nid)
                nid.hWnd = ctypes.c_void_p(self._tray_hwnd)
                nid.uID = getattr(self, "_tray_uid", 1)
            shell32 = ctypes.windll.shell32
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL
            shell32.Shell_NotifyIconW(1, ctypes.byref(nid))     # NIM_DELETE
        except Exception as exc:                              # noqa: BLE001
            _swallow('vstart_clone._tray_delete_raw', exc)

    def _tray_verify(self):
        """确认托盘图标真的躺在 shell 里：GetRect 成功即说明图标可见。"""
        try:
            class _NID_ID(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint32), ("hWnd", ctypes.c_void_p),
                            ("uID", ctypes.c_uint32), ("guidItem", ctypes.c_byte * 16)]

            ident = _NID_ID()
            ident.cbSize = ctypes.sizeof(ident)
            ident.hWnd = ctypes.c_void_p(int(getattr(self, "_tray_hwnd", 0)))
            ident.uID = getattr(self, "_tray_uid", 1)
            rc = wintypes.RECT()
            fn = ctypes.windll.shell32.Shell_NotifyIconGetRect
            fn.argtypes = [ctypes.c_void_p, ctypes.POINTER(wintypes.RECT)]
            fn.restype = ctypes.c_long
            hr = fn(ctypes.byref(ident), ctypes.byref(rc))
            _crash_write("tray", "GetRect hr=0x%08x rect=(%d,%d,%d,%d) added=%s"
                         % (hr & 0xFFFFFFFF, rc.left, rc.top, rc.right, rc.bottom,
                            getattr(self, "_tray_added", None)))
        except Exception as exc:
            _crash_write("tray", "GetRect 异常 %r" % (exc,))

    def _tray_add(self, force: bool = False):
        """按 tray_mode 注册托盘图标。不显示模式则跳过。

        force=True 用于「点了关闭键要缩进托盘」：即使当前是「仅最小化时」也要先挂上图标。
        """
        mode = self.cfg["options"].get("tray_mode", "不显示")
        if mode == "不显示":
            return
        if mode == "仅最小化时" and not force:
            return
        if not getattr(self, "_tray_hwnd", 0):
            return
        if getattr(self, "_tray_added", False):
            return
        try:
            shell32 = ctypes.windll.shell32
            user32 = ctypes.windll.user32
            # 优先用程序自身图标（exe 内嵌），失败回退系统默认应用图标
            icon_path = (str(Path(sys.executable)) if getattr(sys, "frozen", False)
                         else str(ICONS / "app.ico"))
            hicon = 0
            if icon_path:
                try:
                    # 64 位下 HICON 是指针，不设 restype 会被截成 int → 句柄无效
                    shell32.ExtractIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR, ctypes.c_int]
                    shell32.ExtractIconW.restype = wintypes.HICON
                    hicon = shell32.ExtractIconW(None, icon_path, 0)
                except Exception:
                    hicon = 0
            if not hicon:
                # IDI_APPLICATION：MAKEINTRESOURCE(32516) 作为 LPCWSTR 传入
                user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
                user32.LoadIconW.restype = wintypes.HICON
                hicon = user32.LoadIconW(None, ctypes.cast(ctypes.c_void_p(32516), wintypes.LPCWSTR))
            shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(_NOTIFYICONDATAW)]
            shell32.Shell_NotifyIconW.restype = wintypes.BOOL

            def _build(uid):
                n = _NOTIFYICONDATAW()
                n.cbSize = ctypes.sizeof(n)
                n.hWnd = ctypes.c_void_p(self._tray_hwnd)
                n.uID = uid
                n.uFlags = 0x0001 | 0x0002 | 0x0004  # NIF_ICON|NIF_MESSAGE|NIF_TIP
                n.uCallbackMessage = WM_TRAYICON
                n.hIcon = ctypes.c_void_p(hicon)
                n.szTip = "MStart启动"
                return n

            nid = _build(getattr(self, "_tray_uid", 1))
            ok = shell32.Shell_NotifyIconW(0, ctypes.byref(nid))  # NIM_ADD
            if not ok:
                # shell 里可能残留着同 hWnd+uID 的孤儿条目（上一次 NIM_DELETE 没真生效），
                # 这时 NIM_ADD 一律返回 FALSE，_tray_added 就永远 False ——
                # 表现就是点关闭窗口不收起、每次还弹"托盘图标暂时没挂上"。
                # 处理办法：先删一次，再换一个 uID 重新加，不死守同一个身份。
                self._tray_nid = nid
                self._tray_delete_raw()
                self._tray_uid = getattr(self, "_tray_uid", 1) + 1
                nid = _build(self._tray_uid)
                ok = shell32.Shell_NotifyIconW(0, ctypes.byref(nid))
                _crash_write("tray", "首次 NIM_ADD 失败，换 uID=%d 重试 → %s"
                             % (self._tray_uid, bool(ok)))
            self._tray_nid = nid
            self._tray_hicon = hicon
            self._tray_added = bool(ok)
            if not ok:
                # Explorer 托盘未就绪：延时重试一次（真实场景只注册一次，通常直接成功）
                self.after(1000, lambda: self._tray_retry())
            else:
                self.after(1200, self._tray_verify)
        except Exception:
            self._tray_added = False

    def _tray_retry(self):
        """重试一次：直接整段走 _tray_add（它会自己处理孤儿条目和换 uID）。"""
        if getattr(self, "_tray_added", False):
            return
        try:
            self._tray_add(force=True)
        except Exception as exc:                              # noqa: BLE001
            _swallow('vstart_clone._tray_retry', exc)

    def _tray_remove(self):
        if not getattr(self, "_tray_added", False):
            return
        try:
            self._tray_delete_raw()
        finally:
            self._tray_added = False

    def _tray_readd(self):
        """托盘图标丢失（Explorer 重启等）后重新挂上；挂不上就退避重试。"""
        try:
            self._tray_added = False
            nid = getattr(self, "_tray_nid", None)
            if nid is not None:
                try:
                    ctypes.windll.shell32.Shell_NotifyIconW(1, ctypes.byref(nid))  # 先清理残留
                except Exception as exc:
                    _swallow('vstart_clone._tray_readd', exc)
            self._tray_add(force=True)
            if getattr(self, "_tray_added", False):
                self._tray_readd_tries = 0
                _crash_write("tray", "托盘图标已重新挂上")
                return
            tries = getattr(self, "_tray_readd_tries", 0) + 1
            self._tray_readd_tries = tries
            if tries >= 4:
                # 连着挂不上：老记录可能卡在 shell 里，换个 uID 重新添加
                self._tray_uid = getattr(self, "_tray_uid", 1) + 1
            if tries <= 10:
                self.after(700, self._tray_readd)
        except Exception as exc:
            _crash_write("tray", "readd 异常: %r" % (exc,))

    def _on_callback_exception(self, exc, val, tb):
        """Tk 回调里冒出来的异常：记进 crash.log，别静默吞掉。

        首次出错给用户一个交代（本次会话只问一次），避免"点了一下就没反应"
        却完全查不到原因；后续同类异常继续记日志，不再打扰。
        """
        import traceback
        text = "".join(traceback.format_exception(exc, val, tb))
        _crash_write("tk-callback", text)
        try:
            if sys.__stderr__ is not None:
                sys.__stderr__.write(text)
        except Exception as werr:      # 本函数的参数就叫 exc，不能同名绑定
            _swallow('vstart_clone._on_callback_exception', werr)
        if getattr(self, "_tk_err_prompted", False):
            return
        self._tk_err_prompted = True
        try:
            snap = _config_snapshot("tk-callback")
        except Exception:
            snap = ""
        msg = ("界面操作出错：\n%s: %s\n\n已记录到日志（高级设置 → 其他 → 查看日志）"
               % (getattr(exc, "__name__", "Error"), str(val)[:180]))
        if snap:
            msg += "\n配置已备份：" + Path(snap).name
        try:
            if _native_ask(msg + "\n\n是否重启程序？（选「否」继续使用当前会话）", "MStart"):
                try:
                    self.destroy()
                except Exception as werr:
                    _swallow('vstart_clone._on_callback_exception', werr)
                _spawn_restart()
        except Exception as werr:
            _swallow('vstart_clone._on_callback_exception', werr)

    def _tray_click(self):
        """左键托盘：单击 = 显示/隐藏切换；双击 = 只唤出，绝不隐藏。

        不做延迟判定（延迟会让人觉得慢半拍）：第一下照常切换，
        450ms 内的第二下只负责把窗口叫出来，所以双击下来窗口一定在。
        """
        try:
            if self.cfg["options"].get("tray_start_enable"):
                self._tray_menu()
                return
            now = time.monotonic()
            last = getattr(self, "_tray_last_up", 0.0)
            self._tray_last_up = now
            if 0 < now - last < 0.45:
                # 双击的第二次抬起：撤销刚才可能发生的隐藏
                self._tray_show_only()
                return
            self._tray_click_fire()
        except Exception as exc:
            _swallow('vstart_clone._tray_click', exc)

    def _tray_click_fire(self):
        """单击落地：显示/隐藏切换（原逻辑）。"""
        try:
            hidden = self.state() == "withdrawn" or not self.winfo_viewable()
            if getattr(self, "_mini", False):
                self._restore_from_mini()
            elif hidden:
                if not self._tray_can_show():
                    return
                self.deiconify(); self.lift(); self.focus_force()
            elif self.cfg["options"].get("tray_click_activate"):
                # 单击只负责激活，不隐藏；隐藏用右键菜单
                self._relock_cats()
                self.lift(); self.focus_force()
            else:
                self._relock_cats(redraw=False)
                self.withdraw()
                _taskbar_tab("delete", self)
        except Exception as exc:
            _swallow('vstart_clone._tray_click_fire', exc)

    def _relock_cats(self, redraw: bool = True) -> None:
        """把加密栏目重新上锁（离开窗口算一次离开，回来就得重新输口令）。

        redraw=False 用于「马上要隐藏窗口」时：先把状态改掉，画面等下次渲染，
        免得正要收进托盘时界面还闪一下。
        """
        try:
            changed = False
            for page in self.cfg.get("pages") or []:
                for cat in page.get("cats") or []:
                    if cat.get("encrypted") and cat.get("_unlocked"):
                        cat.pop("_unlocked", None)
                        changed = True
            if changed:
                # 展开着的加密栏目一并收起，别让内容继续摆在那
                exp = self.cfg.get("expanded")
                cats = self._cur_page().get("cats") or []
                if isinstance(exp, int) and 0 <= exp < len(cats):
                    cat = cats[exp]
                    if cat.get("encrypted") and not cat.get("_unlocked"):
                        self.cfg["expanded"] = None
                        self.scroll = 0
                if redraw:
                    self._render()
        except Exception as exc:
            _swallow('vstart_clone._relock_cats', exc)

    def _tray_can_show(self) -> bool:
        """从托盘唤出前是否需要登录口令（勾了才拦）。"""
        if self.cfg["options"].get("relock_on_show"):
            if not security.require_login_pwd(self):
                return False
        self._relock_cats()
        return True

    def _tray_show_only(self):
        """双击托盘：只把窗口叫出来，不隐藏、不退出。"""
        try:
            if getattr(self, "_mini", False):
                self._restore_from_mini()
                return
            if self.state() == "withdrawn" or not self.winfo_viewable():
                if not self._tray_can_show():
                    return
                self.deiconify()
            self.lift()
            self.focus_force()
        except Exception as exc:
            _swallow('vstart_clone._tray_show_only', exc)

    def _traystart_pages(self) -> list:
        """TrayStart 要列出的分页（原版「使用以下类别文件」多选）。"""
        pages = self.cfg.get("pages", [])
        opt = self.cfg["options"]
        sel = opt.get("traystart_cats") or []
        if not sel and opt.get("tray_start_file"):
            # 原版 Config.ini 的 TrayStartFile 是单个类别文件名，作为兜底
            sel = [str(opt["tray_start_file"])]
        if not sel:
            return list(pages)
        picked = [p for p in pages if p.get("name") in sel]
        return picked or list(pages)

    # ---------- 托盘右键菜单（自绘面板：点屏幕任意位置必定关闭）----------
    def _tray_menu_items(self):
        """菜单内容整理成 [(kind, text, cmd, extra)]，kind ∈ cmd/sep/check/sub。"""
        items = [("cmd", "显示/隐藏", self._tray_click, None),
                 ("sep", None, None, None)]
        if self.cfg["options"].get("tray_start_enable"):
            for page in self._traystart_pages():
                if not page.get("cats"):
                    continue
                sub = []
                for cat in page["cats"]:
                    if cat.get("hide_cat"):
                        continue
                    leaves = [("cmd", (e.get("name", "") or "")[:24],
                               (lambda ent=e: self._tray_launch(ent)), None)
                              for e in cat.get("entries", [])]
                    if leaves:
                        sub.append(("sub", cat.get("name", ""), None, leaves))
                if sub:
                    items.append(("sub", page.get("name", ""), None, sub))
            items.append(("sep", None, None, None))
        items.append(("check", "共用 Config.ini 设置", None,
                      bool(self.cfg["options"].get("share_config_ini"))))
        if config_ini.find_ini(APP_DIR):
            items.append(("cmd", "立即导入 Config.ini 设置", self._do_import_ini, None))
        items.append(("sep", None, None, None))
        items.append(("cmd", "导出诊断报告…", self._export_diag, None))
        items.append(("check", "启用 DPI 感知（重启生效）", self._toggle_dpi_aware,
                      bool(self.cfg["options"].get("dpi_aware"))))
        items.append(("sep", None, None, None))
        items.append(("cmd", "关机（先执行关机前任务）",
                      lambda: self._tray_power("shutdown"), None))
        items.append(("cmd", "重启（先执行重启前任务）",
                      lambda: self._tray_power("restart"), None))
        items.append(("sep", None, None, None))
        items.append(("cmd", "退出", self._tray_exit, None))
        return items

    def _toggle_dpi_aware(self):
        """托盘菜单勾选：写配置，下次启动生效（本进程已建窗口，切不了）。"""
        opt = self.cfg["options"]
        opt["dpi_aware"] = not bool(opt.get("dpi_aware"))
        try:
            save_cfg(self.cfg)
        except Exception as exc:
            _swallow('vstart_clone._toggle_dpi_aware', exc)
        on = opt["dpi_aware"]
        try:
            self._toast_hint("DPI 感知已" + ("开启" if on else "关闭") + "，重启后生效", 3000)
        except Exception as exc:
            _swallow('vstart_clone._toggle_dpi_aware', exc)

    def _tray_menu(self):
        """弹出托盘菜单。用自绘窗口，不用 Tk 原生菜单。"""
        try:
            self._tray_menu_close()
            px, py = self.winfo_pointerx(), self.winfo_pointery()
            win = self._tray_menu_panel(self._tray_menu_items())
            if win is None:
                return
            self._tray_menu_place(win, px - 8, py - 10)
            self._tray_menu_wins.append(win)
            # 先清掉「刚才那次右键」遗留的按键标志，200ms 后再开始盯着鼠标
            try:
                u = ctypes.windll.user32
                u.GetAsyncKeyState(0x01)
                u.GetAsyncKeyState(0x02)
            except Exception as exc:
                _swallow('vstart_clone._tray_menu', exc)
            self._tray_menu_watch_id = self.after(200, self._tray_menu_watch)
        except Exception as exc:
            _crash_write("tray-menu", "弹出失败 %r" % (exc,))

    def _tray_menu_place(self, win, x, y):
        win.update_idletasks()
        w, h = win.winfo_reqwidth(), win.winfo_reqheight()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        x = max(6, min(int(x), sw - w - 6))
        y = max(6, min(int(y), sh - h - 48))
        win.geometry("%dx%d+%d+%d" % (w, h, x, y))
        win.deiconify()
        try:
            win.lift()
            win.focus_force()      # 必须拿到焦点，失焦才能关
        except Exception as exc:
            _swallow('vstart_clone._tray_menu_place', exc)

    def _tray_menu_panel(self, items):
        """画一块菜单面板（系统菜单的浅灰底 + 悬停高亮），返回 Toplevel。"""
        BG = "#f0f0f0"
        import tkinter.font as tkfont
        win = tk.Toplevel(self)
        win.overrideredirect(True)
        try:
            win.attributes("-topmost", True)
        except Exception as exc:
            _swallow('vstart_clone._tray_menu_panel', exc)
        win.withdraw()
        # 外圈两道：深灰勾边 + 紧贴的一圈浅灰，做出系统菜单那种立体边
        outer = tk.Frame(win, bg="#6f6f6f")
        outer.pack(fill="both", expand=True)
        edge = tk.Frame(outer, bg="#c9c9c9")
        edge.pack(fill="both", expand=True, padx=1, pady=1)
        inner = tk.Frame(edge, bg=BG)
        inner.pack(fill="both", expand=True, padx=1, pady=1)
        f = tkfont.Font(family="Microsoft YaHei", size=9)
        rows = []
        for it in items:
            if it[0] == "sep":
                tk.Frame(inner, bg="#d7d7d7", height=1).pack(fill="x", pady=4)
                continue
            text = it[1] or ""
            if it[0] == "sub":
                text = text + "    ›"
            row = tk.Frame(inner, bg=BG)
            row.pack(fill="x")
            # 左侧固定宽度的勾选位：所有行文字都从同一条竖线开始
            mark = "✓" if (it[0] == "check" and it[3]) else ""
            mk = tk.Label(row, text=mark, bg=BG, fg="#000000", font=f,
                          width=2, anchor="w", pady=1)
            mk.pack(side="left", padx=(8, 0))
            lab = tk.Label(row, text=text, bg=BG, fg="#000000",
                           font=f, anchor="w", pady=1)
            lab.pack(side="left", fill="both", expand=True, padx=(0, 12))
            rows.append((row, (mk, lab), it))

        def paint(ws, color):
            for w in ws:
                try:
                    w.configure(bg=color)
                except Exception as exc:
                    _swallow('vstart_clone.paint', exc)

        for row, labels, it in rows:
            def on_enter(e, r=row, ls=labels):
                paint((r,) + tuple(ls), "#cde6ff")

            def on_leave(e, r=row, ls=labels):
                paint((r,) + tuple(ls), "#f0f0f0")

            def on_click(e, item=it):
                self._tray_menu_fire(item)
                return "break"

            for w in (row,) + tuple(labels):
                w.bind("<Enter>", on_enter)
                w.bind("<Leave>", on_leave)
                w.bind("<Button-1>", on_click)
        win.bind("<Escape>", lambda e: self._tray_menu_close())
        # 焦点一丢（点了桌面/别的程序/别处）就收起菜单，这是最可靠的一条
        win.bind("<FocusOut>", lambda e: self.after(60, self._tray_menu_close))
        win.update_idletasks()
        return win

    def _tray_menu_fire(self, item):
        kind, text, cmd, extra = item
        try:
            if kind == "sub":
                self._tray_menu_sub(extra)
                return
            if kind == "check":
                self._tray_menu_close()
                if cmd:
                    self.after(15, cmd)
                    return
                newv = not bool(self.cfg["options"].get("share_config_ini"))
                self.after(15, lambda: self._toggle_share_ini(newv))
                return
            self._tray_menu_close()
            if cmd:
                self.after(15, cmd)
        except Exception as exc:
            _crash_write("tray-menu", "命令失败 %r" % (exc,))

    def _tray_menu_sub(self, sub_items):
        wins = getattr(self, "_tray_menu_wins", [])
        if not wins:
            return
        while len(wins) > 1:
            w = wins.pop()
            try:
                w.destroy()
            except Exception as exc:
                _swallow('vstart_clone._tray_menu_sub', exc)
        win = self._tray_menu_panel(sub_items)
        if win is None:
            return
        px, py = self.winfo_pointerx(), self.winfo_pointery()
        self._tray_menu_place(win, px + 4, py - 12)
        wins.append(win)
        if not getattr(self, "_tray_menu_watch_id", None):
            self._tray_menu_watch()

    def _tray_menu_watch(self, ticks: int = 0):
        """盯着鼠标：按下点落在任何面板之外就立刻全部收起。"""
        self._tray_menu_watch_id = None
        wins = [w for w in getattr(self, "_tray_menu_wins", []) if w.winfo_exists()]
        self._tray_menu_wins = wins
        if not wins:
            return
        if ticks > 3000:
            self._tray_menu_close()
            return
        down = 0
        try:
            u = ctypes.windll.user32
            # 0x8000 = 当前按着，0x0001 = 上次查询后按过（快按快松也能抓到）
            down = (u.GetAsyncKeyState(0x01) | u.GetAsyncKeyState(0x02)) & 0x8001
        except Exception:
            down = 0
        if down:
            px, py = self.winfo_pointerx(), self.winfo_pointery()
            inside = False
            for w in wins:
                try:
                    if not w.winfo_ismapped():
                        continue
                    x, y = w.winfo_rootx(), w.winfo_rooty()
                    if x <= px <= x + w.winfo_width() and y <= py <= y + w.winfo_height():
                        inside = True
                        break
                except Exception:
                    continue
            if not inside:
                self._tray_menu_close()
                return
        self._tray_menu_watch_id = self.after(60, lambda: self._tray_menu_watch(ticks + 1))

    def _tray_menu_close(self):
        jid = getattr(self, "_tray_menu_watch_id", None)
        self._tray_menu_watch_id = None
        if jid:
            try:
                self.after_cancel(jid)
            except Exception as exc:
                _swallow('vstart_clone._tray_menu_close', exc)
        for w in getattr(self, "_tray_menu_wins", []):
            try:
                w.destroy()
            except Exception as exc:
                _swallow('vstart_clone._tray_menu_close', exc)
        self._tray_menu_wins = []

    def _quit_app(self, ask: bool = True):      # noqa: ARG002  保留参数兼容老调用
        """唯一的退出入口：所有「退出」都走这里，行为才一致。

        以前这里会弹一个「确定退出吗」的确认框，还声称退出后助手和小程序会
        一起关掉。但桌面助手是独立进程（自己开机自启、自己管自己的窗口），
        主程序退出根本带不走它——提示说的和实际做的对不上，点了「是」还以为
        助手也关了。现在直接退，MStart 和桌面助手各关各的。
        """
        if getattr(self, "_quitting", False):
            return
        self._quitting = True
        try:
            self.destroy()
        except Exception:
            self._quitting = False

    def _tray_exit(self):
        """托盘 → 退出：统一走 _quit_app（会先问一句）。"""
        self._quit_app()

    def _tray_launch(self, entry: dict):
        """从托盘菜单启动一个条目（同样受文件夹保护约束）。"""
        if not security.require_folder_pwd(self, str(entry.get("path", ""))):
            return
        err = launch_entry(entry, self.cfg["options"])
        if err:
            messagebox.showerror("MStart", f"启动失败：\n{err}", parent=self)
    def destroy(self):
        """退出前记录窗口位置、回写原版配置并移除托盘图标。

        加了重入保护：托盘退出、系统菜单退出、异常重启可能同时触发，
        重复跑一遍清理会去碰已经销毁的控件，反而留下 Tcl 报错。
        """
        if getattr(self, "_destroying", False):
            return
        self._destroying = True
        # 谁触发的退出，留一行调用者——排查「托盘里无故退出」够用，
        # 又不至于把 crash.log 冲成全屏的正常退出栈
        try:
            import traceback
            st = traceback.extract_stack()[-3:-1]
            who = " ← ".join(f"{Path(f.filename).name}:{f.lineno}" for f in reversed(st))
            _crash_write("destroy", f"退出主窗口 ← {who}")
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        # 先取消所有 after 定时器，否则窗口销毁后回调仍会触发 Tcl 报错
        for attr in ("_tick_scheduled_id", "_tick_hotkeys_id", "_geom_guard_id", "_clock_id",
                     "_drop_id", "_tip_after", "_tray_menu_watch_id",
                     "_render_idle_id", "_outside_watch_id"):
            jid = getattr(self, attr, None)
            if jid:
                try:
                    self.after_cancel(jid)
                except Exception as exc:
                    _swallow('vstart_clone.destroy', exc)
                setattr(self, attr, None)
        self._closing = True
        try:
            self._tray_menu_close()
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        try:
            # 只有用户真的拖过/调过窗口才回写位置尺寸：否则会把「立即导入」进来的
            # 原版窗口位置/高度，用当前窗口的坐标覆盖掉，等于白导入。
            if getattr(self, "_geom_dirty", False):
                self._remember_geometry()
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        # 勾了「退出时自动重新上锁」→ 把这次会话解锁的项重新锁上
        try:
            security.relock_if_needed(self)
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        try:
            self._export_ini_on_exit()
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        try:
            self._tray_remove()
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        # 还有排队中的延迟保存，退出前一定同步落盘（_flush_save 走的是后台写盘，
        # 进程马上要退出，这里必须用同步版：它会等后台那次写完再写最新状态）
        if getattr(self, "_save_job", None):
            try:
                self.after_cancel(self._save_job)
            except Exception as exc:
                _swallow('vstart_clone.destroy', exc)
            self._save_job = None
        try:
            save_cfg(self.cfg)
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        super().destroy()

    def _drain_drop_queue(self):
        if getattr(self, "_closing", False):
            return
        if self._drop_queue:
            files = list(self._drop_queue)
            self._drop_queue.clear()
            try:
                self._on_files_dropped(files)
            except Exception as exc:
                _swallow('vstart_clone._drain_drop_queue', exc)
        # 托盘事件同理：WndProc 里只入队，由这里在主线程上真正执行
        if getattr(self, "_tray_queue", None):
            ops = list(self._tray_queue)
            self._tray_queue.clear()
            for op in ops:
                try:
                    if op == "click":
                        self._tray_click()
                    elif op == "menu":
                        self._tray_menu()
                    elif op == "readd":
                        self._tray_readd()
                except Exception as exc:
                    _swallow('vstart_clone._drain_drop_queue', exc)
        self._drop_id = self.after(600 if not self._main_visible() else 200, self._drain_drop_queue)

    def _on_files_dropped(self, files: list[str]):
        """把拖入的文件/文件夹加入当前展开栏目；拖到程序图标上时用该程序打开。"""
        files = [f for f in files if f and os.path.exists(f)]
        if not files:
            return
        if self.cfg["options"].get("drag_to_icon_open"):
            try:
                pt = wintypes.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                kind, data = self._hit_at(pt.x - self.winfo_rootx(), pt.y - self.winfo_rooty())
                if kind == "entry":
                    ci, ei = data
                    ent = self._cur_page()["cats"][ci]["entries"][ei]
                    target = str(ent.get("path") or "").strip()
                    # 相对路径 / U 盘换盘符的条目也按真实路径判断
                    if target and not os.path.isabs(target) \
                            and not target.startswith(("http", "www.", "#", ">", "?")):
                        target = str((APP_DIR / target).resolve())
                    if target and not os.path.isfile(target):
                        fixed, _why = pathres.fix(ent)
                        if fixed:
                            target = fixed
                    progs = (".exe", ".lnk", ".bat", ".cmd", ".com",
                             ".msc", ".appref-ms", ".pif")
                    if (target and os.path.isfile(target)
                            and target.lower().endswith(progs)):
                        params = " ".join(f'"{f}"' for f in files)
                        ctypes.windll.shell32.ShellExecuteW(
                            None, "open", target, params, os.path.dirname(target) or None, 1)
                        name = str(ent.get("name") or Path(target).stem)
                        self._toast_hint("用「%s」打开 %d 个文件" % (name, len(files)))
                        return
                    if target and os.path.isfile(target):
                        self._toast_hint("「%s」不是可执行程序，已收进栏目"
                                         % (ent.get("name") or Path(target).name))
            except Exception as exc:
                _swallow('vstart_clone._on_files_dropped', exc)
        cats = self._cur_page()["cats"]
        if not cats:
            cats.append({"name": "新栏目", "entries": []})
        ci = self.cfg["expanded"]
        if ci is None or ci >= len(cats):
            ci = 0
        self.cfg["expanded"] = ci
        target = cats[ci]
        added = []
        for p in files:
            if os.path.isdir(p):
                name = os.path.basename(p.rstrip("\\/")) or p
                entry = {"name": name, "path": self._stored_path(p), "icon": "", "param": "", "workdir": ""}
            else:
                entry = {"name": Path(p).stem, "path": self._stored_path(p), "icon": "", "param": "", "workdir": ""}
            target.setdefault("entries", []).append(entry)
            added.append(entry["name"])
        save_cfg(self.cfg)
        self._render()

    # ---------- 资源 ----------
    def _img(self, path: Path, size=None):
        key = f"{path}:{size}"
        if not self.cfg["options"].get("no_icon_cache"):
            if key in self.images:
                return self.images[key]
        try:
            im = Image.open(path).convert("RGBA")
        except Exception:
            # 单张资源坏掉（比如被误传进来的 .exe）不该让整个界面起不来，
            # 缓存成 None 直接跳过，调用方各自决定怎么兜底。
            if not self.cfg["options"].get("no_icon_cache"):
                self.images[key] = None
            return None
        if size:
            im = im.resize(size, Image.Resampling.LANCZOS)
        photo = ImageTk.PhotoImage(im)
        if self.cfg["options"].get("no_icon_cache"):
            # 关闭缓存时也要留住引用，否则 Tk 会把图片回收成空白
            self._volatile_images.append(photo)
            if len(self._volatile_images) > 256:
                del self._volatile_images[:128]
            return photo
        self.images[key] = photo
        return photo

    def _chrome(self, name: str, size=None):
        return self._img(CHROME / name, size)

    # 窗口四角是圆角，圆角外面在原版截图里是白底，直接贴上去就是四个白像素点。
    # 这两张外壳图分别占据窗口最上和最下，把对应两个角切成透明（画布透明色透出桌面）。
    _CHROME_CORNERS = {"title.png": ("top",), "menu_bar.png": ("bottom",)}

    @staticmethod
    def _round_corners(im, radius: int = 5, sides=()):
        """把圆角外侧的白底置为透明。

        原版窗口是圆角，圆角外侧在截图里是白底（有的是 247/188 这种接近白的
        过渡色），贴上去就是白像素点。按圆弧硬裁会啃掉 1px 边框（原版边框是
        阶梯形的），所以只在角上 radius+2 见方的小方块里清「接近白的像素」：
        边框是黑的，一块都动不到。
        """
        im = im.convert("RGBA")
        w, h = im.size
        px = im.load()
        box = radius + 2
        seeds = []
        if "top" in sides:
            seeds += [(0, 0), (w - 1, 0)]
        if "bottom" in sides:
            seeds += [(0, h - 1), (w - 1, h - 1)]
        for sx, sy in seeds:
            x0, x1 = (0, box) if sx == 0 else (w - 1 - box, w - 1)
            y0, y1 = (0, box) if sy == 0 else (h - 1 - box, h - 1)
            for y in range(max(0, y0), min(h - 1, y1) + 1):
                for x in range(max(0, x0), min(w - 1, x1) + 1):
                    r, g, b, a = px[x, y]
                    if a and min(r, g, b) >= 170:
                        px[x, y] = (r, g, b, 0)
        return im

    def _chrome_w(self, name: str, w: int):
        """外壳图片按当前窗口宽度横向拉伸（保留上下结构）。"""
        key = f"__cw_{name}:{w}"
        if key not in self.images:
            im = Image.open(CHROME / name).convert("RGBA")
            im = im.resize((w, im.height), Image.Resampling.BILINEAR)
            sides = self._CHROME_CORNERS.get(name)
            if sides:
                im = self._round_corners(im, 5, sides)
            self.images[key] = ImageTk.PhotoImage(im)
        return self.images[key]

    # ---------- 皮肤（Skin\*.bmp + Setup.ini） ----------
    def _skin_roots(self) -> tuple[Path, ...]:
        """皮肤根目录：优先用复刻版自己的 Skin，其次用原版安装目录。"""
        original = app_paths.original_dir()
        if original is not None:
            return (APP_DIR / "Skin", original / "Skin")
        return (APP_DIR / "Skin",)

    def _skin(self):
        """当前皮肤对象。

        「默认」就是 Vista-Black（用户要求把 Vista-Black 定为默认皮肤）：
        配置里没写皮肤、或写着「默认」都按 Vista-Black 处理；只有皮肤目录
        缺失时才退回内置截图外壳（返回 None）。
        """
        name = str(self.cfg["options"].get("skin") or "").strip()
        if name in ("", "默认"):
            name = DEFAULT_SKIN
        if getattr(self, "_skin_cache_name", None) == name:
            return getattr(self, "_skin_cache_obj", None)
        obj = None
        for root in self._skin_roots():
            p = root / name
            if not p.is_dir():
                continue
            try:
                obj = skin_codec.load_skin(p)
            except Exception:
                obj = None
            break
        if obj is not None and not obj.ok:
            obj = None
        self._skin_cache_name = name
        self._skin_cache_obj = obj
        return obj

    def _frame_image(self, W: int, H: int):
        """当前皮肤拼出的外框（PIL，缓存）。"""
        sk = self._skin()
        if sk is None:
            return None
        key = f"__frameimg:{sk.name}:{W}:{H}"
        cache = self.__dict__.setdefault("_pil_cache", {})
        if key not in cache:
            try:
                im = sk.render_frame(W, H, CONTENT_TOP, H - BOTTOM_BAND_TOP)
                # 皮肤外框的圆角靠 skin 自己的透明色标出来，但外框四角那圈像素
                # 是不透明的深色边框——按圆弧蒙版切掉才会露出桌面（几何裁）。
                # 切完再清一遍残留白（有些皮肤的圆角外侧是白底）。
                im = im.convert("RGBA")
                mask = Image.new("L", im.size, 0)
                ImageDraw.Draw(mask).rounded_rectangle(
                    (0, 0, im.width - 1, im.height - 1), radius=5, fill=255)
                im.putalpha(ImageChops.multiply(im.getchannel("A"), mask))
                im = self._round_corners(im, 5, ("top", "bottom"))
                cache[key] = im
                # 只留最近两个尺寸：拖动改尺寸时每帧都是整窗 RGBA（几百 KB），
                # 以前按 (皮肤, W, H) 永久缓存，一次拖动就能堆几十 MB。
                old = [k for k in cache if k.startswith("__frameimg:")]
                for k in old[:-2]:
                    cache.pop(k, None)
            except Exception:
                return None
        return cache[key]

    def _frame_photo(self, W: int, H: int):
        """当前皮肤拼出来的整张窗口外框（含标题栏与左右边框）。"""
        sk = self._skin()
        if sk is None:
            return None
        key = f"__frame:{sk.name}:{W}:{H}"
        if key not in self.images:
            im = self._frame_image(W, H)
            if im is None:
                return None
            self.images[key] = ImageTk.PhotoImage(im)
        return self.images[key]

    # ---------- 行底纹 / 分页栏（来自皮肤 Bar.bmp、catrow 带） ----------
    def _bar_sprite(self):
        """Bar.bmp 解密后的行底纹：上 21 行普通行，下 19 行选中行。"""
        cache = self.__dict__.setdefault("_pil_cache", {})
        if "__bar" in cache:
            return cache["__bar"]
        im = None
        sk = self._skin()
        if sk is not None:
            got = sk.image("bar.bmp")
            if got is not None:
                im = got.convert("RGB")
        if im is None:
            p = ASSETS / "skin" / "bar.png"
            if p.exists():
                try:
                    im = Image.open(p).convert("RGB")
                except Exception:
                    im = None
        cache["__bar"] = im
        return im

    def _bar_row_photo(self, w: int, rows: int = 20):
        """栏目行底纹。

        优先用 ``assets/skin/catbar.png``：12×20 的九宫格贴图，左 5px、右 5px
        原样，中间 2px 横向拉伸。这样栏目条外观不依赖皮肤的 Bar.bmp，任何宽度
        拉伸都不会把细节拉糊，改栏目名也不用重画图。
        没有这张图时退回老路子（Bar.bmp 第 1–20 行，左右各 1px 固定）。

        ``rows`` 用来在列表底部裁掉被窗口截断的部分（原版同样会截断）。
        """
        key = f"__barrow:{w}:{rows}"
        if key in self.images:
            return self.images[key]
        if w < 4:
            return None
        out = None
        sprite_path = ASSETS / "skin" / "catbar.png"
        if sprite_path.exists():
            try:
                spr = Image.open(sprite_path).convert("RGB")
            except Exception:
                spr = None
            if spr is not None and spr.width >= 12 and spr.height >= 20:
                cap = 5
                mid = spr.width - 2 * cap
                h = min(rows, spr.height)
                out = Image.new("RGB", (w, h))
                out.paste(spr.crop((0, 0, cap, h)), (0, 0))
                if w - 2 * cap > 0 and mid > 0:
                    out.paste(spr.crop((cap, 0, cap + mid, h)).resize(
                        (w - 2 * cap, h), Image.Resampling.NEAREST), (cap, 0))
                out.paste(spr.crop((spr.width - cap, 0, spr.width, h)), (w - cap, 0))
        if out is None:
            src = self._bar_sprite()
            if src is None or src.height < 21:
                return None
            src = src.crop((0, 1, src.width, 21))      # 20 行普通行
            if rows < src.height:
                src = src.crop((0, 0, src.width, max(1, rows)))
            out = Image.new("RGB", (w, src.height))
            out.paste(src.crop((0, 0, 1, src.height)), (0, 0))
            out.paste(src.crop((1, 0, src.width - 1, src.height)).resize(
                (w - 2, src.height), Image.Resampling.NEAREST), (1, 0))
            out.paste(src.crop((src.width - 1, 0, src.width, src.height)), (w - 1, 0))
        self.images[key] = ImageTk.PhotoImage(out)
        return self.images[key]

    def _tabbar_image(self, W: int):
        """分页栏底图（24 行）：有皮肤用皮肤外框那一段，否则用截图资源。"""
        fr = self._frame_image(W, self.cur_h)
        if fr is not None:
            return fr.crop((0, TAB_Y, W, TAB_Y + TAB_H)).convert("RGB")
        p = CHROME / "catrow.png"
        if not p.exists():
            return None
        try:
            im = Image.open(p).convert("RGB")
        except Exception:
            return None
        if im.width != W:
            im = im.resize((W, im.height), Image.Resampling.BILINEAR)
        return im

    def _tabbar_photo(self, W: int):
        """分页栏：选中页是同一套渐变底色整体提亮约 30，不是纯白块。"""
        cur = int(self.cfg.get("current") or 0)
        key = f"__tabbar:{W}:{cur}"
        if key in self.images:
            return self.images[key]
        base = self._tabbar_image(W)
        if base is None:
            return None
        out = base.copy()
        px = out.load()
        if cur < 0 or cur >= len(TAB_X):
            self.images[key] = ImageTk.PhotoImage(out)
            return self.images[key]
        # 底图把第 1 格烘成了选中态：只在 cur != 0 时还原这一格，
        # 其余格子本来就是未选中底色，不需要重画，避免误伤图标。
        tol = 8
        x0 = TAB_X[cur]

        def row_bg(xa: int, xb: int, y: int):
            from collections import Counter
            colors = Counter(px[x, y] for x in range(xa, min(xb, W)))
            return colors.most_common(1)[0][0] if colors else (0, 0, 0)

        for y in range(out.height):
            ref = 1 if cur != 1 else 2
            nor = row_bg(TAB_X[ref], TAB_X[ref] + TAB_W, y)
            sel = tuple(min(255, c + 30) for c in nor)
            bg0 = row_bg(TAB_X[0], TAB_X[0] + TAB_W, y)
            for x in range(TAB_X[0], TAB_X[0] + TAB_W):
                p = px[x, y]
                if max(abs(p[k] - bg0[k]) for k in range(3)) <= tol:
                    px[x, y] = nor
            bgc = row_bg(x0, x0 + TAB_W, y)
            for x in range(x0, x0 + TAB_W):
                p = px[x, y]
                if max(abs(p[k] - bgc[k]) for k in range(3)) <= tol:
                    px[x, y] = sel
        self.images[key] = ImageTk.PhotoImage(out)
        return self.images[key]

    def _overlay_photo(self, W: int, H: int | None = None):
        """图标层：原版程序绘制的图标/文字，背景透明，叠在皮肤外框上。

        顶部（标题、齿轮、分页栏）固定在窗口上方，底部工具条固定在窗口底边；
        中间没有内容，所以改高度时只移动底部那一段，宽度变化时左右两段不拉伸。
        """
        H = self.cur_h if H is None else H
        key = f"__overlay:{W}:{H}"
        if key in self.images:
            return self.images[key]
        p = ASSETS / "skin" / "overlay.png"
        if not p.exists():
            return None
        try:
            im = Image.open(p).convert("RGBA")
        except Exception:
            return None
        TOP_KEEP, BOT_KEEP = 100, 0
        # 底部工具条不再从 overlay 里取：bottom_bar/menu_bar 两张素材已经按原版
        # 量好（64px：类别条 + 7px 空隙 + 菜单条），图标也烘在里面。
        # 以前这里取 overlay 的底部 60 行，和皮肤 54px 的下带错开 3px，
        # 接缝处就会出现一条重影的横线。
        # 这张 overlay 是在“第 1 格选中”时截下来的，第 1 格整块烘了浅色选中底，
        # 会把下面按当前页重画的分页栏整块盖住，表现为点了别的页第 1 格还亮。
        # 这里把分页行的浅灰底清成透明，只留下彩色/深色的图标像素。
        for y in range(TAB_Y, min(im.height, TAB_Y + TAB_H)):
            for x in range(0, min(im.width, TAB_X[0] + TAB_W + 2)):
                r, g, b, a = im.getpixel((x, y))
                if a and max(r, g, b) - min(r, g, b) <= 10 and max(r, g, b) >= 170:
                    im.putpixel((x, y), (0, 0, 0, 0))
        out = Image.new("RGBA", (W, H), (0, 0, 0, 0))

        def put(slice_img, dy):
            if W == slice_img.width:
                out.alpha_composite(slice_img, (0, dy))
                return
            left = slice_img.crop((0, 0, min(OVERLAY_LEFT, slice_img.width), slice_img.height))
            right = slice_img.crop((max(0, slice_img.width - OVERLAY_RIGHT), 0,
                                    slice_img.width, slice_img.height))
            out.alpha_composite(left, (0, dy))
            if W - OVERLAY_RIGHT >= OVERLAY_LEFT:
                out.alpha_composite(right, (W - OVERLAY_RIGHT, dy))

        put(im.crop((0, 0, im.width, min(TOP_KEEP, im.height))), 0)
        bh = min(BOT_KEEP, im.height)
        if bh > 0:
            put(im.crop((0, im.height - bh, im.width, im.height)), H - bh)
        # 图标层四周同样是白底，四个圆角处会露出白点。
        # 用连通白填充清（按圆弧硬裁会漏掉圆弧外的那圈 247 白边）。
        out = self._round_corners(out, 5, ("top", "bottom"))
        self.images[key] = ImageTk.PhotoImage(out)
        return self.images[key]

    def _clock_photo(self, text: str):
        """时钟文字位图：宋体 12px、GDI 渲染，墨迹左上角对齐原版 (51, 28)。"""
        if not text:
            return None
        key = f"__clock:{text}"
        if key in self.images:
            return self.images[key]
        out = None
        # 首选 GDI：和 VB6 标签走同一条文字管线，实测与原版仅差 2 像素
        try:
            out = gdi_text.render_rgba(text, "宋体", CLOCK_FONT_PX)
        except Exception:
            out = None
        if out is None:
            out = self._clock_mask_pil(text)
        if out is None:
            return None
        self.images[key] = ImageTk.PhotoImage(out)
        return self.images[key]

    @staticmethod
    def _clock_mask_pil(text: str):
        """GDI 不可用时的退路：PIL + 宋体 12px，阈值化成 1-bit。"""
        font_path = None
        for cand in ("C:/Windows/Fonts/simsun.ttc", "C:/Windows/Fonts/simsun.ttf",
                     "C:/Windows/Fonts/simhei.ttf"):
            if Path(cand).exists():
                font_path = cand
                break
        if font_path is None:
            return None
        try:
            font = ImageFont.truetype(font_path, CLOCK_FONT_PX)
            probe = Image.new("L", (4, 4), 0)
            box = ImageDraw.Draw(probe).textbbox((0, 0), text, font=font)
            w = box[2] - box[0] + 4
            h = box[3] - box[1] + 4
            mask = Image.new("L", (max(w, 1), max(h, 1)), 0)
            ImageDraw.Draw(mask).text((2, 2), text, font=font, fill=255)
            # 阈值化：宋体小字号在 GDI 下用的是内嵌位图字形，没有灰边
            mask = mask.point(lambda v: 255 if v >= 128 else 0)
            bb = mask.getbbox()
            if bb:
                mask = mask.crop(bb)
            out = Image.new("RGBA", mask.size, (255, 255, 255, 0))
            out.putalpha(mask)
            return out
        except Exception:
            return None

    def _search_icon(self):
        """展开栏目左侧的放大镜（程序自绘图标，不随皮肤变）。"""
        key = "__search"
        if key in self.images:
            return self.images[key]
        p = ASSETS / "skin" / "search.png"
        if not p.exists():
            return None
        try:
            im = Image.open(p).convert("RGBA")
        except Exception:
            return None
        self.images[key] = ImageTk.PhotoImage(im)
        return self.images[key]

    def _text_photo(self, text: str, color: int = 0, underline: bool = False,
                    face: str = "宋体", size: int = 12):
        """列表文字贴图（GDI 宋体 12px）。返回 (PhotoImage, 宽, 高) 或 (None, 0, 0)。

        宽高取自 GetTextExtentPoint32W 的步进宽度，用于居中对齐；
        贴图左上角就是 TextOut 原点，直接贴到目标坐标即可。
        """
        if not text:
            return (None, 0, 0)
        rgb = colorref_to_hex(color) if isinstance(color, int) else color
        if rgb.startswith("#") and len(rgb) == 7:
            rgb = (int(rgb[1:3], 16), int(rgb[3:5], 16), int(rgb[5:7], 16))
        key = f"__txt:{face}:{size}:{rgb}:{int(underline)}:{text}"
        metrics = getattr(self, "_txt_metrics", None)
        if metrics is None:
            metrics = self._txt_metrics = {}
        if key in self.images and key in metrics:
            return (self.images[key], metrics[key][0], metrics[key][1])
        try:
            tw, th = gdi_text.measure(text, face, size, 400, underline)
            img = gdi_text.render_block(text, face, size, 400, rgb, underline)
        except Exception:
            img, tw, th = None, 0, 0
        if img is None:
            return (None, 0, 0)
        self.images[key] = ImageTk.PhotoImage(img)
        metrics[key] = (tw, th)
        return (self.images[key], tw, th)

    def _fit_label(self, label: str, maxpx: int) -> str:
        """按像素宽度截断标签，超宽时尾部补「..」（原版行为）。

        结果按 (标签, 最大像素宽) 记忆化：每次重绘都要给可见行算一遍，
        而名字基本不变，重算纯属浪费。超宽时用二分找截断点——宽度随截断
        长度单调不减，线性从尾往前逐个量在长名字上是 O(n) 次 GDI 调用。
        """
        if not label:
            return label
        key = (label, maxpx)
        cache = self._fit_cache
        hit = cache.get(key)
        if hit is not None:
            return hit
        try:
            w, _h = gdi_text.measure(label, "宋体", 12, 400, False)
        except Exception:
            w = len(label) * 12
        if w <= maxpx:
            out = label
        else:
            lo, hi, best = 1, len(label) - 1, 0
            while lo <= hi:
                mid = (lo + hi) // 2
                cand = label[:mid] + ".."
                try:
                    cw, _ = gdi_text.measure(cand, "宋体", 12, 400, False)
                except Exception:
                    cw = len(cand) * 12
                if cw <= maxpx:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            out = (label[:best] + "..") if best > 0 else ".."
        if len(cache) >= 2048:      # 简单封顶，避免条目频繁改名时无限增长
            cache.clear()
        cache[key] = out
        return out

    def _draw_lock_icon(self, c, x: int, cy: int, open_lock: bool = False) -> None:
        """在列表行尾画一把 10×11 的小锁。

        open_lock=True 画成灰色的开锁（已加密、本次已验过口令），
        和实心黄锁（当前锁着）区分开。
        """
        bar = "#6f6f6f" if open_lock else "#8a6d00"
        body = "#cfcfcf" if open_lock else "#f2c94c"
        hook = x + 4 if open_lock else x + 2
        c.create_arc(hook, cy - 6, hook + 6, cy, start=0, extent=180,
                     style="arc", outline=bar, width=1)
        c.create_rectangle(x, cy - 1, x + 10, cy + 5, fill=body, outline=bar)
        c.create_line(x + 5, cy + 1, x + 5, cy + 3, fill=bar)

    def _draw_text(self, c, text: str, x: int, y: int, color: int = 0,
                   underline: bool = False, anchor: str = "nw", size: int = 12):
        """用 GDI 贴图画一行文字；GDI 不可用时退回 Tk 的 create_text。"""
        img, tw, _th = self._text_photo(text, color, underline, size=size)
        if img is None:
            fill = colorref_to_hex(color) if isinstance(color, int) else color
            c.create_text(x, y, text=text, anchor=anchor, fill=fill,
                          font=("SimSun", 9, "underline" if underline else "normal"))
            return
        if anchor == "n":            # 水平居中
            x -= tw // 2
        elif anchor == "e":
            x -= tw
        c.create_image(x, y, anchor="nw", image=img)

    # ---------- 搜索条 ----------
    def _search_rect(self) -> tuple[int, int, int, int]:
        x0, y0, _x1, y1 = SEARCH_BOX
        # 右边留 34px 给原版工具栏右侧的「最近使用」按钮，否则会被搜索条盖住
        return (x0, y0, max(x0 + 60, self.cur_w - 34), y1)

    def _ensure_search_entry(self) -> tk.Entry:
        if self.search_entry is not None:
            return self.search_entry
        e = tk.Entry(self, bd=0, relief="flat", bg="#ffffff", fg="#000000",
                     insertbackground="#000000", highlightthickness=0,
                     font=("宋体", 9), exportselection=False)
        e.bind("<KeyRelease>", self._on_search_key)
        e.bind("<Return>", self._on_search_return)
        e.bind("<Escape>", lambda _e: (self._clear_search(), "break")[1])
        e.bind("<Down>", lambda _e: self._search_move(1))
        e.bind("<Up>", lambda _e: self._search_move(-1))
        e.bind("<FocusOut>", self._on_search_blur)
        self.search_entry = e
        return e

    def _on_search_blur(self, _event=None):
        self.search_focused = False
        self._place_search_entry()
        # 有搜索词时 Entry 仍在原位，画面没变；只有占位文字要露出来时才重画
        if not (self.search_query or "").strip():
            self._render()

    def _place_search_entry(self) -> None:
        e = self._ensure_search_entry()
        x0, y0, x1, y1 = self._search_rect()
        # 没聚焦且没内容时不摆 Entry，让画布上的「搜索文件…」占位文字露出来
        if getattr(self, "_mini", False) or (not self.search_focused and not self.search_query):
            e.place_forget()
            return
        # 左边留 20px 放放大镜
        e.place(x=x0 + 20, y=y0 + 2, width=max(10, x1 - x0 - 24), height=y1 - y0 - 5)

    def _focus_search(self) -> None:
        e = self._ensure_search_entry()
        self.search_focused = True
        # overrideredirect 窗口点一下不一定会被激活，先自己抢一次前台，
        # 否则 focus_force 拿不到真正的键盘焦点。
        try:
            hwnd = int(self.winfo_id())
            ctypes.windll.user32.SetForegroundWindow(hwnd)
            ctypes.windll.user32.BringWindowToTop(hwnd)
        except Exception as exc:
            _swallow('vstart_clone._focus_search', exc)
        self._place_search_entry()
        try:
            e.lift()
            e.focus_force()
            e.icursor("end")
        except Exception as exc:
            _swallow('vstart_clone._focus_search', exc)

    def _clear_search(self) -> None:
        try:
            self._cancel_search_timer()
        except Exception as exc:                 # noqa: BLE001
            _swallow('vstart_clone._clear_search', exc)
        self.search_query = ""
        self.search_results = []
        self.search_sel = -1
        self.search_scroll = 0
        self.search_focused = False
        if self.search_entry is not None:
            try:
                self.search_entry.delete(0, "end")
            except Exception as exc:
                _swallow('vstart_clone._clear_search', exc)
            try:
                self.search_entry.place_forget()
            except Exception as exc:
                _swallow('vstart_clone._clear_search', exc)
        self._cancel_search_poll()
        self._render()

    def _build_search_items(self, q: str) -> list[dict]:
        """先匹配启动器里已有的快捷项（支持拼音首字母），再补文件搜索结果。

        快捷项扫描**所有分页**（以前只扫当前页，在「我的程序」页搜不到
        「网址」页里的书签）；当前页的命中排前面，跨页命中在副标题里
        标出所在分页，回车/单击会自动切到那一页再启动。
        """
        q = (q or "").strip().lower()
        if not q:
            return []
        items: list[dict] = []
        try:
            cur_page = self.cfg.get("current", 0)
            for pi, page in enumerate(self.cfg.get("pages") or []):
                page_name = str(page.get("name") or "")
                for ci, cat in enumerate(page.get("cats") or []):
                    for ei, e in enumerate(cat.get("entries", [])):
                        name = str(e.get("name") or "")
                        if not name:
                            continue
                        low = name.lower()
                        if q in low:
                            # 名字本身命中时不必算拼音，省掉全表 pinyin 转换
                            full = initials = ""
                        else:
                            full, initials = pinyin_keys(name)
                            if q not in full and q not in initials:
                                continue
                        if low.startswith(q):
                            score = 0
                        elif initials.startswith(q):
                            score = 1
                        elif q in low:
                            score = 2
                        else:
                            score = 3
                        if pi != cur_page:
                            score += 1          # 同分时当前页优先
                            sub = f"{cat.get('name', '')} · {page_name or '其他分页'} · 快捷方式"
                        else:
                            sub = f"{cat.get('name', '')} · 快捷方式"
                        items.append({"kind": "entry", "name": name,
                                      "path": str(e.get("path") or ""),
                                      "sub": sub, "ref": (pi, ci, ei), "score": score})
        except Exception as exc:
            _swallow('vstart_clone._build_search_items', exc)
        items.sort(key=lambda x: x["score"])
        items = items[:30]
        try:
            for p in self.search_index.search(q, 60):
                items.append({"kind": "file", "name": os.path.basename(p), "path": p,
                              "sub": self._elide_path(p), "ref": None, "score": 9})
        except Exception as exc:
            _swallow('vstart_clone._build_search_items', exc)
        return items

    def _on_search_key(self, _event=None) -> None:
        e = self.search_entry
        if e is None:
            return
        q = e.get()
        if q == self.search_query:
            return
        self.search_query = q
        self.search_sel = -1
        self.search_scroll = 0
        # 打字时不要每敲一个键就扫 11 万条再整窗重画（一次约 15+70ms）：
        # 停手 120ms 才真正搜，中间只把输入框摆好，键入立刻有反馈。
        self._cancel_search_timer()
        if not q.strip():
            self.search_results = []
            self._cancel_search_poll()
            self._render()
            self._place_search_entry()
            return
        self._search_timer = self.after(120, self._do_search_now)
        self._place_search_entry()

    def _cancel_search_timer(self) -> None:
        tid = getattr(self, "_search_timer", None)
        if tid:
            try:
                self.after_cancel(tid)
            except Exception as exc:             # noqa: BLE001
                _swallow('vstart_clone._cancel_search_timer', exc)
        self._search_timer = None

    def _do_search_now(self) -> None:
        """真正执行一次搜索（防抖到期 / 回车前强制刷新）。"""
        self._search_timer = None
        q = self.search_query
        if not q.strip():
            return
        self._ensure_index()          # 第一次搜索才把文件索引读进内存
        self.search_results = self._build_search_items(q)
        self._render()
        self._place_search_entry()
        # 索引还在后台建/加载的时候，定时把新扫到的文件补进结果里
        if (self.search_index.building
                or getattr(self.search_index, "pinyin_building", False)
                or getattr(self, "_idx_loading", False)):
            self._schedule_search_poll(600)

    def _schedule_search_poll(self, delay: int) -> None:
        """同一时刻只保留一条轮询链：以前每次搜索都挂一条，会越叠越多。"""
        if getattr(self, "_search_poll_id", None):
            return
        try:
            self._search_poll_id = self.after(delay, self._search_poll)
        except Exception as exc:                 # noqa: BLE001
            self._search_poll_id = None
            _swallow('vstart_clone._schedule_search_poll', exc)

    def _cancel_search_poll(self) -> None:
        pid = getattr(self, "_search_poll_id", None)
        if pid:
            try:
                self.after_cancel(pid)
            except Exception as exc:             # noqa: BLE001
                _swallow('vstart_clone._cancel_search_poll', exc)
        self._search_poll_id = None

    def _search_poll(self) -> None:
        """索引边建边搜：建库/加载期间每隔一会儿重新查一次。

        最后一轮也要重算一次再停：拼音表 / 文件索引刚好在两次轮询之间建完时，
        如果先判断「不再 building」就直接 return，用户会看到结果永远少一块。
        """
        self._search_poll_id = None
        if not self.search_query.strip():
            return
        still = (self.search_index.building
                 or getattr(self.search_index, "pinyin_building", False)
                 or getattr(self, "_idx_loading", False))
        self.search_results = self._build_search_items(self.search_query)
        self._render()
        self._place_search_entry()
        if still:
            self._schedule_search_poll(1200)

    def _search_move(self, delta: int):
        if not self.search_results:
            return "break"
        self.search_sel = max(0, min(len(self.search_results) - 1,
                                     self.search_sel + delta))
        self._render()
        self._place_search_entry()
        return "break"

    def _on_search_return(self, _event=None):
        # 防抖还没到点就回车：先把这次搜索立刻补上，否则会启动旧结果
        if getattr(self, "_search_timer", None):
            self._cancel_search_timer()
            self._do_search_now()
        if self.search_results:
            i = self.search_sel if self.search_sel >= 0 else 0
            self._launch_search(self.search_results[i])
        return "break"

    def _launch_search(self, item) -> None:
        if isinstance(item, dict) and item.get("kind") == "entry":
            ref = item.get("ref")
            if ref:
                self._clear_search()
                if len(ref) == 3:
                    pi, ci, ei = ref
                    if pi != self.cfg.get("current"):
                        # 命中在别的分页：切过去、展开条目所在栏目，再启动
                        self._switch_page(pi)
                        self.cfg["expanded"] = ci
                        self.selected = (ci, ei)
                        self._render()
                    self._do_launch((ci, ei))
                else:
                    self._do_launch(tuple(ref))
            return
        path = item.get("path") if isinstance(item, dict) else item
        if not path:
            return
        if not security.require_folder_pwd(self, str(path)):
            return
        err = launch_entry({"path": path, "name": os.path.basename(path)}, self.cfg["options"])
        if err:
            messagebox.showerror("搜索", f"打不开：\n{path}\n\n{err}", parent=self)
            return
        self._clear_search()

    @staticmethod
    def _elide_path(path: str, keep: int = 30) -> str:
        parent = path.rsplit("\\", 1)[0] if "\\" in path else path
        if len(parent) <= keep:
            return parent
        return "…" + parent[-(keep - 1):]

    # ---------- 搜索条右键菜单（Everything 那套常用操作） ----------
    def _search_menu(self, x_root: int, y_root: int, item=None) -> None:
        m = tk.Menu(self, tearoff=0)
        if item:
            if isinstance(item, dict) and item.get("kind") == "entry":
                m.add_command(**_mn("打开(&O)"), command=lambda i=item: self._launch_search(i))
                ref = item.get("ref")
                if ref:
                    m.add_command(**_mn("编辑(&E)"), command=lambda r=ref: self._edit_entry(r))
                m.add_separator()
            else:
                path = item.get("path") if isinstance(item, dict) else item
                m.add_command(**_mn("打开(&O)"), command=lambda p=path: self._launch_search(p))
                m.add_command(**_mn("打开所在文件夹(&F)"),
                              command=lambda p=path: self._open_in_explorer(p))
                m.add_command(**_mn("复制完整路径(&C)"),
                              command=lambda p=path: self._copy_text(p))
                m.add_separator()
        n = len(self.search_index.paths)
        if self._idx_loading:
            state = "正在读索引…"
        elif self.search_index.building:
            state = "正在建立索引…"
        elif not self._idx_ready:
            state = "索引：未加载（第一次搜索时读入）"
        else:
            state = f"索引：{n:,} 个文件"
        m.add_command(label=state, state="disabled")
        m.add_command(**_mn("重建搜索索引(&R)"), command=self._rebuild_index)
        if self.search_query:
            m.add_separator()
            m.add_command(**_mn("清空(&X)"), command=self._clear_search)
        try:
            m.tk_popup(x_root, y_root)
        finally:
            m.grab_release()

    def _open_in_explorer(self, path: str) -> None:
        try:
            subprocess.Popen(["explorer", "/select,", os.path.normpath(path)])
        except Exception as exc:
            messagebox.showerror("搜索", f"打不开所在文件夹：\n{exc}", parent=self)

    def _rebuild_index(self) -> None:
        # 用户主动点「重建」：索引可能是懒加载状态，先把旧缓存读进来，
        # 否则重建完成后 old 条目全空，而且重建期间没东西可搜。
        if not self._idx_ready and not self._idx_loading:
            self._idx_loading = True
            try:
                self.search_index.load()
            except Exception as exc:
                _swallow('vstart_clone._rebuild_index.load', exc)
            self._idx_loading = False
            self._idx_ready = True
        self.search_index.rebuild()
        if self.search_query.strip():
            self.search_results = []
        self._render()
        self._place_search_entry()

    def _render_search_box(self, c) -> None:
        x0, y0, x1, y1 = self._search_rect()
        c.create_rectangle(x0, y0, x1, y1, fill="#ffffff", outline=T.BORDER_CONTROL)
        c.create_line(x0 + 1, y1 - 1, x1 - 1, y1 - 1, fill="#d9d9d9")
        ico = None if self.cfg["options"].get("hide_search_btn") else self._search_icon()
        if ico is not None:
            c.create_image(x0 + 2, y0 + 2, anchor="nw", image=ico)
        if not self.search_query and not self.search_focused:
            self._draw_text(c, "搜索文件…", x0 + (21 if ico is not None else 6), y0 + 3, T.TEXT_TERTIARY_I)
        self.hit.append((x0, y0, x1, y1, "searchbox", None))

    # ---------- IE 搜索行 ----------
    def _ie_rect(self) -> tuple[int, int, int, int]:
        x0, y0, _x1, y1 = IE_BOX
        return (x0, y0, max(x0 + 80, self.cur_w - 34), y1)

    def _ie_engines(self) -> list[list[str]]:
        engs = self.cfg["options"].get("ie_engines")
        if not isinstance(engs, list) or not engs:
            engs = [[n, u] for n, u in IE_ENGINES_DEFAULT]
            self.cfg["options"]["ie_engines"] = engs
            self.cfg["options"]["ie_engines_ver"] = IE_ENGINES_VER
            return engs
        # 老配置补新引擎（视频站 / AI 搜索）：按版本号只补一次，
        # 用户自己删掉的引擎不会因为重启又冒出来
        try:
            ver = int(self.cfg["options"].get("ie_engines_ver") or 0)
        except (TypeError, ValueError):
            ver = 0
        if ver < IE_ENGINES_VER:
            have = {str(e[0]) for e in engs if len(e) >= 2}
            # 先剔掉这一版废弃的引擎（百度AI / 夸克AI），否则老配置里会一直留着
            before = len(engs)
            engs = [e for e in engs
                    if not (len(e) >= 2 and str(e[0]) in IE_ENGINES_DROPPED
                            and str(e[1]) not in {u for _n, u in IE_ENGINES_DEFAULT})]
            added = len(engs) != before
            for n, u in IE_ENGINES_DEFAULT:
                if n not in have:
                    engs.append([n, u])
                    added = True
            # v4：豆包/DeepSeek/Kimi/通义 网页版根本不读 ?q=，老配置里的旧 URL
            # 会让人以为带进了词其实没有，这里统一改成官方首页
            base_url = {n: u for n, u in IE_ENGINES_DEFAULT}
            for e in engs:
                if len(e) >= 2 and str(e[0]) in base_url:
                    want = base_url[str(e[0])]
                    if "%s" not in want and str(e[1]) != want:
                        e[1] = want
                        added = True
            self.cfg["options"]["ie_engines"] = engs
            self.cfg["options"]["ie_engines_ver"] = IE_ENGINES_VER
            if added:
                try:
                    save_cfg(self.cfg)
                except Exception as exc:                 # noqa: BLE001
                    _swallow('vstart_clone._ie_engines', exc)
        return engs

    def _ie_groups(self) -> list[list]:
        """可编辑的引擎分组：``[[组名, [引擎名…]], …]``。

        第一次用默认分组初始化；之后完全听配置的。
        每次读都做一遍规整：删掉的引擎从分组里摘掉、同名只留一处、
        哪个引擎都不在的塞进「其他」，避免菜单里凭空少东西。
        """
        names = [str(e[0]) for e in self._ie_engines() if len(e) >= 2]
        raw = self.cfg["options"].get(IE_GROUPS_CFG_KEY)
        if not isinstance(raw, list) or not raw:
            raw = [[g, list(mem)] for g, mem in IE_ENGINE_GROUPS]
            self.cfg["options"][IE_GROUPS_CFG_KEY] = raw
        seen: set[str] = set()
        out: list[list] = []
        for item in raw:
            try:
                gname = str(item[0]).strip() or "其他"
                mem = [str(x) for x in item[1]]
            except (TypeError, IndexError):
                continue
            keep = []
            for n in mem:
                if n in names and n not in seen:
                    seen.add(n)
                    keep.append(n)
            out.append([gname, keep])
        rest = [n for n in names if n not in seen]
        if rest:
            for item in out:
                if item[0] in ("其他", "自定义"):
                    item[1].extend(rest)
                    break
            else:
                out.append(["其他", rest])
        if out != raw:
            self.cfg["options"][IE_GROUPS_CFG_KEY] = out
        return out

    def _ie_engine(self) -> tuple[str, str]:
        name = str(self.cfg["options"].get("ie_engine") or "")
        engs = self._ie_engines()
        for e in engs:
            if len(e) >= 2 and e[0] == name:
                return str(e[0]), str(e[1])
        e = engs[0]
        return str(e[0]), str(e[1])

    def _ensure_ie_entry(self) -> tk.Entry:
        if self.ie_entry is not None:
            return self.ie_entry
        e = tk.Entry(self, bd=0, relief="flat", bg="#ffffff", fg="#000000",
                     insertbackground="#000000", highlightthickness=0,
                     font=("宋体", 9), exportselection=False)
        e.bind("<KeyRelease>", self._on_ie_key)
        e.bind("<Return>", self._on_ie_return)
        e.bind("<Escape>", lambda _e: (self._clear_ie(), "break")[1])
        e.bind("<FocusOut>", self._on_ie_blur)
        self.ie_entry = e
        return e

    def _place_ie_entry(self) -> None:
        e = self._ensure_ie_entry()
        x0, y0, x1, y1 = self._ie_rect()
        if getattr(self, "_mini", False) or (not self.ie_focused and not self.ie_query):
            e.place_forget()
            return
        e.place(x=x0 + IE_BTN_W + 4, y=y0 + 2,
                width=max(10, x1 - x0 - IE_BTN_W - 6), height=y1 - y0 - 5)

    def _focus_ie(self) -> None:
        e = self._ensure_ie_entry()
        self.ie_focused = True
        try:
            hwnd = int(self.winfo_id())
            u = ctypes.windll.user32
            # 只有真不是前台时才去抢：SetForegroundWindow + BringWindowToTop
            # 打在「无边框 + 置顶 + 透明色」窗口上，会让 DWM 重新合成整窗，
            # 点一下 IE 框就顿一下，多半是这一步白做的。
            if u.GetForegroundWindow() != hwnd:
                u.SetForegroundWindow(hwnd)
                u.BringWindowToTop(hwnd)
        except Exception as exc:
            _swallow('vstart_clone._focus_ie', exc)
        self._place_ie_entry()
        try:
            e.lift()
            # 同一窗口内换焦点 focus_set 就够；只有它没拿到焦点时才动 focus_force
            e.focus_set()
            if self.focus_get() is not e:
                e.focus_force()
            e.icursor("end")
        except Exception as exc:
            _swallow('vstart_clone._focus_ie', exc)

    def _on_ie_blur(self, _event=None):
        self.ie_focused = False
        self._place_ie_entry()
        # 框里有字时 Entry 照样摆着，画面没变化，不用整窗重画
        if not (self.ie_query or "").strip():
            self._render()

    def _on_ie_key(self, _event=None) -> None:
        e = self.ie_entry
        if e is None:
            return
        new = e.get()
        if new == self.ie_query:
            return
        had = bool(self.ie_query)
        self.ie_query = new
        # 只有在「刚清空」这一下画面才真的变，其余按键不重画整窗
        if had and not new:
            self._render()
            self._place_ie_entry()

    def _on_ie_return(self, _event=None):
        self._ie_go()
        return "break"

    def _clear_ie(self) -> None:
        self.ie_query = ""
        self.ie_focused = False
        if self.ie_entry is not None:
            try:
                self.ie_entry.delete(0, "end")
            except Exception as exc:
                _swallow('vstart_clone._clear_ie', exc)
            try:
                self.ie_entry.place_forget()
            except Exception as exc:
                _swallow('vstart_clone._clear_ie', exc)
        self._render()

    def _ie_go(self) -> None:
        q = (self.ie_query or "").strip()
        if not q:
            return
        name, tpl = self._ie_engine()
        import urllib.parse as _up
        url = tpl.replace("%s", _up.quote(q))
        need_clip = "%s" not in tpl
        # 只有「网址里带不上词」的站（豆包/DeepSeek/Kimi/通义）才走这条路：
        # 先把词放剪贴板，等页面开好再自动点进输入框粘上去
        if need_clip:
            try:
                self.clipboard_clear()
                self.clipboard_append(q)
            except Exception as exc:
                _swallow('vstart_clone._ie_go', exc)
        # 先收输入框、把界面还回去，再后台去找浏览器、拉起进程。
        # 以前这一步全压在 UI 线程上（psutil 枚举全部进程 + ShellExecute），
        # 按回车要等它跑完画面才动，看着就是"卡住"。
        self._clear_ie()
        if need_clip:
            self._toast_hint("关键词已复制 · 打开页面后按 Ctrl+V 粘贴")

        def worker():
            before = self.cfg["options"].get("browser_path")
            try:
                err = open_url(url, self.cfg["options"])
            except Exception as exc:            # noqa: BLE001
                err = str(exc)

            def done(_err=err, _before=before):
                if self.cfg["options"].get("browser_path") != _before:
                    # open_url 发现自定义路径是个不转发 URL 的壳，已经换成真身
                    try:
                        save_cfg(self.cfg)
                    except Exception as exc:    # noqa: BLE001
                        _swallow('vstart_clone._ie_go', exc)
                if _err:
                    messagebox.showerror("打开网址", _err, parent=self)

            try:
                self.after(0, done)
            except Exception as exc:            # noqa: BLE001
                _swallow('vstart_clone._ie_go', exc)

        try:
            threading.Thread(target=worker, daemon=True, name="ie-open").start()
        except Exception as exc:                # noqa: BLE001
            _swallow('vstart_clone._ie_go', exc)

    def _toast_hint(self, text: str, ms: int = 2600) -> None:
        """右下角闪一条小提示，默认 2.6 秒自动消失，不抢焦点。"""
        try:
            w = tk.Toplevel(self)
            w.overrideredirect(True)
            w.attributes("-topmost", True)
            tk.Label(w, text=text, bg="#2B2F36", fg="#FFFFFF", padx=12, pady=6,
                     font=("Microsoft YaHei UI", 9)).pack()
            w.update_idletasks()
            x = self.winfo_rootx()
            y = self.winfo_rooty() + self.winfo_height() + 6
            w.geometry(f"+{x}+{y}")
            w.after(max(600, int(ms)), w.destroy)
        except Exception as exc:
            _swallow('vstart_clone._toast_hint', exc)

    def _find_browser_window(self, key: str):
        """找出标题里带 key 的浏览器窗口（Chrome / Edge / Firefox）。"""
        u = ctypes.windll.user32
        found: list[int] = []

        @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def cb(hwnd, _lp):
            try:
                if not u.IsWindowVisible(hwnd):
                    return True
                n = u.GetWindowTextLengthW(hwnd)
                if not n:
                    return True
                b = ctypes.create_unicode_buffer(n + 1)
                u.GetWindowTextW(hwnd, b, n + 1)
                title = b.value
                c = ctypes.create_unicode_buffer(128)
                u.GetClassNameW(hwnd, c, 128)
                cls = c.value
                if cls not in ("Chrome_WidgetWin_1", "Chrome_WidgetWin_0",
                               "MozillaWindowClass"):
                    return True
                if key and key.lower() not in title.lower():
                    return True
                found.append(int(hwnd))
            except Exception as exc:
                _swallow('vstart_clone.cb', exc)
            return True

        u.EnumWindows(cb, 0)
        return found[0] if found else None

    def _auto_paste_into_browser(self, site_key: str, delay: float = 2.6) -> None:
        """打开 AI 站后自动把剪贴板里的词粘进它的输入框。

        豆包 / DeepSeek / Kimi / 通义 这些网页版都不读 URL 参数，但输入框都
        固定在页面底部正中，所以流程是：等页面加载 → 找到那个浏览器窗口 →
        点一下输入框 → Ctrl+V。用户不用自己按粘贴。
        """
        def worker() -> None:
            try:
                time.sleep(delay)
                u = ctypes.windll.user32
                hwnd = self._find_browser_window(site_key)
                if not hwnd:
                    return
                u.ShowWindow(hwnd, 9)                    # SW_RESTORE
                u.SetForegroundWindow(hwnd)
                time.sleep(0.45)
                r = wintypes.RECT()
                u.GetWindowRect(hwnd, ctypes.byref(r))
                w, h = r.right - r.left, r.bottom - r.top
                if w <= 40 or h <= 40:
                    return
                u.SetCursorPos(int(r.left + w // 2), int(r.top + h * 0.86))
                time.sleep(0.15)
                u.mouse_event(0x0002, 0, 0, 0, 0)        # 左键按下
                u.mouse_event(0x0004, 0, 0, 0, 0)        # 左键抬起
                time.sleep(0.35)
                u.keybd_event(0x11, 0, 0, 0)             # Ctrl
                u.keybd_event(0x56, 0, 0, 0)             # V
                u.keybd_event(0x56, 0, 2, 0)
                u.keybd_event(0x11, 0, 2, 0)
            except Exception as exc:
                _swallow('vstart_clone.worker', exc)

        threading.Thread(target=worker, daemon=True).start()

    def _shell_exec(self, target: str, params: str | None = None) -> bool:
        """ShellExecuteW 打开一个目标，成功返回 True。显式声明原型，避免 64 位截断。"""
        try:
            se = ctypes.windll.shell32.ShellExecuteW
            se.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR,
                           wintypes.LPCWSTR, wintypes.LPCWSTR, ctypes.c_int]
            se.restype = ctypes.c_void_p
            ret = se(None, "open", target, params, None, 1)
            return int(ret or 0) > 32
        except Exception:
            return False

    def _open_url(self, url: str) -> None:
        """打开网址（统一走模块级 open_url，遵守「打开方式」设置）。"""
        # 从浏览器导进来的 javascript: 书签（bookmarklet）没法由系统直接打开，
        # 复制到剪贴板，用户在地址栏粘一下就能跑。
        if str(url).strip().lower().startswith("javascript:"):
            try:
                self.clipboard_clear()
                self.clipboard_append(url)
            except Exception as exc:
                _swallow('vstart_clone._open_url', exc)
            self._toast_hint("书签脚本已复制，粘贴到浏览器地址栏即可执行")
            return
        before_path = self.cfg["options"].get("browser_path")
        err = open_url(url, self.cfg["options"])
        if self.cfg["options"].get("browser_path") != before_path:
            # open_url 发现自定义路径是个不转发 URL 的壳，已经换成真身，存下来
            try:
                save_cfg(self.cfg)
            except Exception as exc:            # noqa: BLE001
                _swallow('vstart_clone._open_url', exc)
        if err:
            messagebox.showerror("打开网址", err, parent=self)

    def _set_ie_engine(self, name: str) -> None:
        self.cfg["options"]["ie_engine"] = name
        save_cfg(self.cfg)
        self._render()

    def _ie_menu(self, x_root: int, y_root: int) -> None:
        m = tk.Menu(self, tearoff=0)
        cur = self._ie_engine()[0]
        var = tk.StringVar(value=cur)
        by_name = {str(e[0]): e for e in self._ie_engines() if len(e) >= 2}
        used = set()

        def add_one(name: str) -> None:
            if name in used or name not in by_name:
                return
            used.add(name)
            m.add_radiobutton(label=name, value=name, variable=var,
                              command=lambda n=name: self._set_ie_engine(n))

        # 分组顺序和组内顺序都由「类别管理」决定
        first_group = True
        for gname, members in self._ie_groups():
            group = [nm for nm in members if nm in by_name]
            if not group:
                continue
            if not first_group:
                m.add_separator()
            first_group = False
            m.add_command(**_mn(gname), state="disabled")
            for nm in group:
                add_one(nm)
        m.add_separator()
        m.add_command(**_mn("搜索引擎管理(&M)…"), command=self._manage_ie_engines)
        m.add_command(**_mn("快速添加(&A)…"), command=self._add_ie_engine)
        m.add_command(**_mn("删除当前引擎(&D)"), command=self._del_ie_engine,
                      state="normal" if len(by_name) > 1 else "disabled")
        try:
            m.tk_popup(x_root, y_root)
        finally:
            m.grab_release()

    # ---------- 引擎增删改 ----------
    def _ie_put_group_member(self, name: str, group: str | None = None) -> None:
        """把引擎 ``name`` 挂到分组里（默认挂到当前组，没有就新建「其他」）。"""
        groups = self._ie_groups()
        if group is None:
            cur = self._ie_engine()[0]
            for item in groups:
                if cur in item[1]:
                    group = item[0]
                    break
            else:
                group = groups[0][0] if groups else "其他"
        # 先把它从别的组里摘掉，保证一个引擎只出现一次
        for item in groups:
            if item[0] != group and name in item[1]:
                item[1] = [n for n in item[1] if n != name]
        for item in groups:
            if item[0] == group:
                if name not in item[1]:
                    item[1].append(name)
                break
        else:
            groups.append([group, [name]])
        self.cfg["options"][IE_GROUPS_CFG_KEY] = groups

    def _ie_forget_group_member(self, name: str) -> None:
        groups = [[g, [n for n in mem if n != name]] for g, mem in self._ie_groups()]
        self.cfg["options"][IE_GROUPS_CFG_KEY] = groups

    def _add_ie_engine(self) -> None:
        d = EngineDialog(self, title="添加搜索引擎")
        if not d.result:
            return
        name, url = d.result
        engs = self._ie_engines()
        for e in engs:
            if len(e) >= 2 and e[0] == name:
                e[1] = url
                break
        else:
            engs.append([name, url])
        self._ie_put_group_member(name)
        self.cfg["options"]["ie_engine"] = name
        save_cfg(self.cfg)
        self._render()

    def _del_ie_engine(self) -> None:
        name = self._ie_engine()[0]
        if not messagebox.askyesno("IE 搜索", f"删除搜索引擎“{name}”？", parent=self):
            return
        engs = [e for e in self._ie_engines() if str(e[0]) != name]
        self.cfg["options"]["ie_engines"] = engs
        self._ie_forget_group_member(name)
        self.cfg["options"]["ie_engine"] = str(engs[0][0]) if engs else "百度"
        save_cfg(self.cfg)
        self._render()

    def _manage_ie_engines(self) -> None:
        dlg = EngineManagerDialog(self, self._ie_engines(), self._ie_groups())
        if not dlg.changed:
            return
        self.cfg["options"]["ie_engines"] = dlg.engines
        self.cfg["options"][IE_GROUPS_CFG_KEY] = dlg.groups
        names = {str(e[0]) for e in dlg.engines if len(e) >= 2}
        if str(self.cfg["options"].get("ie_engine")) not in names and dlg.engines:
            self.cfg["options"]["ie_engine"] = str(dlg.engines[0][0])
        save_cfg(self.cfg)
        self._render()

    def _render_ie_box(self, c) -> None:
        x0, y0, x1, y1 = self._ie_rect()
        bx = x0 + IE_BTN_W
        name = self._ie_engine()[0]
        # 引擎按钮：浅灰底 + 右侧小三角
        c.create_rectangle(x0, y0, bx, y1, fill="#eef1f5", outline="#a8b3c0")
        self._draw_text(c, IE_ENGINE_SHORT.get(name, name)[:4], x0 + 4, y0 + 3, 0x1a1a1a)
        c.create_polygon(bx - 9, y0 + 8, bx - 4, y0 + 8, bx - 6.5, y0 + 12,
                         fill="#4a4a4a", outline="")
        # 输入框
        c.create_rectangle(bx, y0, x1, y1, fill="#ffffff", outline=T.BORDER_CONTROL)
        if not self.ie_query and not self.ie_focused:
            self._draw_text(c, "IE 搜索…", bx + 5, y0 + 3, T.TEXT_TERTIARY_I)
        self.hit.append((x0, y0, bx, y1, "ie_engine", None))
        self.hit.append((bx, y0, x1, y1, "iebox", None))

    def _render_search_results(self, c) -> None:
        x0, y0, x1, _y1 = self._search_rect()
        c.create_rectangle(LIST_LEFT, CONTENT_TOP, W - LIST_LEFT, CONTENT_BOTTOM,
                           fill="#ffffff", outline="")
        y = CONTENT_TOP
        if not self.search_results:
            tip = ("正在读取索引…" if getattr(self, "_idx_loading", False)
                   else ("正在建立索引…" if self.search_index.building
                         else "没有找到匹配的快捷方式或文件"))
            if not self.search_query.strip():
                tip = ""
            if tip:
                self._draw_text(c, tip, 10, y + 8, T.TEXT_TERTIARY_I)
            return
        total = len(self.search_results)
        max_rows = max(1, (CONTENT_BOTTOM - CONTENT_TOP) // SEARCH_ROW_H)
        self.search_scroll = max(0, min(self.search_scroll, max(0, total - max_rows)))
        start = self.search_scroll
        for i in range(start, total):
            if y + SEARCH_ROW_H > CONTENT_BOTTOM:
                break
            item = self.search_results[i]
            sel = (i == self.search_sel)
            if sel:
                c.create_rectangle(LIST_LEFT, y, W - LIST_LEFT, y + SEARCH_ROW_H - 1,
                                   fill=T.ACCENT_SOFT, outline="")
                c.create_rectangle(LIST_LEFT, y, LIST_LEFT + 1, y + SEARCH_ROW_H - 1,
                                   fill=T.ACCENT, outline="")
            if item.get("kind") == "entry":
                ref = item.get("ref")
                ico = None
                try:
                    if len(ref) == 3:
                        _pi, _ci, _ei = ref
                        ent = self.cfg["pages"][_pi]["cats"][_ci]["entries"][_ei]
                    else:
                        ent = self._cur_page()["cats"][ref[0]]["entries"][ref[1]]
                    ico = self._app_icon({"path": ent.get("path"), "icon": ent.get("icon", "")}, 16)
                except Exception:
                    ico = None
            else:
                ico = self._app_icon({"path": item.get("path"), "icon": ""}, 16, strict=True)
            if ico is not None:
                c.create_image(9, y + 4, anchor="nw", image=ico)
            else:
                c.create_rectangle(9, y + 4, 25, y + 20, fill="#e8eef7", outline="#c0c8d8")
            name = item.get("name") or ""
            self._draw_text(c, name[:40], 29, y + 3, 0x000080 if sel else 0)
            self._draw_text(c, item.get("sub") or "", 29, y + 19, T.TEXT_SECONDARY_I, size=11)
            self.hit.append((LIST_LEFT, y, W - LIST_LEFT, y + SEARCH_ROW_H, "sresult", item))
            y += SEARCH_ROW_H
        if self.search_index.building:
            self._draw_text(c, "索引更新中…", 10, CONTENT_BOTTOM - 18, T.TEXT_TERTIARY_I, size=11)

    def _skin_preview(self, name: str, box=(250, 300)):
        """没有 pre.gif 时，用皮肤自身的 BMP 拼一张窗口预览。"""
        if name in ("", "默认"):
            p = ASSETS / "skin" / "preview.png"
            if p.exists():
                try:
                    im = Image.open(p).convert("RGBA")
                    im.thumbnail(box, Image.Resampling.LANCZOS)
                    return ImageTk.PhotoImage(im)
                except Exception:
                    return None
            return None
        sk = None
        for root in self._skin_roots():
            d = root / name
            if d.is_dir():
                try:
                    sk = skin_codec.load_skin(d)
                except Exception:
                    sk = None
                break
        if sk is None or not sk.ok:
            return None
        try:
            im = sk.render_frame(W, self.cur_h, CONTENT_TOP, self.cur_h - BOTTOM_BAND_TOP)
        except Exception:
            return None
        ov = self._overlay_photo(W)
        if ov is not None:
            try:
                oi = Image.open(ASSETS / "skin" / "overlay.png").convert("RGBA")
                im.alpha_composite(oi)
            except Exception as exc:
                _swallow('vstart_clone._skin_preview', exc)
        im.thumbnail(box, Image.Resampling.LANCZOS)
        return ImageTk.PhotoImage(im)

    def _vicon_lib(self):
        """懒加载 VIcon 图标库；读不到（原版独占/文件缺失）返回 None。

        失败不能永久记住：原版常驻时会独占 VIcon.VDB，失败一次后
        整个会话都拿不到图标。这里隔一段时间（默认 30 秒）再重试。
        """
        lib = getattr(self, "_vicon", None)
        if lib is not None and getattr(lib, "ok", False):
            return lib
        now = time.time()
        if getattr(self, "_vicon_tried", 0) and now - self._vicon_tried < 30:
            return lib
        self._vicon_tried = now
        try:
            self._vicon = vicon.get_library(APP_DIR)
        except Exception:
            self._vicon = None
        return self._vicon

    def _vicon_icon(self, name: str, size: int):
        """从 VIcon 图标库取图标，返回 PhotoImage 或 None。"""
        lib = self._vicon_lib()
        if lib is None or not lib.ok:
            return None
        try:
            hit = lib.resolve(name) or name
            key = f"vicon:{hit}:{size}"
            if key not in self.images:
                im = lib.image(name)
                if im is None:
                    return None
                im = im.resize((size, size), Image.Resampling.LANCZOS)
                self.images[key] = ImageTk.PhotoImage(im)
            return self.images[key]
        except Exception:
            return None

    def _app_icon(self, e: dict, size: int = 16, strict: bool = False):
        """取应用图标。``strict=True`` 时按原版规则：解析不到就返回 None（不画）。

        原版 `AllowWIcon=0` 时，路径失效的条目在列表里是空白的——
        不能拿通用快捷方式图标兜底，否则和原版对不上。
        """
        # 结果按 (icon, path, size, strict, 相关开关) 记忆化：鼠标在列表上划一下
        # 就要整屏重绘一次，每次都给每个条目 Path.exists() + 查图标缓存文件
        # （实测 30 次悬停重绘里 681 次 stat），而这些输入基本不变。
        opt = self.cfg["options"]
        ckey = (str(e.get("icon") or ""), str(e.get("path") or ""), size, bool(strict),
                bool(opt.get("no_exe_icon")), bool(opt.get("allow_wicon")),
                bool(opt.get("no_use_vicon")))
        cache = self._icon_cache
        if ckey in cache:
            return cache[ckey]
        got = self._resolve_app_icon(ckey, size, strict)
        if len(cache) >= 4096:
            cache.clear()
        cache[ckey] = got
        return got

    def _resolve_app_icon(self, ckey, size: int, strict: bool):
        icon = ckey[0].strip()
        path = ckey[1].strip()
        sz = (size, size)
        # 原版把「用哪个 exe 的图标」也存进 icon 字段，所以这里必须先看后缀：
        # 直接把 .exe 丢给 PIL 会抛 UnidentifiedImageError，整个界面就起不来了。
        if icon and Path(icon).exists():
            if Path(icon).suffix.lower() in (".ico", ".png", ".bmp", ".jpg", ".jpeg", ".gif"):
                try:
                    got = self._img(Path(icon), sz)
                    if got is not None:
                        return got
                except Exception as exc:
                    _swallow('vstart_clone._app_icon', exc)
        # 原版 VIcon 图标库引用（`!Name` 形式，如 Recent_Icon=!MyWeather）。
        # 未勾选 NoUseVIcon 时先查 VIcon.VDB 图标库，查不到再按名字找插件图标。
        if icon.startswith("!") and not self.cfg["options"].get("no_use_vicon"):
            key = icon[1:].strip()
            got = self._vicon_icon(key, size)
            if got is not None:
                return got
            lk = key.lower()
            for pl in self._plugins():
                cand = {str(pl.key).lower(), str(pl.name or "").lower()}
                if lk and lk in cand:
                    pico = pl.icon or (pl.folder / "Main1.ico" if pl.folder else None)
                    if pico and Path(pico).exists():
                        return self._img(Path(pico), sz)
                    break
        if icon == "#url" or path.startswith(("http://", "https://")):
            p = ICONS / "Small_url.png"
            return self._img(p if p.exists() else ICONS / "Small_ShortCut.png", sz)
        if icon.startswith("#System\\"):
            key = icon.split(chr(92), 1)[1]
            p = ICONS / f"System_{key}.png"
            if p.exists():
                return self._img(p, sz)
            # 复刻版没有对应 PNG 时，回落到原版 Icons\System\*.ico
            original = app_paths.original_dir()
            if original is not None:
                ico = Path(original) / "Icons" / "System" / f"{key}.ico"
                if ico.exists():
                    return self._img(ico, sz)
        # 图标字段可能只写名字（如 Orange、Home、房子、橘子），按内置图标名去找
        if icon and not icon.startswith(("#", "!")) and not Path(icon).exists():
            stem = Path(icon).stem
            stem = {"橘子": "Orange", "橙子": "Orange", "房子": "Home"}.get(stem, stem)
            for cand in (ICONS / f"Small_{stem}.png", ICONS / f"{stem}.png"):
                if cand.exists():
                    return self._img(cand, sz)
            original = app_paths.original_dir()
            if original is not None:
                ico = Path(original) / "Icons" / "Small" / f"{stem}.ico"
                if ico.exists():
                    return self._img(ico, sz)
        # 优先提取目标文件的真实系统图标，保证与软件图标一致。
        if not self.cfg["options"].get("no_exe_icon"):
            real = extract_file_icon(path or icon, size)
            if real and real.exists():
                return self._img(real, sz)
        if strict:
            # 原版 AllowWIcon 未勾选时，取不到图标就是空白
            if not self.cfg["options"].get("allow_wicon"):
                return None
        # 原版 AllowWIcon：允许时用 Windows 自带图标库兜底
        if self.cfg["options"].get("allow_wicon"):
            p = ICONS / "System_Program.png"
            if p.exists():
                return self._img(p, sz)
        if strict:
            return None
        if ":\\" in path and not path.lower().endswith(".exe"):
            p = ICONS / "Small_Folder.png"
            if p.exists():
                return self._img(p, sz)
        p = ICONS / "Small_ShortCut.png"
        return self._img(p if p.exists() else ICONS / "Small_VStart.png", sz)

    def _recent_icon(self, rec: dict):
        """「最近使用」按钮图标：严格按原版，解析不到就不画。

        原版 Recent_Icon 支持三类写法：
          `!Name`  VIcon 图标库引用
          `#Name`  程序内置图标资源（`#System\\x`、`#url` 是其中两个）
          其它     文件路径
        内置资源名（如原版默认的 `#VStart`）在复刻版里没有对应表项，
        直接留空，避免退化成 Windows 通用图标——原版该位置实测是纯黑。
        """
        icon = (rec.get("icon") or "").strip()
        path = (rec.get("path") or "").strip()
        ckey = (icon, path)
        cache = self._recent_cache
        if ckey in cache:
            return cache[ckey]
        got = self._resolve_recent_icon(icon, path)
        if len(cache) >= 64:
            cache.clear()
        cache[ckey] = got
        return got

    def _resolve_recent_icon(self, icon: str, path: str):
        if not icon and not path:
            return None
        if icon.startswith("!"):
            return self._vicon_icon(icon[1:].strip(), 16)
        if icon.startswith("#"):
            tail = icon[1:]
            if tail.lower().startswith("system" + chr(92)):
                p = ICONS / f"System_{tail.split(chr(92), 1)[1]}.png"
                return self._img(p, (16, 16)) if p.exists() else None
            if tail.lower() == "url":
                p = ICONS / "Small_url.png"
                return self._img(p, (16, 16)) if p.exists() else None
            return None                       # 内置资源名：无对应资源，留空
        # 和 _app_icon 一样必须先看后缀：原版 Recent_Icon 直接存的是目标 exe 的路径，
        # 把 .exe 丢给 PIL 会抛 UnidentifiedImageError，主窗口还没画出来就整个崩掉。
        if icon and Path(icon).exists():
            if Path(icon).suffix.lower() in (".ico", ".png", ".bmp", ".jpg", ".jpeg", ".gif"):
                got = self._img(Path(icon), (16, 16))
                if got is not None:
                    return got
        real = extract_file_icon(path or icon, 16)
        if real and real.exists():
            return self._img(real, (16, 16))
        return None

    # ---------- 渲染 ----------
    def _visible_rows(self) -> list[tuple[str, int, int | None]]:
        rows: list[tuple[str, int, int | None]] = []
        for ci, cat in enumerate(self._cur_page()["cats"]):
            # 隐藏/恢复：勾选后该栏目不显示（可通过类别管理对话框取消勾选恢复）
            if cat.get("hide_cat"):
                continue
            rows.append(("cat", ci, None))
            if self.cfg["expanded"] == ci:
                # 启用列表关闭时，不显示栏目下的应用项
                if (self.cfg["options"].get("list_enabled", True)
                        and not (cat.get("encrypted") and not cat.get("_unlocked"))):
                    for ei in range(len(cat.get("entries", []))):
                        rows.append(("entry", ci, ei))
        return rows

    def _sync_metrics(self) -> None:
        """把可变窗口高度同步到绘制用的全局尺寸（列表底边、底栏位置随高度移动）。"""
        global H, CONTENT_BOTTOM, BOTTOM_BAND_TOP
        H = self.cur_h
        # 底部区块高度看外观：默认外观 64px（含 7px 黑缝），有皮肤时 57px（无黑缝）。
        # 列表底边永远比区块上沿再高 3px（原版实测）。
        block = 57 if self._skin() is not None else BAR_BLOCK_H
        BOTTOM_BAND_TOP = max(CONTENT_TOP + 80, self.cur_h - (block - 3))
        CONTENT_BOTTOM = BOTTOM_BAND_TOP - 1

    # ---------- 列表滚动 ----------
    def _expanded_entries(self):
        """返回 (展开的类别下标, 该类别的应用列表)。"""
        ci = self.cfg.get("expanded")
        cats = self._cur_page()["cats"]
        if ci is None or not isinstance(ci, int) or ci < 0 or ci >= len(cats):
            return None, []
        if not self.cfg["options"].get("list_enabled", True):
            return ci, []
        cat = cats[ci]
        if cat.get("encrypted") and not cat.get("_unlocked"):
            return ci, []
        return ci, cat.get("entries", [])

    def _list_area(self, cat_top_h, cat_bot_h):
        """应用列表区：上面压着「已选类别及以上」的类别条，下面压着剩余的类别条。"""
        top = CONTENT_TOP + cat_top_h
        bottom = CONTENT_BOTTOM - cat_bot_h
        if bottom - top < ENTRY_H:
            bottom = top + ENTRY_H
        return top, bottom

    def _scroll_metrics(self):
        """返回 (可视高度, 内容总高, 最大滚动行号)。横排时两列共用一行。"""
        ci, ents = self._expanded_entries()
        row_mode = False
        if ci is not None:
            try:
                cat = self._cur_page()["cats"][ci]
                # 栏目自己没设过就用全局「允许横排」
                row_mode = bool(cat.get("allow_row", self.cfg["options"].get("allow_row")))
            except Exception:
                row_mode = False
        top = getattr(self, "_list_top", CONTENT_TOP)
        bottom = getattr(self, "_list_bottom", CONTENT_BOTTOM)
        view = max(1, bottom - top)
        lines = (len(ents) + 1) // 2 if row_mode else len(ents)
        total = lines * ENTRY_H
        maxs = max(0, (total - view + ENTRY_H - 1) // ENTRY_H)
        if row_mode:
            maxs *= 2
        return view, total, maxs

    def _scroll_to(self, target: int) -> None:
        _view, _total, maxs = self._scroll_metrics()
        self.scroll = max(0, min(target, maxs))
        self._render()

    def _draw_scrollbar(self, c, W) -> None:
        """应用列表右侧竖滚动条：轨道 + 滑块，可拖动、可点轨道跳转。"""
        view, total, maxs = self._scroll_metrics()
        self._sb_geom = None
        if maxs <= 0:
            return
        x0, x1 = W - 15, W - 8
        y0 = getattr(self, "_list_top", CONTENT_TOP)
        y1 = getattr(self, "_list_bottom", CONTENT_BOTTOM)
        track_h = max(10, y1 - y0)
        c.create_rectangle(x0, y0, x1, y1, fill="#e4e4e4", outline="#b8b8b8")
        thumb_h = max(18, int(track_h * view / max(1, total)))
        top = y0 + int((track_h - thumb_h) * self.scroll / max(1, maxs))
        top = max(y0, min(top, y1 - thumb_h))
        c.create_rectangle(x0 + 1, top, x1 - 1, top + thumb_h,
                           fill="#8f8f8f", outline="#6f6f6f")
        self._sb_geom = (y0, y1, track_h, thumb_h, top, view, total, maxs)
        self.hit.append((x0 - 1, top, x1 + 1, top + thumb_h, "sb_thumb", None))
        self.hit.append((x0 - 1, y0, x1 + 1, y1, "sb_track", None))

    def _sb_drag_to(self, y: int) -> None:
        """按鼠标 y 位置换算滚动行号（拖动滑块用）。"""
        g = getattr(self, "_sb_geom", None)
        if not g:
            return
        y0, y1, track_h, thumb_h, _top, view, total, maxs = g
        span = max(1, track_h - thumb_h)
        frac = (y - y0 - thumb_h / 2) / span
        frac = max(0.0, min(1.0, frac))
        self._scroll_to(round(frac * maxs))

    def _fold_locked_cat(self) -> None:
        """加密且还没验过口令的栏目一律先收起。

        否则上次退出时正展开着加密栏目，一启动就弹口令框，人还没点就先被拦住。
        收起后用户主动点它才验口令，行为更好预期。
        """
        try:
            exp = self.cfg.get("expanded")
            if not isinstance(exp, int):
                return
            cats = self._cur_page().get("cats") or []
            if not (0 <= exp < len(cats)):
                return
            cat = cats[exp]
            if cat.get("encrypted") and not cat.get("_unlocked"):
                self.cfg["expanded"] = None
                self.scroll = 0
        except Exception as exc:
            _swallow('vstart_clone._fold_locked_cat', exc)

    def _render_soon(self) -> None:
        """把同一帧内的多次重绘请求合并成一次。

        悬停划过列表、拖动边缘改尺寸时 <Motion> 事件会连续触发，每次都整屏重绘
        既浪费又会让拖动发涩；交给 after_idle，一帧最多画一次。
        """
        if self._render_idle_id is not None:
            return
        try:
            self._render_idle_id = self.after_idle(self._render_idle_flush)
        except Exception as exc:
            _swallow('vstart_clone._render_soon', exc)

    def _render_idle_flush(self) -> None:
        self._render_idle_id = None
        self._render()

    def _prune_image_cache(self) -> None:
        """重绘前清理贴图缓存（此刻画布刚 delete("all")，旧贴图没人再引用）。

        文字贴图按 (文本, 颜色, 下划线) 缓存，条目多、选中/失效/悬停几种配色
        叠加后只增不减；外框/图标层/分页栏这类整图又按 (宽, 高) 缓存，反复拖
        窗口尺寸会留下一堆旧尺寸的大图（每张几百 KB）。这里做两道封顶。
        """
        imgs = self.images
        txt = [k for k in imgs if k.startswith("__txt:")]
        if len(txt) > 600:
            for k in txt:
                imgs.pop(k, None)
            metrics = getattr(self, "_txt_metrics", None)
            if metrics is not None:
                for k in [k for k in metrics if k.startswith("__txt:")]:
                    metrics.pop(k, None)
        for prefix in ("__frame:", "__overlay:", "__tabbar:", "__cw_", "__barrow:",
                       "__clock:"):
            keys = [k for k in imgs if k.startswith(prefix)]
            for k in keys[:-3]:
                imgs.pop(k, None)
        # PIL 侧的外框缓存同样按 (皮肤, W, H) 存整窗 RGBA，一起做封顶
        pil = self.__dict__.get("_pil_cache") or {}
        frames = [k for k in pil if k.startswith("__frameimg:")]
        for k in frames[:-2]:
            pil.pop(k, None)

    def _render(self):
        if self._render_idle_id is not None:
            try:
                self.after_cancel(self._render_idle_id)
            except Exception as exc:
                _swallow('vstart_clone._render', exc)
            self._render_idle_id = None
        c = self.canvas
        self._fold_locked_cat()
        self._sync_metrics()
        c.delete("all")
        self._prune_image_cache()
        self.hit.clear()
        W = self.cur_w

        # 原版外壳：有皮肤时用解密后的皮肤 BMP 拼九宫格，
        # 否则退回从原版精确截图裁出来的外壳资源
        sk = self._skin()
        frame = self._frame_photo(W, self.cur_h) if sk is not None else None
        if frame is not None:
            c.create_image(0, 0, anchor="nw", image=frame)
            # 分页栏要先铺底、再叠图标层，否则会把图标盖掉
            tb = self._tabbar_photo(W)
            if tb is not None:
                c.create_image(0, TAB_Y, anchor="nw", image=tb)
            ov = self._overlay_photo(W, self.cur_h)
            if ov is not None:
                c.create_image(0, 0, anchor="nw", image=ov)
        else:
            c.create_image(0, 0, anchor="nw", image=self._chrome_w("title.png", W))
            c.create_image(0, 20, anchor="nw", image=self._chrome_w("date_clean.png", W))
            c.create_image(0, 42, anchor="nw", image=self._chrome_w("toolbar.png", W))
            tb = self._tabbar_photo(W)
            if tb is not None:
                c.create_image(0, TAB_Y, anchor="nw", image=tb)
        # 时钟：原版是 VB6 标签，宋体 12px（9pt@96dpi）无抗锯齿。
        # 用 PIL 渲染成 1-bit 位图贴上去，才能和原版逐像素一致（Tk 的
        # create_text 会走 ClearType，笔画发虚且整体偏宽 12px）。
        ck = self._clock_photo(self.clock_text)
        if ck is not None:
            c.create_image(CLOCK_X, CLOCK_Y, anchor="nw", image=ck)
        else:
            c.create_text(48, 28, anchor="nw", text=self.clock_text,
                          fill="#ffffff", font=("Microsoft YaHei", 10))

        # 分页栏：原版没有蓝色选中框，选中页只是底色更亮（底图已在上方铺好）
        for i, x in enumerate(TAB_X):
            self.hit.append((x, TAB_Y, x + TAB_W, TAB_Y + TAB_H, "page", i))

        # 工具栏热区（原版：齿轮=插件菜单，握手图标=插件菜单，信封=邮件已移除）
        if frame is not None:
            # 有皮肤时标题栏按钮位置由皮肤决定（原版只有 最小化/皮肤/关闭）
            self.hit += [
                (0, 0, W - 101, 20, "drag", None),
                (W - 101, 0, W - 77, 20, "minimize", None),
                (W - 77, 0, W - 52, 20, "skin_btn", None),
                (W - 52, 0, W - 8, 20, "close", None),
            ]
        else:
            self.hit += [
                (0, 0, W - 92, 20, "drag", None),
                (W - 92, 0, W - 62, 20, "minimize", None),
                (W - 62, 0, W - 30, 20, "maximize", None),
                (W - 30, 0, W, 20, "close", None),
            ]
        self.hit += [
            (4, 42, 40, 68, "syslink_menu", None),
            (42, 42, 76, 68, "plugin_menu", None),
        ]
        # 搜索条盖住原来邮件图标那块（邮件功能已移除）
        self._render_search_box(c)
        # IE 搜索行：紧贴搜索条下面（分页图标右侧那段空白）
        self._render_ie_box(c)

        # 原版工具栏右侧「最近使用」按钮（Recent_Title/Icon/Link/LockRecent）
        # 原版只有在图标能真正解析出来时才画：Recent_Icon=#VStart 这类内置资源名
        # 解析不到就留空（实测原版该位置是纯黑），复刻版不能退化成 Windows 通用图标。
        rec = self.cfg.get("recent") or {}
        rec_x = W - 26
        img = self._recent_icon(rec)
        if img is not None:
            c.create_image(rec_x, 55, image=img)
        self.hit.append((W - 38, 42, W - 4, 68, "recent", None))

        # 内容区：原版是纯色 ListColor 底（不是纹理），栏目行另画立体底纹
        rows = self._visible_rows()
        opt_now = self.cfg["options"]
        bg_ref = 0xF8F8F8
        if sk is not None:
            bg_ref = sk.color("ListColor", 0xF8F8F8)
        if skin_allows_bg_color(str(opt_now.get("skin", ""))):
            v = int(opt_now.get("list_bg_color", 0xFFFFFF) or 0)
            if v != 0xFFFFFF:
                bg_ref = v
        # 列表底只铺 x=5..226（原版左右各留 5px 给皮肤边框），
        # 之前铺满整宽会把皮肤的左右边框盖掉。
        # Tk 的矩形填充是 [x1,x2) × [y1,y2)，所以右下角要各 +1 才盖满。
        c.create_rectangle(LIST_LEFT, CONTENT_TOP, W - LIST_LEFT, CONTENT_BOTTOM,
                           fill=colorref_to_hex(bg_ref), outline="")

        searching = bool(self.search_query.strip())
        if searching:
            self._render_search_results(c)

        # 布局：上方「应用列表」可滚动，下方「类别条」常驻不动（原版行为）
        if not searching:
            cats = [(ci, cat) for ci, cat in enumerate(self._cur_page()["cats"])
                    if not cat.get("hide_cat")]
            # 选中的类别连同它上面的类别一起顶到列表上方，剩下的压在列表下方
            sel_idx = None
            for k, (ci, _c) in enumerate(cats):
                if self.cfg.get("expanded") == ci:
                    sel_idx = k
                    break
            top_n = (sel_idx + 1) if sel_idx is not None else 0
            # 顶部至少要留一条类别（默认第一个，如「工具」），不让列表顶满整个窗口
            if cats and top_n < 1:
                top_n = 1
            # 类别太多时不能全画：会越过底栏、和列表叠在一起。
            # 这时让类别条按「滚动窗口」排布，并把选中的那条始终框进可见范围，
            # 免得新建的栏目跑到看不见的地方，还得用户自己去找。
            _avail = CONTENT_BOTTOM - CONTENT_TOP
            _cap = max(2, _avail // CAT_H - 1)          # 至少给列表留一行
            if len(cats) > _cap and sel_idx is not None:
                _start = max(0, min(sel_idx - _cap // 2, len(cats) - _cap))
                cat_top_cats = cats[_start:_start + _cap]
                cat_bot_cats = []
                top_n = len(cat_top_cats)
            else:
                cat_top_cats = cats[:top_n]
                cat_bot_cats = cats[top_n:]
            list_top, list_bottom = self._list_area(top_n * CAT_H,
                                                    len(cat_bot_cats) * CAT_H)
            self._list_top, self._list_bottom = list_top, list_bottom

            ci_cur, ents = self._expanded_entries()
            _view, _total, maxs = self._scroll_metrics()
            if self.scroll < 0:
                self.scroll = 0
            if self.scroll > maxs:
                self.scroll = maxs

            if ci_cur is None or not ents:
                if not cats:
                    self.hit.append((0, list_top, W, list_bottom, "blank", None))
            else:
                cat = self._cur_page()["cats"][ci_cur]
                opt = self.cfg["options"]
                try:
                    fs = int(opt.get("font_size", "9"))
                except Exception:
                    fs = 9
                big = bool(cat.get("big_icon", opt.get("big_icon")))
                right = bool(cat.get("label_right", opt.get("label_right")))
                row_mode = bool(cat.get("allow_row", opt.get("allow_row")))
                col_w = W // 2 if row_mode else W
                icon_sz = 22 if big else 16
                guard_locked = security.is_locked(self)
                for ei in range(self.scroll, len(ents)):
                    step = 2 if row_mode else 1
                    y = list_top + ((ei - self.scroll) // step) * ENTRY_H + int(getattr(self, "_shift", 0))
                    if y + ENTRY_H > list_bottom + 1:
                        break
                    e = ents[ei]
                    sel = self.selected == (ci_cur, ei)
                    col = (ei % 2) if row_mode else 0
                    cx = col * col_w
                    # 原版选中条目：只给该条目所在的格子铺浅蓝底
                    if sel:
                        # 选中条：左边缘与条目图标左缘对齐（图标画在 cx+9），
                        # 右边缘固定到滚动条轨道的左缘（x0 = W-15）——
                        # 有没有滚动条都按这个长度画，两种状态不能一长一短。
                        x0 = cx + 9
                        x1 = W - 15
                        if row_mode:
                            x1 = min(x1, cx + col_w - 3)
                        if x1 > x0:
                            c.create_rectangle(x0, y + 1, x1, y + ENTRY_H - 2,
                                               fill="#e9f5fd", outline="#bcdcee")
                    txt_fill = "#000080" if sel else colorref_to_hex(opt.get("def_font_color", 0))
                    dead = e.get("site_ok") is False
                    if dead and not sel:
                        txt_fill = "#9AA0A6"          # 探活失败的站点：整行变灰
                    tx = cx + (28 if row_mode else 29)
                    blank = not (e.get("name") or "").strip() and not (e.get("path") or "").strip()
                    if blank:
                        self.hit.append((cx, y, cx + col_w, y + ENTRY_H, "entry", (ci_cur, ei)))
                        continue
                    if opt.get("show_icons", True):
                        ico = self._app_icon(e, icon_sz, strict=True)
                        if ico is not None:
                            c.create_image(cx + 9, y + 4, anchor="nw", image=ico)
                    else:
                        tx = cx + 9
                    if opt.get("show_names", True):
                        label = e.get("name", "")
                        if dead:
                            label += "（失效）"
                        cellw = col_w if row_mode else W
                        avail = cellw - (tx - cx) - 6
                        label = self._fit_label(label, max(30, avail))
                        ty = y + (ENTRY_H - 14) // 2 + 1
                        if right:
                            self._draw_text(c, label, cx + col_w - 8, ty, txt_fill,
                                            sel, anchor="e")
                        else:
                            self._draw_text(c, label, tx, ty, txt_fill, sel)
                    # 受保护且已上锁：行尾画一把小锁，提示双击要口令
                    if guard_locked and security.is_protected(self, str(e.get("path", ""))):
                        self._draw_lock_icon(c, cx + col_w - 16, y + ENTRY_H // 2)
                    self.hit.append((cx, y, cx + col_w, y + ENTRY_H, "entry", (ci_cur, ei)))

            # 类别条：已选类别及以上钉在列表上方，剩余钉在列表下方，都不随滚动移动
            def _draw_cat_row(ci, cat, cy):
                h = CAT_H
                bar_rows = min(h, CONTENT_BOTTOM - cy)
                img = None
                if bar_rows > 0:
                    img = self._bar_row_photo(max(4, W - LIST_LEFT * 2), bar_rows)
                if img is not None:
                    c.create_image(LIST_LEFT, cy, anchor="nw", image=img)
                else:
                    c.create_line(6, cy, W - 6, cy, fill="#bfbfbf")
                    c.create_line(6, cy + h - 1, W - 6, cy + h - 1, fill="#bdbdbd")
                # 展开的类别左侧有一个放大镜（原版的「搜索本类」按钮）
                if self.cfg["expanded"] == ci:
                    sico = self._search_icon()
                    if sico is not None:
                        c.create_image(7, cy + 1, anchor="nw", image=sico)
                locked_now = bool(cat.get("encrypted")) and not cat.get("_unlocked")
                has_lock_icon = bool(cat.get("encrypted"))
                if opt_now.get("hide_cat_title"):
                    pass
                elif cat.get("label_right", opt_now.get("label_right")):
                    # 加密栏目在右侧留出锁的位置，别压着标题
                    self._draw_text(c, cat["name"],
                                    W - (26 if has_lock_icon else 12),
                                    cy + (h - 14) // 2,
                                    opt_now.get("cat_font_color", 0), anchor="e")
                else:
                    self._draw_text(c, cat["name"], (LIST_LEFT + W - LIST_LEFT) // 2,
                                    cy + (h - 14) // 2,
                                    opt_now.get("cat_font_color", 0), anchor="n")
                # 上了锁的栏目右端挂黄锁；本次已验过口令的画灰色开锁
                if has_lock_icon:
                    self._draw_lock_icon(c, W - 16, cy + h // 2,
                                         open_lock=not locked_now)
                self.hit.append((0, cy, W, cy + h, "cat", ci))

            cy = CONTENT_TOP
            for ci, cat in cat_top_cats:
                _draw_cat_row(ci, cat, cy)
                cy += CAT_H
            cy = list_bottom
            for ci, cat in cat_bot_cats:
                _draw_cat_row(ci, cat, cy)
                cy += CAT_H

            # 应用列表右侧滚动条（只覆盖应用区，不压类别条）
            # 悬停条统一在最后画：先铺一条很淡的横条，再把该行的图标/文字补回来
            hv = getattr(self, "hover_entry", None)
            if hv and hv != self.selected and hv[0] == ci_cur:
                _hei = hv[1]
                _box = None
                for (_hx0, _hy0, _hx1, _hy1, _hk, _hd) in self.hit:
                    if _hk == "entry" and _hd == hv:
                        _box = (_hx0, _hy0, _hx1, _hy1)
                        break
                if _box and 0 <= _hei < len(ents):
                    _e = ents[_hei]
                    _bx0, _by0, _bx1, _by1 = _box
                    # 悬停条与选中条用同一套左右边界，避免切换时错位
                    _hx1 = W - 15
                    if row_mode:
                        _hx1 = min(_hx1, _bx0 + col_w - 3)
                    c.create_rectangle(_bx0 + 9, _by0 + 1, _hx1, _by1 - 2,
                                       fill="#e8f4fc", outline="#dcecf8")
                    _blank = not (_e.get("name") or "").strip() and not (_e.get("path") or "").strip()
                    if not _blank:
                        _tx = _bx0 + (28 if row_mode else 29)
                        if opt.get("show_icons", True):
                            _ico = self._app_icon(_e, icon_sz, strict=True)
                            if _ico is not None:
                                c.create_image(_bx0 + 9, _by0 + 4, anchor="nw", image=_ico)
                        else:
                            _tx = _bx0 + 9
                        if opt.get("show_names", True):
                            _cellw = col_w if row_mode else W
                            _avail = _cellw - (_tx - _bx0) - 6
                            _dead = _e.get("site_ok") is False
                            _nm = _e.get("name", "")
                            if _dead:
                                _nm += "（失效）"
                            _lbl = self._fit_label(_nm, max(30, _avail))
                            _ty = _by0 + (ENTRY_H - 14) // 2 + 1
                            _col = "#9AA0A6" if _dead else colorref_to_hex(opt.get("def_font_color", 0))
                            if right:
                                self._draw_text(c, _lbl, _bx0 + col_w - 8, _ty,
                                                _col, False, anchor="e")
                            else:
                                self._draw_text(c, _lbl, _tx, _ty, _col, False)

            self._draw_scrollbar(c, W)

        # 底栏与菜单条。两种外观的底部区块**高度不一样**，不能混用：
        #
        #  · 默认外观（无皮肤）：64px = 类别条 30 + 纯 #282828 空隙 7 + 菜单条 27
        #    基准是 analysis/bars.png（原版 3 倍图），那里确实有一条满宽黑缝。
        #  · 有皮肤：57px = 类别条 30 + 菜单条 27，**没有黑缝**。
        #    依据是皮肤自己的 skin-7.bmp 只有 54px 高——原版用这个皮肤时
        #    底部本来就矮一截，硬塞 7px 黑缝等于凭空加了一条原版没有的黑边。
        #
        # 另外：以前底部图标是从 overlay 的 60px 下切片取的，和皮肤 54px 的
        # 下带错开 3px，接缝会重影成两条横线。现在 overlay 不再取下切片
        # （见 _overlay_photo 的 BOT_KEEP=0），底部图标统一由这两张素材提供。
        if frame is None:
            bt = self.cur_h - BAR_BLOCK_H
            c.create_image(0, bt, anchor="nw",
                           image=self._chrome_w("bottom_bar.png", W))
            c.create_rectangle(0, self.cur_h - BAR_GAP_TOP, W, self.cur_h - 27,
                               fill=BAR_GAP_COLOR, outline="")
        else:
            bt = self.cur_h - 57
            c.create_image(0, bt, anchor="nw",
                           image=self._chrome_w("bottom_bar.png", W))
        c.create_image(0, self.cur_h - 27, anchor="nw", image=self._chrome_w("menu_bar.png", W))
        mb = self.cur_h - 27
        # 底栏素材按 232px 基准绘制，窗口变宽/变窄时图标会整体按比例缩放，
        # 热区必须一起换算，否则点击位置会相对图标偏左（要往右点才生效）。
        _s = W / 232.0

        def _bx(v: float) -> int:
            return int(round(v * _s))

        self.hit += [
            # 上排「类别栏」（素材实测：类别 10-48／窗口加号 63-77／
            # 绿箭头 84-98／文档加号 106-125，边界取相邻空隙中点）
            (_bx(4), bt, _bx(55), mb, "category", None),      # 蓝色窗口+箭头「类别」→ 类别管理
            (_bx(55), bt, _bx(80), mb, "newcat", None),       # 蓝色窗口+绿色加号 → 添加栏目
            (_bx(80), bt, _bx(102), mb, "cat_sort_bar", None),# 绿色双向箭头 → 栏目排序
            (_bx(102), bt, _bx(130), mb, "newapp", None),     # 文档+绿色加号+黑三角 → 新建应用（下拉）
            ] + [
            # 菜单条（素材实测：菜单 9-52／扳手 62-77／白盒加号 83-98／日历 105-120）
            (_bx(2), mb, _bx(57), self.cur_h, "menu", None),
            (_bx(57), mb, _bx(80), self.cur_h, "advanced", None),
            (_bx(80), mb, _bx(101), self.cur_h, "hotkey_manage", None),
            (_bx(101), mb, _bx(126), self.cur_h, "task_manage", None),
            # 右边缘 6px：鼠标拖动调整宽度
            (W - 6, 0, W, self.cur_h, "resize", None),
            # 下边缘 6px：鼠标拖动调整高度
            (0, self.cur_h - 6, W, self.cur_h, "resize_h", None),
            # 右下角 14×14：对角线拖动，同时调整宽高
            (W - 14, self.cur_h - 14, W, self.cur_h, "resize_corner", None),
        ]
        self._place_search_entry()
        self._place_ie_entry()

    # ---------- 时钟 ----------
    def _refresh_clock(self):
        self.clock_text = format_clock_text(self.cfg["options"].get("time_format", ""))
        try:
            if getattr(self, "_clock_id", None):
                self.after_cancel(self._clock_id)
        except Exception as exc:
            _swallow('vstart_clone._refresh_clock', exc)
        self._clock_id = self.after(20000, self._refresh)

    def save(self):
        save_cfg(self.cfg)

    def _refresh(self):
        self._refresh_clock()
        self._render()

    # ---------- 交互 ----------
    # ---------- 拖动整理：目标高亮 + 跟随提示 ----------
    def _entry_box(self, ref):
        for x0, y0, x1, y1, kind, data in self.hit:
            if kind == "entry" and data == ref:
                return (x0, y0, x1, y1)
        return None

    def _cat_box(self, ci):
        for x0, y0, x1, y1, kind, data in self.hit:
            if kind == "cat" and data == ci:
                return (x0, y0, x1, y1)
        return None

    def _clear_drop_hint(self):
        self._ghost_xy = None
        try:
            self.canvas.delete("drophint")
            self.canvas.delete("dropghost")
        except Exception as exc:
            _swallow('vstart_clone._clear_drop_hint', exc)

    def _draw_drop_hint(self, x, y):
        """拖动时把落点画出来：栏目高亮 / 条目插入线 + 跟手的小标签。"""
        self._clear_drop_hint()
        tgt = getattr(self, "_reorder_to", None)
        if not tgt:
            return
        c = self.canvas
        label = ""
        try:
            cname = self._cat_name(tgt[0]) or "栏目"
            if tgt[1] is None:
                box = self._cat_box(tgt[0])
                if box:
                    c.create_rectangle(box[0] + 1, box[1] + 1, box[2] - 1, box[3] - 1,
                                       outline="#1e88ff", width=2, dash=(4, 2),
                                       tags="drophint")
                label = "移到「%s」末尾" % cname
            else:
                box = self._entry_box(tgt)
                if box:
                    c.create_line(box[0] + 6, box[1], box[2] - 6, box[1],
                                  fill="#1e88ff", width=2, tags="drophint")
                label = "移到「%s」第 %d 位" % (cname, tgt[1] + 1)
        except Exception as exc:
            _swallow('vstart_clone._draw_drop_hint', exc)
        if not label:
            return
        w = len(label) * 13 + 12
        tx = min(max(4, x + 16), max(4, self.cur_w - w - 6))
        ty = y + 14
        if ty + 20 > self.cur_h - 4:
            ty = y - 34          # 贴底时翻到光标上方，别顶出窗口
        ty = min(max(4, ty), max(4, self.cur_h - 26))
        c.create_rectangle(tx, ty, tx + w, ty + 20, fill="#1e88ff",
                           outline="#0d6efd", tags="dropghost")
        c.create_text(tx + 6, ty + 10, anchor="w", text=label, fill="#ffffff",
                      tags="dropghost")
        self._ghost_xy = (x, y)

    def _move_ghost(self, x, y):
        prev = getattr(self, "_ghost_xy", None)
        if not prev:
            return
        try:
            self.canvas.move("dropghost", x - prev[0], y - prev[1])
        except Exception as exc:
            _swallow('vstart_clone._move_ghost', exc)
        self._ghost_xy = (x, y)

    def _hit_at(self, x, y):
        for x0, y0, x1, y1, kind, data in reversed(self.hit):
            if x0 <= x <= x1 and y0 <= y <= y1:
                return kind, data
        return None, None

    def _close_popup(self):
        if self._popup_win is not None:
            try:
                self.unbind_all("<Button-1>")
            except Exception as exc:
                _swallow('vstart_clone._close_popup', exc)
            try:
                self._popup_win.destroy()
            except Exception as exc:
                _swallow('vstart_clone._close_popup', exc)
            self._popup_win = None

    def _watch_popup_outside(self):
        """菜单打开期间盯全局左键，点在菜单外就收起菜单。

        菜单窗是 overrideredirect 的置顶窗：点桌面时它既收不到点击，也不会因
        失焦自动关。所以由主窗口常驻轮询 GetAsyncKeyState，只在「按下沿」
        动作，点菜单内部交给菜单自己的 _on_click 处理。
        """
        try:
            win = self._popup_win
            down = False
            if win is not None:
                down = bool(ctypes.windll.user32.GetAsyncKeyState(0x01) & 0x8000)
            if win is not None and down and not self._lbtn_prev:
                rect = getattr(win, "_rect", None)
                if not rect:
                    try:
                        _r = wintypes.RECT()
                        ctypes.windll.user32.GetWindowRect(
                            win.winfo_id(), ctypes.byref(_r))
                        rect = (_r.left, _r.top, _r.right, _r.bottom)
                    except Exception:
                        rect = None
                try:
                    px, py = self.winfo_pointerxy()
                except Exception:
                    px = py = -1
                if not rect or not (rect[0] <= px < rect[2]
                                    and rect[1] <= py < rect[3]):
                    self._close_popup()
            self._lbtn_prev = down
        except Exception as exc:
            _swallow('vstart_clone._watch_popup_outside', exc)
        try:
            # 没菜单开着的时候没人需要 25ms 盯鼠标：常驻 40 次/秒的空轮询
            # （每次还调一次 GetAsyncKeyState）纯属白烧 CPU，放慢到 400ms；
            # 菜单弹出时由 _kick_outside_watch 立刻切回快档。
            self._outside_watch_id = self.after(
                25 if self._popup_win is not None else 400, self._watch_popup_outside)
        except Exception:
            self._outside_watch_id = None

    def _kick_outside_watch(self) -> None:
        """菜单刚弹出：把「点菜单外收起」的监视立刻切到 25ms 快档。"""
        jid = getattr(self, "_outside_watch_id", None)
        if jid:
            try:
                self.after_cancel(jid)
            except Exception as exc:
                _swallow('vstart_clone._kick_outside_watch', exc)
        self._outside_watch_id = self.after(25, self._watch_popup_outside)

    def _on_press(self, event):
        self._hide_tip()
        self._press_ref = None
        self._press_moved = False
        if not getattr(self, "_mini", False):
            try:
                self.focus_set()
            except Exception as exc:
                _swallow('vstart_clone._on_press', exc)
        if getattr(self, "_mini", False):
            if event.y <= 20:
                self._restore_from_mini()
            return "break"
        if self._popup_win is not None:
            # 菜单打开时，点击任意位置（含空白区）只关闭菜单，不触发启动。
            self._close_popup()
            return "break"
        kind, data = self._hit_at(event.x, event.y)
        if os.environ.get("VSTART_PRESS_DEBUG"):
            _log_error(f"press {event.x},{event.y} -> {kind} tray_mode={self.cfg['options'].get('tray_mode')!r}")
        if kind == "searchbox":
            self._focus_search()
            return "break"
        if kind == "iebox":
            _t0 = time.perf_counter()
            self._focus_ie()
            _dt = (time.perf_counter() - _t0) * 1000
            if _dt > 80:                     # 聚焦不该超过 80ms，超了就留个记录
                try:
                    _log_error("IE 搜索框聚焦耗时 %.0f ms" % _dt)
                except Exception:
                    pass
            return "break"
        if kind == "ie_engine":
            self._ie_menu(event.x_root, event.y_root)
            return "break"
        if kind == "sresult":
            self._launch_search(data)
            return "break"
        # 点到别处就退出搜索态，恢复原来的列表
        if self.search_query and kind != "searchbox":
            self._clear_search()
            return "break"
        if kind == "resize_corner":
            # 右下角：同时调宽、调高
            self._resizing_corner = True
            self._resize_start_w = self.cur_w
            self._resize_start_h = self.cur_h
            self._resize_start_x = event.x_root
            self._resize_start_y = event.y_root
            self._drag_x = self._drag_y = 0
            return "break"
        if kind == "resize":
            # 右边缘：进入调宽模式
            self._resizing = True
            self._resize_start_w = self.cur_w
            self._resize_start_x = event.x_root
            self._drag_x = self._drag_y = 0
            return "break"
        if kind == "resize_h":
            # 下边缘：进入调高模式
            self._resizing_h = True
            self._resize_start_h = self.cur_h
            self._resize_start_y = event.y_root
            self._drag_x = self._drag_y = 0
            return "break"
        if kind == "sb_thumb":
            self._dragging_sb = True
            self._sb_drag_to(event.y)
            return "break"
        if kind == "sb_track":
            self._dragging_sb = True
            self._sb_drag_to(event.y)
            return "break"
        if kind == "page":
            self._switch_page(data)
        elif kind == "recent":
            self._launch_recent()
        elif kind == "cat":
            # 加密栏目：不管现在展没展开，只要还没解锁就先要口令。
            # （entry: 老逻辑只在“从别的栏目切过来”时才问，导致加密栏目
            #   一旦处于展开状态就再也不会弹口令，看着像加密没生效。）
            try:
                _cat = self._cur_page()["cats"][data]
            except Exception:
                _cat = {}
            if security.category_locked(_cat) and not _cat.get("_unlocked"):
                if not security.unlock_category(self, data):
                    # 没验过口令却正展开着：收起它，否则只剩栏目名和一片空白
                    if self.cfg.get("expanded") == data:
                        self.cfg["expanded"] = None
                    self._render()
                    return "break"
                self._render()
            if self.cfg["expanded"] != data and not security.unlock_category(self, data):
                self._render()
                return "break"
            prev = self.cfg["expanded"]
            if prev == data:
                # 点当前已展开的栏目：默认不动（不再收起），Ctrl+点击才收起
                if not (event.state & 0x0004):
                    return "break"
                self.cfg["expanded"] = None
            else:
                self.cfg["expanded"] = data
            self.scroll = 0
            self.selected = None
            self._save_soon()
            # 换类别时给列表一点滑动过渡，别硬切
            self._sound("change")
            order = [ci for ci, _c in enumerate(self._cur_page()["cats"]) if not _c.get("hide_cat")]
            try:
                down = order.index(self.cfg["expanded"]) > order.index(prev)
            except Exception:
                down = True
            self._animate_shift(-SHIFT_ANIM if down else SHIFT_ANIM)
        elif kind == "entry":
            ci, idx = data
            # 按在条目上先「待定」：动起来（>4px）就是拖动整理，直接拖到
            # 别的栏目或别的位置；没动就等松手当点击（启动/选中）。
            # 不再要求按 Ctrl —— 原版就是直接拖。
            self._press_ref = (ci, idx)
            self._press_xy = (event.x, event.y)
            self._press_moved = False
            self.selected = data
            self._render()
            return "break"
        elif kind == "syslink_menu":
            # 左键 = 直接执行用户自己设置的那个快捷方式（设什么就执行什么）
            self._gear_launch()
        elif kind == "plugin_menu":
            self._open_plugin_menu(event.x_root, event.y_root)
        elif kind == "newcat":
            self._new_cat()
        elif kind == "cat_sort_bar":
            # 原版上排第3个图标「栏目排序」。
            # 没有栏目也要能打开：这个窗口同时管右侧的小程序顺序，
            # 栏目为空时右侧照样有用（以前这里弹「请先建立栏目」，等于点不动）。
            ci = self.cfg.get("expanded")
            if ci is None or ci >= len(self._cur_page()["cats"]):
                ci = 0
            self._sort_cats(ci)
        elif kind == "newapp":
            self._newapp_menu(event.x_root, event.y_root)
        elif kind == "import":
            self._import()
        elif kind == "category":
            self._dlg_categories()
        elif kind == "menu":
            self._menu(event.x_root, event.y_root)
        elif kind in ("advanced", "hotkey_manage", "task_manage", "about"):
            self._main_feature(kind)
        elif kind == "mail":
            # 邮件系统已移除，那块位置现在是搜索条（见 _render_search_box）
            pass
        elif kind == "minimize":
            self._minimize()
        elif kind == "skin_btn":
            self._dlg_skins()
        elif kind == "close":
            if self.cfg["options"].get("lock_time_no_exit"):
                messagebox.showinfo("MStart", "已启用「锁定时间禁止退出」，此处不会真正退出。", parent=self)
                return "break"
            if self.cfg["options"].get("tray_mode", "点击关闭按钮仅最小化") == "不显示":
                # 托盘图标设为「不显示」时，关闭键才是退出
                self.destroy()
            else:
                self._minimize()
        elif kind == "maximize":
            pass
        elif kind not in ("blank", "drag"):
            self._drag_x, self._drag_y = event.x, event.y
        else:
            self._drag_x, self._drag_y = event.x, event.y
        return "break"

    def _click_entry(self, ref, x: int, y: int) -> None:
        """鼠标在条目上按下又没拖动 = 一次点击：按设置决定单击/双击启动。"""
        ci, idx = ref
        now = time.time()
        dbl = (x, y) == self._last_click[:2] and now - self._last_click[2] < 0.6
        self._last_click = (x, y, now)
        single = bool(self.cfg["options"].get("single_click_launch", True))
        try:
            ent = self._cur_page()["cats"][ci]["entries"][idx]
        except Exception:
            ent = {}
        path = str(ent.get("path") or "")
        is_link = path.lower().startswith(("http://", "https://", "www.")) \
            or str(ent.get("icon") or "") == "#url"
        if is_link and self.cfg["options"].get("double_click_link"):
            single = False
        # 每次点条目都算一次「点击」（RunCount）；真正启动时 _do_launch 再记「启动」
        self._bump_stats(click=1)
        self._save_soon()
        if dbl or single:
            if self.cfg["options"].get("lock_start"):
                # 启动锁定：禁止启动应用（原版语义）
                messagebox.showinfo("启动锁定", "已启用启动锁定，无法启动应用。\n请在主菜单取消“启动锁定”。",
                                    parent=self)
                self._render()
                return
            self._do_launch(ref)
        else:
            self._render()

    def _on_drag(self, event):
        # 按在条目上超过 4px：从「待点击」升级成「拖动整理」
        if getattr(self, "_press_ref", None) and not getattr(self, "_reorder_from", None):
            px, py = getattr(self, "_press_xy", (0, 0))
            if abs(event.x - px) > 4 or abs(event.y - py) > 4:
                self._reorder_from = self._press_ref
                self._reorder_to = self._press_ref
                self._reorder_shown = None
                self._press_moved = True
                self._draw_drop_hint(event.x, event.y)
        if getattr(self, "_reorder_from", None):
            kind, data = self._hit_at(event.x, event.y)
            tgt = None
            if kind == "entry":
                tgt = data
            elif kind == "cat":
                # 落在栏目条上 = 移到那个栏目的末尾
                if data != self._reorder_from[0]:
                    tgt = (data, None)
            if tgt is not None:
                self._reorder_to = tgt
            if tgt != getattr(self, "_reorder_shown", None):
                self._reorder_shown = tgt
                self._draw_drop_hint(event.x, event.y)
            else:
                self._move_ghost(event.x, event.y)
            return "break"
        if getattr(self, "_resizing_corner", False):
            screen_h = self.winfo_screenheight()
            new_w = max(180, min(600, self._resize_start_w + (event.x_root - self._resize_start_x)))
            new_h = max(MIN_H, min(screen_h - 20, self._resize_start_h + (event.y_root - self._resize_start_y)))
            if new_w != self.cur_w or new_h != self.cur_h:
                self.cur_w, self.cur_h = new_w, new_h
                self.canvas.config(width=new_w, height=new_h)
                self.geometry(f"{new_w}x{new_h}+{self.winfo_x()}+{self.winfo_y()}")
                self._render_soon()
            return "break"
        if self._resizing:
            new_w = self._resize_start_w + (event.x_root - self._resize_start_x)
            new_w = max(180, min(600, new_w))
            if new_w != self.cur_w:
                self.cur_w = new_w
                self.canvas.config(width=new_w)
                self.geometry(f"{new_w}x{self.cur_h}+{self.winfo_x()}+{self.winfo_y()}")
                self._render_soon()
            return "break"
        if getattr(self, "_resizing_h", False):
            screen_h = self.winfo_screenheight()
            new_h = self._resize_start_h + (event.y_root - self._resize_start_y)
            new_h = max(MIN_H, min(screen_h - 20, new_h))
            if new_h != self.cur_h:
                self.cur_h = new_h
                self.canvas.config(height=new_h)
                self.geometry(f"{self.cur_w}x{new_h}+{self.winfo_x()}+{self.winfo_y()}")
                self._render_soon()
            return "break"
        if getattr(self, "_dragging_sb", False):
            self._sb_drag_to(event.y)
            return "break"
        # 待定中（还没动够 4px）：既不算整理，也别去拖窗口，等松手当点击
        if getattr(self, "_press_ref", None):
            return "break"
        if self.cfg["options"].get("no_move"):
            return "break"
        if self._drag_x or self._drag_y:
            self._cancel_autohide()
            self._dock_side = None
            self.geometry(f"+{event.x_root - self._drag_x}+{event.y_root - self._drag_y}")
            return "break"

    def _on_wheel(self, event):
        if self.search_query.strip():
            step = -3 if event.delta > 0 else 3
            self.search_scroll = max(0, self.search_scroll + step)
            self._render()
            return
        # 滚轮默认滚动列表；Ctrl+滚轮切栏目。勾了「直接滚轮切换栏目」就反过来。
        ctrl = bool(event.state & 0x0004)
        if ctrl != bool(self.cfg["options"].get("wheel_switch_cat")):
            step = -1 if event.delta > 0 else 1
            cats = self._cur_page()["cats"]
            if len(cats) > 1:
                cur = self.cfg["expanded"]
                cur = 0 if not isinstance(cur, int) or not (0 <= cur < len(cats)) else cur
                self.cfg["expanded"] = (cur + step) % len(cats)
                self.selected = None
                self.cfg["page_cat"] = (self.cfg.get("page_cat") or [])
                pc = self.cfg["page_cat"]
                cur_page = int(self.cfg.get("current", 0))
                while len(pc) <= cur_page:
                    pc.append(None)
                pc[cur_page] = self.cfg["expanded"]
                self.scroll = 0
                self._render()
            return
        _view, _total, maxs = self._scroll_metrics()
        if maxs <= 0:
            # 列表本身没有可滚的内容（条目没超过一屏）：滚轮改为上下移动选中条
            ci, ents = self._expanded_entries()
            if ci is not None and ents:
                step = -1 if event.delta > 0 else 1
                cur = self.selected[1] if (self.selected and self.selected[0] == ci) else -1
                new = max(0, min(len(ents) - 1, cur + step))
                self.selected = (ci, new)
                self._render()
                return
        self._scroll_to(self.scroll + (-2 if event.delta > 0 else 2))

    def _popup(self, name: str, x: int, y: int, handler):
        self._close_popup()

        def dispatch(key):
            if name == "main" and key in menu_features.MAIN_OPTION_KEYS:
                # 主菜单 check：全局开关
                if key == "lock_start" and self.cfg["options"].get("lock_start"):
                    # 取消启动锁定前必须先验锁定口令（设过才验）
                    if not security.require_lock_pwd(self):
                        return
                self.cfg["options"][key] = not self.cfg["options"].get(key, False)
                save_cfg(self.cfg)
                self._apply_options()
                if key == "lock_start":
                    on = bool(self.cfg["options"].get("lock_start"))
                    self.after(60, lambda: messagebox.showinfo(
                        "启动锁定",
                        ("已启用启动锁定：点任何图标都不会启动程序。\n"
                         "要解锁请再右键主菜单取消这一项。")
                        if on else "已取消启动锁定，图标恢复正常。",
                        parent=self))
            elif handler:
                # 栏目/app check 及其他功能：走带 ci 的 handler
                handler(key)

        self._popup_win = PopupMenu(self, name, dispatch, self.cfg, x, y)
        # 开启菜单的这一下鼠标还按着，主窗口轮询别把它算成外部点击。
        self._lbtn_prev = True
        self._kick_outside_watch()
        # 全局兜底：点击菜单外的任意位置（含窗口空白区/其他程序）都关闭菜单。
        # 菜单项自身的 widget 绑定先于 all 绑定执行，因此选中项不受影响。
        # 落在菜单/二级菜单矩形内的点击交给菜单自己处理，别把它一起关掉。
        def _click_anywhere(event):
            win = self._popup_win
            rect = getattr(win, "_rect", None) if win is not None else None
            px, py = event.x_root, event.y_root
            if rect and rect[0] <= px < rect[2] and rect[1] <= py < rect[3]:
                return
            self._close_popup()
        self.bind_all("<Button-1>", _click_anywhere, add="+")

    def _on_right_click(self, event):
        kind, data = self._hit_at(event.x, event.y)
        if kind == "recent":
            self._recent_menu(event.x_root, event.y_root)
            return
        if kind == "syslink_menu":
            self._syslink_ctx_menu(event.x_root, event.y_root)
            return
        # 搜索态下右键：结果行给文件操作，其余位置给索引操作
        if kind == "sresult":
            self.search_sel = self.search_results.index(data) if data in self.search_results else -1
            self._render()
            self._search_menu(event.x_root, event.y_root, data)
            return
        if kind in ("iebox", "ie_engine"):
            self._ie_menu(event.x_root, event.y_root)
            return
        if kind == "searchbox" or self.search_query.strip():
            self._search_menu(event.x_root, event.y_root)
            return
        if kind == "entry":
            ci, idx = data
            self.selected = data
            self._render()
            if event.state & 0x0004:  # Ctrl+右键：编辑/删除/打开目录
                self._entry_tools_menu(event, ci, idx)
                return
            self._app_menu(event, ci, idx)
        elif kind == "cat":
            ci = data
            self._popup("cat", event.x_root, event.y_root,
                        lambda k: self._cat_feature(k, ci))
        else:
            self._popup("app", event.x_root, event.y_root,
                        lambda k: self._app_feature(k, *self._blank_ref()))

    def _blank_ref(self) -> tuple[int, int]:
        cats = self._cur_page()["cats"]
        if not cats:
            cats.append({"name": "新栏目", "entries": []})
            self.cfg["expanded"] = 0
            save_cfg(self.cfg)
        ci = self.cfg["expanded"] if self.cfg["expanded"] is not None and self.cfg["expanded"] < len(cats) else 0
        return ci, 0

    # ---------- 栏目操作 ----------
    def _cur_page(self):
        return self.cfg["pages"][self.cfg["current"]]

    def _animate_shift(self, amount: float, steps: int = 3, delay: int = 30) -> None:
        """切换类别时让列表内容滑一小段再归位，视觉上更连贯。

        每帧都是整窗重绘（约 20–70 ms），原来 10 帧要 0.6–0.7 秒 CPU；
        3 帧足够看出滑动，又不会卡住主线程。
        """
        if getattr(self, "_anim_after", None):
            try:
                self.after_cancel(self._anim_after)
            except Exception as exc:
                _swallow('vstart_clone._animate_shift', exc)
            self._anim_after = None
        if not steps or not amount:
            self._shift = 0
            self._render()
            return

        def step(i):
            if i <= 0:
                self._shift = 0
                self._anim_after = None
                self._render()
                return
            k = i / steps
            ease = 1 - (1 - k) ** 3      # 三次缓出：起步快、收尾软
            self._shift = amount * ease
            self._render()
            self._anim_after = self.after(delay, lambda: step(i - 1))

        step(steps)

    def _save_soon(self, delay: int = 350) -> None:
        """延迟合并保存：连续点几个页签/栏目只写一次盘。

        save_cfg 要写主文件 + 3 份轮转备份 + 每日快照，实测一次约 43ms；
        每次点击都同步写，连点几下就会累积成肉眼可见的迟滞。
        """
        jid = getattr(self, "_save_job", None)
        if jid:
            try:
                self.after_cancel(jid)
            except Exception as exc:
                _swallow('vstart_clone._save_soon', exc)
        self._save_job = self.after(delay, self._flush_save)

    def _flush_save(self) -> None:
        self._save_job = None
        try:
            save_cfg_async(self.cfg)
        except Exception as exc:
            _swallow('vstart_clone._flush_save', exc)

    def _switch_page(self, idx: int) -> None:
        """切换分页，并记住每页展开的栏目（原版 [LastBar]）。"""
        if idx < 0 or idx >= len(self.cfg["pages"]) or idx == self.cfg["current"]:
            return
        pc = self.cfg.get("page_cat")
        if not isinstance(pc, list) or len(pc) != len(self.cfg["pages"]):
            pc = self.cfg["page_cat"] = [None] * len(self.cfg["pages"])
        pc[self.cfg["current"]] = self.cfg.get("expanded")
        self.cfg["current"] = idx
        restored = pc[idx]
        cats = self.cfg["pages"][idx]["cats"]
        if not (isinstance(restored, int) and 0 <= restored < len(cats)):
            # 这一页没记过：直接展开第一个可见栏目，别留空白
            restored = next((i for i, c in enumerate(cats) if not c.get("hide_cat")), None)
        self.cfg["expanded"] = restored
        self.scroll = 0
        self.selected = None
        self._save_soon()
        self._sound("change")
        self._animate_shift(-SHIFT_ANIM)

    def _new_cat(self):
        d = NewCatDialog(self)
        if not d.result:
            return
        cat = {"name": d.result["name"], "entries": []}
        self._cur_page()["cats"].append(cat)
        if d.result.get("kind") == "link":
            t = TextDialog(self, "文件夹/网址栏目", "文件夹路径或网址：", "https://")
            if t.result:
                target = t.result.strip()
                is_url = target.startswith(("http://", "https://"))
                cat["entries"].append({
                    "name": cat["name"],
                    "path": target if is_url else self._stored_path(target),
                    "icon": "#url" if is_url else "",
                    "param": "", "workdir": ""})
        # 新建完直接切到这个栏目：否则它还压在栏目条下方，用户得自己去找
        self.cfg["expanded"] = len(self._cur_page()["cats"]) - 1
        self.scroll = 0
        self.selected = None
        save_cfg(self.cfg)
        self._render()

    def _rename_cat(self, ci):
        cat = self._cur_page()["cats"][ci]
        d = TextDialog(self, "重命名栏目", "栏目名称：", cat["name"])
        if d.result:
            cat["name"] = d.result
            save_cfg(self.cfg)
            self._render()

    def _del_cat(self, ci):
        cat = self._cur_page()["cats"][ci]
        if messagebox.askyesno("MStart", f"删除栏目“{cat['name']}”及其所有应用？", parent=self):
            del self._cur_page()["cats"][ci]
            # 删完不留在空白：落到第一个可见栏目（没有栏目才置空）
            cats_left = self._cur_page()["cats"]
            self.cfg["expanded"] = next(
                (i for i, c in enumerate(cats_left) if not c.get("hide_cat")), None)
            self.selected = None
            save_cfg(self.cfg)
            self._render()

    def _move_cat(self, ci, delta):
        cats = self._cur_page()["cats"]
        j = ci + delta
        if 0 <= j < len(cats):
            cats[ci], cats[j] = cats[j], cats[ci]
            self.cfg["expanded"] = j if self.cfg["expanded"] == ci else self.cfg["expanded"]
            save_cfg(self.cfg)
            self._render()

    # ---------- 应用操作 ----------
    def _target_cat(self, ci=None):
        if ci is not None:
            return self._cur_page()["cats"][ci]
        ci = self.cfg["expanded"]
        if ci is None or ci >= len(self._cur_page()["cats"]):
            if not self._cur_page()["cats"]:
                self._new_cat()
            ci = self.cfg["expanded"] if self.cfg["expanded"] is not None else 0
        return self._cur_page()["cats"][ci]

    def _new_app(self, ci=None):
        cat = self._target_cat(ci)
        d = AppDialog(self, {})
        if d.result:
            cat.setdefault("entries", []).append(d.result)
            save_cfg(self.cfg)
            self._render()

    def _newapp_menu(self, x: int, y: int) -> None:
        """底栏「新建快捷方式」按钮：原版是下拉菜单，不是直接弹编辑框。"""
        cat = self._target_cat(None)
        m = tk.Menu(self, tearoff=0)
        m.add_command(**_mn("添加文件(&1)"), command=lambda: self._add_by_type("add_file", cat))
        m.add_command(**_mn("添加目录(&2)"), command=lambda: self._add_by_type("add_dir", cat))
        m.add_command(**_mn("添加超链接(&3)"), command=lambda: self._add_by_type("add_link", cat))
        m.add_command(**_mn("添加系统功能(&4)"), command=lambda: self._add_system(cat))
        m.add_command(**_mn("添加自动登录(&5)"), command=lambda: self._add_autologin(cat))
        m.add_command(label="从浏览器导入书签…",
                      command=lambda: self._import_browser_bookmarks(None))
        m.add_separator()
        m.add_command(**_mn("自定义添加(&U)..."), command=lambda: self._add_by_type("add_custom", cat))
        try:
            # 原版从底栏向上展开，避免菜单掉到窗口外
            m.tk_popup(x, max(0, y - 168))
        finally:
            m.grab_release()
        self.after(200, m.destroy)

    # ---------- 最近使用按钮（原版 Recent_* / LockRecent）----------
    def _set_recent(self, e: dict, ref: tuple[int, int] | None = None) -> None:
        """把刚启动的条目记到工具栏「最近使用」按钮上；锁定后不再变化。"""
        if self.cfg["options"].get("lock_recent"):
            return
        rec = self.cfg.setdefault("recent", {})
        rec["title"] = str(e.get("name", ""))
        rec["path"] = str(e.get("path", ""))
        rec["icon"] = str(e.get("icon", ""))
        if ref:
            rec["page"], rec["cat"], rec["idx"] = self.cfg["current"], ref[0], ref[1]

    def _bump_stats(self, run: int = 0, click: int = 0) -> None:
        """累计统计：run=启动次数（RunTimes），click=点击次数（RunCount）。

        两者不是同一个计数：双击模式下的第一次点击、以及点了但因锁定
        没真正启动的点击，只算「点击」不算「启动」。
        """
        st = self.cfg.setdefault("stats", {"run_count": 0, "click_count": 0})
        if run:
            st["run_count"] = int(st.get("run_count", 0)) + run
        if click:
            st["click_count"] = int(st.get("click_count", 0)) + click

    def _recent_menu(self, x: int, y: int) -> None:
        """「最近使用」按钮右键菜单：原版 LockRecent 在这里切换。"""
        opt = self.cfg["options"]
        var = tk.BooleanVar(value=bool(opt.get("lock_recent")))

        def apply_lock():
            opt["lock_recent"] = bool(var.get())
            save_cfg(self.cfg)

        m = tk.Menu(self, tearoff=0)
        m.add_command(label="启动此项目", command=self._launch_recent)
        m.add_separator()
        m.add_checkbutton(label="锁定(不随启动变化)", variable=var, command=apply_lock)
        m.add_command(label="清除记录", command=self._clear_recent)
        m.tk_popup(x, y)
        self.after(300, m.destroy)

    # ---------- 左上齿轮右键：对这个「快捷方式」本身做设置 ----------
    def _syslink_ctx_menu(self, x: int, y: int) -> None:
        """原版左上齿轮右键：锁定(L) / 置空(C) / 修改(M) / 功能设置(S)。"""
        opt = self.cfg["options"]
        var = tk.BooleanVar(value=bool(opt.get("lock_syslink")))

        def apply_lock():
            opt["lock_syslink"] = bool(var.get())
            save_cfg(self.cfg)

        def need_unlock() -> bool:
            if opt.get("lock_syslink"):
                messagebox.showinfo("锁定", "这个快捷方式已锁定。\n先取消「锁定(L)」再操作。", parent=self)
                return False
            return True

        def empty():
            if not need_unlock():
                return
            if messagebox.askyesno("置空", "确定把这个按钮上的快捷方式置空？", parent=self):
                g = self._gear()
                for k, v in DEFAULT["gear"].items():
                    if k not in ("mode", "prov", "city", "alert_rain_snow"):
                        g[k] = v
                g["title"], g["link"], g["icon"] = "", "", ""
                self.cfg["gear"] = g
                save_cfg(self.cfg)
                self._gear_weather_forget()
                self._render()

        def modify():
            if not need_unlock():
                return
            if self._gear().get("mode") == "weather":
                self._dlg_gear_settings()
            else:
                self._dlg_gear_shortcut()

        def settings():
            self._dlg_gear_settings()

        m = tk.Menu(self, tearoff=0)
        m.add_checkbutton(label="锁定(L)", underline=3, variable=var, command=apply_lock)
        m.add_command(label="置空(C)", underline=3, command=empty)
        m.add_command(label="修改(M)", underline=3, command=modify)
        m.add_separator()
        m.add_command(label="快捷方式列表(A)", underline=6,
                      command=lambda: self._open_syslink_menu(x, y))
        m.add_command(label="功能设置(S)", underline=4, command=settings)
        m.tk_popup(x, y)
        self.after(300, m.destroy)

    def _gear_launch(self) -> None:
        """单击左上齿轮：执行用户自己在「修改快捷方式」里设的链接。

        原则很简单——设成什么就执行什么，不再拿内置的快捷方式列表顶替。
        """
        g = self._gear()
        link = str(g.get("link") or "").strip()
        if not link:
            # 从来没设过：直接把编辑框摆出来，别让人对着按钮干瞪眼
            self._dlg_gear_shortcut()
            return
        # 天气模式下还留着默认链接（从没自定义过）时，点击按「打开设置」处理，
        # 免得用户想改城市却把热键关掉了；一旦自己改过链接，就一律执行自定义内容。
        if (g.get("mode") == "weather"
                and link == str(DEFAULT["gear"].get("link") or "")):
            self._dlg_gear_settings()
            return
        opt = self.cfg["options"]
        if opt.get("lock_start"):
            messagebox.showinfo("启动锁定",
                                "已启用启动锁定，无法启动。\n请在主菜单取消“启动锁定”。",
                                parent=self)
            self._render()
            return
        # 内置命令：/SWHotKey/ = 启用/禁用热键（齿轮的出厂默认值）
        if link.lower().strip("/") in ("swhotkey", "swhotkey.exe"):
            on = not bool(opt.get("hotkey_enabled", True))
            opt["hotkey_enabled"] = on
            save_cfg(self.cfg)
            try:
                self._apply_options()
            except Exception as exc:
                _swallow('vstart_clone._gear_launch', exc)
            try:
                self._toast_hint("热键已%s" % ("启用" if on else "禁用"), 1600)
            except Exception as exc:
                _swallow('vstart_clone._gear_launch', exc)
            self._render()
            return
        if not security.require_folder_pwd(self, link):
            return
        entry = {"name": str(g.get("title") or ""), "path": link,
                 "icon": g.get("icon") or "", "param": g.get("param") or "",
                 "workdir": g.get("start") or ""}
        err = launch_entry(entry, opt)
        if err:
            if link.startswith("#"):
                messagebox.showwarning(g.get("title") or "快捷方式", err, parent=self)
            else:
                messagebox.showerror(
                    "MStart", "执行「%s」失败：\n%s" % (g.get("title") or link, err),
                    parent=self)
            return
        if opt.get("sound_effect"):
            try:
                self._sound("start")
            except Exception as exc:
                _swallow('vstart_clone._gear_launch', exc)
        st = self.cfg.setdefault("stats", {"run_count": 0, "click_count": 0})
        st["run_count"] = int(st.get("run_count", 0)) + 1
        self._save_soon()          # 计数写盘防抖合并，连点几个也只写一次
        if g.get("minimize"):
            self.after(120, self._minimize)

    # ---------- 左上齿轮：设置最近使用按钮 / 修改快捷方式 / 天气浮层 ----------
    GEAR_PALETTE = ["#000000", "#FFFFFF", "#FF0000", "#FFCC00", "#00CC00",
                    "#00CCCC", "#0000FF", "#CC00CC", "#FF66CC", "#808080"]

    def _gear(self) -> dict:
        g = self.cfg.get("gear")
        if not isinstance(g, dict):
            g = json.loads(json.dumps(DEFAULT["gear"]))
            self.cfg["gear"] = g
        for k, v in DEFAULT["gear"].items():
            g.setdefault(k, v)
        return g

    def _dlg_gear_settings(self) -> None:
        """原版「设置最近使用按钮」：自定义的快捷方式 / 实时天气预报。"""
        g = self._gear()
        d = tk.Toplevel(self)
        d.title("设置最近使用按钮")
        d.transient(self)
        d.resizable(False, False)
        d.geometry(f"418x300+{max(8, self.winfo_rootx() - 430)}+{self.winfo_rooty() + 30}")

        mode = tk.StringVar(value=g.get("mode") or "shortcut")
        fnt = ("Microsoft YaHei", 9)
        top = tk.Frame(d)
        top.pack(fill="x", padx=26, pady=(20, 4))
        tk.Radiobutton(top, text="自定义的快捷方式", variable=mode, value="shortcut",
                       font=fnt, anchor="w").pack(anchor="w")
        tk.Button(top, text="修改(S)", width=10,
                  command=self._dlg_gear_shortcut).pack(anchor="w", padx=26, pady=(3, 8))
        tk.Radiobutton(top, text="实时天气预报", variable=mode, value="weather",
                       font=fnt, anchor="w").pack(anchor="w")

        box = tk.Frame(d, highlightbackground="#b8b8b8", highlightthickness=1)
        box.pack(fill="x", padx=44, pady=(8, 0), ipady=10)
        line = tk.Frame(box)
        line.pack(anchor="w", padx=10, pady=(4, 6))
        tk.Label(line, text="城市：", font=fnt).pack(side="left")
        provs, foreign = self._weather_provinces()
        prov_names = [p for p, _ in provs] + (["国外"] if foreign else [])
        prov_var = tk.StringVar(value=g.get("prov") or (prov_names[0] if prov_names else ""))
        city_var = tk.StringVar(value=g.get("city") or "")
        prov_cb = ttk.Combobox(line, textvariable=prov_var, values=prov_names, width=11, state="readonly")
        prov_cb.pack(side="left")
        city_cb = ttk.Combobox(line, textvariable=city_var, width=11, state="readonly")
        city_cb.pack(side="left", padx=(6, 0))

        def fill_cities(*_a):
            names = [c[0] for c in self._weather_cities(prov_var.get(), provs, foreign)]
            city_cb.configure(values=names)
            if names and city_var.get() not in names:
                city_var.set(names[0])

        prov_cb.bind("<<ComboboxSelected>>", fill_cities)
        fill_cities()
        if g.get("city"):
            city_var.set(g["city"])

        alert = tk.BooleanVar(value=bool(g.get("alert_rain_snow", True)))
        row2 = tk.Frame(box)
        row2.pack(anchor="w", padx=10)
        tk.Checkbutton(row2, text='对未来的“雨冰雪”天气进行提醒', variable=alert,
                       font=fnt, anchor="w").pack(anchor="w", padx=18)

        def ok():
            g["mode"] = mode.get()
            g["prov"] = prov_var.get()
            g["city"] = city_var.get()
            g["alert_rain_snow"] = bool(alert.get())
            self.cfg["gear"] = g
            save_cfg(self.cfg)
            d.destroy()
            self._gear_weather_forget()
            self._render()

        bar = tk.Frame(d)
        bar.pack(side="bottom", fill="x", pady=12, padx=20)
        tk.Button(bar, text="取消", width=10, command=d.destroy).pack(side="right")
        tk.Button(bar, text="确定", width=10, command=ok).pack(side="right", padx=(0, 8))
        d.grab_set()

    GEAR_SYS_PATHS = [("%systempath%", "系统目录"), ("%windir%", "Windows 目录"),
                      ("%programfiles%", "程序目录"), ("%appdata%", "应用数据"),
                      ("%temp%", "临时目录"), ("%userprofile%", "用户目录")]
    GEAR_SPECIAL_PARAMS = ["/min", "/max", "/wait", "/hide", "/c", "/k",
                           "-silent", "-nosplash", "-tray"]

    def _gear_icon_image(self, value: str):
        """把 icon 字段（#VStart、#System 前缀、绝对路径）读成预览图。"""
        raw = (value or "").strip()
        cands = []
        if raw.startswith("#"):
            name = raw[1:].strip()
            if name.lower().startswith("system\\"):
                base = name.split("\\", 1)[1]
                cands = [ICONS / f"System_{base}.png", ICONS / f"System_{base}.ico"]
                orig = app_paths.original_dir()
                if orig is not None:
                    cands.append(Path(orig) / "Icons" / "System" / (base + ".ico"))
            else:
                cands = [ICONS / f"Small_{name}.png", ICONS / f"{name}.png",
                         ICONS / f"{name}.ico"]
        elif raw:
            cands.append(Path(raw))
        for p in cands:
            try:
                if p.exists():
                    im = Image.open(p).convert("RGBA").resize((32, 32), Image.LANCZOS)
                    return ImageTk.PhotoImage(im)
            except Exception:
                continue
        return None

    def _dlg_gear_shortcut(self) -> None:
        """原版「修改快捷方式」：图标预览 + 链接区 转换/添加批/浏览目录/浏览文件/系统功能。"""
        g = self._gear()
        d = tk.Toplevel(self)
        d.title("修改快捷方式")
        d.transient(self)
        d.resizable(False, False)
        d.geometry(f"398x448+{max(8, self.winfo_rootx() - 418)}+{self.winfo_rooty() + 20}")

        nb = ttk.Notebook(d)
        nb.pack(fill="both", expand=True, padx=8, pady=(8, 0))
        p1 = tk.Frame(nb)
        nb.add(p1, text="常规")
        p2 = tk.Frame(nb)
        nb.add(p2, text="备注")

        fnt = ("Microsoft YaHei", 9)
        small = ("Microsoft YaHei", 8)
        title = tk.StringVar(value=g.get("title", ""))
        link = tk.StringVar(value=g.get("link", ""))
        icon = tk.StringVar(value=g.get("icon", ""))
        param = tk.StringVar(value=g.get("param", ""))
        start = tk.StringVar(value=g.get("start", ""))
        hkey = tk.StringVar(value=g.get("hotkey", ""))
        mini = tk.BooleanVar(value=bool(g.get("minimize")))
        color = {"hex": f"#{int(g.get('color') or 0):06X}"}

        # ---- 头部：左侧图标预览 + 标题 / 链接按钮排 ----
        head = tk.Frame(p1)
        head.pack(fill="x", padx=10, pady=(10, 0))

        box = tk.Frame(head, width=68, height=68, relief="solid", bd=1, bg="#eef4fb")
        box.pack(side="left", padx=(0, 8), anchor="n")
        box.pack_propagate(False)
        prev = tk.Label(box, bg="#eef4fb", text="", font=small)
        prev.pack(expand=True)

        col = tk.Frame(head)
        col.pack(side="left", fill="x", expand=True)
        r = tk.Frame(col)
        r.pack(fill="x")
        tk.Label(r, text="标题：", font=fnt).pack(side="left")
        ttk.Combobox(r, textvariable=title, width=26,
                     values=["启用/禁用热键", "最近使用", "打开程序", "系统功能",
                             "回收站"]).pack(side="left", fill="x", expand=True)

        r = tk.Frame(col)
        r.pack(fill="x", pady=(6, 0))
        tk.Label(r, text="链 接：", font=fnt).pack(side="left")
        rb = {"btn": None}

        def pop_menu(widget, items, setter):
            m = tk.Menu(d, tearoff=0)
            for label, val in items:
                m.add_command(label=f"{label}    {val}",
                              command=lambda v=val: setter(v))
            m.tk_popup(widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height())

        def apply_syslink(item):
            link.set(item.get("target", ""))
            title.set(item.get("name", ""))
            icon.set(item.get("icon", ""))
            refresh_prev()

        def pop_syslink():
            """系统功能选择窗：左分类、右条目，双击或确定填入链接/标题/图标。"""
            data = []
            try:
                data = syslinks.groups()
            except Exception:
                data = []
            win = tk.Toplevel(d)
            win.title("系统功能")
            win.transient(d)
            win.resizable(False, False)
            win.geometry(f"430x270+{d.winfo_rootx() + 30}+{d.winfo_rooty() + 60}")
            body = tk.Frame(win)
            body.pack(fill="both", expand=True, padx=10, pady=(10, 0))
            left = tk.Listbox(body, width=13, height=12, font=fnt, exportselection=False)
            left.pack(side="left", fill="y")
            right = tk.Listbox(body, width=30, height=12, font=fnt, exportselection=False)
            right.pack(side="left", fill="both", expand=True, padx=(8, 0))
            for gname, _items in data:
                left.insert("end", gname)
            if not data:
                right.insert("end", "（没有可用的系统功能）")
            cur = {"items": [], "idx": -1}

            def show_group(idx=None):
                if idx is None:
                    sel = left.curselection()
                    idx = sel[0] if sel else 0
                if not data:
                    return
                cur["idx"] = idx
                right.delete(0, "end")
                cur["items"] = data[idx][1]
                for it in cur["items"]:
                    right.insert("end", it.get("name", ""))

            left.bind("<<ListboxSelect>>", lambda _e: show_group())
            if data:
                left.selection_clear(0, "end")
                left.selection_set(0)
                left.activate(0)
                show_group(0)

            def take(_e=None):
                sel = right.curselection()
                if not sel or not cur["items"]:
                    return
                apply_syslink(cur["items"][sel[0]])
                win.destroy()

            right.bind("<Double-Button-1>", take)
            bar = tk.Frame(win)
            bar.pack(fill="x", pady=8, padx=10)
            tk.Button(bar, text="取消", width=8, command=win.destroy).pack(side="right")
            tk.Button(bar, text="确定", width=8, command=take).pack(side="right", padx=(0, 6))
            win.grab_set()
            right.focus_set()
            win.bind("<Escape>", lambda _e: win.destroy())


        def do_convert():
            v = link.get().strip().strip('"')
            if not v:
                return
            win = os.environ.get("SystemRoot", r"C:\Windows")
            pf = os.environ.get("ProgramFiles", r"C:\Program Files")
            low = v.lower()
            if low.startswith(win.lower() + "\\"):
                v = "%windir%" + v[len(win):]
            elif low.startswith(pf.lower() + "\\"):
                v = "%programfiles%" + v[len(pf):]
            link.set(v)

        def do_batch():
            got = filedialog.askopenfilenames(parent=d, title="批量选择程序")
            if not got:
                return
            got = list(got)
            link.set(got[0])
            if not title.get().strip():
                title.set(Path(got[0]).stem)
            refresh_prev()
            if len(got) > 1:
                messagebox.showinfo(
                    "添加批",
                    f"已填入第 1 个，共选中 {len(got)} 个。\n"
                    "其余程序请用列表空白处右键「添加程序」批量加入栏目。",
                    parent=d)

        def pick_dir():
            got = filedialog.askdirectory(parent=d, title="选择目录")
            if got:
                link.set(os.path.normpath(got))
                if not title.get().strip():
                    title.set(Path(got).name)

        def pick_file():
            got = filedialog.askopenfilename(parent=d, title="选择程序",
                                            filetypes=[("程序", "*.exe *.lnk *.bat *.cmd"),
                                                       ("所有文件", "*.*")])
            if got:
                link.set(os.path.normpath(got))
                if not title.get().strip():
                    title.set(Path(got).stem)
                refresh_prev()

        b = tk.Button(r, text="转换", width=5, font=small, command=do_convert)
        b.pack(side="left", padx=(4, 2))
        tk.Button(r, text="添加批", width=6, font=small,
                  command=do_batch).pack(side="left", padx=2)
        tk.Button(r, text="📂", width=2, font=small, command=pick_dir).pack(side="left")
        tk.Button(r, text="📄", width=2, font=small, command=pick_file).pack(side="left", padx=2)
        b = tk.Button(r, text="⚙", width=2, font=small, command=pop_syslink)
        b.pack(side="left")
        rb["btn"] = b

        tk.Entry(p1, textvariable=link, font=fnt).pack(fill="x", padx=(86, 10), pady=(3, 6))

        def refresh_prev(*_a):
            try:
                img = self._gear_icon_image(icon.get())
            except Exception:
                img = None
            if img is not None:
                prev.configure(image=img, text="")
                prev.image = img
            else:
                prev.configure(image="", text="无图标")
                prev.image = None

        def lab(parent, text, w=6):
            tk.Label(parent, text=text, font=fnt, width=w, anchor="e").pack(side="left")

        # ---- 图标 ----
        r = tk.Frame(p1)
        r.pack(fill="x", padx=10, pady=2)
        lab(r, "图 标：")
        tk.Entry(r, textvariable=icon, font=fnt).pack(side="left", fill="x", expand=True)

        def pick_icon():
            got = filedialog.askopenfilename(
                parent=d, title="选择图标",
                filetypes=[("图标", "*.ico *.png *.bmp"), ("所有文件", "*.*")])
            if got:
                icon.set(got)
                refresh_prev()

        tk.Button(r, text="🖼", width=2, font=small,
                  command=pick_icon).pack(side="left", padx=(3, 0))

        # ---- 颜色 ----
        r = tk.Frame(p1)
        r.pack(fill="x", padx=10, pady=4)
        lab(r, "颜 色：")
        swatch = tk.Label(r, width=3, bg=color["hex"], relief="solid", bd=1)

        def set_color(h):
            color["hex"] = h
            swatch.configure(bg=h)

        swatch.pack(side="left", padx=(0, 6))
        for h in self.GEAR_PALETTE:
            bx = tk.Frame(r, width=14, height=14, bg=h, relief="solid", bd=1, cursor="hand2")
            bx.pack(side="left", padx=1)
            bx.bind("<Button-1>", lambda _e, hh=h: set_color(hh))

        def_color = tk.BooleanVar(value=False)
        all_color = tk.BooleanVar(value=False)
        r = tk.Frame(p1)
        r.pack(fill="x", padx=(86, 10), pady=(0, 6))
        tk.Checkbutton(r, text="设为默认色", variable=def_color, font=fnt).pack(side="left")
        tk.Checkbutton(r, text="应用到本栏目所有快捷方式", variable=all_color,
                       font=small).pack(side="left", padx=8)

        # ---- 参数 / 起始 / 热键 ----
        r = tk.Frame(p1)
        r.pack(fill="x", padx=10, pady=2)
        lab(r, "参 数：")
        tk.Entry(r, textvariable=param, font=fnt).pack(side="left", fill="x", expand=True)
        b = tk.Button(r, text="⚙", width=2, font=small,
                      command=lambda w=b: pop_menu(
                          w, [(p, p) for p in self.GEAR_SPECIAL_PARAMS], param.set))
        b.pack(side="left", padx=(3, 0))

        r = tk.Frame(p1)
        r.pack(fill="x", padx=10, pady=2)
        lab(r, "起 始：")
        tk.Entry(r, textvariable=start, font=fnt).pack(side="left", fill="x", expand=True)
        b = tk.Button(r, text="⚙", width=2, font=small,
                      command=lambda w=b: pop_menu(w, self.GEAR_SYS_PATHS, start.set))
        b.pack(side="left", padx=(3, 0))

        r = tk.Frame(p1)
        r.pack(fill="x", padx=10, pady=2)
        lab(r, "热 键：")
        tk.Entry(r, textvariable=hkey, font=fnt).pack(side="left", fill="x", expand=True)

        r = tk.Frame(p1)
        r.pack(fill="x", padx=14, pady=(10, 0))
        tk.Checkbutton(r, text="运行后最小化 MStart", variable=mini,
                       font=fnt).pack(anchor="w")

        refresh_prev()
        icon.trace_add("write", refresh_prev)

        # ---- 备注页 ----
        tk.Label(p2, text="备注：", font=fnt).pack(anchor="w", padx=10, pady=(10, 2))
        txt = tk.Text(p2, height=12, width=52, font=fnt)
        txt.pack(fill="both", expand=True, padx=10, pady=(0, 8))
        txt.insert("1.0", g.get("note", ""))

        def ok():
            g["title"] = title.get().strip()
            g["link"] = link.get().strip()
            g["icon"] = icon.get().strip()
            g["param"] = param.get()
            g["start"] = start.get()
            g["hotkey"] = hkey.get()
            g["minimize"] = bool(mini.get())
            g["note"] = txt.get("1.0", "end").rstrip("\n")
            try:
                g["color"] = int(color["hex"].lstrip("#"), 16)
            except Exception:
                g["color"] = 0
            self.cfg["gear"] = g
            save_cfg(self.cfg)
            d.destroy()
            # 标题/图标/颜色都改过了，主界面要跟着变，不然看着像没保存
            self._gear_weather_forget()
            self._render()

        bar = tk.Frame(d)
        bar.pack(side="bottom", fill="x", pady=8, padx=14)
        tk.Button(bar, text="取消", width=9, command=d.destroy).pack(side="right")
        tk.Button(bar, text="确定", width=9, command=ok).pack(side="right", padx=(0, 8))
        d.grab_set()
        if os.environ.get("VSTART_GEAR_TEST") == "sysmenu":
            d.after(900, pop_syslink)

    @staticmethod
    def _weather_cities_file() -> Path:
        meipass = Path(getattr(sys, "_MEIPASS", APP_DIR))
        for p in (APP_DIR / "plugins" / "cities.json",
                  meipass / "plugins" / "cities.json",
                  Path(__file__).resolve().parent / "plugins" / "cities.json"):
            if p.exists():
                return p
        return APP_DIR / "plugins" / "cities.json"

    def _weather_provinces(self):
        try:
            data = json.loads(self._weather_cities_file().read_text(encoding="utf-8"))
        except Exception:
            return [("吉林省", [("吉林", 43.8509, 126.5603)])], []
        provs = []
        for item in data.get("provinces") or []:
            cities = [(c[0], c[1], c[2]) for c in (item.get("cities") or []) if len(c) >= 3]
            if cities:
                provs.append((item.get("p") or "", cities))
        foreign = [(c[0], c[1], c[2]) for c in (data.get("foreign") or []) if len(c) >= 3]
        return provs, foreign

    @staticmethod
    def _weather_cities(prov, provs, foreign):
        if prov == "国外":
            return foreign
        for name, cities in provs:
            if name == prov:
                return cities
        return provs[0][1] if provs else []

    def _weather_coords(self) -> tuple[float, float]:
        g = self._gear()
        provs, foreign = self._weather_provinces()
        city = g.get("city") or "吉林"
        for it in self._weather_cities(g.get("prov") or "", provs, foreign):
            if it[0] == city:
                return it[1], it[2]
        for _p, cities in provs:
            for it in cities:
                if it[0] == city:
                    return it[1], it[2]
        return 43.8509, 126.5603

    # 蒲福风级（m/s 上限）与风向中文
    BEAUFORT = [(0.2, 0, "无风"), (1.5, 1, "软风"), (3.3, 2, "轻风"), (5.4, 3, "微风"),
                (7.9, 4, "和风"), (10.7, 5, "清风"), (13.8, 6, "强风"), (17.1, 7, "疾风"),
                (20.7, 8, "大风"), (24.4, 9, "烈风"), (28.4, 10, "狂风"), (32.6, 11, "暴风")]
    WIND_DIRS = ["北", "东北", "东", "东南", "南", "西南", "西", "西北"]

    @classmethod
    def _wind_level(cls, speed) -> tuple[int, str]:
        """m/s → (风级, 名称)。"""
        if not isinstance(speed, (int, float)):
            return -1, ""
        for limit, level, name in cls.BEAUFORT:
            if speed <= limit:
                return level, name
        return 12, "飓风"

    @classmethod
    def _wind_dir(cls, deg) -> str:
        if not isinstance(deg, (int, float)):
            return ""
        return cls.WIND_DIRS[int((deg + 22.5) // 45) % 8] + "风"

    WMO_TEXT = {
        0: "晴", 1: "晴间多云", 2: "多云", 3: "阴",
        45: "雾", 48: "雾凇",
        51: "毛毛雨", 53: "毛毛雨", 55: "毛毛雨",
        56: "冻毛毛雨", 57: "冻毛毛雨",
        61: "小雨", 63: "中雨", 65: "大雨",
        66: "冻雨", 67: "冻雨",
        71: "小雪", 73: "中雪", 75: "大雪", 77: "雪粒",
        80: "阵雨", 81: "阵雨", 82: "强阵雨",
        85: "阵雪", 86: "阵雪",
        95: "雷阵雨", 96: "雷阵雨伴冰雹", 99: "雷阵雨伴冰雹",
    }

    def _weather_cache_path(self) -> Path:
        return CONFIG_DIR / "weather_cache.json"

    def _weather_read_cache(self) -> dict | None:
        try:
            d = json.loads(self._weather_cache_path().read_text(encoding="utf-8"))
            return d if isinstance(d, dict) and d.get("daily") else None
        except Exception:
            return None

    def _weather_write_cache(self, data: dict) -> None:
        try:
            self._weather_cache_path().write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        except Exception as exc:
            _swallow('vstart_clone._weather_write_cache', exc)

    def _weather_fetch_async(self, force: bool = False) -> None:
        """后台拉一次天气写缓存；失败就用旧缓存，不打扰用户。

        默认 10 分钟内不再请求：否则每次显示浮层都会写新缓存，
        浮层轮询到时间戳变化就重绘，形成“闪个不停”的死循环。
        """
        if getattr(self, "_wfetch_busy", False):
            return
        if not force:
            cache = self._weather_read_cache()
            try:
                if cache and time.time() - float(cache.get("ts") or 0) < 600:
                    return
            except Exception as exc:
                _swallow('vstart_clone._weather_fetch_async', exc)
        self._wfetch_busy = True
        g = self._gear()
        city = g.get("city") or "吉林"
        lat, lon = self._weather_coords()

        def work():
            data = None
            try:
                url = ("https://api.open-meteo.com/v1/forecast"
                       f"?latitude={lat:.4f}&longitude={lon:.4f}"
                       "&current=temperature_2m,relative_humidity_2m,apparent_temperature,"
                       "weather_code,wind_speed_10m,wind_direction_10m,wind_gusts_10m"
                       "&daily=weather_code,temperature_2m_max,temperature_2m_min,sunrise,sunset"
                       "&wind_speed_10m_max&timezone=Asia%2FShanghai&forecast_days=4")
                req = urllib.request.Request(url, headers={"User-Agent": "MStart/1.0"})
                with urllib.request.urlopen(req, timeout=12) as r:
                    raw = json.loads(r.read().decode("utf-8"))
                cur = raw.get("current") or {}
                daily = raw.get("daily") or {}
                days = []
                for i, d0 in enumerate(daily.get("time") or []):
                    days.append({
                        "date": d0,
                        "code": (daily.get("weather_code") or [0] * 9)[i],
                        "max": (daily.get("temperature_2m_max") or [0] * 9)[i],
                        "min": (daily.get("temperature_2m_min") or [0] * 9)[i],
                        "wind": (daily.get("wind_speed_10m_max") or [0] * 9)[i],
                        "sunrise": (daily.get("sunrise") or [None] * 9)[i],
                        "sunset": (daily.get("sunset") or [None] * 9)[i],
                    })
                data = {"city": city, "prov": g.get("prov") or "", "lat": lat, "lon": lon,
                        "current": {"temp": cur.get("temperature_2m"),
                                    "feels": cur.get("apparent_temperature"),
                                    "humidity": cur.get("relative_humidity_2m"),
                                    "wind": cur.get("wind_speed_10m"),
                                    "wind_dir": cur.get("wind_direction_10m"),
                                    "wind_gusts": cur.get("wind_gusts_10m"),
                                    "code": cur.get("weather_code")},
                        "daily": days, "ts": time.time(), "pm25": None}
            except Exception:
                return
            # PM2.5（可选，失败就保持“未知”）
            try:
                aurl = ("https://air-quality-api.open-meteo.com/v1/air-quality"
                        f"?latitude={lat:.4f}&longitude={lon:.4f}&current=pm2_5")
                req = urllib.request.Request(aurl, headers={"User-Agent": "MStart/1.0"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    aq = json.loads(r.read().decode("utf-8"))
                data["pm25"] = (aq.get("current") or {}).get("pm2_5")
            except Exception as exc:
                _swallow('vstart_clone.work', exc)
            self._weather_write_cache(data)
            self._wfetch_busy = False

        threading.Thread(target=work, daemon=True).start()

    def _weather_alerts(self, data: dict) -> list[str]:
        """极端天气提示：雨冰雪、大风、高温、严寒。"""
        g = self._gear()
        out: list[str] = []
        days = data.get("daily") or []
        names = ["今天", "明天", "后天", "大后天"]
        rainy = {56, 57, 61, 63, 65, 66, 67, 71, 73, 75, 77, 80, 81, 82, 85, 86, 95, 96, 99}
        for i, dy in enumerate(days[:3]):
            code = dy.get("code") or 0
            label = names[i] if i < len(names) else f"{i}天后"
            if code in rainy:
                kind = "雪" if code in (71, 73, 75, 77, 85, 86) else ("冻雨" if code in (56, 57, 66, 67) else "雨")
                if kind == "雨" and not g.get("alert_rain_snow", True):
                    continue
                out.append(f"{label}{self.WMO_TEXT.get(code, kind)}")
                continue
            mx = dy.get("max")
            mn = dy.get("min")
            if mx is not None and mx >= 35:
                out.append(f"{label}高温 {mx:.0f}℃")
            elif mn is not None and mn <= -15:
                out.append(f"{label}严寒 {mn:.0f}℃")
            elif (dy.get("wind") or 0) >= 10.8:
                out.append(f"{label}大风 {(dy.get('wind') or 0):.0f}m/s")
        return out[:3]

    def _gear_weather_show(self) -> None:
        """鼠标停在左上齿轮上，弹出半透明天气选项卡。"""
        self._wtip_pending = None
        if self._gear().get("mode") != "weather":
            return
        if getattr(self, "_wtip", None) is not None:
            return
        data = self._weather_read_cache()
        self._weather_fetch_async()

        win = tk.Toplevel(self)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        try:
            win.attributes("-alpha", 0.50)
        except Exception as exc:
            _swallow('vstart_clone._gear_weather_show', exc)
        bg = "#0b0d10"          # 深色半透明底：透出壁纸的同时白字看得清
        win.configure(bg=bg)
        outer = tk.Frame(win, bg=bg, highlightbackground="#ffffff", highlightthickness=1)
        outer.pack(fill="both", expand=True)
        body = tk.Frame(outer, bg=bg, padx=8, pady=4)
        body.pack(fill="both", expand=True)

        # 右上角小按钮
        tools = tk.Frame(body, bg=bg)
        tools.pack(fill="x", anchor="ne")
        for text, cmd in (("更多", lambda: self._launch_plugin_by_key("weather")),
                          ("设置", self._dlg_gear_settings),
                          ("刷新", lambda: (self._weather_fetch_async(force=True), self._gear_weather_repaint()))):
            lb = tk.Label(tools, text=text, bg=bg, fg="#c8d4e2", font=("Microsoft YaHei", 8), cursor="hand2")
            lb.pack(side="right", padx=3)
            lb.bind("<Button-1>", lambda _e, c=cmd: c())

        alerts = self._weather_alerts(data) if data else []
        if alerts:
            bar = tk.Frame(body, bg=bg)
            bar.pack(fill="x", pady=(1, 2))
            tk.Frame(bar, bg="#ff4b3e", width=3).pack(side="left", fill="y")
            tk.Label(bar, text="⚠ " + " · ".join(alerts), bg=bg, fg="#ff4b3e",
                     font=("Microsoft YaHei", 9, "bold"), anchor="w", padx=5, pady=1
                     ).pack(side="left", fill="x", expand=True)

        city = (data or {}).get("city") or self._gear().get("city") or "吉林"
        head = tk.Frame(body, bg=bg)
        head.pack(fill="x")
        tk.Label(head, text=city, bg=bg, fg="#ffffff",
                 font=("Microsoft YaHei", 19, "bold"), anchor="w").pack(side="left")
        if data:
            desc0 = self.WMO_TEXT.get((data.get("current") or {}).get("code") or 0, "")
            if desc0:
                tk.Label(head, text=desc0, bg=bg, fg="#ffffff",
                         font=("Microsoft YaHei", 10), anchor="s").pack(side="left", padx=(8, 0), pady=(0, 3))

        if not data:
            tk.Label(body, text="正在读取天气…", bg=bg, fg="#ffffff",
                     font=("Microsoft YaHei", 10), anchor="w").pack(fill="x", pady=(1, 2))
        else:
            cur = data.get("current") or {}
            today = (data.get("daily") or [{}])[0]
            # 温度行：当前大字 + 最高/最低小字
            trow = tk.Frame(body, bg=bg)
            trow.pack(fill="x", pady=(0, 0))
            t = cur.get("temp")
            mx, mn = today.get("max"), today.get("min")
            tk.Label(trow, text=(f"{t:.0f}℃" if isinstance(t, (int, float)) else "--"),
                     bg=bg, fg="#ffffff", font=("Microsoft YaHei", 15, "bold"),
                     anchor="w").pack(side="left")
            if isinstance(mx, (int, float)) and isinstance(mn, (int, float)):
                tk.Label(trow, text=f"{mn:.0f}℃ ~ {mx:.0f}℃", bg=bg, fg="#d3dbe4",
                         font=("Microsoft YaHei", 9), anchor="s").pack(side="left", padx=(8, 0), pady=(0, 2))

            # 信息行：湿度 · PM2.5（紧凑一行）
            pm = data.get("pm25")
            pm_txt = f"{pm:.0f}" if isinstance(pm, (int, float)) else "未知"
            hum = cur.get("humidity")
            hum_txt = f"{hum:.0f}%" if isinstance(hum, (int, float)) else "未知"
            tk.Label(body, text=f"湿度 {hum_txt}   ·   PM2.5 {pm_txt}", bg=bg, fg="#ffffff",
                     font=("Microsoft YaHei", 10), anchor="w").pack(fill="x", pady=(0, 0))

            # 风级：m/s 按蒲福表换算成“几级 + 名称”，再带风向
            wspd = cur.get("wind")
            wlv, wname = self._wind_level(wspd)
            if wlv >= 0:
                wdir = self._wind_dir(cur.get("wind_dir"))
                gust = cur.get("wind_gusts")
                wtxt = f"风 {wlv}级 {wname}"
                if wdir:
                    wtxt += f" {wdir}"
                wtxt += f" {wspd:.1f}m/s"
                if isinstance(gust, (int, float)) and gust > wspd + 1:
                    wtxt += f"（阵风 {gust:.1f}）"
                tk.Label(body, text=wtxt, bg=bg, fg="#ffffff",
                         font=("Microsoft YaHei", 10), anchor="w").pack(fill="x", pady=(0, 0))

            # 日出 / 日落（open-meteo 给的是 2026-12-11T07:05 形式，只取时分）
            def _hm(v):
                s = str(v or "")
                return s.split("T", 1)[1][:5] if "T" in s else s

            sr, ss = _hm(today.get("sunrise")), _hm(today.get("sunset"))
            if sr or ss:
                tk.Label(body, text=f"☀ {sr or '--'}    ☾ {ss or '--'}", bg=bg, fg="#ffffff",
                         font=("Microsoft YaHei", 10), anchor="w").pack(fill="x", pady=(0, 1))

        tk.Frame(body, bg="#8a8a8a", height=1).pack(fill="x", pady=(1, 2))
        days_row = tk.Frame(body, bg=bg)
        days_row.pack(fill="x")
        names = ["今天", "明天", "后天"]
        for i in range(3):
            col = tk.Frame(days_row, bg=bg)
            col.pack(side="left", expand=True, fill="x")
            dy = (data.get("daily") or [])[i] if data and i < len(data.get("daily") or []) else {}
            tk.Label(col, text=names[i], bg=bg, fg="#d3dbe4",
                     font=("Microsoft YaHei", 9)).pack()
            if dy:
                mx2, mn2 = dy.get("max"), dy.get("min")
                s = "--"
                if isinstance(mx2, (int, float)) and isinstance(mn2, (int, float)):
                    s = f"{mn2:.0f}~{mx2:.0f}℃"
                tk.Label(col, text=s, bg=bg, fg="#ffffff",
                         font=("Microsoft YaHei", 9, "bold")).pack()

        win.update_idletasks()
        ww, wh = win.winfo_reqwidth(), win.winfo_reqheight()
        gx = self.winfo_rootx()
        gy = self.winfo_rooty() + 42
        px = gx - ww - 6
        if px < 6:
            px = gx + self.winfo_width() + 6
        win.geometry(f"{ww}x{wh}+{px}+{max(6, gy)}")
        self._wtip = win
        self._wtip_data_ts = (data or {}).get("ts")
        self._wtip_tick()

    def _gear_weather_repaint(self) -> None:
        if getattr(self, "_wtip", None) is not None:
            try:
                self._wtip.destroy()
            except Exception as exc:
                _swallow('vstart_clone._gear_weather_repaint', exc)
            self._wtip = None
        self.after(200, self._gear_weather_show)

    def _gear_weather_forget(self) -> None:
        for attr in ("_wtip_pending", "_wtip_after"):
            h = getattr(self, attr, None)
            if h is not None:
                try:
                    self.after_cancel(h)
                except Exception as exc:
                    _swallow('vstart_clone._gear_weather_forget', exc)
                setattr(self, attr, None)
        win = getattr(self, "_wtip", None)
        if win is not None:
            try:
                win.destroy()
            except Exception as exc:
                _swallow('vstart_clone._gear_weather_forget', exc)
            self._wtip = None

    def _wtip_tick(self) -> None:
        """指针离开齿轮和浮层就收起（比 Motion 判断稳）。"""
        win = getattr(self, "_wtip", None)
        if win is None:
            return
        try:
            px, py = self.winfo_pointerxy()
            gx, gy = self.winfo_rootx(), self.winfo_rooty()
            in_gear = gx + 2 <= px <= gx + 42 and gy + 40 <= py <= gy + 70
            in_tip = (win.winfo_rootx() <= px <= win.winfo_rootx() + win.winfo_width()
                      and win.winfo_rooty() <= py <= win.winfo_rooty() + win.winfo_height())
        except Exception:
            in_gear = in_tip = False
        if not (in_gear or in_tip):
            self._gear_weather_forget()
            return
        # 后台取到新数据后自动重绘一次
        try:
            cur = self._weather_read_cache()
            if cur and cur.get("ts") and cur.get("ts") != getattr(self, "_wtip_data_ts", None):
                self._wtip_data_ts = cur.get("ts")
                self._gear_weather_repaint()
                return
        except Exception as exc:
            _swallow('vstart_clone._wtip_tick', exc)
        self._wtip_after = self.after(180, self._wtip_tick)

    def _launch_plugin_by_key(self, key: str) -> None:
        for p in self._plugins():
            if p.key == key:
                self._launch_plugin(p)
                return

    def _toggle_lock_recent(self) -> None:
        opt = self.cfg["options"]
        opt["lock_recent"] = not opt.get("lock_recent", False)
        save_cfg(self.cfg)

    def _clear_recent(self) -> None:
        self.cfg["recent"] = {"title": "", "path": "", "icon": "", "page": -1, "cat": -1, "idx": -1}
        save_cfg(self.cfg)
        self._render()

    def _launch_recent(self) -> None:
        rec = self.cfg.get("recent") or {}
        if not (rec.get("path") or rec.get("title")):
            messagebox.showinfo("最近使用", "还没有启动过任何项目。\n启动一个项目后，它会出现在这个按钮上。",
                                parent=self)
            return
        entry = {"name": rec.get("title", ""), "path": rec.get("path", ""),
                 "icon": rec.get("icon", "")}
        if not security.require_folder_pwd(self, str(entry["path"])):
            return
        err = launch_entry(entry)
        if err:
            messagebox.showerror("MStart", f"启动失败：\n{err}", parent=self)
            return
        st = self.cfg.setdefault("stats", {"run_count": 0, "click_count": 0})
        st["run_count"] = int(st.get("run_count", 0)) + 1
        self._save_soon()          # 计数写盘防抖合并，连点几个也只写一次

    def _sound(self, kind: str = "start") -> None:
        """播一声：start = 启动程序，change = 切换分页/栏目。受「允许声音效果」控制。"""
        opt = self.cfg.get("options", {})
        if not opt.get("sound_effect"):
            return
        start_name, change_name = _sound_pair(opt.get("sound_file"))
        play_effect(start_name if kind == "start" else change_name)

    @staticmethod
    def _sort_cat(cat: dict) -> None:
        """按点击次数降序排（原版「按使用频率调整次序」）；clicks 可能是脏字符串。"""
        def _ck(a):
            try:
                return int(str(a.get("clicks", "0")).replace(",", "").strip() or 0)
            except Exception:
                return 0
        try:
            cat["entries"].sort(key=_ck, reverse=True)
        except Exception as exc:
            _swallow('vstart_clone._sort_cat', exc)

    def _check_volumes(self):
        """手动检查所有条目的路径：补记卷信息、找回被换盘符的、报缺盘的。

        只在用户点这个按钮时执行，启动时不做任何扫描。
        """
        entries = []
        for page in self.cfg.get("pages", []):
            for cat in page.get("cats", []):
                for ent in cat.get("entries", []):
                    entries.append(ent)

        ok = recorded = 0
        fixable: list[tuple[dict, str]] = []
        missing: list[dict] = []
        noinfo: list[dict] = []
        for ent in entries:
            p = (ent.get("path") or "").strip()
            if not p or not os.path.isabs(p) or p.startswith(("#", ">")):
                continue
            low = p.lower()
            if low.startswith(("http://", "https://", "www.", "ftp://", "shell:")):
                continue
            if os.path.exists(p):
                ok += 1
                if pathres.attach(ent):
                    recorded += 1
                continue
            if ent.get("vol_serial"):
                got = pathres.locate(ent, p)
                if got:
                    fixable.append((ent, got))
                else:
                    missing.append(ent)
            else:
                noinfo.append(ent)

        if not (fixable or missing or noinfo):
            if recorded:
                self.save()
            messagebox.showinfo("检查路径",
                                f"共检查 {ok} 个路径，全部正常。"
                                + (f"\n其中 {recorded} 个刚记录了 U 盘卷信息。" if recorded else ""),
                                parent=self)
            return

        lines = [f"检查了 {ok + len(fixable) + len(missing) + len(noinfo)} 个路径：",
                 f"· 正常 {ok} 个" + (f"（新记录卷信息 {recorded} 个）" if recorded else ""),
                 f"· 可修复 {len(fixable)} 个（换了盘符，能找回来）",
                 f"· 缺盘/已移动 {len(missing)} 个",
                 f"· 无卷信息且找不到 {len(noinfo)} 个", ""]

        def brief(lst, n=6):
            names = [str(e.get("name") or e.get("path")) for e in lst[:n]]
            more = "" if len(lst) <= n else f" 等 {len(lst)} 项"
            return "、".join(names) + more

        if fixable:
            lines.append("可修复：" + brief([e for e, _ in fixable]))
        if missing:
            lines.append("缺盘/已移动：" + brief(missing))
        if noinfo:
            lines.append("找不到（未记录卷，可能盘符变了或文件被删）：" + brief(noinfo))
        lines.append("")
        lines.append("要把「可修复」的路径改到现在的盘符吗？")
        if fixable and messagebox.askyesno("检查路径", "\n".join(lines), parent=self):
            for ent, got in fixable:
                ent["path"] = got
                pathres.attach(ent)
            self.save()
            self._render()
            messagebox.showinfo("检查路径", f"已修复 {len(fixable)} 个路径。", parent=self)
        else:
            if recorded:
                self.save()
            messagebox.showinfo("检查路径", "\n".join(lines), parent=self)

    def _sort_all_by_freq(self) -> None:
        """按点击次数重排所有栏目（原版「按使用频率调整次序」）。"""
        for page in self.cfg.get("pages") or []:
            for cat in page.get("cats") or []:
                self._sort_cat(cat)

    def _do_launch(self, ref):
        ci, idx = ref
        try:
            cat = self._cur_page()["cats"][ci]
            e = cat["entries"][idx]
        except Exception:
            return
        opt = self.cfg["options"]
        # 启动锁定：锁住时任何入口都不允许启动程序（原版语义）
        if opt.get("lock_start"):
            messagebox.showinfo("启动锁定",
                                "已启用启动锁定，无法启动应用。\n请在主菜单取消“启动锁定”。", parent=self)
            self._render()
            return
        # 文件夹保护：受保护目录下的目标需要口令
        if not security.require_folder_pwd(self, str(e.get("path", ""))):
            return
        # 危险系统功能二次确认
        danger_names = {"关机", "重启", "注销", "休眠"}
        raw = str(e.get("path", ""))
        # 这些内置功能在 launch_entry 里自己会弹一次**更具体**的确认框
        # （关机/重启会连带列出前置任务，清垃圾会说明清哪些目录）。
        # 外层再问一遍只会变成连着点两个框，所以这里跳过。
        inner_confirm = {"#shutdown", "#reboot", "#restart",
                         "#cleanjunk", "#cleanup", "#cleantemp", "#cleansystem"}
        by_power_hook = raw.strip().lower() in inner_confirm
        if (opt.get("confirm_sys_danger", True) and not by_power_hook
                and (e.get("name") in danger_names
                     or any(k in raw.lower() for k in ("shutdown.exe", "setsuspendstate")))):
            if not messagebox.askyesno(
                    "确认", f"确定要执行“{e.get('name') or '该操作'}”吗？", parent=self):
                return
        # 1) 先启动目标（ShellExecuteW 同步开销极小），再处理统计与界面，缩短感知延迟。
        err = launch_entry(e, opt)
        if err:
            # 内置功能（#开头）失败时说的是事情本身，别套“启动失败”
            if str(e.get("path", "")).startswith("#"):
                messagebox.showwarning(e.get("name") or "提示", err, parent=self)
            else:
                messagebox.showerror("MStart", f"启动失败：\n{err}", parent=self)
            return
        if opt.get("sound_effect"):
            self._sound("start")
        # 原版 RunTimes/RunCount 统计 + 最近使用按钮
        self._bump_stats(run=1)
        self._set_recent(e, ref)
        # 原版条目里的 clicks 可能带尾逗号（如 "205,"），直接 int() 会失败并清零
        try:
            base = int(str(e.get("clicks", "0")).replace(",", "").strip() or 0)
        except (TypeError, ValueError):
            base = 0
        e["clicks"] = base + 1
        # 小程序顺序只认「栏目排序 / 小程序排序」里手动拖出来的结果，
        # 点击次数只做统计，不再自动重排（不然手动排好的位置会被冲乱）。
        # 2) 计数写盘延迟合并，避免每次点击都同步落盘拖慢启动。
        self._save_soon()          # 计数写盘防抖合并，连点几个也只写一次
        self._render()
        # 运行快捷方式后的窗口行为
        if opt.get("after_launch_hide"):
            self.after(120, self.withdraw)
        elif opt.get("after_launch_min"):
            self.after(120, self._minimize)

    # ---------- 导入导出 ----------
    def _import(self):
        p = filedialog.askopenfilename(filetypes=[("VStart 配置", "*.vst"), ("所有文件", "*.*")])
        if not p:
            return
        try:
            vst = parse_vst(p)
        except Exception as e:
            messagebox.showerror("MStart", f"解析失败：{e}", parent=self)
            return
        name = to_text(vst.category_raw) or Path(p).stem
        # 用 vbak_import 的分段逻辑：同一个 .vst 里可以有多个子栏目（>NN / + 行），
        # 只走 parse_vst 会把子栏目全拍平，分组信息就丢了
        try:
            segs = vbak_import.vst_segments(Path(p).read_bytes())
        except Exception as exc:                     # noqa: BLE001
            _swallow('vstart_clone._import', exc)
            segs = []
        cats = [{"name": t or name, "entries": its} for t, its in segs]
        if not cats:
            cats = [{"name": name, "entries": [
                {"name": s.name, "path": s.target, "icon": s.icon,
                 "param": s.param, "workdir": s.workdir, "window": s.window}
                for s in vst.shortcuts if s.name.strip()]}]
        cats = [c for c in cats if c["entries"]]
        if not cats:
            messagebox.showinfo("MStart", "这个 .vst 里没有可导入的应用条目", parent=self)
            return
        page = self._cur_page()
        page["cats"].extend(cats)
        self.cfg["expanded"] = len(page["cats"]) - len(cats)
        save_cfg(self.cfg)
        self._render()
        total = sum(len(c["entries"]) for c in cats)
        extra = f"（{len(cats)} 个子栏目）" if len(cats) > 1 else ""
        messagebox.showinfo("MStart", f"已导入栏目“{name}”{extra}，{total} 个应用", parent=self)

    def _import_original_all(self):
        """把原版安装目录 User50 下的全部 .vst 一次性导入当前页。

        Config.ini 里只有设置项，应用条目全在 User50\\*.vst 里，所以“共用
        Config.ini”怎么导都不会带出程序清单，得走这一条。
        """
        import app_paths
        original = app_paths.original_dir()
        if original is None:
            messagebox.showinfo(
                "导入原版栏目",
                "没有找到原版安装目录。\n"
                "需要存在 User50 目录（或它上一级的 Files\\Config.ini）。", parent=self)
            return
        root = original / "User50"
        if not root.is_dir():
            messagebox.showinfo("导入原版栏目", f"没有找到栏目目录：\n{root}", parent=self)
            return
        try:
            files = sorted(root.glob("*.vst"))
        except OSError as exc:
            messagebox.showerror("导入原版栏目", f"读不了 {root}：\n{exc}", parent=self)
            return
        if not files:
            messagebox.showinfo("导入原版栏目", f"{root} 里没有 .vst 文件。", parent=self)
            return

        cats: list[dict] = []
        missing = 0
        broken = 0
        for p in files:
            try:
                blob = p.read_bytes()
            except OSError:
                broken += 1
                continue
            try:
                segs = vbak_import.vst_segments(blob)
            except Exception as exc:                 # noqa: BLE001
                _swallow('vstart_clone._import_original_all', exc)
                segs = []
            if not segs:
                try:
                    vst = parse_vst(p)
                except Exception as exc:             # noqa: BLE001
                    _swallow('vstart_clone._import_original_all', exc)
                    broken += 1
                    continue
                segs = [(to_text(vst.category_raw) or p.stem,
                         [{"name": s.name, "path": s.target, "icon": s.icon,
                           "param": s.param, "workdir": s.workdir,
                           "window": s.window}
                          for s in vst.shortcuts if s.name.strip()])]
            for title, its in segs:
                if not its:
                    continue
                for e in its:
                    # 相对路径按原版目录还原；系统别名（#RecycleBin、*cmd、>1+）不碰
                    tgt = str(e.get("path") or "").strip()
                    bare = tgt.lstrip("*>")
                    if bare and not bare.startswith("#") and not os.path.isabs(bare):
                        e["path"] = str(original / bare)
                        tgt = e["path"]
                        bare = tgt
                    if bare and not bare.startswith("#") and not os.path.exists(bare):
                        missing += 1
                cats.append({"name": title or p.stem, "entries": its})

        if not cats:
            messagebox.showinfo(
                "导入原版栏目",
                f"{root} 里的 .vst 都没能解析出条目"
                + (f"（{broken} 个文件读不了）" if broken else ""), parent=self)
            return

        total = sum(len(c["entries"]) for c in cats)
        lines = [
            f"原版目录：{original}",
            f"栏目文件：{len(files)} 个（{len(cats)} 个子栏目）",
            f"应用条目：{total} 个",
        ]
        if missing:
            lines.append(f"其中 {missing} 个条目的目标路径不存在（导入后会点不动）")
        if broken:
            lines.append(f"{broken} 个 .vst 文件无法解析，已跳过")
        lines += ["", "确认后把这些栏目追加到当前页（不会覆盖已有栏目）。继续？"]
        if not messagebox.askyesno("导入原版栏目", "\n".join(lines), parent=self):
            return

        # 导入前留一份本程序自己的备份，出事可以回滚
        try:
            bdir = APP_DIR / "BackUp"
            bdir.mkdir(parents=True, exist_ok=True)
            import shutil
            cur = APP_DIR / "config" / "launcher.json"
            if cur.exists():
                shutil.copy2(cur, bdir / ("导入原版栏目前-"
                                          + time.strftime("%Y%m%d-%H%M%S") + ".json"))
        except Exception as exc:                     # noqa: BLE001
            _swallow('vstart_clone._import_original_all', exc)

        page = self._cur_page()
        page["cats"].extend(cats)
        self.cfg["expanded"] = len(page["cats"]) - len(cats)
        save_cfg(self.cfg)
        self._render()
        messagebox.showinfo(
            "导入原版栏目",
            f"已导入 {len(cats)} 个栏目、{total} 个应用"
            + (f"；{missing} 个路径不存在" if missing else "") + "。", parent=self)

    def _export(self):
        ci = self.cfg["expanded"]
        if ci is None or ci >= len(self._cur_page()["cats"]):
            messagebox.showinfo("MStart", "请先展开要导出的栏目", parent=self)
            return
        cat = self._cur_page()["cats"][ci]
        p = filedialog.asksaveasfilename(initialfile=f"{cat['name']}.vst", defaultextension=".vst")
        if not p:
            return
        try:
            vst = VstFile(path=Path(p), version="VStart50", date="2004-11-20", category_id="0",
                          declared_count=str(len(cat["entries"])),
                          category_raw=cat["name"].encode("gbk", errors="replace"))
            vst.shortcuts = [Shortcut(name=e.get("name", ""), target=e.get("path", ""), icon=e.get("icon", ""),
                                      param=e.get("param", ""), workdir=e.get("workdir", ""),
                                      window=e.get("window", "0"))
                             for e in cat["entries"]]
            write_vst(vst, p)
        except Exception as e:
            _swallow('vstart_clone._export', e)
            messagebox.showerror("MStart", f"导出失败：{e}", parent=self)
            return
        messagebox.showinfo("MStart", f"已导出：{p}", parent=self)

    def _menu(self, x, y):
        self._popup("main", x, y, self._main_feature)

    # ---------- 选项即时生效 ----------
    def _safe_lift(self) -> None:
        try:
            if self.winfo_exists():
                self.lift()
        except Exception as exc:
            _swallow('vstart_clone._safe_lift', exc)

    def _ensure_index(self) -> None:
        """懒加载：第一次需要文件搜索时才把索引缓存读进内存。

        没搜过文件的话，这一份索引（11 万条路径）永远不占内存；搜过之后
        一直留着，后续搜索都是内存里的子串扫描，不再读盘。
        """
        if self._idx_ready or self._idx_loading:
            return
        self._idx_loading = True
        self._idx_result = None
        try:
            threading.Thread(target=self._load_index_async, name="index-load",
                             daemon=True).start()
        except Exception as exc:
            self._idx_loading = False
            _swallow('vstart_clone._ensure_index', exc)
            return
        # 回投必须由主线程轮询：在工作线程里直接调 self.after() 会抛
        # RuntimeError: main thread is not in main loop，回调丢了索引就永远
        # 不会就绪（本次会话的文件搜索一直是空的）。
        try:
            self.after(120, self._index_poll)
        except Exception as exc:
            _swallow('vstart_clone._ensure_index', exc)

    def _load_index_async(self):
        """后台读搜索索引缓存（11 万条路径，约 250ms）。

        工作线程只写一个普通变量（不碰 Tk），主线程用 _index_poll 取。
        """
        ok = False
        try:
            ok = self.search_index.load()
        except Exception:
            ok = False
        self._idx_result = ok

    def _index_poll(self) -> None:
        """主线程轮询索引读取结果。"""
        ok = getattr(self, "_idx_result", None)
        if ok is None:
            if getattr(self, "_destroyed", False):
                return
            try:
                self.after(120, self._index_poll)
            except Exception as exc:
                _swallow('vstart_clone._index_poll', exc)
            return
        self._idx_result = None
        try:
            self._on_index_loaded(ok)
        except Exception as exc:
            _swallow('vstart_clone._index_poll', exc)

    def _on_index_loaded(self, ok: bool) -> None:
        """索引就绪：过期就在后台重建；正在输入搜索词的话，把文件结果补进去。"""
        self._idx_loading = False
        self._idx_ready = True
        try:
            if self.search_index.is_stale():
                self.search_index.start_build()
        except Exception as exc:
            _swallow('vstart_clone._on_index_loaded', exc)
        try:
            if self.search_query.strip():
                self.search_results = self._build_search_items(self.search_query)
                self._render()
                self._place_search_entry()
                if self.search_index.building:
                    self.after(1200, self._search_poll)
        except Exception as exc:
            _swallow('vstart_clone._on_index_loaded', exc)

    def _apply_options(self, render: bool = True):
        """把「设置」里的选项落到位。

        拆成两段：先做影响画面的（置顶、透明度、优先级、重绘），
        再把写注册表、建托盘图标、按频率重排这些杂活推到下一拍，
        避免启动时首帧被这些同步 IO 拖住。

        render=False 供启动路径使用：__init__ 末尾还会统一画一次，
        这里就不重复画了（一次 _render 约 60~70ms）。
        """
        opt = self.cfg["options"]
        # 图标相关开关（no_exe_icon / allow_wicon / no_use_vicon）可能刚被改过，
        # 图标解析结果与「最近使用」图标都按开关组合记忆过，这里一并失效。
        self._icon_cache.clear()
        self._recent_cache.clear()
        top = bool(opt.get("always_on_top", True))
        if opt.get("desktop_pin"):
            self.attributes("-topmost", False)
            self.lower()
        else:
            self.attributes("-topmost", top)
            if top:
                # lift() 会同步走一遍窗口管理，实测 100ms 左右；首帧之后再提一次就够
                self.after(1, self._safe_lift)
        # 列表透明度（整窗 alpha，10%–100%）
        try:
            alpha = max(10, min(100, int(opt.get("list_alpha", 100))))
            self.attributes("-alpha", alpha / 100.0)
        except Exception as exc:
            _swallow('vstart_clone._apply_options', exc)
        self._apply_priority()
        if render:
            self._render()
        # 其余杂活（写注册表 / 托盘图标 / 按频率重排）推到下一拍，画面先出来
        self._refresh_clock()
        self.after(1, self._apply_options_slow)

    def _apply_options_slow(self):
        """_apply_options 的后半段：可能有同步 IO 或建窗口的操作，放首帧之后做。"""
        try:
            if not self.winfo_exists():
                return
        except Exception:
            return
        self._sync_autostart()
        # 托盘模式变更时同步图标
        try:
            if getattr(self, "_tray_added", False):
                self._tray_remove()
            self._tray_add()
        except Exception as exc:
            _swallow('vstart_clone._apply_options_slow', exc)
        # 勾了「按使用频率调整次序」（sort_by_frequency）时，按点击次数重排
        try:
            if self.cfg["options"].get("sort_by_frequency"):
                self._sort_all_by_freq()
                self._render()      # 顺序变了才需要重画
        except Exception as exc:
            _swallow('vstart_clone._apply_options_slow', exc)

    def _apply_priority(self):
        """把“进程优先级”真正设置到当前进程。"""
        level = str(self.cfg["options"].get("process_priority", "标准"))
        values = {"高": 0x0080, "低": 0x0040, "标准": 0x0020}
        value = values.get(level)
        if value is None:
            return
        try:
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(0x0200, False, os.getpid())  # PROCESS_SET_INFORMATION
            if handle:
                kernel32.SetPriorityClass(handle, value)
                kernel32.CloseHandle(handle)
        except Exception as exc:
            _swallow('vstart_clone._apply_priority', exc)

    def _sync_autostart(self):
        """开机启动：写入/删除 HKCU Run 项，真正生效。"""
        try:
            key = winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Run",
                0, winreg.KEY_SET_VALUE)
            if self.cfg["options"].get("autostart"):
                if getattr(sys, "frozen", False):
                    cmd = f'"{sys.executable}"'
                else:
                    cmd = f'"{sys.executable}" "{Path(__file__).resolve()}"'
                winreg.SetValueEx(key, AUTOSTART_NAME, 0, winreg.REG_SZ, cmd)
                # 改名前的旧自启项留着只会指向一个已经不存在的 exe，顺手清掉
                for _old in AUTOSTART_LEGACY:
                    try:
                        winreg.DeleteValue(key, _old)
                    except OSError:
                        pass
            else:
                for _nm in (AUTOSTART_NAME,) + AUTOSTART_LEGACY:
                    try:
                        winreg.DeleteValue(key, _nm)
                    except FileNotFoundError:
                        pass
            winreg.CloseKey(key)
        except Exception as exc:
            _swallow('vstart_clone._sync_autostart', exc)

    def _minimize(self):
        """最小化：默认真的最小化到任务栏；只有勾了「最小化时收缩为标题条」才缩成一条。

        原版窗口是无系统标题栏的（overrideredirect），这种窗口调 iconify 不会出现在
        任务栏。所以先临时关掉 overrideredirect 再 iconify，恢复时在 <Map> 里改回来。
        """
        if getattr(self, "_mini", False) or getattr(self, "_taskbar_min", False):
            return
        opt = self.cfg["options"]
        if opt.get("run_min_xlist"):
            x, y = self.winfo_x(), self.winfo_y()
            self.geometry(f"{self.cur_w}x20+{x}+{y}")
            self._mini = True
            return
        # 开了托盘图标就收进托盘（任务栏不留按钮）
        if opt.get("tray_mode", "点击关闭按钮仅最小化") != "不显示":
            # 关键：先注册托盘图标，成功之后才隐藏窗口。
            # 老写法是先 withdraw 再注册，一旦注册失败窗口就彻底消失了，
            # 用户看到的就是「程序无故退出」。
            try:
                self._tray_add(force=True)
            except Exception as exc:
                _swallow('vstart_clone._minimize', exc)
            if getattr(self, "_tray_added", False):
                # 收进托管栏就算离开：加密栏目立即重新上锁，唤出后点它要口令
                self._relock_cats(redraw=False)
                self.withdraw()
                # 摘掉任务栏上可能残留的按钮：用户要的是「只在托盘，不进任务栏」
                _taskbar_tab("delete", self)
                if not getattr(self, "_tray_tipped", False):
                    self._tray_tipped = True
                    self.after(150, self._tray_balloon)
                return
            # 托盘没挂上：只有「仅最小化时」才允许缩到任务栏。
            # 勾了「点击关闭按钮仅最小化」的用户明确不要任务栏按钮，
            # 这时宁可让窗口留在原地并后台重试托盘，也不塞进任务栏。
            if opt.get("tray_mode", "") == "仅最小化时":
                self._minimize_to_taskbar()
                self.after(1500, lambda: self._tray_add(force=True))
                return
            try:
                if not getattr(self, "_tray_warned", False):
                    # 只在第一次提醒：以前每次点关闭都弹一条，窗口又不动，
                    # 看着就是"关不掉还一直出提示"。
                    self._tray_warned = True
                    self._toast_hint("托盘图标暂时没挂上，窗口先留着，稍后自动收进托盘", 3000)
            except Exception as exc:
                _swallow('vstart_clone._minimize', exc)
            self._tray_hide_later()
            return
        self._minimize_to_taskbar()

    def _tray_balloon(self, text: str = "已收进托盘（右下角，没看见就点 ↑ 展开）") -> None:
        """首次收进托盘时冒个气泡，免得用户以为程序退了。

        注意：必须用复制出来的结构体。以前直接改 self._tray_nid.uFlags，
        改完这份 nid 只剩 NIF_INFO，后面 _tray_retry / _tray_readd 拿它重新
        NIM_ADD，加进去的就是个没有图标和提示的壳。

        复制方式必须是 memmove：ctypes 结构体带指针字段时 copy.copy() 会退化成
        pickle，直接抛 ValueError: ctypes objects containing pointers cannot be
        pickled —— 所以以前这个气泡一次都没弹出来过（error.log 里每次启动一条）。
        """
        try:
            nid = _NOTIFYICONDATAW()
            ctypes.memmove(ctypes.byref(nid), ctypes.byref(self._tray_nid),
                           min(ctypes.sizeof(nid), ctypes.sizeof(self._tray_nid)))
            nid.uFlags = 0x0010  # NIF_INFO
            nid.szInfoTitle = "MStart"
            nid.szInfo = text
            nid.dwInfoFlags = 0x00000001  # NIIF_INFO
            ctypes.windll.shell32.Shell_NotifyIconW(11, ctypes.byref(nid))  # NIM_MODIFY
        except Exception as exc:
            _swallow('vstart_clone._tray_balloon', exc)

    def _tray_add_retry(self, tries: int = 3):
        """托盘注册失败（Explorer 刚重启等）：窗口保持隐藏，后台重试几次。"""
        if getattr(self, "_tray_added", False) or tries <= 0:
            return
        try:
            self._tray_add(force=True)
        except Exception as exc:
            _swallow('vstart_clone._tray_add_retry', exc)
        if not getattr(self, "_tray_added", False):
            self.after(800, lambda: self._tray_add_retry(tries - 1))

    def _tray_hide_later(self, tries: int = 3):
        """托盘暂时没挂上：窗口先不隐藏，等托盘挂好了再自己收进去。"""
        if getattr(self, "_tray_added", False) or tries <= 0:
            if getattr(self, "_tray_added", False) and self.winfo_viewable():
                try:
                    self._relock_cats(redraw=False)
                    self.withdraw()
                    _taskbar_tab("delete", self)
                except Exception as exc:
                    _swallow('vstart_clone._tray_hide_later', exc)
            elif tries <= 0 and self.winfo_viewable():
                # 重试也用完了、托盘就是挂不上：至少让它缩到任务栏，
                # 别把窗口钉在桌面中间，那正是"点了关闭却关不掉"的观感。
                self._minimize_to_taskbar()
            return
        try:
            self._tray_add(force=True)
        except Exception as exc:
            _swallow('vstart_clone._tray_hide_later', exc)
        self.after(800, lambda: self._tray_hide_later(tries - 1))

    def _minimize_to_taskbar(self):
        try:
            self._taskbar_min = True
            self.overrideredirect(False)
            self.update_idletasks()
            self.iconify()
        except Exception:
            _log_error("minimize_to_taskbar failed\n" + traceback.format_exc())
            self._taskbar_min = False

    def _on_map(self, event=None):
        """从任务栏还原后，把无边框样式恢复回去（最小化过程中不能动，否则会连环触发）。"""
        # 兜底：只要窗口重新显示（托盘、任务栏、程序自己 deiconify 都算），
        # 加密栏目一律重新上锁，不依赖具体是哪条唤出路径。
        try:
            if self.state() != "withdrawn" and self.winfo_viewable():
                self._relock_cats()
        except Exception as exc:
            _swallow('vstart_clone._on_map', exc)
        if not getattr(self, "_taskbar_min", False):
            return
        try:
            if self.state() == "iconic":
                return
            if not self.winfo_viewable():
                return
        except Exception:
            return
        self._taskbar_min = False
        try:
            self.overrideredirect(True)
            self.attributes("-topmost", bool(self.cfg["options"].get("always_on_top", True)))
            self.update_idletasks()
            self._render()
        except Exception as exc:
            _swallow('vstart_clone._on_map', exc)

    def _restore_from_mini(self):
        x, y = self.winfo_x(), self.winfo_y()
        self.geometry(f"{self.cur_w}x{self.cur_h}+{x}+{y}")
        self._mini = False
        self._relock_cats(redraw=False)
        self._render()

    def _on_drag_end(self, event):
        # 按了但没拖动 = 一次点击，交给 _click_entry 判断单击/双击启动
        ref = getattr(self, "_press_ref", None)
        moved = getattr(self, "_press_moved", False)
        if ref is not None and not moved and not getattr(self, "_reorder_from", None):
            self._press_ref = None
            self._press_moved = False
            self._click_entry(ref, *getattr(self, "_press_xy", (event.x, event.y)))
            return "break"
        self._press_ref = None
        self._press_moved = False
        if getattr(self, "_reorder_from", None):
            src = self._reorder_from
            dst = getattr(self, "_reorder_to", src)
            self._reorder_from = None
            self._reorder_to = None
            self._reorder_shown = None
            self._clear_drop_hint()
            try:
                cats = self._cur_page()["cats"]
                if dst and 0 <= src[0] < len(cats) and 0 <= dst[0] < len(cats):
                    se = cats[src[0]].setdefault("entries", [])
                    if src[0] != dst[0]:
                        # 跨栏目：从源栏目取出，插到目标栏目的指定位置
                        if 0 <= src[1] < len(se) and not (
                                cats[dst[0]].get("encrypted")
                                and not cats[dst[0]].get("_unlocked")):
                            item = se.pop(src[1])
                            de = cats[dst[0]].setdefault("entries", [])
                            pos = len(de) if dst[1] is None else min(dst[1], len(de))
                            de.insert(pos, item)
                            self.selected = (dst[0], pos)
                            save_cfg(self.cfg)
                            self._toast_hint("已移到「%s」" % (self._cat_name(dst[0])))
                    elif dst != src and 0 <= src[1] < len(se):
                        item = se.pop(src[1])
                        pos = len(se) if dst[1] is None else min(dst[1], len(se))
                        se.insert(pos, item)
                        self.selected = (dst[0], pos)
                        save_cfg(self.cfg)
            except Exception as exc:
                _swallow('vstart_clone._on_drag_end', exc)
            self._render()
            return "break"
        if getattr(self, "_dragging_sb", False):
            self._dragging_sb = False
            self._render()
            return
        if self._resizing:
            self._resizing = False
            self.cfg["options"]["width"] = self.cur_w
            self._geom_dirty = True
            save_cfg(self.cfg)
            return
        if getattr(self, "_resizing_h", False):
            self._resizing_h = False
            self.cfg["options"]["height"] = self.cur_h
            self._geom_dirty = True
            save_cfg(self.cfg)
            return
        if getattr(self, "_resizing_corner", False):
            self._resizing_corner = False
            self.cfg["options"]["width"] = self.cur_w
            self.cfg["options"]["height"] = self.cur_h
            self._geom_dirty = True
            save_cfg(self.cfg)
            return
        opt = self.cfg["options"]
        if opt.get("no_move") or self._edge_hidden:
            return
        x, y = self.winfo_x(), self.winfo_y()
        W = self.cur_w
        # 按窗口所在显示器的工作区吸附（副屏上拖拽不再被主屏宽度拉回）
        area_left, area_top, area_right, area_bottom = _work_area_for(x, y, W, self.cur_h)
        # 边缘吸附：左/右/上三条边吸，**底部不吸**（原版下拉到屏幕底部不粘边）
        SNAP = 24
        side = None
        if x <= area_left + SNAP:
            x, side = area_left, "left"
        elif x + W >= area_right - SNAP:
            x, side = area_right - W, "right"
        if y <= area_top + SNAP:
            y, side = area_top, "top"

        self._dock_side = side
        if opt.get("stretch_on_edge") and side in ("left", "right"):
            # 左右靠边拉伸：高度贴合该显示器的可用高度
            self.cur_h = max(320, area_bottom - area_top - 40)
            self.canvas.config(height=self.cur_h)
            self.geometry(f"{W}x{self.cur_h}+{x}+{area_top}")
        elif opt.get("auto_hide_edge") and side:
            # 从松手位置直接滑出屏幕，只留 4px 触发条，避免先跳到边缘再隐藏的突跳
            self._edge_side = side
            self._edge_hidden = True
            self._edge_wait_leave = True
            self._hide_to_edge()
        else:
            self.geometry(f"+{x}+{y}")
        if opt.get("focus_on_main"):
            self.focus_force()
        self._geom_dirty = True
        self._remember_geometry()

    # ---------- 贴边动画 ----------
    def _cancel_anim(self):
        if self._anim_id:
            try:
                self.after_cancel(self._anim_id)
            except Exception as exc:
                _swallow('vstart_clone._cancel_anim', exc)
            self._anim_id = None

    def _cancel_autohide(self):
        if self._autohide_id:
            try:
                self.after_cancel(self._autohide_id)
            except Exception as exc:
                _swallow('vstart_clone._cancel_autohide', exc)
            self._autohide_id = None

    def _animate_to(self, x: int, y: int, steps: int = 18, interval: int = 9):
        """把窗口平滑移到 (x, y)，用 smoothstep 缓入缓出，接近原版的滑入滑出。"""
        self._cancel_anim()
        sx, sy = self.winfo_x(), self.winfo_y()
        w, h = self.cur_w, self.cur_h

        def step(i=1):
            self._anim_id = None
            t = min(1.0, i / steps)
            e = t * t * (3 - 2 * t)
            nx, ny = int(round(sx + (x - sx) * e)), int(round(sy + (y - sy) * e))
            try:
                self.geometry(f"{w}x{h}+{nx}+{ny}")
            except Exception:
                return
            if i < steps:
                self._anim_id = self.after(interval, lambda: step(i + 1))

        step(1)

    def _hide_to_edge(self):
        side = getattr(self, "_dock_side", None) or getattr(self, "_edge_side", None)
        if not side:
            return
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w, h = self.cur_w, self.cur_h
        if side == "left":
            tx, ty = -(w - 4), self.winfo_y()
        elif side == "right":
            tx, ty = sw - 4, self.winfo_y()
        elif side == "top":
            tx, ty = self.winfo_x(), -(h - 4)
        else:
            tx, ty = self.winfo_x(), sh - 4
        self._edge_side = side
        self._edge_hidden = True
        self._animate_to(tx, ty)

    def _schedule_autohide(self):
        opt = self.cfg["options"]
        if not opt.get("auto_hide_edge") or not self._dock_side or self._edge_hidden:
            return
        if self._menu_open or getattr(self, "_popup_win", None):
            return
        if opt.get("no_move"):
            return
        self._cancel_autohide()
        delay = 260
        try:
            # 「延迟弹入」：鼠标离开后 N 毫秒才隐藏，0 表示立即
            delay = max(0, int(opt.get("popin_delay", 260) or 0))
        except Exception as exc:
            _swallow('vstart_clone._schedule_autohide', exc)
        self._autohide_id = self.after(delay, self._maybe_autohide)

    def _maybe_autohide(self):
        self._autohide_id = None
        if not self._dock_side or self._edge_hidden:
            return
        pt = wintypes.POINT()
        ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
        px, py = pt.x, pt.y
        x, y = self.winfo_x(), self.winfo_y()
        if x <= px <= x + self.cur_w and y <= py <= y + self.cur_h:
            return
        self._hide_to_edge()

    def _on_leave(self, event=None):
        self._hide_tip()
        self._schedule_autohide()

    def _on_edge_enter(self, event):
        if self._edge_hidden and not self._edge_wait_leave:
            self._edge_restore()

    def _on_middle_click(self, event=None):
        """窗口内中键（保留给 Tk 事件调用的入口，实际走 _toggle_main_visible）。"""
        self._toggle_main_visible()
        return "break"

    # ---- 鼠标中键：全局激活/隐藏（原版「鼠标中键激活/隐藏普通启动主界面」）----
    def _mods_ok(self) -> bool:
        """Ctrl / Alt / Shift / 鼠标右键 勾选后，中键必须带着这些键一起按才生效。"""
        opt = self.cfg["options"]
        need = []
        if opt.get("hk_ctrl"):
            need.append(0x11)
        if opt.get("hk_alt"):
            need.append(0x12)
        if opt.get("hk_shift"):
            need.append(0x10)
        if opt.get("hk_rbutton"):
            need.append(0x02)
        u = ctypes.windll.user32
        for vk in need:
            if not (u.GetAsyncKeyState(vk) & 0x8000):
                return False
        return True

    def _tick_middle(self):
        opt = self.cfg["options"]
        if not opt.get("middle_click_toggle", True):
            self._mbtn_last = False
            return
        down = bool(ctypes.windll.user32.GetAsyncKeyState(0x04) & 0x8000)
        if down and not getattr(self, "_mbtn_last", False):
            # 有模态框 / 弹出菜单时别抢中键，否则在设置窗里滚屏都会把主窗关掉
            busy = (self.grab_current() is not None
                    or getattr(self, "_menu_open", False)
                    or getattr(self, "_popup_win", None) is not None)
            if not busy and self._mods_ok():
                self.after(0, self._toggle_main_visible)
        self._mbtn_last = down

    def _main_visible(self) -> bool:
        try:
            if getattr(self, "_mini", False) or getattr(self, "_taskbar_min", False):
                return False
            if self.state() in ("iconic", "withdrawn"):
                return False
            return bool(self.winfo_viewable())
        except Exception:
            return False

    def _toggle_main_visible(self):
        """中键切换：按「延迟弹出 / 延迟弹入」等一会儿再动作，0 表示立即。"""
        opt = self.cfg["options"]
        delay_key = "popin_delay" if self._main_visible() else "popup_delay"
        try:
            delay = max(0, int(opt.get(delay_key, "0") or 0))
        except Exception:
            delay = 0
        if getattr(self, "_toggle_after", None):
            try:
                self.after_cancel(self._toggle_after)
            except Exception as exc:
                _swallow('vstart_clone._toggle_main_visible', exc)
            self._toggle_after = None
        if delay:
            self._toggle_after = self.after(delay, self._do_toggle_main)
        else:
            self._do_toggle_main()

    def _do_toggle_main(self):
        self._toggle_after = None
        if self._main_visible():
            self._hide_main()
        else:
            self._show_main()

    def _hide_main(self):
        self._cancel_anim()
        opt = self.cfg["options"]
        # 已经贴边并开着自动隐藏时，走滑出屏幕，保持原版那种「贴边留一条」的观感
        if opt.get("auto_hide_edge") and self._dock_side:
            self._hide_to_edge()
            return
        self.withdraw()
        _taskbar_tab("delete", self)

    def _show_main(self):
        opt = self.cfg["options"]
        if getattr(self, "_mini", False):
            self._restore_from_mini()
        if getattr(self, "_taskbar_min", False):
            self._taskbar_min = False
            self.deiconify()
            self.overrideredirect(True)
        self.deiconify()
        if self._edge_hidden:
            self._edge_restore()
        # 「激活于鼠标中间」：唤出时把窗口摆到鼠标附近
        if opt.get("hk_at_mouse"):
            try:
                pt = wintypes.POINT()
                ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
                x = max(0, min(sw - self.cur_w, pt.x - self.cur_w // 2))
                y = max(0, min(sh - self.cur_h, pt.y - self.cur_h // 2))
                self.geometry(f"+{x}+{y}")
                self._remember_geometry()
            except Exception as exc:
                _swallow('vstart_clone._show_main', exc)
        self.attributes("-topmost", bool(opt.get("always_on_top", True)))
        self.lift()
        if opt.get("focus_on_main"):
            self.focus_force()
        self._render()

    def _wake_category(self, page: int, cat: int) -> None:
        """热键唤醒栏目：显示主窗口 → 切分页 → 展开并选中指定栏目。"""
        pages = self.cfg.get("pages") or []
        if not (0 <= page < len(pages)):
            return
        if not self._main_visible():
            self._show_main()
        else:
            try:
                self.deiconify()
                self.lift()
            except Exception as exc:
                _swallow('vstart_clone._wake_category', exc)
        if page != self.cfg.get("current"):
            self._switch_page(page)
        cats = self._cur_page().get("cats") or []
        if not (0 <= cat < len(cats)):
            return
        if cats[cat].get("hide_cat"):
            cats[cat]["hide_cat"] = False
        self.cfg["expanded"] = cat
        self.scroll = 0
        self.selected = None
        self._save_soon()
        self._render()
        try:
            self.focus_force()
        except Exception as exc:
            _swallow('vstart_clone._wake_category', exc)

    # ---------- 计划任务 / 全局热键 ----------
    def _task_ctx(self) -> task_engine.Ctx:
        """把主窗口的能力注入任务引擎（打开网页/启动条目/弹提醒/日志）。"""
        return task_engine.Ctx(
            open_url=self._open_url,
            launch_entry=launch_entry,
            remind=self._task_remind,
            resolve_entry=self._resolve_entry,
            started_at=getattr(self, "_task_started_at", None),
            log=self._task_log_line,
            confirm=self._task_confirm,
            rest_break=self._task_rest_break,
        )

    def _on_session_end(self, flags: int = 0) -> None:
        """系统要关机了：把「关机时」的任务跑一遍。

        这个回调发生在 Windows 的关机流程里，必须**快**。所以只执行任务本身，
        不弹任何确认框、不切窗口（fire_events 里已经跳过 confirm）。

        flags 的 0x80000000 位表示这次是**注销**而不是关机——按要求只认关机，
        注销直接不做任何事。（Windows 对「关机」和「重启」发的是同一条消息，
        两者无法区分，所以重启前也会跑，这是系统接口本身的限制。）
        """
        if flags & 0x80000000:
            return
        # 这次关机/重启是软件自己点的：「关机前 / 重启前」任务已经跑过了，
        # 别再拿「关机时」的任务补一遍，否则两批任务都会执行。
        if getattr(self, "_self_power", None):
            self._task_log_line("[任务] 本软件发起的%s，跳过「关机时」任务"
                                % ("关机" if self._self_power == "shutdown" else "重启"))
            return
        try:
            done = self._sched.fire_events("session_end")
        except Exception as exc:
            _swallow('vstart_clone._on_session_end', exc)
            return
        if done:
            self._task_log_line("[任务] 关机触发 %d 个任务" % len(done))

    def _power_with_tasks(self, kind: str, opt: dict | None = None) -> bool:
        """软件内发起的关机 / 重启：先跑对应的前置任务，再真正执行。

        kind = "shutdown" / "restart"。返回 True 表示这里已经处理完，
        调用方（launch_entry）不要再自己调 shutdown.exe。

        这是唯一能**精确区分**关机与重启的路径：系统只会发一条
        WM_QUERYENDSESSION，关机重启共用，而这里是发起端，天然知道是哪一种。
        """
        opt = opt if isinstance(opt, dict) else (self.cfg.get("options") or {})
        name = "关机" if kind == "shutdown" else "重启"
        trig = "pre_shutdown" if kind == "shutdown" else "pre_restart"
        tasks: list[dict] = []
        try:
            tasks = [t for t in self._sched.tasks
                     if t.get("enabled", True)
                     and (t.get("trigger") or {}).get("kind") == trig]
        except Exception as exc:
            _swallow('vstart_clone._power_with_tasks', exc)

        if opt.get("confirm_sys_danger", True):
            tip = f"确定要{name}吗？"
            if tasks:
                tip += f"\n\n会先执行 {len(tasks)} 个「{name}前」任务："
                tip += "".join("\n· " + (t.get("name") or "未命名") for t in tasks[:6])
                if len(tasks) > 6:
                    tip += f"\n… 还有 {len(tasks) - 6} 个"
            if not messagebox.askyesno("系统功能", tip, parent=self if self.winfo_exists() else None):
                return True

        done: list[dict] = []
        if tasks:
            try:
                done = self._sched.fire_events(trig)
            except Exception as exc:
                _swallow('vstart_clone._power_with_tasks', exc)
            self._task_log_line("[任务] %s前触发 %d 个任务" % (name, len(done)))

        # 打标记：紧接着系统会广播 WM_QUERYENDSESSION，别让「关机时」再跑一遍
        self._self_power = kind
        try:
            self.after(12000, self._clear_self_power)      # 关机被拦下时清标记
        except Exception as exc:
            _swallow('vstart_clone._power_with_tasks', exc)
        try:
            subprocess.Popen(["shutdown.exe", "/s" if kind == "shutdown" else "/r",
                              "/t", "0"])
        except Exception as exc:
            self._self_power = None
            messagebox.showerror("系统功能", f"{name}失败：{exc}", parent=self)
        return True

    def _clear_self_power(self) -> None:
        self._self_power = None

    def _tray_power(self, kind: str) -> None:
        """托盘菜单入口：先关掉菜单窗，再走关机/重启流程。"""
        try:
            self._tray_menu_close()
        except Exception as exc:
            _swallow('vstart_clone._tray_power', exc)
        self.after(80, lambda: self._power_with_tasks(kind))

    def _task_log_line(self, msg: str) -> None:
        """调试输出；有控制台时可见，打包成 exe 后静默丢弃。"""
        try:
            if sys.stderr is not None:
                print(msg, file=sys.stderr)
        except Exception as exc:
            _swallow('vstart_clone._task_log_line', exc)

    def _task_remind(self, title: str, text: str) -> None:
        self.after(0, lambda: messagebox.showinfo(title or "计划任务",
                                                  text or "计划任务提醒", parent=self))

    def _task_rest_break(self, minutes: int, text: str) -> None:
        """挡屏休息：全屏黑底倒计时，Esc 可提前结束。"""
        self.after(0, lambda: self._show_rest_overlay(minutes, text))

    def _show_rest_overlay(self, minutes: int, text: str) -> None:
        try:
            d = tk.Toplevel(self)
            d.overrideredirect(True)
            d.attributes("-topmost", True)
            d.configure(bg="#101010")
            sw, sh = d.winfo_screenwidth(), d.winfo_screenheight()
            d.geometry(f"{sw}x{sh}+0+0")
            lbl = tk.Label(d, text="", font=("Microsoft YaHei", 24),
                           fg="#e8e8e8", bg="#101010", justify="center")
            lbl.pack(expand=True)
            left = max(1, int(minutes)) * 60
            tip = (text or "该休息一下了，看看远处。").strip()

            def tick():
                nonlocal left
                if not d.winfo_exists():
                    return
                if left <= 0:
                    d.destroy()
                    return
                lbl.configure(text=f"{tip}\n\n剩余 {left // 60:02d}:{left % 60:02d}\n\n"
                                   f"按 Esc 提前结束")
                left -= 1
                d.after(1000, tick)

            d.bind("<Escape>", lambda _e: d.destroy())
            d.focus_force()
            tick()
        except Exception as exc:
            _swallow('vstart_clone._show_rest_overlay', exc)

    def _ask_task_confirm(self, task: dict) -> bool:
        """真正弹窗的那一步，**必须在主线程调用**。"""
        return bool(messagebox.askyesno(
            "执行确认",
            f"计划任务「{task.get('name', '')}」即将执行：\n"
            f"{task_engine.describe_action(task)}\n\n确定执行吗？",
            parent=self))

    def _task_confirm(self, task: dict) -> bool:
        """任务勾了「执行前确认」时，同步问一句。

        可能被后台线程调用（调度器若迁到线程里跑、或将来有别的触发源），
        所以不能直接碰 Tk：主线程就地弹窗，其它线程投递到主线程队列等结果。

        超时 / 投递失败一律**视为拒绝**。宁可跳过这一次、等下一个时间点，
        也不能把用户明确勾选的「执行前确认」变成静默执行——动作可能是
        runas 提权或关机。
        """
        if threading.current_thread() is threading.main_thread():
            try:
                return self._ask_task_confirm(task)
            except Exception as exc:
                _log_error(f"任务确认弹窗失败（按拒绝处理）：{exc}")
                return False

        box: dict[str, object] = {"ok": False}
        done = threading.Event()

        def marshal():
            try:
                box["ok"] = self._ask_task_confirm(task)
            except Exception as exc:
                _log_error(f"任务确认弹窗失败（按拒绝处理）：{exc}")
            finally:
                done.set()

        try:
            self.after(0, marshal)
        except Exception as exc:      # 主窗口已销毁 / 事件循环已退出
            _log_error(f"任务确认无法投递到主线程（按拒绝处理）：{exc}")
            return False

        if not done.wait(_TASK_CONFIRM_TIMEOUT):
            _log_error("任务确认等待超时（按拒绝处理）："
                       f"{task.get('name', '')}")
            return False
        return bool(box.get("ok"))

    def _resolve_entry(self, ref: dict) -> dict | None:
        """把 {page,cat,idx,name} 解析回快捷方式条目。"""
        ref = ref or {}
        try:
            pi, ci, ei = int(ref.get("page", -1)), int(ref.get("cat", -1)), int(ref.get("idx", -1))
            if pi >= 0 and ci >= 0 and ei >= 0:
                return self.cfg["pages"][pi]["cats"][ci]["entries"][ei]
        except Exception as exc:
            _swallow('vstart_clone._resolve_entry', exc)
        name = (ref.get("name") or "").strip()
        if not name:
            return None
        for page in self.cfg.get("pages", []):
            for cat in page.get("cats", []):
                for e in cat.get("entries", []):
                    if e.get("name") == name:
                        return e
        return None

    def _apps_list(self) -> list[tuple]:
        """(page, cat, idx, name) 列表，供任务编辑界面选择快捷方式。"""
        out = []
        for pi, page in enumerate(self.cfg.get("pages", [])):
            for ci, cat in enumerate(page.get("cats", [])):
                for ei, e in enumerate(cat.get("entries", [])):
                    out.append((pi, ci, ei, e.get("name", "")))
        return out

    def _task_log_records(self, n: int = 200) -> list[dict]:
        try:
            return self._task_log.tail(n)
        except Exception:
            return []

    def _task_sync(self) -> None:
        """界面改过任务后重新挂到调度器上（列表对象可能被替换）。"""
        try:
            self._sched.tasks = self.cfg.setdefault("tasks", [])
            self._sched.ctx = self._task_ctx()
        except Exception as exc:
            _swallow('vstart_clone._task_sync', exc)

    def _startup_task_guard(self) -> None:
        """启动时若有已到期的计划任务：先弹确认，不直接执行。

        选「是」才跑这一批；选「否」则把 next_run 推到下一个时间点，避免每秒重复提示。
        """
        try:
            due = self._sched.startup_pending()
            self._sched.tasks = self.cfg.get("tasks") or []
        except Exception:
            due = []
        # 期间不能挂每秒轮询：messagebox 会跑嵌套事件循环，
        # 先挂上的话任务会在弹窗背后自己执行掉，确认就失去意义了。
        if not due:
            # startup_pending 可能把未开启「补跑」的错过任务顺延了 next_run，落盘一次
            try:
                save_cfg(self.cfg)
            except Exception as exc:
                _swallow('vstart_clone._startup_task_guard', exc)
            self._tick_scheduled_id = self.after(1000, self._tick_scheduled)
            return
        try:
            self.deiconify()
            self.lift()
        except Exception as exc:
            _swallow('vstart_clone._startup_task_guard', exc)
        lines = []
        for t in due[:8]:
            try:
                act = task_engine.describe_action(t)
            except Exception:
                act = ""
            lines.append(f"· {t.get('name') or '未命名'}：{act}")
        if len(due) > 8:
            lines.append(f"…… 另外还有 {len(due) - 8} 个")
        try:
            yes = messagebox.askyesno(
                "计划任务",
                f"启动时有 {len(due)} 个计划任务已经到期：\n\n"
                + "\n".join(lines)
                + "\n\n现在就执行它们吗？\n"
                  "选「否」会跳过这一次，等到下一个时间点再执行。",
                parent=self)
        except Exception:
            yes = False
        if yes:
            for t in due:
                try:
                    self._run_task(t)
                except Exception as exc:
                    _swallow('vstart_clone._startup_task_guard', exc)
        else:
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            for t in due:
                try:
                    if (t.get("trigger") or {}).get("kind") == "startup":
                        # 开机启动类：本轮记为已跑过，并清掉已排好的 next_run，
                        # 否则 30 秒后它还会自己触发一次
                        t["last_run"] = stamp
                        t["next_run"] = ""
                    else:
                        task_engine.refresh_next(t, started_at=self._task_started_at)
                except Exception as exc:
                    _swallow('vstart_clone._startup_task_guard', exc)
        try:
            save_cfg(self.cfg)
        except Exception as exc:
            _swallow('vstart_clone._startup_task_guard', exc)
        # 确认结束后才接上每秒轮询
        self._tick_scheduled_id = self.after(1000, self._tick_scheduled)

    def _reload_external_tasks(self) -> None:
        """launcher.json 被外部进程改过（万年历插件写提醒）时，重载 tasks。

        主程序运行期间配置在内存里，插件直接改文件本来读不到，等主程序下一次
        保存还会把外部改动覆盖掉。这里按文件指纹判断外部修改，只接管 tasks 字段，
        其余设置一概不动；last_run/next_run/run_count 沿用内存里的值，避免重复触发。
        """
        sig = _cfg_file_sig()
        if sig is None or sig == getattr(self, "_cfg_disk_sig", None):
            return
        self._cfg_disk_sig = sig
        try:
            data = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        except Exception:
            return                                  # 正在写或文件坏了，下一轮再说
        if not isinstance(data, dict):
            return
        try:
            disk_tasks = task_engine.normalize_all(data.get("tasks"))
        except Exception as exc:
            _swallow('vstart_clone._reload_external_tasks', exc)
            return
        mem_tasks = self.cfg.get("tasks") or []
        if _tasks_key(disk_tasks) == _tasks_key(mem_tasks):
            return
        old = {t.get("id"): t for t in mem_tasks if isinstance(t, dict)}
        for t in disk_tasks:
            prev = old.get(t.get("id"))
            if not isinstance(prev, dict):
                continue
            for k in ("last_run", "next_run", "run_count"):
                if prev.get(k) not in (None, ""):
                    t[k] = prev[k]
        self.cfg["tasks"] = disk_tasks
        self._task_sync()
        try:
            self._toast_hint(f"计划任务已同步（{len(disk_tasks)} 个）")
        except Exception as exc:
            _swallow('vstart_clone._reload_external_tasks', exc)

    def _tick_scheduled(self):
        """每秒检查计划任务是否到点触发（zTasker 式多计划类型）。

        这里只做调度：tick 本身不再执行探测/动作，ping、HTTP、重启进程、
        关屏等待这些几秒级的阻塞调用都在工作线程里跑，结果走队列回投。
        """
        try:
            self._tasks_reload_tick = getattr(self, "_tasks_reload_tick", 0) + 1
            if self._tasks_reload_tick % 3 == 0:        # 约 3 秒看一眼配置文件
                self._reload_external_tasks()
            self._sched.tasks = self.cfg.get("tasks") or []
            fired = self._sched.tick(dispatch=self._dispatch_task)
            if fired:
                # 触发后 next_run / last_run 变了，落盘一次
                save_cfg(self.cfg)
            self._drain_task_results()
        except Exception as exc:
            _swallow('vstart_clone._tick_scheduled', exc)
        finally:
            self._tick_scheduled_id = self.after(1000, self._tick_scheduled)

    def _dispatch_task(self, t, hit: str = "") -> None:
        """把到点任务的动作丢给工作线程执行，结果回投到 _task_result_q。

        工作线程里绝不能碰 Tk（after/messagebox），所以只往队列里放结果，
        由 UI 线程在 _drain_task_results 里统一记录。
        """
        # 同一分钟内同一个任务只执行一次：弹窗提醒会把消息循环堵在嵌套里，
        # 期间 ticks 还在跑，缺了这道闸就会连弹两次同样的提醒。
        try:
            stamp = datetime.datetime.now().strftime("%Y-%m-%d %H:%M")
            seen = getattr(self, "_fired_recent", None)
            if seen is None:
                seen = self._fired_recent = {}
            key = (t.get("id"), stamp)
            if key in seen:
                return
            for old in [k for k in seen if k[1] != stamp]:     # 只留当前这一分钟
                seen.pop(old, None)
            seen[key] = True
        except Exception as exc:
            _swallow('vstart_clone._dispatch_task', exc)
        q = getattr(self, "_task_result_q", None)
        if q is None:
            q = self._task_result_q = queue.Queue()
        ctx = self._task_ctx()
        silent = bool((t.get("options") or {}).get("silent"))

        def work():
            try:
                ok, msg = task_engine.run_action(t, ctx)
            except Exception as exc:                 # noqa: BLE001
                ok, msg = False, f"{type(exc).__name__}: {exc}"
            q.put((t, bool(ok), str(msg), hit, silent, ctx))

        threading.Thread(target=work, name="task-action", daemon=True).start()

    def _drain_task_results(self) -> None:
        """把工作线程回投的任务结果写进日志（在 UI 线程里做）。"""
        q = getattr(self, "_task_result_q", None)
        if q is None:
            return
        drained = False
        while True:
            try:
                t, ok, msg, hit, silent, ctx = q.get_nowait()
            except queue.Empty:
                break
            drained = True
            if hit:
                msg = f"{hit} → {msg}"
            try:
                if not silent:
                    self._task_log.add(t, ok, msg)
            except Exception as exc:                 # noqa: BLE001
                _swallow('vstart_clone._drain_task_results', exc)
            try:
                ctx.log(f"[任务] {t.get('name', '')} → {'成功' if ok else '失败'}：{msg}")
            except Exception as exc:                 # noqa: BLE001
                _swallow('vstart_clone._drain_task_results', exc)
        if drained:
            try:
                save_cfg(self.cfg)
            except Exception as exc:                 # noqa: BLE001
                _swallow('vstart_clone._drain_task_results', exc)

    def _run_task(self, t):
        """执行一个任务。

        真正的动作放到后台线程：计划任务里可能有 ping / socket / psutil 采样这类
        几秒级的阻塞调用，压在 UI 线程上就会整窗假死（点栏目没反应、鼠标转圈）。
        """
        ctx = self._task_ctx()
        q: "queue.Queue" = queue.Queue()

        def work():
            try:
                r = task_engine.run_action(t, ctx)
                q.put(r if isinstance(r, tuple) else (True, ""))
            except Exception as exc:
                q.put((False, f"{type(exc).__name__}: {exc}"))

        threading.Thread(target=work, daemon=True).start()
        self.after(120, lambda: self._run_task_poll(t, q))

    def _run_task_poll(self, t, q):
        try:
            ok, msg = q.get_nowait()
        except queue.Empty:
            self.after(120, lambda: self._run_task_poll(t, q))
            return
        except Exception:
            ok, msg = False, "任务执行失败"
        t["last_run"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        t["run_count"] = int(t.get("run_count", 0)) + 1
        task_engine.refresh_next(t, started_at=self._task_started_at)
        try:
            self._task_log.add(t, ok, msg)
        except Exception as exc:
            _swallow('vstart_clone._run_task_poll', exc)
        return ok, msg

    def _hotkey_tokens(self, text: str) -> set[str]:
        """把 'Ctrl+Alt+S' 规范化为对比用的按键集合。"""
        return set(p.strip().lower() for p in text.split("+") if p.strip())

    def _hotkey_codes(self, key: str) -> list[int]:
        """把热键文本编译成 VK 码列表并缓存，轮询里不再重复解析字符串。"""
        cache = getattr(self, "_hk_code_cache", None)
        if cache is None:
            cache = self._hk_code_cache = {}
        codes = cache.get(key)
        if codes is None:
            codes = []
            for t in self._hotkey_tokens(key):
                c = _vk_of_token(t)
                if not c:
                    codes = []
                    break
                codes.append(c)
            cache[key] = codes
        return codes

    @staticmethod
    def _hotkey_held(codes: list[int]) -> bool:
        """传入 VK 码列表，判断是否全部处于按下状态。"""
        if not codes:
            return False
        gak = ctypes.windll.user32.GetAsyncKeyState
        for c in codes:
            if not gak(c) & 0x8000:
                return False
        return True

    def _tick_geom_guard(self):
        """窗口实际尺寸和内部布局尺寸不一致时纠回来（否则底部「新建栏目」和底栏会被切掉）。"""
        try:
            if self.winfo_exists() and self.state() == "normal" and not (
                    self._resizing or self._resizing_h or self._resizing_corner):
                w, h = self.winfo_width(), self.winfo_height()
                if abs(w - self.cur_w) > 4 or abs(h - self.cur_h) > 4:
                    self.geometry(f"{self.cur_w}x{self.cur_h}+{self.winfo_x()}+{self.winfo_y()}")
                    self._render()
        except Exception as exc:
            _swallow('vstart_clone._tick_geom_guard', exc)
        try:
            self._geom_guard_id = self.after(3000 if not self._main_visible() else 1000,
                                             self._tick_geom_guard)
        except Exception as exc:
            _swallow('vstart_clone._tick_geom_guard', exc)

    def _tick_hotkeys(self):
        """每 120ms 轮询已启用热键，边沿触发（按下瞬间执行一次）。"""
        try:
            held_now = set()
            if self.cfg["options"].get("hotkey_enabled", True):
                for h in self.cfg.get("hotkeys", []):
                    if not h.get("enabled", True):
                        continue
                    key = h.get("key", "")
                    if not key:
                        continue
                    codes = self._hotkey_codes(key)
                    if self._hotkey_held(codes):
                        held_now.add(key)
                        if key not in self._last_hotkeys:
                            self._fire_hotkey(h)
            self._last_hotkeys = held_now
            # 鼠标中键：全局激活/隐藏
            self._tick_middle()
            # 靠边隐藏后，鼠标移到屏幕边缘自动恢复窗口
            if getattr(self, "_edge_hidden", False) and self.cfg["options"].get("auto_hide_edge"):
                try:
                    pt = wintypes.POINT()
                    ctypes.windll.user32.GetCursorPos(ctypes.byref(pt))
                    sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
                    side = getattr(self, "_edge_side", "left")
                    if getattr(self, "_edge_wait_leave", False):
                        far = {
                            "left": pt.x > 30,
                            "right": pt.x < sw - 31,
                            "top": pt.y > 30,
                            "bottom": pt.y < sh - 31,
                        }.get(side, True)
                        if not far:
                            near = False
                        else:
                            self._edge_wait_leave = False
                            near = False
                    else:
                        near = {
                            "left": pt.x <= 6,
                            "right": pt.x >= sw - 7,
                            "top": pt.y <= 6,
                            "bottom": pt.y >= sh - 7,
                        }.get(side, False)
                    if near:
                        # 「延迟弹出」：贴边停留 N 毫秒后才滑出，0 表示立即
                        if getattr(self, "_edge_popup_id", None) is None:
                            try:
                                delay = max(0, int(self.cfg["options"].get("popup_delay", "0") or 0))
                            except Exception:
                                delay = 0
                            self._edge_popup_id = self.after(delay, self._edge_popup_fire)
                    else:
                        if getattr(self, "_edge_popup_id", None) is not None:
                            try:
                                self.after_cancel(self._edge_popup_id)
                            except Exception as exc:
                                _swallow('vstart_clone._tick_hotkeys', exc)
                            self._edge_popup_id = None
                except Exception as exc:
                    _swallow('vstart_clone._tick_hotkeys', exc)
        except Exception:
            if os.environ.get("VSTART_HK_DEBUG"):
                _log_error("hotkey tick failed\n" + traceback.format_exc())
        finally:
            if not getattr(self, "_closing", False):
                self._tick_hotkeys_id = self.after(self._hotkey_tick_interval(),
                                                   self._tick_hotkeys)

    def _hotkey_tick_interval(self) -> int:
        """轮询间隔：要用热键/中键时才 40ms，纯待机放慢，窗口收起来后放得更慢。

        三段式而不是把所有 after 合成一个固定 tick：
        热键要的是响应速度（40ms），DROP/几何自检要的是省电（几百 ms~几秒），
        混在一个 100ms 循环里既拖慢热键，也不比现在省多少——实测空闲
        单核占用只有 0.9%，真正的开销在窗口可见时的高频检测。
        """
        opt = self.cfg.get("options") or {}
        if getattr(self, "_edge_hidden", False):
            return 40          # 贴边隐藏后要盯着鼠标回来
        if not self._main_visible():
            return 150         # 收进托盘/最小化：热键慢一点也察觉不到
        fast = bool(opt.get("middle_click_toggle"))
        if opt.get("hotkey_enabled", True):
            for h in self.cfg.get("hotkeys", []):
                if h.get("enabled", True) and h.get("key"):
                    fast = True
                    break
        return 40 if fast else 150

    def _edge_popup_fire(self):
        self._edge_popup_id = None
        if self._edge_hidden:
            self._edge_restore()

    def _edge_restore(self):
        if not self._edge_hidden:
            return
        side = getattr(self, "_edge_side", "left")
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        x, y = self.winfo_x(), self.winfo_y()
        if side == "left":
            x = 0
        elif side == "right":
            x = sw - self.cur_w
        elif side == "top":
            y = 0
        elif side == "bottom":
            y = sh - self.cur_h
        self._edge_hidden = False
        self._edge_wait_leave = False
        self._cancel_autohide()
        self._animate_to(x, y)
        self.lift()
        self._render()

    def _fire_hotkey(self, h):
        if os.environ.get("VSTART_HK_DEBUG"):
            _log_error(f"fire hotkey {h!r}")
        # 「唤醒栏目」：把主窗口叫出来并切到指定分页/栏目
        if h.get("wake_cat") and h.get("page") is not None and h.get("cat") is not None:
            try:
                self._wake_category(int(h["page"]), int(h["cat"]))
                return
            except Exception as exc:
                _swallow('vstart_clone._fire_hotkey.wake', exc)
        # 小程序（插件）：按 key 直接拉起
        if h.get("plugin"):
            key = str(h["plugin"])
            if key == "screenshot":
                # 截图是"按一下直接框选"，不是"把窗口调出来"
                _fire_shot()
                return
            try:
                self._launch_plugin_by_key(key)
                return
            except Exception as exc:
                _swallow('vstart_clone._fire_hotkey', exc)
        # 优先按「选程序」记下的条目坐标启动，名字或路径改了也不受影响
        try:
            if h.get("page") is not None and h.get("cat") is not None and h.get("idx") is not None:
                ent = self.cfg["pages"][h["page"]]["cats"][h["cat"]]["entries"][h["idx"]]
                if isinstance(ent, dict):
                    if not security.require_folder_pwd(self, str(ent.get("path", ""))):
                        return
                    launch_entry(ent)
                    return
        except Exception as exc:
            _swallow('vstart_clone._fire_hotkey', exc)
        target = (h.get("link") or "").strip()
        if not target:
            return
        if not security.require_folder_pwd(self, target):
            return
        launch_entry({"path": target, "name": h.get("note") or Path(target).stem})

    # ---------- 主菜单功能 ----------
    # ---------- 插件：与原版一致，直接启动 Plugins 目录中的插件 exe ----------
    def _plugins(self, force: bool = False) -> list:
        # 发现插件要扫目录、读 explain.ini、stat exe。列表里带 `!图标`
        # 的条目每次重绘都会走到这里，所以扫描结果缓存 15 秒。
        #
        # 注意 force=True 是同步扫盘，只给「重新扫描」这类显式动作和启动预热用；
        # 打开插件菜单不再走它 —— 原版安装目录可能落在网络盘/掉线的移动盘上，
        # 点一下要让主线程等几秒，界面直接假死。
        cache = getattr(self, "_plugins_cache", None)
        now = time.monotonic()
        if force or cache is None or now - cache[0] > 15.0:
            try:
                roots = plugin_host.default_roots(APP_DIR)
                found = plugin_host.discover(roots)
            except Exception:
                found = []
            self._plugins_cache = (now, found)
        else:
            found = list(cache[1])
        # 原版 NoRunMiniClock：不运行液晶时钟面板，此时插件菜单里不列出它
        if self.cfg["options"].get("no_run_miniclock"):
            found = [p for p in found
                     if "lcdclock" not in str(p.key).lower()
                     and "液晶" not in str(p.name or "")]
        # 手动排序（栏目排序对话框里拖出来的）：列进 plugin_order 的按其中顺序排前面
        order = [str(k) for k in (self.cfg["options"].get("plugin_order") or [])]
        if order:
            rank = {k: i for i, k in enumerate(order)}
            found = sorted(found, key=lambda p: rank.get(str(p.key), len(order)))
        return found

    def _open_plugin_menu(self, x: int, y: int):
        self._close_popup()
        try:
            # 只读缓存：扫描在后台线程里做（_plugins_refresh_async），
            # 点开菜单这一下不再碰磁盘，慢盘/网络盘上也不会把界面卡住。
            self._popup_win = PluginMenu(self, self._plugins(), self._launch_plugin, x, y)
            self._lbtn_prev = True
            self._kick_outside_watch()
            self._plugins_refresh_async()
        except Exception as exc:
            messagebox.showerror("插件", f"打开插件菜单失败：{exc}", parent=self)

    def _plugins_refresh_async(self) -> None:
        """后台重扫插件目录，扫完替换缓存（下次打开菜单就能看到新插件）。"""
        if getattr(self, "_plugins_scanning", False):
            return
        self._plugins_scanning = True

        def work():
            found = None
            try:
                found = plugin_host.discover(plugin_host.default_roots(APP_DIR))
            except Exception as exc:                     # noqa: BLE001
                _swallow('vstart_clone._plugins_refresh_async', exc)

            def done():
                self._plugins_scanning = False
                if found is not None:
                    self._plugins_cache = (time.monotonic(), found)
            try:
                self.after(0, done)
            except Exception:                            # noqa: BLE001
                self._plugins_scanning = False

        threading.Thread(target=work, daemon=True).start()

    def _launch_plugin(self, plugin):
        err = plugin_host.launch(plugin)
        if err:
            messagebox.showerror("插件", f"启动“{plugin.name}”失败：\n{err}", parent=self)

    # ---------- 左上齿轮：把当前栏目弹成快捷菜单（原版行为） ----------
    def _open_syslink_menu(self, x: int, y: int) -> None:
        cats = self._cur_page().get("cats", [])
        if not cats:
            return
        ci = self.cfg.get("expanded")
        if ci is None or not (0 <= ci < len(cats)):
            ci = self.selected[0] if self.selected and self.selected[0] < len(cats) else 0
        cat = cats[ci]
        entries = cat.get("entries", [])
        m = tk.Menu(self, tearoff=0)
        if not entries:
            m.add_command(label="（本栏目还没有快捷方式）", state="disabled")
        for ei, e in enumerate(entries):
            name = str(e.get("name") or "")
            if not name and not e.get("path"):
                continue
            img = None
            try:
                img = self._app_icon(e, 16)
            except Exception:
                img = None
            kw = {"label": name or str(e.get("path") or ""),
                  "command": lambda r=(ci, ei): self._do_launch(r)}
            if img is not None:
                kw.update(image=img, compound="left")
            m.add_command(**kw)
        self._menu_open = True
        try:
            m.tk_popup(x, y)
        finally:
            self._menu_open = False
            m.grab_release()

    def _desktoplite_guard(self) -> None:
        """替桌面助手收尾：它被任务管理器结束 / 崩溃后，把图标还回桌面。

        桌面助手是独立进程，强杀时它的 atexit 不会执行，桌面图标就会一直
        藏着。这里每 30 秒看一眼它留的会话标记：标记说"还持有条目"、
        pid 却已经不在了，就拉起 `--plugin desktoplite --release` 收尾
        （只改属性、不建窗口，跑完即退）。
        """
        try:
            if not getattr(self, "_closing", False):
                marker = CONFIG_DIR / "desktoplite_session.json"
                data = {}
                if marker.exists():
                    try:
                        data = json.loads(marker.read_text(encoding="utf-8"))
                    except Exception as exc:               # noqa: BLE001
                        _swallow('vstart_clone._desktoplite_guard.read', exc)
                        data = {}
                if isinstance(data, dict) and data.get("dirty"):
                    try:
                        pid = int(data.get("pid") or 0)
                    except (TypeError, ValueError):
                        pid = 0
                    if pid and not _pid_alive(pid):
                        if getattr(sys, "frozen", False):
                            cmd = [sys.executable, "--plugin", "desktoplite", "--release"]
                        else:
                            cmd = [sys.executable,
                                   str(Path(__file__).resolve()),
                                   "--plugin", "desktoplite", "--release"]
                        _crash_write("desk", "助手 pid=%d 已退出，请求释放" % pid)
                        subprocess.Popen(cmd, close_fds=True)
                        # 给子进程一点时间把标记改干净，别每轮都拉一次
                        self._desk_guard_cool = time.time() + 20
        except Exception as exc:                           # noqa: BLE001
            _swallow('vstart_clone._desktoplite_guard', exc)
        if not getattr(self, "_closing", False):
            try:
                self.after(30000, self._desktoplite_guard)
            except Exception as exc:                       # noqa: BLE001
                _swallow('vstart_clone._desktoplite_guard.sched', exc)

    def _launch_syslink(self, entry: dict) -> None:
        if not security.require_folder_pwd(self, str(entry.get("path", ""))):
            return
        err = launch_entry(entry, self.cfg["options"])
        if err:
            messagebox.showerror("系统链接", f"执行“{entry.get('name')}”失败：\n{err}", parent=self)

    def _reload_syslinks(self) -> None:
        try:
            syslinks.store_path().unlink()
        except Exception as exc:
            _swallow('vstart_clone._reload_syslinks', exc)
        syslinks.load()
        messagebox.showinfo("系统链接", "已从 SysLink.vss 重新载入。", parent=self)

    def _dlg_syslinks(self) -> None:
        from tkinter import simpledialog
        items = syslinks.load()
        d = tk.Toplevel(self)
        d.title("编辑系统链接")
        d.transient(self)
        d.resizable(False, False)
        d.geometry("430x360")

        tk.Label(d, text="这里就是左上齿轮里的快捷方式，可自由增删改。",
                 font=("Microsoft YaHei", 8), fg="#555555").pack(anchor="w", padx=8, pady=(8, 2))
        body = tk.Frame(d)
        body.pack(fill="both", expand=True, padx=8)
        lb = tk.Listbox(body, font=("Microsoft YaHei", 9), exportselection=False)
        sb = tk.Scrollbar(body, command=lb.yview)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        def refresh(sel=0):
            lb.delete(0, "end")
            for it in items:
                lb.insert("end", f"{it.get('name')}    →  {it.get('target')}")
            if items:
                i = max(0, min(sel, len(items) - 1))
                lb.selection_clear(0, "end")
                lb.selection_set(i)
                lb.see(i)

        def selected():
            s = lb.curselection()
            return s[0] if s else None

        def add():
            name = simpledialog.askstring("系统链接", "名称：", parent=d)
            if not name:
                return
            target = simpledialog.askstring(
                "系统链接", "命令或路径（支持 #ShutDown、#MonitorOff、>1+、?appwiz.cpl）：", parent=d)
            if not target:
                return
            icon = simpledialog.askstring("系统链接", "图标（可留空，如 #System\\ShutDown）：",
                                          parent=d) or ""
            items.append({"name": name, "target": target, "icon": icon})
            syslinks.save(items)
            refresh(len(items) - 1)

        def edit():
            i = selected()
            if i is None:
                return
            it = items[i]
            name = simpledialog.askstring("系统链接", "名称：", initialvalue=it.get("name", ""), parent=d)
            if name is None:
                return
            target = simpledialog.askstring("系统链接", "命令或路径：",
                                            initialvalue=it.get("target", ""), parent=d)
            if not target:
                return
            icon = simpledialog.askstring("系统链接", "图标：",
                                          initialvalue=it.get("icon", ""), parent=d)
            items[i] = {"name": name or target, "target": target, "icon": icon or ""}
            syslinks.save(items)
            refresh(i)

        def remove():
            i = selected()
            if i is None:
                return
            if messagebox.askyesno("系统链接", "删除选中的系统链接？", parent=d):
                del items[i]
                syslinks.save(items)
                refresh(i)

        def move(delta):
            i = selected()
            if i is None:
                return
            j = i + delta
            if 0 <= j < len(items):
                items[i], items[j] = items[j], items[i]
                syslinks.save(items)
                refresh(j)

        bar = tk.Frame(d)
        bar.pack(fill="x", padx=8, pady=6)
        for text, cmd in (("新增", add), ("编辑", edit), ("删除", remove),
                          ("上移", lambda: move(-1)), ("下移", lambda: move(1))):
            tk.Button(bar, text=text, width=6, command=cmd).pack(side="left", padx=2)
        tk.Button(bar, text="关闭", width=6, command=d.destroy).pack(side="right")

        lb.bind("<Double-Button-1>", lambda _e: edit())
        refresh()

    def _main_feature(self, key):
        # 取消“启动锁定”前需要锁定口令
        if (key == "lock_start" and self.cfg["options"].get("lock_start")
                and not security.require_lock_pwd(self)):
            return
        handlers = {
            "advanced": self._dlg_advanced,
            "hotkey_manage": self._dlg_hotkeys,
            "task_manage": self._dlg_tasks,
            "feiq": self._open_feiq,
            "folder_guard": self._dlg_folder_guard,
            "check_update": self._check_upgrade,
            "skin_manager": self._dlg_skins,
            "support": lambda: menu_features.open_help(menu_features.SUPPORT_URL),
            "about": self._about,
            "export_diag": self._export_diag,
            "exit": self._quit_app,
        }
        h = handlers.get(key)
        if h:
            h()

    def _check_upgrade(self):
        """原版「检查升级(&U)...」：查一次最新版本，用原版那几句话回报结果。

        原版是 VStart.exe + UpDate.exe 去 3lsoft 服务器取版本号，这里换成
        GitHub Release 的 tag。查询放后台线程，界面不卡；结果回主线程弹框。
        """
        cur = menu_features.APP_VERSION

        def worker():
            try:
                info = menu_features.fetch_latest_release()
            except Exception:
                info = None
            try:
                self.after(0, lambda: self._upgrade_result(info, cur))
            except Exception as exc:
                _swallow('vstart_clone._check_upgrade', exc)

        threading.Thread(target=worker, daemon=True).start()

    def _upgrade_result(self, info, cur: str):
        if not info:
            messagebox.showerror("检查升级",
                                 "检查升级过程中发生错误。\n\n请检查网络后重试。",
                                 parent=self)
            return
        tag = info.get("tag") or ""
        if not tag:
            messagebox.showinfo("检查升级", "没有找到可用更新。", parent=self)
            return
        if menu_features.ver_tuple(tag) <= menu_features.ver_tuple(cur):
            messagebox.showinfo("检查升级",
                                f"当前版本已经是最新的。\n\n当前版本：v{cur}",
                                parent=self)
            return
        notes = (info.get("notes") or "").strip()
        if len(notes) > 500:
            notes = notes[:500] + "…"
        msg = f"发现最新版本 {tag}\n当前版本：v{cur}"
        if notes:
            msg += f"\n\n更新内容：\n{notes}\n"
        msg += "\n现在登陆官方网站下载最新版本？"
        if messagebox.askyesno("检查升级", msg, parent=self):
            menu_features.open_help(info.get("url") or menu_features.UPDATE_URL)

    def _open_feiq(self):
        """右键菜单直接打开局域网互通，省得去工具栏插件菜单里找。"""
        for p in self._plugins():
            if p.key == "feiq":
                err = plugin_host.launch(p)
                if err:
                    messagebox.showerror("局域网互通", f"启动失败：\n{err}", parent=self)
                return
        messagebox.showinfo("局域网互通", "没有找到飞秋插件。", parent=self)

    def _export_diag(self):
        """一键导出诊断报告：版本 / 环境 / 配置摘要 / 最近 50 条日志。

        用户反馈问题时把这份 txt 发过来，就不用再远程翻日志了。
        """
        import platform
        lines: list[str] = []

        def add(k, v):
            lines.append(f"{k}: {v}")

        lines.append("=" * 60)
        lines.append("MStart · 诊断报告")
        lines.append("=" * 60)
        add("生成时间", time.strftime("%Y-%m-%d %H:%M:%S"))
        exe = Path(sys.executable)
        add("运行方式", "打包 exe" if getattr(sys, "frozen", False) else "源码")
        add("程序路径", str(exe))
        try:
            add("程序大小", f"{exe.stat().st_size:,} 字节")
            add("程序修改时间", time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(exe.stat().st_mtime)))
        except Exception as e:
            add("程序信息", f"读取失败 {e}")
        add("进程 PID", os.getpid())
        add("启动耗时", f"{getattr(self, '_boot_ms', 0)} ms")
        add("已运行", f"{int(time.time() - getattr(self, '_t0', time.time()))} s")
        add("重启次数(环境变量)", os.environ.get("VSTART_RESTART_COUNT", "0"))

        lines.append("")
        lines.append("--- 运行环境 ---")
        add("Python", sys.version.replace("\n", " "))
        add("Tk", str(getattr(self, "tk", None) and self.tk.call("info", "patchlevel")))
        add("操作系统", platform.platform())
        add("Windows 版本号", platform.version())
        try:
            u = ctypes.windll.user32
            g = ctypes.windll.gdi32
            add("屏幕分辨率", f"{u.GetSystemMetrics(0)}x{u.GetSystemMetrics(1)}")
            add("显示器数量", u.GetSystemMetrics(80))
            u.GetDC.restype = ctypes.c_void_p
            u.GetDC.argtypes = [ctypes.c_void_p]
            g.GetDeviceCaps.restype = ctypes.c_int
            g.GetDeviceCaps.argtypes = [ctypes.c_void_p, ctypes.c_int]
            hdc = u.GetDC(None)
            add("系统 DPI", f"{g.GetDeviceCaps(hdc, 88)} (96 = 100%)")
            u.ReleaseDC(None, hdc)
        except Exception as e:
            add("屏幕信息", f"获取失败 {e}")
        try:
            # 0=unaware 1=system 2=per-monitor
            pv = ctypes.c_int(0)
            ctypes.windll.shcore.GetProcessDpiAwareness(None, ctypes.byref(pv))
            add("DPI 感知级别", {0: "unaware（系统位图放大）", 1: "system aware",
                                  2: "per-monitor aware"}.get(pv.value, pv.value))
        except Exception as e:
            add("DPI 感知级别", f"unknown ({e})")
        try:
            add("内存占用", f"{self._proc_mem_mb():.1f} MB")
        except Exception as exc:
            _swallow('vstart_clone._export_diag', exc)
        try:
            import psutil  # noqa: F401
            add("psutil", "可用")
        except Exception:
            add("psutil", "未安装（内存数据由 Win32 读取）")

        lines.append("")
        lines.append("--- 配置摘要 ---")
        cfg = self.cfg
        add("配置版本", cfg.get("version", "?"))
        add("配置文件", str(CONFIG_FILE))
        try:
            add("配置大小", f"{CONFIG_FILE.stat().st_size:,} 字节")
        except Exception as exc:
            _swallow('vstart_clone._export_diag', exc)
        pages = cfg.get("pages") or []
        add("栏目数", len(pages))
        total = 0
        for p in pages:
            sub = []
            for c in (p.get("cats") or []):
                n = len([e for e in (c.get("entries") or []) if e])
                total += n
                sub.append(f"{c.get('name', '?')} {n} 条")
            lines.append(f"  · {p.get('name', '?')}: {len(p.get('cats') or [])} 分类 / " + ("；".join(sub) or "空"))
        add("应用条目总数", total)
        opt = cfg.get("options") or {}
        for k in ("width", "height", "skin", "list_alpha", "tray_mode", "auto_hide_edge",
                  "desktop_pin", "sort_by_frequency", "tray_start_hide", "hk_at_mouse"):
            add(f"options.{k}", opt.get(k))
        if opt.get("hotkey"):
            add("热键", opt.get("hotkey"))
        add("计划任务数", len(cfg.get("tasks") or []))
        add("备份文件", ", ".join(sorted(p.name for p in CONFIG_DIR.glob("launcher.json.bak*"))) or "无")
        snaps = sorted((CONFIG_DIR / "crash_snapshots").glob("*.json")) if (CONFIG_DIR / "crash_snapshots").exists() else []
        add("崩溃配置快照", f"{len(snaps)} 份" + (f"（最近 {snaps[-1].name}）" if snaps else ""))

        lines.append("")
        lines.append("--- 模块检查 ---")
        for name in ("web_link", "menu_features", "search_index", "plugin_host", "task_engine",
                     "skin_codec", "app_paths", "vicon", "security", "syslinks"):
            mod = sys.modules.get(name)
            add(name, "已加载" if mod else "未加载")
        try:
            import win32gui  # noqa: F401
            add("pywin32", "可用")
        except Exception as e:
            add("pywin32", f"不可用 {e}")
        try:
            from PIL import Image  # noqa: F401
            import PIL
            add("Pillow", getattr(PIL, "__version__", "?"))
        except Exception as e:
            add("Pillow", f"不可用 {e}")
        add("插件数", len(self._plugins()) if hasattr(self, "_plugins") else "?")
        add("索引状态", ("加载中" if getattr(self, '_idx_loading', False)
                        else ("就绪" if getattr(self, '_idx_ready', False) else "未加载（懒加载，首次搜索时读入）"))
                       + f"，条目 {len(self.search_index.paths):,}")

        lines.append("")
        lines.append("--- 最近日志（crash.log 尾部 50 条）---")
        log = LOG_DIR / "crash.log"
        try:
            tail = log.read_text(encoding="utf-8", errors="replace").splitlines()[-50:]
            lines.extend(tail or ["（空）"])
        except Exception as e:
            lines.append(f"（读取失败：{e}）")

        outdir = CONFIG_DIR / "diagnostics"
        try:
            outdir.mkdir(parents=True, exist_ok=True)
            fp = outdir / f"diag_{time.strftime('%Y%m%d_%H%M%S')}.txt"
            fp.write_text("\n".join(lines), encoding="utf-8")
        except Exception as e:
            messagebox.showerror("导出诊断报告", f"写入失败：\n{e}", parent=self)
            return
        try:
            os.startfile(str(outdir))
        except Exception as exc:
            _swallow('vstart_clone._export_diag', exc)
        try:
            self._toast_hint(f"诊断报告已导出：config\\diagnostics\\{fp.name}", 3500)
        except Exception:
            messagebox.showinfo("导出诊断报告", f"已保存到：\n{fp}", parent=self)

    def _proc_mem_mb(self) -> float:
        """当前进程工作集内存（MB）：优先 psutil，失败退回 Win32。"""
        try:
            import psutil
            return psutil.Process().memory_info().rss / 1048576.0
        except Exception as exc:
            _swallow('vstart_clone._proc_mem_mb', exc)
        class PMC(ctypes.Structure):
            _fields_ = [("cb", ctypes.c_ulong), ("PageFaultCount", ctypes.c_ulong),
                        ("PeakWorkingSetSize", ctypes.c_size_t), ("WorkingSetSize", ctypes.c_size_t),
                        ("QuotaPeakPagedPoolUsage", ctypes.c_size_t), ("QuotaPagedPoolUsage", ctypes.c_size_t),
                        ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t), ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
                        ("PagefileUsage", ctypes.c_size_t), ("PeakPagefileUsage", ctypes.c_size_t)]
        pmc = PMC()
        pmc.cb = ctypes.sizeof(PMC)
        h = ctypes.windll.kernel32.GetCurrentProcess()
        if ctypes.windll.psapi.GetProcessMemoryInfo(h, ctypes.byref(pmc), pmc.cb):
            return pmc.WorkingSetSize / 1048576.0
        return 0.0

    def _about(self):
        messagebox.showinfo("关于 " + APP_TITLE,
            f"{APP_TAGLINE}\n\n"
            "功能：栏目/应用自建与管理、双击启动、\n"
            "完整菜单（窗口控制/热键/计划任务/皮肤等）、\n"
            ".vst 配置读写。\n\n"
            "———————— 声明 ————————\n"
            "1. 本软件为免费软件，禁止任何形式的贩卖、倒卖、\n"
            "   付费代装或捆绑销售。\n"
            "2. 版权归作者所有，保留一切权利。\n"
            "3. 转发、转载、二次分发请保留本声明，并注明\n"
            "   项目地址：\n"
            f"   {PROJECT_URL}\n\n"
            "配置保存在 config/launcher.json", parent=self)

    def _dlg_advanced(self):
        AdvancedDialog(self, self.cfg, save_cfg, self._apply_options).show()

    def _dlg_hotkeys(self):
        HotkeyDialog(self, self.cfg, save_cfg).show()

    def _dlg_tasks(self):
        task_ui.TaskDialog(self, self.cfg, save_cfg, apps=self._apps_list(),
                           on_change=self._task_sync).show()

    def _dlg_folder_guard(self):
        """文件夹保护：口令设置 + 受保护文件夹管理（默认口令 12345）。"""
        security.dialog_folder_guard(self)
    def _apply_skin(self, name: str) -> None:
        """切换皮肤并立刻重画主窗口。"""
        self.cfg["options"]["skin"] = name
        for k in [k for k in list(self.images)
                  if k.startswith(("__frame", "__overlay", "__barrow", "__tabbar"))]:
            del self.images[k]
        cache = self.__dict__.get("_pil_cache") or {}
        for k in [k for k in list(cache) if k.startswith(("__frameimg", "__bar"))]:
            del cache[k]
        self._skin_cache_name = None
        self._skin_cache_obj = None
        save_cfg(self.cfg)
        try:
            self._render()
        except Exception as exc:
            _swallow('vstart_clone._apply_skin', exc)

    def _dlg_skins(self):
        """原版皮肤管理窗口：左侧树(本地/在线/皮肤中心) + 右侧皮肤介绍预览 + 更换/删除。"""
        names = menu_features.list_skins()
        if DEFAULT_SKIN in names:
            names = [DEFAULT_SKIN] + [s for s in names if s != DEFAULT_SKIN]
        if not names:
            names = [DEFAULT_SKIN]
        skins = names
        d = tk.Toplevel(self)
        d.title("皮肤管理")
        d.transient(self)
        d.resizable(False, False)
        d.geometry("575x500+%d+%d" % (
            (self.winfo_screenwidth() - 575) // 2, (self.winfo_screenheight() - 500) // 2))
        d._previews = []

        # 左侧树
        left = tk.Frame(d, bd=2, relief="groove")
        left.place(x=12, y=12, width=175, height=430)
        tree = ttk.Treeview(left, show="tree")
        tree.pack(fill="both", expand=True)
        local = tree.insert("", "end", iid="local", text="本地皮肤", open=True)
        for s in skins:
            label = f"{s}（默认）" if s == DEFAULT_SKIN else s
            tree.insert(local, "end", iid="skin:" + s, text=label)
        tree.insert("", "end", iid="online", text="在线皮肤")
        tree.insert("", "end", iid="center", text="皮肤中心")

        # 右侧介绍区
        right = tk.LabelFrame(d, text="皮肤介绍", font=("Microsoft YaHei", 9, "bold"),
                              bd=2, relief="groove")
        right.place(x=196, y=12, width=367, height=430)
        pic = tk.Label(right)
        pic.place(x=10, y=28, width=250, height=300)
        info = tk.Label(right, text="", justify="left", anchor="w",
                        font=("Microsoft YaHei", 9))
        info.place(x=10, y=336, width=345, height=48)
        btnf = tk.Frame(right); btnf.place(x=190, y=384)
        cur = {"name": None}

        def show_preview(name):
            cur["name"] = name
            skdir = menu_features.skin_dir(name)
            pre = skdir / "pre.gif"
            if name == "默认" or not pre.exists():
                # 没有 pre.gif 时用皮肤自身的 BMP 现拼一张预览
                img = self._skin_preview(name)
                if img is not None:
                    d._previews.append(img)
                    pic.config(image=img)
                else:
                    pic.config(image="")
            else:
                try:
                    img = tk.PhotoImage(file=str(pre))
                    d._previews.append(img)
                    pic.config(image=img)
                except Exception:
                    pic.config(image="")
            # 读取作者/日期
            author, date = "未知", "未知"
            info_txt = skdir / "pre.txt"
            if info_txt.exists():
                try:
                    for line in info_txt.read_text(encoding="gbk", errors="ignore").splitlines():
                        if "作者" in line: author = line.split("：")[-1].split(":")[-1].strip()
                        if "日期" in line: date = line.split("：")[-1].split(":")[-1].strip()
                except Exception as exc:
                    _swallow('vstart_clone.show_preview', exc)
            info.config(text=f"作者：{author}\n日期：{date}")

        def do_change():
            name = cur["name"]
            if not name:
                messagebox.showinfo("皮肤管理", "请先选择一个皮肤。", parent=d)
                return
            self._apply_skin(name)
            messagebox.showinfo("皮肤管理", f"已切换皮肤：{name}", parent=d)

        def do_delete():
            name = cur["name"]
            if not name:
                messagebox.showinfo("皮肤管理", "请先选择一个皮肤。", parent=d)
                return
            if name in ("默认", DEFAULT_SKIN):
                messagebox.showinfo("皮肤管理", f"默认皮肤“{DEFAULT_SKIN}”不可删除。", parent=d)
                return
            if messagebox.askyesno("皮肤管理", f"删除皮肤“{name}”？", parent=d):
                skdir = next((r / name for r in self._skin_roots() if (r / name).is_dir()), None)
                if skdir is None:
                    messagebox.showinfo("皮肤管理", "找不到该皮肤目录。", parent=d)
                    return
                try:
                    import shutil
                    shutil.rmtree(skdir)
                    tree.delete("skin:" + name)
                    show_preview("")
                    messagebox.showinfo("皮肤管理", "皮肤已删除。", parent=d)
                except Exception as e:
                    messagebox.showinfo("皮肤管理", f"删除失败：{e}", parent=d)

        tk.Button(btnf, text="更换(C)", width=10, command=do_change).pack(side="left", padx=4)
        tk.Button(btnf, text="删除(D)", width=10, command=do_delete).pack(side="left", padx=4)

        def on_sel(_):
            s = tree.selection()
            if s and s[0].startswith("skin:"):
                show_preview(s[0][5:])
        tree.bind("<<TreeviewSelect>>", on_sel)
        cur_skin = str(self.cfg["options"].get("skin") or "默认")
        if cur_skin not in skins:
            cur_skin = skins[0] if skins else "默认"
        tree.selection_set("skin:" + cur_skin)
        show_preview(cur_skin)

        tk.Button(d, text="关闭", width=10, command=d.destroy).place(x=480, y=452)
        d.grab_set()
        d.wait_window()

    # ---------- 栏目右键功能 ----------
    def _cat_feature(self, key, ci):
        cats = self._cur_page()["cats"]
        if ci >= len(cats):
            return
        # 栏目级外观开关：真正作用到该栏目，并触发重绘
        if key == "cat_encrypt":
            security.toggle_category_encrypt(self, ci)
            return
        if key in ("big_icon", "label_right", "hide_cat", "allow_row"):
            cat = cats[ci]
            cat[key] = not cat.get(key, False)
            save_cfg(self.cfg)
            self._render()
            return
        handlers = {
            "new_cat": self._new_cat,
            "cat_sort": lambda: self._sort_cats(ci),
            "cat_copy": lambda: self._copy_cat(ci),
            "move_tab": lambda: self._move_tab(ci),
            "del_cat": lambda: self._del_cat(ci),
            "spacing": self._dlg_spacing,
            "cat_view": self._dlg_cat_view,
            "more_appearance": self._dlg_advanced,
            "import_bookmarks": lambda: self._import_browser_bookmarks(ci),
            "scan_drives": lambda: self._scan_exe(ci),
        }
        h = handlers.get(key)
        if h:
            h()

    def _sort_cats(self, ci):
        cats = self._cur_page()["cats"]

        def changed():
            save_cfg(self.cfg)
            self._render()

        def plugins_changed(keys):
            self.cfg["options"]["plugin_order"] = list(keys)
            save_cfg(self.cfg)
            self._render()

        CatSortDialog(self, cats, changed, plugins=self._plugins(),
                      on_plugin_change=plugins_changed)

    def _dlg_categories(self):
        cats = self._cur_page()["cats"]
        def changed():
            save_cfg(self.cfg)
            self._render()
        CategoryDialog(self, cats, changed)

    def _copy_cat(self, ci):
        cat = self._cur_page()["cats"][ci]
        d = TextDialog(self, "修改/复制栏目", "新栏目名称（复制）：", cat["name"] + " - 副本")
        if d.result:
            new = copy.deepcopy(cat)
            new["name"] = d.result
            self._cur_page()["cats"].append(new)
            self.cfg["expanded"] = len(self._cur_page()["cats"]) - 1
            self.scroll = 0
            self.selected = None
            save_cfg(self.cfg)
            self._render()

    def _move_tab(self, ci):
        d = ChoiceDialog(self, "移动标签", "移动栏目到：", ["上移一位", "下移一位", "移到最前", "移到最后"])
        if not d.result:
            return
        cats = self._cur_page()["cats"]
        delta = {"上移一位": -1, "下移一位": 1}.get(d.result)
        if delta is not None:
            self._move_cat(ci, delta)
        elif d.result == "移到最前":
            cats.insert(0, cats.pop(ci))
            self.cfg["expanded"] = 0
            save_cfg(self.cfg)
            self._render()
        else:
            cats.append(cats.pop(ci))
            self.cfg["expanded"] = len(cats) - 1
            save_cfg(self.cfg)
            self._render()

    def _dlg_spacing(self):
        d = TextDialog(self, "间距调整", "行间距（像素，默认23）：", "23")
        if d.result and d.result.isdigit():
            self.cfg["row_height"] = int(d.result)
            save_cfg(self.cfg)
            self._render()

    def _dlg_cat_view(self):
        """原版“特定视图”：为当前栏目设置独立视图模式。"""
        ci = self.cfg.get("expanded")
        if ci is None or ci >= len(self._cur_page()["cats"]):
            ci = 0
        cats = self._cur_page()["cats"]
        if not cats:
            messagebox.showinfo("特定视图", "请先建立栏目。", parent=self)
            return
        cat = cats[ci]
        cur = cat.get("view_mode", "列表")
        d = ChoiceDialog(self, "特定视图", f"为栏目“{cat['name']}”选择视图模式：",
                         ["列表", "大图标", "详细信息", "横排"])
        if d.result:
            cat["view_mode"] = d.result
            cat["big_icon"] = (d.result == "大图标")
            cat["allow_row"] = (d.result == "横排")
            save_cfg(self.cfg)
            self._render()

    # ---------- 选择图标（VIcon 图标库 / 内置图标 / 自定义文件）----------
    def _choose_icon(self, ci: int, idx: int) -> None:
        try:
            e = self._cur_page()["cats"][ci]["entries"][idx]
        except Exception:
            return
        dlg = IconPickerDialog(self, self._vicon_lib(), str(e.get("icon", "")))
        dlg.grab_set()
        self.wait_window(dlg)
        if dlg.result:
            e["icon"] = dlg.result
            save_cfg(self.cfg)
            self._render()

    def _entry_refs(self) -> list[tuple[int, int]]:
        refs = []
        for ci, cat in enumerate(self._cur_page()["cats"]):
            if cat.get("hide_cat"):
                continue
            for ei in range(len(cat.get("entries", []))):
                refs.append((ci, ei))
        return refs

    def _edit_entry(self, ci: int, idx: int) -> None:
        try:
            e = self._cur_page()["cats"][ci]["entries"][idx]
        except Exception:
            return
        d = AppDialog(self, dict(e))
        if not d.result:
            return
        e.update(d.result)
        save_cfg(self.cfg)
        self._render()

    def _delete_entry(self, ci: int, idx: int) -> None:
        try:
            cat = self._cur_page()["cats"][ci]
            e = cat["entries"][idx]
        except Exception:
            return
        if (self.cfg["options"].get("confirm_delete", True)
                and not messagebox.askyesno(
                    "删除快捷方式", f"确定删除“{e.get('name', '')}”？", parent=self)):
            return
        del cat["entries"][idx]
        self.selected = None
        save_cfg(self.cfg)
        self._render()

    def _open_entry_dir(self, ci: int, idx: int) -> None:
        try:
            e = self._cur_page()["cats"][ci]["entries"][idx]
        except Exception:
            return
        path = str(e.get("path") or "")
        if not path:
            return
        if os.path.isdir(path):
            os.startfile(path)  # noqa: S606 - 用户明确要求打开目录
        elif os.path.isfile(path):
            self._open_in_explorer(path)

    def _copy_entry(self, ci: int, idx: int) -> None:
        try:
            self.cfg["clipboard"] = copy.deepcopy(
                self._cur_page()["cats"][ci]["entries"][idx])
            save_cfg(self.cfg)
        except Exception as exc:
            _swallow('vstart_clone._copy_entry', exc)

    def _entry_of(self, ci: int, idx: int) -> dict:
        try:
            return self._cur_page()["cats"][ci]["entries"][idx]
        except Exception:
            return {}

    def _cut_entry(self, ci: int, idx: int) -> None:
        """剪切 = 复制到内置剪贴板 + 从列表移除（下次粘贴时才真正落到别处）。"""
        e = self._entry_of(ci, idx)
        if not e:
            return
        self.cfg["clipboard"] = copy.deepcopy(e)
        self.cfg["clip_cut"] = {"page": self.cfg.get("current", 0), "cat": ci,
                                "name": e.get("name", ""), "path": e.get("path", "")}
        try:
            del self._cur_page()["cats"][ci]["entries"][idx]
        except Exception as exc:
            _swallow('vstart_clone._cut_entry', exc)
        self.selected = None
        save_cfg(self.cfg)
        self._render()

    def _send_to_recent(self, ci: int, idx: int) -> None:
        e = self._entry_of(ci, idx)
        if not e:
            return
        self.cfg["recent"] = {"title": e.get("name", ""), "path": e.get("path", ""),
                              "icon": e.get("icon", ""), "page": self.cfg.get("current", 0),
                              "cat": ci, "idx": idx}
        save_cfg(self.cfg)
        self._render()

    def _make_desktop_shortcut(self, ci: int, idx: int) -> None:
        """生成桌面快捷方式（.lnk；网址类生成 .url）。"""
        e = self._entry_of(ci, idx)
        if not e:
            return
        name = (e.get("name") or "快捷方式").strip()
        path = str(e.get("path") or "").strip()
        if not path:
            messagebox.showinfo("生成桌面快捷方式", "该快捷方式没有可用的路径。", parent=self)
            return
        desktop = Path(os.path.expanduser("~")) / "Desktop"
        if not desktop.exists():
            desktop = Path(os.path.expanduser("~")) / "桌面"
        try:
            if path.lower().startswith(("http://", "https://", "www.", "ftp://")):
                target = desktop / f"{name}.url"
                target.write_text("[InternetShortcut]\r\nURL=" +
                                  (path if "://" in path else "http://" + path) + "\r\n",
                                  encoding="mbcs", errors="ignore")
            else:
                target = desktop / f"{name}.lnk"
                ps = ("$s=(New-Object -ComObject WScript.Shell).CreateShortcut('%s');"
                      "$s.TargetPath='%s';$s.WorkingDirectory='%s';$s.Save()"
                      % (str(target).replace("'", "''"), path.replace("'", "''"),
                         os.path.dirname(path).replace("'", "''")))
                subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                               creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
                               timeout=20, check=False)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("生成桌面快捷方式", f"失败：{exc}", parent=self)
            return
        messagebox.showinfo("生成桌面快捷方式", f"已生成：\n{target}", parent=self)

    def _move_entry_edge(self, ci: int, idx: int, to_top: bool) -> None:
        try:
            entries = self._cur_page()["cats"][ci]["entries"]
            e = entries.pop(idx)
        except Exception:
            return
        if to_top:
            entries.insert(0, e)
            self.selected = (ci, 0)
        else:
            entries.append(e)
            self.selected = (ci, len(entries) - 1)
        save_cfg(self.cfg)
        self._render()

    def _move_entry_step(self, ci: int, idx: int, delta: int) -> None:
        """上移/下移一位：小程序栏目里调顺序最常用。"""
        try:
            entries = self._cur_page()["cats"][ci]["entries"]
            j = idx + delta
            if j < 0 or j >= len(entries):
                return
            entries[idx], entries[j] = entries[j], entries[idx]
        except Exception:
            return
        self.selected = (ci, j)
        save_cfg(self.cfg)
        self._render()

    def _move_entry_to_cat(self, ci: int, idx: int, tci: int) -> None:
        """把条目整条移到另一个栏目末尾（右键「移动到栏目」，等同 Ctrl 拖过去）。"""
        try:
            cats = self._cur_page()["cats"]
            if not (0 <= ci < len(cats)) or not (0 <= tci < len(cats)) or ci == tci:
                return
            tcat = cats[tci]
            if tcat.get("encrypted") and not tcat.get("_unlocked"):
                messagebox.showinfo("移动", "目标栏目已加密，请先打开它再移动。", parent=self)
                return
            item = cats[ci]["entries"].pop(idx)
            dest = tcat.setdefault("entries", [])
            dest.append(item)
            self.selected = (tci, len(dest) - 1)
            save_cfg(self.cfg)
            self._render()
            self._toast_hint("已移到「%s」" % (tcat.get("name") or ""))
        except Exception as exc:
            _swallow('vstart_clone._move_entry_to_cat', exc)

    def _entry_props(self, ci: int, idx: int) -> None:
        e = self._entry_of(ci, idx)
        if not e:
            return
        path = str(e.get("path") or "")
        size = ""
        try:
            if os.path.isfile(path):
                size = f"{os.path.getsize(path) / 1024:.1f} KB"
            elif os.path.isdir(path):
                size = "文件夹"
        except Exception as exc:
            _swallow('vstart_clone._entry_props', exc)
        lines = [f"标题：{e.get('name', '')}", f"路径：{path or '（无）'}"]
        if e.get("param"):
            lines.append(f"参数：{e['param']}")
        if e.get("workdir"):
            lines.append(f"起始位置：{e['workdir']}")
        if size:
            lines.append(f"大小：{size}")
        messagebox.showinfo("属性", "\n".join(lines), parent=self)

    def _app_menu(self, event, ci: int, idx: int) -> None:
        """快捷项右键菜单：与原版 VStart 一致（删除/剪切/复制/热键/计划任务/…）。"""
        m = tk.Menu(self, tearoff=0)
        m.add_command(**_mn("删除(&D)"), foreground="#c00000",
                      command=lambda: self._delete_entry(ci, idx))
        m.add_separator()
        m.add_command(**_mn("剪切(&T)"), command=lambda: self._cut_entry(ci, idx))
        m.add_command(**_mn("复制(&C)"), command=lambda: self._copy_entry(ci, idx))
        m.add_separator()
        m.add_command(**_mn("设置热键(&K)..."), command=self._dlg_hotkeys)
        m.add_command(**_mn("设置计划任务(&P)..."), command=self._dlg_tasks)
        m.add_command(label="发送到最近使用", command=lambda: self._send_to_recent(ci, idx))
        m.add_command(label="生成桌面快捷方式",
                      command=lambda: self._make_desktop_shortcut(ci, idx))
        # 移到别的栏目（不想按 Ctrl 拖动的话走这里）
        try:
            _cats = self._cur_page()["cats"]
            _sub = tk.Menu(m, tearoff=0)
            _n = 0
            for _i, _c in enumerate(_cats):
                if _i == ci:
                    continue
                _sub.add_command(label=_c.get("name") or "(未命名)",
                                 command=lambda t=_i: self._move_entry_to_cat(ci, idx, t))
                _n += 1
            if _n:
                m.add_cascade(label="移动到栏目…", menu=_sub)
        except Exception as exc:
            _swallow('vstart_clone._app_menu', exc)
        m.add_separator()
        m.add_command(label="上移一位", command=lambda: self._move_entry_step(ci, idx, -1))
        m.add_command(label="下移一位", command=lambda: self._move_entry_step(ci, idx, 1))
        m.add_command(label="上移到顶部", command=lambda: self._move_entry_edge(ci, idx, True))
        m.add_command(label="下移到底部", command=lambda: self._move_entry_edge(ci, idx, False))
        m.add_separator()
        m.add_command(**_mn("修改资料(&M)..."), command=lambda: self._edit_entry(ci, idx))
        m.add_command(**_mn("浏览文件/目录(&B)..."), command=lambda: self._open_entry_dir(ci, idx))
        m.add_command(**_mn("属性(&R)"), command=lambda: self._entry_props(ci, idx))
        # 网址条目：多一组「网站」操作（图标/探活/复制链接），栏目级批量也放这里
        try:
            ent = self._cur_page()["cats"][ci]["entries"][idx]
        except Exception:
            ent = {}
        if web_link.is_url(ent.get("path", "")):
            m.add_separator()
            m.add_command(label="打开网址", command=lambda: self._open_url(ent.get("path", "")))
            m.add_command(label="复制网址", command=lambda: self._copy_text(ent.get("path", "")))
            m.add_command(label="抓取网站图标", command=lambda: self._web_grab_icons([(ci, idx)]))
            m.add_command(label="检测该站点是否可用",
                          command=lambda: self._web_check_sites([(ci, idx)]))
            m.add_separator()
            m.add_command(label=f"抓取「{self._cat_name(ci)}」全部图标",
                          command=lambda: self._web_grab_icons(self._cat_url_refs(ci)))
            m.add_command(label=f"检测「{self._cat_name(ci)}」全部站点",
                          command=lambda: self._web_check_sites(self._cat_url_refs(ci)))
            m.add_command(label="从浏览器导入书签…",
                          command=lambda: self._import_browser_bookmarks(ci))
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _entry_tools_menu(self, event, ci: int, idx: int) -> None:
        m = tk.Menu(self, tearoff=0)
        m.add_command(label="编辑…", command=lambda: self._edit_entry(ci, idx))
        m.add_command(label="删除", command=lambda: self._delete_entry(ci, idx))
        m.add_separator()
        m.add_command(label="复制", command=lambda: self._copy_entry(ci, idx))
        m.add_command(label="打开所在目录", command=lambda: self._open_entry_dir(ci, idx))
        try:
            m.tk_popup(event.x_root, event.y_root)
        finally:
            m.grab_release()

    def _keys_active(self) -> bool:
        """输入框/列表获得焦点时不抢键盘。"""
        try:
            w = self.focus_get()
        except Exception:
            return True
        return isinstance(w, (tk.Entry, tk.Text, ttk.Treeview, tk.Listbox, ttk.Combobox,
                              ttk.Scale, tk.Scale))

    def _key(self, action):
        """主界面键盘动作：正在输入时放行，让 Entry 自己处理。"""
        if self._keys_active():
            return None
        action()
        return "break"

    def _move_selection(self, delta: int) -> None:
        refs = self._entry_refs()
        if not refs:
            return
        cur = self.selected if self.selected in refs else None
        if cur is None:
            new = refs[0] if delta > 0 else refs[-1]
        else:
            i = refs.index(cur)
            new = refs[max(0, min(len(refs) - 1, i + delta))]
        self.selected = new
        # 让选中项进入可视范围（scroll 现在是应用行号）
        if new[0] == self.cfg.get("expanded"):
            pos = new[1]
            top = getattr(self, "_list_top", CONTENT_TOP)
            bottom = getattr(self, "_list_bottom", CONTENT_BOTTOM)
            per = max(1, (bottom - top) // ENTRY_H)
            if pos < self.scroll:
                self.scroll = pos
            elif pos >= self.scroll + per:
                self.scroll = max(0, pos - per + 1)
        self._render()

    def _launch_selected(self) -> None:
        if self.selected:
            self._do_launch(self.selected)

    def _edit_selected(self) -> None:
        if self.selected:
            self._edit_entry(*self.selected)

    def _delete_selected(self) -> None:
        if self.selected:
            self._delete_entry(*self.selected)

    # ---------- 应用右键功能 ----------
    def _app_feature(self, key, ci, idx):
        cat = self._cur_page()["cats"][ci]
        if key in ("add_file", "add_dir", "add_link", "add_custom"):
            self._add_by_type(key, cat)
            return
        handlers = {
            "add_system": lambda: self._add_system(cat),
            "add_autologin": lambda: self._add_autologin(cat),
            "search": self._search,
            "app_view": self._dlg_cat_view,
            "appearance": self._dlg_advanced,
            "choose_icon": lambda: self._choose_icon(ci, idx),
            "app_sort": lambda: self._sort_apps(ci),
            "import_desktop": lambda: self._import_desktop(cat),
            "batch": self._batch,
            "paste": lambda: self._paste(cat),
            "clear_cat": lambda: self._clear_cat(ci),
            "rename_cat": lambda: self._rename_cat(ci),
            "del_cat": lambda: self._del_cat(ci),
            "import_bookmarks": lambda: self._import_browser_bookmarks(ci),
            "scan_drives": lambda: self._scan_exe(ci),
            "fix_invalid": lambda: self._fix_invalid_entries(ci),
        }
        h = handlers.get(key)
        if h:
            h()

    # ---------- 网址栏目的三项实用功能 ----------
    def _cat_name(self, ci: int) -> str:
        try:
            return str(self._cur_page()["cats"][ci].get("name") or "")
        except Exception:
            return ""

    def _cat_url_refs(self, ci: int) -> list[tuple[int, int]]:
        """栏目里所有网址条目的 (ci, idx)。"""
        refs: list[tuple[int, int]] = []
        try:
            ents = self._cur_page()["cats"][ci].get("entries") or []
        except Exception:
            return refs
        for i, e in enumerate(ents):
            if web_link.is_url(e.get("path", "")):
                refs.append((ci, i))
        return refs

    def _copy_text(self, text: str) -> None:
        try:
            self.clipboard_clear()
            self.clipboard_append(text)
        except Exception as exc:
            _swallow('vstart_clone._copy_text', exc)
        self._toast_hint("已复制：" + text)

    def _web_job(self, title: str, tasks: list, on_done) -> None:
        """后台并发跑一组任务，弹一个小进度窗，跑完回调 on_done(results)。"""
        if not tasks:
            self._toast_hint("这一栏没有网址条目")
            return
        total = len(tasks)
        win = tk.Toplevel(self)
        win.title(title)
        win.resizable(False, False)
        try:
            win.transient(self)
            win.attributes("-topmost", True)
        except Exception as exc:
            _swallow('vstart_clone._web_job', exc)
        fnt = ("Microsoft YaHei UI", 9)
        tk.Label(win, text=title, font=fnt).pack(anchor="w", padx=18, pady=(14, 2))
        lbl = tk.Label(win, text=f"0 / {total}", font=fnt, fg="#333333")
        lbl.pack(anchor="w", padx=18)
        bar = ttk.Progressbar(win, length=250, maximum=total, mode="determinate")
        bar.pack(padx=18, pady=(6, 8))
        state = {"cancel": False, "done": 0}
        tk.Button(win, text="取消", width=10,
                  command=lambda: state.update(cancel=True)).pack(pady=(0, 12))
        win.update_idletasks()
        try:
            win.geometry(f"+{self.winfo_rootx() + 24}+{self.winfo_rooty() + 80}")
        except Exception as exc:
            _swallow('vstart_clone._web_job', exc)

        q: "queue.Queue" = queue.Queue()
        results: list = [None] * total

        def worker():
            def one(i):
                fn = tasks[i][1]
                try:
                    q.put((i, fn()))
                except Exception:
                    q.put((i, None))

            try:
                with ThreadPoolExecutor(max_workers=6) as ex:
                    list(ex.map(one, range(total)))
            except Exception as exc:
                _swallow('vstart_clone.worker', exc)

        threading.Thread(target=worker, daemon=True).start()

        def close_win():
            try:
                win.grab_release()
            except Exception as exc:
                _swallow('vstart_clone.close_win', exc)
            try:
                win.destroy()
            except Exception as exc:
                _swallow('vstart_clone.close_win', exc)

        def poll():
            while True:
                try:
                    i, r = q.get_nowait()
                except queue.Empty:
                    break
                if results[i] is None:
                    results[i] = (True, r)
                state["done"] += 1
            bar["value"] = state["done"]
            lbl.configure(text=f"{state['done']} / {total}")
            if state["cancel"]:
                close_win()
                self._toast_hint("已取消")
                return
            if state["done"] >= total:
                close_win()
                try:
                    on_done([(r[1] if isinstance(r, tuple) else r) for r in results])
                except Exception:
                    traceback.print_exc()
                return
            self.after(120, poll)

        self.after(120, poll)

    def _web_grab_icons(self, refs: list[tuple[int, int]]) -> None:
        """抓网站图标（用户主动触发，不自动联网）。"""
        items = []
        for ci, idx in refs:
            try:
                ent = self._cur_page()["cats"][ci]["entries"][idx]
            except Exception:
                continue
            url = str(ent.get("path") or "")
            if web_link.is_url(url):
                items.append((ent, url))
        if not items:
            self._toast_hint("这一栏没有网址条目")
            return
        out_dir = CONFIG_DIR / "favicons"
        tasks = [(u, lambda u=u: web_link.fetch_favicon(u, out_dir, 6)) for _e, u in items]

        def done(results):
            ok = 0
            miss = []
            for (ent, url), p in zip(items, results):
                if p:
                    ent["icon"] = str(p)
                    ok += 1
                else:
                    miss.append(str(ent.get("name") or url))
            self.images.clear()          # 图标换过，旧的 16px 缓存必须丢掉
            save_cfg(self.cfg)
            self._render()
            msg = f"图标已更新 {ok}/{len(items)}"
            if miss:
                msg += f"；{len(miss)} 个站点没找到图标"
            self._toast_hint(msg)

        self._web_job("正在抓取网站图标", tasks, done)

    def _web_check_sites(self, refs: list[tuple[int, int]]) -> None:
        """批量探活，结果写回条目（失效的在列表里变灰）。"""
        items = []
        for ci, idx in refs:
            try:
                ent = self._cur_page()["cats"][ci]["entries"][idx]
            except Exception:
                continue
            url = str(ent.get("path") or "")
            if web_link.is_url(url):
                items.append((ent, url))
        if not items:
            self._toast_hint("这一栏没有网址条目")
            return
        tasks = [(u, lambda u=u: web_link.check_site(u, 6)) for _e, u in items]

        def done(results):
            dead = 0
            for (ent, url), ok in zip(items, results):
                ent["site_ok"] = bool(ok)
                ent["site_checked"] = int(time.time())
                if not ok:
                    dead += 1
            save_cfg(self.cfg)
            self._render()
            self._toast_hint(f"检测完成：{len(items) - dead} 个可访问，{dead} 个失效")

        self._web_job("正在检测站点", tasks, done)

    def _import_browser_bookmarks(self, ci: int | None = None) -> None:
        """从本机浏览器导入书签（Chrome / Edge / Firefox / 收藏夹）。"""
        cats = self._cur_page()["cats"]
        if ci is None or not (0 <= ci < len(cats)):
            ci = self.cfg.get("expanded")
        if ci is None or not (0 <= ci < len(cats)):
            ci = 0
        cur_name = self._cat_name(ci) or "当前栏目"

        def do_import(items: list[dict], mode: str) -> None:
            cats2 = self._cur_page()["cats"]
            exist = set()
            for c in cats2:
                for e in c.get("entries") or []:
                    u = str(e.get("path") or "").strip().lower().rstrip("/")
                    if u:
                        exist.add(u)
            skipped = 0
            fresh: list[dict] = []
            for it in items:
                u = str(it.get("url") or "").strip()
                key = u.lower().rstrip("/")
                if not u or key in exist:
                    skipped += 1
                    continue
                exist.add(key)
                fresh.append(it)
            if not fresh:
                self._toast_hint(f"没有新增书签（{skipped} 个已存在）")
                return

            def to_entry(it: dict) -> dict:
                u = str(it.get("url") or "").strip()
                return {"name": (it.get("name") or web_link._host(u) or u)[:40],
                        "path": u, "icon": "", "param": "", "workdir": ""}

            if mode == "folder":
                groups: dict[str, list[dict]] = {}
                for it in fresh:
                    groups.setdefault(str(it.get("folder") or "其他书签"), []).append(it)
                for fname, group in groups.items():
                    cat = None
                    for c in cats2:
                        if str(c.get("name") or "") == fname:
                            cat = c
                            break
                    if cat is None:
                        cat = {"name": fname, "entries": []}
                        cats2.append(cat)
                    cat.setdefault("entries", []).extend(to_entry(i) for i in group)
                if cats2:
                    self.cfg["expanded"] = len(cats2) - 1
            elif mode == "new":
                cats2.append({"name": "浏览器书签",
                              "entries": [to_entry(i) for i in fresh]})
                self.cfg["expanded"] = len(cats2) - 1
            else:
                cats2[ci].setdefault("entries", []).extend(to_entry(i) for i in fresh)
            save_cfg(self.cfg)
            self._render()
            msg = f"已导入 {len(fresh)} 个书签"
            if skipped:
                msg += f"，跳过重复 {skipped} 个"
            self._toast_hint(msg)

        BookmarkImportDialog(self, do_import, cur_name)

    def _scan_exe(self, ci: int | None = None) -> None:
        """扫描指定盘符里的 exe，挑一部分加进栏目。"""
        cats = self._cur_page()["cats"]
        if ci is None or not (0 <= ci < len(cats)):
            ci = self.cfg.get("expanded")
        if ci is None or not (0 <= ci < len(cats)):
            ci = 0
        cur_name = self._cat_name(ci) or "当前栏目"

        def do_add(paths: list) -> None:
            cats2 = self._cur_page()["cats"]
            if not (0 <= ci < len(cats2)):
                return
            cat = cats2[ci]
            ents = cat.setdefault("entries", [])
            exist = {str(e.get("path") or "").lower() for e in ents}
            added = 0
            for p in paths:
                low = str(p).lower()
                if low in exist:
                    continue
                exist.add(low)
                try:
                    stem = Path(p).stem
                    parent = str(Path(p).parent)
                except Exception:
                    stem, parent = str(p), ""
                ents.append({"name": stem[:40], "path": self._stored_path(str(p)),
                             "icon": "", "param": "",
                             "workdir": self._stored_path(parent)})
                added += 1
            if added:
                save_cfg(self.cfg)
                self._render()
            skipped = len(paths) - added
            msg = f"已添加 {added} 个程序"
            if skipped:
                msg += f"，跳过重复 {skipped} 个"
            self._toast_hint(msg)

        ScanExeDialog(self, do_add, cur_name)

    def _fix_invalid_entries(self, ci: int | None = None) -> None:
        """失效处理：路径不存在的条目按文件名重新定位，找不到就从栏目里删掉。"""
        cats = self._cur_page().get("cats") or []
        if not cats:
            self._toast_hint("当前分页还没有栏目")
            return
        if ci is None or not (0 <= ci < len(cats)):
            ci = self.cfg.get("expanded")
        if ci is None or not (0 <= ci < len(cats)):
            ci = 0
        cat = cats[ci]
        ents = cat.setdefault("entries", [])
        bad: list[tuple[int, str, str]] = []      # (下标, 原路径, 文件名)
        for i, e in enumerate(ents):
            raw = str(e.get("path") or "").strip()
            if not raw or raw.startswith(("#", ">", "?", "*")):
                continue
            low = raw.lower()
            if low.startswith(("http://", "https://", "www.", "ftp://",
                               "mailto:", "shell:")):
                continue
            p = raw
            if self.cfg["options"].get("relative_path") and not os.path.isabs(p):
                p = str((APP_DIR / p).resolve())
            if os.path.exists(p):
                continue
            # U 盘/移动盘换盘符的，先按卷序列号找回来，不算失效
            fixed = ""
            try:
                fixed, _why = pathres.fix(e)
            except Exception as exc:
                _swallow('vstart_clone._fix_invalid_entries.fix', exc)
            if fixed and os.path.exists(fixed):
                e["path"] = fixed
                continue
            bad.append((i, raw, os.path.basename(p.rstrip("\\/"))))
        if not bad:
            messagebox.showinfo(
                "失效处理",
                "「%s」里没有失效条目。" % (cat.get("name") or "当前栏目"),
                parent=self)
            return
        if not messagebox.askyesno(
                "失效处理",
                "「%s」里有 %d 个条目找不到目标文件。\n\n"
                "将按文件名在本机重新扫描：找到的重写路径，"
                "定位不到的直接从栏目删除。\n\n确定继续？"
                % (cat.get("name") or "当前栏目", len(bad)),
                parent=self):
            return
        names = sorted({b[2] for b in bad if b[2]})
        stop = {"v": False}
        win = tk.Toplevel(self)
        win.title("失效处理")
        win.transient(self)
        win.resizable(False, False)
        win.geometry("+%d+%d" % (self.winfo_rootx() + 40,
                                 self.winfo_rooty() + 80))
        tk.Label(win, text="正在按文件名重新扫描（最多 25 秒）…",
                 font=("Microsoft YaHei", 9)).pack(padx=18, pady=(14, 4))
        lab = tk.StringVar(value="待定位 %d 个文件" % len(names))
        tk.Label(win, textvariable=lab, fg="#555555",
                 font=("Microsoft YaHei", 8)).pack(padx=18)

        def cancel() -> None:
            stop["v"] = True
            lab.set("正在停止…")

        tk.Button(win, text="停止", width=8, command=cancel).pack(pady=10)
        q: queue.Queue = queue.Queue()
        idx_snapshot = self.search_index

        def work() -> None:
            try:
                found = sys_tools.locate_files(
                    names, idx_snapshot, time_budget=25.0,
                    should_stop=lambda: stop["v"],
                    progress=lambda got, total: q.put(("p", (got, total))))
                q.put(("done", found))
            except Exception as exc:                 # noqa: BLE001
                q.put(("err", str(exc)))

        threading.Thread(target=work, daemon=True, name="fix-invalid").start()

        def finish(found: dict) -> None:
            moved = removed = 0
            for i, _raw, name in sorted(bad, key=lambda x: -x[0]):
                newp = found.get(name.lower()) if name else ""
                if newp and os.path.exists(newp):
                    ent = ents[i]
                    ent["path"] = self._stored_path(newp)
                    if not str(ent.get("workdir") or "").strip():
                        ent["workdir"] = self._stored_path(
                            os.path.dirname(newp))
                    try:
                        pathres.attach(ent)
                    except Exception as exc:
                        _swallow('vstart_clone._fix_invalid_entries.attach', exc)
                    moved += 1
                else:
                    ents.pop(i)
                    removed += 1
            save_cfg(self.cfg)
            self._render()
            messagebox.showinfo(
                "失效处理",
                "处理完成：\n已重新定位 %d 个，删除 %d 个。" % (moved, removed),
                parent=self)

        def poll() -> None:
            done = False
            try:
                while True:
                    kind, val = q.get_nowait()
                    if kind == "p":
                        lab.set("已定位 %d / %d 个文件" % val)
                    elif kind == "done":
                        done = True
                        try:
                            win.grab_release()
                        except Exception:
                            pass
                        win.destroy()
                        finish(val)
                        return
                    elif kind == "err":
                        done = True
                        win.destroy()
                        messagebox.showerror("失效处理",
                                             "扫描失败：\n" + str(val), parent=self)
                        return
            except queue.Empty:
                pass
            try:
                alive = win.winfo_exists()
            except Exception:
                alive = False
            if not done and alive:
                win.after(120, poll)

        try:
            win.grab_set()
        except Exception as exc:
            _swallow('vstart_clone._fix_invalid_entries.grab', exc)
        win.after(120, poll)

    def _stored_path(self, path: str) -> str:
        """按“相对路径”选项决定存绝对路径还是相对程序目录的路径。"""
        if not self.cfg["options"].get("relative_path"):
            return path
        try:
            rel = os.path.relpath(path, APP_DIR)
            if not rel.startswith(".."):
                return rel
        except Exception as exc:
            _swallow('vstart_clone._stored_path', exc)
        return path

    def _add_by_type(self, key, cat):
        if key == "add_file":
            p = filedialog.askopenfilename(title="添加文件", filetypes=[("所有文件", "*.*")])
            if not p:
                return
            if p.lower().endswith(".url"):
                # .url 是 ini 文本，直接把里面的网址取出来，避免启动时再套一层外壳
                url = ""
                try:
                    for line in Path(p).read_text(encoding="mbcs", errors="ignore").splitlines():
                        if line.strip().lower().startswith("url="):
                            url = line.split("=", 1)[1].strip()
                            break
                except Exception:
                    url = ""
                if url:
                    entry = {"name": Path(p).stem, "path": url, "icon": "#url",
                             "param": "", "workdir": ""}
                    cat.setdefault("entries", []).append(entry)
                    save_cfg(self.cfg)
                    self._render()
                    return
            entry = {"name": Path(p).stem, "path": self._stored_path(p), "icon": "", "param": "", "workdir": ""}
        elif key == "add_dir":
            p = filedialog.askdirectory(title="添加目录")
            if not p:
                return
            entry = {"name": Path(p).name, "path": self._stored_path(p), "icon": "",
                     "param": "", "workdir": ""}
        elif key == "add_link":
            d = LinkDialog(self)
            if not d.result:
                return
            entry = d.result
        else:
            d = AppDialog(self, {}, "自定义添加")
            if not d.result:
                return
            entry = d.result
        pathres.attach(entry)          # 记住卷序列号，U盘换盘符也能找回
        cat.setdefault("entries", []).append(entry)
        save_cfg(self.cfg)
        self._render()

    def _add_system(self, cat):
        d = ChoiceDialog(self, "添加系统功能", "选择系统功能：", [n for n, _ in menu_features.SYSTEM_FUNCTIONS])
        if not d.result:
            return
        target = dict(menu_features.SYSTEM_FUNCTIONS)[d.result]
        cat.setdefault("entries", []).append(
            {"name": d.result, "path": target,
             "icon": menu_features.SYSTEM_ICONS.get(d.result, "#System"),
             "param": "", "workdir": ""})
        save_cfg(self.cfg)
        self._render()

    def _add_autologin(self, cat):
        d = TextDialog(self, "添加自动登录", "登录命令/网址（可用 %USER% %PASS% 占位符）：")
        if not d.result:
            return
        cat.setdefault("entries", []).append(
            {"name": "自动登录", "path": d.result, "icon": "", "param": "", "workdir": ""})
        save_cfg(self.cfg)
        self._render()

    def _search(self):
        d = TextDialog(self, "搜索", "输入应用名称关键词：")
        if not d.result:
            return
        kw = d.result.lower()
        found = []
        for page in self.cfg["pages"]:
            for cat in page["cats"]:
                for e in cat.get("entries", []):
                    if kw in e.get("name", "").lower():
                        found.append(f"[{page['name']}/{cat['name']}] {e['name']}")
        messagebox.showinfo("搜索结果", "\n".join(found[:50]) if found else "未找到匹配项", parent=self)

    def _sort_apps(self, ci):
        """原版：依据(标题/路径) + 方向(升序/降序)。"""
        d = tk.Toplevel(self)
        d.title("快捷方式排序")
        d.transient(self)
        d.resizable(False, False)
        d.geometry("291x233+%d+%d" % (
            (self.winfo_screenwidth() - 291) // 2, (self.winfo_screenheight() - 233) // 2))
        basis = tk.StringVar(value="标题")
        direct = tk.StringVar(value="升序")
        b1 = tk.LabelFrame(d, text="依据", font=("Microsoft YaHei", 9))
        b1.place(x=14, y=20, width=263, height=82)
        tk.Radiobutton(b1, text="标题", variable=basis, value="标题", anchor="w").place(x=50, y=18)
        tk.Radiobutton(b1, text="路径", variable=basis, value="路径", anchor="w").place(x=155, y=18)
        b2 = tk.LabelFrame(d, text="方向", font=("Microsoft YaHei", 9))
        b2.place(x=14, y=112, width=263, height=82)
        tk.Radiobutton(b2, text="升序", variable=direct, value="升序", anchor="w").place(x=50, y=18)
        tk.Radiobutton(b2, text="降序", variable=direct, value="降序", anchor="w").place(x=155, y=18)
        result = {"ok": False}
        def ok(): result["ok"] = True; d.destroy()
        tk.Button(d, text="确定", width=10, command=ok).place(x=100, y=200)
        tk.Button(d, text="取消", width=10, command=d.destroy).place(x=180, y=200)
        d.grab_set(); d.wait_window()
        if not result["ok"]:
            return
        entries = self._cur_page()["cats"][ci]["entries"]
        key = "name" if basis.get() == "标题" else "path"
        entries.sort(key=lambda e: str(e.get(key, "")).lower(),
                     reverse=(direct.get() == "降序"))
        save_cfg(self.cfg)
        self._render()

    def _import_desktop(self, cat):
        n = menu_features.import_desktop_shortcuts(cat)
        save_cfg(self.cfg)
        self._render()
        messagebox.showinfo("导入桌面", f"已从桌面导入 {n} 个快捷方式", parent=self)

    def _batch(self):
        """原版：三标签页 批量操作/导出快捷方式/导入快捷方式 + 可多选表格 + 批量按钮。"""
        ci = self.cfg.get("expanded")
        if ci is None or ci >= len(self._cur_page()["cats"]):
            ci = 0
        cats = self._cur_page()["cats"]
        if not cats:
            messagebox.showinfo("批量操作", "请先建立栏目和应用。", parent=self)
            return
        cat = cats[ci]
        d = tk.Toplevel(self)
        d.title("批量操作/导出/导入")
        d.transient(self)
        d.resizable(False, False)
        d.geometry("591x497+%d+%d" % (
            (self.winfo_screenwidth() - 591) // 2, (self.winfo_screenheight() - 497) // 2))
        nb = ttk.Notebook(d)
        nb.pack(fill="both", expand=True, padx=8, pady=6)

        def build_tree(parent):
            cols = ("title", "link", "icon", "run")
            tv = ttk.Treeview(parent, columns=cols, show="headings", selectmode="extended")
            for c, text, w in (("title", "标题", 150), ("link", "链接", 220),
                               ("icon", "图标", 140), ("run", "运行后", 60)):
                tv.heading(c, text=text); tv.column(c, width=w, anchor="w")
            for e in cat.get("entries", []):
                tv.insert("", "end", values=(e.get("name", ""), e.get("path", ""),
                                             e.get("icon", "") or e.get("path", ""),
                                             e.get("run_after", "")))
            sb = ttk.Scrollbar(parent, orient="vertical", command=tv.yview)
            tv.configure(yscrollcommand=sb.set)
            tv.pack(side="left", fill="both", expand=True)
            sb.pack(side="right", fill="y")
            return tv

        # 批量操作页
        pg1 = tk.Frame(nb); nb.add(pg1, text="批量操作")
        tf = tk.Frame(pg1); tf.pack(fill="x", pady=4)
        tv1 = build_tree(pg1)
        def refresh_row(iid, e):
            tv1.item(iid, values=(e.get("name", ""), e.get("path", ""),
                                  e.get("icon", "") or e.get("path", ""),
                                  e.get("window", "")))

        def batch_delete():
            sel = list(tv1.selection())
            if not sel:
                messagebox.showinfo("批量操作", "请先选择要删除的项。", parent=d)
                return
            if (self.cfg["options"].get("confirm_delete", True)
                    and not messagebox.askyesno("批量删除", f"确定删除选中的 {len(sel)} 项？",
                                                parent=d)):
                return
            # 先按树中的原始行号记录，再倒序删除，避免边删边移位
            rows = sorted({tv1.index(iid) for iid in sel}, reverse=True)
            entries = cat.setdefault("entries", [])
            for row in rows:
                if 0 <= row < len(entries):
                    del entries[row]
            for iid in sel:
                tv1.delete(iid)
            save_cfg(self.cfg)
            self._render()

        def batch_modify_path():
            sel = tv1.selection()
            if not sel:
                return
            v = simpledialog.askstring("修改路径", "新路径前缀/目标：", parent=d)
            if v is None:
                return
            for iid in sel:
                row = tv1.index(iid)
                if 0 <= row < len(cat.get("entries", [])):
                    e = cat["entries"][row]
                    e["path"] = v
                    refresh_row(iid, e)
            save_cfg(self.cfg)
            self._render()

        def batch_modify_icon():
            sel = tv1.selection()
            if not sel:
                messagebox.showinfo("批量操作", "请先选择要修改图标的项。", parent=d)
                return
            dlg = IconPickerDialog(d, self._vicon_lib(), "")
            dlg.grab_set()
            d.wait_window(dlg)
            if not dlg.result:
                return
            for iid in sel:
                row = tv1.index(iid)
                if 0 <= row < len(cat.get("entries", [])):
                    e = cat["entries"][row]
                    e["icon"] = dlg.result
                    refresh_row(iid, e)
            save_cfg(self.cfg)
            self._render()

        def batch_modify_window():
            sel = tv1.selection()
            if not sel:
                messagebox.showinfo("批量操作", "请先选择要修改运行方式的项。", parent=d)
                return
            choice = ChoiceDialog(d, "修改运行方式", "启动后窗口状态：",
                                  ["正常", "最小化", "最大化"]).result
            if not choice:
                return
            value = {"正常": "1", "最小化": "2", "最大化": "3"}[choice]
            for iid in sel:
                row = tv1.index(iid)
                if 0 <= row < len(cat.get("entries", [])):
                    e = cat["entries"][row]
                    e["window"] = value
                    refresh_row(iid, e)
            save_cfg(self.cfg)

        for text, cmd in (("删除", batch_delete), ("修改路径", batch_modify_path),
                          ("修改图标", batch_modify_icon), ("修改最小化", batch_modify_window),
                          ("全选", lambda: tv1.selection_set(tv1.get_children())),
                          ("全不选", lambda: tv1.selection_remove(tv1.get_children())),
                          ("反选", lambda: [tv1.selection_add(i) if i not in tv1.selection()
                                          else tv1.selection_remove(i) for i in tv1.get_children()])):
            tk.Button(tf, text=text, width=9, command=cmd).pack(side="left", padx=2)

        # 导出页
        pg2 = tk.Frame(nb); nb.add(pg2, text="导出快捷方式")
        tk.Label(pg2, text="导出当前栏目的全部快捷方式为 .vst 文件：",
                 anchor="w").pack(fill="x", padx=10, pady=10)
        tk.Button(pg2, text="导出...", width=12,
                  command=lambda: (d.destroy(), self._export())).pack(pady=6)

        # 导入页
        pg3 = tk.Frame(nb); nb.add(pg3, text="导入快捷方式")
        tk.Label(pg3, text="从 .vst 文件导入快捷方式到当前栏目：",
                 anchor="w").pack(fill="x", padx=10, pady=10)
        tk.Button(pg3, text="导入...", width=12,
                  command=lambda: (d.destroy(), self._import())).pack(pady=6)

        tk.Frame(pg3, height=1, bg="#d0d0d0").pack(fill="x", padx=10, pady=8)
        tk.Label(pg3, text="原版的程序条目存在 User50\\*.vst 里，\n"
                           "这里可以一次性把原版安装目录下的全部栏目导进来：",
                 anchor="w", justify="left").pack(fill="x", padx=10)
        tk.Button(pg3, text="从原版目录导入全部栏目...", width=24,
                  command=lambda: (d.destroy(), self._import_original_all())).pack(pady=6)

        tk.Button(d, text="取消", width=10, command=d.destroy).pack(side="right", padx=10, pady=6)
        d.grab_set(); d.wait_window()

    def _paste(self, cat):
        data = self.cfg.get("clipboard")
        if not data:
            messagebox.showinfo("粘贴", "剪贴板中没有快捷项。请先复制。", parent=self)
            return
        # 剪切过来的：粘贴成功后把原位置的条目删掉
        cut = self.cfg.get("clip_cut")
        if isinstance(cut, dict):
            try:
                pages = self.cfg["pages"]
                src = pages[cut.get("page", 0)]["cats"][cut.get("cat", 0)]["entries"]
                for i, e in enumerate(src):
                    if e.get("name") == cut.get("name") and e.get("path") == cut.get("path"):
                        src.pop(i)
                        break
            except Exception as exc:
                _swallow('vstart_clone._paste', exc)
            self.cfg.pop("clip_cut", None)
        cat.setdefault("entries", []).append(copy.deepcopy(data))
        save_cfg(self.cfg)
        self._render()

    def _clear_cat(self, ci):
        cat = self._cur_page()["cats"][ci]
        if messagebox.askyesno("清空本栏目", f"清空“{cat['name']}”的所有应用？", parent=self):
            cat["entries"] = []
            save_cfg(self.cfg)
            self._render()


class AdvancedDialog(tk.Toplevel):
    """原版“高级设置”对话框：左侧配置树 + 右侧分页选项（按 GUI 截图重做）。"""

    PAGES = ["基本设置", "打开方式", "快捷方式", "外观设定", "TrayStart", "验证", "其他"]

    def __init__(self, master, cfg, save, apply_cb):
        super().__init__(master)
        self.title("高级设置")
        self.cfg = cfg
        self.save = save
        self.apply_cb = apply_cb
        self.original = copy.deepcopy(cfg["options"])
        self.vars: dict[str, tk.BooleanVar | tk.StringVar] = {}
        self.converters: dict[str, callable] = {}
        self.inverted: set[str] = set()   # 界面勾选=取反的项（原版是反义文案）
        self.tray_vars: dict[str, tk.BooleanVar] = {}
        self._icons: list[tk.PhotoImage | None] = []
        self.transient(master)
        self.resizable(False, False)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"511x485+{(sw - 511) // 2}+{(sh - 485) // 2}")
        self._build()

    def show(self):
        self.grab_set()
        self.wait_window()

    # ---------- 构建 ----------
    def _build(self):
        bottom = tk.Frame(self)
        bottom.pack(side="bottom", fill="x", pady=6)
        for text, cmd in (("重置", self._reset), ("取消", self._cancel), ("确定", self._ok)):
            tk.Button(bottom, text=text, width=9, command=cmd).pack(side="right", padx=6)

        body = tk.Frame(self)
        body.pack(side="top", fill="both", expand=True, padx=6, pady=(6, 0))
        left = tk.Frame(body, width=126)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.tree = ttk.Treeview(left, show="tree", height=18)
        self.tree.pack(fill="both", expand=True)
        self.tree.insert("", "end", iid="root", text="配置", open=True)
        for i, p in enumerate(self.PAGES):
            self.tree.insert("root", "end", iid=p, text=p, image=self._page_icon(i))
        self.tree.selection_set("基本设置")
        self.tree.bind("<<TreeviewSelect>>", self._on_select)

        tk.Frame(body, width=2, bg="#b4b4b4").pack(side="left", fill="y", padx=4)
        self.right = tk.Frame(body)
        self.right.pack(side="left", fill="both", expand=True)
        self._show_page("基本设置")

    def _page_icon(self, i: int):
        names = ["System_mouse.png", "Small_url.png", "Small_ShortCut.png",
                 "Small_Screen.png", "Small_TrayStart.png", "System_LockMe.png",
                 "Small_System.png"]
        img = None
        try:
            img = tk.PhotoImage(file=str(ICONS / names[i]))
        except Exception:
            img = None
        self._icons.append(img)
        return img

    # ---------- 页面切换 ----------
    def _on_select(self, _event=None):
        sel = self.tree.selection()
        if sel and sel[0] in self.PAGES:
            self._show_page(sel[0])

    def _show_page(self, name: str):
        self._capture()
        for w in self.right.winfo_children():
            w.destroy()
        self.vars.clear()
        self.tray_vars.clear()
        getattr(self, "_page_" + {"基本设置": "basic", "打开方式": "open", "快捷方式": "shortcut",
                                  "外观设定": "appearance", "TrayStart": "traystart",
                                  "验证": "verify", "其他": "other"}[name])()
        self._fit_window()

    def _fit_window(self):
        """按当前页实际需要调整大小，别把右侧内容切掉。

        原版固定 511×485，但中文文案一长，最右一列复选框就被裁到窗外。
        这里量一遍需要的宽高，最小不低于原版尺寸，最大不超过屏幕。
        关键：只改大小，不动左上角——用户把窗口拖到哪就是哪，
        切页时不能自己跳回屏幕中间。
        """
        try:
            self.update_idletasks()
            need_w = self.right.winfo_reqwidth()
            need_h = self.right.winfo_reqheight()
            sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
            # 尺寸只增不减：切到内容少的页也不缩回去，避免边框来回抖
            cur_w, cur_h = self.winfo_width(), self.winfo_height()
            w = max(511, cur_w, min(126 + 2 + 8 + need_w + 30, min(900, sw - 40)))
            h = max(485, cur_h, min(need_h + 74, sh - 80))
            if w <= cur_w and h <= cur_h:
                return
            x, y = self.winfo_x(), self.winfo_y()
            if x <= 0 and y <= 0:          # 还没真正显示过，按居中摆
                x, y = (sw - w) // 2, (sh - h) // 2
            # 变大后别顶出屏幕：只做最小必要的平移
            x = max(0, min(x, sw - w))
            y = max(0, min(y, sh - h))
            self.geometry(f"{w}x{h}+{x}+{y}")
        except Exception as exc:
            _swallow('vstart_clone._fit_window', exc)

    def _new_page(self):
        p = tk.Frame(self.right)
        p.pack(fill="both", expand=True, padx=(4, 6), pady=0)
        return p

    def _heading(self, p, text, row):
        tk.Label(p, text=f"【{text}】", fg="#0000a0",
                 font=("Microsoft YaHei", 9, "bold")).grid(
                     row=row, column=0, columnspan=4, sticky="w", pady=(2, 2))

    def _row(self, p, row):
        f = tk.Frame(p)
        f.grid(row=row, column=0, columnspan=4, sticky="w", pady=0)
        return f

    def _check(self, p, key, text, row=0, col=0, span=1, inline=False, value=None):
        v = tk.BooleanVar(value=(bool(self.cfg["options"].get(key, False))
                                 if value is None else bool(value)))
        self.vars[key] = v
        w = tk.Checkbutton(p, text=text, variable=v, anchor="w",
                           font=("Microsoft YaHei", 8))
        if inline:
            w.pack(side="left", padx=(0, 2))
        else:
            w.grid(row=row, column=col, columnspan=span, sticky="w", padx=(0, 6), pady=0)
        return w

    def _check_inv(self, p, key, text, row=0, col=0, span=1, inline=False):
        """原版文案是反义表述的勾选项：勾上 = 配置项为 False。"""
        self.inverted.add(key)
        return self._check(p, key, text, row, col, span, inline,
                           value=not bool(self.cfg["options"].get(key, False)))

    def _combo(self, p, key, values, width=6, inline=False):
        v = tk.StringVar(value=str(self.cfg["options"].get(key, values[0])))
        self.vars[key] = v
        cb = ttk.Combobox(p, textvariable=v, values=values, width=width, state="readonly")
        if inline:
            cb.pack(side="left", padx=2)
        else:
            cb.pack(side="left", padx=2)
        return cb

    def _color_combo(self, p, key, width=10, inline=False):
        """颜色下拉：界面显示颜色名，内部存原版同款 COLORREF 整数。"""
        cur = self.cfg["options"].get(key, 0)
        try:
            cur_ref = int(cur)
        except Exception:
            cur_ref = 0
        names = [n for n, _ in COLOR_PRESETS]
        name = colorref_to_name(cur_ref)
        if name == "自定义":
            names.append("自定义")
        v = tk.StringVar(value=name)
        self.vars[key] = v
        self.converters[key] = (lambda text: COLOR_NAME_TO_REF.get(str(text), cur_ref))
        cb = ttk.Combobox(p, textvariable=v, values=names, width=width, state="readonly")
        swatch = tk.Label(p, width=2, bg=colorref_to_hex(cur_ref), relief="sunken", bd=1)

        def on_pick(_e=None):
            swatch.configure(bg=colorref_to_hex(COLOR_NAME_TO_REF.get(v.get(), cur_ref)))
        cb.bind("<<ComboboxSelected>>", on_pick)
        if inline:
            cb.pack(side="left", padx=2)
            swatch.pack(side="left", padx=(0, 6))
        else:
            cb.pack(side="left", padx=2)
            swatch.pack(side="left", padx=(0, 6))
        return cb

    def _set_tray(self, val):
        for k, v in self.tray_vars.items():
            v.set(k == val)
        if "tray_mode" in self.vars:
            self.vars["tray_mode"].set(val)

    # ---------- 基本设置（严格按截图）----------
    def _page_basic(self):
        p = self._new_page()
        self._heading(p, "程序相关", 0)
        self._check(p, "autostart", "开机启动本程序", 1, 0)
        self._check(p, "auto_hide_edge", "靠边时自动隐藏", 1, 1)
        self._check(p, "show_list_on_start", "启动时展开上次的栏目", 2, 0)
        self._check(p, "stretch_on_edge", "左右靠边时自动拉伸", 2, 1)
        # 小程序顺序现在完全由「栏目排序 / 小程序排序」里手动决定，
        # 不再提供「按使用频率调整次序」——它会把手动排好的顺序冲掉。
        self._check(p, "sound_effect", "允许声音效果", 3, 1)
        # 音色选择：启动音 + 切换音两声，也可以整体换成别的音色
        names = list(SOUND_PRESETS)
        cur = _SOUND_ALIAS.get(str(self.cfg["options"].get("sound_file") or ""),
                               str(self.cfg["options"].get("sound_file") or names[0]))
        sv = tk.StringVar(value=cur if cur in SOUND_PRESETS else names[0])
        self.vars["sound_file"] = sv
        cb_sound = ttk.Combobox(p, textvariable=sv, values=names, width=11,
                                state="readonly")
        cb_sound.grid(row=3, column=2, sticky="w", padx=(0, 4))
        # 选完立刻播「切换音」，最容易分辨音色差别
        cb_sound.bind("<<ComboboxSelected>>",
                      lambda e, v=sv: play_effect(_sound_pair(v.get())[1]))
        self._check(p, "focus_on_main", "移动到主界面时自动获取焦点", 4, 0, 2)
        self._check(p, "middle_click_toggle", "鼠标中键激活/隐藏普通启动主界面", 5, 0, 2)

        f = self._row(p, 6)
        for key, text in (("hk_ctrl", "Ctrl"), ("hk_alt", "Alt"), ("hk_shift", "Shift"),
                          ("hk_rbutton", "鼠标右键"), ("hk_at_mouse", "激活于鼠标中间")):
            self._check(f, key, text, inline=True)

        self._check(p, "lock_time_no_exit", "启用锁定时间禁止退出普通启动", 7, 0, 2)

        self._heading(p, "显示托盘图标", 8)
        f = self._row(p, 9)
        current = self.cfg["options"].get("tray_mode", "点击关闭按钮仅最小化")
        for label, val in (("不显示", "不显示"), ("仅最小化时", "仅最小化时"),
                           ("点击关闭按钮仅最小化", "点击关闭按钮仅最小化")):
            v = tk.BooleanVar(value=(val == current))
            self.tray_vars[val] = v
            tk.Checkbutton(f, text=label, variable=v,
                           command=lambda val=val: self._set_tray(val)).pack(side="left", padx=(0, 8))
        self.vars["tray_mode"] = tk.StringVar(value=current)
        self._check(p, "tray_click_activate", "单击图标激活列表", 10, 0, 2)

        self._heading(p, "列表弹出/弹入", 11)
        f = self._row(p, 12)
        delays = ["0", "100", "200", "300", "500", "1000"]
        tk.Label(f, text="延迟弹出").pack(side="left")
        self._combo(f, "popup_delay", delays, width=5)
        tk.Label(f, text="，延迟弹入").pack(side="left")
        self._combo(f, "popin_delay", delays, width=5)
        tk.Label(f, text="（毫秒）").pack(side="left")

    # ---------- 其余五页（严格按原版 GUI 实测重做）----------
    def _page_open(self):
        p = self._new_page()
        self._heading(p, "运行相关", 0)
        # 原版：双击打开链接(默认为单击) → 勾选=双击，未勾选=单击
        self._check_inv(p, "single_click_launch", "双击打开链接(默认为单击)", 1, 0, 2)
        self._check(p, "open_dir_explorer", "以资源管理器方式打开目录", 2, 0, 2)
        self._check(p, "drag_to_icon_open", "拖动到程序图标上面时用此程序打开", 3, 0, 2)
        self._check(p, "wheel_switch_cat", "直接滚轮切换栏目，Ctrl+滚轮滑动列表", 4, 0, 2)
        f = self._row(p, 5)
        self._check(f, "hover_switch_cat", "鼠标悬停自动切换类别/栏目，延时(毫秒)：", inline=True)
        self._combo(f, "hover_delay", ["0", "200", "300", "500", "800", "1000"], width=5)
        f = self._row(p, 6)
        tk.Label(f, text="（拖到图标上、滚轮切页、悬停切页均已生效）", font=("Microsoft YaHei", 8),
                 fg=T.TEXT_SECONDARY).pack(side="left")
        f = self._row(p, 7)
        tk.Label(f, text="运行快捷方式后 MStart 将：").pack(side="left")
        self._check(f, "after_launch_min", "最小化", inline=True)
        self._check(f, "after_launch_hide", "自动隐藏", inline=True)

        self._heading(p, "文件夹打开", 8)
        f = self._row(p, 9)
        self._check(f, "folder_third_party", "使用第三方程序打开文件夹", inline=True)
        f = self._row(p, 10)
        v = tk.StringVar(value=str(self.cfg["options"].get("folder_app", "")))
        self.vars["folder_app"] = v
        tk.Entry(f, textvariable=v, width=48).pack(side="left", padx=(18, 4))
        tk.Button(f, text="...", width=3,
                  command=lambda: self._pick_path(v)).pack(side="left")

        self._heading(p, "网址打开", 11)
        f = self._row(p, 12)
        browser = self.cfg["options"].get("browser_mode", "系统默认浏览器")
        self.vars["browser_mode"] = tk.StringVar(value=browser)
        for label in ("系统默认浏览器", "使用 IE", "使用自定义浏览器"):
            tk.Radiobutton(f, text=label, variable=self.vars["browser_mode"], value=label,
                           anchor="w", font=("Microsoft YaHei", 8)).pack(side="left", padx=(0, 10))
        f = self._row(p, 13)
        bv = tk.StringVar(value=str(self.cfg["options"].get("browser_path", "")))
        self.vars["browser_path"] = bv
        tk.Entry(f, textvariable=bv, width=40).pack(side="left", padx=(18, 4))
        tk.Button(f, text="浏览…", width=7, command=lambda: self._pick_browser(bv)).pack(side="left")
        tk.Button(f, text="测试", width=5,
                  command=lambda: self._test_browser(bv.get())).pack(side="left", padx=(6, 0))

    def _pick_browser(self, var):
        """选一个浏览器 exe：选完自动切到「使用自定义浏览器」，省得用户再回去点一次。"""
        from tkinter import filedialog
        path = filedialog.askopenfilename(
            title="选择浏览器程序",
            parent=self,
            filetypes=[("程序", "*.exe"), ("所有文件", "*.*")],
            initialdir=str(Path(os.environ.get("ProgramFiles", "C:\\Program Files"))),
        )
        if not path:
            return
        var.set(path)
        if "browser_mode" in self.vars:
            self.vars["browser_mode"].set("使用自定义浏览器")

    def _test_browser(self, path: str):
        """点「测试」用这个浏览器打开一个空白页，确认路径真的能用。"""
        if not path or not Path(path).exists():
            messagebox.showwarning("测试", "请先选择浏览器程序（.exe）。", parent=self)
            return
        try:
            subprocess.Popen([path, "about:blank"], close_fds=True)
        except Exception as e:
            messagebox.showerror("测试", f"启动失败：\n{e}", parent=self)

    def _pick_path(self, var):
        from tkinter import filedialog
        path = filedialog.askopenfilename(title="选择程序", parent=self)
        if path:
            var.set(path)

    def _page_shortcut(self):
        p = self._new_page()
        self._heading(p, "快捷方式", 0)
        f = self._row(p, 1)
        self._check(f, "confirm_delete", "删除快捷方式前先询问", inline=True)
        self._check(p, "relative_path", "添加快捷方式时默认使用相对路径", 2, 0, 2)
        tk.Label(p, text="说明：.url 网址快捷方式会自动读取其中的网址，.lnk 快捷方式按原文件路径启动。",
                 font=("Microsoft YaHei", 8), fg="#555555", anchor="w").grid(
                     row=3, column=0, columnspan=4, sticky="w", pady=(4, 0))

        self._heading(p, "快捷方式图标", 4)
        f = self._row(p, 5)
        self._check(f, "no_exe_icon", "不读取EXE图标", inline=True)
        self._check(f, "no_icon_cache", "关闭图标缓存技术", inline=True)
        tk.Button(f, text="清空缓存", command=self._clear_icon_cache).pack(side="left", padx=8)

        self._heading(p, "执行系统功能", 7)
        f = self._row(p, 8)
        tk.Label(f, text="执行前先询问：").pack(side="left")
        self._check(f, "confirm_sys_danger", "关机,重启,注销,休眠", inline=True)

    def _clear_icon_cache(self):
        """清空「提取出来的图标缓存」（config\\icons），并让内存里的图标记忆失效。

        注意这里清的是 _ICON_CACHE_DIR（SHGetFileInfo 抓下来缓存成 PNG 的那批），
        不是 ICONS（assets\\icons，程序自带的 88 个图标素材）——以前写成清 ICONS，
        点一下会把内置图标全删掉，界面和打包产物直接坏掉。
        """
        try:
            n = 0
            if _ICON_CACHE_DIR.is_dir():
                for f in _ICON_CACHE_DIR.glob("*.png"):
                    try:
                        f.unlink()
                        n += 1
                    except OSError:
                        continue
            _ICON_MEM.clear()
            app = self.master
            for attr in ("_icon_cache", "_recent_cache"):
                cache = getattr(app, attr, None)
                if isinstance(cache, dict):
                    cache.clear()
            messagebox.showinfo("清空缓存", f"已清空 {n} 个图标缓存。\n下次显示时会按当前文件重新提取。",
                                parent=self)
        except Exception as e:
            messagebox.showinfo("清空缓存", f"无需清空或失败：{e}", parent=self)

    def _page_appearance(self):
        p = self._new_page()
        f = self._row(p, 0)
        tk.Label(f, text="当前皮肤：").pack(side="left")
        # 不再单列「默认」：默认皮肤就是 Vista-Black，列成两项反而重复。
        skins = menu_features.list_skins()
        if DEFAULT_SKIN in skins:
            skins = [DEFAULT_SKIN] + [s for s in skins if s != DEFAULT_SKIN]
        cur = self.cfg["options"].get("skin", DEFAULT_SKIN)
        if cur in ("", "默认"):
            cur = DEFAULT_SKIN
        if cur not in skins:
            skins.insert(0, cur)
        self._combo(f, "skin", skins, width=20)
        # 皮肤决定「列表背景颜色」是否可改，切换后立即重画本页
        cur_skin = self.vars["skin"].get()
        try:
            cb_skin = f.winfo_children()[-1]
            cb_skin.bind("<<ComboboxSelected>>",
                         lambda _e: self.after_idle(lambda: self._show_page("外观设定")))
        except Exception as exc:
            _swallow('vstart_clone._page_appearance', exc)

        # 颜色分组框（原版：列表背景颜色 / 栏目文字颜色 / 默认文字颜色）
        box = tk.LabelFrame(p, text="颜色", font=("Microsoft YaHei", 8))
        box.grid(row=1, column=0, columnspan=4, sticky="w", padx=6, pady=3)
        f1 = tk.Frame(box); f1.pack(fill="x", padx=8, pady=2)
        tk.Label(f1, text="列表背景颜色：", width=14, anchor="w").pack(side="left")
        if skin_allows_bg_color(str(cur_skin)):
            self._color_combo(f1, "list_bg_color", width=10, inline=True)
        else:
            tk.Label(f1, text="该皮肤不允许修改背景色", anchor="w",
                     fg="#404040", font=("Microsoft YaHei", 8)).pack(side="left")
        f2 = tk.Frame(box); f2.pack(fill="x", padx=8, pady=2)
        tk.Label(f2, text="栏目文字颜色：", width=14, anchor="w").pack(side="left")
        self._color_combo(f2, "cat_font_color", width=10, inline=True)
        f3 = tk.Frame(box); f3.pack(fill="x", padx=8, pady=2)
        tk.Label(f3, text="默认文字颜色：", width=14, anchor="w").pack(side="left")
        self._color_combo(f3, "def_font_color", width=10, inline=True)

        f = self._row(p, 2)
        self._check(f, "big_icon", "大图标模式", inline=True)
        self._check(f, "allow_row", "允许横排", inline=True)
        tk.Button(f, text="间距调整", command=self._dlg_spacing).pack(side="left", padx=8)
        f = self._row(p, 3)
        self._check(f, "label_right", "标题居右", inline=True)
        self._check(f, "hide_cat_title", "隐藏标题", inline=True)
        tk.Button(f, text="设置字体", command=self._set_font).pack(side="left", padx=8)
        f = self._row(p, 4)
        self._check(f, "hide_search_btn", "隐藏搜索按钮", inline=True)
        # 原版「其他」行：简单提示条下拉
        f = self._row(p, 5)
        tk.Label(f, text="其他：").pack(side="left")
        tip_v = tk.StringVar(value="简单提示条" if self.cfg["options"].get("use_simple_tip", True)
                             else "详细提示条")
        self.vars["__tip_mode"] = tip_v
        ttk.Combobox(f, textvariable=tip_v, values=["简单提示条", "详细提示条"],
                     width=12, state="readonly").pack(side="left", padx=(0, 12))

        f = self._row(p, 7)
        tk.Label(f, text="列表透明：").pack(side="left")
        tv = tk.IntVar(value=int(self.cfg["options"].get("list_alpha", 100)))
        self.vars["list_alpha"] = tv
        tk.Scale(f, from_=10, to=100, orient="horizontal", variable=tv,
                 length=150, showvalue=False).pack(side="left")
        tk.Label(f, text="(不透明)").pack(side="left")
        f = self._row(p, 8)
        tk.Label(f, text="时间格式：").pack(side="left")
        self._combo(f, "time_format", ["m月d日 week time", "yyyy-mm-dd", "hh:mm"], width=20)

    def _set_font(self):
        """字体设置：选择字体族与字号，立即作用于列表与栏目文字。"""
        from tkinter import simpledialog, font as tkfont
        opt = self.cfg["options"]
        cur = opt.get("font_family") or "Microsoft YaHei"
        names = sorted(set(tkfont.families(self)))
        family = simpledialog.askstring(
            "设置字体", "字体名称（例如 Microsoft YaHei、SimSun、宋体）：",
            initialvalue=cur, parent=self)
        if not family:
            return
        family = family.strip()
        if names and family not in names:
            messagebox.showwarning(
                "设置字体", f"系统里没有字体“{family}”，将按系统默认字体显示。", parent=self)
        try:
            cur_size = int(opt.get("font_size", 9) or 9)
        except Exception:
            cur_size = 9
        size = simpledialog.askinteger("设置字体", "字号（6-32）：", parent=self,
                                       initialvalue=cur_size, minvalue=6, maxvalue=32)
        if not size:
            return
        opt["font_family"] = family
        opt["font_size"] = str(size)
        self.save()
        self._render()
        messagebox.showinfo("设置字体", f"已应用字体：{family} {size}", parent=self)
    def _dlg_spacing(self):
        from tkinter import simpledialog
        cur = self.cfg.get("row_height", 23)
        v = simpledialog.askinteger("间距调整", "行间距（像素）：", parent=self,
                                    initialvalue=cur, minvalue=16, maxvalue=60)
        if v:
            self.cfg["row_height"] = v

    def _page_traystart(self):
        p = self._new_page()
        self._check(p, "tray_start_enable", "启用TrayStart", 0, 0, 2)
        self._check(p, "tray_start_hide", "启动时隐藏主界面", 0, 2, 2)
        tk.Label(p, text="使用以下类别文件：", font=("Microsoft YaHei", 8),
                 anchor="w").grid(row=1, column=0, columnspan=4, sticky="w", pady=(6, 2))
        f = self._row(p, 2)
        page_names = [pg.get("name", "") for pg in self.cfg.get("pages", [])] \
            or ["我的程序", "我的文件夹", "网址"]
        sel_names = self.cfg["options"].get("traystart_cats", [])
        lb = tk.Listbox(f, selectmode="multiple", height=5, width=32,
                        font=("Microsoft YaHei", 9), exportselection=False)
        for i, n in enumerate(page_names):
            lb.insert("end", n)
            if n in sel_names:
                lb.selection_set(i)
        lb.pack(side="left")
        def save_sel():
            picked = [page_names[i] for i in lb.curselection()]
            self.cfg["options"]["traystart_cats"] = picked
            # 同步原版 Config.ini 的单值键 TrayStartFile
            self.cfg["options"]["tray_start_file"] = picked[0] if picked else ""
        lb.bind("<<ListboxSelect>>", lambda _: save_sel())
        tk.Label(p, text="注：启用 Traystart 后，可以用左键点击 MStart 的托盘图标，\n"
                         "以菜单的形式，列出选择的类别内容。",
                 font=("Microsoft YaHei", 8), fg="#333333", justify="left").grid(
                     row=3, column=0, columnspan=4, sticky="w", pady=(12, 0))

    def _page_other(self):
        p = self._new_page()
        self._heading(p, "数据备份与恢复", 0)
        f = self._row(p, 1)
        tk.Button(f, text="数据备份", width=10, command=self._backup_data).pack(side="left", padx=4)
        tk.Button(f, text="数据恢复", width=10, command=self._restore_data).pack(side="left", padx=4)
        self._check(f, "auto_backup", "自动备份", inline=True)

        # 复刻版扩展：把整套配置导出成文件 / 从文件导入（换机器、备份都靠它）
        self._heading(p, "配置导入导出", 2)
        f = self._row(p, 3)
        tk.Button(f, text="导出配置…", width=10,
                  command=self._export_config).pack(side="left", padx=4)
        tk.Button(f, text="导入配置…", width=10,
                  command=self._import_config).pack(side="left", padx=4)
        tk.Label(f, text="（含插件设置、图标缓存）", fg=T.TEXT_SECONDARY,
                 font=("Microsoft YaHei", 8)).pack(side="left", padx=4)

        self._heading(p, "MStart 进程", 4)
        f = self._row(p, 5)
        tk.Label(f, text="优先级：").pack(side="left")
        self._combo(f, "process_priority", ["标准", "高", "低"], width=8)

        self._heading(p, "杂项", 6)
        f = self._row(p, 7)
        tk.Button(f, text="IE主页锁定设置", width=16, command=self._ie_lock).pack(side="left", padx=4)
        tk.Button(f, text="创建桌面快捷方式", width=16, command=self._create_desktop_shortcut).pack(side="left", padx=4)
        f = self._row(p, 8)
        tk.Button(f, text="检查U盘路径…", width=14,
                  command=lambda: getattr(self.master, "_check_volumes", lambda: None)()
                  ).pack(side="left", padx=4)
        tk.Label(f, text="（换盘符后手动点一次）",
                 fg=T.TEXT_SECONDARY, font=("Microsoft YaHei", 8)).pack(side="left", padx=4)

        # 日志固定写用户目录，跟程序放哪无关；这里给三个入口，不用去翻文件夹
        self._heading(p, "运行日志", 10)
        f = self._row(p, 11)
        tk.Button(f, text="查看日志", width=10,
                  command=self._open_log).pack(side="left", padx=4)
        tk.Button(f, text="日志目录", width=10,
                  command=self._open_log_dir).pack(side="left", padx=2)
        tk.Button(f, text="复制路径", width=10,
                  command=self._copy_log_dir).pack(side="left", padx=2)
        f = self._row(p, 12)
        tk.Label(f, text="位置：%s" % LOG_DIR, fg=T.TEXT_SECONDARY,
                 font=("Microsoft YaHei", 7)).pack(side="left", padx=4)

    # ---------- 「验证」页：登录/锁定口令 + 栏目加密 ----------
    def _page_verify(self):
        p = self._new_page()
        self._heading(p, "验证", 0)
        f = self._row(p, 1)
        tk.Label(f, text="登录验证：", width=10, anchor="w").pack(side="left")
        has_login = bool(self.cfg["options"].get("login_pwd_hash"))
        for text, cmd, enabled in (("设置口令", self._set_login_pwd, True),
                                   ("修改口令", self._mod_login_pwd, has_login),
                                   ("清除口令", self._clear_login_pwd, has_login)):
            tk.Button(f, text=text, width=9, command=cmd,
                      state=("normal" if enabled else "disabled")).pack(side="left", padx=2)
        f = self._row(p, 2)
        tk.Label(f, text="锁定验证：", width=10, anchor="w").pack(side="left")
        has_lock = bool(self.cfg["options"].get("lock_pwd_hash"))
        tk.Button(f, text="修改口令", width=9, command=self._mod_lock_pwd,
                  state="normal").pack(side="left", padx=2)
        tk.Label(f, text=("已设口令" if has_lock else "未设口令"),
                 fg=("#1a7f37" if has_lock else "#b00020"),
                 font=("Microsoft YaHei", 8)).pack(side="left", padx=4)
        f = self._row(p, 3)
        w = self._check(f, "lock_start", "启动锁定（点图标不启动）", inline=True)
        w.configure(command=self._toggle_lock_start)
        tk.Label(f, text=("登录口令：已设置" if has_login else "登录口令：未设置"),
                 fg=("#1a7f37" if has_login else "#b00020"),
                 font=("Microsoft YaHei", 8)).pack(side="left", padx=(12, 4))
        f = self._row(p, 4)
        self._check(f, "relock_on_show", "从托盘唤出也验口令", inline=True)
        tk.Label(f, text="（不勾=仅启动时验证）",
                 fg=T.TEXT_SECONDARY, font=("Microsoft YaHei", 8)).pack(side="left", padx=4)

        # 栏目加密：以前只能右键栏目点「栏目加密」，设完看不出状态也不好改；
        # 这里统一列出全部栏目，加密/取消/改口令都在这一处完成。
        self._heading(p, "栏目加密", 6)
        f = self._row(p, 7)
        box = tk.Frame(f)
        box.pack(side="left")
        lb = tk.Listbox(box, height=8, width=24, font=("Microsoft YaHei", 8),
                        exportselection=False, activestyle="dotbox")
        sb = tk.Scrollbar(box, orient="vertical", command=lb.yview, width=12)
        lb.configure(yscrollcommand=sb.set)
        lb.pack(side="left")
        sb.pack(side="left", fill="y")
        self.cat_enc_list = lb
        col = tk.Frame(f)
        col.pack(side="left", anchor="n", padx=(8, 0))
        tk.Button(col, text="加密所选", width=10,
                  command=self._catenc_lock).pack(anchor="w", pady=1)
        tk.Button(col, text="取消加密", width=10,
                  command=self._catenc_unlock).pack(anchor="w", pady=1)
        tk.Button(col, text="修改口令", width=10,
                  command=self._catenc_chpass).pack(anchor="w", pady=1)
        tk.Button(col, text="全部取消", width=10,
                  command=self._catenc_clear).pack(anchor="w", pady=1)
        f = self._row(p, 8)
        tk.Label(f, text="带锁的栏目每次唤出后重新上锁，点它要输口令（忘密码用「全部取消」）。",
                 fg=T.TEXT_SECONDARY, font=("Microsoft YaHei", 7)).pack(side="left")
        self._catenc_refresh()

    # ---- 栏目加密（验证页）----
    def _catenc_rows(self):
        """全部栏目：[(分页号, 栏目号, 栏目 dict)]，跨三个分页一起列。"""
        out = []
        for pi, page in enumerate(self.cfg.get("pages") or []):
            for ci, cat in enumerate(page.get("cats") or []):
                if cat.get("hide_cat"):
                    continue
                out.append((pi, ci, cat))
        return out

    def _catenc_refresh(self):
        lb = getattr(self, "cat_enc_list", None)
        if lb is None:
            return
        try:
            if not lb.winfo_exists():
                return
            sel = lb.curselection()
            keep = sel[0] if sel else None
        except Exception:
            return
        lb.delete(0, "end")
        self._catenc_items = self._catenc_rows()
        cur = self.cfg.get("current", 0)
        for pi, _ci, cat in self._catenc_items:
            mark = "锁 " if cat.get("encrypted") else "　"
            tag = "" if pi == cur else "[分页%d] " % (pi + 1)
            lb.insert("end", "%s%s%s" % (mark, tag, cat.get("name", "")))
        # 刷新后把选中行留住，不然点一次「加密所选」选中就没了，接连操作很别扭
        try:
            if keep is not None and keep < lb.size():
                lb.selection_set(keep)
                lb.activate(keep)
                lb.see(keep)
        except Exception as exc:
            _swallow('vstart_clone._catenc_refresh', exc)

    def _catenc_pick(self):
        lb = getattr(self, "cat_enc_list", None)
        if lb is None:
            return None
        sel = lb.curselection()
        if not sel:
            messagebox.showinfo("栏目加密", "请先在列表里选一个栏目。", parent=self)
            return None
        try:
            return (getattr(self, "_catenc_items", []) or [])[sel[0]]
        except Exception:
            return None

    def _catenc_after(self):
        """改完写盘 + 刷新列表 + 主界面重绘（锁/未锁的显示立刻变）。"""
        try:
            fn = self.save
            argc = getattr(getattr(fn, "__func__", fn), "__code__", None)
            takes_cfg = bool(argc and argc.co_argcount >= 2)
            if takes_cfg:
                fn(self.cfg)
            else:
                fn()
        except Exception as exc:
            _swallow('vstart_clone._catenc_after', exc)
        self._catenc_refresh()
        try:
            self.master._render()
        except Exception as exc:
            _swallow('vstart_clone._catenc_after', exc)
        # 口令框会抢走 grab，关掉之后要把高级设置自己抓回来，否则点不动
        try:
            self.grab_set()
        except Exception as exc:
            _swallow('vstart_clone._catenc_after', exc)

    def _catenc_lock(self):
        got = self._catenc_pick()
        if not got:
            return
        _pi, _ci, cat = got
        name = cat.get("name", "")
        if cat.get("encrypted"):
            messagebox.showinfo("栏目加密", "「%s」已经是加密状态了。" % name, parent=self)
            return
        digest = security.set_password(self, "栏目加密")
        if not digest:
            return
        cat["encrypted"] = True
        cat["pwd_hash"] = digest
        cat["_unlocked"] = True          # 刚设完不用立刻再输一遍
        self._catenc_after()
        messagebox.showinfo("栏目加密", "「%s」已加密，展开它需要口令。" % name, parent=self)

    def _catenc_unlock(self):
        got = self._catenc_pick()
        if not got:
            return
        _pi, _ci, cat = got
        name = cat.get("name", "")
        if not cat.get("encrypted"):
            messagebox.showinfo("栏目加密", "「%s」本来就没加密。" % name, parent=self)
            return
        digest = cat.get("pwd_hash") or ""
        if digest:
            if security.ask_password(self, "栏目加密",
                                     "请输入「%s」当前的口令：" % name, digest) is None:
                return
        cat["encrypted"] = False
        cat.pop("pwd_hash", None)
        cat.pop("_unlocked", None)
        self._catenc_after()
        messagebox.showinfo("栏目加密", "「%s」已取消加密。" % name, parent=self)

    def _catenc_chpass(self):
        got = self._catenc_pick()
        if not got:
            return
        _pi, _ci, cat = got
        name = cat.get("name", "")
        if not cat.get("encrypted"):
            messagebox.showinfo("栏目加密", "「%s」还没加密，先点「加密所选」。" % name, parent=self)
            return
        digest = cat.get("pwd_hash") or ""
        if digest:
            if security.ask_password(self, "栏目加密",
                                     "请输入「%s」当前的口令：" % name, digest) is None:
                return
        new_digest = security.set_password(self, "栏目加密")
        if not new_digest:
            return
        cat["pwd_hash"] = new_digest
        self._catenc_after()
        messagebox.showinfo("栏目加密", "「%s」的口令已更新。" % name, parent=self)

    def _catenc_clear(self):
        locked = [c for c in self._catenc_rows() if c[2].get("encrypted")]
        if not locked:
            messagebox.showinfo("栏目加密", "目前没有任何加密栏目。", parent=self)
            return
        if not messagebox.askyesno(
                "栏目加密",
                "要取消全部 %d 个栏目的加密吗？\n\n（忘了口令时也走这里，"
                "取消后栏目内容会重新显示，可再重新加密。）" % len(locked),
                parent=self):
            return
        # 设过登录口令的，先验一次登录口令；没设就只凭上面的确认框
        login = self.cfg["options"].get("login_pwd_hash") or ""
        if login:
            if security.ask_password(self, "栏目加密",
                                     "请输入登录口令以确认：", login) is None:
                return
        for _pi, _ci, cat in locked:
            cat["encrypted"] = False
            cat.pop("pwd_hash", None)
            cat.pop("_unlocked", None)
        self._catenc_after()
        messagebox.showinfo("栏目加密", "已取消全部栏目加密。", parent=self)

    # ---- 运行日志 ----
    def _open_log(self):
        """用记事本打开最新的日志文件。"""
        p = LOG_DIR / "crash.log"
        if not p.is_file():
            for name in ("error.log", "desktoplite-error.log"):
                q = LOG_DIR / name
                if q.is_file():
                    p = q
                    break
        if not p.is_file():
            messagebox.showinfo("运行日志",
                                "还没有生成日志。\n\n目录：\n%s" % LOG_DIR,
                                parent=self)
            self._open_log_dir()
            return
        try:
            os.startfile(str(p))
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror("运行日志", "打不开文件：%s\n\n%s" % (exc, p),
                                 parent=self)

    def _open_log_dir(self):
        try:
            LOG_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(LOG_DIR))
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror("运行日志", "打不开目录：%s\n\n%s" % (exc, LOG_DIR),
                                 parent=self)

    def _copy_log_dir(self):
        try:
            self.clipboard_clear()
            self.clipboard_append(str(LOG_DIR))
            messagebox.showinfo("运行日志", "路径已复制：\n%s" % LOG_DIR, parent=self)
        except Exception as exc:                   # noqa: BLE001
            messagebox.showerror("运行日志", str(exc), parent=self)

    # 说明：原版「其他」页到【杂项】即结束。复刻版自身多出来的三项
    # （锁定最近使用 / 累计统计 / 与原版共用 Config.ini）不再塞进这里，
    # 改为放在「最近使用」按钮右键菜单与主菜单里，保证本页与原版逐像素一致。
    def _legacy_other_extras(self, p):
        self._check(p, "lock_recent", "锁定「最近使用」按钮(不随启动变化)", 12, 0, 2)
        st = self.cfg.get("stats") or {}
        tk.Label(p, text=f"累计启动 {int(st.get('run_count', 0))} 次 · 累计点击 {int(st.get('click_count', 0))} 次",
                 anchor="w", fg=T.TEXT_SECONDARY, font=("Microsoft YaHei", 8)).grid(
            row=13, column=0, columnspan=4, sticky="w", padx=(0, 6))

        self._check(p, "share_config_ini", "共用 Files\\Config.ini（自动读写）", 14, 0, 4)
        f = self._row(p, 15)
        tk.Button(f, text="立即导入", width=10,
                  command=lambda: getattr(self.master, "_do_import_ini", lambda: None)()).pack(side="left", padx=(0, 6))
        tk.Button(f, text="写回文件", width=10,
                  command=lambda: getattr(self.master, "_export_ini", lambda: None)()).pack(side="left", padx=(0, 6))
        _ini = config_ini.find_ini(APP_DIR)
        tk.Label(f, text=("已连接 " + str(_ini)) if _ini else "未找到 Files\\Config.ini",
                 fg="#1a7f37" if _ini else "#b00020",
                 font=("Microsoft YaHei", 7)).pack(side="left")

    def _backup_data(self):
        """数据备份：在原版同款 BackUp 目录生成 YYYYMMDD.vbak（zip 包）。"""
        import zipfile
        import datetime
        bdir = APP_DIR / "BackUp"
        cfgdir = APP_DIR / "config"
        try:
            bdir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.date.today().strftime("%Y%m%d")
            dst = bdir / f"{stamp}.vbak"
            if dst.exists():
                dst = bdir / (datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".vbak")
            with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
                cfg = cfgdir / "launcher.json"
                if cfg.exists():
                    z.write(cfg, "launcher.json")
                icons = cfgdir / "icons"
                if icons.is_dir():
                    for p in icons.iterdir():
                        if p.is_file():
                            z.write(p, f"icons/{p.name}")
                plugins = cfgdir / "plugins"
                if plugins.is_dir():
                    for p in plugins.iterdir():
                        if p.is_file():
                            z.write(p, f"plugins/{p.name}")
            size = dst.stat().st_size
            messagebox.showinfo("数据备份", f"备份完成：\n{dst}\n（{size} 字节）", parent=self)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("数据备份", f"备份失败：{exc}", parent=self)
    def _after_restore(self, msg: str) -> None:
        """恢复完成后重载配置并让主窗口重绘。

        _render 只存在于主窗口（VStartClone），这里 self 是高级设置对话框，
        以前直接调 self._render() 会抛 AttributeError，导致「恢复成功却弹恢复失败」。
        """
        new_cfg = load_cfg()
        self.cfg = new_cfg
        try:
            self.original = copy.deepcopy(new_cfg.get("options", {}))
        except Exception as exc:  # noqa: BLE001
            _swallow('vstart_clone._restore_data', exc)
        try:
            self.master.cfg = new_cfg
            self.master._apply_options()
            self.master._render()
        except Exception as exc:  # noqa: BLE001
            _swallow('vstart_clone._restore_data', exc)
        messagebox.showinfo("数据恢复", msg, parent=self)

    def _restore_data(self):
        """数据恢复：支持本程序 .vbak（zip）和原版音速启动 .vbak（索引+数据块）。"""
        import zipfile
        import shutil
        import vbak_import
        src_path = filedialog.askopenfilename(
            title="数据恢复",
            filetypes=[("MStart 备份", "*.vbak"), ("Zip 包", "*.zip"),
                       ("所有文件", "*.*")],
            parent=self)
        if not src_path:
            return
        cfgdir = APP_DIR / "config"
        try:
            if vbak_import.is_vbak(src_path):
                # ---- 原版 .vbak：先预览，再确认覆盖 ----
                new_cfg, stat = vbak_import.import_to_config(src_path, self.cfg)
                lines = [f"检测到旧版备份（{Path(src_path).name}）",
                         "", f"页数：{stat['pages']}",
                         f"快捷方式：{stat['entries']} 个", ""]
                for pg in new_cfg["pages"]:
                    n = sum(len(c["entries"]) for c in pg["cats"])
                    lines.append(f"· {pg['name']}：{n} 个"
                                 f"（{len(pg['cats'])} 栏）")
                lines += ["", "恢复后当前配置会被替换（原配置自动留一份备份）。",
                          "确定恢复？"]
                if not messagebox.askyesno("数据恢复", "\n".join(lines), parent=self):
                    return
                bdir = APP_DIR / "BackUp"
                bdir.mkdir(parents=True, exist_ok=True)
                cur = cfgdir / "launcher.json"
                if cur.exists():
                    shutil.copy2(cur, bdir / "launcher-恢复前.json")
                cfgdir.mkdir(parents=True, exist_ok=True)
                save_cfg(new_cfg)
                self._after_restore(
                    f"恢复完成：{stat['entries']} 个快捷方式。\n"
                    f"原配置已备份到 BackUp\\launcher-恢复前.json")
                return
            # ---- 本程序 .vbak / .zip ----
            with zipfile.ZipFile(src_path) as z:
                names = z.namelist()
                if "launcher.json" not in names:
                    raise ValueError("备份文件里没有 launcher.json")
                cfgdir.mkdir(parents=True, exist_ok=True)
                (cfgdir / "launcher.json").write_bytes(z.read("launcher.json"))
                for n in names:
                    if n.startswith("icons/") and n.count("/") == 1:
                        (cfgdir / "icons").mkdir(parents=True, exist_ok=True)
                        (cfgdir / "icons" / Path(n).name).write_bytes(z.read(n))
                    elif n.startswith("plugins/") and n.count("/") == 1:
                        (cfgdir / "plugins").mkdir(parents=True, exist_ok=True)
                        (cfgdir / "plugins" / Path(n).name).write_bytes(z.read(n))
            self._after_restore("恢复完成，界面已重新加载。")
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("数据恢复", f"恢复失败：{exc}", parent=self)
    def _export_config(self):
        """把 config 目录整套（launcher.json + 各插件 json + 图标/插件缓存）打包导出。"""
        import zipfile
        import datetime
        cfgdir = APP_DIR / "config"
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
        dst = filedialog.asksaveasfilename(
            title="导出配置",
            defaultextension=".vcfg",
            initialfile=f"MStart配置-{stamp}.vcfg",
            filetypes=[("MStart 配置包", "*.vcfg"), ("Zip 包", "*.zip")],
            parent=self)
        if not dst:
            return
        try:
            n = 0
            with zipfile.ZipFile(dst, "w", zipfile.ZIP_DEFLATED) as z:
                for p in sorted(cfgdir.rglob("*")):
                    if not p.is_file():
                        continue
                    # 只带配置和缓存，不带日志/临时文件/收到的图片语音
                    if p.suffix.lower() in (".log", ".tmp", ".bak"):
                        continue
                    rel_parts = p.relative_to(cfgdir).parts
                    if rel_parts and rel_parts[0] in ("feiq_recv", "feiq_voice"):
                        continue
                    z.write(p, str(p.relative_to(cfgdir)))
                    n += 1
            messagebox.showinfo("导出配置",
                                f"已导出 {n} 个文件：\n{dst}", parent=self)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("导出配置", f"导出失败：{exc}", parent=self)

    def _import_config(self):
        """从 .vcfg/.zip 导入配置；导入前先把现有配置自动备份到 BackUp 目录。"""
        import zipfile
        import datetime
        src = filedialog.askopenfilename(
            title="导入配置",
            filetypes=[("MStart 配置包", "*.vcfg"), ("Zip 包", "*.zip"),
                       ("所有文件", "*.*")],
            parent=self)
        if not src:
            return
        if not messagebox.askyesno(
                "导入配置",
                "导入会覆盖当前的快捷方式、栏目和插件设置。\n"
                "（当前配置会先自动备份到 BackUp 目录）\n\n继续导入？", parent=self):
            return
        cfgdir = APP_DIR / "config"
        try:
            bdir = APP_DIR / "BackUp"
            bdir.mkdir(parents=True, exist_ok=True)
            bak = bdir / ("导入前-" + datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + ".vbak")
            with zipfile.ZipFile(bak, "w", zipfile.ZIP_DEFLATED) as z:
                for p in cfgdir.rglob("*"):
                    if p.is_file():
                        z.write(p, str(p.relative_to(cfgdir)))
            n = 0
            with zipfile.ZipFile(src) as z:
                names = [x for x in z.namelist() if not x.endswith("/")]
                if not any(x.endswith("launcher.json") for x in names):
                    raise ValueError("这个文件里没有 launcher.json，不是配置包")
                for name in names:
                    rel = Path(name)
                    if rel.is_absolute() or ".." in rel.parts:
                        continue                     # 防目录穿越
                    out = cfgdir / rel
                    out.parent.mkdir(parents=True, exist_ok=True)
                    out.write_bytes(z.read(name))
                    n += 1
            # 重新加载并刷新界面（主窗口在 master 上）
            new_cfg = load_cfg()
            self.cfg = new_cfg
            self.original = copy.deepcopy(new_cfg.get("options", {}))
            try:
                self.master.cfg = new_cfg
                self.master._apply_options()
                self.master._render()
            except Exception as exc:
                _swallow('vstart_clone._import_config', exc)
            messagebox.showinfo(
                "导入配置",
                f"已导入 {n} 个文件。\n原配置备份：{bak.name}\n"
                "部分设置需要重启本程序后完全生效。", parent=self)
        except Exception as exc:  # noqa: BLE001
            messagebox.showerror("导入配置", f"导入失败：{exc}", parent=self)

    def _set_login_pwd(self):
        security.dialog_login_pwd(self)
    def _mod_login_pwd(self):
        security.dialog_login_pwd(self)
    def _clear_login_pwd(self):
        opt = self.cfg["options"]
        digest = opt.get("login_pwd_hash")
        if not digest:
            messagebox.showinfo("登录验证", "尚未设置登录口令。", parent=self)
            return
        pwd = security.ask_password(self, "登录验证", "请输入当前口令：", digest)
        if pwd is None:
            return
        opt["login_pwd_hash"] = ""
        self.save()
        messagebox.showinfo("登录验证", "登录口令已清除。", parent=self)
    def _mod_lock_pwd(self):
        security.dialog_lock_pwd(self)

    def _toggle_lock_start(self):
        """设置页里勾/取消「启动锁定」：取消时先验锁定口令。"""
        var = self.vars.get("lock_start")
        if var is None:
            return
        if var.get():
            return      # 勾上=加锁，不需要口令
        digest = self.master.cfg["options"].get("lock_pwd_hash")
        if not digest:
            return      # 没设锁定口令，直接解锁
        pwd = security.ask_password(self, "锁定验证", "请输入锁定口令：", digest)
        if pwd is None:
            var.set(True)   # 口令不对/取消 → 保持锁定
            return
    def _ie_lock(self):
        IEHomeDialog(self)
    def _create_desktop_shortcut(self):
        try:
            desktop = Path(os.path.join(os.environ.get("USERPROFILE", ""), "Desktop"))
            exe = sys.executable if getattr(sys, "frozen", False) else Path(__file__).resolve()
            # 用简单的 .url 快捷方式（.lnk 需 COM，这里用 bat 包装避免依赖）
            target = desktop / "MStart.url"
            target.write_text(f"[InternetShortcut]\nURL=file:///{str(exe).replace(chr(92), '/')}\n",
                              encoding="utf-8")
            messagebox.showinfo("创建桌面快捷方式", f"已在桌面创建：{target.name}", parent=self)
        except Exception as e:
            messagebox.showinfo("创建桌面快捷方式", f"创建失败：{e}", parent=self)

    # ---------- 结果 ----------
    def _capture(self):
        for key, var in self.vars.items():
            if key.startswith("_"):
                continue
            try:
                value = var.get()
            except Exception:
                continue
            conv = self.converters.get(key)
            if conv is not None:
                try:
                    value = conv(value)
                except Exception:
                    continue
            elif key in self.inverted:
                value = not bool(value)
            self.cfg["options"][key] = value
        # 「简单提示条」下拉 → 原版 UseSimpleTip
        if "__tip_mode" in self.vars:
            self.cfg["options"]["use_simple_tip"] = (
                self.vars["__tip_mode"].get() == "简单提示条")

    def _ok(self):
        self._capture()
        self.save(self.cfg)
        self.apply_cb()
        # 用户点「确定」才同步回原版 Config.ini：只在这里写，避免一启动就拿默认值
        # 覆盖掉原版里用户自己的设置。
        try:
            exp = getattr(self.master, "_export_ini_silent", None)
            if callable(exp):
                exp()
        except Exception as exc:                         # noqa: BLE001
            _swallow('vstart_clone._ok', exc)
        self.destroy()

    def _cancel(self):
        self.cfg["options"] = copy.deepcopy(self.original)
        self.destroy()

    def _reset(self):
        defaults = DEFAULT["options"]
        for key, val in defaults.items():
            var = self.vars.get(key)
            if key in self.converters:
                if isinstance(var, tk.StringVar):
                    var.set(colorref_to_name(val))
            elif key in self.inverted and isinstance(var, tk.BooleanVar):
                var.set(not bool(val))
            elif isinstance(var, tk.BooleanVar):
                var.set(bool(val))
            elif isinstance(var, tk.StringVar):
                var.set(str(val))
        if "tray_mode" in self.vars:
            self._set_tray(self.vars["tray_mode"].get())
        # 只覆盖 DEFAULT 里存在的键：folder_pwd_hash / lock_pwd_hash /
        # plugin_order / height 这些运行时键不在 DEFAULT 里，整份替换会把
        # 用户口令一起抹掉（口令退回默认 12345）。
        opt = self.cfg.setdefault("options", {})
        for key, val in defaults.items():
            opt[key] = copy.deepcopy(val)


class IconPickerDialog(tk.Toplevel):
    """原版「选择图标」：从 VIcon 图标库 / 内置图标 / 自定义文件里挑一个。

    选中后把图标导出成 ``config/icons/pick_*.ico``，返回该路径，
    这样条目里存的是稳定路径，不依赖原版安装目录。
    """

    COLS = 12
    CELL = 36

    def __init__(self, master, lib, current: str = ""):
        super().__init__(master)
        self.title("选择图标")
        self.transient(master)
        self.resizable(False, False)
        self.result: str | None = None
        self.lib = lib
        self.current = current
        self.cols = self.COLS
        self._imgs: dict[str, ImageTk.PhotoImage] = {}
        self._cells: list[tuple[str, str, int, int]] = []  # (key, 显示名, x0, y0)
        self.selected: str | None = None
        self._sources: list[tuple[str, list[tuple[str, str]]]] = []
        self._build_sources()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry(f"520x430+{(sw - 520) // 2}+{(sh - 430) // 2}")
        self._build()

    # ---------- 数据源 ----------
    def _build_sources(self) -> None:
        libs: list[tuple[str, list[tuple[str, str]]]] = []
        if self.lib is not None and self.lib.ok:
            items = [(f"vicon:{e[1]}", e[1]) for e in self.lib.entries]
            libs.append((f"VIcon 图标库（{len(items)} 个）", items))
        builtin: list[tuple[str, str]] = []
        # 原版内置图标集 Icons\Small
        original = app_paths.original_dir()
        for d in ((original / "Icons" / "Small",) if original is not None else ()):
            try:
                if d.is_dir():
                    for p in sorted(d.glob("*.ico")):
                        builtin.append((f"file:{p}", p.stem))
            except OSError:
                pass
        # 复刻版自带图标
        try:
            for p in sorted(ICONS.glob("*.png")):
                builtin.append((f"file:{p}", p.stem.replace("Small_", "").replace("System_", "")))
        except OSError:
            pass
        if builtin:
            libs.append((f"内置图标（{len(builtin)} 个）", builtin))
        self._sources = libs

    # ---------- 界面 ----------
    def _build(self) -> None:
        top = tk.Frame(self)
        top.pack(fill="x", padx=8, pady=(8, 4))
        tk.Label(top, text="图标来源：", font=("Microsoft YaHei", 9)).pack(side="left")
        self.src_var = tk.StringVar(value=self._sources[0][0] if self._sources else "")
        cb = ttk.Combobox(top, textvariable=self.src_var, state="readonly", width=30,
                          values=[s[0] for s in self._sources])
        cb.pack(side="left")
        cb.bind("<<ComboboxSelected>>", lambda _e: self._fill())
        tk.Button(top, text="自定义文件…", command=self._pick_file).pack(side="left", padx=8)

        mid = tk.Frame(self)
        mid.pack(fill="both", expand=True, padx=8)
        self.canvas = tk.Canvas(mid, bg="white", highlightthickness=1,
                                highlightbackground="#a0a0a0")
        vs = ttk.Scrollbar(mid, orient="vertical", command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=vs.set)
        self.canvas.pack(side="left", fill="both", expand=True)
        vs.pack(side="left", fill="y")
        self.canvas.bind("<Button-1>", self._on_click)
        self.canvas.bind("<MouseWheel>", self._on_wheel)
        self.canvas.bind("<Configure>", self._on_resize)

        bottom = tk.Frame(self)
        bottom.pack(fill="x", padx=8, pady=6)
        self.info = tk.Label(bottom, text="未选择", anchor="w",
                             font=("Microsoft YaHei", 8), fg="#333333")
        self.info.pack(side="left")
        tk.Button(bottom, text="确定", width=9, command=self._ok).pack(side="right", padx=(6, 0))
        tk.Button(bottom, text="取消", width=9, command=self.destroy).pack(side="right")
        self._fill()

    def _on_wheel(self, event):
        self.canvas.yview_scroll(-1 if event.delta > 0 else 1, "units")

    def _on_resize(self, event):
        """窗口宽度变化时按实际宽度重排列数。"""
        cols = max(6, (event.width - 10) // self.CELL)
        if cols != self.cols:
            self.cols = cols
            keep = self.selected
            self._fill()
            if keep:
                self.selected = keep
                self._highlight(keep)

    def _items(self) -> list[tuple[str, str]]:
        for name, items in self._sources:
            if name == self.src_var.get():
                return items
        return []

    def _fill(self) -> None:
        c = self.canvas
        c.delete("all")
        self._cells.clear()
        self.selected = None
        self.info.configure(text="未选择")
        items = self._items()
        if not items:
            c.create_text(12, 12, anchor="nw", text="（没有可用图标）", fill=T.TEXT_SECONDARY)
            c.configure(scrollregion=(0, 0, 0, 0))
            return
        cols, cell = self.cols, self.CELL
        for i, (key, label) in enumerate(items):
            x = (i % cols) * cell + 4
            y = (i // cols) * cell + 4
            ph = self._thumb(key, 28)
            if ph is not None:
                c.create_image(x + 3, y + 3, anchor="nw", image=ph)
            c.create_rectangle(x, y, x + cell - 4, y + cell - 4,
                               outline="#d0d0d0", tags=("cell", f"c{i}"))
            self._cells.append((key, label, x, y))
        rows = (len(items) + cols - 1) // cols
        c.configure(scrollregion=(0, 0, cols * cell + 8, rows * cell + 8))

    def _highlight(self, key: str) -> None:
        self.canvas.delete("sel")
        for k, label, x0, y0 in self._cells:
            if k == key:
                self.canvas.create_rectangle(x0 - 1, y0 - 1, x0 + self.CELL - 3,
                                             y0 + self.CELL - 3,
                                             outline="#1a5fb4", width=2, tags="sel")
                self.info.configure(text=f"已选择：{label}")
                return

    def _thumb(self, key: str, size: int):
        if key in self._imgs:
            return self._imgs[key]
        try:
            if key.startswith("vicon:"):
                im = self.lib.image(key[6:]) if self.lib else None
            else:
                im = Image.open(key[5:]).convert("RGBA")
            if im is None:
                return None
            im = im.resize((size, size), Image.Resampling.LANCZOS)
            ph = ImageTk.PhotoImage(im)
            self._imgs[key] = ph
            return ph
        except Exception:
            return None

    def _on_click(self, event):
        y = self.canvas.canvasy(event.y)
        x = self.canvas.canvasx(event.x)
        for key, label, x0, y0 in self._cells:
            if x0 <= x <= x0 + self.CELL - 4 and y0 <= y <= y0 + self.CELL - 4:
                self.selected = key
                self._highlight(key)
                return

    def _pick_file(self):
        p = filedialog.askopenfilename(
            title="选择图标文件",
            filetypes=[("图标", "*.ico *.png *.bmp"), ("所有文件", "*.*")],
            parent=self)
        if not p:
            return
        name = f"自定义（{Path(p).name}）"
        for i, (n, items) in enumerate(self._sources):
            if n.startswith("自定义"):
                items.append((f"file:{p}", Path(p).stem))
                self.src_var.set(n)
                self._fill()
                return
        self._sources.append((name, [(f"file:{p}", Path(p).stem)]))
        self.src_var.set(name)
        self._fill()

    def _ok(self):
        if not self.selected:
            messagebox.showinfo("选择图标", "请先点选一个图标。", parent=self)
            return
        dst = self._export(self.selected)
        if dst is None:
            messagebox.showerror("选择图标", "导出图标失败。", parent=self)
            return
        self.result = dst
        self.destroy()

    def _export(self, key: str) -> str | None:
        try:
            if key.startswith("vicon:"):
                name = key[6:]
                safe = "".join(ch for ch in name if ch.isalnum() or ch in "-_") or "icon"
                dst = CONFIG_DIR / "icons" / f"pick_{safe}.ico"
                p = self.lib.to_ico(name, dst) if self.lib else None
                return str(p) if p else None
            src = Path(key[5:])
            if not src.exists():
                return None
            dst = CONFIG_DIR / "icons" / f"pick_{src.stem}.ico"
            dst.parent.mkdir(parents=True, exist_ok=True)
            im = Image.open(src).convert("RGBA")
            im.save(dst, format="ICO", sizes=[(16, 16), (32, 32), (48, 48)])
            return str(dst)
        except Exception:
            return None


class NewCatDialog(tk.Toplevel):
    """原版「添加栏目」：普通栏目 / 文件夹·网址栏目 + 栏目标题。"""

    def __init__(self, master):
        super().__init__(master)
        self.title("添加栏目")
        self.result = None
        self.transient(master)
        self.resizable(False, False)
        self.geometry("448x286")
        self.kind = tk.StringVar(value="normal")
        tk.Radiobutton(self, text="普通栏目", variable=self.kind, value="normal",
                       font=("Microsoft YaHei", 9)).place(x=27, y=49, anchor="w")
        tk.Radiobutton(self, text="文件夹/网址栏目", variable=self.kind, value="link",
                       font=("Microsoft YaHei", 9)).place(x=150, y=49, anchor="w")
        tk.Label(self, text="栏目标题：", font=("Microsoft YaHei", 9)).place(x=27, y=97)
        self.name = tk.Entry(self, font=("Microsoft YaHei", 9), relief="sunken", bd=1)
        self.name.insert(0, "新建栏目")
        self.name.place(x=44, y=120, width=357, height=24)
        tk.Button(self, text="确定", font=("Microsoft YaHei", 9),
                  command=self._ok).place(x=241, y=252, width=78, height=24)
        tk.Button(self, text="取消", font=("Microsoft YaHei", 9),
                  command=self.destroy).place(x=336, y=252, width=78, height=24)
        self.name.focus_set()
        self.name.select_range(0, "end")
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()
        self.wait_window()

    def _ok(self):
        name = self.name.get().strip()
        if not name:
            return
        self.result = {"name": name, "kind": self.kind.get()}
        self.destroy()


IE_MAIN_KEY = r"Software\Microsoft\Internet Explorer\Main"
IE_CP_KEY = r"Software\Policies\Microsoft\Internet Explorer\Control Panel"
IE_WOW = getattr(winreg, "KEY_WOW64_64KEY", 0)


def ie_norm_url(u: str | None) -> str:
    """主页地址归一化：留空就是空页（about:blank），不是不设置。"""
    u = (u or "").strip()
    if not u or u.lower() in ("about:blank", "空白页", "空页", "空"):
        return "about:blank"
    if "://" not in u and not u.lower().startswith("about:"):
        u = "http://" + u
    return u


def ie_home_state() -> dict:
    """读 IE 主页三处的当前值（当前用户 / 所有用户 / 策略）。"""
    out = {"hkcupage": "", "hkcudef": "", "hklmpage": "", "policy": 0}
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_MAIN_KEY, 0,
                            winreg.KEY_READ | IE_WOW) as k:
            for name, key in (("Start Page", "hkcupage"), ("Default_Page_URL", "hkcudef")):
                try:
                    out[key] = str(winreg.QueryValueEx(k, name)[0])
                except OSError:
                    pass
    except OSError:
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, IE_MAIN_KEY, 0,
                            winreg.KEY_READ | IE_WOW) as k:
            try:
                out["hklmpage"] = str(winreg.QueryValueEx(k, "Start Page")[0])
            except OSError:
                pass
    except OSError:
        pass
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_CP_KEY, 0,
                            winreg.KEY_READ | IE_WOW) as k:
            try:
                out["policy"] = int(winreg.QueryValueEx(k, "HomePage")[0])
            except OSError:
                pass
    except OSError:
        pass
    return out


def ie_home_set(url: str, lock_policy: bool = False, all_users: bool = False) -> list[str]:
    """把 IE 主页写成 url（空 = about:blank），返回失败项说明。"""
    target = ie_norm_url(url)
    errs: list[str] = []
    hives = [(winreg.HKEY_CURRENT_USER, "当前用户")]
    if all_users:
        hives.append((winreg.HKEY_LOCAL_MACHINE, "所有用户"))
    for hive, label in hives:
        try:
            with winreg.CreateKeyEx(hive, IE_MAIN_KEY, 0,
                                    winreg.KEY_SET_VALUE | IE_WOW) as k:
                winreg.SetValueEx(k, "Start Page", 0, winreg.REG_SZ, target)
                winreg.SetValueEx(k, "Default_Page_URL", 0, winreg.REG_SZ, target)
        except PermissionError:
            errs.append(f"{label}：没有权限（改所有用户需要管理员身份运行）")
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{label}：{exc}")
    try:
        if lock_policy:
            # HomePage=1 → IE 设置里「主页」变灰，其他程序改不动
            with winreg.CreateKeyEx(winreg.HKEY_CURRENT_USER, IE_CP_KEY, 0,
                                    winreg.KEY_SET_VALUE | IE_WOW) as k:
                winreg.SetValueEx(k, "HomePage", 0, winreg.REG_DWORD, 1)
        else:
            try:
                with winreg.OpenKey(winreg.HKEY_CURRENT_USER, IE_CP_KEY, 0,
                                    winreg.KEY_SET_VALUE | IE_WOW) as k:
                    winreg.DeleteValue(k, "HomePage")
            except OSError:
                pass
    except Exception as exc:  # noqa: BLE001
        errs.append(f"策略：{exc}")
    return errs


class IEHomeDialog(tk.Toplevel):
    """IE 主页锁定设置：显示实际值、支持空页、能一键修复被篡改的主页。"""

    def __init__(self, master):
        super().__init__(master)
        self.app = master
        self.title("IE主页锁定设置")
        self.transient(master)
        self.resizable(False, False)
        self.geometry("560x352")
        opt = master.cfg["options"]

        tk.Label(self, text="IE 主页（注册表实际值）", font=("Microsoft YaHei", 9, "bold")
                 ).pack(anchor="w", padx=12, pady=(10, 2))
        self.info = tk.Text(self, height=4, width=72, font=("Microsoft YaHei", 8),
                            relief="flat", bg="#f4f4f4")
        self.info.pack(padx=12, fill="x")
        self.info.configure(state="disabled")

        tk.Label(self, text="锁定地址（留空＝空页 about:blank，可防主页被篡改）：",
                 font=("Microsoft YaHei", 9)).pack(anchor="w", padx=12, pady=(10, 2))
        self.e = tk.Entry(self, width=58, font=("Microsoft YaHei", 9))
        self.e.insert(0, str(opt.get("ie_home_url") or "about:blank"))
        self.e.pack(padx=12, anchor="w")

        self.v_policy = tk.BooleanVar(value=bool(opt.get("ie_home_policy", False)))
        self.v_all = tk.BooleanVar(value=bool(opt.get("ie_home_allusers", False)))
        tk.Checkbutton(self, text="禁止其他程序修改主页（写 IE 策略，锁定更彻底）",
                       variable=self.v_policy, font=("Microsoft YaHei", 9)
                       ).pack(anchor="w", padx=12, pady=(8, 0))
        tk.Checkbutton(self, text="同时锁定“所有用户”（写 HKLM，需要管理员身份）",
                       variable=self.v_all, font=("Microsoft YaHei", 9)
                       ).pack(anchor="w", padx=12)
        tk.Label(self, text="点「锁定并修复」会把当前值和锁定值比对，被篡改过就提示并改回来。",
                 fg=T.TEXT_SECONDARY, font=("Microsoft YaHei", 8)
                 ).pack(anchor="w", padx=12, pady=(6, 0))

        row = tk.Frame(self)
        row.pack(fill="x", padx=12, pady=12)
        tk.Button(row, text="锁定并修复", width=12, command=self._apply).pack(side="left")
        tk.Button(row, text="检查当前主页", width=12, command=self._check_only).pack(side="left", padx=6)
        tk.Button(row, text="解除锁定", width=10, command=self._unlock).pack(side="left")
        tk.Button(row, text="关闭", width=8, command=self.destroy).pack(side="right")

        self._refresh()
        self.grab_set()
        self.wait_window()

    # ---------- 内部 ----------
    def _refresh(self):
        st = ie_home_state()
        lines = [
            f"当前用户 Start Page    : {st['hkcupage'] or '（未设置）'}",
            f"当前用户 Default_Page_URL: {st['hkcudef'] or '（未设置）'}",
            f"所有用户 Start Page    : {st['hklmpage'] or '（未设置）'}",
            "首页修改策略           : " + ("已禁止其他程序修改" if st["policy"] == 1 else "未启用"),
        ]
        self.info.configure(state="normal")
        self.info.delete("1.0", "end")
        self.info.insert("1.0", "\n".join(lines))
        self.info.configure(state="disabled")

    def _save_opt(self):
        opt = self.app.cfg["options"]
        opt["ie_home_url"] = ie_norm_url(self.e.get())
        opt["ie_home_policy"] = bool(self.v_policy.get())
        opt["ie_home_allusers"] = bool(self.v_all.get())
        save_cfg(self.app.cfg)

    def _target(self) -> str:
        return ie_norm_url(self.e.get())

    def _apply(self):
        """锁定并修复：先比对当前值，被篡改过就提示再修。"""
        self._save_opt()
        want = self._target()
        st = ie_home_state()
        cur = (st.get("hkcupage") or "").strip()
        tampered = cur.lower() != want.lower()
        if tampered:
            tip = (f"检测到 IE 主页当前是：\n{cur or '（未设置）'}\n\n"
                   f"看起来被改过（疑似被流氓软件篡改）。\n\n"
                   f"要把它修复为：{want} 吗？")
            if not messagebox.askyesno("IE主页锁定设置", tip, parent=self):
                return
        opt = self.app.cfg["options"]
        errs = ie_home_set(want, bool(opt["ie_home_policy"]), bool(opt["ie_home_allusers"]))
        self._refresh()
        if errs:
            messagebox.showwarning("IE主页锁定设置",
                                   "已尽力写入，但有以下项目失败：\n\n" + "\n".join(errs), parent=self)
        else:
            messagebox.showinfo("IE主页锁定设置",
                                (f"IE 主页已修复并锁定为：{want}\n" if tampered
                                 else f"IE 主页已锁定为：{want}\n") + "重启 IE 后生效。",
                                parent=self)

    def _check_only(self):
        """只检查不写入：告诉你现在的主页和锁定值是否一致。"""
        want = self._target()
        st = ie_home_state()
        cur = (st.get("hkcupage") or "").strip()
        same = cur.lower() == want.lower()
        body = (f"锁定值：{want}\n当前值：{cur or '（未设置）'}\n\n"
                + ("一致，主页没有被改动。" if same
                   else "不一致，主页已被改成别的地址（疑似被篡改）。\n点「锁定并修复」可以改回来。"))
        messagebox.showinfo("IE主页锁定设置", body, parent=self)

    def _unlock(self):
        self._save_opt()
        ie_home_set(self._target(), False, False)
        self._refresh()
        messagebox.showinfo("IE主页锁定设置",
                            "已解除锁定：主页策略已清除，之后可以自由修改主页。", parent=self)


class BookmarkImportDialog(tk.Toplevel):
    """从本机浏览器导入书签。

    打开即后台扫描（Chrome / Edge / Brave / QQ / Firefox / 收藏夹），
    勾选要导入的浏览器，再选导到哪儿。
    """

    def __init__(self, master, on_import, cur_name: str = "当前栏目"):
        super().__init__(master)
        self.title("从浏览器导入书签")
        self.transient(master)
        self.resizable(False, False)
        self.geometry("470x440")
        self.on_import = on_import
        self._found: list[dict] = []
        self._vars: list[tk.BooleanVar] = []
        self._scan_q: "queue.Queue" = queue.Queue()

        fnt = ("Microsoft YaHei UI", 9)
        tk.Label(self, text="选择要导入的浏览器（书签会去重，不会重复添加）：",
                 font=fnt, anchor="w").pack(fill="x", padx=14, pady=(14, 4))
        self.box = tk.LabelFrame(self, text="检测到的浏览器", font=fnt)
        self.box.pack(fill="both", expand=True, padx=14, pady=(0, 6))
        self.hint = tk.Label(self.box, text="正在检测本机浏览器的书签…", fg="#7A828C",
                             font=fnt, anchor="w")
        self.hint.pack(fill="x", padx=10, pady=10)

        dest = tk.LabelFrame(self, text="导入到哪里", font=fnt)
        dest.pack(fill="x", padx=14, pady=(0, 6))
        self.mode = tk.StringVar(value="current")
        tk.Radiobutton(dest, text=f"当前栏目（{cur_name}）", value="current",
                       variable=self.mode, font=fnt).pack(anchor="w", padx=10, pady=(8, 0))
        tk.Radiobutton(dest, text="新建栏目「浏览器书签」", value="new",
                       variable=self.mode, font=fnt).pack(anchor="w", padx=10)
        tk.Radiobutton(dest, text="按书签文件夹分栏目", value="folder",
                       variable=self.mode, font=fnt).pack(anchor="w", padx=10, pady=(0, 8))

        bar = tk.Frame(self)
        bar.pack(fill="x", pady=(2, 12))
        tk.Button(bar, text="取消", width=10, command=self.destroy).pack(side="right", padx=(6, 14))
        self.ok_btn = tk.Button(bar, text="开始导入", width=10, state="disabled",
                                command=self._ok)
        self.ok_btn.pack(side="right")

        self._scan_q = queue.Queue()
        threading.Thread(target=self._scan, daemon=True).start()
        self.after(150, self._poll)
        self.grab_set()
        self.wait_window()

    def _scan(self) -> None:
        try:
            found = web_link.detect_browsers(include_empty=True)
        except Exception:
            found = []
        self._scan_q.put(found)

    def _poll(self) -> None:
        try:
            found = self._scan_q.get_nowait()
        except queue.Empty:
            self.after(200, self._poll)
            return
        # 有书签的放上面可勾选；装了但本地没有 Bookmarks 的放下面灰字说明，
        # 免得看起来像“漏检了 Chrome”。
        real = [b for b in found if b.get("count")]
        empties = [b for b in found if not b.get("count")]
        self._found = real
        for w in self.box.winfo_children():
            w.destroy()
        if not real:
            tk.Label(self.box, text="没找到可导入的书签。",
                     fg="#7A828C", font=("Microsoft YaHei UI", 9),
                     justify="left", anchor="w").pack(fill="x", padx=10, pady=(10, 4))
        for b in real:
            v = tk.BooleanVar(value=True)
            self._vars.append(v)
            tk.Checkbutton(self.box, text=f"{b['name']}  ——  {b['count']} 条书签",
                           variable=v, font=("Microsoft YaHei UI", 9),
                           anchor="w").pack(fill="x", padx=8, pady=2)
        if empties:
            names = "、".join(b["name"] for b in empties)
            tk.Label(self.box,
                     text=f"这些浏览器本地没有书签文件（书签可能在云端账号里，\n"
                          f"需要在浏览器里登录并同步到本地后才能导入）：\n{names}",
                     fg="#8A9099", font=("Microsoft YaHei UI", 8),
                     justify="left", anchor="w", wraplength=400).pack(
                         fill="x", padx=10, pady=(8, 6))
        if real:
            self.ok_btn.configure(state="normal")

    def _ok(self) -> None:
        if getattr(self, "_busy", False):
            return
        chosen = [b for b, v in zip(self._found, self._vars) if v.get()]
        if not chosen:
            messagebox.showinfo("导入书签", "先勾选至少一个浏览器。", parent=self)
            return
        # 读书签（解析几 MB 的 JSON / Firefox sqlite）放到后台线程，
        # 否则主界面会整段无响应——这就是之前"假死"的来源之一。
        self._busy = True
        self.ok_btn.configure(state="disabled", text="正在读取…")
        mode = self.mode.get()
        q: "queue.Queue" = queue.Queue()

        def work() -> None:
            items: list[dict] = []
            for b in chosen:
                try:
                    items.extend(web_link.read_bookmarks(b))
                except Exception:
                    continue
            q.put(items)

        threading.Thread(target=work, daemon=True).start()

        def poll() -> None:
            try:
                items = q.get_nowait()
            except queue.Empty:
                self.after(120, poll)
                return
            self._busy = False
            if not items:
                self.ok_btn.configure(state="normal", text="开始导入")
                messagebox.showinfo("导入书签", "选中的浏览器里没有读到书签。", parent=self)
                return
            self.destroy()
            try:
                self.on_import(items, mode)
            except Exception:
                traceback.print_exc()

        self.after(80, poll)


class ScanExeDialog(tk.Toplevel):
    """扫某个盘符里的 .exe，勾选后一次加进栏目。

    盘符默认只列本机真实存在的；默认跳过 Windows / ProgramData 这类系统目录，
    免得第一下就扫出几万个 exe 把窗口卡住（可以勾上强制扫）。
    """

    SKIP_DIRS = ("\\windows", "\\programdata", "\\$recycle.bin",
                 "\\system volume information", "\\recovery", "\\perflogs")
    LIMIT = 4000

    def __init__(self, master, on_add, cat_name: str = ""):
        super().__init__(master)
        self.on_add = on_add
        self.items: list[dict] = []
        self._queue = queue.Queue()
        self._scanning = False
        self.title("扫描盘符里的程序" + ((" → " + cat_name) if cat_name else ""))
        self.transient(master)
        fnt = ("Microsoft YaHei UI", 9)

        top = tk.Frame(self)
        top.pack(fill="x", padx=12, pady=(12, 4))
        tk.Label(top, text="扫描盘符：", font=fnt).pack(side="left")
        drives = self._drives()
        self.var_drive = tk.StringVar(value=drives[0] if drives else "C:")
        ttk.Combobox(top, textvariable=self.var_drive, values=drives,
                     width=6, state="readonly").pack(side="left")
        self.var_sub = tk.BooleanVar(value=True)
        tk.Checkbutton(top, text="包含子文件夹", variable=self.var_sub,
                       font=fnt).pack(side="left", padx=(10, 0))
        self.var_sys = tk.BooleanVar(value=False)
        tk.Checkbutton(top, text="也扫系统目录", variable=self.var_sys,
                       font=fnt).pack(side="left", padx=(10, 0))

        bar = tk.Frame(self)
        bar.pack(fill="x", padx=12, pady=(0, 4))
        self.btn_scan = tk.Button(bar, text="开始扫描", width=10, command=self._start)
        self.btn_scan.pack(side="left")
        tk.Button(bar, text="全选", width=6,
                  command=lambda: self._select_all(True)).pack(side="left", padx=(8, 0))
        tk.Button(bar, text="全不选", width=7,
                  command=lambda: self._select_all(False)).pack(side="left", padx=(4, 0))
        tk.Button(bar, text="只看常用位置", width=12,
                  command=self._filter_common).pack(side="left", padx=(8, 0))
        tk.Button(bar, text="清空", width=6, command=self._clear).pack(side="left", padx=(8, 0))

        mid = tk.Frame(self)
        mid.pack(fill="both", expand=True, padx=12)
        cols = ("name", "path", "size")
        self.tree = ttk.Treeview(mid, columns=cols, show="headings", height=14,
                                 selectmode="extended")
        for c, t, w in (("name", "名称", 150), ("path", "路径", 380), ("size", "大小", 80)):
            self.tree.heading(c, text=t)
            self.tree.column(c, width=w, anchor="e" if c == "size" else "w")
        sb = ttk.Scrollbar(mid, orient="vertical", command=self.tree.yview)
        self.tree.configure(yscrollcommand=sb.set)
        self.tree.pack(side="left", fill="both", expand=True)
        sb.pack(side="left", fill="y")

        bottom = tk.Frame(self)
        bottom.pack(fill="x", padx=12, pady=(6, 10))
        self.lbl = tk.Label(bottom, text="还没开始扫描", font=fnt, fg="#555555")
        self.lbl.pack(side="left")
        tk.Button(bottom, text="关闭", width=8, command=self.destroy).pack(side="right", padx=(6, 0))
        tk.Button(bottom, text="添加到栏目", width=12,
                  command=self._do_add).pack(side="right")

        self.geometry("720x480")
        self.after(150, self._poll)

    @staticmethod
    def _drives() -> list[str]:
        out = []
        try:
            for letter in "CDEFGHIJKLMNOPQRSTUVWXYZ":
                root = letter + ":\\"
                if os.path.exists(root):
                    out.append(letter + ":")
        except Exception as exc:
            _swallow('vstart_clone._drives', exc)
        return out or ["C:"]

    def _select_all(self, on: bool):
        kids = self.tree.get_children()
        if on:
            self.tree.selection_set(kids)
        else:
            self.tree.selection_remove(kids)

    def _clear(self):
        self.items = []
        self.tree.delete(*self.tree.get_children())
        self.lbl.configure(text="已清空")

    def _filter_common(self):
        """只留 Program Files / 桌面 / 下载 / 工具目录里的 exe。"""
        keep_words = ("program files", "\\desktop", "\\downloads", "\\tools",
                      "\\apps", "\\bin")
        n = 0
        for iid in list(self.tree.get_children()):
            vals = self.tree.item(iid, "values")
            path = str(vals[1] if len(vals) > 1 else "").lower()
            if any(w in path for w in keep_words):
                n += 1
            else:
                self.tree.delete(iid)
        self.lbl.configure(text=f"筛选后剩 {n} 个")

    def _start(self):
        if self._scanning:
            return
        root = (self.var_drive.get() or "C:").rstrip("\\") + "\\"
        self._clear()
        self._scanning = True
        self.btn_scan.configure(state="disabled", text="扫描中…")
        self.lbl.configure(text="正在扫描 " + root)
        sub = bool(self.var_sub.get())
        skip_sys = not bool(self.var_sys.get())

        def work():
            found = 0
            try:
                if sub:
                    for dirpath, dirnames, filenames in os.walk(root):
                        low = dirpath.lower()
                        if skip_sys and any(s in low for s in self.SKIP_DIRS):
                            dirnames[:] = []
                            continue
                        for fn in filenames:
                            if not fn.lower().endswith(".exe"):
                                continue
                            p = os.path.join(dirpath, fn)
                            try:
                                size = os.path.getsize(p)
                            except OSError:
                                size = 0
                            self._queue.put((p, size))
                            found += 1
                            if found >= self.LIMIT:
                                self._queue.put(("__done__", found))
                                return
                else:
                    for fn in os.listdir(root):
                        if not fn.lower().endswith(".exe"):
                            continue
                        p = os.path.join(root, fn)
                        try:
                            size = os.path.getsize(p)
                        except OSError:
                            size = 0
                        self._queue.put((p, size))
                        found += 1
            except Exception as exc:  # noqa: BLE001
                self._queue.put(("__err__", str(exc)))
            self._queue.put(("__done__", found))

        threading.Thread(target=work, daemon=True).start()

    def _poll(self):
        batch = []
        done = None
        err = None
        try:
            while True:
                p, size = self._queue.get_nowait()
                if p == "__done__":
                    done = size
                    break
                if p == "__err__":
                    err = size
                    continue
                batch.append((p, size))
        except queue.Empty:
            pass
        for p, size in batch:
            self.items.append({"path": p, "size": size})
            try:
                self.tree.insert("", "end", values=(
                    os.path.basename(p), p,
                    ("%.1f MB" % (size / 1048576.0)) if size else ""))
            except Exception as exc:
                _swallow('vstart_clone._poll', exc)
        if batch:
            self.lbl.configure(text=f"已找到 {len(self.items)} 个 exe，扫描中…")
        if done is not None:
            self._scanning = False
            self.btn_scan.configure(state="normal", text="重新扫描")
            self.lbl.configure(text=(f"扫描出错：{err[:60]}" if err
                                     else f"扫描完成，共 {len(self.items)} 个 exe"))
        try:
            if self.winfo_exists():
                self.after(150 if self._scanning else 500, self._poll)
        except Exception:
            pass

    def _do_add(self):
        sel = self.tree.selection()
        if not sel:
            messagebox.showinfo("扫描盘符",
                                "先在列表里选中要添加的程序（Ctrl / Shift 可多选）。",
                                parent=self)
            return
        paths = []
        for iid in sel:
            vals = self.tree.item(iid, "values")
            if len(vals) >= 2:
                paths.append(str(vals[1]))
        self.destroy()
        try:
            self.on_add(paths)
        except Exception:
            traceback.print_exc()


class TextDialog(tk.Toplevel):
    def __init__(self, master, title, label, initial=""):
        super().__init__(master)
        self.title(title)
        self.result = None
        self.transient(master)
        self.geometry("300x110")
        self.resizable(False, False)
        tk.Label(self, text=label).pack(anchor="w", padx=12, pady=(12, 0))
        self.e = tk.Entry(self, width=36)
        self.e.insert(0, initial)
        self.e.pack(padx=12, pady=6)
        self.e.focus_set()
        tk.Button(self, text="确定", width=10, command=self._ok).pack(side="left", padx=(60, 5), pady=6)
        tk.Button(self, text="取消", width=10, command=self.destroy).pack(side="left", pady=6)
        self.bind("<Return>", lambda _: self._ok())
        self.grab_set()
        self.wait_window()

    def _ok(self):
        if self.e.get().strip():
            self.result = self.e.get().strip()
        self.destroy()


class EngineDialog(tk.Toplevel):
    """添加/编辑搜索引擎：名称 + 网址模板。

    - 可以「从常用站点选」，一键填好，省得手拼 URL
    - 网址里有没有 %s 都行：有就自动带词，没有就打开首页 + 把词复制到剪贴板
    - 「试试能不能带词」直接用占位关键词打开一次，眼见为实
    """

    def __init__(self, master, name="", url="", title="添加搜索引擎"):
        super().__init__(master)
        self.title(title)
        self.result = None
        self.transient(master)
        self.resizable(False, False)
        self.geometry("580x268")
        self.minsize(500, 240)

        tk.Label(self, text="从常用站点选（自动填好名称和网址）：",
                 anchor="w").pack(fill="x", padx=12, pady=(12, 0))
        top = tk.Frame(self)
        top.pack(fill="x", padx=12, pady=(4, 0))
        self.preset = ttk.Combobox(top, width=20, state="readonly",
                                   values=[n for n, _u in IE_PRESETS])
        self.preset.pack(side="left")
        self.preset.bind("<<ComboboxSelected>>", lambda _e: self._on_preset())
        tk.Button(top, text="填入", width=6, command=self._on_preset).pack(side="left", padx=6)
        tk.Button(top, text="试试能不能带词", command=self._test_url).pack(side="left", padx=4)

        frm = tk.Frame(self)
        frm.pack(fill="x", padx=12, pady=(10, 0))
        tk.Label(frm, text="名称：", width=6, anchor="e").grid(row=0, column=0, sticky="e")
        self.e_name = tk.Entry(frm, width=48)
        self.e_name.grid(row=0, column=1, sticky="we", pady=2)
        tk.Label(frm, text="网址：", width=6, anchor="e").grid(row=1, column=0, sticky="e")
        self.e_url = tk.Entry(frm, width=48)
        self.e_url.grid(row=1, column=1, sticky="we", pady=2)
        frm.columnconfigure(1, weight=1)

        self.hint = tk.Label(self, text="", anchor="w", justify="left",
                             fg="#7A828C", wraplength=540)
        self.hint.pack(fill="x", padx=12, pady=(8, 0))

        bar = tk.Frame(self)
        bar.pack(fill="x", pady=(10, 12))
        tk.Button(bar, text="确定", width=10, command=self._ok).pack(side="right", padx=(4, 12))
        tk.Button(bar, text="取消", width=10, command=self.destroy).pack(side="right")

        self.e_name.insert(0, name)
        self.e_url.insert(0, url or "https://www.baidu.com/s?wd=%s")
        self.e_url.bind("<KeyRelease>", lambda _e: self._update_hint())
        self.e_name.focus_set()
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self._update_hint()
        self.grab_set()
        self.wait_window()

    def _on_preset(self):
        n = self.preset.get()
        for pn, pu in IE_PRESETS:
            if pn == n:
                self.e_name.delete(0, "end")
                self.e_name.insert(0, pn)
                self.e_url.delete(0, "end")
                self.e_url.insert(0, pu)
                self._update_hint()
                break

    def _full_url(self) -> str:
        u = self.e_url.get().strip()
        if u and not u.startswith(("http://", "https://")):
            u = "https://" + u
        return u

    def _update_hint(self):
        u = self._full_url()
        if "%s" in u:
            self.hint.config(fg="#2E7D32",
                             text="✓ 能自动带词：搜索时把关键词替换进 %s 直接打开结果页。")
        elif u:
            self.hint.config(
                fg="#B26A00",
                text="! 网址里没有 %s：这类站（如豆包/DeepSeek）网页版不认链接参数，"
                     "搜索时会先把关键词复制到剪贴板，打开页面后按 Ctrl+V 粘贴。")
        else:
            self.hint.config(fg="#7A828C", text="")

    def _test_url(self):
        u = self._full_url()
        if not u:
            return
        import urllib.parse as _up
        url = u.replace("%s", _up.quote("测试")) if "%s" in u else u
        try:
            os.startfile(url)                    # noqa: S606  Windows 打开默认浏览器
        except Exception as exc:                 # noqa: BLE001
            messagebox.showerror("测试", f"打不开：{exc}", parent=self)

    def _ok(self):
        name = self.e_name.get().strip()
        url = self._full_url()
        if not name:
            messagebox.showwarning("搜索引擎", "请填名称", parent=self)
            return
        if not url:
            messagebox.showwarning("搜索引擎", "请填网址", parent=self)
            return
        self.result = (name, url)
        self.destroy()


class EngineManagerDialog(tk.Toplevel):
    """搜索引擎管理：左边管类别，右边管这个类别下的引擎。

    类别 = 搜索菜单里的分组；顺序就是菜单里的顺序。
    引擎在一处删除即全局删除；改名会同步到所有类别。
    """

    def __init__(self, master, engines, groups):
        super().__init__(master)
        self.title("搜索引擎管理")
        self._owner = master
        try:
            self._owner_top = bool(master.attributes("-topmost"))
        except Exception:
            self._owner_top = False
        if self._owner_top:
            try:
                master.attributes("-topmost", False)
            except Exception as exc:
                _swallow('vstart_clone.__init__', exc)
        self.transient(master)
        self.changed = False
        self.engines = [[str(e[0]), str(e[1])] for e in engines if len(e) >= 2]
        self.groups = [[str(g), [str(n) for n in mem]] for g, mem in groups]
        if not self.groups:
            self.groups = [["其他", []]]
        self.cur = 0
        self._drag_active = False       # 正在把引擎往左边类别拖
        self._drag_over = None          # 悬停在哪个类别上
        self._drag_xy = (0, 0)
        self.geometry("820x540")
        self.minsize(700, 470)
        self._build()
        self.grab_set()
        self.wait_window()

    def destroy(self):
        try:
            if getattr(self, "_owner_top", False):
                self._owner.attributes("-topmost", True)
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        try:
            super().destroy()
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)

    # ---------- 界面 ----------
    def _build(self):
        tk.Label(self, text="左边是类别，右边是该类别下的引擎。类别顺序和引擎顺序，"
                            "就是点搜索框左边小三角时看到的顺序。\n"
                            "想换类别？按住引擎直接拖到左边对应的类别上松手；"
                            "也可以右键引擎，或用下面的「移到别的类别…」。",
                 anchor="w", justify="left").pack(fill="x", padx=12, pady=(12, 6))

        body = tk.Frame(self)
        body.pack(fill="both", expand=True, padx=12)

        left = tk.LabelFrame(body, text="类别")
        left.pack(side="left", fill="y", padx=(0, 8))
        lf = tk.Frame(left)
        lf.pack(fill="both", expand=True, padx=4, pady=4)
        self.lb = tk.Listbox(lf, width=22, exportselection=False, activestyle="none")
        sb = tk.Scrollbar(lf, command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.lb.bind("<<ListboxSelect>>", lambda _e: self._on_group_select())

        b1 = tk.Frame(left)
        b1.pack(fill="x", padx=4)
        tk.Button(b1, text="新建", width=6, command=self._new_group).pack(side="left", padx=2)
        tk.Button(b1, text="重命名", width=7, command=self._rename_group).pack(side="left", padx=2)
        tk.Button(b1, text="删除", width=6, command=self._del_group).pack(side="left", padx=2)
        b2 = tk.Frame(left)
        b2.pack(fill="x", padx=4, pady=(4, 6))
        tk.Button(b2, text="↑ 上移", width=8,
                  command=lambda: self._move_group(-1)).pack(side="left", padx=2)
        tk.Button(b2, text="↓ 下移", width=8,
                  command=lambda: self._move_group(1)).pack(side="left", padx=2)

        right = tk.LabelFrame(body, text="该类别下的引擎（双击编辑，可多选）")
        right.pack(side="left", fill="both", expand=True)
        rf = tk.Frame(right)
        rf.pack(fill="both", expand=True, padx=4, pady=4)
        self.tv = ttk.Treeview(rf, columns=("name", "url"), show="headings",
                               selectmode="extended", height=14)
        self.tv.heading("name", text="名称")
        self.tv.heading("url", text="网址模板")
        self.tv.column("name", width=120, anchor="w", stretch=False)
        self.tv.column("url", width=430, anchor="w")
        sb2 = tk.Scrollbar(rf, command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb2.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb2.pack(side="right", fill="y")
        self.tv.bind("<Double-1>", lambda _e: self._edit_engine())
        # 拖动：按住引擎拖到左边类别上松手，就换类别
        self.tv.bind("<ButtonPress-1>", self._drag_press)
        self.tv.bind("<B1-Motion>", self._drag_motion)
        self.tv.bind("<ButtonRelease-1>", self._drag_release)
        self.lb.bind("<B1-Motion>", self._drop_motion)
        self.lb.bind("<ButtonRelease-1>", self._drop_release)
        # 右键：编辑 / 删除 / 移到某个类别
        self.tv.bind("<Button-3>", self._engine_menu)

        rb = tk.Frame(right)
        rb.pack(fill="x", padx=4, pady=(0, 6))
        tk.Button(rb, text="添加引擎", command=self._add_engine).pack(side="left", padx=2)
        tk.Button(rb, text="编辑", width=6, command=self._edit_engine).pack(side="left", padx=2)
        tk.Button(rb, text="删除", width=6, command=self._del_engine).pack(side="left", padx=2)
        tk.Button(rb, text="↑", width=3,
                  command=lambda: self._move_engine(-1)).pack(side="left", padx=(12, 2))
        tk.Button(rb, text="↓", width=3,
                  command=lambda: self._move_engine(1)).pack(side="left", padx=2)
        tk.Button(rb, text="移到别的类别…",
                  command=self._move_to_group).pack(side="left", padx=(12, 2))

        self._flash_lbl = tk.Label(self, text="", anchor="w", fg="#2E7D32")
        self._flash_lbl.pack(side="bottom", fill="x", padx=12)

        bar = tk.Frame(self, height=44)
        bar.pack(side="bottom", fill="x", pady=(4, 2))
        bar.pack_propagate(False)      # 固定高度，窗口再小按钮也不会被压扁
        tk.Button(bar, text="确定", width=10, command=self._ok).pack(side="right", padx=(4, 12))
        tk.Button(bar, text="取消", width=10, command=self.destroy).pack(side="right")

        self._refresh_groups()

    # ---------- 数据 ----------
    def _cur_group(self):
        if 0 <= self.cur < len(self.groups):
            return self.groups[self.cur]
        return None

    def _engine_url(self, name: str) -> str:
        for e in self.engines:
            if e[0] == name:
                return e[1]
        return ""

    def _refresh_groups(self):
        self.lb.delete(0, "end")
        for g, mem in self.groups:
            self.lb.insert("end", f"{g}   ({len(mem)})")
        if self.groups:
            self.cur = max(0, min(self.cur, len(self.groups) - 1))
            self.lb.selection_clear(0, "end")
            self.lb.selection_set(self.cur)
            self.lb.see(self.cur)
        self._refresh_engines()

    def _refresh_engines(self):
        self.tv.delete(*self.tv.get_children())
        g = self._cur_group()
        if not g:
            return
        for n in g[1]:
            try:
                self.tv.insert("", "end", iid=n, values=(n, self._engine_url(n)))
            except Exception as exc:
                _swallow('vstart_clone._refresh_engines', exc)

    def _on_group_select(self, _e=None):
        # 拖动过程中把引擎悬到左边类别上时，会临时改 Listbox 选中，
        # 这时候绝不能刷新右栏，否则拖的东西就没了
        if getattr(self, "_drag_active", False):
            return
        sel = self.lb.curselection()
        if sel:
            self.cur = sel[0]
            self._refresh_engines()

    def _selected_engines(self) -> list[str]:
        return list(self.tv.selection())

    # ---------- 类别操作 ----------
    def _new_group(self):
        n = simpledialog.askstring("新建类别", "类别名称：", parent=self)
        if not n or not n.strip():
            return
        n = n.strip()
        if any(g == n for g, _m in self.groups):
            messagebox.showinfo("新建类别", f"已经有「{n}」了", parent=self)
            return
        self.groups.append([n, []])
        self.cur = len(self.groups) - 1
        self._refresh_groups()

    def _rename_group(self):
        g = self._cur_group()
        if not g:
            return
        n = simpledialog.askstring("重命名类别", "类别名称：",
                                   initialvalue=g[0], parent=self)
        if not n or not n.strip():
            return
        n = n.strip()
        if any(x[0] == n for x in self.groups if x is not g):
            messagebox.showinfo("重命名类别", f"已经有「{n}」了", parent=self)
            return
        g[0] = n
        self._refresh_groups()

    def _del_group(self):
        g = self._cur_group()
        if not g:
            return
        if len(self.groups) <= 1:
            messagebox.showinfo("删除类别", "至少要留一个类别。", parent=self)
            return
        if not messagebox.askyesno(
                "删除类别",
                f"删除类别「{g[0]}」？\n里面的 {len(g[1])} 个引擎会移到「其他」，不会被删掉。",
                parent=self):
            return
        moved = list(g[1])
        self.groups.pop(self.cur)
        if moved:
            for item in self.groups:
                if item[0] == "其他":
                    item[1].extend(moved)
                    break
            else:
                self.groups.append(["其他", moved])
        self.cur = max(0, self.cur - 1)
        self._refresh_groups()

    def _move_group(self, d: int):
        i, j = self.cur, self.cur + d
        if 0 <= j < len(self.groups):
            self.groups[i], self.groups[j] = self.groups[j], self.groups[i]
            self.cur = j
            self._refresh_groups()

    # ---------- 引擎操作 ----------
    def _add_engine(self):
        g = self._cur_group()
        if not g:
            return
        d = EngineDialog(self, title="添加搜索引擎")
        if not d.result:
            return
        name, url = d.result
        for e in self.engines:
            if e[0] == name:
                e[1] = url
                break
        else:
            self.engines.append([name, url])
        # 一个引擎只归一个类别
        for item in self.groups:
            if item is not g:
                item[1] = [n for n in item[1] if n != name]
        if name not in g[1]:
            g[1].append(name)
        self._refresh_groups()
        try:
            self.tv.selection_set(name)
            self.tv.see(name)
        except Exception as exc:
            _swallow('vstart_clone._add_engine', exc)

    def _edit_engine(self):
        sel = self._selected_engines()
        if len(sel) != 1:
            if len(sel) > 1:
                messagebox.showinfo("编辑", "一次只能编辑一个，多选时请先只选一个。",
                                    parent=self)
            return
        old = sel[0]
        d = EngineDialog(self, name=old, url=self._engine_url(old),
                         title="编辑搜索引擎")
        if not d.result:
            return
        name, url = d.result
        for e in self.engines:
            if e[0] == old:
                e[0], e[1] = name, url
                break
        if name != old:
            for item in self.groups:
                item[1] = [name if n == old else n for n in item[1]]
        self._refresh_groups()
        try:
            self.tv.selection_set(name)
            self.tv.see(name)
        except Exception as exc:
            _swallow('vstart_clone._edit_engine', exc)

    def _del_engine(self):
        sel = self._selected_engines()
        if not sel:
            messagebox.showinfo("删除", "先在右边选中要删的引擎（可按住 Ctrl/Shift 多选）。",
                                parent=self)
            return
        tip = f"删除选中的 {len(sel)} 个引擎？" if len(sel) > 1 else f"删除引擎「{sel[0]}」？"
        if not messagebox.askyesno("删除引擎", tip + "\n（网址模板会一起删掉）", parent=self):
            return
        s = set(sel)
        self.engines = [e for e in self.engines if e[0] not in s]
        for item in self.groups:
            item[1] = [n for n in item[1] if n not in s]
        self._refresh_groups()

    def _move_engine(self, d: int):
        g = self._cur_group()
        sel = self._selected_engines()
        if not g or len(sel) != 1:
            return
        n = sel[0]
        if n not in g[1]:
            return
        i = g[1].index(n)
        j = i + d
        if 0 <= j < len(g[1]):
            g[1][i], g[1][j] = g[1][j], g[1][i]
            self._refresh_engines()
            try:
                self.tv.selection_set(n)
                self.tv.see(n)
            except Exception as exc:
                _swallow('vstart_clone._move_engine', exc)

    # ---------- 换类别：拖 / 右键 / 按钮，三种都不用打字 ----------
    def _move_sel_to_index(self, idx: int, names: list[str]) -> None:
        """把 ``names`` 这些引擎搬进第 idx 个类别。"""
        if not (0 <= idx < len(self.groups)) or not names:
            return
        tgt = self.groups[idx]
        s = set(names)
        for item in self.groups:
            if item is not tgt:
                item[1] = [n for n in item[1] if n not in s]
        for n in names:
            if n not in tgt[1]:
                tgt[1].append(n)
        self.cur = idx
        self._refresh_groups()

    def _target_indexes(self) -> list[tuple[int, str]]:
        cur = self._cur_group()
        return [(i, g) for i, (g, _m) in enumerate(self.groups) if not cur or g != cur[0]]

    # —— 拖动 ——
    def _drag_press(self, e):
        self._drag_xy = (e.x_root, e.y_root)
        self._drag_active = False
        self._drag_over = None
        row = self.tv.identify_row(e.y)
        # 点在空白处又拖出去，就当没按
        if not row:
            self._drag_active = False

    def _drag_motion(self, e):
        if not self.tv.selection():
            return
        if not self._drag_active:
            if abs(e.y_root - self._drag_xy[1]) < 5 and abs(e.x_root - self._drag_xy[0]) < 5:
                return
            self._drag_active = True
            try:
                self.tv.config(cursor="hand2")
            except Exception as exc:
                _swallow('vstart_clone._drag_motion', exc)
        self._hover_group(e.x_root, e.y_root)

    def _drag_release(self, e):
        if not self._drag_active:
            self._drag_over = None
            return
        self._finish_drop()

    # 指针到了 Listbox 上，motion/release 会送到 Listbox，需要单独接
    def _drop_motion(self, e):
        self._hover_group(e.x_root, e.y_root)

    def _drop_release(self, e):
        if self._drag_active:
            self._finish_drop()

    def _hover_group(self, x_root: int, y_root: int) -> None:
        idx = None
        try:
            w = self.winfo_containing(x_root, y_root)
        except Exception:
            w = None
        if w is self.lb:
            idx = self.lb.nearest(y_root - self.lb.winfo_rooty())
        if idx == self._drag_over:
            return
        self._drag_over = idx
        if idx is None:
            return
        self.lb.selection_clear(0, "end")
        self.lb.selection_set(idx)
        self.lb.see(idx)

    def _finish_drop(self) -> None:
        idx = self._drag_over
        names = self._selected_engines()
        self._drag_active = False
        self._drag_over = None
        try:
            self.tv.config(cursor="")
        except Exception as exc:
            _swallow('vstart_clone._finish_drop', exc)
        if idx is None or not names:
            self._restore_group_selection()
            return
        cur = self._cur_group()
        if cur is not None and idx == self.cur:
            self._restore_group_selection()
            return
        gname = self.groups[idx][0] if 0 <= idx < len(self.groups) else ""
        self._move_sel_to_index(idx, names)
        try:
            self.tv.selection_set(names[0])
            self.tv.see(names[0])
        except Exception as exc:
            _swallow('vstart_clone._finish_drop', exc)
        self._flash(f"已移到「{gname}」")

    def _restore_group_selection(self) -> None:
        if not self.groups:
            return
        self.lb.selection_clear(0, "end")
        self.lb.selection_set(self.cur)
        self.lb.see(self.cur)

    def _flash(self, text: str) -> None:
        """底部闪一句操作结果，1.8 秒后消失。"""
        lbl = getattr(self, "_flash_lbl", None)
        if lbl is None:
            return
        try:
            lbl.config(text=text)
            self.after(1800, lambda: lbl.config(text=""))
        except Exception as exc:
            _swallow('vstart_clone._flash', exc)

    # —— 右键菜单 ——
    def _engine_menu(self, e):
        row = self.tv.identify_row(e.y)
        if row and row not in self.tv.selection():
            self.tv.selection_set(row)
        names = self._selected_engines()
        if not names:
            return
        m = tk.Menu(self, tearoff=0)
        m.add_command(label=f"编辑「{names[0]}」" if len(names) == 1 else f"编辑（{len(names)} 个）",
                      command=self._edit_engine, state="normal" if len(names) == 1 else "disabled")
        m.add_command(label="删除", command=self._del_engine)
        tgt = self._target_indexes()
        m.add_separator()
        if tgt:
            sub = tk.Menu(m, tearoff=0)
            for i, gname in tgt:
                sub.add_command(label=gname,
                                command=lambda i=i, ns=list(names): self._move_sel_to_index(i, ns))
            m.add_cascade(label="移到别的类别", menu=sub)
        else:
            m.add_command(label="移到别的类别（还没有别的类别）", state="disabled")
        try:
            m.tk_popup(e.x_root, e.y_root)
        finally:
            m.grab_release()

    def _move_to_group(self):
        """工具栏按钮：弹出类别列表直接点，不用打字。"""
        names = self._selected_engines()
        if not names:
            messagebox.showinfo("移动", "先在右边选中要移动的引擎（可按住 Ctrl/Shift 多选）。",
                                parent=self)
            return
        tgt = self._target_indexes()
        if not tgt:
            messagebox.showinfo("移动", "只有一个类别，先新建一个类别。", parent=self)
            return
        m = tk.Menu(self, tearoff=0)
        for i, gname in tgt:
            m.add_command(label=f"移到「{gname}」",
                          command=lambda i=i, ns=list(names): self._move_sel_to_index(i, ns))
        try:
            m.tk_popup(self.winfo_pointerx(), self.winfo_pointery())
        finally:
            m.grab_release()

    # ---------- 收尾 ----------
    def _ok(self):
        alive = {e[0] for e in self.engines}
        for item in self.groups:
            item[1] = [n for n in item[1] if n in alive]
        if not self.groups:
            self.groups = [["其他", []]]
        self.changed = True
        self.destroy()


class AppDialog(tk.Toplevel):
    def __init__(self, master, data, title="应用"):
        super().__init__(master)
        self.title(title)
        self.result = None
        self.transient(master)
        self.geometry("420x282")
        self.resizable(False, False)
        tk.Label(self, text="名称：").pack(anchor="w", padx=12, pady=(10, 0))
        self.name = tk.Entry(self, width=48)
        self.name.insert(0, data.get("name", ""))
        self.name.pack(padx=12)
        tk.Label(self, text="目标（exe / 网址 / 文件夹，可留空用内置命令）：").pack(
            anchor="w", padx=12, pady=(8, 0))
        row = tk.Frame(self)
        row.pack(fill="x", padx=12)
        self.path = tk.Entry(row, width=40)
        self.path.insert(0, data.get("path", ""))
        self.path.pack(side="left", in_=row)
        tk.Button(row, text="浏览…", command=self._browse).pack(side="left", padx=4)
        tk.Label(self, text="参数 / 工作目录：").pack(anchor="w", padx=12, pady=(8, 0))
        row2 = tk.Frame(self)
        row2.pack(fill="x", padx=12)
        self.param = tk.Entry(row2, width=22)
        self.param.insert(0, data.get("param", ""))
        self.param.pack(side="left")
        self.workdir = tk.Entry(row2, width=24)
        self.workdir.insert(0, data.get("workdir", ""))
        self.workdir.pack(side="left", padx=4)
        tk.Label(self, text="图标文件（可选）：").pack(anchor="w", padx=12, pady=(8, 0))
        row3 = tk.Frame(self)
        row3.pack(fill="x", padx=12)
        self.icon = tk.Entry(row3, width=40)
        self.icon.insert(0, data.get("icon", ""))
        self.icon.pack(side="left")
        tk.Button(row3, text="浏览…", command=self._browse_icon).pack(side="left", padx=4)
        tk.Button(row3, text="图标库…", command=self._pick_lib_icon).pack(side="left")
        box = tk.Frame(self)
        box.pack(pady=12)
        tk.Button(box, text="确定", width=10, command=self._ok).pack(side="left", padx=6)
        tk.Button(box, text="取消", width=10, command=self.destroy).pack(side="left", padx=6)
        self.grab_set()
        self.wait_window()

    def _browse(self):
        p = filedialog.askopenfilename(filetypes=[("可执行/所有文件", "*.*")])
        if p:
            self.path.delete(0, "end")
            self.path.insert(0, p)
            if not self.name.get().strip():
                self.name.insert(0, Path(p).stem)

    def _browse_icon(self):
        p = filedialog.askopenfilename(title="选择图标文件",
                                       filetypes=[("图标", "*.ico *.png *.bmp"),
                                                  ("所有文件", "*.*")])
        if p:
            self.icon.delete(0, "end")
            self.icon.insert(0, p)

    def _pick_lib_icon(self):
        try:
            lib = vicon.get_library(APP_DIR)
        except Exception:
            lib = None
        dlg = IconPickerDialog(self, lib, self.icon.get().strip())
        dlg.grab_set()
        self.wait_window(dlg)
        if dlg.result:
            self.icon.delete(0, "end")
            self.icon.insert(0, dlg.result)

    def _ok(self):
        if not self.name.get().strip():
            return
        self.result = {"name": self.name.get().strip(), "path": self.path.get().strip(),
                       "param": self.param.get().strip(), "workdir": self.workdir.get().strip(),
                       "icon": self.icon.get().strip()}
        self.destroy()


class LinkDialog(tk.Toplevel):
    """添加超链接：名称 + 地址，和原版一样一次填完。"""

    def __init__(self, master):
        super().__init__(master)
        self.title("添加超级链接")
        self.result = None
        self.transient(master)
        self.resizable(False, False)
        self.geometry("350x150")
        tk.Label(self, text="名称：").pack(anchor="w", padx=12, pady=(12, 0))
        self.name = tk.Entry(self, width=44)
        self.name.pack(padx=12)
        tk.Label(self, text="地址：").pack(anchor="w", padx=12, pady=(8, 0))
        self.url = tk.Entry(self, width=44)
        self.url.insert(0, "https://")
        self.url.pack(padx=12)
        box = tk.Frame(self)
        box.pack(pady=12)
        tk.Button(box, text="确定", width=10, command=self._ok).pack(side="left", padx=6)
        tk.Button(box, text="取消", width=10, command=self.destroy).pack(side="left", padx=6)
        self.name.focus_set()
        self.bind("<Return>", lambda _e: self._ok())
        self.bind("<Escape>", lambda _e: self.destroy())
        self.grab_set()
        self.wait_window()

    def _ok(self):
        url = self.url.get().strip()
        if not url or url == "https://":
            return
        name = self.name.get().strip()
        if not name:
            name = url.split("//")[-1].split("/")[0] or url
        self.result = {"name": name, "path": url, "icon": "#url",
                       "param": "", "workdir": ""}
        self.destroy()


class OptionDialog(tk.Toplevel):
    def __init__(self, master, title, options: list[tuple[str, str]], state: dict):
        super().__init__(master)
        self.title(title)
        self.result = None
        self.transient(master)
        self.geometry("320x" + str(80 + len(options) * 26))
        self.resizable(False, False)
        self.vars = {}
        for key, label in options:
            v = tk.BooleanVar(value=bool(state.get(key, False)))
            self.vars[key] = v
            tk.Checkbutton(self, text=label, variable=v, anchor="w").pack(fill="x", padx=16, pady=2)
        tk.Button(self, text="确定", width=10, command=self._ok).pack(pady=10)
        self.grab_set()
        self.wait_window()

    def _ok(self):
        self.result = {k: v.get() for k, v in self.vars.items()}
        self.destroy()


class ChoiceDialog(tk.Toplevel):
    def __init__(self, master, title, label, choices: list[str]):
        super().__init__(master)
        self.title(title)
        self.result = None
        self.transient(master)
        self.geometry("320x" + str(110 + min(len(choices), 12) * 22))
        self.resizable(False, False)
        tk.Label(self, text=label).pack(anchor="w", padx=12, pady=(10, 4))
        frame = tk.Frame(self)
        frame.pack(fill="both", expand=True, padx=12)
        self.lb = tk.Listbox(frame, height=min(len(choices), 12))
        sb = tk.Scrollbar(frame, command=self.lb.yview)
        self.lb.config(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        for c in choices:
            self.lb.insert("end", c)
        if choices:
            self.lb.selection_set(0)
        self.lb.bind("<Double-Button-1>", lambda e: self._ok())
        tk.Button(self, text="确定", width=10, command=self._ok).pack(pady=8)
        self.grab_set()
        self.wait_window()

    def _ok(self):
        sel = self.lb.curselection()
        if sel:
            self.result = self.lb.get(sel[0])
        self.destroy()


class IconListbox(ttk.Treeview):
    """Listbox 风格接口的 Treeview：支持 image_create 在行首显示图标。"""

    def __init__(self, master, font=None, **kw):
        super().__init__(master, columns=("text",), show="tree headings", selectmode="browse", **kw)
        self.heading("#0", text="")
        self.column("#0", width=28, stretch=False)
        self.heading("text", text="")
        self.column("text", width=400, stretch=True)
        self._row_images: dict[str, ImageTk.PhotoImage | None] = {}
        self._counter = 0
        self._font = font

    def insert(self, pos, text):
        iid = f"r{self._counter}"
        self._counter += 1
        if pos == "end":
            pos = "end"
        self._row_images[iid] = None
        super().insert("", pos, iid, text="", values=(text,))
        return iid

    def image_create(self, index, image):
        iid = self.get_children()[index]
        self._row_images[iid] = image
        self.item(iid, image=image)

    def delete(self, first, last=None):
        iids = self.get_children()
        if first == "end":
            first = max(0, len(iids) - 1)
        if last is None:
            last = first
        if last == "end":
            last = max(0, len(iids) - 1)
        for iid in iids[first:last + 1]:
            self._row_images.pop(iid, None)
            super().delete(iid)

    def size(self):
        return len(self.get_children())

    def get(self, index):
        iid = self.get_children()[index]
        return self.set(iid, "text")

    def curselection(self):
        sel = self.selection()
        if not sel:
            return ()
        iid = sel[0]
        return (self.get_children().index(iid),)

    def selection_clear(self, first, last):
        self.selection_remove(*self.selection())

    def selection_set(self, index):
        iids = self.get_children()
        if 0 <= index < len(iids):
            super().selection_set(iids[index])

    def nearest(self, y):
        row = self.identify_row(y)
        if row:
            try:
                return self.get_children().index(row)
            except ValueError:
                return 0
        return max(0, self.size() - 1)

    def yview(self, *args):
        return super().yview(*args)


class CategoryDialog(tk.Toplevel):
    """原版“类别管理”：顶部 新建/删除/改名/加密/上移/下移，列表带图标，底部图标管理。"""

    def __init__(self, master, cats: list[dict], on_change):
        super().__init__(master)
        self.title("类别管理")
        self.transient(master)
        self.resizable(False, False)
        self.cats = cats
        self.on_change = on_change
        self._icons: list[ImageTk.PhotoImage | None] = []
        self.geometry("470x460")
        self._build()
        self.grab_set()
        self.wait_window()

    def _cat_icon(self, cat: dict, size: int = 16):
        icon = (cat.get("icon") or "").strip()
        for cand in (icon,):
            if cand and Path(cand).exists():
                return self._mk_icon(Path(cand), size)
        # 按类别名匹配原版小图标
        name = cat.get("name", "")
        mapping = {"程序": "Small_Laptop.png", "文件夹": "Small_Orange.png",
                   "网址": "Small_Home.png", "网络": "Small_Favorites.png"}
        for k, v in mapping.items():
            if k in name:
                p = ICONS / v
                if p.exists():
                    return self._mk_icon(p, size)
        p = ICONS / "Small_ShortCut.png"
        return self._mk_icon(p, size) if p.exists() else None

    def _mk_icon(self, path: Path, size: int = 16):
        im = Image.open(path).convert("RGBA").resize((size, size), Image.Resampling.LANCZOS)
        ph = ImageTk.PhotoImage(im)
        self._icons.append(ph)
        return ph

    def _build(self):
        bar = tk.Frame(self, bd=1, relief="groove")
        bar.pack(fill="x", padx=4, pady=(4, 2))
        specs = [("新建", "new"), ("删除", "del"), ("改名", "rename"),
                 ("加密", "encrypt"), ("显示/隐藏", "hide"), ("上移", "up"), ("下移", "down")]
        for txt, key in specs:
            # 不写死宽度，按文字自适应，避免“下移”被窗口边缘裁掉
            tk.Button(bar, text=txt, command=lambda k=key: self._act(k)).pack(
                side="left", padx=2, pady=2)

        body = tk.Frame(self, bd=1, relief="sunken")
        body.pack(fill="both", expand=True, padx=4, pady=2)
        self.lb = IconListbox(body)
        sb = tk.Scrollbar(body, command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self._refresh_list()

        bottom = tk.Frame(self)
        bottom.pack(fill="x", padx=6, pady=6)
        tk.Label(bottom, text="修改图标：").pack(side="left")
        # 原版这里是一个显示当前图标的小图按钮，不是“图”字
        self.icon_btn = tk.Button(bottom, command=self._change_icon,
                                  relief="raised", bd=1, padx=3, pady=1)
        self.icon_btn.pack(side="left", padx=2)
        self._icon_btn_img = None
        tk.Button(bottom, text="增加图标", command=self._add_icon).pack(side="left", padx=6)
        tk.Button(bottom, text="管理图标", command=self._manage_icons).pack(side="left", padx=6)
        tk.Button(bottom, text="关闭", width=10, command=self.destroy).pack(side="right")
        self.lb.bind("<<TreeviewSelect>>", lambda _e: self._sync_icon_btn(), add="+")
        self._sync_icon_btn()

    def _sync_icon_btn(self):
        """让底部图标按钮显示当前选中类别的图标。"""
        i = self._sel()
        ph = None
        if i is not None and 0 <= i < len(self.cats):
            ph = self._cat_icon(self.cats[i], 16)
        if ph is None:
            p = ICONS / "Small_ShortCut.png"
            if p.exists():
                ph = self._mk_icon(p, 16)
        self._icon_btn_img = ph
        try:
            if ph is not None:
                self.icon_btn.configure(image=ph, text="", width=0)
            else:
                self.icon_btn.configure(image="", text="图标", width=4)
        except Exception as exc:
            _swallow('vstart_clone._sync_icon_btn', exc)

    def _refresh_list(self):
        self.lb.delete(0, "end")
        self._icons.clear()
        for cat in self.cats:
            mark = "（隐藏）" if cat.get("hide_cat") else ""
            self.lb.insert("end", "  " + cat.get("name", "") + mark)
            ph = self._cat_icon(cat)
            if ph:
                idx = self.lb.size() - 1
                self.lb.image_create(idx, image=ph)
        if self.cats:
            self.lb.selection_set(0)
        if getattr(self, "icon_btn", None) is not None:
            self._sync_icon_btn()

    def _sel(self):
        s = self.lb.curselection()
        return s[0] if s else None

    def _act(self, key):
        i = self._sel()
        if key == "new":
            d = TextDialog(self, "新建栏目", "栏目名称：")
            if d.result:
                self.cats.append({"name": d.result, "entries": []})
        elif i is None:
            return
        elif key == "del":
            if messagebox.askyesno("MStart", f"删除栏目“{self.cats[i]['name']}”及其所有应用？", parent=self):
                del self.cats[i]
        elif key == "rename":
            d = TextDialog(self, "改名", "新名称：", self.cats[i]["name"])
            if d.result:
                self.cats[i]["name"] = d.result
        elif key == "encrypt":
            self.cats[i]["encrypted"] = not self.cats[i].get("encrypted", False)
            messagebox.showinfo("MStart", "已" + ("加密" if self.cats[i]["encrypted"] else "取消加密"), parent=self)
        elif key == "hide":
            self.cats[i]["hide_cat"] = not self.cats[i].get("hide_cat", False)
        elif key in ("up", "down"):
            j = i + (-1 if key == "up" else 1)
            if 0 <= j < len(self.cats):
                self.cats[i], self.cats[j] = self.cats[j], self.cats[i]
                self.lb.selection_clear(0, "end")
                self.lb.selection_set(j)
        self._refresh_list()
        if self.on_change:
            self.on_change()
        self.on_change()

    def _change_icon(self):
        i = self._sel()
        if i is None:
            return
        p = filedialog.askopenfilename(title="选择图标", filetypes=[("图标/图片", "*.ico *.png *.bmp"), ("所有文件", "*.*")])
        if p:
            self.cats[i]["icon"] = p
            self._refresh_list()
            self.on_change()

    def _add_icon(self):
        self._change_icon()

    def _manage_icons(self):
        messagebox.showinfo("管理图标", "可为每个栏目单独指定图标：\n选中栏目后点“修改图标”选择 ico/png 文件。", parent=self)


class CatSortDialog(tk.Toplevel):
    """栏目排序 + 小程序排序。

    左边拖栏目（原版功能），右边拖该栏目里的小程序。
    小程序顺序从此完全由这里决定，不再被「按使用频率」自动打乱。
    """

    def __init__(self, master, cats: list[dict], on_change,
                 plugins: list | None = None, on_plugin_change=None):
        super().__init__(master)
        self.title("栏目排序 / 小程序排序")
        # 主窗口默认「总在最前」，做它的 transient 子窗会跟着一起置顶，
        # 于是这个对话框会盖在所有软件上面。打开期间临时把主窗口的置顶关掉，
        # 关闭时再恢复。
        self._owner = master
        try:
            self._owner_top = bool(master.attributes("-topmost"))
        except Exception:
            self._owner_top = False
        if self._owner_top:
            try:
                master.attributes("-topmost", False)
            except Exception as exc:
                _swallow('vstart_clone.__init__', exc)
        self.transient(master)
        self.resizable(True, True)
        self.cats = cats
        self.on_change = on_change
        self.plugins = list(plugins or [])
        self.on_plugin_change = on_plugin_change
        self.cur = 0                       # 当前选中的栏目下标
        self._icons: list[ImageTk.PhotoImage | None] = []
        self._drag_from = None
        self._drag_which = None            # "cat" / "entry"
        self.geometry("640x440")
        self.minsize(520, 340)
        self._build()
        self.grab_set()
        self.wait_window()

    def destroy(self):
        # 关闭时把主窗口的置顶还回去，别让置顶设置永久失效
        try:
            if getattr(self, "_owner_top", False):
                self._owner.attributes("-topmost", True)
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)
        try:
            super().destroy()
        except Exception as exc:
            _swallow('vstart_clone.destroy', exc)

    def _cat_icon(self, cat: dict):
        icon = (cat.get("icon") or "").strip()
        p = Path(icon) if icon and Path(icon).exists() else None
        if p is None:
            cand = ICONS / "Small_ShortCut.png"
            p = cand if cand.exists() else None
        if p is None:
            return None
        im = Image.open(p).convert("RGBA").resize((16, 16), Image.Resampling.LANCZOS)
        ph = ImageTk.PhotoImage(im)
        self._icons.append(ph)
        return ph

    def _entry_icon(self, ent: dict):
        try:
            icon = str(ent.get("icon") or "").strip()
        except Exception:
            icon = ""
        p = Path(icon) if icon and Path(icon).exists() else None
        if p is None:
            cand = ICONS / "Small_ShortCut.png"
            p = cand if cand.exists() else None
        if p is None:
            return None
        try:
            im = Image.open(p).convert("RGBA").resize((16, 16), Image.Resampling.LANCZOS)
        except Exception:
            return None
        ph = ImageTk.PhotoImage(im)
        self._icons.append(ph)
        return ph

    # ---------- 界面 ----------
    def _build(self):
        tk.Label(self, text="左边拖动可交换栏目位置；右边是全部小程序，按住拖动即可调整它们的顺序：",
                 anchor="w", font=("Microsoft YaHei UI", 9)).pack(fill="x", padx=12, pady=(12, 6))

        body = tk.Frame(self)
        body.pack(fill="both", expand=True, padx=12, pady=(0, 6))

        left = tk.LabelFrame(body, text="栏目", font=("Microsoft YaHei UI", 9))
        left.pack(side="left", fill="both", expand=True, padx=(0, 6))
        lf = tk.Frame(left)
        lf.pack(fill="both", expand=True, padx=4, pady=4)
        self.lb = IconListbox(lf)
        sb = tk.Scrollbar(lf, command=self.lb.yview)
        self.lb.configure(yscrollcommand=sb.set)
        self.lb.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")

        right = tk.LabelFrame(body, text="小程序（按住拖动排序）", font=("Microsoft YaHei UI", 9))
        right.pack(side="left", fill="both", expand=True, padx=(6, 0))
        rf = tk.Frame(right)
        rf.pack(fill="both", expand=True, padx=4, pady=4)
        self.eb = IconListbox(rf)
        sb2 = tk.Scrollbar(rf, command=self.eb.yview)
        self.eb.configure(yscrollcommand=sb2.set)
        self.eb.pack(side="left", fill="both", expand=True)
        sb2.pack(side="right", fill="y")

        self.tip = tk.Label(self, text="", anchor="w", fg="#7A828C",
                            font=("Microsoft YaHei UI", 9))
        self.tip.pack(fill="x", padx=12)

        bar = tk.Frame(self)
        bar.pack(fill="x", pady=(4, 10))
        tk.Button(bar, text="关闭", width=10, command=self.destroy).pack(side="right", padx=12)

        for lb, which in ((self.lb, "cat"), (self.eb, "entry")):
            lb.bind("<ButtonPress-1>", lambda e, w=which: self._on_press(e, w))
            lb.bind("<B1-Motion>", lambda e, w=which: self._on_motion(e, w))
            lb.bind("<ButtonRelease-1>", lambda e, w=which: self._on_release(e, w))
        self.lb.bind("<<TreeviewSelect>>", lambda e: self._on_cat_select())

        self._refresh_cats()
        self._refresh_entries()

    def _refresh_cats(self):
        self.lb.delete(0, "end")
        self._icons.clear()
        for n, cat in enumerate(self.cats, 1):
            self.lb.insert("end", f"  ({n}) {cat.get('name', '')}")
            ph = self._cat_icon(cat)
            if ph:
                self.lb.image_create(n - 1, image=ph)
        if self.cats:
            self.cur = max(0, min(self.cur, len(self.cats) - 1))
            self.lb.selection_set(self.cur)
        else:
            # 没有栏目时留一行灰提示，窗口照样能开（右侧还能调小程序顺序）
            self.lb.insert("end", "  （本页还没有栏目）")
            self.cur = 0

    def _cur_cat(self) -> dict | None:
        if 0 <= self.cur < len(self.cats):
            return self.cats[self.cur]
        return None

    def _app_cat(self) -> dict | None:
        """右栏固定显示「小程序」那个栏目，跟左边选中哪一个栏目无关。

        以前右栏跟着左边选中的栏目走，于是点「常用工具」时右栏列的是
        记事本/计算器那一堆，看起来就像"排序内容错了"。
        """
        for cat in self.cats:
            if str(cat.get("name") or "").strip() in ("小程序", "小程序栏"):
                return cat
        for cat in self.cats:
            if "小程序" in str(cat.get("name") or ""):
                return cat
        return self._cur_cat()

    def _refresh_entries(self):
        self.eb.delete(0, "end")
        # 右栏首选：真正的小程序（插件）列表 —— 就是主界面上那 12 个
        if self.plugins:
            for n, pl in enumerate(self.plugins, 1):
                nm = str(getattr(pl, "name", "") or getattr(pl, "key", "")).strip()
                self.eb.insert("end", f"  ({n}) {nm}")
                ic = getattr(pl, "icon", None)
                ph = self._entry_icon({"icon": str(ic) if ic else ""})
                if ph:
                    self.eb.image_create(n - 1, image=ph)
            self.tip.configure(
                text=f"共 {len(self.plugins)} 个小程序；按住右边拖动即可改顺序，松手立即生效")
            return
        cat = self._app_cat()
        ents = (cat or {}).get("entries") or []
        for n, ent in enumerate(ents, 1):
            name = str(ent.get("name") or "（未命名）")
            self.eb.insert("end", f"  ({n}) {name}")
            ph = self._entry_icon(ent)
            if ph:
                self.eb.image_create(n - 1, image=ph)
        if cat is None:
            self.tip.configure(text="本页还没有栏目：先回主界面点「添加栏目」；"
                                    "右边的小程序顺序现在照样可以调")
        elif not ents:
            self.tip.configure(text=f"「{cat.get('name','')}」里还没有小程序")
        else:
            self.tip.configure(text=f"「{cat.get('name','')}」共 {len(ents)} 个小程序；拖动右边可改顺序")

    def _on_cat_select(self):
        sel = self.lb.curselection()
        if sel and sel[0] != self.cur:
            self.cur = sel[0]
            self._refresh_entries()

    # ---------- 拖动 ----------
    def _on_press(self, event, which):
        lb = self.lb if which == "cat" else self.eb
        if which == "cat" and not self.cats:      # 只有那行灰提示，不让拖
            return
        i = lb.nearest(event.y)
        if 0 <= i < lb.size():
            self._drag_from = i
            self._drag_which = which
            lb.selection_clear(0, "end")
            lb.selection_set(i)
            if which == "cat" and i != self.cur:
                self.cur = i
                self._refresh_entries()

    def _on_motion(self, event, which):
        if which == "cat" and not self.cats:
            return
        lb = self.lb if which == "cat" else self.eb
        i = lb.nearest(event.y)
        if 0 <= i < lb.size():
            self.title(f"拖到第 {i + 1} 位" if which == "cat" else f"小程序拖到第 {i + 1} 位")

    def _on_release(self, event, which):
        src, self._drag_from, self._drag_which = self._drag_from, None, None
        self.title("栏目排序 / 小程序排序")
        lb = self.lb if which == "cat" else self.eb
        dst = lb.nearest(event.y)
        if src is None or dst is None or src == dst:
            return
        if which == "cat":
            if 0 <= src < len(self.cats) and 0 <= dst < len(self.cats):
                item = self.cats.pop(src)
                self.cats.insert(dst, item)
                self.cur = dst
                self._refresh_cats()
                self._refresh_entries()
                self.on_change()
            return
        cat = self._app_cat()
        if self.plugins:
            if 0 <= src < len(self.plugins) and 0 <= dst < len(self.plugins):
                item = self.plugins.pop(src)
                self.plugins.insert(dst, item)
                self._refresh_entries()
                self.eb.selection_set(dst)
                if self.on_plugin_change:
                    self.on_plugin_change([str(getattr(p, "key", "")) for p in self.plugins])
            return
        if not cat:
            return
        ents = cat.get("entries") or []
        if 0 <= src < len(ents) and 0 <= dst < len(ents):
            item = ents.pop(src)
            ents.insert(dst, item)
            cat["entries"] = ents
            self._refresh_entries()
            self.eb.selection_set(dst)
            self.on_change()


def _form_dialog(master, title, fields):
    """通用表单：fields = [(key, label, 'text'|'combo'|'check', default)]，确定返回 dict。"""
    d = tk.Toplevel(master)
    d.title(title)
    d.transient(master)
    d.resizable(False, False)
    widgets = {}
    for r, (key, label, kind, default) in enumerate(fields):
        tk.Label(d, text=label).grid(row=r, column=0, sticky="w", padx=10, pady=5)
        if kind == "combo":
            init, opts = default
            var = tk.StringVar(value=str(init))
            ttk.Combobox(d, textvariable=var, values=opts, width=20,
                         state="readonly").grid(row=r, column=1, sticky="w", padx=(0, 10))
            widgets[key] = var
        elif kind == "check":
            var = tk.BooleanVar(value=bool(default))
            tk.Checkbutton(d, variable=var).grid(row=r, column=1, sticky="w")
            widgets[key] = var
        else:
            var = tk.StringVar(value=str(default))
            tk.Entry(d, textvariable=var, width=26).grid(row=r, column=1, sticky="w", padx=(0, 10))
            widgets[key] = var
    result = {}

    def ok():
        for key, var in widgets.items():
            result[key] = var.get()
        d.destroy()

    box = tk.Frame(d)
    box.grid(row=len(fields), column=0, columnspan=2, pady=12)
    tk.Button(box, text="确定", width=10, command=ok).pack(side="left", padx=8)
    tk.Button(box, text="取消", width=10, command=d.destroy).pack(side="left")
    d.grab_set()
    d.wait_window()
    return result if result else None


class HotkeyDialog(tk.Toplevel):
    """按原版截图重做：左侧分类树 + 顶部工具栏 + 右侧三列热键表格。"""

    CATEGORIES = ["所有", "本地文件", "本地目录", "网址", "系统链接", "系统操作", "插件",
                  "栏目", "控制面板", "拨号网络", "音量控制", "文本", "句柄", "自动登录",
                  "批处理", "其他", "无效"]

    def __init__(self, master, cfg, save):
        super().__init__(master)
        self.title("热键管理")
        self.cfg = cfg
        self.save = save
        self.transient(master)
        self.geometry("532x436")
        self.resizable(True, True)
        self._toolbar()
        body = tk.Frame(self)
        body.pack(fill="both", expand=True, padx=5, pady=(0, 5))

        left = tk.Frame(body, width=112)
        left.pack(side="left", fill="y")
        left.pack_propagate(False)
        self.cat_tree = ttk.Treeview(left, show="tree")
        self.cat_tree.pack(fill="both", expand=True)
        for c in self.CATEGORIES:
            self.cat_tree.insert("", "end", iid=c, text=c)
        self.cat_tree.selection_set("所有")
        self.cat_tree.bind("<<TreeviewSelect>>", lambda _e: self._reload())

        right = tk.Frame(body)
        right.pack(side="left", fill="both", expand=True)
        self.tv = ttk.Treeview(right, columns=("key", "link", "note"),
                               show="headings", selectmode="browse")
        for col, text, width in (("key", "热键", 132), ("link", "链接", 150), ("note", "备注", 166)):
            self.tv.heading(col, text=text, anchor="w")
            self.tv.column(col, width=width, anchor="w", stretch=(col == "note"))
        sb = tk.Scrollbar(right, orient="vertical", command=self.tv.yview)
        self.tv.configure(yscrollcommand=sb.set)
        self.tv.pack(side="left", fill="both", expand=True)
        sb.pack(side="right", fill="y")
        self.tv.bind("<Double-Button-1>", lambda _e: self._edit())
        self._reload()

    def _toolbar(self):
        bar = tk.Frame(self, bd=1, relief="groove")
        bar.pack(fill="x", padx=5, pady=5)
        for sym, label, color, cmd in (
            ("＋", "添加", "#008000", self._add),
            ("✕", "删除", "#c00000", self._del),
            ("✎", "修改", "#2060a0", self._edit),
            ("⏻", "退出", "#806000", self.destroy),
        ):
            b = tk.Button(bar, text=f"{sym} {label}", command=cmd, width=8,
                          font=("Microsoft YaHei", 9), fg=color)
            b.pack(side="left", padx=3, pady=3)
            if label == "退出":
                b.pack(side="left", padx=(24, 3), pady=3)

    def _hotkeys(self) -> list[dict]:
        hk = self.cfg.get("hotkeys")
        if isinstance(hk, dict):
            rows = [{"enabled": True, "key": k, "link": v.get("name", ""), "note": "",
                     "category": "其他", "page": v.get("page"), "cat": v.get("cat"),
                     "idx": v.get("idx")} for k, v in hk.items()]
            self.cfg["hotkeys"] = rows
            return rows
        if not isinstance(hk, list):
            self.cfg["hotkeys"] = []
        return self.cfg["hotkeys"]

    def _reload(self):
        for i in self.tv.get_children():
            self.tv.delete(i)
        sel = self.cat_tree.selection()
        cat = sel[0] if sel else "所有"
        rows = self._hotkeys()
        # 统计重复的组合键，列表里标出冲突项
        seen: dict = {}
        for h in rows:
            nk = self._norm_key(h.get("key", ""))
            if nk:
                seen[nk] = seen.get(nk, 0) + 1
        for n, h in enumerate(rows):
            if cat != "所有" and h.get("category") != cat:
                continue
            box = "☑" if h.get("enabled", True) else "☐"
            dup = seen.get(self._norm_key(h.get("key", "")), 0) > 1
            keytxt = f"{box} {h.get('key', '')}" + ("  ⚠冲突" if dup else "")
            self.tv.insert("", "end", iid=str(n),
                           values=(keytxt, h.get("link", ""), h.get("note", "")))

    def _app_names(self) -> list[str]:
        """软件里所有快捷方式的名称，供链接下拉直接选。"""
        out: list[str] = []
        for page in self.cfg.get("pages", []):
            for cat in page.get("cats", []):
                for ent in cat.get("entries", []):
                    nm = (ent.get("name") or "").strip()
                    if nm and nm not in out:
                        out.append(nm)
        return out

    @staticmethod
    def _to_builtin(v: str) -> str:
        """转换：把绝对路径写成 VStart 的内置变量写法。"""
        v = (v or "").strip().strip('"')
        if not v:
            return v
        win = os.environ.get("SystemRoot", r"C:\Windows")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        low = v.lower()
        if low.startswith(win.lower() + "\\"):
            return "%windir%" + v[len(win):]
        if low.startswith(pf.lower() + "\\"):
            return "%programfiles%" + v[len(pf):]
        return v

    @staticmethod
    def _norm_key(text: str) -> tuple:
        """组合键规范化：大小写、顺序、空格都不敏感。"""
        return tuple(sorted(p.strip().lower() for p in (text or "").split("+") if p.strip()))

    def _conflict(self, key: str, skip: int | None = None) -> int | None:
        """返回与 key 重复的那一条的下标，没有冲突返回 None。"""
        nk = self._norm_key(key)
        if not nk:
            return None
        for i, h in enumerate(self._hotkeys()):
            if skip is not None and i == skip:
                continue
            if self._norm_key(h.get("key", "")) == nk:
                return i
        return None

    def _form(self, row: dict | None = None, skip: int | None = None) -> dict | None:
        """原版「设置热键」：热键带 添加批/浏览目录/浏览文件，链接可从软件里的程序选。"""
        row = dict(row or {})
        d = tk.Toplevel(self)
        d.title("设置热键" if row else "添加热键")
        d.transient(self)
        d.resizable(False, False)
        fnt = ("Microsoft YaHei", 9)
        small = ("Microsoft YaHei", 8)
        key = tk.StringVar(value=row.get("key", "") or "Ctrl+1")
        link = tk.StringVar(value=row.get("link", ""))
        param = tk.StringVar(value=row.get("param", ""))
        start = tk.StringVar(value=row.get("start", ""))
        note = tk.StringVar(value=row.get("note", ""))
        catv = tk.StringVar(value=row.get("category", "其他"))
        enabled = tk.BooleanVar(value=bool(row.get("enabled", True)))
        out: dict = {}
        # 从「选程序」挑过的条目；手动改过链接就不再按记录启动
        picked: dict = {}
        if row.get("plugin"):
            picked.update({"name": row.get("link", ""), "plugin": row["plugin"]})
        elif row.get("wake_cat") and row.get("page") is not None and row.get("cat") is not None:
            picked.update({"name": row.get("link", ""), "page": row["page"],
                           "cat": row["cat"], "wake_cat": True})
        elif row.get("page") is not None and row.get("cat") is not None and row.get("idx") is not None:
            picked.update({"name": row.get("link", ""), "page": row["page"],
                           "cat": row["cat"], "idx": row["idx"]})

        def lab(parent, text):
            tk.Label(parent, text=text, font=fnt, width=5, anchor="e").pack(side="left")

        def pick_dir():
            got = filedialog.askdirectory(parent=d, title="选择目录")
            if got:
                link.set(os.path.normpath(got))

        def pick_file():
            got = filedialog.askopenfilename(
                parent=d, title="选择程序",
                filetypes=[("程序", "*.exe *.lnk *.bat *.cmd"), ("所有文件", "*.*")])
            if got:
                link.set(os.path.normpath(got))

        def do_batch():
            got = filedialog.askopenfilenames(parent=d, title="批量选择程序")
            if not got:
                return
            got = list(got)
            link.set(os.path.normpath(got[0]))
            if not note.get().strip():
                note.set(Path(got[0]).stem)
            if len(got) > 1:
                messagebox.showinfo(
                    "添加批",
                    f"已填入第 1 个，共选中 {len(got)} 个。\n"
                    "热键不能重复，其余程序请依次添加并分别指定热键。",
                    parent=d)

        def pick_app():
            """从软件里已有的程序里挑一个填进链接。"""
            win = tk.Toplevel(d)
            win.title("选择程序")
            win.transient(d)
            win.resizable(False, False)
            win.geometry(f"352x386+{d.winfo_rootx() + 30}+{d.winfo_rooty() + 24}")
            all_items = []
            # 小程序（插件）排在前面：连点器、系统监控等，一眼可见
            try:
                for pl in self.master._plugins():
                    nm = (getattr(pl, "name", "") or str(pl.key)).strip()
                    all_items.append((f"小程序 / {nm}", nm, {"plugin": str(pl.key)}))
            except Exception as exc:
                _swallow('vstart_clone.pick_app', exc)
            for pi, page in enumerate(self.cfg.get("pages", [])):
                pname = (page.get("title") or page.get("name") or "").strip()
                for ci, cat in enumerate(page.get("cats", [])):
                    cname = (cat.get("title") or cat.get("name") or "").strip()
                    tag = " / ".join(x for x in (pname, cname) if x)
                    for ei, ent0 in enumerate(cat.get("entries", [])):
                        nm = (ent0.get("name") or "").strip()
                        if nm:
                            lbl = f"{tag} / {nm}" if tag else nm
                            all_items.append((lbl, nm, {"page": pi, "cat": ci, "idx": ei}))
            kw = tk.StringVar()
            ent = tk.Entry(win, textvariable=kw, font=fnt)
            ent.pack(fill="x", padx=10, pady=(10, 4))
            lb = tk.Listbox(win, font=fnt, exportselection=False)
            lb.pack(fill="both", expand=True, padx=10)
            shown: list[tuple] = []

            def refill(*_e):
                shown.clear()
                lb.delete(0, "end")
                k = kw.get().strip().lower()
                for item in all_items:
                    if not k or k in item[0].lower():
                        shown.append(item)
                        lb.insert("end", item[0])
                if not shown:
                    lb.insert("end", "（没有匹配的程序）")

            def take(_e=None):
                sel = lb.curselection()
                if not sel or sel[0] >= len(shown):
                    return
                _lbl, nm, ref = shown[sel[0]]
                link.set(nm)
                if not note.get().strip():
                    note.set(nm)
                picked.clear()
                picked.update({"name": nm, **ref})
                win.destroy()

            kw.trace_add("write", refill)
            refill()
            bar = tk.Frame(win)
            bar.pack(fill="x", pady=8, padx=10)
            tk.Button(bar, text="取消", width=8, command=win.destroy).pack(side="right")
            tk.Button(bar, text="确定", width=8, command=take).pack(side="right", padx=(0, 6))
            lb.bind("<Double-Button-1>", take)
            win.grab_set()
            ent.focus_set()

        def pick_cat():
            """选一个栏目作为「唤醒」目标：按热键直接切过去并展开。"""
            pages = self.cfg.get("pages") or []
            if not pages:
                messagebox.showinfo("选择栏目", "还没有任何分页/栏目。", parent=d)
                return
            win = tk.Toplevel(d)
            win.title("选择要唤醒的栏目")
            win.transient(d)
            win.resizable(False, False)
            win.geometry(f"380x420+{d.winfo_rootx() + 30}+{d.winfo_rooty() + 24}")
            tk.Label(win, text="选中一个栏目，按热键时直接展开它：",
                     font=fnt).pack(anchor="w", padx=10, pady=(10, 4))
            lb = tk.Listbox(win, font=fnt, exportselection=False)
            lb.pack(fill="both", expand=True, padx=10)
            shown: list[tuple] = []
            for pi, page in enumerate(pages):
                pname = (page.get("title") or page.get("name")
                         or "分页 %d" % (pi + 1)).strip()
                for ci2, cat2 in enumerate(page.get("cats") or []):
                    cname = (cat2.get("title") or cat2.get("name")
                             or "栏目 %d" % (ci2 + 1)).strip()
                    label = f"{pname} / {cname}" + ("（隐藏）" if cat2.get("hide_cat") else "")
                    shown.append((label, pi, ci2))
                    lb.insert("end", label)

            def take(_e=None):
                sel = lb.curselection()
                if not sel or sel[0] >= len(shown):
                    return
                label, pi, ci2 = shown[sel[0]]
                link.set("唤醒栏目：" + label)
                if not note.get().strip():
                    note.set("唤醒栏目：" + label)
                catv.set("栏目")
                picked.clear()
                picked.update({"name": link.get().strip(), "page": pi,
                               "cat": ci2, "wake_cat": True})
                win.destroy()

            lb.bind("<Double-Button-1>", take)
            bar = tk.Frame(win)
            bar.pack(fill="x", pady=8, padx=10)
            tk.Button(bar, text="取消", width=8, command=win.destroy).pack(side="right")
            tk.Button(bar, text="确定", width=8, command=take).pack(side="right", padx=(0, 6))
            win.grab_set()
            lb.focus_set()

        # 热键 + 添加批 / 浏览目录 / 浏览文件
        r = tk.Frame(d)
        r.pack(fill="x", padx=10, pady=(12, 3))
        lab(r, "热键：")
        tk.Entry(r, textvariable=key, font=fnt, width=15).pack(side="left")
        tk.Button(r, text="添加批", width=6, font=small,
                  command=do_batch).pack(side="left", padx=(6, 2))
        tk.Button(r, text="📂", width=2, font=small, command=pick_dir).pack(side="left")
        tk.Button(r, text="📄", width=2, font=small, command=pick_file).pack(side="left", padx=2)

        # 链接：可下拉选软件里的程序 + 转换 + 选程序
        r = tk.Frame(d)
        r.pack(fill="x", padx=10, pady=3)
        lab(r, "链 接：")
        ttk.Combobox(r, textvariable=link, values=self._app_names()).pack(
            side="left", fill="x", expand=True)
        tk.Button(r, text="转换", width=5, font=small,
                  command=lambda: link.set(self._to_builtin(link.get()))).pack(side="left", padx=(3, 0))
        tk.Button(r, text="选程序", width=6, font=small,
                  command=pick_app).pack(side="left", padx=(2, 0))
        tk.Button(r, text="选栏目", width=6, font=small,
                  command=pick_cat).pack(side="left", padx=(2, 0))

        for text, var in (("参 数：", param), ("起 始：", start), ("备 注：", note)):
            r = tk.Frame(d)
            r.pack(fill="x", padx=10, pady=3)
            lab(r, text)
            tk.Entry(r, textvariable=var, font=fnt).pack(side="left", fill="x", expand=True)

        r = tk.Frame(d)
        r.pack(fill="x", padx=10, pady=(6, 0))
        lab(r, "分 类：")
        ttk.Combobox(r, textvariable=catv, values=self.CATEGORIES[1:],
                     state="readonly", width=10).pack(side="left")
        tk.Checkbutton(r, text="启用该热键", variable=enabled,
                       font=fnt).pack(side="left", padx=10)

        guard = {"busy": False, "until": 0.0}

        def ok():
            # 防止回车连击 / 弹窗返回时重复触发
            now = time.time()
            if guard["busy"] or now < guard["until"]:
                return
            guard["busy"] = True
            try:
                _ok()
            finally:
                guard["busy"] = False
                guard["until"] = time.time() + 0.4

        def _ok():
            k = key.get().strip()
            if not k:
                messagebox.showwarning("设置热键", "请先填写热键。", parent=d)
                return
            # 热键冲突：同一组合键只能有一条生效
            rep = self._conflict(k, skip)
            if rep is not None:
                other = self._hotkeys()[rep]
                oname = (other.get("note") or other.get("link") or "未命名").strip()
                if not messagebox.askyesno(
                        "热键冲突",
                        f"「{k}」已经被「{oname}」占用。\n要用当前这条替换掉它吗？",
                        parent=d, default=messagebox.NO):
                    return
                out["_replace"] = rep
            out.update({"key": k, "link": link.get().strip(),
                        "param": param.get(), "start": start.get(),
                        "note": note.get(), "category": catv.get(),
                        "enabled": bool(enabled.get())})
            if picked and picked.get("name") == link.get().strip():
                if picked.get("plugin"):
                    out["plugin"] = picked["plugin"]
                elif picked.get("wake_cat"):
                    out.update({"page": picked["page"], "cat": picked["cat"],
                                "wake_cat": True})
                else:
                    out.update({"page": picked["page"], "cat": picked["cat"],
                                "idx": picked["idx"]})
            else:
                for k in ("page", "cat", "idx", "plugin", "wake_cat"):
                    out.pop(k, None)
            d.destroy()

        bar = tk.Frame(d)
        bar.pack(pady=10)
        tk.Button(bar, text="确定", width=9, command=ok).pack(side="left", padx=6)
        tk.Button(bar, text="取消", width=9, command=d.destroy).pack(side="left", padx=6)
        d.update_idletasks()
        x = self.winfo_rootx() + 60
        y = self.winfo_rooty() + 60
        d.geometry(f"+{x}+{y}")
        d.bind("<Return>", lambda _e: ok())
        d.bind("<Escape>", lambda _e: d.destroy())
        d.grab_set()
        d.wait_window()
        return out or None

    def _add(self):
        r = self._form()
        if not (r and r.get("key")):
            return
        rep = r.pop("_replace", None)
        rows = self._hotkeys()
        rows.append(r)
        if rep is not None and 0 <= rep < len(rows) - 1:
            rows.pop(rep)
        self.save(self.cfg)
        self._reload()

    def _del(self):
        sel = self.tv.selection()
        if not sel:
            return
        rows = self._hotkeys()
        i = int(sel[0])
        if i < len(rows):
            rows.pop(i)
            self.save(self.cfg)
            self._reload()

    def _edit(self):
        sel = self.tv.selection()
        if not sel:
            return
        rows = self._hotkeys()
        i = int(sel[0])
        if i >= len(rows):
            return
        r = self._form(rows[i], skip=i)
        if not r:
            return
        rep = r.pop("_replace", None)
        if rep is not None:
            rows.pop(rep)
            if rep < i:
                i -= 1
        for k in ("page", "cat", "idx", "plugin", "wake_cat"):
            rows[i].pop(k, None)
        rows[i].update(r)
        self.save(self.cfg)
        self._reload()

    def show(self):
        self.grab_set()
        self.wait_window()

    # ---------- 构建 ----------


def to_text(data: bytes) -> str:
    try:
        return data.decode("gbk")
    except Exception:
        return data.decode("latin-1", "ignore")


def run_native_plugin(key: str) -> int:
    """以独立进程方式运行复刻版内置的原生插件实现。"""
    script = Path(__file__).resolve().parent / "plugins" / f"{key}.py"
    # 打包后如果插件跑不起来，先看 crash.log 里这一行：到底加载的是哪个文件
    _crash_write("plugin", "key=%s file=%s exists=%s argv=%r"
                 % (key, script, script.exists(), sys.argv))
    if not script.exists():
        print(f"未找到插件实现：{script}", file=sys.stderr)
        return 2
    import importlib.util
    spec = importlib.util.spec_from_file_location(f"vstart_plugin_{key}", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return int(module.main() or 0)


_SINGLE_INSTANCE_HANDLE = None


def acquire_single_instance() -> bool:
    """命名互斥体保证只开一个实例；已存在时激活旧窗口并返回 False。"""
    global _SINGLE_INSTANCE_HANDLE
    try:
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.CreateMutexW(None, False, "Local\\VStartClone.SingleInstance.v1")
        if not handle:
            return True
        if kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            user32 = ctypes.windll.user32
            hwnd = user32.FindWindowW(None, "MStart")
            if hwnd:
                user32.ShowWindow(hwnd, 9)      # SW_RESTORE
                user32.SetForegroundWindow(hwnd)
            else:
                messagebox.showinfo("MStart", "MStart 已经在运行。")
            return False
        _SINGLE_INSTANCE_HANDLE = handle
        return True
    except Exception:
        return True


def _crash_write(tag: str, text: str) -> None:
    """把异常/退出原因追加进用户目录下的 logs\\crash.log（写不了就静默放弃）。"""
    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        with open(str(LOG_DIR / "crash.log"), "a", encoding="utf-8") as fh:
            fh.write("%s [%s] %s\n"
                     % (time.strftime("%Y-%m-%d %H:%M:%S"), tag, text.rstrip()))
    except Exception as exc:
        _swallow('vstart_clone._crash_write', exc)


def _config_snapshot(tag: str = "crash") -> str:
    """出异常时把当前配置留一份快照（最多留 6 份），方便事后对照到底哪次改坏的。"""
    try:
        src = Path(CONFIG_FILE)
        if not src.exists():
            return ""
        d = CONFIG_DIR / "crash_snapshots"
        d.mkdir(parents=True, exist_ok=True)
        dst = d / ("launcher_%s_%s.json" % (time.strftime("%Y%m%d_%H%M%S"), tag))
        shutil.copy2(src, dst)
        olds = sorted(d.glob("launcher_*.json"))
        for p in olds[:-6]:
            try:
                p.unlink()
            except Exception as exc:
                _swallow('vstart_clone._config_snapshot', exc)
        return str(dst)
    except Exception:
        return ""


def _native_ask(text: str, title: str = "MStart") -> bool:
    """不依赖 Tk 的原生「是/否」框——主循环可能已经死了，Tk 弹不出来。"""
    try:
        r = ctypes.windll.user32.MessageBoxW(
            0, text, title, 0x00000004 | 0x00000010 | 0x00040000)  # YESNO|ICONERROR|TOPMOST
        return int(r) == 6
    except Exception:
        return False


def _spawn_restart() -> None:
    """原地重启一份自己（frozen 直接起 exe，开发态带脚本路径）。"""
    try:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable]
        else:
            cmd = [sys.executable, str(Path(__file__).resolve())]
        env = dict(os.environ)
        try:
            env["VSTART_RESTART_COUNT"] = str(int(env.get("VSTART_RESTART_COUNT", "0") or 0) + 1)
        except Exception:
            env["VSTART_RESTART_COUNT"] = "1"
        subprocess.Popen(cmd, env=env, close_fds=True,
                         creationflags=0x00000008 | 0x00000200)  # DETACHED|NEW_GROUP
    except Exception as exc:
        _swallow('vstart_clone._spawn_restart', exc)


# ---------- 截图热键 ----------
# 截图小程序是独立进程（--plugin screenshot），点 X 就真退出、热键随进程注销，
# 于是出现「没打开截图工具，按热键没反应」。现在热键挂在主程序自己的
# 「设置热键」里（一条 plugin=screenshot 的条目），_tick_hotkeys 轮询到就调
# _fire_shot：截图进程活着就 SetEvent 让它直接进框选，不在就拉一个 --shot 起来。
SHOT_EVENT_NAME = "Local\\VStartScreenshot.QuickShot.v1"
DEFAULT_SHOT_HOTKEY = "Ctrl+Alt+X"


def _fire_shot() -> None:
    """热键按下：截图进程活着就喊它，不在就拉一个起来并直接进框选。"""
    try:
        k32 = ctypes.windll.kernel32
        k32.OpenEventW.restype = ctypes.c_void_p
        k32.OpenEventW.argtypes = [wintypes.DWORD, wintypes.BOOL,
                                   wintypes.LPCWSTR]
        k32.SetEvent.argtypes = [ctypes.c_void_p]
        k32.CloseHandle.argtypes = [ctypes.c_void_p]
        h = k32.OpenEventW(0x0002, False, SHOT_EVENT_NAME)   # EVENT_MODIFY_STATE
        if h:
            k32.SetEvent(ctypes.c_void_p(h))
            k32.CloseHandle(ctypes.c_void_p(h))
            return
    except Exception as exc:
        _swallow('vstart_clone._fire_shot.event', exc)
    try:
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--plugin", "screenshot", "--shot"]
        else:
            cmd = [sys.executable, str(Path(__file__).resolve()),
                   "--plugin", "screenshot", "--shot"]
        env = dict(os.environ)
        env["VSTART_HOTKEY_MANAGED"] = "1"      # 别再自己抢注册一遍
        subprocess.Popen(cmd, env=env, close_fds=True,
                         creationflags=0x00000008 | 0x00000200)  # DETACHED|NEW_GROUP
    except Exception as exc:
        _swallow('vstart_clone._fire_shot.spawn', exc)


def _ensure_shot_hotkey(app) -> None:
    """首次运行把「截图」放进设置热键；之后就在那个列表里改键、启用或禁用。"""
    try:
        rows = app.cfg.setdefault("hotkeys", [])

        def norm(text):
            return tuple(sorted(p.strip().lower()
                                for p in str(text or "").split("+") if p.strip()))

        for h in rows:
            if str(h.get("plugin") or "") == "screenshot":
                return                      # 已经有了，别重复加
        key = DEFAULT_SHOT_HOTKEY
        if any(norm(h.get("key", "")) == norm(key) for h in rows):
            key = "Ctrl+Shift+X"            # 默认那个已经被别的条目占了
        rows.append({"key": key, "link": "", "param": "", "start": "",
                     "note": "截图", "category": "其他", "enabled": True,
                     "plugin": "screenshot"})
        save_cfg(app.cfg)
    except Exception as exc:
        _swallow('vstart_clone._ensure_shot_hotkey', exc)


def _install_session_hook(app) -> None:
    """接管主窗口的窗口过程，捕获 Windows 的关机/重启/注销通知。

    Windows 在关机前会给每个顶层窗口发 WM_QUERYENDSESSION 并等它回话，
    这是唯一能在「真的关机时」跑用户任务的时机（Tk 本身不暴露这个消息）。
    我们只是旁听：处理完照原样转给原来的窗口过程，不阻止关机。
    """
    WM_QUERYENDSESSION = 0x0011
    GWLP_WNDPROC = -4
    GA_ROOT = 2
    try:
        u = ctypes.windll.user32
        # 显式声明签名：不声明时 64 位窗口句柄/过程指针会按 32 位截断，
        # 调用顺序一变（别处先设过 restype）就会崩或挂错窗口。
        u.GetAncestor.restype = ctypes.c_void_p
        u.GetAncestor.argtypes = [wintypes.HWND, wintypes.UINT]
        hwnd = int(app.winfo_id())
        top = int(u.GetAncestor(hwnd, GA_ROOT) or hwnd)
        WNDPROC = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND,
                                     wintypes.UINT, wintypes.WPARAM,
                                     wintypes.LPARAM)
        old = None

        def proc(h, msg, wp, lp):
            if msg == WM_QUERYENDSESSION:
                try:
                    app._on_session_end(int(lp or 0))
                except Exception as exc:      # noqa: BLE001
                    _swallow('vstart_clone._on_session_end', exc)
            return u.CallWindowProcW(old, h, msg, wp, lp)

        cb = WNDPROC(proc)
        u.CallWindowProcW.restype = ctypes.c_ssize_t
        u.CallWindowProcW.argtypes = [ctypes.c_void_p, wintypes.HWND, wintypes.UINT,
                                      wintypes.WPARAM, wintypes.LPARAM]
        if ctypes.sizeof(ctypes.c_void_p) == 8:
            setter = u.SetWindowLongPtrW
            setter.restype = ctypes.c_void_p
            setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_void_p]
            old = setter(top, GWLP_WNDPROC, ctypes.cast(cb, ctypes.c_void_p))
        else:
            setter = u.SetWindowLongW
            setter.restype = ctypes.c_long
            setter.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
            old = setter(top, GWLP_WNDPROC,
                        ctypes.cast(cb, ctypes.c_void_p).value or 0)
        if not old:
            app._session_cb = None
            return
        app._session_cb = cb       # 回调对象必须活到最后，否则被回收就崩
        app._session_old = old
        app._session_hwnd = top
        app._session_setter = setter
    except Exception as exc:
        _swallow('vstart_clone._install_session_hook', exc)


def _install_crash_log():
    """装崩溃日志：原生段错误、未捕获异常、后台线程异常、正常退出都留痕。

    「程序在托盘里无故整个退出」多半是 ctypes 回调里出了原生错误，
    这种情况下进程直接消失、Python 一句报错都留不下，只能靠 faulthandler。
    """
    import atexit
    import faulthandler
    import threading
    import traceback

    try:
        LOG_DIR.mkdir(parents=True, exist_ok=True)
        fh = open(str(LOG_DIR / "crash.log"), "a", encoding="utf-8", buffering=1)
    except OSError:
        return

    def _w(tag: str, text: str) -> None:
        try:
            fh.write("%s [%s] %s\n"
                     % (time.strftime("%Y-%m-%d %H:%M:%S"), tag, text.rstrip()))
            fh.flush()
        except Exception as exc:
            _swallow('vstart_clone._w', exc)

    _w("start", "pid=%d frozen=%s argv=%r"
       % (os.getpid(), bool(getattr(sys, "frozen", False)), sys.argv))
    try:
        faulthandler.enable(file=fh, all_threads=True)
    except Exception as exc:
        _swallow('vstart_clone._install_crash_log', exc)

    def _hook(exc_type, exc, tb):
        text = "".join(traceback.format_exception(exc_type, exc, tb))
        _w("excepthook", text)
        # 别让程序"无声消失"：留快照 + 问一句要不要重启
        snap = _config_snapshot("excepthook")
        try:
            cnt = int(os.environ.get("VSTART_RESTART_COUNT", "0") or 0)
        except Exception:
            cnt = 0
        head = str(exc_type.__name__) + ": " + str(exc)[:200]
        msg = "程序遇到未处理的错误：\n" + head + "\n\n已记录到日志（高级设置 → 其他 → 查看日志）"
        if snap:
            msg += "\n配置已备份：" + Path(snap).name
        if cnt >= 2:
            msg += "\n\n（已连续重启 2 次，不再自动重启，请看「高级设置 → 其他 → 查看日志」）"
            try:
                ctypes.windll.user32.MessageBoxW(0, msg, "MStart 出错",
                                                 0x00000040 | 0x00040000)  # OK|TOPMOST
            except Exception as exc:
                _swallow('vstart_clone._hook', exc)
        elif _native_ask(msg + "\n\n是否立即重启？", "MStart 出错"):
            _spawn_restart()
    sys.excepthook = _hook

    def _thook(args):
        _w("thread", "".join(traceback.format_exception(
            args.exc_type, args.exc_value, args.exc_traceback)))
    try:
        threading.excepthook = _thook
    except Exception as exc:
        _swallow('vstart_clone._install_crash_log', exc)

    atexit.register(lambda: _w("exit", "正常退出"))


def _apply_dpi_awareness() -> None:
    """按配置决定是否开启 DPI 感知（必须在任何窗口创建前调用）。

    默认不开：保持原来「系统位图放大」的行为，100% 缩放下像素完全一致；
    高分辨率屏上用户可以在 高级设置 → 其他 → 高分辨率屏幕 里勾选，
    重启后系统按真实缩放渲染，字就清晰了。
    """
    if "--dpi-aware" in sys.argv:
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception as exc:
                _swallow('vstart_clone._apply_dpi_awareness', exc)
        return
    try:
        if not CONFIG_FILE.exists():
            return
        raw = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
        opt = (raw or {}).get("options") or {}
        if not _as_bool(opt.get("dpi_aware"), False):
            return
    except Exception:
        return
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(1)
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception as exc:
            _swallow('vstart_clone._apply_dpi_awareness', exc)
    _crash_write("dpi", "已开启 DPI 感知（system aware）")


def main() -> int:
    argv = sys.argv[1:]
    if argv and argv[0] == "--plugin":
        # 插件先于主程序初始化，崩溃日志要在这里就装好，
        # 否则插件起不来时 crash.log 里什么都没有，没法查。
        try:
            _install_crash_log()
        except Exception as exc:
            _swallow('vstart_clone.main.plugin_log', exc)
        _crash_write("plugin-argv", "argv=%r meipass=%r" % (argv, getattr(sys, "_MEIPASS", None)))
        return run_native_plugin(argv[1] if len(argv) > 1 else "")
    if argv and argv[0] == "--empty-recycle":
        # 由主程序以管理员权限拉起，专门清一次回收站然后退出
        err = _empty_recycle({"recycle_no_prompt": True,
                              "recycle_no_progress": True,
                              "recycle_no_sound": True})
        if err:
            try:
                messagebox.showwarning("清空回收站", err)
            except Exception as exc:
                _swallow('vstart_clone.main', exc)
            return 1
        return 0
    if not acquire_single_instance():
        return 0
    _apply_dpi_awareness()
    _install_crash_log()
    app_paths.ensure_runtime_dirs()
    app = VStartClone()
    app.report_callback_exception = app._on_callback_exception
    # 软件内点「关机 / 重启」时先跑「关机前 / 重启前」任务再执行（唯一能区分两者）
    set_power_hook(app._power_with_tasks)
    # 卡死留证：主线程无心跳就把各线程栈写进 crash.log
    _install_watchdog(app)
    # 截图热键：没有就补进「设置热键」，之后在那儿改键
    _ensure_shot_hotkey(app)
    # 关机/重启/注销时跑「会话结束」类任务（旁听会话结束消息，不拦关机）
    app.after(600, lambda: _install_session_hook(app))
    # 桌面助手是独立进程：被任务管理器结束/崩溃时由主程序替它把图标还回桌面
    app.after(5000, app._desktoplite_guard)
    # 调试用：VSTART_GEAR_TEST=settings|weather|shortcut，自动打开对应界面
    _probe = os.environ.get("VSTART_GEAR_TEST", "").strip()
    if _probe == "settings":
        app.after(1200, app._dlg_gear_settings)
    elif _probe in ("shortcut", "sysmenu"):
        app.after(1200, app._dlg_gear_shortcut)
    elif _probe == "weather":
        app._gear()["mode"] = "weather"
    elif _probe in ("advanced", "advanced_open", "advanced_other"):
        def _open_adv(page=None):
            dlg = AdvancedDialog(app, app.cfg, save_cfg, app._apply_options)
            app._adv_dlg = dlg
            if page:
                dlg.tree.selection_set(page)
                dlg._show_page(page)
            dlg.show()
        _pg = {"advanced_open": "打开方式", "advanced_other": "其他"}.get(_probe)
        app.after(1200, lambda: _open_adv(_pg))
    elif _probe in ("hotkey", "hotkeylist", "hotkeyconf"):
        def _open_hk():
            dlg = HotkeyDialog(app, app.cfg, save_cfg)
            if _probe == "hotkey":
                dlg.after(600, dlg._add)
            elif _probe == "hotkeyconf":
                dlg.after(600, lambda: dlg._form({"key": "Ctrl+F9"}))
            dlg.show()
        app.after(1200, _open_hk)

    if os.environ.get("VSTART_DBG_WINDOWS"):
        def _dbg_windows():
            try:
                rows = []
                for c in app.winfo_children():
                    try:
                        title = c.title() if isinstance(c, tk.Toplevel) else ""
                    except Exception:
                        title = "?"
                    rows.append("WIN %s %dx%d+%d+%d title=%r mapped=%s"
                                % (c.winfo_class(), c.winfo_width(), c.winfo_height(),
                                   c.winfo_rootx(), c.winfo_rooty(), title,
                                   c.winfo_ismapped()))
                _crash_write("dbgwin", "\n".join(rows))
            except Exception as exc:
                _swallow('vstart_clone._dbg_windows', exc)
        app.after(5000, _dbg_windows)

    app.mainloop()
    return 0


def _install_watchdog(app) -> None:
    """主线程卡死时，把每个线程的调用栈写进 crash.log。

    起因：2026-12-17 08:34 出现一次「无法响应」，Windows 事件日志只有一条
    Application Hang / 挂起类型 Unknown，没有栈——事后完全查不出卡在哪。
    Tk 卡住通常是某个回调里做了阻塞调用（网络、抓屏、等锁），而这时
    消息泵停转，after() 也不会再跑，所以只能靠独立线程来发现。
    """
    try:
        import faulthandler
    except Exception as exc:                       # noqa: BLE001
        _swallow('vstart_clone._install_watchdog', exc)
        return
    try:
        fh = open(str(LOG_DIR / "crash.log"), "a", encoding="utf-8")
        faulthandler.enable(file=fh, all_threads=True)
    except Exception as exc:                       # noqa: BLE001
        _swallow('vstart_clone._install_watchdog', exc)
        return

    st = {"beat": time.time(), "last": 0.0}

    def beat() -> None:
        st["beat"] = time.time()
        try:
            app.after(2000, beat)
        except Exception as exc:                   # noqa: BLE001
            _swallow('vstart_clone._install_watchdog.beat', exc)

    def watch() -> None:
        while True:
            time.sleep(5)
            gap = time.time() - st["beat"]
            if gap > 15 and time.time() - st["last"] > 120:
                st["last"] = time.time()
                try:
                    _crash_write("hang", "主线程 %.0f 秒没有心跳，下面是被卡住时的栈"
                                         % gap)
                    faulthandler.dump_traceback(file=fh, all_threads=True)
                except Exception as exc:           # noqa: BLE001
                    _swallow('vstart_clone._install_watchdog.watch', exc)

    app.after(2000, beat)
    threading.Thread(target=watch, daemon=True, name="mstart-watchdog").start()


if __name__ == "__main__":
    sys.exit(main())
