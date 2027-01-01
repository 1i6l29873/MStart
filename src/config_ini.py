# -*- coding: utf-8 -*-
r"""与原版 VStart 共用 `Files\Config.ini`。

原版把全部设置存在 `Files\Config.ini`（GBK / CRLF，132 个键），窗口几何在 `[XList]`
（单位 twips，1 px = 15 twips）。本模块负责：

1. **逐行解析**并保留原始行序、注释（`'` 开头）、空行与未识别的键；
2. 把已知键映射到复刻版的 `cfg["options"]` / `cfg["page_cat"]` / `cfg["stats"]`；
3. 回写时只替换被映射键的值，其余字节保持不变（用 surrogateescape 保证无损往返）。

未映射的键不会被丢弃，也不会被改写——这样复刻版和原版可以共用同一个 Config.ini。
"""
from __future__ import annotations

import re
from pathlib import Path

SECTION_RE = re.compile(r"^\s*\[([^\]]+)\]\s*$")
KV_RE = re.compile(r"^(\s*)([^=]+?)(\s*=\s*)(.*)$")

TWIPS = 15  # 1 px = 15 twips

# 窗口宽度合法范围（与主程序 options.width 的 180–600 一致）。
# 导入/导出必须共用同一套钳制：只钳一边的话，宽度写回后再读回来会被改掉。
WIDTH_MIN_PX, WIDTH_MAX_PX = 180, 600


