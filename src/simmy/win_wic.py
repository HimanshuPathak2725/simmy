"""Pure-Python + Windows WIC (windowscodecs.dll) cross-platform imaging module.

Zero third-party dependencies (stdlib only: ctypes, math, struct, time, zlib).
Provides:
- `RawImage`: RGB / RGBA / L image container with crop, bilinear resize, drawing,
  premultiplied BGRA conversion (for Win32 UpdateLayeredWindow), and codec methods.
- Standards-compliant pure-Python PNG (filter types 0..4) and Baseline DCT JPEG
  encoder/decoder (SOF0, 1/3 components, 4:4:4/4:2:2/4:2:0, DRI/RST0-7) plus
  strict dimension/bomb probing (`probe_jpeg`, `probe_png`, `probe_image`).
- Windows Microsoft-signed WIC COM backend (`wic_encode_jpeg`, `wic_encode_png`,
  `wic_decode_image`, `wic_resize`) with full COM ABI structures & vtable constants
  exposed cross-platform for Linux ABI tests and automatic pure-Python fallback.
- Pure-Python image diff & adaptive tile-masked `pixel_settle`.
"""

from __future__ import annotations

import ctypes
import math
import re
import struct
import sys
import time
import zlib
from typing import Callable

IS_WIN = sys.platform == "win32"

DEFAULT_MAX_PIXELS = 16_000_000

_MODE_CHANNELS: dict[str, int] = {"L": 1, "RGB": 3, "RGBA": 4}

_NAMED_COLORS: dict[str, tuple[int, int, int, int]] = {
    "black": (0, 0, 0, 255),
    "white": (255, 255, 255, 255),
    "red": (255, 0, 0, 255),
    "green": (0, 128, 0, 255),
    "lime": (0, 255, 0, 255),
    "blue": (0, 0, 255, 255),
    "navy": (0, 0, 128, 255),
    "maroon": (128, 0, 0, 255),
    "olive": (128, 128, 0, 255),
    "silver": (192, 192, 192, 255),
    "gray": (128, 128, 128, 255),
    "grey": (128, 128, 128, 255),
    "darkgray": (169, 169, 169, 255),
    "darkgrey": (169, 169, 169, 255),
    "lightgray": (211, 211, 211, 255),
    "lightgrey": (211, 211, 211, 255),
    "yellow": (255, 255, 0, 255),
    "cyan": (0, 255, 255, 255),
    "aqua": (0, 255, 255, 255),
    "magenta": (255, 0, 255, 255),
    "fuchsia": (255, 0, 255, 255),
    "orange": (255, 165, 0, 255),
    "teal": (0, 128, 128, 255),
    "purple": (128, 0, 128, 255),
    "pink": (255, 192, 203, 255),
    "brown": (165, 42, 42, 255),
    "gold": (255, 215, 0, 255),
    "indigo": (75, 0, 130, 255),
    "violet": (238, 130, 238, 255),
    "coral": (255, 127, 80, 255),
    "salmon": (250, 128, 114, 255),
    "crimson": (220, 20, 60, 255),
    "darkblue": (0, 0, 139, 255),
    "darkgreen": (0, 100, 0, 255),
    "darkred": (139, 0, 0, 255),
    "lightblue": (173, 216, 230, 255),
    "lightgreen": (144, 238, 144, 255),
    "skyblue": (135, 206, 235, 255),
    "transparent": (0, 0, 0, 0),
}

# Precomputed BT.601 fixed-point luma tables: (77*R + 150*G + 29*B + 128) >> 8
_LUMA_R = tuple(77 * i + 128 for i in range(256))
_LUMA_G = tuple(150 * i for i in range(256))
_LUMA_B = tuple(29 * i for i in range(256))


# ===========================================================================
# Windows WIC COM ABI Definitions (cross-platform verifiable on Linux)
# ===========================================================================

COINIT_MULTITHREADED = 0x0
CLSCTX_INPROC_SERVER = 0x1
S_OK = 0
S_FALSE = 1
RPC_E_CHANGED_MODE = -2147417850  # 0x80010106
WICDecodeMetadataCacheOnLoad = 0x1
WICBitmapEncoderNoCache = 0x2
WICBitmapDitherTypeNone = 0x0
WICBitmapPaletteTypeCustom = 0x0
WICBitmapInterpolationModeFant = 0x3
WICBitmapInterpolationModeLinear = 0x1
STREAM_SEEK_SET = 0
STREAM_SEEK_END = 2
VT_R4 = 4  # 32-bit IEEE float (for JPEG ImageQuality property)


class GUID(ctypes.Structure):
    """16-byte Win32 COM GUID structure."""

    _fields_ = [
        ("Data1", ctypes.c_uint32),
        ("Data2", ctypes.c_uint16),
        ("Data3", ctypes.c_uint16),
        ("Data4", ctypes.c_ubyte * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> GUID:
        s = text.strip().strip("{}").replace("-", "")
        if len(s) != 32:
            raise ValueError(f"invalid GUID string: {text!r}")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (ctypes.c_ubyte * 8)(*(int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)))
        return cls(d1, d2, d3, d4)

    def to_bytes(self) -> bytes:
        return bytes(self)


class WICRect(ctypes.Structure):
    """16-byte Win32 WICRect structure."""

    _fields_ = [
        ("X", ctypes.c_int32),
        ("Y", ctypes.c_int32),
        ("Width", ctypes.c_int32),
        ("Height", ctypes.c_int32),
    ]


class PROPBAG2(ctypes.Structure):
    """Win32 PROPBAG2 structure for IPropertyBag2::Write."""

    _fields_ = [
        ("dwType", ctypes.c_uint32),
        ("vt", ctypes.c_uint16),
        ("cfType", ctypes.c_uint16),
        ("dwHint", ctypes.c_uint32),
        ("pstrName", ctypes.c_wchar_p),
        ("clsid", GUID),
    ]


class _VARIANT_UNION(ctypes.Union):
    _fields_ = [
        ("bVal", ctypes.c_ubyte),
        ("iVal", ctypes.c_int16),
        ("lVal", ctypes.c_int32),
        ("fltVal", ctypes.c_float),
        ("dblVal", ctypes.c_double),
        ("pVal", ctypes.c_void_p),
        ("_pad", ctypes.c_void_p * 2),
    ]


class VARIANT(ctypes.Structure):
    """Win32 COM VARIANT structure (24 bytes on 64-bit, 16 bytes on 32-bit)."""

    _fields_ = [
        ("vt", ctypes.c_uint16),
        ("wReserved1", ctypes.c_uint16),
        ("wReserved2", ctypes.c_uint16),
        ("wReserved3", ctypes.c_uint16),
        ("val", _VARIANT_UNION),
    ]


# Official Windows SDK wincodec.h GUIDs
CLSID_WICImagingFactory = GUID.from_string("{CACAF262-9370-4615-A13B-9F5539DA4C0A}")
IID_IWICImagingFactory = GUID.from_string("{EC5EC8A9-C395-4314-9C77-54D7A935FF70}")
GUID_ContainerFormatJpeg = GUID.from_string("{19E4A5AA-5662-4FC5-A0C0-1758028E1057}")
GUID_ContainerFormatPng = GUID.from_string("{1B7CFAF4-713F-473C-BBCD-6137425FAEAF}")

# Indexed formats
GUID_WICPixelFormat1bppIndexed = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC901}")
GUID_WICPixelFormat2bppIndexed = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC902}")
GUID_WICPixelFormat4bppIndexed = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC903}")
GUID_WICPixelFormat8bppIndexed = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC904}")

# Grayscale formats
GUID_WICPixelFormatBlackWhite = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC905}")
GUID_WICPixelFormat2bppGray = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC906}")
GUID_WICPixelFormat4bppGray = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC907}")
GUID_WICPixelFormat8bppGray = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC908}")
GUID_WICPixelFormat16bppGray = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90B}")
GUID_WICPixelFormat32bppGrayFloat = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC911}")
GUID_WICPixelFormat16bppGrayFixedPoint = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC913}")
GUID_WICPixelFormat16bppGrayHalf = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC93E}")
GUID_WICPixelFormat32bppGrayFixedPoint = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC93F}")
GUID_WICPixelFormat8bppY = GUID.from_string("{91B4DB54-2DF9-42F0-B449-2909BB3DF88E}")

# Non-alpha color formats
GUID_WICPixelFormat24bppBGR = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90C}")
GUID_WICPixelFormat24bppRGB = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90D}")
GUID_WICPixelFormat32bppBGR = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90E}")
GUID_WICPixelFormat32bppRGB = GUID.from_string("{D98C6B95-3EFE-47D6-BB25-EB1748AB0CF1}")
GUID_WICPixelFormat48bppRGB = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC915}")
GUID_WICPixelFormat48bppBGR = GUID.from_string("{E605A384-B468-46CE-BB2E-36F180E64313}")
GUID_WICPixelFormat32bppCMYK = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC91C}")

# Explicit alpha formats
GUID_WICPixelFormat8bppAlpha = GUID.from_string("{E6CD0116-EEBA-4161-AA85-27DD9FB3A895}")
GUID_WICPixelFormat16bppBGRA5551 = GUID.from_string("{05EC7C2B-F1E6-4961-AD46-E1CC810A87D2}")
GUID_WICPixelFormat32bppBGRA = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90F}")
GUID_WICPixelFormat32bppPBGRA = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC910}")
GUID_WICPixelFormat32bppRGBA = GUID.from_string("{F5C7AD2D-6A8D-43DD-A7A8-A29935261AE9}")
GUID_WICPixelFormat32bppPRGBA = GUID.from_string("{3CC4A650-A527-4D37-A916-3142C7EBEDBA}")
GUID_WICPixelFormat64bppRGBA = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC916}")
GUID_WICPixelFormat64bppBGRA = GUID.from_string("{1562FF7C-D352-46F9-979E-42976B792246}")
GUID_WICPixelFormat64bppPRGBA = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC917}")
GUID_WICPixelFormat64bppPBGRA = GUID.from_string("{8C518E8E-A4EC-468B-AE70-C9A35A9C5530}")
GUID_WICPixelFormat64bppRGBAFixedPoint = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC91D}")
GUID_WICPixelFormat64bppBGRAFixedPoint = GUID.from_string("{356DE33C-54D2-4A23-BB04-9B7BF9B1D42D}")
GUID_WICPixelFormat64bppRGBAHalf = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC93A}")
GUID_WICPixelFormat64bppPRGBAHalf = GUID.from_string("{58AD26C2-C623-4D9D-B320-387E49F8C442}")
GUID_WICPixelFormat128bppRGBAFloat = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC919}")
GUID_WICPixelFormat128bppPRGBAFloat = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC91A}")
GUID_WICPixelFormat128bppRGBAFixedPoint = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC91E}")
GUID_WICPixelFormat32bppRGBA1010102 = GUID.from_string("{25238D72-FCF9-4522-B514-5578E5AD55E0}")
GUID_WICPixelFormat32bppRGBA1010102XR = GUID.from_string("{00DE6B9A-C101-434B-B502-D0165EE1122C}")
GUID_WICPixelFormat32bppR10G10B10A2 = GUID.from_string("{604E1BB5-8A3C-4B65-B11C-BC0B8DD75B7F}")
GUID_WICPixelFormat32bppR10G10B10A2HDR10 = GUID.from_string("{9C215C5D-1ACC-4F0E-A4BC-70FB3AE8FD28}")
GUID_WICPixelFormat40bppCMYKAlpha = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC92C}")
GUID_WICPixelFormat80bppCMYKAlpha = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC92D}")

_WIC_GRAY_FORMAT_BYTES: frozenset[bytes] = frozenset(
    g.to_bytes()
    for g in (
        GUID_WICPixelFormatBlackWhite,
        GUID_WICPixelFormat2bppGray,
        GUID_WICPixelFormat4bppGray,
        GUID_WICPixelFormat8bppGray,
        GUID_WICPixelFormat16bppGray,
        GUID_WICPixelFormat32bppGrayFloat,
        GUID_WICPixelFormat16bppGrayFixedPoint,
        GUID_WICPixelFormat16bppGrayHalf,
        GUID_WICPixelFormat32bppGrayFixedPoint,
        GUID_WICPixelFormat8bppY,
    )
)

_WIC_ALPHA_FORMAT_BYTES: frozenset[bytes] = frozenset(
    g.to_bytes()
    for g in (
        GUID_WICPixelFormat8bppAlpha,
        GUID_WICPixelFormat16bppBGRA5551,
        GUID_WICPixelFormat32bppBGRA,
        GUID_WICPixelFormat32bppPBGRA,
        GUID_WICPixelFormat32bppRGBA,
        GUID_WICPixelFormat32bppPRGBA,
        GUID_WICPixelFormat64bppRGBA,
        GUID_WICPixelFormat64bppBGRA,
        GUID_WICPixelFormat64bppPRGBA,
        GUID_WICPixelFormat64bppPBGRA,
        GUID_WICPixelFormat64bppRGBAFixedPoint,
        GUID_WICPixelFormat64bppBGRAFixedPoint,
        GUID_WICPixelFormat64bppRGBAHalf,
        GUID_WICPixelFormat64bppPRGBAHalf,
        GUID_WICPixelFormat128bppRGBAFloat,
        GUID_WICPixelFormat128bppPRGBAFloat,
        GUID_WICPixelFormat128bppRGBAFixedPoint,
        GUID_WICPixelFormat32bppRGBA1010102,
        GUID_WICPixelFormat32bppRGBA1010102XR,
        GUID_WICPixelFormat32bppR10G10B10A2,
        GUID_WICPixelFormat32bppR10G10B10A2HDR10,
        GUID_WICPixelFormat40bppCMYKAlpha,
        GUID_WICPixelFormat80bppCMYKAlpha,
    )
)

_WIC_INDEXED_FORMAT_BYTES: frozenset[bytes] = frozenset(
    g.to_bytes()
    for g in (
        GUID_WICPixelFormat1bppIndexed,
        GUID_WICPixelFormat2bppIndexed,
        GUID_WICPixelFormat4bppIndexed,
        GUID_WICPixelFormat8bppIndexed,
    )
)


def _choose_wic_decode_target(src_guid: GUID, *, is_png: bool, has_trns: bool | None = None) -> tuple[GUID, str, int]:
    """Select WIC conversion target `(guid, mode, bpp)` preserving native pixel mode."""
    raw = src_guid.to_bytes()
    if raw in _WIC_GRAY_FORMAT_BYTES:
        return (GUID_WICPixelFormat8bppGray, "L", 1)
    if raw in _WIC_ALPHA_FORMAT_BYTES:
        return (GUID_WICPixelFormat32bppBGRA, "RGBA", 4)
    if raw in _WIC_INDEXED_FORMAT_BYTES and is_png and (has_trns is None or has_trns):
        return (GUID_WICPixelFormat32bppBGRA, "RGBA", 4)
    return (GUID_WICPixelFormat24bppRGB, "RGB", 3)


# COM Vtable slot indices (verified against Windows SDK wincodec.h / objidl.h / ocidl.h)
VTABLE_WIC_UNKNOWN_QUERYINTERFACE = 0
VTABLE_WIC_UNKNOWN_ADDREF = 1
VTABLE_WIC_UNKNOWN_RELEASE = 2

VTABLE_WIC_FACTORY_CREATE_DECODER_FROM_STREAM = 4
VTABLE_WIC_FACTORY_CREATE_ENCODER = 8
VTABLE_WIC_FACTORY_CREATE_FORMAT_CONVERTER = 10
VTABLE_WIC_FACTORY_CREATE_BITMAP_SCALER = 11
VTABLE_WIC_FACTORY_CREATE_BITMAP_FROM_MEMORY = 20

VTABLE_WIC_DECODER_GET_FRAME = 13

VTABLE_WIC_SOURCE_GET_SIZE = 3
VTABLE_WIC_SOURCE_GET_PIXEL_FORMAT = 4
VTABLE_WIC_SOURCE_COPY_PIXELS = 7

VTABLE_WIC_CONVERTER_INITIALIZE = 8
VTABLE_WIC_SCALER_INITIALIZE = 8

VTABLE_WIC_ENCODER_INITIALIZE = 3
VTABLE_WIC_ENCODER_CREATE_NEW_FRAME = 10
VTABLE_WIC_ENCODER_COMMIT = 11

VTABLE_WIC_FRAME_ENCODE_INITIALIZE = 3
VTABLE_WIC_FRAME_ENCODE_SET_SIZE = 4
VTABLE_WIC_FRAME_ENCODE_SET_PIXEL_FORMAT = 6
VTABLE_WIC_FRAME_ENCODE_WRITE_PIXELS = 10
VTABLE_WIC_FRAME_ENCODE_COMMIT = 12

VTABLE_WIC_PROPBAG2_WRITE = 4
VTABLE_WIC_STREAM_WRITE = 4
VTABLE_WIC_STREAM_SEEK = 5


# ===========================================================================
# Built-in 5x7 ASCII Bitmap Font (printable ASCII 32..126)
# Each glyph is 7 rows of 5-bit masks (MSB 0x10 = leftmost column).
# ===========================================================================

