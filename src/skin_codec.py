# -*- coding: utf-8 -*-
r"""原版「音速启动」皮肤格式解析（Skin\*\*.bmp + Setup.ini）。

## 一、BMP 加密（已完全破解）

每个 ``.bmp`` 只有**前 54 字节（BMP 文件头 + BITMAPINFOHEADER）被加密**，
像素数据从第 54 字节起是明文。密钥流不是单一常量，而是一个 54 字节的**镜像**结构：

===========  ==========================================
字节区间      异或的密钥
===========  ==========================================
0 – 15       ``key[i]``          正向
16 – 31      ``0``               不加密（width/height/bpp 就在这里，明文）
32 – 47      ``key[47 - i]``     **反向**
48 – 53      ``0``               不加密（ClrUsed / ClrImportant）
===========  ==========================================

其中 ``key[0..15]`` 每个文件都不同（例如 Bar.bmp = ED×16、S_Normal.bmp = 0F×16、
Close_Normal.bmp = ``18 28 94 18 28 94 18 27 90 67 70 AF 05 0C 36 C1``）。

好消息是**密钥不用找**：BMP 头的前 16 字节是固定格式，全部已知——
``'BM'`` + 文件大小 + ``0`` + 数据偏移 54 + biSize 40，直接
``key[i] = cipher[i] ^ 已知明文[i]`` 就能反推。

## 二、Setup.ini 数值编码（已完全破解）

值是十进制数字串的密文，规则与 ``.vst`` 相同但**多一个首字符**：

    明文数字串  ->  vst 编码（每字节 2 字符）
    写入文件时   ->  在最前面再加 1 个字符（混淆位，解析时丢弃）

所以 ``TnDsCqEpD`` 去掉首字符 ``T`` 得 ``nDsCqEpD``，
按 vst 规则解出 ``b"2400"`` → ``2400``（twips，= 160 px）。

## 三、单位

Setup.ini 里的位置/尺寸都是 **twips**（1 px = 15 twips），
颜色是十进制 RGB（``16777215`` = ``#FFFFFF``）。
"""
from __future__ import annotations

import struct
from dataclasses import dataclass, field
from pathlib import Path

import vst_codec

TWIPS = 15
BMP_HEADER = 54


class SkinError(Exception):
    pass


# ---------- BMP ----------
def _bmp_geometry(data: bytes) -> tuple[int, int, int]:
    """从密文里读几何信息（18–29 字节本来就是明文）。"""
    if len(data) < BMP_HEADER:
        raise SkinError(f"文件太小（{len(data)} 字节，BMP 头需要 54）")
    w, h, planes, bpp = struct.unpack_from("<iiHH", data, 18)
    if not (0 < w <= 4096 and 0 < abs(h) <= 4096):
        raise SkinError(f"尺寸异常 {w}x{h}")
    if planes != 1 or bpp not in (24, 32, 16):
        raise SkinError(f"格式异常 planes={planes} bpp={bpp}")
    return w, h, bpp


