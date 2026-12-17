# -*- coding: utf-8 -*-
"""界面设计 Token（analysis/UI_REVIEW.md 第 5 节落地）。

单一来源：对话框 / 任务管理 / 助手面板的颜色、间距、尺寸、字体都从这里取，
避免再出现散落各处的 #808080 / #909090 之类硬编码。

颜色对比度（WCAG 2.1，on #FFFFFF / on #F0F0F0）：
    TEXT_PRIMARY   #1F2329  15.8:1 / —
    TEXT_SECONDARY #5A6472   6.0:1 / 5.3:1
    TEXT_TERTIARY  #6B7280   4.8:1（仅白底）
    TEXT_DISABLED  #767676   4.5:1
    BORDER_CONTROL #6B8AA8   3.6:1（非文本，控件边界达标）
    ACCENT         #2563EB   5.2:1
"""
from __future__ import annotations

# ---------- 浅色对话框 / 输入体系 ----------
TEXT_PRIMARY = "#1F2329"
TEXT_SECONDARY = "#5A6472"
TEXT_TERTIARY = "#6B7280"          # 占位符 / 空状态（仅白底）
TEXT_DISABLED = "#767676"          # 停用文字
BORDER = "#D9DEE5"
BORDER_CONTROL = "#6B8AA8"
ACCENT = "#2563EB"
ACCENT_SOFT = "#CFE2FD"            # 选中底（比旧 #cbeaf6 更深，配 2px 左强调条）
DANGER = "#DC2626"
SUCCESS = "#059669"                # 仅色点 / 图标
WARNING = "#D97706"                # 仅色点 / 图标

# 主窗口 1-bit 位图文字要 int 形式的 0xRRGGBB
TEXT_PRIMARY_I = 0x1F2329
TEXT_SECONDARY_I = 0x5A6472
TEXT_TERTIARY_I = 0x6B7280
TEXT_DISABLED_I = 0x767676

# ---------- 助手深色面板 ----------
DARK_PANEL = "#1E1E24"             # 85% 不透明时的底色
DARK_TEXT = "#F2F3F5"              # 主文字（对比度 13:1+）
DARK_TEXT2 = "#A8ADB8"             # 次文字
DARK_BORDER = "#3A414B"
DARK_MENU_BG = "#22262C"
DARK_MENU_HL = "#3B424B"
DARK_MENU_FG = "#E9EDF2"
DARK_MENU_DIS = "#8A929C"
DARK_HOVER_RGBA = (255, 255, 255, 20)   # 8% 白
DARK_SEL_RGBA = (255, 255, 255, 41)     # 16% 白
DARK_ACCENT = "#60A5FA"

# ---------- 间距 / 尺寸（基数 4px） ----------
SPACE_1 = 4
SPACE_2 = 8
SPACE_3 = 12
SPACE_4 = 16
SPACE_6 = 24
BTN_H = 28
INPUT_H = 26
ROW_H = 24
TABLE_ROW_H = 26
RADIUS_DIALOG = 4
RADIUS_CARD = 6
RADIUS_PANEL = 14
ICON_PX = 16
ICON_STROKE = 1.5
HIT_MIN = 28                       # 按钮热区最小边
HIT_MIN_COMPACT = 22               # 助手窄面板最小边

# ---------- 字体角色 ----------
FONT_UI = ("Microsoft YaHei UI", 9)            # 正文 / 控件
FONT_UI_SMALL = ("Microsoft YaHei UI", 8)      # 辅助 / 说明
FONT_UI_BOLD = ("Microsoft YaHei UI", 9, "bold")  # 分组标题
FONT_SHELL = ("宋体", 12)                       # 复刻壳 1-bit 文字（保留）

# ---------- 交互状态 ----------
HOVER_ALPHA = 0.06                 # 浅色：hover 叠 6% accent
ACTIVE_ALPHA = 0.12                # active 叠 12%
FOCUS_WIDTH = 2                    # focus-visible 外环
