"""原版音速启动 .vbak 备份包导入。

原版 .vbak（版本 1000）不是 zip，而是：
    第 1 行：``1000,<时间>,<块大小>,0,0,<时间>|<mtime>|<ctime>|<文件名>|<大小>|<偏移>|0``
    之后每行：``<mtime>|<ctime>|<文件名>|<大小>|<偏移>|0``
    索引结束后是各文件原始字节，按 ``偏移/大小`` 直接切。

里面的 ``*.vst`` 就是原版栏目文件（vst_codec 可解），
``Config.ini`` 是原版设置，``index.vsi`` 是栏目顺序。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import vst_codec


@dataclass
class VbakArchive:
    path: Path
    meta: str = ""
    files: dict[str, bytes] = field(default_factory=dict)

    def vst_files(self) -> dict[str, bytes]:
        return {n: b for n, b in self.files.items()
                if n.lower().endswith(".vst")}

    def ini_text(self) -> str:
        blob = self.files.get("Config.ini", b"")
        return blob.decode("gbk", "replace") if blob else ""


def is_vbak(path: str | Path) -> bool:
    """粗判：不是 zip 且首行是 ``1000,`` 开头的原版索引。"""
    try:
        with open(path, "rb") as f:
            head = f.read(8)
    except OSError:
        return False
    return head[:5] in (b"1000,", b"1001,", b"1002,")


def parse_vbak(path: str | Path) -> VbakArchive:
    """解析原版 .vbak，返回文件名 -> 字节。"""
    path = Path(path)
    data = path.read_bytes()
    if not data:
        raise ValueError("文件是空的")

    arc = VbakArchive(path=path)
    # 第 1 行既是总头，也带着第一个文件的索引（原版通常就是 Config.ini）
    first_crlf = data.find(b"\r\n")
    head_line = data if first_crlf < 0 else data[:first_crlf]
    arc.meta = head_line.decode("gbk", "replace").split("|")[0]

    entries: list[tuple[str, int, int]] = []
    seg = head_line.split(b"|")
    if len(seg) >= 6 and seg[-3].isdigit() and seg[-2].isdigit():
        entries.append((seg[-4].decode("gbk", "replace"),
                        int(seg[-3]), int(seg[-2])))

    pos = first_crlf + 2 if first_crlf >= 0 else len(data)
    while pos < len(data):
        end = data.find(b"\r\n", pos)
        if end < 0:
            end = len(data)
        line = data[pos:end]
        parts = line.split(b"|")
        if len(parts) < 6 or not parts[-3].isdigit() or not parts[-2].isdigit():
            break
        entries.append((parts[-4].decode("gbk", "replace"),
                        int(parts[-3]), int(parts[-2])))
        pos = end + 2
        if pos >= len(data):
            break

    if not entries:
        raise ValueError("没找到 .vbak 索引")

    for name, size, off in entries:
        blob = data[off:off + size]
        if len(blob) != size:
            blob = data[off:]  # 末尾文件被截断时尽力而为
        arc.files[name] = blob
    return arc


def _decode_line(line: bytes) -> list[str]:
    fields = [vst_codec.to_text(vst_codec.decode_token(f))
              for f in line.split(b",")]
    fields += [""] * (8 - len(fields))
    return fields[:8]


def vst_segments(blob: bytes) -> list[tuple[str, list[dict]]]:
    """把一个 .vst 拆成若干段（原版同一页里可以有多个栏目/多栏）。

    返回 ``[(栏目标题, [快捷项 dict, ...]), ...]``。
    段分隔行形如 ``>10``（原版多栏页的标记）。
    """
    lines = blob.split(b"\r\n")
    segs: list[tuple[str, list[dict]]] = []
    title = ""
    head_title = ""
    head_done = False
    items: list[dict] = []

    def flush():
        segs.append((title or head_title, items))

    for i, line in enumerate(lines):
        if not line:
            continue
        # "+xxxx" 是原版的「类别标签」行：第 1 个是页标题，之后每个开一个新类别
        if line[:1] == b"+":
            label = vst_codec.to_text(vst_codec.decode_token(line[1:]))
            if not head_done:
                # 只有第一个 "+" 行是整页的标题；第 2 个开始就是子栏目了
                head_done = True
                head_title = label
                title = label
                continue
            flush()
            title = label
            items = []
            continue
        # ">NN" 是原版内部的分组标记，不单独成栏
        if line[:1] == b">":
            continue
        if i == 0:
            continue
        fields = _decode_line(line)
        name, target = fields[0].strip(), fields[1].strip()
        if not name and not target:
            continue
        items.append({
            "name": name or Path(target).stem,
            "path": target,
            "icon": fields[2],
            "param": fields[3],
            "workdir": fields[4],
            "window": fields[5],
            "clicks": fields[6],
        })
    flush()
    out = [(t, its) for t, its in segs if its]
    return out


def _page_icons(arc: VbakArchive) -> dict[str, str]:
    """index.vsi 里是 ``页名|#图标`` 每行一条，用来还原页名和页图标。"""
    blob = arc.files.get("index.vsi", b"")
    out: dict[str, str] = {}
    if not blob:
        return out
    text = vst_codec.to_text(blob)
    for line in text.replace("\r", "\n").split("\n"):
        line = line.strip()
        if not line or "|" not in line:
            continue
        name, icon = line.split("|", 1)
        name = name.lstrip("0123456789 \t")
        name = name.strip()
        if name and not name.startswith("<"):
            out[name] = icon.strip()
    return out


def build_pages(arc: VbakArchive) -> list[dict]:
    """把备份里的 .vst 转成本程序 launcher.json 的 pages 结构。

    一个 ``.vst`` 就是原版的一个栏目（页），里面的快捷项按原顺序整条保留；
    ``>NN`` 只是原版内部的分组标记，不拆成多个栏目，避免数据被打散。
    """
    pages: list[dict] = []
    icons = _page_icons(arc)
    order = ["我的程序", "我的文件夹", "网址"]
    names = list(arc.vst_files().keys())
    names.sort(key=lambda n: (order.index(Path(n).stem)
                              if Path(n).stem in order else 99, n))
    for name in names:
        stem = Path(name).stem
        segs = vst_segments(arc.vst_files()[name])
        cats = [{"name": t or stem, "entries": its, "hidden": False}
                for t, its in segs]
        page = {"name": stem, "cats": cats}
        if icons.get(stem):
            page["icon"] = icons[stem]
        pages.append(page)
    return pages


def import_to_config(path: str | Path, cfg: dict) -> tuple[dict, dict]:
    """读 .vbak，替换 cfg['pages']，返回 (新 cfg, 统计)。"""
    arc = parse_vbak(path)
    pages = build_pages(arc)
    if not pages:
        raise ValueError("备份里没有可用的栏目数据（*.vst）")
    cfg = dict(cfg)
    cfg["pages"] = pages
    cfg["current"] = 0
    cfg["page_cat"] = [0] * len(pages)
    stat = {
        "pages": len(pages),
        "entries": sum(len(c["entries"]) for p in pages for c in p["cats"]),
        "files": len(arc.files),
    }
    return cfg, stat