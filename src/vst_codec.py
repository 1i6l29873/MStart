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


def encode_byte(value: int, rnd: int = 0) -> str:
    """把一个明文字节编码为 2 个密文字符（rnd 控制等价编码的随机性）。"""
    v = value & 0xFF
    for j in range(BASE):
        p1 = (j + rnd) % BASE
        for p2 in range(BASE):
            if ((((p2 >> 3) * BASE + p1) ^ (p2 & 7)) & 0xFF) == v:
                return CHARS[p1] + CHARS[p2]
    raise ValueError(f"无法编码字节 {value}")


def encode_text(text: str | bytes, rnd: int = 0) -> str:
    """把文本编码为 VStart 密文。str 按 GBK 编码，bytes 原样处理。"""
    raw = text.encode("gbk") if isinstance(text, str) else bytes(text)
    return "".join(encode_byte(b, rnd) for b in raw)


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
    header_extra: list[str] = field(default_factory=list)
    shortcuts: list[Shortcut] = field(default_factory=list)

    @property
    def category_name(self) -> str:
        return to_text(self.category_raw) or self.path.stem


def parse_vst(path: str | Path) -> VstFile:
    """解析一个 .vst 文件。"""
    path = Path(path)
    lines = path.read_bytes().split(b"\r\n")
    if not lines:
        raise ValueError("空文件")

    head = lines[0].decode("ascii", errors="replace").split(",")
    result = VstFile(
        path=path,
        version=head[0] if head else "",
        date=head[1] if len(head) > 1 else "",
        category_id=head[2] if len(head) > 2 else "",
        declared_count=head[3] if len(head) > 3 else "",
    )

    # 第 1 行是以 '+' 开头的分类/密码定义行，跳过 '+' 后解码
    if len(lines) > 1 and lines[1]:
        cat = lines[1]
        if cat[:1] == b"+":
            cat = cat[1:]
        result.category_raw = decode_token(cat)

    # 第 2 行可能是空行或附加信息
    if len(lines) > 2 and lines[2] and not lines[2][:1] == b"+":
        extra = decode_token(lines[2])
        if extra:
            result.header_extra = [to_text(extra)]

    for line in lines[2:]:
        if not line or line[:1] == b"+":
            continue
        fields = [to_text(decode_token(f)) for f in line.split(b",")]
        fields += [""] * (8 - len(fields))
        result.shortcuts.append(Shortcut(*fields[:8]))

    return result


def write_vst(vst: VstFile, path: str | Path | None = None) -> Path:
    """把 VstFile 写回 .vst 文件（保持原版格式）。"""
    path = Path(path) if path else vst.path
    lines = [f"{vst.version},{vst.date},{vst.category_id},{vst.declared_count}".encode("ascii")]
    if vst.category_raw:
        lines.append(b"+" + encode_text(vst.category_raw).encode("ascii"))
    else:
        lines.append(b"+" + encode_text(vst.path.stem).encode("ascii"))
    lines.append(b"")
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
    """加载 User50 目录下所有 .vst 文件；不传路径时自动探测原版目录。"""
    if root is None:
        import app_paths
        original = app_paths.original_dir()
        root = (original / "User50") if original is not None else Path("User50")
    root = Path(root)
    if not root.is_dir():
        return {}
    return {p.name: parse_vst(p) for p in sorted(root.glob("*.vst"))}


if __name__ == "__main__":
    import sys
    root = sys.argv[1] if len(sys.argv) > 1 else None
    for name, vst in load_user50(root).items():
        print(f"=== {name} | 分类={vst.category_name} | 声明项数={vst.declared_count} | 实际={len(vst.shortcuts)} ===")
        for s in vst.shortcuts[:5]:
            print(f"  {s.name} -> {s.target}")