def _width_px(twips) -> int:
    return max(WIDTH_MIN_PX, min(WIDTH_MAX_PX, int(twips) // TWIPS))


# ---- 布尔键：原版用 -1 / 0 ----
BOOL_KEYS = {
    "CheckInStart": "autostart",
    "AutoHide": "auto_hide_edge",
    "AutoSort": "sort_by_frequency",
    "AutoChangeClass": "hover_switch_cat",
    "AutoChangeBar": "wheel_switch_cat",
    "GetLnkLink": "read_lnk_source",
    "GetUrlLink": "read_url_target",
    "UseExplorer": "open_dir_explorer",
    "VistaStyle": "vista_mask",
    "AutoLoadUrlIcon": "web_icon",
    "CacheUrlIcon": "web_icon_cache",
    "viScroll": "scrollbar_mode",
    "AllowSound": "sound_effect",
    "AskForSysOpen": "confirm_sys_danger",
    "RunOnDbClick": "double_click_link",
    "UseTrayStart": "tray_start_enable",
    "AutoUpData": "auto_check_update",
    "UseSimpleTip": "use_simple_tip",
    "LargeIcon": "big_icon",
    "HideTitle": "hide_cat_title",
    "dhHide": "anim_autohide",
    "dhMin": "anim_minimize",
    "AskForDel": "confirm_delete",
    "RightTitle": "label_right",
    "MinAfterRun": "after_launch_min",
    "NoShowVol": "volume_no_bar",
    "NoRunMiniClock": "no_run_miniclock",
    "AutoLRHeight": "stretch_on_edge",
    "NoUseVIcon": "no_use_vicon",
    "MCAddShift": "hk_shift",
    "MCAddAlt": "hk_alt",
    "MCAddCtrl": "hk_ctrl",
    "MCAddRight": "hk_rbutton",
    "MoveForActive": "focus_on_main",
    "HideInLowFBL": "hide_low_res",
    "UpdateQuiet": "silent_update",
    "NoExeIcon": "no_exe_icon",
    "ERNoMsg": "recycle_no_prompt",
    "ERNoPro": "recycle_no_progress",
    "ERNoVC": "recycle_no_sound",
    "AllowWIcon": "allow_wicon",
    "RunMinXList": "run_min_xlist",
    "MCForXList": "middle_click_toggle",
    "ActiveToMouse": "hk_at_mouse",
    "AskForHandup": "ask_for_handup",
    "HideAfterRun": "after_launch_hide",
    "MonitorOffToLock": "lock_on_screensaver",
    "UseIconOpen": "drag_to_icon_open",
    "HideFindButton": "hide_search_btn",
    "AutoBackUp": "auto_backup",
    "OpenFolderAtOther": "folder_third_party",
    "UseXiangDui": "relative_path",
    "AutoGetFocus": "auto_get_focus",
    "LockNoExit": "lock_time_no_exit",
    "AutoAskPW": "auto_ask_pw",
}

# ---- 数值键（存成字符串）----
INT_KEYS = {
    "CloseCDRom": "cdrom_delay",
    "AlphaMe": "list_alpha",
    "lngVolChange": "volume_step",
    "DelayTime": "popup_delay",
    "DelayTime2": "popin_delay",
    "DelayTime3": "hover_delay",
}

# ---- 文本键 ----
STR_KEYS = {
    "FormatTime": "time_format",
    "BrowserPath": "browser_path",
    "TrayStartFile": "tray_start_file",
}

# ---- 颜色键（BGR 整数）----
COLOR_KEYS = {
    "BackColor": "list_bg_color",
    "BarFontColor": "cat_font_color",
    "DefFontColor": "def_font_color",
}

PROC_CLASS = {"0": "标准", "1": "高", "2": "低"}
PROC_CLASS_REV = {v: k for k, v in PROC_CLASS.items()}


def _to_bool(text: str) -> bool:
    try:
        return int(str(text).strip() or 0) != 0
    except ValueError:
        return bool(str(text).strip())


def _to_ini_bool(value: bool) -> str:
    return "-1" if value else "0"


def _set_bool(ini: "ConfigIni", key: str, value: bool, section: str = "Config") -> None:
    """写入布尔值：语义未变化时一个字节都不动，避免无意义的格式漂移。"""
    idx = ini._index.get((section, key))
    if idx is None:
        return
    if _to_bool(ini.get(key, section)) == bool(value):
        return
    ini.set(key, _to_ini_bool(value), section)


class ConfigIni:
    """Config.ini 的逐行可编辑视图。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        raw = self.path.read_bytes()
        # surrogateescape 保证非 GBK 字节也能原样写回
        text = raw.decode("gbk", errors="surrogateescape")
        self.lines = text.splitlines(keepends=True)
        if self.lines and not self.lines[-1].endswith(("\n", "\r")):
            self.lines[-1] += "\r\n"
        self._index: dict[tuple[str, str], int] = {}
        self._sections: list[str] = []
        self._build()

    # ---------- 解析 ----------
    def _build(self) -> None:
        section = ""
        for i, line in enumerate(self.lines):
            m = SECTION_RE.match(line)
            if m:
                section = m.group(1).strip()
                if section not in self._sections:
                    self._sections.append(section)
                continue
            body = line.strip()
            if not body or body.startswith(("'", ";")):
                continue
            m = KV_RE.match(line.rstrip("\r\n"))
            if m:
                self._index[(section, m.group(2).strip())] = i

    # ---------- 读写 ----------
    def get(self, key: str, section: str = "Config", default: str = "") -> str:
        idx = self._index.get((section, key))
        if idx is None:
            return default
        m = KV_RE.match(self.lines[idx].rstrip("\r\n"))
        return m.group(4).strip() if m else default

    def set(self, key: str, value: str, section: str = "Config") -> None:
        idx = self._index.get((section, key))
        if idx is None:
            return
        line = self.lines[idx]
        ending = "\r\n" if line.endswith("\r\n") else ("\n" if line.endswith("\n") else "")
        body = line[: len(line) - len(ending)] if ending else line
        m = KV_RE.match(body)
        if not m:
            return
        self.lines[idx] = f"{m.group(1)}{m.group(2)}{m.group(3)}{value}{ending}"

    def has_section(self, section: str) -> bool:
        return section in self._sections

    def save(self, path: Path | None = None) -> Path:
        dst = Path(path) if path else self.path
        data = "".join(self.lines).encode("gbk", errors="surrogateescape")
        dst.write_bytes(data)
        return dst


# ---------- 定位 Config.ini ----------
def candidates(app_dir: Path) -> list[Path]:
    out = [Path(app_dir) / "Files" / "Config.ini"]
    import app_paths
    original = app_paths.original_dir()
    if original is not None:
        out.append(original / "Files" / "Config.ini")
    return out


def find_ini(app_dir: Path) -> Path | None:
    for p in candidates(app_dir):
        try:
            if p.is_file():
                return p
        except OSError:
            continue
    return None


# ---------- 导入 / 导出 ----------
# 这些开关只认复刻版自己的配置：原版 Config.ini 里 AutoChangeClass=1（悬停即切换），
# 每次启动都灌进来会把用户「改成点击切换」的选择冲掉，所以只在首次（本地没有该键）时采用。
LOCAL_ONLY_KEYS = {"hover_switch_cat"}


def import_options(ini: ConfigIni, cfg: dict) -> list[str]:
    """把 Config.ini 的值灌进复刻版配置，返回实际生效的键名。"""
    opt = cfg.setdefault("options", {})
    applied: list[str] = []

    for ikey, okey in BOOL_KEYS.items():
        idx = ini._index.get(("Config", ikey))
        if idx is None:
            continue
        if okey in LOCAL_ONLY_KEYS and okey in opt:
            continue
        opt[okey] = _to_bool(ini.get(ikey))
        applied.append(ikey)

    for ikey, okey in INT_KEYS.items():
        if ("Config", ikey) in ini._index:
            opt[okey] = ini.get(ikey)
            applied.append(ikey)

    for ikey, okey in STR_KEYS.items():
        if ("Config", ikey) in ini._index:
            opt[okey] = ini.get(ikey)
            applied.append(ikey)

    for ikey, okey in COLOR_KEYS.items():
        if ("Config", ikey) in ini._index:
            try:
                opt[okey] = int(ini.get(ikey) or 0)
            except ValueError:
                opt[okey] = 0
            applied.append(ikey)

    # 单选/枚举
    if ("Config", "BrowserType") in ini._index:
        bt = ini.get("BrowserType").strip()
        opt["browser_mode"] = {"0": "系统默认浏览器", "1": "使用 IE"}.get(bt, "使用自定义浏览器")
        applied.append("BrowserType")
    if ("Config", "ProClass") in ini._index:
        opt["process_priority"] = PROC_CLASS.get(ini.get("ProClass").strip(), "标准")
        applied.append("ProClass")

    # 单击 / 双击：RunOnDbClick=0 表示单击启动
    if "double_click_link" in opt:
        opt["single_click_launch"] = not bool(opt["double_click_link"])

    # 托盘模式三态
    tray = "不显示"
    if not _to_bool(ini.get("NoAllowTray", "Config", "0")):
        if _to_bool(ini.get("TrayInMin", "Config", "0")):
            tray = "仅最小化时"
        elif _to_bool(ini.get("NoClose", "Config", "0")):
            tray = "点击关闭按钮仅最小化"
        else:
            tray = "不显示"
    opt["tray_mode"] = tray

    # [XList] 窗口几何 / 皮肤 / 天气城市
    xlist = "XList"
    if ini.has_section(xlist):
        for ikey, okey, conv in (
            ("Width", "width", _width_px),
            ("left", "win_x", lambda v: int(v) // TWIPS),
            ("Top", "win_y", lambda v: int(v) // TWIPS),
        ):
            if (xlist, ikey) in ini._index:
                try:
                    opt[okey] = conv(ini.get(ikey, xlist))
                    applied.append(ikey)
                except ValueError:
                    pass
        for ikey, okey in (("OnTop", "always_on_top"), ("InDeskTop", "desktop_pin"),
                           ("Show", "show_list_on_start")):
            if (xlist, ikey) in ini._index:
                opt[okey] = _to_bool(ini.get(ikey, xlist))
                applied.append(ikey)
        if (xlist, "Skin") in ini._index:
            opt["skin"] = ini.get("Skin", xlist)
            applied.append("Skin")
        for ikey, okey in (("CityName", "weather_city"), ("ShengName", "weather_province")):
            if (xlist, ikey) in ini._index:
                opt[okey] = ini.get(ikey, xlist)
                applied.append(ikey)

    # [LastBar] 每页栏目
    if ini.has_section("LastBar"):
        pc = []
        for i in (1, 2, 3):
            v = ini.get(f"CLass{i}", "LastBar", "")
            try:
                pc.append(int(v) - 1 if v.strip() else None)
            except ValueError:
                pc.append(None)
        cfg["page_cat"] = pc
        applied.append("LastBar")

    # [Config] 运行统计
    st = cfg.setdefault("stats", {"run_count": 0, "click_count": 0})
    for ikey, okey in (("RunTimes", "run_count"), ("RunCount", "click_count")):
        if ("Config", ikey) in ini._index:
            try:
                st[okey] = int(ini.get(ikey) or 0)
                applied.append(ikey)
            except ValueError:
                pass

    return applied


def export_options(ini: ConfigIni, cfg: dict) -> None:
    """把复刻版配置写回 Config.ini（只改被映射的键）。"""
    opt = cfg.get("options", {})

    for ikey, okey in BOOL_KEYS.items():
        if okey in opt:
            _set_bool(ini, ikey, bool(opt[okey]))

    for ikey, okey in INT_KEYS.items():
        if okey in opt:
            ini.set(ikey, str(opt[okey]))

    for ikey, okey in STR_KEYS.items():
        if okey in opt:
            ini.set(ikey, str(opt[okey]))

    for ikey, okey in COLOR_KEYS.items():
        if okey in opt:
            ini.set(ikey, str(int(opt[okey])))

    mode = opt.get("browser_mode")
    if mode is not None:
        ini.set("BrowserType", {"系统默认浏览器": "0", "使用 IE": "1"}.get(mode, "2"))
    if opt.get("process_priority") is not None:
        ini.set("ProClass", PROC_CLASS_REV.get(str(opt["process_priority"]), "0"))

    # 单击/双击
    if "single_click_launch" in opt:
        _set_bool(ini, "RunOnDbClick", not bool(opt["single_click_launch"]))

    # 托盘三态 → NoAllowTray / TrayInMin / NoClose
    tray = opt.get("tray_mode")
    if tray is not None:
        _set_bool(ini, "NoAllowTray", tray == "不显示")
        _set_bool(ini, "TrayInMin", tray == "仅最小化时")
        _set_bool(ini, "NoClose", tray == "点击关闭按钮仅最小化")

    # [XList]
    xlist = "XList"
    if ini.has_section(xlist):
        if "width" in opt:
            # 与导入用同一套钳制，保证「写回 → 下次导入」宽度不变
            px = max(WIDTH_MIN_PX, min(WIDTH_MAX_PX, int(opt["width"])))
            ini.set("Width", str(px * TWIPS), xlist)
        if opt.get("win_x") is not None:
            ini.set("left", str(int(opt["win_x"]) * TWIPS), xlist)
        if opt.get("win_y") is not None:
            ini.set("Top", str(int(opt["win_y"]) * TWIPS), xlist)
        if "always_on_top" in opt:
            _set_bool(ini, "OnTop", bool(opt["always_on_top"]), xlist)
        if "desktop_pin" in opt:
            _set_bool(ini, "InDeskTop", bool(opt["desktop_pin"]), xlist)
        if "show_list_on_start" in opt:
            # 原版 [XList] Show：-1=启动时显示列表，0=启动时不显示
            _set_bool(ini, "Show", bool(opt["show_list_on_start"]), xlist)
        if opt.get("skin"):
            ini.set("Skin", str(opt["skin"]), xlist)
        for okey, ikey in (("weather_city", "CityName"), ("weather_province", "ShengName")):
            if opt.get(okey):
                ini.set(ikey, str(opt[okey]), xlist)

    # [LastBar]
    if ini.has_section("LastBar"):
        pc = cfg.get("page_cat") or []
        for i in (1, 2, 3):
            if len(pc) >= i and isinstance(pc[i - 1], int):
                ini.set(f"CLass{i}", str(pc[i - 1] + 1), "LastBar")

    # 运行统计
    st = cfg.get("stats") or {}
    if "run_count" in st:
        ini.set("RunTimes", str(int(st["run_count"])))
    if "click_count" in st:
        ini.set("RunCount", str(int(st["click_count"])))


def sync(cfg: dict, app_dir: Path) -> Path | None:
    """把当前配置回写 Config.ini（共用配置开启时调用）。返回写入路径。"""
    if not cfg.get("options", {}).get("share_config_ini", False):
        return None
    path = find_ini(app_dir)
    if path is None:
        return None
    try:
        ini = ConfigIni(path)
        export_options(ini, cfg)
        return ini.save()
    except Exception:                    # noqa: BLE001
        # Config.ini 可能被原版独占/只读，配置值也可能被手工改成非数字；
        # 共享配置只是附加功能，失败不该影响主程序。
        return None


if __name__ == "__main__":
    import json
    import sys

    p = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(r"F:\VStart\Files\Config.ini")
    ini = ConfigIni(p)
    cfg = {"options": {}, "stats": {}, "page_cat": []}
    applied = import_options(ini, cfg)
    print(f"applied {len(applied)} keys from {p}")
    for k in ("autostart", "tray_mode", "browser_mode", "width", "win_x", "win_y",
              "skin", "time_format", "list_alpha", "process_priority"):
        print(f"  {k} = {cfg['options'].get(k)!r}")
    print("  page_cat =", cfg.get("page_cat"))
    print("  stats =", cfg.get("stats"))
