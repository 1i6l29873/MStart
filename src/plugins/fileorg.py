# -*- coding: utf-8 -*-
"""文件分类（内置小程序）。

按「规则」把文件自动归到不同文件夹。规则可以有任意条，从上往下匹配，
第一条命中的规则决定这个文件去哪。一条规则里可以同时叠加下面这些条件
（全部满足才算命中）：

  · 文件名 —— 通配符（*.jpg、IMG_*）、包含某段文字、或用正则
  · 文件类型 —— 图片 / 视频 / 音频 / 文档 / 表格 / 演示 / 压缩包 / 程序 /
                代码 / 字体 / 电子书 / 数据库 / 其他，也可以自己填扩展名
  · 文件大小 —— 大于 / 小于 / 介于，单位 B/KB/MB/GB
  · 时间 —— 按修改时间或创建时间：最近 N 天、超过 N 天没动过、某个日期区间

去处三选一：
  · 原文件夹：在文件所在目录下建「规则名」子文件夹
  · 指定文件夹：所有文件归到指定目录下的「规则名」子文件夹
  · 平铺到指定文件夹：不再分规则子文件夹，全部丢进指定目录

另外还有：
  · 预览：先把「哪个文件 → 去哪个目录」整张表列出来，红字标冲突；
  · 撤销：每次整理都留记录（config/fileorg_history/*.json），可逐次回退；
  · 批量建文件夹：单独用，按「项目{i}」序号模板或每行一个名字批量建；
  · 规则名支持 {年} {月} {日} {年月} {类型} {主名} {扩展名} 变量。
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import tkinter as tk
from pathlib import Path
from tkinter import filedialog, messagebox, ttk

# ---------------------------------------------------------------- 配色（与批量重命名、连点器一致）

TITLE_BG = "#2b3542"
TITLE_LINE = "#4b5a6b"
PANEL_BG = "#1b232d"
LIST_BG = "#0f151d"
BTN_BG = "#37485b"
BTN_HI = "#4a6079"
BTN_GO = "#2e7d52"
BTN_UNDO = "#6b4a2e"
FG = "#e8eef5"
FG_DIM = "#9fb0c2"
WARN = "#e06c6c"
OKC = "#7bc47f"
ACC = "#5b8dd6"

W = 900
H = 790
TITLE_H = 28

# ---------------------------------------------------------------- 类型表

CLASSES: dict[str, str] = {
    "图片": "jpg jpeg png gif bmp webp tif tiff heic ico svg raw cr2 nef arw",
    "视频": "mp4 mkv avi mov wmv flv rmvb m4v ts mpg mpeg webm 3gp",
    "音频": "mp3 wav flac ape aac ogg m4a wma mid midi",
    "文档": "pdf doc docx txt rtf md odt wps",
    "表格": "xls xlsx csv ods et",
    "演示": "ppt pptx odp dps pps ppsx",
    "压缩包": "zip rar 7z tar gz bz2 xz iso cab",
    "程序": "exe msi bat cmd com scr lnk",
    "代码": "py js ts java c cpp h hpp cs go rs php html css json xml yml yaml sql sh ps1",
    "字体": "ttf otf ttc fon",
    "电子书": "epub mobi azw azw3 chm djvu",
    "数据库": "db sqlite sqlite3 mdb accdb dbf",
}
CLASS_NAMES = list(CLASSES.keys())
EXT_TO_CLASS: dict[str, str] = {}
for _c, _exts in CLASSES.items():
    for _e in _exts.split():
        EXT_TO_CLASS[_e] = _c

SIZE_UNITS = ("B", "KB", "MB", "GB")
TIME_FIELDS = ("修改时间", "创建时间")
TIME_MODES = ("不限", "最近 N 天内", "超过 N 天没动过", "某个日期区间")
NAME_MODES = ("通配符", "包含文字", "正则表达式")
CONFLICTS = ("自动改名", "跳过已有", "直接覆盖")
DEST_MODES = (("same", "原文件夹"), ("root", "指定文件夹"), ("flat", "平铺到指定文件夹"))

# 傻瓜化：常用写法点击就填
PATTERN_SAMPLES = [
    ("*.jpg", "所有 jpg（通配符）"),
    ("*.pdf", "所有 pdf"),
    ("IMG_*", "以 IMG_ 开头的照片"),
    ("*截图*", "名字里带「截图」的"),
    ("~$*", "Office 临时文件（可删）"),
    ("^\\d{8}_", "以 8 位日期开头（正则）"),
    ("(新年|春节|中秋)", "名字含这些词之一（正则）"),
    ("\\d{4}年", "带「2026年」这种写法（正则）"),
]

RULE_DEFAULT = {
    "on": True,
    "name": "图片",
    "mode": "通配符",
    "pattern": "",
    "classes": [],
    "exts": "",
    "size_mode": "不限",
    "size_a": "",
    "size_b": "",
    "size_unit": "MB",
    "time_field": "修改时间",
    "time_mode": "不限",
    "time_days": "",
    "date_a": "",
    "date_b": "",
}

VAR_HELP = ("规则名可以直接用变量：{年} {月} {日} {年月} {类型} {主名} {扩展名}\n"
            "例：{类型}文件  →  图片文件；{年月}备份  →  2026-12备份")


# ---------------------------------------------------------------- 配置 / 记录

def _base_dir() -> Path:
    try:
        here = Path(__file__).resolve().parent.parent
        if str(here) not in sys.path:
            sys.path.insert(0, str(here))
        import app_paths
        return Path(app_paths.config_dir())
    except Exception:
        return Path.home() / "VStartClone"


def _cfg_path() -> Path:
    return _base_dir() / "fileorg.json"


def _hist_dir() -> Path:
    return _base_dir() / "fileorg_history"


def load_cfg() -> dict:
    cfg = {"roots": [], "recursive": False, "want": "文件", "rules": [dict(RULE_DEFAULT)],
           "dest_mode": "same", "dest_root": "", "add_ym": False,
           "conflict": "自动改名", "action": "移动"}
    try:
        data = json.loads(_cfg_path().read_text(encoding="utf-8"))
    except Exception:
        return cfg
    for k in ("roots", "recursive", "want", "dest_mode", "dest_root", "add_ym",
              "conflict", "action"):
        if k in data:
            cfg[k] = data[k]
    rules = data.get("rules")
    if isinstance(rules, list) and rules:
        out = []
        for r in rules:
            d = dict(RULE_DEFAULT)
            if isinstance(r, dict):
                d.update({k: r[k] for k in RULE_DEFAULT if k in r})
            out.append(d)
        cfg["rules"] = out
    return cfg


def save_cfg(cfg: dict) -> None:
    try:
        p = _cfg_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    except Exception:
        pass


# ---------------------------------------------------------------- 小工具

def fmt_size(n: float) -> str:
    n = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return "%.1f TB" % n


def parse_size(text: str, unit: str) -> float | None:
    try:
        v = float(str(text).strip().replace(",", ""))
    except Exception:
        return None
    if v < 0:
        return None
    return v * {"B": 1, "KB": 1024, "MB": 1024 ** 2, "GB": 1024 ** 3}.get(unit, 1)


def parse_date(text: str) -> float | None:
    t = str(text).strip()
    if not t:
        return None
    t = t.replace("/", "-").replace(".", "-")
    m = re.match(r"^(\d{4})-(\d{1,2})-(\d{1,2})$", t)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        try:
            return time.mktime((y, mo, d, 0, 0, 0, 0, 0, -1))
        except Exception:
            return None
    m = re.match(r"^(\d{4})(\d{2})(\d{2})$", t)
    if m:
        y, mo, d = (int(x) for x in m.groups())
        try:
            return time.mktime((y, mo, d, 0, 0, 0, 0, 0, -1))
        except Exception:
            return None
    return None


def ext_of(p: Path) -> str:
    return p.suffix.lower().lstrip(".")


def class_of(p: Path) -> str:
    return EXT_TO_CLASS.get(ext_of(p), "其他")


def is_hidden(p: Path) -> bool:
    if p.name.startswith("."):
        return True
    try:
        attrs = p.stat().st_file_attributes  # type: ignore[attr-defined]
        return bool(attrs & 2)  # FILE_ATTRIBUTE_HIDDEN
    except Exception:
        return False


def file_time(p: Path, field: str) -> float:
    st = p.stat()
    return st.st_ctime if field == "创建时间" else st.st_mtime


def wildcard_to_regex(pat: str) -> str:
    buf = []
    for ch in pat:
        if ch == "*":
            buf.append(".*")
        elif ch == "?":
            buf.append(".")
        else:
            buf.append(re.escape(ch))
    return "^" + "".join(buf) + "$"


def regex_error(pat: str) -> str | None:
    """返回中文错误提示；没问题返回 None。"""
    try:
        re.compile(pat)
        return None
    except re.error as exc:
        msg = str(exc)
        hint = ""
        if "bad escape" in msg or "incomplete escape" in msg:
            hint = "（反斜杠要写两个：\\d 写成 \\\\d 在本框里其实是输入 \\d）"
        elif "missing ), unterminated" in msg:
            hint = "（括号没有配对）"
        elif "nothing to repeat" in msg:
            hint = "（* 或 + 前面缺少内容）"
        return "正则写法有误：%s%s" % (msg, hint)


def compile_rule(rule: dict) -> re.Pattern | None:
    """把规则的「文件名」条件编译成正则；返回 None 表示不限文件名。"""
    pat = str(rule.get("pattern") or "").strip()
    if not pat:
        return None
    mode = rule.get("mode", "通配符")
    if mode == "包含文字":
        return re.compile(re.escape(pat), re.I)
    if mode == "正则表达式":
        try:
            return re.compile(pat, re.I)
        except re.error:
            return None
    return re.compile(wildcard_to_regex(pat), re.I)


def name_matched(rule: dict, path: Path) -> bool:
    pat = str(rule.get("pattern") or "").strip()
    if not pat:
        return True
    name = path.name
    mode = rule.get("mode", "通配符")
    if mode == "包含文字":
        return pat.lower() in name.lower()
    if mode == "正则表达式":
        try:
            return re.search(pat, name, re.I) is not None
        except re.error:
            return False
    return re.match(wildcard_to_regex(pat), name, re.I) is not None


def type_matched(rule: dict, path: Path) -> bool:
    cls = rule.get("classes") or []
    exts = [e.strip().lstrip(".").lower()
            for e in re.split(r"[,，;；\s]+", str(rule.get("exts") or "")) if e.strip()]
    # 文件夹没有扩展名：写了类型/扩展名的规则只针对文件，不能拿它套文件夹
    try:
        if path.is_dir():
            return not (cls or exts)
    except OSError:
        pass
    if not (cls or exts):
        # 没写类型/扩展名 = 不限定类型，只靠文件名条件
        return True
    e = ext_of(path)
    if e and e in exts:
        return True
    return class_of(path) in cls


def size_matched(rule: dict, path: Path) -> bool:
    mode = rule.get("size_mode", "不限")
    if mode == "不限":
        return True
    # 文件夹大小要递归统计，代价高且没意义：设了大小条件的规则不套文件夹
    try:
        if path.is_dir():
            return False
    except OSError:
        pass
    unit = rule.get("size_unit", "MB")
    try:
        size = path.stat().st_size
    except OSError:
        return False
    a = parse_size(rule.get("size_a", ""), unit)
    b = parse_size(rule.get("size_b", ""), unit)
    # 选了大小条件却没填数值（或填错）：当成"不匹配"，不能静默通吃全部文件
    if a is None:
        return False
    if mode == "大于":
        return size > a
    if mode == "小于":
        return size < a
    if mode == "介于":
        if b is None:
            return False
        lo, hi = min(a, b), max(a, b)
        return lo <= size <= hi
    return False


def time_matched(rule: dict, path: Path) -> bool:
    mode = rule.get("time_mode", "不限")
    if mode == "不限":
        return True
    try:
        t = file_time(path, rule.get("time_field", "修改时间"))
    except OSError:
        return False
    now = time.time()
    if mode in ("最近 N 天内", "超过 N 天没动过"):
        try:
            days = float(str(rule.get("time_days", "")).strip())
        except Exception:
            # 天数没填/填错：这条条件不成立，别让它把什么都收进来
            return False
        edge = now - days * 86400
        return t >= edge if mode == "最近 N 天内" else t < edge
    if mode == "某个日期区间":
        a = parse_date(rule.get("date_a", ""))
        b = parse_date(rule.get("date_b", ""))
        if a is None and b is None:
            return False
        if a is not None and t < a:
            return False
        if b is not None and t > b + 86399:
            return False
        return True
    return False


def rule_has_name_cond(rule: dict) -> bool:
    return bool(str(rule.get("pattern") or "").strip())


def rule_is_unconditional(rule: dict) -> bool:
    """一条条件都没设的规则，什么都能收（含文件夹）。"""
    return (not rule_has_name_cond(rule)
            and not (rule.get("classes") or [])
            and not str(rule.get("exts") or "").strip()
            and rule.get("size_mode", "不限") == "不限"
            and rule.get("time_mode", "不限") == "不限")


def rule_matches(rule: dict, path: Path) -> bool:
    try:
        is_dir = path.is_dir()
    except OSError:
        is_dir = False
    if is_dir:
        # 文件夹：只看名字条件；一条条件都没设的规则才通吃
        if not rule_has_name_cond(rule) and not rule_is_unconditional(rule):
            return False
        return name_matched(rule, path)
    return (name_matched(rule, path) and type_matched(rule, path)
            and size_matched(rule, path) and time_matched(rule, path))


def expand_name(tpl: str, path: Path) -> str:
    t = time.localtime()
    try:
        t = time.localtime(file_time(path, "修改时间"))
    except Exception:
        pass
    stem = path.stem
    rep = {
        "{年}": time.strftime("%Y", t), "{月}": time.strftime("%m", t),
        "{日}": time.strftime("%d", t), "{年月}": time.strftime("%Y-%m", t),
        "{类型}": class_of(path), "{主名}": stem, "{扩展名}": ext_of(path),
    }
    out = str(tpl)
    for k, v in rep.items():
        out = out.replace(k, v)
    # 去掉 Windows 不允许的字符
    out = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", out).strip().strip(".")
    return out or "未命名"


def rule_summary(rule: dict) -> str:
    parts = []
    pat = str(rule.get("pattern") or "").strip()
    if pat:
        mode = rule.get("mode", "通配符")
        short = {"通配符": "", "包含文字": "含 ", "正则表达式": "正则 "}[mode]
        parts.append(short + pat)
    cls = rule.get("classes") or []
    if cls:
        parts.append("类型:" + "/".join(cls[:3]) + ("…" if len(cls) > 3 else ""))
    exts = str(rule.get("exts") or "").strip()
    if exts:
        parts.append("扩展名:" + exts)
    if rule.get("size_mode", "不限") != "不限":
        u = rule.get("size_unit", "MB")
        if rule["size_mode"] == "介于":
            parts.append("大小 %s~%s %s" % (rule.get("size_a"), rule.get("size_b"), u))
        else:
            parts.append("大小%s%s %s" % (rule["size_mode"], rule.get("size_a"), u))
    if rule.get("time_mode", "不限") != "不限":
        f = "改" if rule.get("time_field") == "修改时间" else "建"
        m = rule["time_mode"]
        if m == "某个日期区间":
            parts.append("%s时间 %s~%s" % (f, rule.get("date_a") or "…", rule.get("date_b") or "…"))
        else:
            parts.append("%s时间 %s %s天" % (f, m, rule.get("time_days")))
    return " 且 ".join(parts) if parts else "（全部文件）"


# ---------------------------------------------------------------- 扫描 / 计划 / 执行

def scan_files(roots: list[str], recursive: bool, exclude: list[str] | None = None,
               want: str = "文件", out_names: list[str] | None = None) -> list[Path]:
    """扫描待整理对象。

    want: "文件" 只收文件；"文件夹" 只收各根目录下的第一层子文件夹
    （不再往下钻，否则父文件夹被移走后子文件夹会消失）；"两者" 都收。

    exclude: 不该被当成输入的目录（通常是"指定文件夹"那个目标目录）。
    out_names: 目标目录下由规则生成的输出文件夹名。只有当要扫的目录本身就落在
    exclude 里面时才会用到——这种情形下不能把整棵 exclude 剪掉（否则连输入目录
    一起剪没了，扫出 0 个），改成只跳过目标目录里那几个输出文件夹。
    """
    out: list[Path] = []
    ex_raw = [os.path.normpath(str(Path(x))).lower()
              for x in (exclude or []) if str(x).strip()]
    outs = {os.path.normpath(str(n)).split(os.sep)[0].strip().lower()
            for n in (out_names or []) if str(n).strip()}
    outs.discard("")
    want_file = want in ("文件", "两者")
    want_dir = want in ("文件夹", "两者")
    for r in roots:
        try:
            p = Path(r)
            if not p.is_dir():
                continue
            plow = os.path.normpath(str(p)).lower()
            # 扫描根在排除目录里（或就是它）：不能整棵排除，改为只跳过输出文件夹
            inside = any(plow == e or plow.startswith(e + os.sep) for e in ex_raw)
            ex = [] if inside else ex_raw
            if want_file:
                it = p.rglob("*") if recursive else p.glob("*")
                for f in it:
                    if not f.is_file() or is_hidden(f):
                        continue
                    low = str(f).lower()
                    if any(low.startswith(e + os.sep) or low.startswith(e + "/") for e in ex):
                        continue
                    if inside and outs:
                        try:
                            rel = str(f.relative_to(p)).lower()
                        except ValueError:
                            continue
                        first = rel.split(os.sep)[0].split("/")[0]
                        if first in outs:
                            continue
                    out.append(f)
            if want_dir:
                for d in p.glob("*"):
                    try:
                        if not d.is_dir() or is_hidden(d):
                            continue
                    except OSError:
                        continue
                    low = str(d).lower()
                    if any(low == e or low.startswith(e + os.sep) or low.startswith(e + "/")
                           for e in ex):
                        continue
                    if inside and outs and d.name.lower() in outs:
                        continue
                    out.append(d)
        except Exception:
            continue
    out.sort(key=lambda x: (str(x.parent).lower(), x.name.lower()))
    return out


def build_plan(files: list[Path], rules: list[dict], dest_mode: str,
               dest_root: str, add_ym: bool) -> list[dict]:
    plan: list[dict] = []
    active = [r for r in rules if r.get("on")]
    for f in files:
        hit = None
        for r in active:
            if rule_matches(r, f):
                hit = r
                break
        if hit is None:
            plan.append({"src": str(f), "dst": "", "state": "未匹配", "rule": ""})
            continue
        # 归到文件夹留空 = 不建分类文件夹，直接放进目标目录
        nm = str(hit.get("name") or "").strip()
        folder = expand_name(nm, f) if nm else ""
        if dest_mode == "same":
            base = f.parent
        elif dest_mode == "root":
            base = Path(dest_root) if str(dest_root).strip() else f.parent
        else:  # flat
            base = Path(dest_root) if str(dest_root).strip() else f.parent
            folder = ""
        if add_ym and folder:
            folder = os.path.join(folder, time.strftime("%Y-%m"))
        dst = base / folder / f.name if folder else base / f.name
        state = "待整理"
        if str(dst).lower() == str(f).lower():
            state = "已就位"
        elif dst.exists():
            state = "同名已存在"
        plan.append({"src": str(f), "dst": str(dst), "state": state,
                     "rule": hit.get("name", "")})
    return plan


def _unique_target(dst: Path) -> Path:
    if not dst.exists():
        return dst
    stem, suf, parent = dst.stem, dst.suffix, dst.parent
    i = 2
    while True:
        cand = parent / ("%s (%d)%s" % (stem, i, suf))
        if not cand.exists():
            return cand
        i += 1


def execute_plan(plan: list[dict], action: str, conflict: str,
                 progress=None) -> tuple[int, list[str], list[dict]]:
    done: list[dict] = []
    errors: list[str] = []
    ok = 0
    total = len([p for p in plan if p["state"] in ("待整理", "同名已存在")])
    idx = 0
    for item in plan:
        if item["state"] not in ("待整理", "同名已存在"):
            continue
        idx += 1
        if progress:
            try:
                progress(idx, total, item["src"])
            except Exception:
                pass
        src = Path(item["src"])
        dst = Path(item["dst"])
        try:
            if not src.exists():
                errors.append("%s：源文件已不在" % src.name)
                continue
            if dst.exists():
                if conflict == "跳过已有":
                    errors.append("%s：目标已存在，已跳过" % src.name)
                    continue
                if conflict == "自动改名":
                    dst = _unique_target(dst)
                # 直接覆盖：往下走，move 会覆盖
            dst.parent.mkdir(parents=True, exist_ok=True)
            if action == "复制":
                shutil.copy2(str(src), str(dst))
            else:
                if dst.exists():
                    try:
                        os.remove(str(dst))
                    except OSError:
                        pass
                shutil.move(str(src), str(dst))
            done.append({"src": str(src), "dst": str(dst), "action": action})
            ok += 1
        except Exception as exc:
            errors.append("%s：%s" % (src.name, exc))
    return ok, errors, done


def save_history(done: list[dict], action: str) -> Path | None:
    if not done:
        return None
    try:
        d = _hist_dir()
        d.mkdir(parents=True, exist_ok=True)
        name = time.strftime("%Y%m%d_%H%M%S") + "_%03d.json" % (int(time.time() * 1000) % 1000)
        p = d / name
        p.write_text(json.dumps({"time": time.strftime("%Y-%m-%d %H:%M:%S"),
                                 "action": action, "items": done},
                                ensure_ascii=False, indent=1), encoding="utf-8")
        return p
    except Exception:
        return None


def list_history() -> list[Path]:
    try:
        d = _hist_dir()
        if not d.is_dir():
            return []
        return sorted(d.glob("*.json"), reverse=True)
    except Exception:
        return []


def undo_last() -> tuple[int, list[str], str]:
    """回退最近一次整理；返回（成功数, 错误, 记录时间）。"""
    hist = list_history()
    if not hist:
        return 0, [], ""
    p = hist[0]
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except Exception as exc:
        return 0, ["记录读不出来：%s" % exc], ""
    items = data.get("items") or []
    ok = 0
    errors: list[str] = []
    dirs: set[str] = set()
    for it in reversed(items):
        src, dst = Path(it.get("src", "")), Path(it.get("dst", ""))
        try:
            if not dst.exists():
                errors.append("%s：已不在原处" % dst.name)
                continue
            if src.exists():
                errors.append("%s：原来位置已有同名文件，跳过" % src.name)
                continue
            src.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(dst), str(src))
            ok += 1
            dirs.add(str(dst.parent))
        except Exception as exc:
            errors.append("%s：%s" % (dst.name, exc))
    # 清掉本次建出来的空目录（只清空的，不动有东西的）
    for d in sorted(dirs, key=len, reverse=True):
        try:
            dd = Path(d)
            while dd.is_dir() and not any(dd.iterdir()):
                parent = dd.parent
                dd.rmdir()
                dd = parent
        except Exception:
            pass
    try:
        p.unlink()
    except Exception:
        pass
    return ok, errors, data.get("time", "")


def batch_make_dirs(parent: str, names: list[str]) -> tuple[int, list[str]]:
    ok = 0
    errors: list[str] = []
    base = Path(parent)
    if not str(parent).strip():
        return 0, ["没有选择父目录"]
    try:
        base.mkdir(parents=True, exist_ok=True)
    except Exception as exc:
        return 0, ["建不了父目录：%s" % exc]
    for n in names:
        nm = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", str(n)).strip().strip(".")
        if not nm:
            continue
        d = base / nm
        try:
            if d.exists():
                errors.append("%s：已存在" % nm)
                continue
            d.mkdir()
            ok += 1
        except Exception as exc:
            errors.append("%s：%s" % (nm, exc))
    return ok, errors

# ---------------------------------------------------------------- 通用小控件

def _dark_combo_style(root: tk.Misc) -> ttk.Style:
    st = ttk.Style(root)
    try:
        st.theme_use("clam")
    except Exception:
        pass
    st.configure("VST.Treeview", background=LIST_BG, fieldbackground=LIST_BG,
                 foreground=FG, rowheight=21, borderwidth=0,
                 font=("Microsoft YaHei UI", 9))
    st.configure("VST.Treeview.Heading", background=BTN_BG, foreground=FG,
                 relief="flat", font=("Microsoft YaHei UI", 9, "bold"))
    st.map("VST.Treeview", background=[("selected", "#2e5a86")],
           foreground=[("selected", "#ffffff")])
    st.map("VST.Treeview.Heading", background=[("active", BTN_HI)])
    try:
        st.layout("VST.Treeview", [("VST.Treeview.treearea", {"sticky": "nswe"})])
    except Exception:
        pass
    st.configure("VST.TCombobox", fieldbackground=LIST_BG, background=BTN_BG,
                 foreground=FG, arrowcolor=FG, borderwidth=0)
    st.map("VST.TCombobox", fieldbackground=[("readonly", LIST_BG)],
           foreground=[("readonly", FG)])
    try:
        root.option_add("*TCombobox*Listbox.background", LIST_BG)
        root.option_add("*TCombobox*Listbox.foreground", FG)
        root.option_add("*TCombobox*Listbox.selectBackground", "#2e5a86")
        root.option_add("*TCombobox*Listbox.selectForeground", "#ffffff")
        root.option_add("*TCombobox*Listbox.font", ("Microsoft YaHei UI", 9))
    except Exception:
        pass
    st.configure("VST.Horizontal.TProgressbar", background=BTN_GO,
                 troughcolor=LIST_BG, borderwidth=0, thickness=6)
    return st


def mkbtn(parent, text, cmd, bg=BTN_BG, width=9, side="left"):
    b = tk.Button(parent, text=text, command=cmd, bg=bg, fg=FG,
                  activebackground=BTN_HI, activeforeground=FG,
                  relief="flat", bd=0, highlightthickness=0, width=width,
                  font=("Microsoft YaHei UI", 9), cursor="hand2")
    b.pack(side=side, padx=(0, 6))
    return b


def mkentry(parent, var, width=18):
    return tk.Entry(parent, textvariable=var, width=width, bg="#141c26", fg=FG,
                    insertbackground=FG, relief="flat", bd=0,
                    highlightthickness=1, highlightbackground="#2b3947",
                    highlightcolor=ACC,
                    font=("Microsoft YaHei UI", 9))


def lbl(parent, text, fg=FG_DIM, size=9):
    return tk.Label(parent, text=text, bg=PANEL_BG, fg=fg, anchor="w",
                    font=("Microsoft YaHei UI", size))


# ---------------------------------------------------------------- 同名冲突对话框

class ConflictDialog(tk.Toplevel):
    """执行前发现目标位置已有同名文件，只问一次：覆盖 / 自动改名 / 跳过。"""

    def __init__(self, master, items: list[dict], default: str = "自动改名"):
        super().__init__(master)
        self.title("有同名文件")
        self.configure(bg=PANEL_BG)
        self.resizable(False, False)
        self.transient(master)
        self.result: str | None = None
        self.v = tk.StringVar(value=default if default in CONFLICTS else "自动改名")

        wrap = tk.Frame(self, bg=PANEL_BG)
        wrap.pack(fill="both", expand=True, padx=14, pady=12)

        tk.Label(wrap, text="有 %d 个文件，目标位置已经存在同名文件：" % len(items),
                 bg=PANEL_BG, fg="#e0b060", anchor="w",
                 font=("Microsoft YaHei UI", 9, "bold")).pack(fill="x")

        box = tk.Frame(wrap, bg=LIST_BG)
        box.pack(fill="x", pady=(6, 10))
        show = items[:8]
        for it in show:
            tk.Label(box, text=Path(it["dst"]).name, bg=LIST_BG, fg=FG, anchor="w",
                     font=("Microsoft YaHei UI", 8)).pack(fill="x", padx=8, pady=1)
        if len(items) > len(show):
            tk.Label(box, text="…还有 %d 个" % (len(items) - len(show)), bg=LIST_BG,
                     fg=FG_DIM, anchor="w",
                     font=("Microsoft YaHei UI", 8)).pack(fill="x", padx=8, pady=1)

        for val, txt in (
            ("直接覆盖", "直接覆盖：删掉目标里的同名文件，用这次的替换"),
            ("自动改名", "自动改名：新的叫「名字 (2)」，两边都保留"),
            ("跳过已有", "跳过：目标已有就放过这个文件，新文件留在原处"),
        ):
            tk.Radiobutton(wrap, text=txt, variable=self.v, value=val, bg=PANEL_BG,
                           fg=FG, selectcolor=LIST_BG, activebackground=PANEL_BG,
                           activeforeground=FG, bd=0, highlightthickness=0, anchor="w",
                           font=("Microsoft YaHei UI", 9)).pack(fill="x")

        row = tk.Frame(wrap, bg=PANEL_BG)
        row.pack(fill="x", pady=(12, 0))
        mkbtn(row, "确定", self.on_ok, bg="#3d5a7a", width=8, side="right").pack(side="right")
        mkbtn(row, "取消", self.destroy, width=8, side="right").pack(side="right", padx=8)

        self.bind("<Return>", lambda e: self.on_ok())
        self.bind("<Escape>", lambda e: self.destroy())
        # 摆在屏幕正中
        self.update_idletasks()
        w, h = self.winfo_reqwidth(), self.winfo_reqheight()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        self.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - h) // 2)))
        self.lift()
        try:
            self.grab_set()
        except tk.TclError:
            pass

    def on_ok(self):
        self.result = self.v.get()
        self.destroy()


# ---------------------------------------------------------------- 规则编辑对话框

class RuleDialog(tk.Toplevel):
    def __init__(self, master, rule: dict, is_new: bool):
        super().__init__(master)
        self.title("规则" if not is_new else "新建规则")
        self.configure(bg=PANEL_BG)
        self.resizable(False, False)
        self.result = None
        self.transient(master)
        _dark_combo_style(self)

        self.v_name = tk.StringVar(value=str(rule.get("name", "图片")))
        self.v_mode = tk.StringVar(value=rule.get("mode", "通配符"))
        self.v_pattern = tk.StringVar(value=str(rule.get("pattern", "")))
        self.v_exts = tk.StringVar(value=str(rule.get("exts", "")))
        self.v_size_mode = tk.StringVar(value=rule.get("size_mode", "不限"))
        self.v_size_a = tk.StringVar(value=str(rule.get("size_a", "")))
        self.v_size_b = tk.StringVar(value=str(rule.get("size_b", "")))
        self.v_size_unit = tk.StringVar(value=rule.get("size_unit", "MB"))
        self.v_tfield = tk.StringVar(value=rule.get("time_field", "修改时间"))
        self.v_tmode = tk.StringVar(value=rule.get("time_mode", "不限"))
        self.v_days = tk.StringVar(value=str(rule.get("time_days", "")))
        self.v_date_a = tk.StringVar(value=str(rule.get("date_a", "")))
        self.v_date_b = tk.StringVar(value=str(rule.get("date_b", "")))
        self.v_test = tk.StringVar(value="")
        self.class_vars: dict[str, tk.BooleanVar] = {
            c: tk.BooleanVar(value=c in (rule.get("classes") or [])) for c in CLASS_NAMES}

        pad = 12
        wrap = tk.Frame(self, bg=PANEL_BG)
        wrap.pack(fill="both", expand=True, padx=pad, pady=pad)

        # --- 目标文件夹名
        r0 = tk.Frame(wrap, bg=PANEL_BG)
        r0.pack(fill="x")
        lbl(r0, "归到文件夹：").pack(side="left")
        mkentry(r0, self.v_name, 26).pack(side="left")
        tk.Label(r0, text="（留空 = 不建子文件夹，直接放进目标目录；{年}{月}{日}{年月}{类型}{主名}{扩展名} 可用）",
                 bg=PANEL_BG, fg=ACC, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        # --- 文件名条件
        box1 = tk.Frame(wrap, bg=PANEL_BG)
        box1.pack(fill="x", pady=(10, 0))
        lbl(box1, "文件名条件：").pack(side="left")
        cb = ttk.Combobox(box1, textvariable=self.v_mode, values=NAME_MODES,
                          width=11, state="readonly", style="VST.TCombobox",
                          font=("Microsoft YaHei UI", 9))
        cb.pack(side="left", padx=(0, 6))
        e = mkentry(box1, self.v_pattern, 28)
        e.pack(side="left")
        e.bind("<KeyRelease>", lambda _e: self.refresh_hint())
        cb.bind("<<ComboboxSelected>>", lambda _e: self.refresh_hint())

        box2 = tk.Frame(wrap, bg=PANEL_BG)
        box2.pack(fill="x", pady=(6, 0))
        lbl(box2, "常用写法").grid(row=0, column=0, rowspan=3, sticky="nw")
        for idx, (pat, desc) in enumerate(PATTERN_SAMPLES[:4]):
            tk.Button(box2, text=desc, bg=BTN_BG, fg=FG, relief="flat", bd=0,
                      activebackground=BTN_HI, activeforeground=FG, cursor="hand2",
                      font=("Microsoft YaHei UI", 8),
                      command=lambda p=pat: self.use_sample(p)).grid(
                row=idx // 2, column=1 + idx % 2, sticky="w", padx=(0, 6), pady=2)
        lbl(box2, "正则写法").grid(row=3, column=0, sticky="w", pady=(6, 0))
        for idx, (pat, desc) in enumerate(PATTERN_SAMPLES[4:]):
            tk.Button(box2, text=desc, bg=BTN_BG, fg=FG, relief="flat", bd=0,
                      activebackground=BTN_HI, activeforeground=FG, cursor="hand2",
                      font=("Microsoft YaHei UI", 8),
                      command=lambda p=pat: self.use_sample(p, "正则表达式")).grid(
                row=3 + idx // 2, column=1 + idx % 2, sticky="w", padx=(0, 6), pady=2)

        # 提示 + 测试
        self.hint = tk.Label(wrap, text="", bg=PANEL_BG, fg=FG_DIM, anchor="w",
                             justify="left", wraplength=580,
                             font=("Microsoft YaHei UI", 8))
        self.hint.pack(fill="x", pady=(6, 0))

        box3 = tk.Frame(wrap, bg=PANEL_BG)
        box3.pack(fill="x", pady=(6, 0))
        lbl(box3, "试一试：").pack(side="left")
        te = mkentry(box3, self.v_test, 30)
        te.pack(side="left")
        te.bind("<KeyRelease>", lambda _e: self.test_name())
        self.test_lbl = tk.Label(box3, text="", bg=PANEL_BG, fg=FG_DIM,
                                 font=("Microsoft YaHei UI", 9))
        self.test_lbl.pack(side="left", padx=8)

        # --- 类型
        tb = tk.Frame(wrap, bg=PANEL_BG)
        tb.pack(fill="x", pady=(10, 0))
        lbl(tb, "文件类型（不勾＝不限）：").pack(anchor="w")
        grid = tk.Frame(wrap, bg=PANEL_BG)
        grid.pack(fill="x", pady=(2, 0))
        for i, c in enumerate(CLASS_NAMES):
            tk.Checkbutton(grid, text=c, variable=self.class_vars[c], bg=PANEL_BG,
                           fg=FG, selectcolor=LIST_BG, activebackground=PANEL_BG,
                           activeforeground=FG, bd=0, highlightthickness=0,
                           font=("Microsoft YaHei UI", 8)).grid(
                row=i // 6, column=i % 6, sticky="w", padx=(0, 8))
        ex = tk.Frame(wrap, bg=PANEL_BG)
        ex.pack(fill="x", pady=(4, 0))
        lbl(ex, "额外扩展名：").pack(side="left")
        mkentry(ex, self.v_exts, 26).pack(side="left")
        tk.Label(ex, text="（逗号分隔，如 psd,ai）", bg=PANEL_BG, fg=ACC,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        # --- 大小
        sb = tk.Frame(wrap, bg=PANEL_BG)
        sb.pack(fill="x", pady=(10, 0))
        lbl(sb, "文件大小：").pack(side="left")
        ttk.Combobox(sb, textvariable=self.v_size_mode, values=("不限", "大于", "小于", "介于"),
                     width=6, state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 6))
        mkentry(sb, self.v_size_a, 8).pack(side="left")
        tk.Label(sb, text="~", bg=PANEL_BG, fg=FG_DIM).pack(side="left", padx=4)
        mkentry(sb, self.v_size_b, 8).pack(side="left")
        ttk.Combobox(sb, textvariable=self.v_size_unit, values=SIZE_UNITS, width=4,
                     state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 9)).pack(side="left", padx=6)

        # --- 时间
        tmb = tk.Frame(wrap, bg=PANEL_BG)
        tmb.pack(fill="x", pady=(10, 0))
        lbl(tmb, "时间条件：").pack(side="left")
        ttk.Combobox(tmb, textvariable=self.v_tfield, values=TIME_FIELDS, width=8,
                     state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 6))
        ttk.Combobox(tmb, textvariable=self.v_tmode, values=TIME_MODES, width=13,
                     state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 6))
        mkentry(tmb, self.v_days, 6).pack(side="left")
        tk.Label(tmb, text="天", bg=PANEL_BG, fg=FG_DIM).pack(side="left", padx=(2, 10))
        mkentry(tmb, self.v_date_a, 10).pack(side="left")
        tk.Label(tmb, text="~", bg=PANEL_BG, fg=FG_DIM).pack(side="left", padx=4)
        mkentry(tmb, self.v_date_b, 10).pack(side="left")
        tk.Label(tmb, text="（日期写 2026-12-14）", bg=PANEL_BG, fg=ACC,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        # --- 底部按钮
        foot = tk.Frame(wrap, bg=PANEL_BG)
        foot.pack(fill="x", pady=(14, 4))
        mkbtn(foot, "确定", self.on_ok, bg=BTN_GO, width=10, side="right")
        mkbtn(foot, "取消", self.destroy, bg=BTN_BG, width=10, side="right")

        self.refresh_hint()
        # 尺寸按内容算，保证不被裁；并居中在父窗口偏上
        self.update_idletasks()
        w = max(self.winfo_reqwidth(), 660)
        h = self.winfo_reqheight()
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(w, sw - 60)
        h = min(h, sh - 120)
        x = max(20, min(master.winfo_rootx() + 60, sw - w - 20))
        y = max(20, min(master.winfo_rooty() + 40, sh - h - 70))
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.lift()
        self.after(120, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            pass

    # ---------------- 交互

    def use_sample(self, pat: str, mode: str | None = None):
        if mode:
            self.v_mode.set(mode)
        self.v_pattern.set(pat)
        self.refresh_hint()

    def refresh_hint(self):
        mode = self.v_mode.get()
        pat = self.v_pattern.get().strip()
        if not pat:
            self.hint.config(fg=FG_DIM,
                             text="文件名条件留空＝不限文件名。三种写法：\n"
                                  "  · 通配符：* 代表任意多个字，? 代表一个字。例：*.jpg、IMG_*、第?章\n"
                                  "  · 包含文字：文件名里出现这段字就算。例：截图\n"
                                  "  · 正则表达式：给熟练的人用，写错会变红提示。")
        elif mode == "通配符":
            self.hint.config(fg=FG_DIM, text="通配符：* = 任意多个字符，? = 一个字符。"
                                             "例子 *.jpg 表示所有 jpg 文件。")
        elif mode == "包含文字":
            self.hint.config(fg=FG_DIM, text="包含文字：文件名里出现「%s」就算命中（不分大小写）。" % pat)
        else:
            err = regex_error(pat)
            if err:
                self.hint.config(fg=WARN, text=err)
            else:
                self.hint.config(fg=OKC, text="正则写法没问题。提示：正则里 . 表示任意一个字符，"
                                              "如果只想匹配真正的点，写成 \\.")
        self.test_name()

    def test_name(self):
        name = self.v_test.get().strip()
        if not name:
            self.test_lbl.config(text="", fg=FG_DIM)
            return
        rule = self.collect()
        fake = Path("X:/虚拟/" + name)
        m = name_matched(rule, fake)
        if m:
            self.test_lbl.config(text="✓ 会命中", fg=OKC)
        else:
            self.test_lbl.config(text="✗ 不命中", fg=WARN)

    def collect(self) -> dict:
        r = dict(RULE_DEFAULT)
        r.update({
            "name": self.v_name.get().strip(),
            "mode": self.v_mode.get(),
            "pattern": self.v_pattern.get().strip(),
            "classes": [c for c, v in self.class_vars.items() if v.get()],
            "exts": self.v_exts.get().strip(),
            "size_mode": self.v_size_mode.get(),
            "size_a": self.v_size_a.get().strip(),
            "size_b": self.v_size_b.get().strip(),
            "size_unit": self.v_size_unit.get(),
            "time_field": self.v_tfield.get(),
            "time_mode": self.v_tmode.get(),
            "time_days": self.v_days.get().strip(),
            "date_a": self.v_date_a.get().strip(),
            "date_b": self.v_date_b.get().strip(),
        })
        return r

    def on_ok(self):
        pat = self.v_pattern.get().strip()
        if pat and self.v_mode.get() == "正则表达式":
            err = regex_error(pat)
            if err:
                self.hint.config(fg=WARN, text=err)
                messagebox.showerror("正则写错了", err, parent=self)
                return
        self.result = self.collect()
        self.destroy()


# ---------------------------------------------------------------- 批量建文件夹

class BatchDirDialog(tk.Toplevel):
    def __init__(self, master, start_dir: str = ""):
        super().__init__(master)
        self.title("批量建文件夹")
        self.configure(bg=PANEL_BG)
        self.resizable(False, False)
        self.transient(master)
        _dark_combo_style(self)
        self.v_dir = tk.StringVar(value=start_dir)
        self.v_mode = tk.StringVar(value="序号模板")
        self.v_tpl = tk.StringVar(value="新建文件夹{i}")
        self.v_from = tk.StringVar(value="1")
        self.v_to = tk.StringVar(value="10")

        wrap = tk.Frame(self, bg=PANEL_BG)
        wrap.pack(fill="both", expand=True, padx=12, pady=12)

        r = tk.Frame(wrap, bg=PANEL_BG)
        r.pack(fill="x")
        lbl(r, "建在：").pack(side="left")
        mkbtn(r, "浏览", self.pick_dir, width=6, side="right")
        mkentry(r, self.v_dir, 34).pack(side="left", fill="x", expand=True)

        row2 = tk.Frame(wrap, bg=PANEL_BG)
        row2.pack(fill="x", pady=(10, 0))
        lbl(row2, "方式：").pack(side="left")
        ttk.Combobox(row2, textvariable=self.v_mode, values=("序号模板", "每行一个名字"),
                     width=12, state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 9)).pack(side="left")

        self.num_frame = tk.Frame(wrap, bg=PANEL_BG)
        self.num_frame.pack(fill="x", pady=(8, 0))
        lbl(self.num_frame, "名字模板：").pack(side="left")
        mkentry(self.num_frame, self.v_tpl, 24).pack(side="left")
        tk.Label(self.num_frame, text="{i} 会换成序号  ", bg=PANEL_BG, fg=ACC,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=4)
        lbl(self.num_frame, "从").pack(side="left")
        mkentry(self.num_frame, self.v_from, 5).pack(side="left")
        lbl(self.num_frame, "到").pack(side="left")
        mkentry(self.num_frame, self.v_to, 5).pack(side="left")

        lbl(wrap, "每行一个名字：").pack(anchor="w", pady=(8, 2))
        self.txt = tk.Text(wrap, height=9, bg=LIST_BG, fg=FG, insertbackground=FG,
                           relief="flat", bd=0, font=("Microsoft YaHei UI", 9))
        self.txt.pack(fill="both", expand=True)

        self.preview = tk.Label(wrap, text="", bg=PANEL_BG, fg=FG_DIM, anchor="w",
                                justify="left", wraplength=520,
                                font=("Microsoft YaHei UI", 8))
        self.preview.pack(fill="x", pady=(6, 0))

        foot = tk.Frame(wrap, bg=PANEL_BG)
        foot.pack(fill="x", pady=(10, 0))
        mkbtn(foot, "创建", self.do_create, bg=BTN_GO, width=10, side="right")
        mkbtn(foot, "先看一遍", self.do_preview, bg=BTN_BG, width=10, side="right")
        mkbtn(foot, "关闭", self.destroy, bg=BTN_BG, width=10, side="right")

        self.update_idletasks()
        w = max(self.winfo_reqwidth(), 620)
        h = max(self.winfo_reqheight(), 520)
        sw, sh = self.winfo_screenwidth(), self.winfo_screenheight()
        w = min(w, sw - 80)
        h = min(h, sh - 120)
        x = max(20, min(master.winfo_rootx() + 100, sw - w - 20))
        y = max(20, min(master.winfo_rooty() + 80, sh - h - 70))
        self.geometry("%dx%d+%d+%d" % (w, h, x, y))
        self.lift()
        self.after(120, self._grab)

    def _grab(self):
        try:
            self.grab_set()
            self.focus_force()
        except Exception:
            pass

    def pick_dir(self):
        d = filedialog.askdirectory(parent=self, title="选择父文件夹")
        if d:
            self.v_dir.set(d)

    def names(self) -> list[str]:
        if self.v_mode.get() == "每行一个名字":
            return [ln.strip() for ln in self.txt.get("1.0", "end").splitlines() if ln.strip()]
        try:
            a = int(self.v_from.get())
            b = int(self.v_to.get())
        except Exception:
            return []
        if b < a:
            a, b = b, a
        tpl = self.v_tpl.get() or "新建文件夹{i}"
        return [tpl.replace("{i}", str(i)) for i in range(a, b + 1)]

    def do_preview(self):
        ns = self.names()
        if not ns:
            self.preview.config(text="没有可建的文件夹（检查序号范围或名字列表）", fg=WARN)
            return
        show = "、".join(ns[:8]) + ("…" if len(ns) > 8 else "")
        self.preview.config(text="将建 %d 个：%s" % (len(ns), show), fg=FG_DIM)

    def do_create(self):
        ns = self.names()
        if not ns:
            self.preview.config(text="没有可建的文件夹", fg=WARN)
            return
        ok, errs = batch_make_dirs(self.v_dir.get(), ns)
        self.preview.config(text="建好 %d 个%s" % (ok, ("，" + "；".join(errs[:3])) if errs else ""),
                            fg=OKC if not errs else FG_DIM)
        if ok:
            messagebox.showinfo("批量建文件夹", "建好 %d 个文件夹。" % ok, parent=self)


# ---------------------------------------------------------------- 拖放支持

def enable_drop(widget: tk.Misc, on_paths) -> dict:
    """接受资源管理器拖入（WM_DROPFILES）。"""
    import ctypes
    from ctypes import wintypes as wt
    ctx = {"queue": [], "hwnd": 0, "old": None, "ref": None}
    try:
        raw = widget.winfo_id()
        child = int(raw, 16) if isinstance(raw, str) else int(raw)
        user32 = ctypes.windll.user32
        top = child
        for _ in range(8):
            parent = user32.GetParent(top)
            if not parent:
                break
            top = parent
        ctx["hwnd"] = top
        shell32 = ctypes.windll.shell32
        shell32.DragAcceptFiles(wt.HWND(top), True)
        shell32.DragQueryFileW.restype = wt.UINT
        shell32.DragQueryFileW.argtypes = None
        shell32.DragFinish.argtypes = None
        LRESULT = getattr(wt, "LRESULT", ctypes.c_ssize_t)
        WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wt.HWND, wt.UINT, wt.WPARAM, wt.LPARAM)

        def wndproc(h, msg, wp, lp):
            if msg == 0x0233:
                try:
                    hdrop = wt.HANDLE(wp)
                    n = shell32.DragQueryFileW(hdrop, 0xFFFFFFFF, None, 0)
                    files = []
                    for i in range(n):
                        length = shell32.DragQueryFileW(hdrop, i, None, 0)
                        buf = ctypes.create_unicode_buffer(length + 1)
                        shell32.DragQueryFileW(hdrop, i, buf, length + 1)
                        files.append(buf.value)
                    shell32.DragFinish(hdrop)
                    ctx["queue"].extend(files)
                except Exception:
                    pass
                return 0
            return user32.CallWindowProcW(ctx["old"], h, msg, wp, lp)

        ctx["ref"] = WNDPROC(wndproc)
        user32.SetWindowLongPtrW.argtypes = [wt.HWND, ctypes.c_int, ctypes.c_void_p]
        user32.SetWindowLongPtrW.restype = ctypes.c_ssize_t
        user32.CallWindowProcW.argtypes = [ctypes.c_ssize_t, wt.HWND,
                                           wt.UINT, wt.WPARAM, wt.LPARAM]
        user32.CallWindowProcW.restype = LRESULT
        ctx["old"] = user32.SetWindowLongPtrW(
            wt.HWND(top), -4, ctypes.cast(ctx["ref"], ctypes.c_void_p))
    except Exception:
        pass
    return ctx


# ---------------------------------------------------------------- 主窗口

class App:
    def __init__(self, root: tk.Tk):
        self.root = root
        self.cfg = load_cfg()
        self.plan: list[dict] = []
        self.busy = False

        root.title("文件分类")
        root.overrideredirect(True)
        root.configure(bg=TITLE_LINE)
        root.geometry("%dx%d+%d+%d" % (W, H, max(0, (root.winfo_screenwidth() - W) // 2),
                                       max(0, (root.winfo_screenheight() - H) // 3)))

        body = tk.Frame(root, bg=PANEL_BG)
        body.pack(fill="both", expand=True, padx=1, pady=1)

        # ---------- 标题条 ----------
        bar = tk.Canvas(body, width=W - 2, height=TITLE_H, bg=TITLE_BG,
                        highlightthickness=0, bd=0)
        bar.pack(fill="x")
        bar.create_text(12, TITLE_H // 2, text="文件分类", anchor="w",
                        fill=FG, font=("Microsoft YaHei UI", 10, "bold"))
        bar.create_text(96, TITLE_H // 2, text="按规则把文件自动归到不同文件夹",
                        anchor="w", fill=FG_DIM, font=("Microsoft YaHei UI", 8))
        cx, cy = W - 20, TITLE_H // 2
        for a, b2, c, d in ((cx - 5, cy - 5, cx + 5, cy + 5),
                            (cx - 5, cy + 5, cx + 5, cy - 5)):
            bar.create_line(a, b2, c, d, fill="#dfe7f1", width=2, capstyle="round")
        drag = {"x": 0, "y": 0}

        def _title_press(e):
            # 右上角 X：直接关掉整个窗口
            if e.x > W - 40:
                self.on_close()
                return
            drag.update(x=e.x_root - root.winfo_x(), y=e.y_root - root.winfo_y())

        bar.bind("<Button-1>", _title_press)
        bar.bind("<B1-Motion>",
                 lambda e: root.geometry("+%d+%d" % (e.x_root - drag["x"], e.y_root - drag["y"])))

        _dark_combo_style(root)
        wrap = tk.Frame(body, bg=PANEL_BG)
        wrap.pack(fill="both", expand=True, padx=10, pady=(6, 8))

        # ---------- 1. 源文件夹 ----------
        sec1 = tk.Frame(wrap, bg=PANEL_BG)
        sec1.pack(fill="x")
        head1 = tk.Frame(sec1, bg=PANEL_BG)
        head1.pack(fill="x")
        tk.Label(head1, text="① 要整理的文件夹", bg=PANEL_BG, fg=FG,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.v_sub = tk.BooleanVar(value=bool(self.cfg.get("recursive")))
        tk.Checkbutton(head1, text="含子文件夹", variable=self.v_sub, bg=PANEL_BG,
                       fg=FG_DIM, selectcolor=LIST_BG, activebackground=PANEL_BG,
                       activeforeground=FG, bd=0, highlightthickness=0,
                       font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(10, 0))
        tk.Label(head1, text="（文件或文件夹都可以直接拖进窗口）", bg=PANEL_BG, fg=ACC,
                 font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        row0 = tk.Frame(sec1, bg=PANEL_BG)
        row0.pack(fill="x", pady=(4, 0))
        tk.Label(row0, text="整理对象：", bg=PANEL_BG, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.v_want = tk.StringVar(value=self.cfg.get("want", "文件"))
        for _val in ("文件", "文件夹", "两者"):
            tk.Radiobutton(row0, text=_val, variable=self.v_want, value=_val, bg=PANEL_BG,
                           fg=FG, selectcolor=LIST_BG, activebackground=PANEL_BG,
                           activeforeground=FG, bd=0, highlightthickness=0,
                           font=("Microsoft YaHei UI", 8)).pack(side="left", padx=(0, 6))
        tk.Label(row0, text="选「文件夹」时只看每个目录下第一层子文件夹，按名字条件归类（类型/大小条件不套文件夹）",
                 bg=PANEL_BG, fg=ACC, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        row1 = tk.Frame(sec1, bg=PANEL_BG)
        row1.pack(fill="x", pady=(3, 0))
        lbx = tk.Listbox(row1, height=4, bg=LIST_BG, fg=FG, selectbackground="#2e5a86",
                         selectforeground="#ffffff", relief="flat", bd=0,
                         highlightthickness=0, font=("Microsoft YaHei UI", 8),
                         activestyle="none")
        lbx.pack(side="left", fill="both", expand=True)
        self.lbx = lbx
        col = tk.Frame(row1, bg=PANEL_BG)
        col.pack(side="left", padx=(6, 0))
        mkbtn(col, "添加文件夹", self.add_root, width=11).pack(fill="x", pady=(0, 4))
        mkbtn(col, "移除选中", self.del_root, width=11).pack(fill="x", pady=(0, 4))
        mkbtn(col, "清空", self.clear_roots, width=11).pack(fill="x")

        # ---------- 2. 规则 ----------
        sec2 = tk.Frame(wrap, bg=PANEL_BG)
        sec2.pack(fill="x", pady=(8, 0))
        head2 = tk.Frame(sec2, bg=PANEL_BG)
        head2.pack(fill="x")
        tk.Label(head2, text="② 分类规则", bg=PANEL_BG, fg=FG,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        tk.Label(head2, text="从上往下匹配，第一条命中就归到它；双击可改", bg=PANEL_BG,
                 fg=FG_DIM, font=("Microsoft YaHei UI", 8)).pack(side="left", padx=6)

        rf = tk.Frame(sec2, bg=PANEL_BG)
        rf.pack(fill="x", pady=(3, 0))
        self.tree_rules = ttk.Treeview(rf, columns=("on", "name", "cond"), show="headings",
                                       height=5, style="VST.Treeview", selectmode="browse")
        self.tree_rules.heading("on", text="启用")
        self.tree_rules.heading("name", text="归到文件夹")
        self.tree_rules.heading("cond", text="命中条件")
        self.tree_rules.column("on", width=48, anchor="center", stretch=False)
        self.tree_rules.column("name", width=130, anchor="w", stretch=False)
        self.tree_rules.column("cond", width=640, anchor="w")
        self.tree_rules.tag_configure("off", foreground="#6b7b8c")
        self.tree_rules.pack(side="left", fill="both", expand=True)
        sb2 = ttk.Scrollbar(rf, orient="vertical", command=self.tree_rules.yview)
        self.tree_rules.configure(yscrollcommand=sb2.set)
        sb2.pack(side="right", fill="y")
        self.tree_rules.bind("<Double-Button-1>", lambda e: self.edit_rule())
        self.tree_rules.bind("<space>", lambda e: self.toggle_rule())

        rbtns = tk.Frame(sec2, bg=PANEL_BG)
        rbtns.pack(fill="x", pady=(4, 0))
        mkbtn(rbtns, "新建规则", self.new_rule, width=9)
        mkbtn(rbtns, "编辑", self.edit_rule, width=6)
        mkbtn(rbtns, "启用/停用", self.toggle_rule, width=9)
        mkbtn(rbtns, "上移", lambda: self.move_rule(-1), width=6)
        mkbtn(rbtns, "下移", lambda: self.move_rule(1), width=6)
        mkbtn(rbtns, "删除", self.del_rule, width=6)
        mkbtn(rbtns, "一键填入常用规则", self.fill_presets, bg="#3d5a7a", width=16)

        # ---------- 3. 去向 ----------
        sec3 = tk.Frame(wrap, bg=PANEL_BG)
        sec3.pack(fill="x", pady=(8, 0))
        tk.Label(sec3, text="③ 放到哪里", bg=PANEL_BG, fg=FG,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(anchor="w")
        row3 = tk.Frame(sec3, bg=PANEL_BG)
        row3.pack(fill="x", pady=(3, 0))
        self.v_dest = tk.StringVar(value=self.cfg.get("dest_mode", "same"))
        for val, text in DEST_MODES:
            tk.Radiobutton(row3, text=text, variable=self.v_dest, value=val, bg=PANEL_BG,
                           fg=FG, selectcolor=LIST_BG, activebackground=PANEL_BG,
                           activeforeground=FG, bd=0, highlightthickness=0,
                           font=("Microsoft YaHei UI", 9)).pack(side="left", padx=(0, 8))
        self.v_root = tk.StringVar(value=self.cfg.get("dest_root", ""))
        mkentry(row3, self.v_root, 34).pack(side="left")
        mkbtn(row3, "浏览", self.pick_dest, width=5, side="left").pack(side="left", padx=5)

        row4 = tk.Frame(sec3, bg=PANEL_BG)
        row4.pack(fill="x", pady=(5, 0))
        self.v_ym = tk.BooleanVar(value=bool(self.cfg.get("add_ym")))
        tk.Checkbutton(row4, text="再按「年-月」分子文件夹", variable=self.v_ym, bg=PANEL_BG,
                       fg=FG_DIM, selectcolor=LIST_BG, activebackground=PANEL_BG,
                       activeforeground=FG, bd=0, highlightthickness=0,
                       font=("Microsoft YaHei UI", 8)).pack(side="left")
        tk.Label(row4, text="   同名时：", bg=PANEL_BG, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.v_conflict = tk.StringVar(value=self.cfg.get("conflict", "自动改名"))
        ttk.Combobox(row4, textvariable=self.v_conflict, values=CONFLICTS, width=9,
                     state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=4)
        tk.Label(row4, text="   动作：", bg=PANEL_BG, fg=FG_DIM,
                 font=("Microsoft YaHei UI", 8)).pack(side="left")
        self.v_action = tk.StringVar(value=self.cfg.get("action", "移动"))
        ttk.Combobox(row4, textvariable=self.v_action, values=("移动", "复制"), width=6,
                     state="readonly", style="VST.TCombobox",
                     font=("Microsoft YaHei UI", 8)).pack(side="left", padx=4)

        # ---------- 4. 预览 ----------
        sec4 = tk.Frame(wrap, bg=PANEL_BG)
        sec4.pack(fill="both", expand=True, pady=(8, 0))
        head4 = tk.Frame(sec4, bg=PANEL_BG)
        head4.pack(fill="x")
        tk.Label(head4, text="④ 预览", bg=PANEL_BG, fg=FG,
                 font=("Microsoft YaHei UI", 9, "bold")).pack(side="left")
        self.stat = tk.Label(head4, text="还没预览", bg=PANEL_BG, fg=FG_DIM,
                             font=("Microsoft YaHei UI", 8))
        self.stat.pack(side="left", padx=8)

        pf = tk.Frame(sec4, bg=PANEL_BG)
        pf.pack(fill="both", expand=True, pady=(3, 0))
        self.tree_plan = ttk.Treeview(pf, columns=("file", "dst", "st"), show="headings",
                                      height=7, style="VST.Treeview", selectmode="browse")
        self.tree_plan.heading("file", text="对象")
        self.tree_plan.heading("dst", text="会移动到")
        self.tree_plan.heading("st", text="状态")
        self.tree_plan.column("file", width=330, anchor="w")
        self.tree_plan.column("dst", width=450, anchor="w")
        self.tree_plan.column("st", width=90, anchor="center", stretch=False)
        self.tree_plan.tag_configure("warn", foreground=WARN)
        self.tree_plan.tag_configure("ok", foreground=OKC)
        self.tree_plan.tag_configure("dim", foreground="#6b7b8c")
        self.tree_plan.pack(side="left", fill="both", expand=True)
        sb4 = ttk.Scrollbar(pf, orient="vertical", command=self.tree_plan.yview)
        self.tree_plan.configure(yscrollcommand=sb4.set)
        sb4.pack(side="right", fill="y")

        # ---------- 底部 ----------
        foot = tk.Frame(wrap, bg=PANEL_BG)
        foot.pack(fill="x", pady=(8, 0))
        self.btn_preview = mkbtn(foot, "① 预览计划", self.do_preview, bg="#3d5a7a", width=12)
        self.btn_run = mkbtn(foot, "② 开始整理", self.do_run, bg=BTN_GO, width=12)
        self.btn_undo = mkbtn(foot, "撤销上次整理", self.do_undo, bg=BTN_UNDO, width=13)
        mkbtn(foot, "批量建文件夹", self.open_batch, bg=BTN_BG, width=13)
        self.tip = tk.Label(foot, text="先预览，再整理。每次整理都能撤销。", bg=PANEL_BG,
                            fg=FG_DIM, font=("Microsoft YaHei UI", 8))
        self.tip.pack(side="right")

        # 拖放
        self.drop = enable_drop(root, None)
        self.refresh_roots()
        self.refresh_rules()
        self.update_undo_label()
        self.drain()

        # 关闭入口：Esc、Alt+F4（若有系统关闭事件，也走同一条路）
        root.bind("<Escape>", lambda _e: self.on_close())
        try:
            root.protocol("WM_DELETE_WINDOW", self.on_close)
        except Exception:
            pass

    # ---------------- 源文件夹

    def refresh_roots(self):
        self.lbx.delete(0, "end")
        for r in self.cfg.get("roots", []):
            self.lbx.insert("end", r)

    def add_root(self):
        d = filedialog.askdirectory(parent=self.root, title="选择要整理的文件夹")
        if d:
            self.add_root_path(d)

    def add_root_path(self, d: str):
        roots = self.cfg.setdefault("roots", [])
        if d and d not in roots:
            roots.append(d)
            self.refresh_roots()

    def del_root(self):
        sel = self.lbx.curselection()
        if not sel:
            return
        roots = self.cfg.get("roots", [])
        if 0 <= sel[0] < len(roots):
            del roots[sel[0]]
            self.refresh_roots()

    def clear_roots(self):
        self.cfg["roots"] = []
        self.refresh_roots()

    def drain(self):
        q = self.drop.get("queue") or []
        if q:
            for p in q:
                try:
                    if Path(p).is_dir():
                        self.add_root_path(p)
                    elif Path(p).is_file():
                        self.add_root_path(str(Path(p).parent))
                except Exception:
                    pass
            self.drop["queue"] = []
        self.root.after(500, self.drain)

    # ---------------- 规则

    def refresh_rules(self):
        self.tree_rules.delete(*self.tree_rules.get_children())
        for i, r in enumerate(self.cfg.get("rules", [])):
            tag = () if r.get("on") else ("off",)
            nm = str(r.get("name") or "").strip() or "（不建子文件夹）"
            self.tree_rules.insert("", "end", iid=str(i),
                                   values=("✓" if r.get("on") else "—", nm, rule_summary(r)),
                                   tags=tag)

    def _sel_rule(self) -> int | None:
        sel = self.tree_rules.selection()
        return int(sel[0]) if sel else None

    def new_rule(self):
        d = RuleDialog(self.root, dict(RULE_DEFAULT), True)
        self.root.wait_window(d)
        if d.result:
            self.cfg.setdefault("rules", []).append(d.result)
            self.refresh_rules()

    def edit_rule(self):
        i = self._sel_rule()
        if i is None:
            messagebox.showinfo("文件分类", "先在列表里选一条规则。", parent=self.root)
            return
        rules = self.cfg.get("rules", [])
        d = RuleDialog(self.root, rules[i], False)
        self.root.wait_window(d)
        if d.result:
            rules[i] = d.result
            self.refresh_rules()

    def toggle_rule(self):
        i = self._sel_rule()
        if i is None:
            return
        rules = self.cfg.get("rules", [])
        rules[i]["on"] = not rules[i].get("on", True)
        self.refresh_rules()
        self.tree_rules.selection_set(str(i))

    def move_rule(self, delta: int):
        i = self._sel_rule()
        if i is None:
            return
        rules = self.cfg.get("rules", [])
        j = i + delta
        if 0 <= j < len(rules):
            rules[i], rules[j] = rules[j], rules[i]
            self.refresh_rules()
            self.tree_rules.selection_set(str(j))

    def del_rule(self):
        i = self._sel_rule()
        if i is None:
            return
        rules = self.cfg.get("rules", [])
        if messagebox.askyesno("删除规则", "确定删掉规则「%s」？" % rules[i].get("name", ""),
                               parent=self.root):
            del rules[i]
            self.refresh_rules()

    def fill_presets(self):
        presets = [
            ("图片", {"mode": "通配符", "pattern": "", "classes": ["图片"]}),
            ("视频", {"mode": "通配符", "pattern": "", "classes": ["视频"]}),
            ("音频", {"mode": "通配符", "pattern": "", "classes": ["音频"]}),
            ("文档", {"mode": "通配符", "pattern": "", "classes": ["文档", "表格", "演示"]}),
            ("压缩包", {"mode": "通配符", "pattern": "", "classes": ["压缩包"]}),
            ("安装包", {"mode": "通配符", "pattern": "", "classes": ["程序"]}),
            ("代码", {"mode": "通配符", "pattern": "", "classes": ["代码"]}),
            ("其他", {"mode": "通配符", "pattern": "", "classes": []}),
        ]
        rules = self.cfg.setdefault("rules", [])
        exist = {r.get("name") for r in rules}
        added = 0
        for name, over in presets:
            if name in exist:
                continue
            r = dict(RULE_DEFAULT)
            r.update(over)
            r["name"] = name
            # 「其他」放最后且不限条件，兜底
            rules.append(r)
            added += 1
        self.refresh_rules()
        messagebox.showinfo("常用规则", "已添加 %d 条常用规则（顺序可再调）。" % added,
                            parent=self.root)

    # ---------------- 去向

    def pick_dest(self):
        d = filedialog.askdirectory(parent=self.root, title="选择目标文件夹")
        if d:
            self.v_root.set(d)

    # ---------------- 预览 / 执行

    def _current_settings(self):
        return {
            "roots": list(self.cfg.get("roots", [])),
            "recursive": bool(self.v_sub.get()),
            "want": self.v_want.get(),
            "rules": self.cfg.get("rules", []),
            "dest_mode": self.v_dest.get(),
            "dest_root": self.v_root.get().strip(),
            "add_ym": bool(self.v_ym.get()),
            "conflict": self.v_conflict.get(),
            "action": self.v_action.get(),
        }

    def do_preview(self):
        st = self._current_settings()
        if not st["roots"]:
            messagebox.showwarning("文件分类", "先添加要整理的文件夹。", parent=self.root)
            return
        if not [r for r in st["rules"] if r.get("on")]:
            messagebox.showwarning("文件分类", "没有启用的规则，先去 ② 建一条。", parent=self.root)
            return
        if st["dest_mode"] in ("root", "flat") and not st["dest_root"]:
            messagebox.showwarning("文件分类", "选了「指定文件夹」，但目标目录空着。",
                                   parent=self.root)
            return
        self.root.config(cursor="watch")
        self.root.update_idletasks()
        try:
            # 只有"指定文件夹 + 分类子文件夹"这一种模式才有输出文件夹可跳过；
            # 平铺模式输入输出混在同一层，没法区分，保持原有的整目录排除。
            out_names: list[str] = []
            if st["dest_mode"] == "root" and st["dest_root"]:
                for r in st["rules"]:
                    if not r.get("on"):
                        continue
                    nm = str(r.get("name") or "").strip()
                    if not nm or "{" in nm:
                        continue
                    out_names.append(nm)
            items = scan_files(st["roots"], st["recursive"],
                              exclude=[st["dest_root"]] if st["dest_root"] else None,
                              want=st["want"], out_names=out_names)
            self.plan = build_plan(items, st["rules"], st["dest_mode"],
                                   st["dest_root"], st["add_ym"])
        finally:
            self.root.config(cursor="")

        self.tree_plan.delete(*self.tree_plan.get_children())
        cnt = {"待整理": 0, "未匹配": 0, "同名已存在": 0, "已就位": 0}
        for it in self.plan:
            cnt[it["state"]] = cnt.get(it["state"], 0) + 1
            tag = {"待整理": "ok", "未匹配": "dim", "同名已存在": "warn",
                   "已就位": "dim"}.get(it["state"], "")
            self.tree_plan.insert("", "end",
                                  values=(Path(it["src"]).name,
                                          it["dst"] or "—（没有规则命中）",
                                          it["state"]),
                                  tags=(tag,))
        self.stat.config(
            text="共 %d 个文件：待整理 %d，未匹配 %d，同名 %d，已就位 %d"
                 % (len(self.plan), cnt.get("待整理", 0), cnt.get("未匹配", 0),
                    cnt.get("同名已存在", 0), cnt.get("已就位", 0)),
            fg=FG_DIM if not cnt.get("未匹配") else "#e0b060")

    def do_run(self):
        if self.busy:
            return
        if not self.plan:
            self.do_preview()
            if not self.plan:
                return
        st = self._current_settings()
        todo = [p for p in self.plan if p["state"] in ("待整理", "同名已存在")]
        if not todo:
            messagebox.showinfo("文件分类", "没有需要处理的文件。", parent=self.root)
            return
        # 真有同名冲突时问一次，批量按同一选择处理；这次弹窗本身就是确认，
        # 不再叠第二个"确认整理"，免得连着点两遍。
        conflict = st["conflict"]
        clashes = [p for p in todo if p["state"] == "同名已存在"]
        if clashes:
            dlg = ConflictDialog(self.root, clashes, conflict)
            self.root.wait_window(dlg)
            if not dlg.result:
                return
            conflict = dlg.result
            self.v_conflict.set(conflict)
            self.cfg["conflict"] = conflict
        elif not messagebox.askyesno(
                "确认整理",
                "将%s %d 个文件。\n\n整理完可以用「撤销上次整理」回退。"
                % (st["action"], len(todo)), parent=self.root):
            return
        self.busy = True
        for b in (self.btn_preview, self.btn_run, self.btn_undo):
            b.config(state="disabled")

        def prog(i, total, src):
            self.stat.config(text="正在%s %d/%d：%s" % (st["action"], i, total,
                                                     Path(src).name[:40]), fg=FG)
            self.root.update_idletasks()

        ok, errs, done = 0, [], []
        try:
            ok, errs, done = execute_plan(todo, st["action"], conflict, prog)
            if done:
                save_history(done, st["action"])
        finally:
            self.busy = False
            for b in (self.btn_preview, self.btn_run, self.btn_undo):
                b.config(state="normal")
        self.plan = []
        self.tree_plan.delete(*self.tree_plan.get_children())
        self.stat.config(text="%s完成：成功 %d 个%s"
                             % (st["action"], ok, "，失败 %d 个" % len(errs) if errs else ""),
                         fg=OKC if not errs else WARN)
        self.update_undo_label()
        if errs:
            messagebox.showwarning("整理完成（有失败）",
                                   "成功 %d 个，失败 %d 个：\n\n%s"
                                   % (ok, len(errs), "\n".join(errs[:12])), parent=self.root)
        else:
            messagebox.showinfo("整理完成", "处理了 %d 个文件。" % ok, parent=self.root)
        self.save()

    def do_undo(self):
        if not list_history():
            messagebox.showinfo("撤销", "还没有可撤销的整理记录。", parent=self.root)
            return
        if not messagebox.askyesno("撤销", "把上一次整理的文件全部放回原处？", parent=self.root):
            return
        ok, errs, when = undo_last()
        self.update_undo_label()
        msg = "撤销完成：%d 个文件已放回（%s）" % (ok, when)
        if errs:
            msg += "\n\n有 %d 个没能放回：\n%s" % (len(errs), "\n".join(errs[:10]))
        messagebox.showinfo("撤销", msg, parent=self.root)
        self.stat.config(text="已撤销上一次整理：%d 个文件回原位" % ok, fg=FG_DIM)

    def update_undo_label(self):
        n = len(list_history())
        self.btn_undo.config(text="撤销上次整理" + (" (%d)" % n if n else ""))

    def open_batch(self):
        roots = self.cfg.get("roots", [])
        BatchDirDialog(self.root, roots[0] if roots else "")

    def save(self):
        st = self._current_settings()
        self.cfg.update({k: st[k] for k in ("roots", "recursive", "want", "dest_mode", "dest_root",
                                            "add_ym", "conflict", "action")})
        self.cfg["rules"] = st["rules"]
        save_cfg(self.cfg)

    def on_close(self):
        """右上角 X / Alt+F4：存盘后彻底退出。"""
        try:
            self.save()
        except Exception:
            pass
        try:
            self.root.grab_release()
        except Exception:
            pass
        try:
            self.root.quit()
        except Exception:
            pass
        try:
            self.root.destroy()
        except Exception:
            pass


def _report_cb(exc_type, exc, tb):
    import traceback
    txt = "".join(traceback.format_exception(exc_type, exc, tb))
    try:
        d = _base_dir()
        d.mkdir(parents=True, exist_ok=True)
        with open(d / "fileorg_error.log", "a", encoding="utf-8") as fh:
            fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + " [ui]\n" + txt + "\n")
    except Exception:
        pass


def main(argv=None) -> int:
    root = tk.Tk()
    root.report_callback_exception = _report_cb
    try:
        App(root)
        root.mainloop()
    except Exception:
        import traceback
        try:
            d = _base_dir()
            d.mkdir(parents=True, exist_ok=True)
            with open(d / "fileorg_error.log", "a", encoding="utf-8") as fh:
                fh.write(time.strftime("%Y-%m-%d %H:%M:%S") + "\n")
                fh.write(traceback.format_exc() + "\n")
        except Exception:
            pass
        raise
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