_FONT_5X7: dict[int, tuple[int, ...]] = {
    32: (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x00),  # ' '
    33: (0x04, 0x04, 0x04, 0x04, 0x04, 0x00, 0x04),  # '!'
    34: (0x0A, 0x0A, 0x0A, 0x00, 0x00, 0x00, 0x00),  # '"'
    35: (0x0A, 0x0A, 0x1F, 0x0A, 0x1F, 0x0A, 0x0A),  # '#'
    36: (0x04, 0x0F, 0x14, 0x0E, 0x05, 0x1E, 0x04),  # '$'
    37: (0x18, 0x19, 0x02, 0x04, 0x08, 0x13, 0x03),  # '%'
    38: (0x08, 0x14, 0x14, 0x08, 0x15, 0x12, 0x0D),  # '&'
    39: (0x04, 0x04, 0x08, 0x00, 0x00, 0x00, 0x00),  # "'"
    40: (0x02, 0x04, 0x08, 0x08, 0x08, 0x04, 0x02),  # '('
    41: (0x08, 0x04, 0x02, 0x02, 0x02, 0x04, 0x08),  # ')'
    42: (0x00, 0x04, 0x15, 0x0E, 0x15, 0x04, 0x00),  # '*'
    43: (0x00, 0x04, 0x04, 0x1F, 0x04, 0x04, 0x00),  # '+'
    44: (0x00, 0x00, 0x00, 0x00, 0x00, 0x04, 0x08),  # ','
    45: (0x00, 0x00, 0x00, 0x1F, 0x00, 0x00, 0x00),  # '-'
    46: (0x00, 0x00, 0x00, 0x00, 0x00, 0x0C, 0x0C),  # '.'
    47: (0x01, 0x01, 0x02, 0x04, 0x08, 0x10, 0x10),  # '/'
    48: (0x0E, 0x11, 0x13, 0x15, 0x19, 0x11, 0x0E),  # '0'
    49: (0x04, 0x0C, 0x04, 0x04, 0x04, 0x04, 0x0E),  # '1'
    50: (0x0E, 0x11, 0x01, 0x02, 0x04, 0x08, 0x1F),  # '2'
    51: (0x0E, 0x11, 0x01, 0x06, 0x01, 0x11, 0x0E),  # '3'
    52: (0x02, 0x06, 0x0A, 0x12, 0x1F, 0x02, 0x02),  # '4'
    53: (0x1F, 0x10, 0x1E, 0x01, 0x01, 0x11, 0x0E),  # '5'
    54: (0x06, 0x08, 0x10, 0x1E, 0x11, 0x11, 0x0E),  # '6'
    55: (0x1F, 0x01, 0x02, 0x04, 0x08, 0x08, 0x08),  # '7'
    56: (0x0E, 0x11, 0x11, 0x0E, 0x11, 0x11, 0x0E),  # '8'
    57: (0x0E, 0x11, 0x11, 0x0F, 0x01, 0x02, 0x0C),  # '9'
    58: (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x0C, 0x00),  # ':'
    59: (0x00, 0x0C, 0x0C, 0x00, 0x0C, 0x04, 0x08),  # ';'
    60: (0x02, 0x04, 0x08, 0x10, 0x08, 0x04, 0x02),  # '<'
    61: (0x00, 0x00, 0x1F, 0x00, 0x1F, 0x00, 0x00),  # '='
    62: (0x08, 0x04, 0x02, 0x01, 0x02, 0x04, 0x08),  # '>'
    63: (0x0E, 0x11, 0x01, 0x02, 0x04, 0x00, 0x04),  # '?'
    64: (0x0E, 0x11, 0x17, 0x15, 0x17, 0x10, 0x0E),  # '@'
    65: (0x0E, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),  # 'A'
    66: (0x1E, 0x11, 0x11, 0x1E, 0x11, 0x11, 0x1E),  # 'B'
    67: (0x0E, 0x11, 0x10, 0x10, 0x10, 0x11, 0x0E),  # 'C'
    68: (0x1C, 0x12, 0x11, 0x11, 0x11, 0x12, 0x1C),  # 'D'
    69: (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x1F),  # 'E'
    70: (0x1F, 0x10, 0x10, 0x1E, 0x10, 0x10, 0x10),  # 'F'
    71: (0x0E, 0x11, 0x10, 0x17, 0x11, 0x11, 0x0F),  # 'G'
    72: (0x11, 0x11, 0x11, 0x1F, 0x11, 0x11, 0x11),  # 'H'
    73: (0x0E, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),  # 'I'
    74: (0x07, 0x02, 0x02, 0x02, 0x02, 0x12, 0x0C),  # 'J'
    75: (0x11, 0x12, 0x14, 0x18, 0x14, 0x12, 0x11),  # 'K'
    76: (0x10, 0x10, 0x10, 0x10, 0x10, 0x10, 0x1F),  # 'L'
    77: (0x11, 0x1B, 0x15, 0x15, 0x11, 0x11, 0x11),  # 'M'
    78: (0x11, 0x19, 0x15, 0x13, 0x11, 0x11, 0x11),  # 'N'
    79: (0x0E, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),  # 'O'
    80: (0x1E, 0x11, 0x11, 0x1E, 0x10, 0x10, 0x10),  # 'P'
    81: (0x0E, 0x11, 0x11, 0x11, 0x15, 0x12, 0x0D),  # 'Q'
    82: (0x1E, 0x11, 0x11, 0x1E, 0x14, 0x12, 0x11),  # 'R'
    83: (0x0E, 0x11, 0x10, 0x0E, 0x01, 0x11, 0x0E),  # 'S'
    84: (0x1F, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),  # 'T'
    85: (0x11, 0x11, 0x11, 0x11, 0x11, 0x11, 0x0E),  # 'U'
    86: (0x11, 0x11, 0x11, 0x11, 0x11, 0x0A, 0x04),  # 'V'
    87: (0x11, 0x11, 0x11, 0x15, 0x15, 0x1B, 0x11),  # 'W'
    88: (0x11, 0x11, 0x0A, 0x04, 0x0A, 0x11, 0x11),  # 'X'
    89: (0x11, 0x11, 0x0A, 0x04, 0x04, 0x04, 0x04),  # 'Y'
    90: (0x1F, 0x01, 0x02, 0x04, 0x08, 0x10, 0x1F),  # 'Z'
    91: (0x0E, 0x08, 0x08, 0x08, 0x08, 0x08, 0x0E),  # '['
    92: (0x10, 0x10, 0x08, 0x04, 0x02, 0x01, 0x01),  # '\'
    93: (0x0E, 0x02, 0x02, 0x02, 0x02, 0x02, 0x0E),  # ']'
    94: (0x04, 0x0A, 0x11, 0x00, 0x00, 0x00, 0x00),  # '^'
    95: (0x00, 0x00, 0x00, 0x00, 0x00, 0x00, 0x1F),  # '_'
    96: (0x08, 0x04, 0x02, 0x00, 0x00, 0x00, 0x00),  # '`'
    97: (0x00, 0x00, 0x0E, 0x01, 0x0F, 0x11, 0x0F),  # 'a'
    98: (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x1E),  # 'b'
    99: (0x00, 0x00, 0x0E, 0x10, 0x10, 0x11, 0x0E),  # 'c'
    100: (0x01, 0x01, 0x0F, 0x11, 0x11, 0x11, 0x0F),  # 'd'
    101: (0x00, 0x00, 0x0E, 0x11, 0x1F, 0x10, 0x0E),  # 'e'
    102: (0x06, 0x08, 0x08, 0x1C, 0x08, 0x08, 0x08),  # 'f'
    103: (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x0E),  # 'g'
    104: (0x10, 0x10, 0x1E, 0x11, 0x11, 0x11, 0x11),  # 'h'
    105: (0x04, 0x00, 0x0C, 0x04, 0x04, 0x04, 0x0E),  # 'i'
    106: (0x02, 0x00, 0x06, 0x02, 0x02, 0x12, 0x0C),  # 'j'
    107: (0x10, 0x10, 0x12, 0x14, 0x18, 0x14, 0x12),  # 'k'
    108: (0x0C, 0x04, 0x04, 0x04, 0x04, 0x04, 0x0E),  # 'l'
    109: (0x00, 0x00, 0x1A, 0x15, 0x15, 0x11, 0x11),  # 'm'
    110: (0x00, 0x00, 0x1E, 0x11, 0x11, 0x11, 0x11),  # 'n'
    111: (0x00, 0x00, 0x0E, 0x11, 0x11, 0x11, 0x0E),  # 'o'
    112: (0x00, 0x00, 0x1E, 0x11, 0x1E, 0x10, 0x10),  # 'p'
    113: (0x00, 0x00, 0x0F, 0x11, 0x0F, 0x01, 0x01),  # 'q'
    114: (0x00, 0x00, 0x16, 0x19, 0x10, 0x10, 0x10),  # 'r'
    115: (0x00, 0x00, 0x0E, 0x10, 0x0E, 0x01, 0x1E),  # 's'
    116: (0x08, 0x08, 0x1C, 0x08, 0x08, 0x09, 0x06),  # 't'
    117: (0x00, 0x00, 0x11, 0x11, 0x11, 0x13, 0x0D),  # 'u'
    118: (0x00, 0x00, 0x11, 0x11, 0x11, 0x0A, 0x04),  # 'v'
    119: (0x00, 0x00, 0x11, 0x11, 0x15, 0x15, 0x0A),  # 'w'
    120: (0x00, 0x00, 0x11, 0x0A, 0x04, 0x0A, 0x11),  # 'x'
    121: (0x00, 0x00, 0x11, 0x11, 0x0F, 0x01, 0x0E),  # 'y'
    122: (0x00, 0x00, 0x1F, 0x02, 0x04, 0x08, 0x1F),  # 'z'
    123: (0x02, 0x04, 0x04, 0x08, 0x04, 0x04, 0x02),  # '{'
    124: (0x04, 0x04, 0x04, 0x04, 0x04, 0x04, 0x04),  # '|'
    125: (0x08, 0x04, 0x04, 0x02, 0x04, 0x04, 0x08),  # '}'
    126: (0x00, 0x00, 0x08, 0x15, 0x02, 0x00, 0x00),  # '~'
}


# ===========================================================================
# Color parsing & helpers
# ===========================================================================


def _clamp8(v: int) -> int:
    return 0 if v < 0 else (255 if v > 255 else v)


def _parse_color_rgba(color: int | tuple[int, ...] | list[int] | str, mode: str) -> tuple[int, int, int, int]:
    """Normalize any color specification to an (R, G, B, A) tuple."""
    if isinstance(color, str):
        s = color.strip().lower()
        if s in _NAMED_COLORS:
            return _NAMED_COLORS[s]
        if s.startswith("#"):
            hx = s[1:]
            if len(hx) == 3:
                return (int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16), 255)
            if len(hx) == 4:
                return (int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16), int(hx[3] * 2, 16))
            if len(hx) == 6:
                return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), 255)
            if len(hx) == 8:
                return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), int(hx[6:8], 16))
        raise ValueError(f"unsupported color string: {color!r}")
    if isinstance(color, int):
        v = _clamp8(color)
        if mode == "RGBA" and color == 0:
            return (0, 0, 0, 0)
        return (v, v, v, 255)
    if isinstance(color, (tuple, list)):
        n = len(color)
        if n == 1:
            v = _clamp8(int(color[0]))
            return (v, v, v, 255)
        if n == 3:
            return (_clamp8(int(color[0])), _clamp8(int(color[1])), _clamp8(int(color[2])), 255)
        if n == 4:
            return (
                _clamp8(int(color[0])),
                _clamp8(int(color[1])),
                _clamp8(int(color[2])),
                _clamp8(int(color[3])),
            )
    raise ValueError(f"unsupported color value: {color!r}")


def _color_for_mode(color: int | tuple[int, ...] | list[int] | str, mode: str) -> tuple[int, ...]:
    r, g, b, a = _parse_color_rgba(color, mode)
    if mode == "L":
        if isinstance(color, int):
            return (_clamp8(color),)
        if isinstance(color, (tuple, list)) and len(color) == 1:
            return (_clamp8(int(color[0])),)
        return ((_LUMA_R[r] + _LUMA_G[g] + _LUMA_B[b]) >> 8,)
    if mode == "RGB":
        return (r, g, b)
    return (r, g, b, a)


_NONZERO_ALPHA_RE = re.compile(rb"[^\x00]+")
_PREMUL_TABLES: dict[int, bytes] = {}


