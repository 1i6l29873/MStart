# -*- coding: utf-8 -*-
r"""VStart (音速启动) .vst / .vsh 配置编解码器。

算法来源：对 VStart.exe 中 clsData.LoadFile (0x50B020) 调用的
Proc_48_1_589690 (modEnCode) 逆向，结合 VB Decompiler 反编译代码
与公开逆向文章交叉验证。

编码表：
    ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz

每 2 个密文字符解出 1 个明文字节：
    p1 = index(c1), p2 = index(c2)
    byte = (((p2 >> 3) * 0x3E + p1) ^ (p2 & 7)) & 0xFF

明文按 iso-8859-1 单字节保存，中文需用 GBK 解码。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

CHARS = "ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789abcdefghijklmnopqrstuvwxyz"
IDX = {c: i for i, c in enumerate(CHARS)}
BASE = len(CHARS)  # 62 == 0x3E


def decode_token(token: bytes | str) -> bytes:
    """把一个密文片段解码为原始字节串（iso-8859-1 单字节）。"""
    if isinstance(token, bytes):
        try:
            token = token.decode("ascii")
        except UnicodeDecodeError:
            return b""
    out = bytearray()
    for i in range(0, len(token) - 1, 2):
        c1, c2 = token[i], token[i + 1]
        p1, p2 = IDX.get(c1), IDX.get(c2)
        if p1 is None or p2 is None:
            continue
        out.append((((p2 >> 3) * BASE + p1) ^ (p2 & 7)) & 0xFF)
    return bytes(out)


_ENCODE_TABLES: dict[int, list[str]] = {}


def _encode_table(rnd: int) -> list[str]:
    """预计算「明文字节 → 2 个密文字符」的表。

    原来 encode_byte 每编一个字节都要跑 62×62 的穷举，一个 37 字节的路径
    就是 14 万次迭代（实测 6.6 ms）。整表算一次只要 1 ms，之后查表即可。
    表按 rnd 缓存；同一 rnd 的结果和原来逐字节穷举完全一致（顺序也一样）。
    """
    key = rnd % BASE
    tb = _ENCODE_TABLES.get(key)
    if tb is not None:
        return tb
    tb = [""] * 256
    left = 256
    for j in range(BASE):
        p1 = (j + key) % BASE
        c1 = CHARS[p1]
        for p2 in range(BASE):
            v = ((((p2 >> 3) * BASE + p1) ^ (p2 & 7)) & 0xFF)
            if not tb[v]:
                tb[v] = c1 + CHARS[p2]
                left -= 1
        if left <= 0:
            break
    if left > 0:                      # 理论上 62×62=3844 种组合覆盖全部 256 字节
        for v in range(256):
            if not tb[v]:
                raise ValueError(f"无法编码字节 {v}")
    _ENCODE_TABLES[key] = tb
    return tb


def encode_byte(value: int, rnd: int = 0) -> str:
    """把一个明文字节编码为 2 个密文字符（rnd 控制等价编码的随机性）。"""
    return _encode_table(rnd)[value & 0xFF]


def encode_text(text: str | bytes, rnd: int = 0) -> str:
    """把文本编码为 VStart 密文。str 按 GBK 编码（无法编码的字符替换为 '?'），bytes 原样处理。"""
    raw = text.encode("gbk", errors="replace") if isinstance(text, str) else bytes(text)
    tb = _encode_table(rnd)
    return "".join([tb[b] for b in raw])


def to_text(raw: bytes) -> str:
    """把解码得到的字节按 GBK 还原为文本。"""
    try:
        return raw.decode("gbk")
    except UnicodeDecodeError:
        return raw.decode("iso-8859-1", errors="replace")


@dataclass
class Shortcut:
    name: str
    target: str
    icon: str = ""
    param: str = ""
    workdir: str = ""
    window: str = "0"
    clicks: str = ""
    reserved: str = ""

    def as_dict(self) -> dict:
        return {
            "name": self.name,
            "path": self.target,
            "icon": self.icon,
            "param": self.param,
            "workdir": self.workdir,
            "window": self.window,
            "clicks": self.clicks,
        }


@dataclass
class VstFile:
    path: Path
    version: str = ""
    date: str = ""
    category_id: str = ""
    declared_count: str = ""
    category_raw: bytes = b""
    shortcuts: list[Shortcut] = field(default_factory=list)

    @property
    def category_name(self) -> str:
        return to_text(self.category_raw) or self.path.stem


# 真实 .vst 中除了快捷项行以外的标记行首字节：
#   '+' 页面标题（第 1 行）或子栏目名称（如网页分类「喜马拉雅」）
#   '>' 分栏/分组标记（如 >10、>1）
#   '|' 子栏目网址（紧跟在子栏目 '+' 行后面，如 https://www.ximalaya.com/yinyue/）
_MARKER_PREFIXES = (b"+", b">", b"|")


def parse_vst(path: str | Path) -> VstFile:
    """解析一个 .vst 文件。

    真实文件结构（依据 _ref/User50 下的原版样本）：
      第 0 行  ``VStart50,日期,栏目号,快捷项数``
      第 1 行  ``+<密文>``            页面标题
      之后     快捷项行（逗号分隔的 8 段密文）
               ``>NN`` / ``+<密文>`` / ``|<密文>`` 标记行，跳过
    """
    path = Path(path)
    data = path.read_bytes()
    if not data.strip():
        raise ValueError("空文件")
    lines = data.split(b"\r\n")

    head = lines[0].decode("ascii", errors="replace").split(",")
    result = VstFile(
        path=path,
        version=head[0] if head else "",
        date=head[1] if len(head) > 1 else "",
        category_id=head[2] if len(head) > 2 else "",
        declared_count=head[3] if len(head) > 3 else "",
    )

    # 第 1 行是以 '+' 开头的分类定义行，跳过 '+' 后解码
    if len(lines) > 1 and lines[1]:
        cat = lines[1]
        if cat[:1] == b"+":
            cat = cat[1:]
        result.category_raw = decode_token(cat)

    # 第 2 行起是快捷项与标记行；只把真正的快捷项（非标记行）收进 shortcuts
    for line in lines[2:]:
        if not line or line[:1] in _MARKER_PREFIXES:
            continue
        fields = [to_text(decode_token(f)) for f in line.split(b",")]
        fields += [""] * (8 - len(fields))
        if not fields[0].strip() and not fields[1].strip():
            continue
        result.shortcuts.append(Shortcut(*fields[:8]))

    return result


def write_vst(vst: VstFile, path: str | Path | None = None) -> Path:
    """把 VstFile 写回 .vst 文件（与原版格式一致：标题行后直接是快捷项行）。"""
    path = Path(path) if path else vst.path
    lines = [f"{vst.version},{vst.date},{vst.category_id},{vst.declared_count}".encode("ascii")]
    if vst.category_raw:
        lines.append(b"+" + encode_text(vst.category_raw).encode("ascii"))
    else:
        lines.append(b"+" + encode_text(vst.path.stem).encode("ascii"))
    for s in vst.shortcuts:
        fields = [
            encode_text(s.name), encode_text(s.target), encode_text(s.icon),
            encode_text(s.param), encode_text(s.workdir), encode_text(s.window),
            encode_text(s.clicks), encode_text(s.reserved),
        ]
        lines.append(",".join(fields).encode("ascii"))
    path.write_bytes(b"\r\n".join(lines))
    return path


def load_user50(root: str | Path | None = None) -> dict[str, VstFile]:
    """加载 User50 目录下所有 .vst 文件；不传路径时自动探测原版目录。

    单个文件损坏/为空时跳过它，不影响其余栏目加载。
    """
    if root is None:
        import app_paths
        original = app_paths.original_dir()
        root = (original / "User50") if original is not None else Path("User50")
    root = Path(root)
    if not root.is_dir():
        return {}
    out: dict[str, VstFile] = {}
    for p in sorted(root.glob("*.vst")):
        try:
            out[p.name] = parse_vst(p)
        except (OSError, ValueError):
            continue
    return out


if __name__ == "__main__":
    import sys
    root = sys.argv[1] if len(sys.argv) > 1 else None
    for name, vst in load_user50(root).items():
        print(f"=== {name} | 分类={vst.category_name} | 声明项数={vst.declared_count} | 实际={len(vst.shortcuts)} ===")
        for s in vst.shortcuts[:5]:
            print(f"  {s.name} -> {s.target}")
