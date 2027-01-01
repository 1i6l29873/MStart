# -*- coding: utf-8 -*-
"""系统链接（原版 Files\\SysLink.vss）。

原版左上角齿轮点开的就是这份「系统链接」列表：用户可以把常用的系统功能、
目录、命令放进去。文件是 GBK 文本，每行 ``名称||命令||图标``，首行为
``+系统链接``。这里负责读写，并把它转换成启动器能识别的条目。
"""
from __future__ import annotations

from pathlib import Path

import app_paths

from errlog import swallow as _swallow

HEADER = "+系统链接"

DEFAULTS = [
    {"name": "我的电脑", "target": "*explorer.exe /n,::{20D04FE0-3AEA-1069-A2D8-08002B30309D}",
     "icon": "#System\\DeskTop"},
    {"name": "我的文档", "target": "*explorer.exe /n,::{450D8FBA-AD25-11D0-98A8-0800361B1103}",
     "icon": "#System\\MyDocument"},
    {"name": "控制面板", "target": "*rundll32.exe shell32.dll,Control_RunDLL",
     "icon": "#System\\ControlPanel"},
    {"name": "命令提示符", "target": "%systempath%\\cmd.exe", "icon": "#System\\Program"},
    {"name": "任务管理器", "target": "taskmgr.exe", "icon": "#System\\TaskBar"},
    {"name": "控制面板（程序和功能）", "target": "?appwiz.cpl", "icon": "#System\\appwiz"},
    {"name": "关闭显示器", "target": "#MonitorOff", "icon": "#System\\Monitor"},
    {"name": "屏幕保护", "target": "#ScreenSavers", "icon": "#System\\ScreenSavers"},
    {"name": "休眠", "target": "#Dormancy", "icon": "#System\\Suspend"},
    {"name": "音量增加", "target": ">1+", "icon": "#System\\MMSYS"},
    {"name": "音量减少", "target": ">1-", "icon": "#System\\MMSYS"},
    {"name": "清空回收站", "target": "#EmptyRecycle", "icon": "#System\\Recycle"},
    {"name": "关闭计算机", "target": "#ShutDown", "icon": "#System\\ShutDown"},
    {"name": "重启计算机", "target": "#ReBoot", "icon": "#System\\ReBoot"},
]


def store_path() -> Path:
    return Path(app_paths.config_dir()) / "syslinks.vss"


def _decode(raw: bytes) -> str:
    for enc in ("gbk", "utf-8-sig", "utf-8"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("gbk", errors="ignore")


def parse_text(text: str) -> list[dict]:
    """解析 SysLink.vss。``+分类``行开启一个分类，条目归属到当前分类。"""
    items: list[dict] = []
    group = "系统链接"
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if not line:
            continue
        if line.startswith("+"):
            group = line[1:].strip() or group
            continue
        parts = line.split("||")
        if len(parts) < 2:
            continue
        name = parts[0].strip()
        target = parts[1].strip()
        icon = parts[2].strip() if len(parts) > 2 else ""
        if name or target:
            items.append({"name": name or target, "target": target,
                          "icon": icon, "group": group})
    return items


def groups() -> list[tuple[str, list[dict]]]:
    """按原版的分类顺序返回 ``[(分类名, [条目…]), …]``。"""
    order: list[str] = []
    bucket: dict[str, list[dict]] = {}
    for it in load():
        g = str(it.get("group") or "系统链接")
        if g not in bucket:
            order.append(g)
            bucket[g] = []
        bucket[g].append(it)
    return [(g, bucket[g]) for g in order]


def load() -> list[dict]:
    """优先读复刻版自己的配置；没有就从原版安装目录复制一份。"""
    path = store_path()
    if path.exists():
        try:
            items = parse_text(_decode(path.read_bytes()))
            if items:            # 空文件（只有分类头）视为无效，继续找原版
                return items
        except Exception as exc:
            _swallow('syslinks.load', exc)
    original = app_paths.original_dir()
    if original is not None:
        src = Path(original) / "Files" / "SysLink.vss"
        if src.exists():
            try:
                raw = src.read_bytes()
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(raw)
                return parse_text(_decode(raw))
            except Exception as exc:
                _swallow('syslinks.load', exc)
    save(DEFAULTS)
    return [dict(x) for x in DEFAULTS]


def save(items: list[dict]) -> None:
    path = store_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = [HEADER]
        last_group = HEADER[1:]
        for it in items:
            name = str(it.get("name") or "").replace("|", "｜").strip()
            target = str(it.get("target") or "").replace("|", "｜").strip()
            icon = str(it.get("icon") or "").replace("|", "｜").strip()
            if not target:
                continue
            g = str(it.get("group") or "").strip()
            if g and g != last_group:
                lines.append("+" + g)
                last_group = g
            lines.append(f"{name}||{target}||{icon}")
        path.write_bytes("\r\n".join(lines).encode("gbk", errors="replace"))
    except Exception as exc:
        _swallow('syslinks.save', exc)


def as_entry(item: dict) -> dict:
    """转成 launch_entry 可用的条目。

    命令前的 ``*``（原版「按命令行启动」写法）必须原样保留：它告诉
    launch_entry 把整串拆成 argv 再用 Popen 启动。以前这里把它剥掉了，
    于是 "explorer.exe /n,::{20D04FE0-...}" 被整串丢给 ShellExecuteW，
    文件路径里带空格必然失败——齿轮菜单里的「我的电脑/我的文档/控制面板」
    点了都没反应，就是这个原因。
    """
    target = str(item.get("target") or "").strip()
    icon = str(item.get("icon") or "").strip()
    if icon.startswith(">"):
        icon = icon[1:].strip()
    return {"name": str(item.get("name") or ""), "path": target, "icon": icon,
            "param": "", "workdir": ""}