def _premul_table(alpha: int) -> bytes:
    tbl = _PREMUL_TABLES.get(alpha)
    if tbl is None:
        tbl = bytes((v * alpha) // 255 for v in range(256))
        _PREMUL_TABLES[alpha] = tbl
    return tbl


def _is_uniform(buf: bytearray | bytes, ch: int) -> bool:
    """Fast C-speed check whether all pixels in `buf` are identical."""
    n = len(buf)
    if n <= ch:
        return True
    if buf[:ch] != buf[-ch:]:
        return False
    mv = memoryview(buf)
    return mv[:-ch] == mv[ch:]


# ===========================================================================
# RawImage
# ===========================================================================


class RawImage:
    """Zero-dependency cross-platform image container (RGB, RGBA, or L)."""

    __slots__ = ("width", "height", "mode", "_buf")

    def __init__(self, width: int, height: int, mode: str, data: bytes | bytearray | memoryview) -> None:
        if mode not in _MODE_CHANNELS:
            raise ValueError(f"unsupported mode: {mode!r}")
        w = int(width)
        h = int(height)
        if w <= 0 or h <= 0:
            raise ValueError(f"invalid image dimensions: {w}x{h}")
        expected = w * h * _MODE_CHANNELS[mode]
        if len(data) != expected:
            raise ValueError(f"buffer size {len(data)} != expected {expected} for {w}x{h} {mode}")
        self.width: int = w
        self.height: int = h
        self.mode: str = mode
        self._buf: bytearray = bytearray(data)

    @property
    def data(self) -> bytes:
        return bytes(self._buf)

    @data.setter
    def data(self, value: bytes | bytearray | memoryview) -> None:
        expected = self.width * self.height * _MODE_CHANNELS[self.mode]
        if len(value) != expected:
            raise ValueError(f"buffer size {len(value)} != expected {expected}")
        self._buf = bytearray(value)

    @property
    def size(self) -> tuple[int, int]:
        return (self.width, self.height)

    def __enter__(self) -> RawImage:
        return self

    def __exit__(self, *args: object) -> None:
        return None

    def copy(self) -> RawImage:
        return RawImage(self.width, self.height, self.mode, bytes(self._buf))

    # ------------------------------------------------------------ constructors
    @classmethod
    def new(cls, mode: str, size: tuple[int, int], color: int | tuple[int, ...] | str = 0) -> RawImage:
        if mode not in _MODE_CHANNELS:
            raise ValueError(f"unsupported mode: {mode!r}")
        w, h = int(size[0]), int(size[1])
        if w <= 0 or h <= 0:
            raise ValueError(f"invalid image dimensions: {w}x{h}")
        px = bytes(_color_for_mode(color, mode))
        return cls(w, h, mode, px * (w * h))

    @classmethod
    def from_rgb(cls, width: int, height: int, rgb: bytes) -> RawImage:
        return cls(width, height, "RGB", rgb)

    @classmethod
    def from_rgba(cls, width: int, height: int, rgba: bytes) -> RawImage:
        return cls(width, height, "RGBA", rgba)

    @classmethod
    def from_bgra(cls, width: int, height: int, bgra: bytes, *, strip_alpha: bool = False) -> RawImage:
        w, h = int(width), int(height)
        if w <= 0 or h <= 0:
            raise ValueError(f"invalid image dimensions: {w}x{h}")
        n = w * h
        if len(bgra) != n * 4:
            raise ValueError(f"BGRA buffer size {len(bgra)} != expected {n * 4}")
        if strip_alpha:
            out = bytearray(n * 3)
            out[0::3] = bgra[2::4]
            out[1::3] = bgra[1::4]
            out[2::3] = bgra[0::4]
            return cls(w, h, "RGB", out)
        out = bytearray(n * 4)
        out[0::4] = bgra[2::4]
        out[1::4] = bgra[1::4]
        out[2::4] = bgra[0::4]
        out[3::4] = bgra[3::4]
        return cls(w, h, "RGBA", out)

    @classmethod
    def from_bytes(cls, data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
        return decode_image(data, max_pixels=max_pixels)

    # ------------------------------------------------------------- transforms
    def convert(self, mode: str) -> RawImage:
        if mode not in _MODE_CHANNELS:
            raise ValueError(f"unsupported mode: {mode!r}")
        if mode == self.mode:
            return self.copy()
        n = self.width * self.height
        buf = self._buf
        if self.mode == "RGB":
            if mode == "RGBA":
                out = bytearray(n * 4)
                out[0::4] = buf[0::3]
                out[1::4] = buf[1::3]
                out[2::4] = buf[2::3]
                out[3::4] = b"\xff" * n
                return RawImage(self.width, self.height, "RGBA", out)
            # RGB -> L
            if _is_uniform(buf, 3):
                lv = (_LUMA_R[buf[0]] + _LUMA_G[buf[1]] + _LUMA_B[buf[2]]) >> 8
                return RawImage(self.width, self.height, "L", bytes((lv,)) * n)
            lr, lg, lb = _LUMA_R, _LUMA_G, _LUMA_B
            out = bytearray((lr[r] + lg[g] + lb[b]) >> 8 for r, g, b in zip(buf[0::3], buf[1::3], buf[2::3]))
            return RawImage(self.width, self.height, "L", out)
        if self.mode == "RGBA":
            if mode == "RGB":
                out = bytearray(n * 3)
                out[0::3] = buf[0::4]
                out[1::3] = buf[1::4]
                out[2::3] = buf[2::4]
                return RawImage(self.width, self.height, "RGB", out)
            # RGBA -> L
            if _is_uniform(buf, 4):
                lv = (_LUMA_R[buf[0]] + _LUMA_G[buf[1]] + _LUMA_B[buf[2]]) >> 8
                return RawImage(self.width, self.height, "L", bytes((lv,)) * n)
            lr, lg, lb = _LUMA_R, _LUMA_G, _LUMA_B
            out = bytearray((lr[r] + lg[g] + lb[b]) >> 8 for r, g, b in zip(buf[0::4], buf[1::4], buf[2::4]))
            return RawImage(self.width, self.height, "L", out)
        # self.mode == "L"
        if mode == "RGB":
            out = bytearray(n * 3)
            out[0::3] = buf
            out[1::3] = buf
            out[2::3] = buf
            return RawImage(self.width, self.height, "RGB", out)
        out = bytearray(n * 4)
        out[0::4] = buf
        out[1::4] = buf
        out[2::4] = buf
        out[3::4] = b"\xff" * n
        return RawImage(self.width, self.height, "RGBA", out)

    def crop(self, box: tuple[int, int, int, int]) -> RawImage:
        """Crop to (x0, y0, x1, y1), zero-filling pixels outside bounds (PIL semantics)."""
        x0, y0, x1, y1 = int(box[0]), int(box[1]), int(box[2]), int(box[3])
        out_w = x1 - x0
        out_h = y1 - y0
        if out_w <= 0 or out_h <= 0:
            raise ValueError(f"invalid crop box: {box!r}")
        ch = _MODE_CHANNELS[self.mode]
        out = bytearray(out_w * out_h * ch)
        sx0 = max(0, x0)
        sy0 = max(0, y0)
        sx1 = min(self.width, x1)
        sy1 = min(self.height, y1)
        if sx1 > sx0 and sy1 > sy0:
            dx0 = sx0 - x0
            dy0 = sy0 - y0
            row_bytes = (sx1 - sx0) * ch
            src_stride = self.width * ch
            dst_stride = out_w * ch
            src = self._buf
            for row in range(sy1 - sy0):
                s_off = (sy0 + row) * src_stride + sx0 * ch
                d_off = (dy0 + row) * dst_stride + dx0 * ch
                out[d_off : d_off + row_bytes] = src[s_off : s_off + row_bytes]
        return RawImage(out_w, out_h, self.mode, out)

    def resize(self, size: tuple[int, int]) -> RawImage:
        """Resize image (uses Windows WIC on win32 when available, else bilinear)."""
        dst_w, dst_h = int(size[0]), int(size[1])
        if dst_w <= 0 or dst_h <= 0:
            raise ValueError(f"invalid resize target: {dst_w}x{dst_h}")
        if (dst_w, dst_h) == (self.width, self.height):
            return self.copy()
        ch = _MODE_CHANNELS[self.mode]
        if _is_uniform(self._buf, ch):
            return RawImage(dst_w, dst_h, self.mode, bytes(self._buf[:ch]) * (dst_w * dst_h))
        if IS_WIN:
            resized = _wic_resize_impl(self, (dst_w, dst_h))
            if resized is not None:
                return resized
        return _py_resize(self, dst_w, dst_h)

    # ----------------------------------------------------------------- export
    def to_jpeg(self, quality: int = 75) -> bytes:
        return encode_jpeg(self, quality=quality)

    def to_png(self) -> bytes:
        return encode_png(self)

    def to_premultiplied_bgra(self) -> bytes:
        """Return BGRA bytes with premultiplied alpha for Win32 UpdateLayeredWindow."""
        n = self.width * self.height
        buf = self._buf
        if self.mode == "RGB":
            out = bytearray(n * 4)
            out[0::4] = buf[2::3]
            out[1::4] = buf[1::3]
            out[2::4] = buf[0::3]
            out[3::4] = b"\xff" * n
            return bytes(out)
        if self.mode == "L":
            out = bytearray(n * 4)
            out[0::4] = buf
            out[1::4] = buf
            out[2::4] = buf
            out[3::4] = b"\xff" * n
            return bytes(out)
        # RGBA: row-by-row with C-speed zero-row skip and non-zero alpha run slicing
        w = self.width
        h = self.height
        stride = w * 4
        zero_row = bytes(stride)
        rows: list[bytes | bytearray] = [zero_row] * h
        finditer = _NONZERO_ALPHA_RE.finditer
        for y in range(h):
            off = y * stride
            row = buf[off : off + stride]
            if row == zero_row:
                continue
            row_a = row[3::4]
            a_zero = row_a.count(0)
            if a_zero == w:
                continue
            out_row = bytearray(stride)
            if a_zero == 0 and row_a.count(255) == w:
                out_row[0::4] = row[2::4]
                out_row[1::4] = row[1::4]
                out_row[2::4] = row[0::4]
                out_row[3::4] = row_a
                rows[y] = out_row
                continue
            for m in finditer(row_a):
                x0, x1 = m.start(), m.end()
                run_len = x1 - x0
                b0 = x0 * 4
                b1 = x1 * 4
                if run_len > 4:
                    run_a = row_a[x0:x1]
                    a0 = run_a[0]
                    if a0 == 255 and run_a.count(255) == run_len:
                        out_row[b0:b1:4] = row[b0 + 2 : b1 : 4]
                        out_row[b0 + 1 : b1 : 4] = row[b0 + 1 : b1 : 4]
                        out_row[b0 + 2 : b1 : 4] = row[b0:b1:4]
                        out_row[b0 + 3 : b1 : 4] = run_a
                        continue
                    if run_a.count(a0) == run_len:
                        tbl = _premul_table(a0)
                        out_row[b0:b1:4] = row[b0 + 2 : b1 : 4].translate(tbl)
                        out_row[b0 + 1 : b1 : 4] = row[b0 + 1 : b1 : 4].translate(tbl)
                        out_row[b0 + 2 : b1 : 4] = row[b0:b1:4].translate(tbl)
                        out_row[b0 + 3 : b1 : 4] = run_a
                        continue
                i = b0
                while i < b1:
                    a = row[i + 3]
                    if a == 255:
                        out_row[i] = row[i + 2]
                        out_row[i + 1] = row[i + 1]
                        out_row[i + 2] = row[i]
                        out_row[i + 3] = 255
                    else:
                        out_row[i] = (row[i + 2] * a) // 255
                        out_row[i + 1] = (row[i + 1] * a) // 255
                        out_row[i + 2] = (row[i] * a) // 255
                        out_row[i + 3] = a
                    i += 4
            rows[y] = out_row
        return b"".join(rows)

    def tobytes(self) -> bytes:
        return bytes(self._buf)

    # ------------------------------------------------------------ pixel/draw
    def getpixel(self, xy: tuple[int, int]) -> int | tuple[int, ...]:
        x, y = int(xy[0]), int(xy[1])
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise IndexError(f"pixel ({x}, {y}) outside {self.width}x{self.height}")
        if self.mode == "L":
            return self._buf[y * self.width + x]
        ch = _MODE_CHANNELS[self.mode]
        i = (y * self.width + x) * ch
        if ch == 3:
            return (self._buf[i], self._buf[i + 1], self._buf[i + 2])
        return (self._buf[i], self._buf[i + 1], self._buf[i + 2], self._buf[i + 3])

    def putpixel(self, xy: tuple[int, int], color: int | tuple[int, ...] | str) -> None:
        x, y = int(xy[0]), int(xy[1])
        if not (0 <= x < self.width and 0 <= y < self.height):
            raise IndexError(f"pixel ({x}, {y}) outside {self.width}x{self.height}")
        px = _color_for_mode(color, self.mode)
        ch = _MODE_CHANNELS[self.mode]
        i = (y * self.width + x) * ch
        if ch == 1:
            self._buf[i] = px[0]
        elif ch == 3:
            self._buf[i] = px[0]
            self._buf[i + 1] = px[1]
            self._buf[i + 2] = px[2]
        else:
            self._buf[i] = px[0]
            self._buf[i + 1] = px[1]
            self._buf[i + 2] = px[2]
            self._buf[i + 3] = px[3]

    def _blend_px(self, x: int, y: int, sr: int, sg: int, sb: int, sa: int) -> None:
        if not (0 <= x < self.width and 0 <= y < self.height):
            return
        buf = self._buf
        if self.mode == "L":
            lv = (_LUMA_R[sr] + _LUMA_G[sg] + _LUMA_B[sb]) >> 8
            i = y * self.width + x
            if sa >= 255:
                buf[i] = lv
            elif sa > 0:
                buf[i] = (lv * sa + buf[i] * (255 - sa) + 127) // 255
            return
        if self.mode == "RGB":
            i = (y * self.width + x) * 3
            if sa >= 255:
                buf[i] = sr
                buf[i + 1] = sg
                buf[i + 2] = sb
            elif sa > 0:
                inv = 255 - sa
                buf[i] = (sr * sa + buf[i] * inv + 127) // 255
                buf[i + 1] = (sg * sa + buf[i + 1] * inv + 127) // 255
                buf[i + 2] = (sb * sa + buf[i + 2] * inv + 127) // 255
            return
        # RGBA Porter-Duff source-over
        if sa <= 0:
            return
        i = (y * self.width + x) * 4
        if sa >= 255:
            buf[i] = sr
            buf[i + 1] = sg
            buf[i + 2] = sb
            buf[i + 3] = 255
            return
        da = buf[i + 3]
        if da == 0:
            buf[i] = sr
            buf[i + 1] = sg
            buf[i + 2] = sb
            buf[i + 3] = sa
            return
        inv_sa = 255 - sa
        da_scaled = da * inv_sa
        sa_255 = sa * 255
        out_a_255 = sa_255 + da_scaled
        half = out_a_255 // 2
        buf[i] = (sr * sa_255 + buf[i] * da_scaled + half) // out_a_255
        buf[i + 1] = (sg * sa_255 + buf[i + 1] * da_scaled + half) // out_a_255
        buf[i + 2] = (sb * sa_255 + buf[i + 2] * da_scaled + half) // out_a_255
        buf[i + 3] = (out_a_255 + 127) // 255

    def fill_rect(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, ...] | int | str) -> None:
        """Fill inclusive rectangle (x0..x1, y0..y1), clamped to image bounds."""
        rx0 = max(0, int(x0))
        ry0 = max(0, int(y0))
        rx1 = min(self.width - 1, int(x1))
        ry1 = min(self.height - 1, int(y1))
        if rx0 > rx1 or ry0 > ry1:
            return
        sr, sg, sb, sa = _parse_color_rgba(color, self.mode)
        if self.mode == "L" and isinstance(color, int):
            v = _clamp8(color)
            sr = sg = sb = v
            sa = 255
        elif self.mode == "L" and isinstance(color, (tuple, list)) and len(color) == 1:
            v = _clamp8(int(color[0]))
            sr = sg = sb = v
            sa = 255
        if sa <= 0 and self.mode == "RGBA":
            return
        if sa >= 255:
            ch = _MODE_CHANNELS[self.mode]
            px = bytes(_color_for_mode(color, self.mode))
            span = rx1 - rx0 + 1
            row_fill = px * span
            stride = self.width * ch
            row_len = span * ch
            buf = self._buf
            for y in range(ry0, ry1 + 1):
                off = y * stride + rx0 * ch
                buf[off : off + row_len] = row_fill
            return
        for y in range(ry0, ry1 + 1):
            for x in range(rx0, rx1 + 1):
                self._blend_px(x, y, sr, sg, sb, sa)

    def draw_rect(
        self,
        x0: int,
        y0: int,
        x1: int,
        y1: int,
        color: tuple[int, ...] | int | str,
        width: int = 1,
        radius: int = 0,
    ) -> None:
        """Draw rectangle outline (optionally rounded) without double-blending corners."""
        ax0, ax1 = (int(x0), int(x1)) if x0 <= x1 else (int(x1), int(x0))
        ay0, ay1 = (int(y0), int(y1)) if y0 <= y1 else (int(y1), int(y0))
        w = max(1, int(width))
        r = max(0, int(radius))
        if r <= 0:
            self.fill_rect(ax0, ay0, ax1, min(ay1, ay0 + w - 1), color)
            if ay1 - w + 1 > ay0 + w - 1:
                self.fill_rect(ax0, ay1 - w + 1, ax1, ay1, color)
            elif ay1 >= ay0 + w:
                self.fill_rect(ax0, ay0 + w, ax1, ay1, color)
            mid_y0 = ay0 + w
            mid_y1 = ay1 - w
            if mid_y0 <= mid_y1:
                self.fill_rect(ax0, mid_y0, min(ax1, ax0 + w - 1), mid_y1, color)
                if ax1 - w + 1 > ax0 + w - 1:
                    self.fill_rect(ax1 - w + 1, mid_y0, ax1, mid_y1, color)
                elif ax1 >= ax0 + w:
                    self.fill_rect(ax0 + w, mid_y0, ax1, mid_y1, color)
            return
        r = min(r, (ax1 - ax0) // 2, (ay1 - ay0) // 2)
        sr, sg, sb, sa = _parse_color_rgba(color, self.mode)
        # Straight edge segments between rounded corners
        if ax0 + r <= ax1 - r:
            self.fill_rect(ax0 + r, ay0, ax1 - r, min(ay1, ay0 + w - 1), color)
            self.fill_rect(ax0 + r, max(ay0 + w, ay1 - w + 1), ax1 - r, ay1, color)
        if ay0 + r <= ay1 - r:
            self.fill_rect(ax0, ay0 + r, min(ax1, ax0 + w - 1), ay1 - r, color)
            self.fill_rect(max(ax0 + w, ax1 - w + 1), ay0 + r, ax1, ay1 - r, color)
        # Four rounded corners
        outer_sq = (r + 0.5) * (r + 0.5)
        inner_r = max(0.0, r - w + 0.5)
        inner_sq = inner_r * inner_r
        corners = (
            (ax0 + r, ay0 + r, ax0, ax0 + r - 1, ay0, ay0 + r - 1),
            (ax1 - r, ay0 + r, ax1 - r + 1, ax1, ay0, ay0 + r - 1),
            (ax0 + r, ay1 - r, ax0, ax0 + r - 1, ay1 - r + 1, ay1),
            (ax1 - r, ay1 - r, ax1 - r + 1, ax1, ay1 - r + 1, ay1),
        )
        for cx, cy, bx0, bx1, by0, by1 in corners:
            for py in range(max(0, by0), min(self.height - 1, by1) + 1):
                dy2 = (py - cy) * (py - cy)
                for px in range(max(0, bx0), min(self.width - 1, bx1) + 1):
                    d2 = (px - cx) * (px - cx) + dy2
                    if inner_sq <= d2 <= outer_sq:
                        self._blend_px(px, py, sr, sg, sb, sa)

    def draw_line(self, x0: int, y0: int, x1: int, y1: int, color: tuple[int, ...] | int | str, width: int = 2) -> None:
        """Draw a line segment from (x0, y0) to (x1, y1) with stroke `width`."""
        ix0, iy0, ix1, iy1 = int(x0), int(y0), int(x1), int(y1)
        w = max(1, int(width))
        sr, sg, sb, sa = _parse_color_rgba(color, self.mode)
        if w == 1:
            dx = abs(ix1 - ix0)
            dy = -abs(iy1 - iy0)
            sx = 1 if ix0 < ix1 else -1
            sy = 1 if iy0 < iy1 else -1
            err = dx + dy
            x, y = ix0, iy0
            while True:
                self._blend_px(x, y, sr, sg, sb, sa)
                if x == ix1 and y == iy1:
                    break
                e2 = 2 * err
                if e2 >= dy:
                    err += dy
                    x += sx
                if e2 <= dx:
                    err += dx
                    y += sy
            return
        # Thick line: trace Bresenham centerline and stamp disk into deduplicated set
        rad = w / 2.0
        rad_i = int(math.ceil(rad))
        rad_sq = rad * rad
        offsets = [
            (ox, oy)
            for oy in range(-rad_i, rad_i + 1)
            for ox in range(-rad_i, rad_i + 1)
            if ox * ox + oy * oy <= rad_sq
        ]
        seen: set[tuple[int, int]] = set()
        dx = abs(ix1 - ix0)
        dy = -abs(iy1 - iy0)
        sx = 1 if ix0 < ix1 else -1
        sy = 1 if iy0 < iy1 else -1
        err = dx + dy
        x, y = ix0, iy0
        W, H = self.width, self.height
        while True:
            for ox, oy in offsets:
                px, py = x + ox, y + oy
                if 0 <= px < W and 0 <= py < H and (px, py) not in seen:
                    seen.add((px, py))
                    self._blend_px(px, py, sr, sg, sb, sa)
            if x == ix1 and y == iy1:
                break
            e2 = 2 * err
            if e2 >= dy:
                err += dy
                x += sx
            if e2 <= dx:
                err += dx
                y += sy

    def draw_circle(
        self,
        cx: int,
        cy: int,
        r: int,
        color: tuple[int, ...] | int | str,
        fill: tuple[int, ...] | int | str | None = None,
        width: int = 2,
    ) -> None:
        """Draw circle outline and/or fill centered at (cx, cy) with radius `r`."""
        icx, icy, ir = int(cx), int(cy), int(r)
        if ir < 0:
            return
        sr, sg, sb, sa = _parse_color_rgba(color, self.mode)
        fr = fg = fb = fa = 0
        if fill is not None:
            fr, fg, fb, fa = _parse_color_rgba(fill, self.mode)
        if ir == 0:
            if fill is not None:
                self._blend_px(icx, icy, fr, fg, fb, fa)
            else:
                self._blend_px(icx, icy, sr, sg, sb, sa)
            return
        w = max(0, int(width))
        outer_sq = (ir + 0.5) * (ir + 0.5)
        inner_r = max(0.0, ir - w + 0.5) if w > 0 else (ir + 0.5)
        inner_sq = inner_r * inner_r
        bx0 = max(0, icx - ir - 1)
        bx1 = min(self.width - 1, icx + ir + 1)
        by0 = max(0, icy - ir - 1)
        by1 = min(self.height - 1, icy + ir + 1)
        for py in range(by0, by1 + 1):
            dy2 = (py - icy) * (py - icy)
            for px in range(bx0, bx1 + 1):
                d2 = (px - icx) * (px - icx) + dy2
                if d2 <= outer_sq:
                    if w > 0 and d2 >= inner_sq:
                        self._blend_px(px, py, sr, sg, sb, sa)
                    elif fill is not None:
                        self._blend_px(px, py, fr, fg, fb, fa)

    def draw_text(
        self, x: int, y: int, text: str, color: tuple[int, ...] | int | str, scale: int = 2
    ) -> tuple[int, int]:
        """Draw ASCII text with the built-in 5x7 bitmap font. Returns (w, h)."""
        sc = max(1, int(scale))
        if not text:
            return (0, 0)
        lines = text.split("\n")
        cur_y = int(y)
        max_w = 0
        adv = 6 * sc
        line_h = 7 * sc
        line_step = 9 * sc
        for line in lines:
            cur_x = int(x)
            for ch in line:
                code = ord(ch)
                glyph = _FONT_5X7.get(code, _FONT_5X7[63])  # '?' fallback
                for row_idx, mask in enumerate(glyph):
                    if mask == 0:
                        continue
                    gy = cur_y + row_idx * sc
                    for col_idx in range(5):
                        if mask & (0x10 >> col_idx):
                            gx = cur_x + col_idx * sc
                            self.fill_rect(gx, gy, gx + sc - 1, gy + sc - 1, color)
                cur_x += adv
            line_w = (len(line) * 6 - 1) * sc if line else 0
            if line_w > max_w:
                max_w = line_w
            cur_y += line_step
        total_h = line_h + (len(lines) - 1) * line_step
        return (max_w, total_h)


# ===========================================================================
# Pure-Python Bilinear Resize
# ===========================================================================


def _py_resize(img: RawImage, dst_w: int, dst_h: int) -> RawImage:
    src_w, src_h = img.width, img.height
    ch = _MODE_CHANNELS[img.mode]
    src = img._buf
    out = bytearray(dst_w * dst_h * ch)

    if src_w == 1 and src_h == 1:
        return RawImage(dst_w, dst_h, img.mode, bytes(src[:ch]) * (dst_w * dst_h))

    # Precompute horizontal fixed-point mapping (scale 256)
    scale_x = src_w / dst_w
    scale_y = src_h / dst_h
    max_sx = src_w - 1
    max_sy = src_h - 1

    x_map: list[tuple[int, int, int, int]] = []
    for dx in range(dst_w):
        fx = (dx + 0.5) * scale_x - 0.5
        if fx <= 0.0:
            x_map.append((0, 0, 256, 0))
        elif fx >= max_sx:
            off = max_sx * ch
            x_map.append((off, off, 256, 0))
        else:
            x0 = int(fx)
            wx1 = int((fx - x0) * 256.0 + 0.5)
            x_map.append((x0 * ch, (x0 + 1) * ch, 256 - wx1, wx1))

    src_stride = src_w * ch
    dst_stride = dst_w * ch

    if ch == 1:
        for dy in range(dst_h):
            fy = (dy + 0.5) * scale_y - 0.5
            if fy <= 0.0:
                y0 = y1 = 0
                wy0, wy1 = 256, 0
            elif fy >= max_sy:
                y0 = y1 = max_sy
                wy0, wy1 = 256, 0
            else:
                y0 = int(fy)
                y1 = y0 + 1
                wy1 = int((fy - y0) * 256.0 + 0.5)
                wy0 = 256 - wy1
            r0 = y0 * src_stride
            r1 = y1 * src_stride
            d_off = dy * dst_stride
            for dx, (x0, x1, wx0, wx1) in enumerate(x_map):
                top = src[r0 + x0] * wx0 + src[r0 + x1] * wx1
                bot = src[r1 + x0] * wx0 + src[r1 + x1] * wx1
                out[d_off + dx] = (top * wy0 + bot * wy1 + 32768) >> 16
    elif ch == 3:
        for dy in range(dst_h):
            fy = (dy + 0.5) * scale_y - 0.5
            if fy <= 0.0:
                y0 = y1 = 0
                wy0, wy1 = 256, 0
            elif fy >= max_sy:
                y0 = y1 = max_sy
                wy0, wy1 = 256, 0
            else:
                y0 = int(fy)
                y1 = y0 + 1
                wy1 = int((fy - y0) * 256.0 + 0.5)
                wy0 = 256 - wy1
            r0 = y0 * src_stride
            r1 = y1 * src_stride
            d_off = dy * dst_stride
            for x0, x1, wx0, wx1 in x_map:
                p00 = r0 + x0
                p01 = r0 + x1
                p10 = r1 + x0
                p11 = r1 + x1
                out[d_off] = (
                    (src[p00] * wx0 + src[p01] * wx1) * wy0 + (src[p10] * wx0 + src[p11] * wx1) * wy1 + 32768
                ) >> 16
                out[d_off + 1] = (
                    (src[p00 + 1] * wx0 + src[p01 + 1] * wx1) * wy0
                    + (src[p10 + 1] * wx0 + src[p11 + 1] * wx1) * wy1
                    + 32768
                ) >> 16
                out[d_off + 2] = (
                    (src[p00 + 2] * wx0 + src[p01 + 2] * wx1) * wy0
                    + (src[p10 + 2] * wx0 + src[p11 + 2] * wx1) * wy1
                    + 32768
                ) >> 16
                d_off += 3
    else:  # ch == 4
        for dy in range(dst_h):
            fy = (dy + 0.5) * scale_y - 0.5
            if fy <= 0.0:
                y0 = y1 = 0
                wy0, wy1 = 256, 0
            elif fy >= max_sy:
                y0 = y1 = max_sy
                wy0, wy1 = 256, 0
            else:
                y0 = int(fy)
                y1 = y0 + 1
                wy1 = int((fy - y0) * 256.0 + 0.5)
                wy0 = 256 - wy1
            r0 = y0 * src_stride
            r1 = y1 * src_stride
            d_off = dy * dst_stride
            for x0, x1, wx0, wx1 in x_map:
                p00 = r0 + x0
                p01 = r0 + x1
                p10 = r1 + x0
                p11 = r1 + x1
                for c in range(4):
                    top = src[p00 + c] * wx0 + src[p01 + c] * wx1
                    bot = src[p10 + c] * wx0 + src[p11 + c] * wx1
                    out[d_off + c] = (top * wy0 + bot * wy1 + 32768) >> 16
                d_off += 4

    return RawImage(dst_w, dst_h, img.mode, out)


# ===========================================================================
# Strict Image Header Probing (JPEG / PNG)
# ===========================================================================

_PNG_SIG = b"\x89PNG\r\n\x1a\n"


def probe_jpeg(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> tuple[int, int]:
    """Parse JPEG SOI + SOF0/SOF1/SOF2 markers strictly; guard against decompression bombs."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 4:
        raise ValueError("invalid or truncated JPEG")
    if data[0] != 0xFF or data[1] != 0xD8:
        raise ValueError("not a JPEG (missing SOI)")
    n = len(data)
    pos = 2
    while pos < n:
        if data[pos] != 0xFF:
            raise ValueError(f"invalid JPEG marker byte at offset {pos}")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise ValueError("truncated JPEG marker")
        marker = data[pos]
        pos += 1
        if marker == 0x00:
            raise ValueError("invalid stuffed byte outside JPEG scan")
        if marker == 0xD9:  # EOI before SOF
            raise ValueError("JPEG ended before SOF marker")
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:  # standalone markers
            continue
        if pos + 2 > n:
            raise ValueError("truncated JPEG segment length")
        seg_len = (data[pos] << 8) | data[pos + 1]
        if seg_len < 2 or pos + seg_len > n:
            raise ValueError("truncated JPEG segment")
        if marker in (0xC0, 0xC1, 0xC2):  # SOF0 / SOF1 / SOF2
            if seg_len < 8:
                raise ValueError("truncated JPEG SOF segment")
            h, w = struct.unpack_from(">HH", data, pos + 3)
            ncomp = data[pos + 7]
            if w <= 0 or h <= 0:
                raise ValueError(f"invalid JPEG dimensions: {w}x{h}")
            if ncomp not in (1, 3, 4) or seg_len < 8 + 3 * ncomp:
                raise ValueError(f"invalid JPEG component count: {ncomp}")
            if w * h > max_pixels:
                raise ValueError(f"frame too large: {w}x{h} exceeds {max_pixels} pixels")
            return (w, h)
        if marker == 0xDA:  # SOS before SOF
            raise ValueError("JPEG SOS encountered before SOF")
        pos += seg_len
    raise ValueError("truncated JPEG: missing SOF marker")


def probe_png(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> tuple[int, int]:
    """Parse PNG signature + IHDR strictly; guard against decompression bombs."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 24:
        raise ValueError("invalid or truncated PNG")
    if bytes(data[:8]) != _PNG_SIG:
        raise ValueError("not a PNG")
    ihdr_len = struct.unpack_from(">I", data, 8)[0]
    if ihdr_len != 13 or bytes(data[12:16]) != b"IHDR":
        raise ValueError("invalid PNG IHDR chunk")
    w, h = struct.unpack_from(">II", data, 16)
    if w <= 0 or h <= 0:
        raise ValueError(f"invalid PNG dimensions: {w}x{h}")
    if w * h > max_pixels:
        raise ValueError(f"frame too large: {w}x{h} exceeds {max_pixels} pixels")
    return (w, h)


def probe_image(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> tuple[int, int]:
    """Probe dimensions of a JPEG or PNG byte buffer."""
    if not isinstance(data, (bytes, bytearray, memoryview)) or len(data) < 4:
        raise ValueError("invalid or empty image data")
    if data[0] == 0xFF and data[1] == 0xD8:
        return probe_jpeg(data, max_pixels=max_pixels)
    if len(data) >= 8 and bytes(data[:8]) == _PNG_SIG:
        return probe_png(data, max_pixels=max_pixels)
    raise ValueError("unsupported image format (expected JPEG or PNG)")


# ===========================================================================
# Pure-Python PNG Codec (zlib, RGB / RGBA / L, filter types 0..4)
# ===========================================================================


def _png_chunk(chunk_type: bytes, payload: bytes) -> bytes:
    crc = zlib.crc32(chunk_type)
    crc = zlib.crc32(payload, crc) & 0xFFFFFFFF
    return struct.pack(">I", len(payload)) + chunk_type + payload + struct.pack(">I", crc)


def _py_encode_png(img: RawImage) -> bytes:
    color_type = {"L": 0, "RGB": 2, "RGBA": 6}[img.mode]
    ch = _MODE_CHANNELS[img.mode]
    stride = img.width * ch
    mv = memoryview(img._buf)
    raw = bytearray((stride + 1) * img.height)
    dst_off = 0
    for y in range(img.height):
        raw[dst_off] = 0  # Filter type 0 (None)
        src_off = y * stride
        raw[dst_off + 1 : dst_off + 1 + stride] = mv[src_off : src_off + stride]
        dst_off += stride + 1
    ihdr = struct.pack(">IIBBBBB", img.width, img.height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return _PNG_SIG + _png_chunk(b"IHDR", ihdr) + _png_chunk(b"IDAT", idat) + _png_chunk(b"IEND", b"")


def _paeth(a: int, b: int, c: int) -> int:
    p = a + b - c
    pa = abs(p - a)
    pb = abs(p - b)
    pc = abs(p - c)
    if pa <= pb and pa <= pc:
        return a
    if pb <= pc:
        return b
    return c


def _png_has_trns(data: bytes) -> bool:
    """Quick header scan to detect whether a PNG carries a tRNS transparency chunk."""
    n = len(data)
    pos = 8
    while pos + 12 <= n:
        chunk_len = struct.unpack_from(">I", data, pos)[0]
        chunk_type = bytes(data[pos + 4 : pos + 8])
        if chunk_type == b"tRNS":
            return True
        if chunk_type in (b"IDAT", b"IEND"):
            return False
        nxt = pos + 12 + chunk_len
        if nxt <= pos or nxt > n:
            return False
        pos = nxt
    return False


def _py_decode_png(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
    w, h = probe_png(data, max_pixels=max_pixels)
    n = len(data)
    pos = 8
    bit_depth = color_type = compression = filter_method = interlace = -1
    idat_parts: list[bytes] = []
    palette: bytes | None = None
    trns: bytes | None = None
    seen_ihdr = False
    seen_iend = False

    while pos < n:
        if pos + 12 > n:
            raise ValueError("truncated PNG chunk")
        chunk_len = struct.unpack_from(">I", data, pos)[0]
        chunk_type = bytes(data[pos + 4 : pos + 8])
        payload_start = pos + 8
        payload_end = payload_start + chunk_len
        if payload_end + 4 > n:
            raise ValueError("truncated PNG chunk payload")
        payload = data[payload_start:payload_end]
        expected_crc = struct.unpack_from(">I", data, payload_end)[0]
        actual_crc = zlib.crc32(payload, zlib.crc32(chunk_type)) & 0xFFFFFFFF
        if actual_crc != expected_crc:
            raise ValueError(f"PNG CRC mismatch in {chunk_type!r}")
        if chunk_type == b"IHDR":
            if seen_ihdr:
                raise ValueError("duplicate PNG IHDR chunk")
            if chunk_len != 13:
                raise ValueError("invalid PNG IHDR length")
            _, _, bit_depth, color_type, compression, filter_method, interlace = struct.unpack(">IIBBBBB", payload)
            seen_ihdr = True
        elif chunk_type == b"PLTE":
            palette = bytes(payload)
        elif chunk_type == b"tRNS":
            trns = bytes(payload)
        elif chunk_type == b"IDAT":
            idat_parts.append(bytes(payload))
        elif chunk_type == b"IEND":
            seen_iend = True
            break
        pos = payload_end + 4

    if not seen_iend or not idat_parts:
        raise ValueError("incomplete PNG (missing IDAT or IEND)")
    if bit_depth != 8 or compression != 0 or filter_method != 0 or interlace != 0:
        raise ValueError(
            f"unsupported PNG format (depth={bit_depth}, comp={compression}, filt={filter_method}, interlace={interlace})"
        )
    if color_type not in (0, 2, 3, 4, 6):
        raise ValueError(f"unsupported PNG color type: {color_type}")

    src_bpp = {0: 1, 2: 3, 3: 1, 4: 2, 6: 4}[color_type]
    stride = w * src_bpp
    expected_raw = h * (stride + 1)
    decomp = zlib.decompressobj()
    try:
        raw = decomp.decompress(b"".join(idat_parts), expected_raw + 1)
    except zlib.error as exc:
        raise ValueError(f"corrupt PNG zlib stream: {exc}") from exc
    if len(raw) != expected_raw or not decomp.eof:
        raise ValueError("PNG IDAT decompressed size mismatch")

    pixels = bytearray(h * stride)
    prev_row = bytearray(stride)
    src_off = 0
    for y in range(h):
        ftype = raw[src_off]
        src_off += 1
        row = bytearray(raw[src_off : src_off + stride])
        src_off += stride
        if ftype == 0:
            pass
        elif ftype == 1:  # Sub
            for i in range(src_bpp, stride):
                row[i] = (row[i] + row[i - src_bpp]) & 0xFF
        elif ftype == 2:  # Up
            for i in range(stride):
                row[i] = (row[i] + prev_row[i]) & 0xFF
        elif ftype == 3:  # Average
            for i in range(stride):
                a = row[i - src_bpp] if i >= src_bpp else 0
                b = prev_row[i]
                row[i] = (row[i] + ((a + b) >> 1)) & 0xFF
        elif ftype == 4:  # Paeth
            for i in range(stride):
                a = row[i - src_bpp] if i >= src_bpp else 0
                b = prev_row[i]
                c = prev_row[i - src_bpp] if i >= src_bpp else 0
                row[i] = (row[i] + _paeth(a, b, c)) & 0xFF
        else:
            raise ValueError(f"unsupported PNG filter type: {ftype}")
        dst_off = y * stride
        pixels[dst_off : dst_off + stride] = row
        prev_row = row

    if color_type == 0:
        return RawImage(w, h, "L", pixels)
    if color_type == 2:
        return RawImage(w, h, "RGB", pixels)
    if color_type == 6:
        return RawImage(w, h, "RGBA", pixels)
    if color_type == 4:  # Gray + Alpha -> RGBA
        out = bytearray(w * h * 4)
        out[0::4] = pixels[0::2]
        out[1::4] = pixels[0::2]
        out[2::4] = pixels[0::2]
        out[3::4] = pixels[1::2]
        return RawImage(w, h, "RGBA", out)
    # color_type == 3: Indexed palette
    if palette is None or len(palette) % 3 != 0:
        raise ValueError("indexed PNG missing valid PLTE chunk")
    num_pal = len(palette) // 3
    if trns is not None:
        out = bytearray(w * h * 4)
        for idx, pi in enumerate(pixels):
            if pi >= num_pal:
                raise ValueError("PNG palette index out of range")
            o = idx * 4
            p3 = pi * 3
            out[o] = palette[p3]
            out[o + 1] = palette[p3 + 1]
            out[o + 2] = palette[p3 + 2]
            out[o + 3] = trns[pi] if pi < len(trns) else 255
        return RawImage(w, h, "RGBA", out)
    out = bytearray(w * h * 3)
    for idx, pi in enumerate(pixels):
        if pi >= num_pal:
            raise ValueError("PNG palette index out of range")
        o = idx * 3
        p3 = pi * 3
        out[o] = palette[p3]
        out[o + 1] = palette[p3 + 1]
        out[o + 2] = palette[p3 + 2]
    return RawImage(w, h, "RGB", out)


# ===========================================================================
# Pure-Python Baseline DCT JPEG Codec (ITU-T T.81 / JFIF)
# ===========================================================================

# fmt: off
# ZigZag scan order: natural index = _ZIGZAG[zz_idx]
_ZIGZAG: tuple[int, ...] = (
    0, 1, 8, 16, 9, 2, 3, 10,
    17, 24, 32, 25, 18, 11, 4, 5,
    12, 19, 26, 33, 40, 48, 41, 34,
    27, 20, 13, 6, 7, 14, 21, 28,
    35, 42, 49, 56, 57, 50, 43, 36,
    29, 22, 15, 23, 30, 37, 44, 51,
    58, 59, 52, 45, 38, 31, 39, 46,
    53, 60, 61, 54, 47, 55, 62, 63,
)

# Standard ITU-T T.81 Annex K quantization tables (natural row-major order)
_STD_LUMA_QT: tuple[int, ...] = (
    16, 11, 10, 16, 24, 40, 51, 61,
    12, 12, 14, 19, 26, 58, 60, 55,
    14, 13, 16, 24, 40, 57, 69, 56,
    14, 17, 22, 29, 51, 87, 80, 62,
    18, 22, 37, 56, 68, 109, 103, 77,
    24, 35, 55, 64, 81, 104, 113, 92,
    49, 64, 78, 87, 103, 121, 120, 101,
    72, 92, 95, 98, 112, 100, 103, 99,
)

_STD_CHROMA_QT: tuple[int, ...] = (
    17, 18, 24, 47, 99, 99, 99, 99,
    18, 21, 26, 66, 99, 99, 99, 99,
    24, 26, 56, 99, 99, 99, 99, 99,
    47, 66, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99,
    99, 99, 99, 99, 99, 99, 99, 99,
)

# Standard ITU-T T.81 Annex K Huffman tables
_STD_DC_LUMA_BITS = bytes([0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0])
_STD_DC_LUMA_VALS = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])

_STD_DC_CHROMA_BITS = bytes([0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0])
_STD_DC_CHROMA_VALS = bytes([0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11])

_STD_AC_LUMA_BITS = bytes([0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 125])
_STD_AC_LUMA_VALS = bytes([
    0x01, 0x02, 0x03, 0x00, 0x04, 0x11, 0x05, 0x12, 0x21, 0x31, 0x41, 0x06, 0x13, 0x51, 0x61, 0x07,
    0x22, 0x71, 0x14, 0x32, 0x81, 0x91, 0xA1, 0x08, 0x23, 0x42, 0xB1, 0xC1, 0x15, 0x52, 0xD1, 0xF0,
    0x24, 0x33, 0x62, 0x72, 0x82, 0x09, 0x0A, 0x16, 0x17, 0x18, 0x19, 0x1A, 0x25, 0x26, 0x27, 0x28,
    0x29, 0x2A, 0x34, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48, 0x49,
    0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68, 0x69,
    0x6A, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x83, 0x84, 0x85, 0x86, 0x87, 0x88, 0x89,
    0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0xA2, 0xA3, 0xA4, 0xA5, 0xA6, 0xA7,
    0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3, 0xC4, 0xC5,
    0xC6, 0xC7, 0xC8, 0xC9, 0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA, 0xE1, 0xE2,
    0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF1, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7, 0xF8,
    0xF9, 0xFA,
])

_STD_AC_CHROMA_BITS = bytes([0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 119])
_STD_AC_CHROMA_VALS = bytes([
    0x00, 0x01, 0x02, 0x03, 0x11, 0x04, 0x05, 0x21, 0x31, 0x06, 0x12, 0x41, 0x51, 0x07, 0x61, 0x71,
    0x13, 0x22, 0x32, 0x81, 0x08, 0x14, 0x42, 0x91, 0xA1, 0xB1, 0xC1, 0x09, 0x23, 0x33, 0x52, 0xF0,
    0x15, 0x62, 0x72, 0xD1, 0x0A, 0x16, 0x24, 0x34, 0xE1, 0x25, 0xF1, 0x17, 0x18, 0x19, 0x1A, 0x26,
    0x27, 0x28, 0x29, 0x2A, 0x35, 0x36, 0x37, 0x38, 0x39, 0x3A, 0x43, 0x44, 0x45, 0x46, 0x47, 0x48,
    0x49, 0x4A, 0x53, 0x54, 0x55, 0x56, 0x57, 0x58, 0x59, 0x5A, 0x63, 0x64, 0x65, 0x66, 0x67, 0x68,
    0x69, 0x6A, 0x73, 0x74, 0x75, 0x76, 0x77, 0x78, 0x79, 0x7A, 0x82, 0x83, 0x84, 0x85, 0x86, 0x87,
    0x88, 0x89, 0x8A, 0x92, 0x93, 0x94, 0x95, 0x96, 0x97, 0x98, 0x99, 0x9A, 0xA2, 0xA3, 0xA4, 0xA5,
    0xA6, 0xA7, 0xA8, 0xA9, 0xAA, 0xB2, 0xB3, 0xB4, 0xB5, 0xB6, 0xB7, 0xB8, 0xB9, 0xBA, 0xC2, 0xC3,
    0xC4, 0xC5, 0xC6, 0xC7, 0xC8, 0xC9, 0xCA, 0xD2, 0xD3, 0xD4, 0xD5, 0xD6, 0xD7, 0xD8, 0xD9, 0xDA,
    0xE2, 0xE3, 0xE4, 0xE5, 0xE6, 0xE7, 0xE8, 0xE9, 0xEA, 0xF2, 0xF3, 0xF4, 0xF5, 0xF6, 0xF7, 0xF8,
    0xF9, 0xFA,
])
# fmt: on

# Precomputed orthonormal 8-point DCT cosine constants
_DCT_C0 = 0.5 / math.sqrt(2.0)
_DCT_C2_0 = 0.5 * math.cos(2.0 * math.pi / 16.0)
_DCT_C2_1 = 0.5 * math.cos(6.0 * math.pi / 16.0)
_DCT_K1 = 0.5 * math.cos(1.0 * math.pi / 16.0)
_DCT_K3 = 0.5 * math.cos(3.0 * math.pi / 16.0)
_DCT_K5 = 0.5 * math.cos(5.0 * math.pi / 16.0)
_DCT_K7 = 0.5 * math.cos(7.0 * math.pi / 16.0)


def _build_huff_enc(bits: bytes, vals: bytes) -> dict[int, tuple[int, int]]:
    table: dict[int, tuple[int, int]] = {}
    code = 0
    idx = 0
    for length in range(1, 17):
        count = bits[length - 1]
        for _ in range(count):
            table[vals[idx]] = (code, length)
            code += 1
            idx += 1
        code <<= 1
    return table


_ENC_DC_LUMA = _build_huff_enc(_STD_DC_LUMA_BITS, _STD_DC_LUMA_VALS)
_ENC_DC_CHROMA = _build_huff_enc(_STD_DC_CHROMA_BITS, _STD_DC_CHROMA_VALS)
_ENC_AC_LUMA = _build_huff_enc(_STD_AC_LUMA_BITS, _STD_AC_LUMA_VALS)
_ENC_AC_CHROMA = _build_huff_enc(_STD_AC_CHROMA_BITS, _STD_AC_CHROMA_VALS)

# Precomputed JPEG magnitude category & bit-encoding for signed diffs in [-2047..2047]
_MAG_CAT: list[int] = [0] * 4096
_MAG_BITS: list[int] = [0] * 4096
for _v in range(-2047, 2048):
    _idx = _v + 2048
    if _v == 0:
        _MAG_CAT[_idx] = 0
        _MAG_BITS[_idx] = 0
    else:
        _av = abs(_v)
        _cat = _av.bit_length()
        _MAG_CAT[_idx] = _cat
        _MAG_BITS[_idx] = _v if _v > 0 else ((1 << _cat) - 1 + _v)


def _scale_qt(base: tuple[int, ...], quality: int) -> tuple[int, ...]:
    q = max(1, min(100, int(quality)))
    scale = (5000 // q) if q < 50 else (200 - 2 * q)
    return tuple(max(1, min(255, (v * scale + 50) // 100)) for v in base)


def _fdct_8x8(block: list[float]) -> list[float]:
    """Orthonormal separable 8x8 forward DCT (row pass then column pass)."""
    c0, c20, c21 = _DCT_C0, _DCT_C2_0, _DCT_C2_1
    k1, k3, k5, k7 = _DCT_K1, _DCT_K3, _DCT_K5, _DCT_K7
    tmp = [0.0] * 64
    for r in range(0, 64, 8):
        x0, x1, x2, x3, x4, x5, x6, x7 = block[r : r + 8]
        s0, s1, s2, s3 = x0 + x7, x1 + x6, x2 + x5, x3 + x4
        d0, d1, d2, d3 = x0 - x7, x1 - x6, x2 - x5, x3 - x4
        tmp[r] = (s0 + s1 + s2 + s3) * c0
        tmp[r + 4] = (s0 - s1 - s2 + s3) * c0
        s03, s12 = s0 - s3, s1 - s2
        tmp[r + 2] = s03 * c20 + s12 * c21
        tmp[r + 6] = s03 * c21 - s12 * c20
        tmp[r + 1] = d0 * k1 + d1 * k3 + d2 * k5 + d3 * k7
        tmp[r + 3] = d0 * k3 - d1 * k7 - d2 * k1 - d3 * k5
        tmp[r + 5] = d0 * k5 - d1 * k1 + d2 * k7 + d3 * k3
        tmp[r + 7] = d0 * k7 - d1 * k5 + d2 * k3 - d3 * k1
    out = [0.0] * 64
    for c in range(8):
        x0 = tmp[c]
        x1 = tmp[c + 8]
        x2 = tmp[c + 16]
        x3 = tmp[c + 24]
        x4 = tmp[c + 32]
        x5 = tmp[c + 40]
        x6 = tmp[c + 48]
        x7 = tmp[c + 56]
        s0, s1, s2, s3 = x0 + x7, x1 + x6, x2 + x5, x3 + x4
        d0, d1, d2, d3 = x0 - x7, x1 - x6, x2 - x5, x3 - x4
        out[c] = (s0 + s1 + s2 + s3) * c0
        out[c + 32] = (s0 - s1 - s2 + s3) * c0
        s03, s12 = s0 - s3, s1 - s2
        out[c + 16] = s03 * c20 + s12 * c21
        out[c + 48] = s03 * c21 - s12 * c20
        out[c + 8] = d0 * k1 + d1 * k3 + d2 * k5 + d3 * k7
        out[c + 24] = d0 * k3 - d1 * k7 - d2 * k1 - d3 * k5
        out[c + 40] = d0 * k5 - d1 * k1 + d2 * k7 + d3 * k3
        out[c + 56] = d0 * k7 - d1 * k5 + d2 * k3 - d3 * k1
    return out


def _idct_8x8(coeff: list[float]) -> list[float]:
    """Orthonormal separable 8x8 inverse DCT (column pass then row pass)."""
    c0, c20, c21 = _DCT_C0, _DCT_C2_0, _DCT_C2_1
    k1, k3, k5, k7 = _DCT_K1, _DCT_K3, _DCT_K5, _DCT_K7
    tmp = [0.0] * 64
    for c in range(8):
        v0 = coeff[c]
        v1 = coeff[c + 8]
        v2 = coeff[c + 16]
        v3 = coeff[c + 24]
        v4 = coeff[c + 32]
        v5 = coeff[c + 40]
        v6 = coeff[c + 48]
        v7 = coeff[c + 56]
        if v1 == 0.0 and v2 == 0.0 and v3 == 0.0 and v4 == 0.0 and v5 == 0.0 and v6 == 0.0 and v7 == 0.0:
            dc = v0 * c0
            tmp[c] = tmp[c + 8] = tmp[c + 16] = tmp[c + 24] = dc
            tmp[c + 32] = tmp[c + 40] = tmp[c + 48] = tmp[c + 56] = dc
            continue
        e0 = (v0 + v4) * c0
        e1 = (v0 - v4) * c0
        t20 = v2 * c20 + v6 * c21
        t21 = v2 * c21 - v6 * c20
        a0 = e0 + t20
        a3 = e0 - t20
        a1 = e1 + t21
        a2 = e1 - t21
        b0 = v1 * k1 + v3 * k3 + v5 * k5 + v7 * k7
        b1 = v1 * k3 - v3 * k7 - v5 * k1 - v7 * k5
        b2 = v1 * k5 - v3 * k1 + v5 * k7 + v7 * k3
        b3 = v1 * k7 - v3 * k5 + v5 * k3 - v7 * k1
        tmp[c] = a0 + b0
        tmp[c + 56] = a0 - b0
        tmp[c + 8] = a1 + b1
        tmp[c + 48] = a1 - b1
        tmp[c + 16] = a2 + b2
        tmp[c + 40] = a2 - b2
        tmp[c + 24] = a3 + b3
        tmp[c + 32] = a3 - b3
    out = [0.0] * 64
    for r in range(0, 64, 8):
        v0, v1, v2, v3, v4, v5, v6, v7 = tmp[r : r + 8]
        e0 = (v0 + v4) * c0
        e1 = (v0 - v4) * c0
        t20 = v2 * c20 + v6 * c21
        t21 = v2 * c21 - v6 * c20
        a0 = e0 + t20
        a3 = e0 - t20
        a1 = e1 + t21
        a2 = e1 - t21
        b0 = v1 * k1 + v3 * k3 + v5 * k5 + v7 * k7
        b1 = v1 * k3 - v3 * k7 - v5 * k1 - v7 * k5
        b2 = v1 * k5 - v3 * k1 + v5 * k7 + v7 * k3
        b3 = v1 * k7 - v3 * k5 + v5 * k3 - v7 * k1
        out[r] = a0 + b0
        out[r + 7] = a0 - b0
        out[r + 1] = a1 + b1
        out[r + 6] = a1 - b1
        out[r + 2] = a2 + b2
        out[r + 5] = a2 - b2
        out[r + 3] = a3 + b3
        out[r + 4] = a3 - b3
    return out


class _JpegBitWriter:
    __slots__ = ("out", "buf", "nbits")

    def __init__(self) -> None:
        self.out = bytearray()
        self.buf = 0
        self.nbits = 0

    def write(self, code: int, length: int) -> None:
        buf = (self.buf << length) | code
        nbits = self.nbits + length
        out = self.out
        while nbits >= 8:
            nbits -= 8
            byte = (buf >> nbits) & 0xFF
            out.append(byte)
            if byte == 0xFF:
                out.append(0x00)
        self.buf = buf & ((1 << nbits) - 1) if nbits else 0
        self.nbits = nbits

    def flush(self) -> None:
        if self.nbits > 0:
            pad = 8 - self.nbits
            byte = ((self.buf << pad) | ((1 << pad) - 1)) & 0xFF
            self.out.append(byte)
            if byte == 0xFF:
                self.out.append(0x00)
            self.buf = 0
            self.nbits = 0


def _encode_block(
    bw: _JpegBitWriter,
    block: list[float],
    uniform: bool,
    inv_qt: tuple[float, ...],
    prev_dc: int,
    dc_tbl: dict[int, tuple[int, int]],
    ac_tbl: dict[int, tuple[int, int]],
) -> int:
    mag_cat = _MAG_CAT
    mag_bits = _MAG_BITS
    if uniform:
        dc = max(-1023, min(1023, round(block[0] * 8.0 * inv_qt[0])))
        diff = max(-2047, min(2047, dc - prev_dc))
        didx = diff + 2048
        cat = mag_cat[didx]
        code, clen = dc_tbl[cat]
        bw.write(code, clen)
        if cat:
            bw.write(mag_bits[didx], cat)
        eob_code, eob_len = ac_tbl[0x00]
        bw.write(eob_code, eob_len)
        return dc

    dct = _fdct_8x8(block)
    dc = max(-1023, min(1023, round(dct[0] * inv_qt[0])))
    diff = max(-2047, min(2047, dc - prev_dc))
    didx = diff + 2048
    cat = mag_cat[didx]
    code, clen = dc_tbl[cat]
    bw.write(code, clen)
    if cat:
        bw.write(mag_bits[didx], cat)

    # Quantize AC coefficients in zigzag order
    zz = _ZIGZAG
    last_nz = 0
    qac = [0] * 64
    for i in range(1, 64):
        ni = zz[i]
        qv = round(dct[ni] * inv_qt[ni])
        if qv != 0:
            if qv < -1023:
                qv = -1023
            elif qv > 1023:
                qv = 1023
            qac[i] = qv
            last_nz = i

    if last_nz == 0:
        eob_code, eob_len = ac_tbl[0x00]
        bw.write(eob_code, eob_len)
        return dc

    zrl_code, zrl_len = ac_tbl[0xF0]
    zeros = 0
    for i in range(1, last_nz + 1):
        qv = qac[i]
        if qv == 0:
            zeros += 1
        else:
            while zeros >= 16:
                bw.write(zrl_code, zrl_len)
                zeros -= 16
            vidx = qv + 2048
            c = mag_cat[vidx]
            sym = (zeros << 4) | c
            code, clen = ac_tbl[sym]
            bw.write(code, clen)
            bw.write(mag_bits[vidx], c)
            zeros = 0
    if last_nz < 63:
        eob_code, eob_len = ac_tbl[0x00]
        bw.write(eob_code, eob_len)
    return dc


def _py_encode_jpeg(img: RawImage, quality: int = 75, *, subsampling: str = "4:4:4") -> bytes:
    """Standards-compliant Baseline DCT (SOF0) JPEG encoder (4:4:4 or 4:2:0)."""
    if img.mode != "RGB":
        img = img.convert("RGB")
    w, h = img.width, img.height
    if subsampling not in ("4:4:4", "4:2:0"):
        raise ValueError(f"unsupported subsampling: {subsampling!r}")

    q_luma = _scale_qt(_STD_LUMA_QT, quality)
    q_chroma = _scale_qt(_STD_CHROMA_QT, quality)
    inv_luma = tuple(1.0 / v for v in q_luma)
    inv_chroma = tuple(1.0 / v for v in q_chroma)

    out = bytearray()
    # SOI
    out.extend(b"\xff\xd8")
    # APP0 JFIF 1.01
    out.extend(b"\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00")
    # DQT 0 (luma) & DQT 1 (chroma) in zigzag order
    out.extend(b"\xff\xdb\x00\x43\x00")
    out.extend(bytes(q_luma[zi] for zi in _ZIGZAG))
    out.extend(b"\xff\xdb\x00\x43\x01")
    out.extend(bytes(q_chroma[zi] for zi in _ZIGZAG))
    # SOF0
    y_samp = 0x22 if subsampling == "4:2:0" else 0x11
    out.extend(struct.pack(">BBHBHHB", 0xFF, 0xC0, 17, 8, h, w, 3))
    out.extend(bytes([1, y_samp, 0, 2, 0x11, 1, 3, 0x11, 1]))
    # DHT tables (DC luma, AC luma, DC chroma, AC chroma)
    for tc_th, bits, vals in (
        (0x00, _STD_DC_LUMA_BITS, _STD_DC_LUMA_VALS),
        (0x10, _STD_AC_LUMA_BITS, _STD_AC_LUMA_VALS),
        (0x01, _STD_DC_CHROMA_BITS, _STD_DC_CHROMA_VALS),
        (0x11, _STD_AC_CHROMA_BITS, _STD_AC_CHROMA_VALS),
    ):
        seg_len = 2 + 1 + 16 + len(vals)
        out.extend(struct.pack(">BBHB", 0xFF, 0xC4, seg_len, tc_th))
        out.extend(bits)
        out.extend(vals)
    # SOS
    out.extend(b"\xff\xda\x00\x0c\x03\x01\x00\x02\x11\x03\x11\x00\x3f\x00")

    bw = _JpegBitWriter()
    buf = img._buf
    stride = w * 3

    # Ultra-fast path for uniform solid-color images
    if _is_uniform(buf, 3):
        r0, g0, b0 = buf[0], buf[1], buf[2]
        yv = 0.299 * r0 + 0.587 * g0 + 0.114 * b0 - 128.0
        cbv = -0.168736 * r0 - 0.331264 * g0 + 0.5 * b0
        crv = 0.5 * r0 - 0.418688 * g0 - 0.081312 * b0
        yb = [yv] * 64
        cbb = [cbv] * 64
        crb = [crv] * 64
        pdc_y = pdc_cb = pdc_cr = 0
        if subsampling == "4:4:4":
            mcus = ((w + 7) // 8) * ((h + 7) // 8)
            for _ in range(mcus):
                pdc_y = _encode_block(bw, yb, True, inv_luma, pdc_y, _ENC_DC_LUMA, _ENC_AC_LUMA)
                pdc_cb = _encode_block(bw, cbb, True, inv_chroma, pdc_cb, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
                pdc_cr = _encode_block(bw, crb, True, inv_chroma, pdc_cr, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
        else:
            mcus = ((w + 15) // 16) * ((h + 15) // 16)
            for _ in range(mcus):
                for _k in range(4):
                    pdc_y = _encode_block(bw, yb, True, inv_luma, pdc_y, _ENC_DC_LUMA, _ENC_AC_LUMA)
                pdc_cb = _encode_block(bw, cbb, True, inv_chroma, pdc_cb, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
                pdc_cr = _encode_block(bw, crb, True, inv_chroma, pdc_cr, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
        bw.flush()
        out.extend(bw.out)
        out.extend(b"\xff\xd9")
        return bytes(out)

    pdc_y = pdc_cb = pdc_cr = 0
    max_x = w - 1
    max_y = h - 1

    if subsampling == "4:4:4":
        yb = [0.0] * 64
        cbb = [0.0] * 64
        crb = [0.0] * 64
        for by in range(0, h, 8):
            for bx in range(0, w, 8):
                # Check uniform 8x8 RGB tile fast-path
                y_end = min(by + 8, h)
                x_end = min(bx + 8, w)
                first_off = by * stride + bx * 3
                r0, g0, b0 = buf[first_off], buf[first_off + 1], buf[first_off + 2]
                uniform = True
                row_px = x_end - bx
                ref_row = bytes((r0, g0, b0)) * row_px
                row_bytes = row_px * 3
                for py in range(by, y_end):
                    off = py * stride + bx * 3
                    if buf[off : off + row_bytes] != ref_row:
                        uniform = False
                        break
                if uniform:
                    yb[0] = 0.299 * r0 + 0.587 * g0 + 0.114 * b0 - 128.0
                    cbb[0] = -0.168736 * r0 - 0.331264 * g0 + 0.5 * b0
                    crb[0] = 0.5 * r0 - 0.418688 * g0 - 0.081312 * b0
                    pdc_y = _encode_block(bw, yb, True, inv_luma, pdc_y, _ENC_DC_LUMA, _ENC_AC_LUMA)
                    pdc_cb = _encode_block(bw, cbb, True, inv_chroma, pdc_cb, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
                    pdc_cr = _encode_block(bw, crb, True, inv_chroma, pdc_cr, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
                    continue
                idx = 0
                for dy in range(8):
                    py = by + dy
                    if py > max_y:
                        py = max_y
                    row_off = py * stride
                    for dx in range(8):
                        px = bx + dx
                        if px > max_x:
                            px = max_x
                        o = row_off + px * 3
                        r = buf[o]
                        g = buf[o + 1]
                        b = buf[o + 2]
                        yb[idx] = 0.299 * r + 0.587 * g + 0.114 * b - 128.0
                        cbb[idx] = -0.168736 * r - 0.331264 * g + 0.5 * b
                        crb[idx] = 0.5 * r - 0.418688 * g - 0.081312 * b
                        idx += 1
                pdc_y = _encode_block(bw, yb, False, inv_luma, pdc_y, _ENC_DC_LUMA, _ENC_AC_LUMA)
                pdc_cb = _encode_block(bw, cbb, False, inv_chroma, pdc_cb, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
                pdc_cr = _encode_block(bw, crb, False, inv_chroma, pdc_cr, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
    else:
        # 4:2:0 subsampling: 16x16 MCU = 4 Y blocks + 1 Cb + 1 Cr
        yb = [0.0] * 64
        cbb = [0.0] * 64
        crb = [0.0] * 64
        for mcu_y in range(0, h, 16):
            for mcu_x in range(0, w, 16):
                # 4 luminance 8x8 blocks (TL, TR, BL, BR)
                for sy in (0, 8):
                    for sx in (0, 8):
                        idx = 0
                        by = mcu_y + sy
                        bx = mcu_x + sx
                        for dy in range(8):
                            py = min(by + dy, max_y)
                            row_off = py * stride
                            for dx in range(8):
                                px = min(bx + dx, max_x)
                                o = row_off + px * 3
                                yb[idx] = 0.299 * buf[o] + 0.587 * buf[o + 1] + 0.114 * buf[o + 2] - 128.0
                                idx += 1
                        pdc_y = _encode_block(bw, yb, False, inv_luma, pdc_y, _ENC_DC_LUMA, _ENC_AC_LUMA)
                # Downsampled Cb, Cr (2x2 average per chroma sample)
                idx = 0
                for cy in range(8):
                    py0 = min(mcu_y + cy * 2, max_y)
                    py1 = min(mcu_y + cy * 2 + 1, max_y)
                    r0_off = py0 * stride
                    r1_off = py1 * stride
                    for cx in range(8):
                        px0 = min(mcu_x + cx * 2, max_x) * 3
                        px1 = min(mcu_x + cx * 2 + 1, max_x) * 3
                        o00, o01, o10, o11 = r0_off + px0, r0_off + px1, r1_off + px0, r1_off + px1
                        rf = 0.25 * (buf[o00] + buf[o01] + buf[o10] + buf[o11])
                        gf = 0.25 * (buf[o00 + 1] + buf[o01 + 1] + buf[o10 + 1] + buf[o11 + 1])
                        bf = 0.25 * (buf[o00 + 2] + buf[o01 + 2] + buf[o10 + 2] + buf[o11 + 2])
                        cbb[idx] = -0.168736 * rf - 0.331264 * gf + 0.5 * bf
                        crb[idx] = 0.5 * rf - 0.418688 * gf - 0.081312 * bf
                        idx += 1
                pdc_cb = _encode_block(bw, cbb, False, inv_chroma, pdc_cb, _ENC_DC_CHROMA, _ENC_AC_CHROMA)
                pdc_cr = _encode_block(bw, crb, False, inv_chroma, pdc_cr, _ENC_DC_CHROMA, _ENC_AC_CHROMA)

    bw.flush()
    out.extend(bw.out)
    out.extend(b"\xff\xd9")
    return bytes(out)


# ===========================================================================
# Pure-Python Baseline DCT JPEG Decoder (SOF0, 1/3 comp, 4:4:4/4:2:2/4:2:0, DRI)
# ===========================================================================


class _HuffDecTable:
    """Fast canonical Huffman decoder with 8-bit prefix lookup table."""

    __slots__ = ("fast", "mincode", "maxcode", "valptr", "vals", "min_len")

    def __init__(self, bits: bytes, vals: bytes) -> None:
        if len(bits) != 16:
            raise ValueError("invalid JPEG DHT bit-length table")
        total = sum(bits)
        if total > 256 or total != len(vals):
            raise ValueError(f"invalid JPEG DHT symbol count: {total}")
        self.vals = vals
        self.fast: list[tuple[int, int] | None] = [None] * 256
        self.mincode = [0] * 17
        self.maxcode = [-1] * 17
        self.valptr = [0] * 17
        min_len = 17
        code = 0
        idx = 0
        for length in range(1, 17):
            count = bits[length - 1]
            if count > 0:
                if code + count > (1 << length):
                    raise ValueError(f"oversubscribed JPEG Huffman table at length {length}")
                if length < min_len:
                    min_len = length
                self.valptr[length] = idx
                self.mincode[length] = code
                for _ in range(count):
                    if code >= (1 << length):
                        raise ValueError(f"invalid JPEG Huffman code at length {length}")
                    sym = vals[idx]
                    if length <= 8:
                        shift = 8 - length
                        base = code << shift
                        entry = (sym, length)
                        for fill in range(1 << shift):
                            self.fast[base | fill] = entry
                    code += 1
                    idx += 1
                self.maxcode[length] = code - 1
            code <<= 1
        self.min_len = min_len if min_len <= 16 else 1


class _JpegBitReader:
    __slots__ = ("data", "pos", "end", "buf", "nbits", "marker", "eof", "pad_bits", "overread_bits", "bytes_read")

    def __init__(self, data: bytes, pos: int) -> None:
        self.data = data
        self.pos = pos
        self.end = len(data)
        self.buf = 0
        self.nbits = 0
        self.marker = 0
        self.eof = False
        self.pad_bits = 0
        self.overread_bits = 0
        self.bytes_read = 0

    def _fill(self, need: int) -> None:
        data = self.data
        end = self.end
        pos = self.pos
        nbits = self.nbits
        buf = self.buf & ((1 << nbits) - 1) if nbits else 0
        while nbits < need:
            if self.marker or self.eof:
                buf <<= 8
                nbits += 8
                self.pad_bits += 8
                continue
            if pos >= end:
                self.eof = True
                self.marker = 0xD9
                buf <<= 8
                nbits += 8
                self.pad_bits += 8
                continue
            b = data[pos]
            pos += 1
            if b == 0xFF:
                while pos < end and data[pos] == 0xFF:
                    pos += 1
                if pos >= end:
                    self.eof = True
                    self.marker = 0xD9
                    buf <<= 8
                    nbits += 8
                    self.pad_bits += 8
                    continue
                nxt = data[pos]
                pos += 1
                if nxt == 0x00:
                    b = 0xFF
                else:
                    self.marker = nxt
                    if not (0xD0 <= nxt <= 0xD7):
                        self.eof = True
                    buf <<= 8
                    nbits += 8
                    self.pad_bits += 8
                    continue
            buf = (buf << 8) | b
            nbits += 8
            self.bytes_read += 1
        self.pos = pos
        self.buf = buf
        self.nbits = nbits

    def _consume(self, n: int) -> None:
        self.nbits -= n
        if self.nbits < self.pad_bits:
            self.overread_bits += self.pad_bits - self.nbits
            self.pad_bits = self.nbits
            if self.overread_bits > 16:
                raise ValueError("truncated JPEG scan data")

    def decode_huff(self, tbl: _HuffDecTable) -> int:
        if self.nbits < 8:
            self._fill(8)
        top8 = (self.buf >> (self.nbits - 8)) & 0xFF
        hit = tbl.fast[top8]
        if hit is not None:
            sym, length = hit
            self._consume(length)
            return sym
        # Slow path for 9..16 bit codes
        if self.nbits < 16:
            self._fill(16)
        code = top8
        bit_pos = self.nbits - 8
        for length in range(9, 17):
            bit_pos -= 1
            code = (code << 1) | ((self.buf >> bit_pos) & 1)
            if code <= tbl.maxcode[length]:
                idx = tbl.valptr[length] + (code - tbl.mincode[length])
                if idx >= len(tbl.vals):
                    raise ValueError("corrupt JPEG Huffman symbol")
                self._consume(length)
                return tbl.vals[idx]
        raise ValueError("invalid JPEG Huffman code")

    def read_bits(self, n: int) -> int:
        if n == 0:
            return 0
        if self.nbits < n:
            self._fill(n)
        v = (self.buf >> (self.nbits - n)) & ((1 << n) - 1)
        self._consume(n)
        return v

    def read_signed(self, n: int) -> int:
        if n == 0:
            return 0
        v = self.read_bits(n)
        if v < (1 << (n - 1)):
            v -= (1 << n) - 1
        return v

    def consume_restart(self) -> None:
        """Align to byte boundary and consume expected RST0..RST7 marker."""
        self.nbits = 0
        self.buf = 0
        self.pad_bits = 0
        self.overread_bits = 0
        if 0xD0 <= self.marker <= 0xD7:
            self.marker = 0
            return
        if self.eof or self.marker == 0xD9:
            raise ValueError("truncated JPEG scan data")
        # Scan forward for the restart marker if not yet consumed into self.marker
        data = self.data
        pos = self.pos
        end = self.end
        while pos + 1 < end:
            if data[pos] == 0xFF:
                while pos < end and data[pos] == 0xFF:
                    pos += 1
                if pos < end and 0xD0 <= data[pos] <= 0xD7:
                    self.pos = pos + 1
                    self.marker = 0
                    return
                if pos < end and data[pos] == 0xD9:
                    self.pos = pos + 1
                    self.marker = 0xD9
                    self.eof = True
                    raise ValueError("truncated JPEG scan data")
            pos += 1
        self.pos = pos
        self.eof = True
        raise ValueError("truncated JPEG scan data")


def _decode_block_idct(
    br: _JpegBitReader,
    qt: list[int],
    dc_tbl: _HuffDecTable,
    ac_tbl: _HuffDecTable,
    prev_dc: int,
) -> tuple[list[float], int, bool]:
    cat = br.decode_huff(dc_tbl)
    if cat > 11:
        raise ValueError(f"invalid JPEG DC category: {cat}")
    dc = prev_dc + br.read_signed(cat)
    coeff = [0.0] * 64
    coeff[0] = float(dc * qt[0])
    zz = _ZIGZAG
    k = 1
    has_ac = False
    while k < 64:
        rs = br.decode_huff(ac_tbl)
        if rs == 0x00:  # EOB
            break
        if rs == 0xF0:  # ZRL (16 zeros)
            k += 16
            continue
        run = rs >> 4
        size = rs & 0x0F
        if size > 10:
            raise ValueError(f"invalid JPEG AC size: {size}")
        k += run
        if k >= 64:
            raise ValueError("JPEG AC coefficient overflow")
        val = br.read_signed(size)
        ni = zz[k]
        coeff[ni] = float(val * qt[ni])
        has_ac = True
        k += 1
    if not has_ac:
        dc_val = coeff[0] * 0.125
        return ([dc_val] * 64, dc, True)
    return (_idct_8x8(coeff), dc, False)


def _py_decode_jpeg(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
    """Decode any baseline sequential JPEG (SOF0, 1 or 3 components, 4:4:4/4:2:2/4:2:0, DRI)."""
    w, h = probe_jpeg(data, max_pixels=max_pixels)
    n = len(data)
    pos = 2

    qts: dict[int, list[int]] = {}
    dc_huffs: dict[int, _HuffDecTable] = {}
    ac_huffs: dict[int, _HuffDecTable] = {}
    comps: list[tuple[int, int, int, int]] = []  # (cid, hs, vs, qt_id)
    restart_interval = 0
    sos_pos = -1
    scan_comps: list[tuple[int, int, int]] = []  # (comp_idx, dc_id, ac_id)
    is_sof0 = False

    while pos < n:
        if data[pos] != 0xFF:
            raise ValueError(f"corrupt JPEG marker stream at {pos}")
        while pos < n and data[pos] == 0xFF:
            pos += 1
        if pos >= n:
            raise ValueError("truncated JPEG")
        marker = data[pos]
        pos += 1
        if marker == 0xD9:
            break
        if marker == 0x01 or 0xD0 <= marker <= 0xD8:
            continue
        if pos + 2 > n:
            raise ValueError("truncated JPEG segment length")
        seg_len = (data[pos] << 8) | data[pos + 1]
        if seg_len < 2 or pos + seg_len > n:
            raise ValueError("truncated JPEG segment")
        seg_end = pos + seg_len
        p = pos + 2

        if marker == 0xDB:  # DQT
            while p < seg_end:
                pq_tq = data[p]
                p += 1
                pq = pq_tq >> 4
                tq = pq_tq & 0x0F
                if pq == 0:
                    if p + 64 > seg_end:
                        raise ValueError("truncated 8-bit DQT")
                    qt = [0] * 64
                    for zi in range(64):
                        qt[_ZIGZAG[zi]] = data[p + zi]
                    p += 64
                elif pq == 1:
                    if p + 128 > seg_end:
                        raise ValueError("truncated 16-bit DQT")
                    qt = [0] * 64
                    for zi in range(64):
                        qt[_ZIGZAG[zi]] = (data[p + zi * 2] << 8) | data[p + zi * 2 + 1]
                    p += 128
                else:
                    raise ValueError(f"invalid DQT precision: {pq}")
                qts[tq] = qt
        elif marker == 0xC4:  # DHT
            while p < seg_end:
                if p + 17 > seg_end:
                    raise ValueError("truncated DHT header")
                tc_th = data[p]
                tc = tc_th >> 4
                th = tc_th & 0x0F
                bits = bytes(data[p + 1 : p + 17])
                total = sum(bits)
                if total > 256:
                    raise ValueError(f"invalid JPEG DHT symbol count: {total}")
                p += 17
                if p + total > seg_end:
                    raise ValueError("truncated DHT values")
                vals = bytes(data[p : p + total])
                p += total
                tbl = _HuffDecTable(bits, vals)
                if tc == 0:
                    dc_huffs[th] = tbl
                elif tc == 1:
                    ac_huffs[th] = tbl
                else:
                    raise ValueError(f"invalid DHT table class: {tc}")
        elif marker == 0xDD:  # DRI
            if seg_len != 4:
                raise ValueError("invalid DRI length")
            restart_interval = (data[p] << 8) | data[p + 1]
        elif marker in (0xC0, 0xC1):  # SOF0 / SOF1 baseline/extended sequential
            if seg_len < 8 or p + 6 > seg_end:
                raise ValueError("truncated JPEG SOF segment")
            if is_sof0:
                raise ValueError("duplicate JPEG SOF marker")
            prec = data[p]
            if prec != 8:
                raise ValueError(f"unsupported JPEG sample precision: {prec}")
            sh, sw = struct.unpack_from(">HH", data, p + 1)
            if sw <= 0 or sh <= 0 or sw * sh > max_pixels:
                raise ValueError(f"invalid JPEG dimensions: {sw}x{sh}")
            ncomp = data[p + 5]
            if ncomp not in (1, 3):
                raise ValueError(f"unsupported JPEG component count: {ncomp}")
            if seg_len < 8 + 3 * ncomp or p + 6 + 3 * ncomp > seg_end:
                raise ValueError("truncated JPEG SOF component table")
            comps = []
            seen_sof_cids: set[int] = set()
            cp = p + 6
            for _ in range(ncomp):
                cid = data[cp]
                if cid in seen_sof_cids:
                    raise ValueError(f"duplicate JPEG SOF component id: {cid}")
                seen_sof_cids.add(cid)
                hv = data[cp + 1]
                hs = hv >> 4
                vs = hv & 0x0F
                tq = data[cp + 2]
                if hs < 1 or vs < 1 or hs > 4 or vs > 4:
                    raise ValueError(f"invalid JPEG sampling factor: {hs}x{vs}")
                comps.append((cid, hs, vs, tq))
                cp += 3
            is_sof0 = True
        elif marker == 0xC2:
            raise ValueError("progressive JPEG (SOF2) not supported by pure-Python baseline decoder")
        elif marker == 0xDA:  # SOS
            if not is_sof0 or not comps:
                raise ValueError("JPEG SOS before valid SOF0")
            if p >= seg_end:
                raise ValueError("truncated JPEG SOS header")
            ns = data[p]
            if ns != len(comps):
                raise ValueError("multi-scan JPEG not supported")
            if seg_len < 2 + 1 + 2 * ns + 3 or p + 1 + 2 * ns + 3 > seg_end:
                raise ValueError("truncated JPEG SOS segment")
            cid_to_idx = {c[0]: idx for idx, c in enumerate(comps)}
            seen_scan_cids: set[int] = set()
            scan_comps = []
            sp = p + 1
            for _ in range(ns):
                cs = data[sp]
                td_ta = data[sp + 1]
                if cs not in cid_to_idx:
                    raise ValueError(f"unknown SOS component id: {cs}")
                if cs in seen_scan_cids:
                    raise ValueError(f"duplicate SOS component id: {cs}")
                seen_scan_cids.add(cs)
                scan_comps.append((cid_to_idx[cs], td_ta >> 4, td_ta & 0x0F))
                sp += 2
            if len(seen_scan_cids) != len(comps):
                raise ValueError("missing SOF0 component in JPEG SOS")
            sos_pos = seg_end
            break
        pos = seg_end

    if sos_pos < 0:
        raise ValueError("truncated JPEG: missing SOS")

    # Validate required tables exist
    for c_idx, td, ta in scan_comps:
        _, _, _, tq = comps[c_idx]
        if tq not in qts:
            raise ValueError(f"missing JPEG quantization table {tq}")
        if td not in dc_huffs or ta not in ac_huffs:
            raise ValueError(f"missing JPEG Huffman table ({td}, {ta})")

    max_h = max(c[1] for c in comps)
    max_v = max(c[2] for c in comps)
    mcu_w = max_h * 8
    mcu_h = max_v * 8
    mcus_x = (w + mcu_w - 1) // mcu_w
    mcus_y = (h + mcu_h - 1) // mcu_h
    total_mcus = mcus_x * mcus_y
    remaining_bytes = n - sos_pos

    br = _JpegBitReader(data, sos_pos)
    prev_dc = [0] * len(comps)
    mcu_count = 0

    if len(comps) == 1:
        _, hs, vs, tq = comps[0]
        _, td, ta = scan_comps[0]
        qt0 = qts[tq]
        dc0 = dc_huffs[td]
        ac0 = ac_huffs[ta]
        min_mcu_bits = hs * vs * (dc0.min_len + ac0.min_len)
        if remaining_bytes <= 0 or remaining_bytes * 8 + 16 < total_mcus * min_mcu_bits:
            raise ValueError("truncated JPEG scan data")
        strips_l: list[bytearray] = []
        for my in range(mcus_y):
            mcu_y0 = my * mcu_h
            strip_h = min(mcu_h, h - mcu_y0)
            strip = bytearray(w * strip_h)
            for mx in range(mcus_x):
                if restart_interval and mcu_count > 0 and (mcu_count % restart_interval) == 0:
                    br.consume_restart()
                    prev_dc[0] = 0
                for bv in range(vs):
                    for bh in range(hs):
                        blk, prev_dc[0], dc_only = _decode_block_idct(br, qt0, dc0, ac0, prev_dc[0])
                        base_x = mx * mcu_w + bh * 8
                        local_y = bv * 8
                        y_lim = min(8, strip_h - local_y)
                        x_lim = min(8, w - base_x)
                        if y_lim <= 0 or x_lim <= 0:
                            continue
                        if dc_only:
                            v = int(blk[0] + 128.5)
                            fill = bytes((0 if v < 0 else (255 if v > 255 else v),)) * x_lim
                            for dy in range(y_lim):
                                row_o = (local_y + dy) * w + base_x
                                strip[row_o : row_o + x_lim] = fill
                        else:
                            for dy in range(y_lim):
                                row_o = (local_y + dy) * w + base_x
                                b_o = dy * 8
                                for dx in range(x_lim):
                                    v = int(blk[b_o + dx] + 128.5)
                                    strip[row_o + dx] = 0 if v < 0 else (255 if v > 255 else v)
                if br.overread_bits > 0 and mcu_count < total_mcus - 1:
                    raise ValueError("truncated JPEG scan data")
                mcu_count += 1
            strips_l.append(strip)
        if br.bytes_read == 0:
            raise ValueError("truncated JPEG scan data")
        return RawImage(w, h, "L", b"".join(strips_l))

    # 3-component YCbCr -> RGB
    comp_meta = [
        (comps[c_idx][1], comps[c_idx][2], qts[comps[c_idx][3]], dc_huffs[td], ac_huffs[ta], c_idx)
        for c_idx, td, ta in scan_comps
    ]
    min_mcu_bits = sum(hs * vs * (dc_t.min_len + ac_t.min_len) for hs, vs, _, dc_t, ac_t, _ in comp_meta)
    if remaining_bytes <= 0 or remaining_bytes * 8 + 16 < total_mcus * min_mcu_bits:
        raise ValueError("truncated JPEG scan data")

    yw, yh = comps[0][1] * 8, comps[0][2] * 8
    cbw, cbh = comps[1][1] * 8, comps[1][2] * 8
    crw, crh = comps[2][1] * 8, comps[2][2] * 8
    is_444 = yw == mcu_w and yh == mcu_h and cbw == mcu_w and cbh == mcu_h and crw == mcu_w and crh == mcu_h
    if not is_444:
        y_xmap = [dx * yw // mcu_w for dx in range(mcu_w)]
        y_ymap = [(dy * yh // mcu_h) * yw for dy in range(mcu_h)]
        cb_xmap = [dx * cbw // mcu_w for dx in range(mcu_w)]
        cb_ymap = [(dy * cbh // mcu_h) * cbw for dy in range(mcu_h)]
        cr_xmap = [dx * crw // mcu_w for dx in range(mcu_w)]
        cr_ymap = [(dy * crh // mcu_h) * crw for dy in range(mcu_h)]
    else:
        y_xmap = y_ymap = cb_xmap = cb_ymap = cr_xmap = cr_ymap = []

    strips_rgb: list[bytearray] = []
    row_stride = w * 3
    for my in range(mcus_y):
        mcu_y0 = my * mcu_h
        y_lim = min(mcu_h, h - mcu_y0)
        strip = bytearray(row_stride * y_lim)
        for mx in range(mcus_x):
            if restart_interval and mcu_count > 0 and (mcu_count % restart_interval) == 0:
                br.consume_restart()
                prev_dc = [0, 0, 0]
            mcu_x0 = mx * mcu_w
            x_lim = min(mcu_w, w - mcu_x0)

            planes: list[list[float]] = [None, None, None]  # type: ignore[list-item]
            all_uniform = True
            for hs, vs, qt, dc_t, ac_t, c_idx in comp_meta:
                pw = hs * 8
                ph = vs * 8
                if hs == 1 and vs == 1:
                    blk, prev_dc[c_idx], dc_only = _decode_block_idct(br, qt, dc_t, ac_t, prev_dc[c_idx])
                    if not dc_only:
                        all_uniform = False
                    planes[c_idx] = blk
                else:
                    all_uniform = False
                    plane = [0.0] * (pw * ph)
                    for bv in range(vs):
                        for bh in range(hs):
                            blk, prev_dc[c_idx], _ = _decode_block_idct(br, qt, dc_t, ac_t, prev_dc[c_idx])
                            for dy in range(8):
                                dst_i = (bv * 8 + dy) * pw + bh * 8
                                src_i = dy * 8
                                plane[dst_i : dst_i + 8] = blk[src_i : src_i + 8]
                    planes[c_idx] = plane

            if br.overread_bits > 0 and mcu_count < total_mcus - 1:
                raise ValueError("truncated JPEG scan data")

            yp, cbp, crp = planes[0], planes[1], planes[2]
            if all_uniform:
                yv = yp[0] + 128.0
                cb = cbp[0]
                cr = crp[0]
                r = int(yv + 1.402 * cr + 0.5)
                g = int(yv - 0.344136 * cb - 0.714136 * cr + 0.5)
                b = int(yv + 1.772 * cb + 0.5)
                rgb_fill = (
                    bytes(
                        (
                            0 if r < 0 else (255 if r > 255 else r),
                            0 if g < 0 else (255 if g > 255 else g),
                            0 if b < 0 else (255 if b > 255 else b),
                        )
                    )
                    * x_lim
                )
                row_len = x_lim * 3
                for dy in range(y_lim):
                    row_off = dy * row_stride + mcu_x0 * 3
                    strip[row_off : row_off + row_len] = rgb_fill
                mcu_count += 1
                continue

            if is_444:
                # 4:4:4 direct fast path
                for dy in range(y_lim):
                    row_off = dy * row_stride + mcu_x0 * 3
                    pi = dy * mcu_w
                    for dx in range(x_lim):
                        p = pi + dx
                        yv = yp[p] + 128.0
                        cb = cbp[p]
                        cr = crp[p]
                        r = int(yv + 1.402 * cr + 0.5)
                        g = int(yv - 0.344136 * cb - 0.714136 * cr + 0.5)
                        b = int(yv + 1.772 * cb + 0.5)
                        o = row_off + dx * 3
                        strip[o] = 0 if r < 0 else (255 if r > 255 else r)
                        strip[o + 1] = 0 if g < 0 else (255 if g > 255 else g)
                        strip[o + 2] = 0 if b < 0 else (255 if b > 255 else b)
            else:
                # General subsampling (4:2:0, 4:2:2, 4:4:0, and arbitrary non-divisible factors)
                for dy in range(y_lim):
                    row_off = dy * row_stride + mcu_x0 * 3
                    y_row = y_ymap[dy]
                    cb_row = cb_ymap[dy]
                    cr_row = cr_ymap[dy]
                    for dx in range(x_lim):
                        yv = yp[y_row + y_xmap[dx]] + 128.0
                        cb = cbp[cb_row + cb_xmap[dx]]
                        cr = crp[cr_row + cr_xmap[dx]]
                        r = int(yv + 1.402 * cr + 0.5)
                        g = int(yv - 0.344136 * cb - 0.714136 * cr + 0.5)
                        b = int(yv + 1.772 * cb + 0.5)
                        o = row_off + dx * 3
                        strip[o] = 0 if r < 0 else (255 if r > 255 else r)
                        strip[o + 1] = 0 if g < 0 else (255 if g > 255 else g)
                        strip[o + 2] = 0 if b < 0 else (255 if b > 255 else b)
            mcu_count += 1
        strips_rgb.append(strip)

    if br.bytes_read == 0:
        raise ValueError("truncated JPEG scan data")
    return RawImage(w, h, "RGB", b"".join(strips_rgb))


# ===========================================================================
# Windows Microsoft-Signed WIC (windowscodecs.dll / ole32.dll) COM Backend
# ===========================================================================


def _com_vtable_fn(obj_ptr: int, slot: int, restype, *argtypes):
    """Bind a COM interface vtable method at `slot` for an active COM pointer."""
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(ctypes.c_void_p(vtable_ptr), ctypes.POINTER(ctypes.c_void_p))[slot]
    proto = ctypes.WINFUNCTYPE(restype, ctypes.c_void_p, *argtypes)  # type: ignore[attr-defined]
    return proto(fn_addr)


def _com_release(ptr: int | None) -> None:
    if ptr:
        try:
            fn = _com_vtable_fn(ptr, VTABLE_WIC_UNKNOWN_RELEASE, ctypes.c_uint32)
            fn(ctypes.c_void_p(ptr))
        except Exception:
            pass


def _win_ole_kernel():
    ole32 = ctypes.windll.ole32
    kernel32 = ctypes.windll.kernel32
    ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    ole32.CoInitializeEx.restype = ctypes.c_long
    ole32.CoUninitialize.argtypes = []
    ole32.CoUninitialize.restype = None
    ole32.CoCreateInstance.argtypes = [
        ctypes.POINTER(GUID),
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    ole32.CoCreateInstance.restype = ctypes.c_long
    ole32.CreateStreamOnHGlobal.argtypes = [ctypes.c_void_p, ctypes.c_int, ctypes.POINTER(ctypes.c_void_p)]
    ole32.CreateStreamOnHGlobal.restype = ctypes.c_long
    ole32.GetHGlobalFromStream.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
    ole32.GetHGlobalFromStream.restype = ctypes.c_long
    kernel32.GlobalSize.argtypes = [ctypes.c_void_p]
    kernel32.GlobalSize.restype = ctypes.c_size_t
    kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
    kernel32.GlobalUnlock.restype = ctypes.c_int
    return ole32, kernel32


def _wic_create_factory(ole32) -> tuple[int | None, bool]:
    """Initialize COM on this thread (if needed) and create an IWICImagingFactory.

    Returns `(factory_ptr, should_uninit)` where `should_uninit` is True iff
    `CoInitializeEx` returned S_OK (0) or S_FALSE (1) and the caller must balance
    it with `CoUninitialize()` AFTER releasing all COM pointers.
    """
    hr_init = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
    should_uninit = hr_init in (S_OK, S_FALSE)
    if hr_init < 0 and (hr_init & 0xFFFFFFFF) != (RPC_E_CHANGED_MODE & 0xFFFFFFFF):
        return (None, False)
    factory = ctypes.c_void_p()
    try:
        hr = ole32.CoCreateInstance(
            ctypes.byref(CLSID_WICImagingFactory),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IWICImagingFactory),
            ctypes.byref(factory),
        )
    except Exception:
        if should_uninit:
            ole32.CoUninitialize()
        raise
    if hr < 0 or not factory.value:
        if should_uninit:
            ole32.CoUninitialize()
        return (None, False)
    return (int(factory.value), should_uninit)


def _wic_encode_impl(img: RawImage, container_guid: GUID, *, quality: int | None = None) -> bytes | None:
    if not IS_WIN:
        return None
    ole32, kernel32 = _win_ole_kernel()
    factory = stream = encoder = frame = propbag = 0
    should_uninit = False
    try:
        fac, should_uninit = _wic_create_factory(ole32)
        if not fac:
            return None
        factory = fac
        stream_p = ctypes.c_void_p()
        if ole32.CreateStreamOnHGlobal(None, 1, ctypes.byref(stream_p)) < 0 or not stream_p.value:
            return None
        stream = int(stream_p.value)

        enc_p = ctypes.c_void_p()
        create_enc = _com_vtable_fn(
            factory,
            VTABLE_WIC_FACTORY_CREATE_ENCODER,
            ctypes.c_long,
            ctypes.POINTER(GUID),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if create_enc(factory, ctypes.byref(container_guid), None, ctypes.byref(enc_p)) < 0 or not enc_p.value:
            return None
        encoder = int(enc_p.value)

        enc_init = _com_vtable_fn(
            encoder, VTABLE_WIC_ENCODER_INITIALIZE, ctypes.c_long, ctypes.c_void_p, ctypes.c_uint32
        )
        if enc_init(encoder, stream, WICBitmapEncoderNoCache) < 0:
            return None

        frame_p = ctypes.c_void_p()
        bag_p = ctypes.c_void_p()
        create_frame = _com_vtable_fn(
            encoder,
            VTABLE_WIC_ENCODER_CREATE_NEW_FRAME,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_void_p),
            ctypes.POINTER(ctypes.c_void_p),
        )
        if create_frame(encoder, ctypes.byref(frame_p), ctypes.byref(bag_p)) < 0 or not frame_p.value:
            return None
        frame = int(frame_p.value)
        propbag = int(bag_p.value) if bag_p.value else 0

        if quality is not None and propbag:
            pb2 = PROPBAG2()
            pb2.pstrName = "ImageQuality"
            var = VARIANT()
            var.vt = VT_R4
            var.val.fltVal = max(0.01, min(1.0, float(quality) / 100.0))
            write_prop = _com_vtable_fn(
                propbag,
                VTABLE_WIC_PROPBAG2_WRITE,
                ctypes.c_long,
                ctypes.c_uint32,
                ctypes.POINTER(PROPBAG2),
                ctypes.POINTER(VARIANT),
            )
            write_prop(propbag, 1, ctypes.byref(pb2), ctypes.byref(var))

        frame_init = _com_vtable_fn(frame, VTABLE_WIC_FRAME_ENCODE_INITIALIZE, ctypes.c_long, ctypes.c_void_p)
        if frame_init(frame, propbag or None) < 0:
            return None

        set_size = _com_vtable_fn(
            frame, VTABLE_WIC_FRAME_ENCODE_SET_SIZE, ctypes.c_long, ctypes.c_uint32, ctypes.c_uint32
        )
        if set_size(frame, img.width, img.height) < 0:
            return None

        # WIC JPEG/PNG native formats: 24bppBGR for RGB, 32bppBGRA for RGBA, 8bppGray for L
        if img.mode == "RGBA" and container_guid.to_bytes() == GUID_ContainerFormatPng.to_bytes():
            px_guid = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90F}")  # 32bppBGRA
            n = img.width * img.height
            pix = bytearray(n * 4)
            pix[0::4] = img._buf[2::4]
            pix[1::4] = img._buf[1::4]
            pix[2::4] = img._buf[0::4]
            pix[3::4] = img._buf[3::4]
            stride = img.width * 4
        elif img.mode == "L":
            px_guid = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC908}")  # 8bppGray
            pix = bytearray(img._buf)
            stride = img.width
        else:
            rgb_img = img if img.mode == "RGB" else img.convert("RGB")
            px_guid = GUID.from_string("{6FDDC324-4E03-4BFE-B185-3D77768DC90C}")  # 24bppBGR
            n = rgb_img.width * rgb_img.height
            pix = bytearray(n * 3)
            pix[0::3] = rgb_img._buf[2::3]
            pix[1::3] = rgb_img._buf[1::3]
            pix[2::3] = rgb_img._buf[0::3]
            stride = rgb_img.width * 3

        req_bytes = px_guid.to_bytes()
        set_fmt = _com_vtable_fn(frame, VTABLE_WIC_FRAME_ENCODE_SET_PIXEL_FORMAT, ctypes.c_long, ctypes.POINTER(GUID))
        if set_fmt(frame, ctypes.byref(px_guid)) < 0 or px_guid.to_bytes() != req_bytes:
            return None

        raw_buf = (ctypes.c_ubyte * len(pix)).from_buffer(pix)
        write_px = _com_vtable_fn(
            frame,
            VTABLE_WIC_FRAME_ENCODE_WRITE_PIXELS,
            ctypes.c_long,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        )
        if write_px(frame, img.height, stride, len(pix), ctypes.addressof(raw_buf)) < 0:
            return None

        frame_commit = _com_vtable_fn(frame, VTABLE_WIC_FRAME_ENCODE_COMMIT, ctypes.c_long)
        if frame_commit(frame) < 0:
            return None
        enc_commit = _com_vtable_fn(encoder, VTABLE_WIC_ENCODER_COMMIT, ctypes.c_long)
        if enc_commit(encoder) < 0:
            return None

        # Query exact logical written byte count (never return padded GlobalSize heap bytes)
        end_pos = ctypes.c_uint64(0)
        st_seek = _com_vtable_fn(
            stream,
            VTABLE_WIC_STREAM_SEEK,
            ctypes.c_long,
            ctypes.c_int64,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint64),
        )
        if st_seek(stream, 0, STREAM_SEEK_END, ctypes.byref(end_pos)) < 0:
            return None

        hglob = ctypes.c_void_p()
        if ole32.GetHGlobalFromStream(stream, ctypes.byref(hglob)) < 0 or not hglob.value:
            return None
        logical_sz = min(int(end_pos.value), int(kernel32.GlobalSize(hglob)))
        if logical_sz <= 0:
            return None
        ptr = kernel32.GlobalLock(hglob)
        if not ptr:
            return None
        try:
            return ctypes.string_at(ptr, logical_sz)
        finally:
            kernel32.GlobalUnlock(hglob)
    except Exception:
        return None
    finally:
        _com_release(propbag)
        _com_release(frame)
        _com_release(encoder)
        _com_release(stream)
        _com_release(factory)
        if should_uninit:
            ole32.CoUninitialize()


def _wic_decode_impl(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage | None:
    if not IS_WIN:
        return None
    ole32, _ = _win_ole_kernel()
    factory = stream = decoder = frame = converter = 0
    should_uninit = False
    try:
        fac, should_uninit = _wic_create_factory(ole32)
        if not fac:
            return None
        factory = fac
        stream_p = ctypes.c_void_p()
        if ole32.CreateStreamOnHGlobal(None, 1, ctypes.byref(stream_p)) < 0 or not stream_p.value:
            return None
        stream = int(stream_p.value)

        written = ctypes.c_uint32(0)
        st_write = _com_vtable_fn(
            stream,
            VTABLE_WIC_STREAM_WRITE,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint32),
        )
        src_buf = (ctypes.c_ubyte * len(data)).from_buffer_copy(data)
        if st_write(stream, ctypes.addressof(src_buf), len(data), ctypes.byref(written)) < 0:
            return None

        new_pos = ctypes.c_uint64(0)
        st_seek = _com_vtable_fn(
            stream,
            VTABLE_WIC_STREAM_SEEK,
            ctypes.c_long,
            ctypes.c_int64,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_uint64),
        )
        if st_seek(stream, 0, STREAM_SEEK_SET, ctypes.byref(new_pos)) < 0:
            return None

        dec_p = ctypes.c_void_p()
        create_dec = _com_vtable_fn(
            factory,
            VTABLE_WIC_FACTORY_CREATE_DECODER_FROM_STREAM,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if create_dec(factory, stream, None, WICDecodeMetadataCacheOnLoad, ctypes.byref(dec_p)) < 0 or not dec_p.value:
            return None
        decoder = int(dec_p.value)

        frame_p = ctypes.c_void_p()
        get_frame = _com_vtable_fn(
            decoder, VTABLE_WIC_DECODER_GET_FRAME, ctypes.c_long, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)
        )
        if get_frame(decoder, 0, ctypes.byref(frame_p)) < 0 or not frame_p.value:
            return None
        frame = int(frame_p.value)

        w_val = ctypes.c_uint32(0)
        h_val = ctypes.c_uint32(0)
        get_size = _com_vtable_fn(
            frame,
            VTABLE_WIC_SOURCE_GET_SIZE,
            ctypes.c_long,
            ctypes.POINTER(ctypes.c_uint32),
            ctypes.POINTER(ctypes.c_uint32),
        )
        if get_size(frame, ctypes.byref(w_val), ctypes.byref(h_val)) < 0:
            return None
        w, h = int(w_val.value), int(h_val.value)
        if w <= 0 or h <= 0 or w * h > max_pixels:
            raise ValueError(f"frame too large: {w}x{h}")

        src_fmt = GUID()
        get_fmt = _com_vtable_fn(
            frame,
            VTABLE_WIC_SOURCE_GET_PIXEL_FORMAT,
            ctypes.c_long,
            ctypes.POINTER(GUID),
        )
        if get_fmt(frame, ctypes.byref(src_fmt)) < 0:
            return None

        is_png = len(data) >= 8 and data[:8] == _PNG_SIG
        has_trns = _png_has_trns(data) if is_png else False
        target_guid, mode, ch = _choose_wic_decode_target(src_fmt, is_png=is_png, has_trns=has_trns)

        conv_p = ctypes.c_void_p()
        create_conv = _com_vtable_fn(
            factory, VTABLE_WIC_FACTORY_CREATE_FORMAT_CONVERTER, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
        )
        if create_conv(factory, ctypes.byref(conv_p)) < 0 or not conv_p.value:
            return None
        converter = int(conv_p.value)

        conv_init = _com_vtable_fn(
            converter,
            VTABLE_WIC_CONVERTER_INITIALIZE,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.POINTER(GUID),
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.c_double,
            ctypes.c_uint32,
        )
        if (
            conv_init(
                converter,
                frame,
                ctypes.byref(target_guid),
                WICBitmapDitherTypeNone,
                None,
                0.0,
                WICBitmapPaletteTypeCustom,
            )
            < 0
        ):
            return None

        stride = w * ch
        out_arr = (ctypes.c_ubyte * (stride * h))()
        copy_px = _com_vtable_fn(
            converter,
            VTABLE_WIC_SOURCE_COPY_PIXELS,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        )
        if copy_px(converter, None, stride, stride * h, ctypes.addressof(out_arr)) < 0:
            return None
        raw_bytes = bytes(out_arr)
        if mode == "RGBA":
            return RawImage.from_bgra(w, h, raw_bytes, strip_alpha=False)
        if mode == "L":
            return RawImage(w, h, "L", raw_bytes)
        return RawImage.from_rgb(w, h, raw_bytes)
    except ValueError:
        raise
    except Exception:
        return None
    finally:
        _com_release(converter)
        _com_release(frame)
        _com_release(decoder)
        _com_release(stream)
        _com_release(factory)
        if should_uninit:
            ole32.CoUninitialize()


def _wic_resize_impl(img: RawImage, size: tuple[int, int]) -> RawImage | None:
    if not IS_WIN:
        return None
    dst_w, dst_h = int(size[0]), int(size[1])
    ole32, _ = _win_ole_kernel()
    factory = bmp = scaler = 0
    should_uninit = False
    try:
        fac, should_uninit = _wic_create_factory(ole32)
        if not fac:
            return None
        factory = fac
        ch = _MODE_CHANNELS[img.mode]
        fmt_guid = {
            "L": GUID_WICPixelFormat8bppGray,
            "RGB": GUID_WICPixelFormat24bppRGB,
            "RGBA": GUID_WICPixelFormat32bppRGBA,
        }[img.mode]
        src_stride = img.width * ch
        src_arr = (ctypes.c_ubyte * len(img._buf)).from_buffer_copy(img._buf)

        bmp_p = ctypes.c_void_p()
        create_bmp = _com_vtable_fn(
            factory,
            VTABLE_WIC_FACTORY_CREATE_BITMAP_FROM_MEMORY,
            ctypes.c_long,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.POINTER(GUID),
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if (
            create_bmp(
                factory,
                img.width,
                img.height,
                ctypes.byref(fmt_guid),
                src_stride,
                len(img._buf),
                ctypes.addressof(src_arr),
                ctypes.byref(bmp_p),
            )
            < 0
            or not bmp_p.value
        ):
            return None
        bmp = int(bmp_p.value)

        scaler_p = ctypes.c_void_p()
        create_scaler = _com_vtable_fn(
            factory, VTABLE_WIC_FACTORY_CREATE_BITMAP_SCALER, ctypes.c_long, ctypes.POINTER(ctypes.c_void_p)
        )
        if create_scaler(factory, ctypes.byref(scaler_p)) < 0 or not scaler_p.value:
            return None
        scaler = int(scaler_p.value)

        scaler_init = _com_vtable_fn(
            scaler,
            VTABLE_WIC_SCALER_INITIALIZE,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_uint32,
        )
        if scaler_init(scaler, bmp, dst_w, dst_h, WICBitmapInterpolationModeLinear) < 0:
            return None

        dst_stride = dst_w * ch
        dst_arr = (ctypes.c_ubyte * (dst_stride * dst_h))()
        copy_px = _com_vtable_fn(
            scaler,
            VTABLE_WIC_SOURCE_COPY_PIXELS,
            ctypes.c_long,
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.c_uint32,
            ctypes.c_void_p,
        )
        if copy_px(scaler, None, dst_stride, dst_stride * dst_h, ctypes.addressof(dst_arr)) < 0:
            return None
        return RawImage(dst_w, dst_h, img.mode, bytes(dst_arr))
    except Exception:
        return None
    finally:
        _com_release(scaler)
        _com_release(bmp)
        _com_release(factory)
        if should_uninit:
            ole32.CoUninitialize()


# ===========================================================================
# Public Codec Entry Points (WIC on Windows with pure-Python fallback)
# ===========================================================================


def wic_encode_jpeg(img: RawImage, quality: int = 75) -> bytes:
    """Encode `img` to JPEG via Windows WIC on win32, falling back to pure-Python."""
    if IS_WIN:
        res = _wic_encode_impl(img, GUID_ContainerFormatJpeg, quality=quality)
        if res is not None:
            return res
    return _py_encode_jpeg(img, quality=quality)


def wic_encode_png(img: RawImage) -> bytes:
    """Encode `img` to PNG via Windows WIC on win32, falling back to pure-Python."""
    if IS_WIN:
        res = _wic_encode_impl(img, GUID_ContainerFormatPng)
        if res is not None:
            return res
    return _py_encode_png(img)


def wic_decode_image(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
    """Decode JPEG or PNG via Windows WIC on win32, falling back to pure-Python."""
    probe_image(data, max_pixels=max_pixels)
    if IS_WIN:
        res = _wic_decode_impl(data, max_pixels=max_pixels)
        if res is not None:
            return res
    if data[0] == 0xFF and data[1] == 0xD8:
        return _py_decode_jpeg(data, max_pixels=max_pixels)
    return _py_decode_png(data, max_pixels=max_pixels)


def wic_resize(img: RawImage, size: tuple[int, int]) -> RawImage:
    """Resize `img` via Windows WIC on win32, falling back to pure-Python bilinear."""
    dst_w, dst_h = int(size[0]), int(size[1])
    if dst_w <= 0 or dst_h <= 0:
        raise ValueError(f"invalid resize target: {dst_w}x{dst_h}")
    if (dst_w, dst_h) == (img.width, img.height):
        return img.copy()
    if IS_WIN:
        res = _wic_resize_impl(img, (dst_w, dst_h))
        if res is not None:
            return res
    return _py_resize(img, dst_w, dst_h)


def encode_png(img: RawImage) -> bytes:
    return wic_encode_png(img)


def decode_png(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
    probe_png(data, max_pixels=max_pixels)
    return _py_decode_png(data, max_pixels=max_pixels)


def encode_jpeg(img: RawImage, quality: int = 75, *, subsampling: str = "4:4:4") -> bytes:
    if subsampling == "4:4:4" and IS_WIN:
        res = _wic_encode_impl(img, GUID_ContainerFormatJpeg, quality=quality)
        if res is not None:
            return res
    return _py_encode_jpeg(img, quality=quality, subsampling=subsampling)


def _check_jpeg_scan_not_truncated(data: bytes, width: int, height: int) -> None:
    """Reject blatantly truncated large JPEGs before WIC allocates a giant buffer."""
    blocks = ((width + 7) // 8) * ((height + 7) // 8)
    if blocks < 1024:
        return
    sos_idx = data.find(b"\xff\xda")
    if sos_idx < 0 or sos_idx + 4 > len(data):
        raise ValueError("truncated JPEG scan data")
    sos_len = (data[sos_idx + 2] << 8) | data[sos_idx + 3]
    scan_start = sos_idx + 2 + sos_len
    if scan_start >= len(data):
        raise ValueError("truncated JPEG scan data")
    # Locate first unstuffed EOI (FF D9) after scan_start to bound effective scan payload.
    eoi_idx = data.find(b"\xff\xd9", scan_start)
    scan_end = eoi_idx if eoi_idx >= scan_start else len(data)
    scan_len = scan_end - scan_start
    # Each 8x8 block consumes at least 2 bits (DC + EOB), so minimum bytes >= blocks // 4.
    min_bytes = max(16, blocks // 8)
    if scan_len < min_bytes:
        raise ValueError(f"truncated JPEG scan data: {scan_len}B for {width}x{height}")


def decode_jpeg(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
    w, h = probe_jpeg(data, max_pixels=max_pixels)
    _check_jpeg_scan_not_truncated(data, w, h)
    if IS_WIN:
        res = _wic_decode_impl(data, max_pixels=max_pixels)
        if res is not None:
            return res
    return _py_decode_jpeg(data, max_pixels=max_pixels)


def decode_image(data: bytes, *, max_pixels: int = DEFAULT_MAX_PIXELS) -> RawImage:
    return wic_decode_image(data, max_pixels=max_pixels)


# ===========================================================================
# Pure-Python Diff & Adaptive Tile-Masked pixel_settle
# ===========================================================================


def diff_mean(a: RawImage, b: RawImage) -> float:
    """Mean absolute per-channel difference (0.0..255.0) between two images."""
    if a.mode != b.mode:
        b = b.convert(a.mode)
    if a.size != b.size:
        b = b.resize(a.size)
    if a._buf == b._buf:
        return 0.0
    total = sum(abs(x - y) for x, y in zip(a._buf, b._buf))
    return total / len(a._buf)


def diff_bbox(a: RawImage, b: RawImage, *, threshold: int = 0) -> tuple[int, int, int, int] | None:
    """Exclusive bounding box (x0, y0, x1, y1) of pixels differing by > `threshold`, or None."""
    if a.size != b.size:
        return (0, 0, b.width, b.height)
    if a.mode != b.mode:
        b = b.convert(a.mode)
    if a._buf == b._buf:
        return None

    w, h = a.width, a.height
    ch = _MODE_CHANNELS[a.mode]
    stride = w * ch
    ba = memoryview(a._buf)
    bb = memoryview(b._buf)

    min_x = w
    max_x = -1
    min_y = h
    max_y = -1

    for y in range(h):
        off = y * stride
        ra = ba[off : off + stride]
        rb = bb[off : off + stride]
        if ra == rb:
            continue
        row_hit = False
        if ch == 1:
            for x in range(w):
                if abs(ra[x] - rb[x]) > threshold:
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    row_hit = True
        else:
            for x in range(w):
                i = x * ch
                changed = False
                for c in range(ch):
                    if abs(ra[i + c] - rb[i + c]) > threshold:
                        changed = True
                        break
                if changed:
                    if x < min_x:
                        min_x = x
                    if x > max_x:
                        max_x = x
                    row_hit = True
        if row_hit:
            if y < min_y:
                min_y = y
            if y > max_y:
                max_y = y

    if max_x < min_x or max_y < min_y:
        return None
    return (min_x, min_y, max_x + 1, max_y + 1)


def _tile_mads(a: RawImage, b: RawImage, cols: int, rows: int) -> list[float]:
    """Compute per-tile mean absolute luma difference for a `cols x rows` grid."""
    ga = a if a.mode == "L" else a.convert("L")
    gb = b if b.mode == "L" else b.convert("L")
    w, h = ga.width, ga.height
    ba = ga._buf
    bb = gb._buf
    # Subsample stride for very large frames so settle checks stay sub-millisecond
    step_x = max(1, (w // max(1, cols)) // 16)
    step_y = max(1, (h // max(1, rows)) // 16)
    mads: list[float] = []
    for tr in range(rows):
        y0 = (tr * h) // rows
        y1 = max(y0 + 1, ((tr + 1) * h) // rows) if tr < rows - 1 else h
        y1 = min(h, y1)
        for tc in range(cols):
            x0 = (tc * w) // cols
            x1 = max(x0 + 1, ((tc + 1) * w) // cols) if tc < cols - 1 else w
            x1 = min(w, x1)
            total = 0
            count = 0
            for y in range(y0, y1, step_y):
                row_off = y * w
                for x in range(x0, x1, step_x):
                    idx = row_off + x
                    total += abs(ba[idx] - bb[idx])
                    count += 1
            mads.append(total / count if count else 0.0)
    return mads


def pixel_settle(
    grab_fn: Callable[[], RawImage | bytes],
    *,
    timeout_s: float = 1.2,
    poll_s: float = 0.05,
    stable_frames: int = 2,
    tile_cols: int = 16,
    tile_rows: int = 9,
    tile_threshold: float = 4.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> tuple[bool, float]:
    """Wait until screen stops changing, masking persistently active tiles (video/cursor).

    Divides frames into `tile_cols x tile_rows` tiles. Any tile that changes on 3
    consecutive ticks is masked as background motion so UI settle completes quickly
    (~140-220 ms) without waiting out the full timeout. Returns `(settled, elapsed_s)`.
    """
    t0 = clock()
    raw_prev = grab_fn()
    prev = decode_image(raw_prev) if isinstance(raw_prev, (bytes, bytearray, memoryview)) else raw_prev
    prev = prev if prev.mode == "L" else prev.convert("L")

    n_tiles = max(1, int(tile_cols)) * max(1, int(tile_rows))
    streak = [0] * n_tiles
    masked = [False] * n_tiles
    stable = 0

    while True:
        elapsed = clock() - t0
        if elapsed >= timeout_s:
            return (False, elapsed)
        rem = timeout_s - elapsed
        sleep(min(poll_s, rem))

        raw_cur = grab_fn()
        cur = decode_image(raw_cur) if isinstance(raw_cur, (bytes, bytearray, memoryview)) else raw_cur
        cur = cur if cur.mode == "L" else cur.convert("L")

        if cur.size != prev.size:
            streak = [0] * n_tiles
            masked = [False] * n_tiles
            stable = 0
            prev = cur
            continue

        mads = _tile_mads(prev, cur, tile_cols, tile_rows)
        unmasked_changed = False
        for i, mad in enumerate(mads):
            if mad > tile_threshold:
                streak[i] += 1
                if streak[i] >= 3:
                    masked[i] = True
                if not masked[i]:
                    unmasked_changed = True
            else:
                streak[i] = 0

        if not unmasked_changed and not all(masked):
            stable += 1
            if stable >= stable_frames:
                return (True, clock() - t0)
        else:
            stable = 0

        prev = cur
