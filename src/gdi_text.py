# -*- coding: utf-8 -*-
"""GDI 文字渲染：把文字画成 1-bit 掩码位图。

原版是 VB6 程序，界面上的文字全部走 GDI。小字号（如宋体 12px）时 GDI
直接用字体里内嵌的位图字形，边缘是硬的；而 Tk 的 create_text 走 ClearType、
PIL 的 FreeType 又带自己的 hinting，两者笔画位置都和 GDI 差 1 像素。
要 1:1 复刻就只能同样用 GDI 画，所以这里用 ctypes 调 gdi32 拿真实字形。
"""
from __future__ import annotations

import ctypes
from ctypes import wintypes

from PIL import Image

_gdi32 = None


def _gdi():
    """gdi32 句柄在 64 位下是 8 字节，必须显式声明原型，否则 ctypes 按
    int(4 字节) 传递会抛 OverflowError。"""
    global _gdi32
    if _gdi32 is None:
        g = ctypes.windll.gdi32
        HDC = wintypes.HDC
        HANDLE = wintypes.HANDLE
        g.CreateCompatibleDC.argtypes = [HDC]
        g.CreateCompatibleDC.restype = HDC
        g.DeleteDC.argtypes = [HDC]
        g.DeleteDC.restype = wintypes.BOOL
        g.CreateDIBSection.argtypes = [HDC, ctypes.c_void_p, wintypes.UINT,
                                       ctypes.POINTER(ctypes.c_void_p), HANDLE, wintypes.DWORD]
        g.CreateDIBSection.restype = HANDLE
        g.SelectObject.argtypes = [HDC, HANDLE]
        g.SelectObject.restype = HANDLE
        g.DeleteObject.argtypes = [HANDLE]
        g.DeleteObject.restype = wintypes.BOOL
        g.CreateFontIndirectA.argtypes = [ctypes.c_void_p]
        g.CreateFontIndirectA.restype = HANDLE
        g.SetBkMode.argtypes = [HDC, ctypes.c_int]
        g.SetBkMode.restype = ctypes.c_int
        g.SetTextColor.argtypes = [HDC, wintypes.DWORD]
        g.SetTextColor.restype = wintypes.DWORD
        g.TextOutW.argtypes = [HDC, ctypes.c_int, ctypes.c_int, wintypes.LPCWSTR, ctypes.c_int]
        g.TextOutW.restype = wintypes.BOOL
        g.GetTextExtentPoint32W.argtypes = [HDC, wintypes.LPCWSTR, ctypes.c_int,
                                            ctypes.POINTER(wintypes.SIZE)]
        g.GetTextExtentPoint32W.restype = wintypes.BOOL
        g.GdiFlush.argtypes = []
        g.GdiFlush.restype = wintypes.BOOL
        _gdi32 = g
    return _gdi32


class _LOGFONTA(ctypes.Structure):
    _fields_ = [
        ("lfHeight", wintypes.LONG),
        ("lfWidth", wintypes.LONG),
        ("lfEscapement", wintypes.LONG),
        ("lfOrientation", wintypes.LONG),
        ("lfWeight", wintypes.LONG),
        ("lfItalic", wintypes.BYTE),
        ("lfUnderline", wintypes.BYTE),
        ("lfStrikeOut", wintypes.BYTE),
        ("lfCharSet", wintypes.BYTE),
        ("lfOutPrecision", wintypes.BYTE),
        ("lfClipPrecision", wintypes.BYTE),
        ("lfQuality", wintypes.BYTE),
        ("lfPitchAndFamily", wintypes.BYTE),
        ("lfFaceName", wintypes.CHAR * 32),
    ]


class _BITMAPINFOHEADER(ctypes.Structure):
    _fields_ = [
        ("biSize", wintypes.DWORD),
        ("biWidth", wintypes.LONG),
        ("biHeight", wintypes.LONG),
        ("biPlanes", wintypes.WORD),
        ("biBitCount", wintypes.WORD),
        ("biCompression", wintypes.DWORD),
        ("biSizeImage", wintypes.DWORD),
        ("biXPelsPerMeter", wintypes.LONG),
        ("biYPelsPerMeter", wintypes.LONG),
        ("biClrUsed", wintypes.DWORD),
        ("biClrImportant", wintypes.DWORD),
    ]


GB2312_CHARSET = 134
TRANSPARENT = 1

# 复用的 DC + 字体缓存：原来每次 measure() 都要 CreateCompatibleDC +
# CreateFontIndirectA + DeleteObject + DeleteDC，一次列表重绘要调几十上百次
# （_fit_label 还会按字符逐次量宽），GDI 对象的创建销毁成了文字渲染的大头。
# 字体只跟 (face, height, weight, underline) 有关，建一次常驻即可。
# 只在主线程（Tk 渲染）使用。
_CTX_CACHE: dict[tuple[str, int, int, bool], tuple] = {}


def _ctx(face: str, height: int, weight: int, underline: bool):
    """返回 (hdc, hfont)，已把字体选进 DC；失败返回 None。"""
    key = (face, height, weight, underline)
    got = _CTX_CACHE.get(key)
    if got is not None:
        return got
    gdi = _gdi()
    hdc = gdi.CreateCompatibleDC(0)
    if not hdc:
        return None
    lf = _LOGFONTA()
    lf.lfHeight = -height
    lf.lfWeight = weight
    lf.lfCharSet = GB2312_CHARSET
    lf.lfUnderline = 1 if underline else 0
    lf.lfFaceName = face.encode("gbk", "replace")
    hfont = gdi.CreateFontIndirectA(ctypes.byref(lf))
    gdi.SelectObject(hdc, hfont)
    _CTX_CACHE[key] = (hdc, hfont)
    return _CTX_CACHE[key]