def decode_bmp(data: bytes) -> bytes:
    """把加密的皮肤 BMP 还原成标准 BMP 字节串。"""
    buf = bytearray(data)
    w, h, bpp = _bmp_geometry(data)

    # 已知的明文头（只有 biXPelsPerMeter / biYPelsPerMeter 未知，
    # 但不参与密钥推导，因为 38–45 用的是反向 key，可以由前 16 字节求出）
    plain = bytearray(BMP_HEADER)
    plain[0:2] = b"BM"
    plain[2:6] = struct.pack("<I", len(data))
    plain[10:14] = struct.pack("<I", BMP_HEADER)
    plain[14:18] = struct.pack("<I", 40)
    plain[18:22] = struct.pack("<i", w)
    plain[22:26] = struct.pack("<i", h)
    plain[26:28] = struct.pack("<H", 1)
    plain[28:30] = struct.pack("<H", bpp)
    stride = ((w * bpp + 31) // 32) * 4
    plain[34:38] = struct.pack("<I", stride * abs(h))

    key = bytes(data[i] ^ plain[i] for i in range(16))
    for i in range(16):
        buf[i] ^= key[i]
    for i in range(32, 48):
        buf[i] ^= key[47 - i]
    return bytes(buf)


def is_plain_bmp(data: bytes) -> bool:
    return data[:2] == b"BM"


def bmp_valid(data: bytes) -> bool:
    """判断一个文件到底是不是皮肤 BMP。

    原版皮肤目录里混着垃圾文件（例如 ``QQ_r5_c5.bmp`` 其实是一个
    ``<!DOCTYPE html>`` 网页），这类文件几何信息读不出来，直接排除。
    """
    try:
        _bmp_geometry(data)
    except (SkinError, struct.error):
        return False
    return True


def decode_bmp_file(path: str | Path, dst: str | Path | None = None) -> Path | None:
    """解密一个皮肤 BMP 并写盘，返回输出路径。"""
    p = Path(path)
    raw = p.read_bytes()
    if is_plain_bmp(raw):
        out = raw
    else:
        out = decode_bmp(raw)
    target = Path(dst) if dst else p.with_suffix(".decoded.bmp")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(out)
    return target


# ---------- Setup.ini ----------
def decode_value(token: str) -> int | None:
    """解 Setup.ini 里的一个值：丢弃首字符后按 vst 规则解码为十进制数。"""
    token = (token or "").strip()
    if not token:
        return None
    # 纯数字直接返回（有些皮肤可能不编码）
    if token.isdigit():
        return int(token)
    body = token[1:] if len(token) > 2 else ""
    if not body:
        return None
    raw = vst_codec.decode_token(body)
    if not raw:
        return None
    try:
        text = raw.decode("ascii")
    except UnicodeDecodeError:
        return None
    text = text.strip().strip("\x00")
    if not text or not text.lstrip("-").isdigit():
        return None
    try:
        return int(text)
    except ValueError:
        return None


def parse_setup_ini(text: str) -> dict[str, int]:
    """解析 Setup.ini 文本（GBK 已解码），返回 {键: 数值}。"""
    out: dict[str, int] = {}
    for line in text.replace("\r\n", "\n").split("\n"):
        line = line.strip()
        if not line or line.startswith("'") or line.startswith("["):
            continue
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if not k:
            continue
        val = decode_value(v)
        if val is not None:
            out[k] = val
    return out


# ---------- 皮肤 ----------
@dataclass
class Skin:
    """一个皮肤目录：BMP 资源 + Setup.ini 参数。"""

    root: Path
    params: dict[str, int] = field(default_factory=dict)
    bmps: dict[str, Path] = field(default_factory=dict)
    icons: dict[str, Path] = field(default_factory=dict)
    bad: dict[str, str] = field(default_factory=dict)
    error: str | None = None

    @property
    def name(self) -> str:
        return self.root.name

    @property
    def ok(self) -> bool:
        return self.error is None and bool(self.bmps)

    def px(self, key: str, default: int = 0) -> int:
        """取一个 twips 参数并换算成像素。"""
        v = self.params.get(key)
        return default if v is None else v // TWIPS

    def color(self, key: str, default: int = 0) -> int:
        """取一个十进制 RGB 颜色。"""
        return int(self.params.get(key, default))

    def bmp(self, name: str) -> Path | None:
        return self.bmps.get(name.lower())

    def image(self, name: str):
        """解密并返回 PIL Image（缓存由调用方负责）。"""
        p = self.bmp(name)
        if p is None:
            return None
        try:
            import io as _io

            from PIL import Image

            raw = p.read_bytes()
            if is_plain_bmp(raw):
                return Image.open(_io.BytesIO(raw))
            return Image.open(_io.BytesIO(decode_bmp(raw)))
        except Exception:
            return None

    # ---- 九宫格拼装 ----
    def _rgb(self, name: str):
        im = self.image(name)
        if im is None:
            return None
        return im.convert("RGB")

    def mark_rgb(self) -> tuple[int, int, int]:
        """透明色（Setup.ini 的 MarkColor，默认洋红 FF00FF）。"""
        v = self.color("MarkColor", 0xFF00FF) & 0xFFFFFF
        return (v & 0xFF, (v >> 8) & 0xFF, (v >> 16) & 0xFF)

    def title_buttons(self) -> list[tuple[str, object, int, int]]:
        """标题栏按钮：(名字, 图片, 距右边缘的偏移, 距顶部的偏移)。

        原版标题栏只有三个按钮：最小化 / 皮肤 / 关闭（没有最大化，
        ``Max_Normal.bmp`` 在 Vista-Black 里是 48 字节的空占位）。
        实测坐标（窗口宽 232）：min 在 x=131、skin 在 x=155、close 在 x=180，
        换算成“距右边缘”就是 101 / 77 / 52。
        """
        out = []
        for label, name, off, top_key in (
                ("min", "min_normal.bmp", 101, "CmdMinTop"),
                ("skin", "skin_normal.bmp", 77, "CmdSkinTop"),
                ("close", "close_normal.bmp", 52, "CmdCloseTop")):
            im = self._rgb(name)
            if im is not None:
                out.append((label, im, off, self.params.get(top_key, 1) or 1))
        return out

    def render_frame(self, width: int, height: int, top_h: int = 92,
                     bottom_h: int = 54):
        """把皮肤拼成一整张窗口外框（RGBA，洋红色已转透明）。

        结构（与原版实测逐像素一致）：

        ::

            ┌────────┬──────────────┬────────┐
            │ skin-5 │  skin-2 平铺  │ skin-6 │  top_h=92
            ├────────┼──────────────┼────────┤
            │ 左边框 │   内容底色    │ 右边框 │  可拉伸
            ├────────┼──────────────┼────────┤
            │ skin-7 │ skin-7 平铺   │ skin-8 │  bottom_h=54
            └────────┴──────────────┴────────┘
        """
        from PIL import Image

        W, H = max(40, int(width)), max(40, int(height))
        top_h = min(top_h, max(1, H // 2))
        bottom_h = min(bottom_h, max(1, H - top_h))

        tl = self._rgb("skin-5.bmp")
        tm = self._rgb("skin-2.bmp")
        tr = self._rgb("skin-6.bmp")
        bl = self._rgb("skin-7.bmp")
        br = self._rgb("skin-8.bmp")
        if tl is None or tr is None:
            raise SkinError("缺少 skin-5/skin-6，无法拼装外框")

        top_h = min(top_h, tl.height)
        if bl is not None:
            bottom_h = min(bottom_h, bl.height)

        # 内容底色：ListColor（十进制 RGB）
        fill = self.color("ListColor", 0xF8F8F8) & 0xFFFFFF
        canvas = Image.new("RGB", (W, H), (fill & 0xFF, (fill >> 8) & 0xFF, (fill >> 16) & 0xFF))

        def tile(dst, src, box, x0, x1, y0):
            """把 src 的 box 区域横向平铺/拉伸到 [x0,x1)。"""
            if x1 <= x0:
                return
            piece = src.crop(box)
            if piece.width == 0 or piece.height == 0:
                return
            if piece.width == (x1 - x0):
                dst.paste(piece, (x0, y0))
            else:
                dst.paste(piece.resize((x1 - x0, piece.height), Image.Resampling.BILINEAR),
                          (x0, y0))

        # 上带
        canvas.paste(tl.crop((0, 0, tl.width, top_h)), (0, 0))
        right_x = W - tr.width
        if right_x > tl.width:
            src = tm if tm is not None else tl
            tile(canvas, src, (0, 0, src.width, top_h), tl.width, right_x, 0)
        canvas.paste(tr.crop((0, 0, tr.width, top_h)), (max(0, right_x), 0))

        # 下带
        by = H - bottom_h
        if bl is not None and by > top_h:
            canvas.paste(bl.crop((0, 0, bl.width, bottom_h)), (0, by))
            b_right = W - (br.width if br is not None else 0)
            src = bl if bl.width > 6 else (br if br is not None else bl)
            tile(canvas, src, (max(0, src.width - 8), 0, src.width, bottom_h),
                 bl.width, b_right, by)
            if br is not None:
                canvas.paste(br.crop((0, 0, br.width, bottom_h)), (max(0, b_right), by))

        # 左右边框（中间段用上带的边框列直接拉伸）
        if by > top_h:
            lw = 5 if tl.width >= 8 else tl.width
            left_col = tl.crop((0, top_h - 2, lw, top_h - 1))
            canvas.paste(left_col.resize((lw, by - top_h), Image.Resampling.NEAREST), (0, top_h))
            if tr.width >= 8:
                rw = 5
                right_col = tr.crop((tr.width - rw, top_h - 2, tr.width, top_h - 1))
                canvas.paste(right_col.resize((rw, by - top_h), Image.Resampling.NEAREST),
                             (W - rw, top_h))

        # 标题栏按钮（皮肤自带）
        for _label, im, off, top in self.title_buttons():
            x = W - off
            if 0 <= x <= W - im.width:
                canvas.paste(im, (x, top))

        # 洋红透明色 -> alpha 0
        # 以前用 Python 双层循环逐像素判断，一张整窗图要 24–26 ms；
        # 改成通道差 + point 阈值，整张图在 C 层完成。
        from PIL import ImageChops

        rgba = canvas.convert("RGBA")
        mark = self.mark_rgb()
        diff = ImageChops.difference(rgba.convert("RGB"),
                                     Image.new("RGB", rgba.size, mark))
        # 三个通道里差得最多的那个决定是否在容差内
        delta = ImageChops.lighter(diff.getchannel("R"), diff.getchannel("G"))
        delta = ImageChops.lighter(delta, diff.getchannel("B"))
        # 容差 6 内的颜色算透明（和原来的 abs(r-mark)<=6 等价）
        mask = delta.point(lambda v: 255 if v <= 6 else 0)
        rgba.putalpha(ImageChops.multiply(rgba.getchannel("A"),
                                          ImageChops.invert(mask)))
        return rgba


def load_skin(root: str | Path) -> Skin:
    """加载一个皮肤目录。"""
    r = Path(root)
    skin = Skin(root=r)
    if not r.is_dir():
        skin.error = f"目录不存在：{r}"
        return skin
    for p in r.iterdir():
        try:
            low = p.name.lower()
            if p.suffix.lower() == ".bmp":
                try:
                    raw = p.read_bytes()
                except OSError as exc:
                    skin.bad[low] = f"读取失败：{exc}"
                    continue
                if bmp_valid(raw):
                    skin.bmps[low] = p
                else:
                    skin.bad[low] = "不是合法 BMP（尺寸/位深读不出）"
            elif p.suffix.lower() == ".ico":
                skin.icons[low] = p
        except OSError:
            continue
    ini = r / "Setup.ini"
    if ini.is_file():
        try:
            raw = ini.read_bytes()
            for enc in ("gbk", "utf-8-sig", "utf-8", "latin-1"):
                try:
                    skin.params = parse_setup_ini(raw.decode(enc))
                    break
                except UnicodeDecodeError:
                    continue
        except OSError as exc:
            skin.error = f"读 Setup.ini 失败：{exc}"
    if not skin.bmps:
        skin.error = "目录里没有 .bmp"
    return skin


def list_skins(root: str | Path) -> list[Skin]:
    """列出皮肤根目录下所有皮肤。"""
    r = Path(root)
    if not r.is_dir():
        return []
    out = []
    for d in sorted(r.iterdir()):
        if d.is_dir() and any(d.glob("*.bmp")):
            out.append(load_skin(d))
    return out