def measure(text: str, face: str = "宋体", height: int = 12, weight: int = 400,
            underline: bool = False) -> tuple[int, int]:
    """返回 (宽, 高) 的字符步进尺寸，失败返回 (0, 0)。"""
    ctx = _ctx(face, height, weight, underline)
    if ctx is None:
        return (0, 0)
    hdc = ctx[0]
    size = wintypes.SIZE()
    if not _gdi().GetTextExtentPoint32W(hdc, text, len(text), ctypes.byref(size)):
        return (0, 0)
    return (size.cx, size.cy)


def render_mask(text: str, face: str = "宋体", height: int = 12, weight: int = 400,
                pad: int = 2, underline: bool = False):
    """把文字画到内存 DIB，返回裁到墨迹的 ``L`` 掩码（白=字，黑=底）。

    失败（非 Windows、字体缺失等）返回 None，调用方自行降级。
    """
    if not text:
        return None
    gdi = _gdi()
    tw, th = measure(text, face, height, weight, underline)
    if tw <= 0 or th <= 0:
        return None
    w, h = tw + pad * 2, th + pad * 2 + (2 if underline else 0)

    hdc = gdi.CreateCompatibleDC(0)
    if not hdc:
        return None
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bits = ctypes.c_void_p()
    hbmp = gdi.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), 0, 0)
    if not hbmp:
        gdi.DeleteDC(hdc)
        return None
    gdi.SelectObject(hdc, hbmp)

    ctx = _ctx(face, height, weight, underline)
    hfont = ctx[1] if ctx is not None else None
    old = gdi.SelectObject(hdc, hfont) if hfont else None

    try:
        gdi.SetBkMode(hdc, TRANSPARENT)
        gdi.SetTextColor(hdc, 0x00FFFFFF)
        gdi.TextOutW(hdc, pad, pad, text, len(text))
        gdi.GdiFlush()
        raw = ctypes.string_at(bits, w * h * 4)
        img = Image.frombytes("RGB", (w, h), raw, "raw", "BGRX")
    finally:
        if old:
            gdi.SelectObject(hdc, old)
        gdi.DeleteObject(hbmp)
        gdi.DeleteDC(hdc)

    mask = img.convert("L")
    box = mask.getbbox()
    if not box:
        return None
    return mask.crop(box)


def render_rgba(text: str, face: str = "宋体", height: int = 12, weight: int = 400,
                color: tuple[int, int, int] = (255, 255, 255), underline: bool = False):
    """指定颜色的透明底 RGBA 贴图，可直接叠到皮肤上。"""
    mask = render_mask(text, face, height, weight, underline=underline)
    if mask is None:
        return None
    out = Image.new("RGBA", mask.size, (color[0], color[1], color[2], 0))
    out.putalpha(mask)
    return out


def render_block(text: str, face: str = "宋体", height: int = 12, weight: int = 400,
                 color: tuple[int, int, int] = (0, 0, 0), underline: bool = False,
                 extra: int = 4):
    """不裁墨迹的整块文字贴图：左上角就是 GDI 的 TextOut 原点。

    列表行必须用这个版本——裁到墨迹会丢掉字形自带的上/左偏移，
    中英文混排时行基线就会对不齐。
    """
    if not text:
        return None
    tw, th = measure(text, face, height, weight, underline)
    if tw <= 0 or th <= 0:
        return None
    w, h = tw + 2, th + extra
    gdi = _gdi()
    hdc = gdi.CreateCompatibleDC(0)
    if not hdc:
        return None
    bmi = _BITMAPINFOHEADER()
    bmi.biSize = ctypes.sizeof(_BITMAPINFOHEADER)
    bmi.biWidth = w
    bmi.biHeight = -h
    bmi.biPlanes = 1
    bmi.biBitCount = 32
    bits = ctypes.c_void_p()
    hbmp = gdi.CreateDIBSection(hdc, ctypes.byref(bmi), 0, ctypes.byref(bits), 0, 0)
    if not hbmp:
        gdi.DeleteDC(hdc)
        return None
    gdi.SelectObject(hdc, hbmp)

    ctx = _ctx(face, height, weight, underline)
    hfont = ctx[1] if ctx is not None else None
    old = gdi.SelectObject(hdc, hfont) if hfont else None

    try:
        gdi.SetBkMode(hdc, TRANSPARENT)
        gdi.SetTextColor(hdc, 0x00FFFFFF)
        gdi.TextOutW(hdc, 0, 0, text, len(text))
        gdi.GdiFlush()
        raw = ctypes.string_at(bits, w * h * 4)
        img = Image.frombytes("RGB", (w, h), raw, "raw", "BGRX")
    finally:
        if old:
            gdi.SelectObject(hdc, old)
        gdi.DeleteObject(hbmp)
        gdi.DeleteDC(hdc)

    mask = img.convert("L")
    if not mask.getbbox():
        return None
    out = Image.new("RGBA", (w, h), (color[0], color[1], color[2], 0))
    out.putalpha(mask)
    return out
