"""Pure-ctypes multi-monitor dual-GPU Windows capture, DWM shadow cropping,
software cursor compositing, DisplayFrameFence, and UIPI integrity pre-check.

Zero third-party native binaries: uses only Python stdlib ``ctypes`` plus
``simmy.win_wic.RawImage`` (and optional thread-local ``mss`` final fallback).

Imports cleanly on non-Windows platforms so all Win32/x64 ABI, failover,
DWM crop, cursor compositing, frame-fence, and mock-Win32 unit tests run with
zero skips on Linux CI.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import logging
import os
import struct
import sys
import threading
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import Any

log = logging.getLogger("simmy.win_capture")

IS_WIN = sys.platform == "win32"

# ===========================================================================
# 1. Cross-Platform Win32 / DWM / DXGI / UIPI Constants & ABI Structs
# ===========================================================================

# DWM & Window Capture constants
DWMWA_EXTENDED_FRAME_BOUNDS = 9
DWMWA_CLOAKED = 14
PW_CLIENTONLY = 1
PW_RENDERFULLCONTENT = 2

# GDI constants
SRCCOPY = 0x00CC0020
CAPTUREBLT = 0x40000000
DIB_RGB_COLORS = 0
BI_RGB = 0

# Cursor, Window & Monitor constants
CURSOR_SHOWING = 0x00000001
GA_ROOT = 2
MONITORINFOF_PRIMARY = 0x00000001
MONITOR_DEFAULTTONULL = 0
MONITOR_DEFAULTTOPRIMARY = 1
MONITOR_DEFAULTTONEAREST = 2
MDT_EFFECTIVE_DPI = 0

# Process / Token / UIPI constants
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
TOKEN_QUERY = 0x0008
TokenElevation = 20
TokenIntegrityLevel = 25
TokenUIAccess = 26
ERROR_ACCESS_DENIED = 5
ERROR_INSUFFICIENT_BUFFER = 122

# Windows Mandatory Integrity Level RIDs
SECURITY_MANDATORY_UNTRUSTED_RID = 0x0000
SECURITY_MANDATORY_LOW_RID = 0x1000
SECURITY_MANDATORY_MEDIUM_RID = 0x2000
SECURITY_MANDATORY_MEDIUM_PLUS_RID = 0x2100
SECURITY_MANDATORY_HIGH_RID = 0x3000
SECURITY_MANDATORY_SYSTEM_RID = 0x4000
SECURITY_MANDATORY_PROTECTED_PROCESS_RID = 0x5000

# COM / DXGI / D3D11 HRESULTs & constants
S_OK = 0
E_ACCESSDENIED = -2147024891  # 0x80070005
DXGI_ERROR_NOT_FOUND = -2005270526  # 0x887A0002
DXGI_ERROR_UNSUPPORTED = -2005270524  # 0x887A0004
DXGI_ERROR_ACCESS_LOST = -2005270490  # 0x887A0026
DXGI_ERROR_WAIT_TIMEOUT = -2005270489  # 0x887A0027
DXGI_ERROR_SESSION_DISCONNECTED = -2005270488  # 0x887A0028

D3D_DRIVER_TYPE_UNKNOWN = 0
D3D11_SDK_VERSION = 7
D3D11_USAGE_STAGING = 3
D3D11_CPU_ACCESS_READ = 0x20000
D3D11_MAP_READ = 1
DXGI_FORMAT_B8G8R8A8_UNORM = 87

UIPI_BLOCKED_MESSAGE = (
    "Target window runs with elevated privileges (Administrator / UIPI); "
    "Simmy cannot inject input into it unless elevated or you complete that step manually."
)

# Cross-platform fixed-width Win32 scalar aliases (LLP64-safe on LP64 Linux).
BYTE = ctypes.c_ubyte
WORD = ctypes.c_uint16
DWORD = ctypes.c_uint32
LONG = ctypes.c_int32
BOOL = ctypes.c_int32
HRESULT = ctypes.c_int32
HANDLE = ctypes.c_void_p
HWND = ctypes.c_void_p
HDC = ctypes.c_void_p
HBITMAP = ctypes.c_void_p
HGDIOBJ = ctypes.c_void_p
HMONITOR = ctypes.c_void_p
HCURSOR = ctypes.c_void_p

_CALLBACK_FACTORY = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


# ------------------------------------------------------------ Win32 ABI structs
# Natural MSVC alignment on every structure — NEVER set `_pack_ = 1`.


class GUID(ctypes.Structure):
    """16-byte Win32 COM GUID structure."""

    _fields_ = [
        ("Data1", DWORD),
        ("Data2", WORD),
        ("Data3", WORD),
        ("Data4", BYTE * 8),
    ]

    @classmethod
    def from_string(cls, text: str) -> GUID:
        s = text.strip().strip("{}").replace("-", "")
        if len(s) != 32:
            raise ValueError(f"invalid GUID string: {text!r}")
        d1 = int(s[0:8], 16)
        d2 = int(s[8:12], 16)
        d3 = int(s[12:16], 16)
        d4 = (BYTE * 8)(*(int(s[16 + i * 2 : 18 + i * 2], 16) for i in range(8)))
        return cls(d1, d2, d3, d4)

    def to_bytes(self) -> bytes:
        return bytes(self)


class RECT(ctypes.Structure):
    """Win32 RECT structure (16 bytes)."""

    _fields_ = [
        ("left", LONG),
        ("top", LONG),
        ("right", LONG),
        ("bottom", LONG),
    ]


class POINT(ctypes.Structure):
    """Win32 POINT structure (8 bytes)."""

    _fields_ = [
        ("x", LONG),
        ("y", LONG),
    ]


class MONITORINFOEXW(ctypes.Structure):
    """Win32 MONITORINFOEXW structure (104 bytes on both Linux and Windows).

    Uses explicit ``c_uint16 * 32`` for ``szDevice`` instead of ``c_wchar * 32``
    because ``sizeof(c_wchar)`` is 4 bytes on Linux vs 2 bytes on Windows.
    """

    _fields_ = [
        ("cbSize", DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", DWORD),
        ("szDevice", ctypes.c_uint16 * 32),
    ]

    def device_name(self) -> str:
        raw = struct.pack("<32H", *self.szDevice)
        return raw.decode("utf-16-le", errors="ignore").split("\x00", 1)[0]

    def set_device_name(self, name: str) -> None:
        encoded = name.encode("utf-16-le")[:62]
        units = struct.unpack(f"<{len(encoded) // 2}H", encoded)
        for i in range(32):
            self.szDevice[i] = units[i] if i < len(units) else 0


class BITMAPINFOHEADER(ctypes.Structure):
    """Win32 BITMAPINFOHEADER structure (40 bytes)."""

    _fields_ = [
        ("biSize", DWORD),
        ("biWidth", LONG),
        ("biHeight", LONG),
        ("biPlanes", WORD),
        ("biBitCount", WORD),
        ("biCompression", DWORD),
        ("biSizeImage", DWORD),
        ("biXPelsPerMeter", LONG),
        ("biYPelsPerMeter", LONG),
        ("biClrUsed", DWORD),
        ("biClrImportant", DWORD),
    ]


class RGBQUAD(ctypes.Structure):
    """Win32 RGBQUAD structure (4 bytes)."""

    _fields_ = [
        ("rgbBlue", BYTE),
        ("rgbGreen", BYTE),
        ("rgbRed", BYTE),
        ("rgbReserved", BYTE),
    ]


class BITMAPINFO(ctypes.Structure):
    """Win32 BITMAPINFO structure (44 bytes)."""

    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", RGBQUAD * 1),
    ]


class CURSORINFO(ctypes.Structure):
    """Win32 CURSORINFO structure (24 bytes on x64, 16 bytes on x86)."""

    _fields_ = [
        ("cbSize", DWORD),
        ("flags", DWORD),
        ("hCursor", ctypes.c_void_p),
        ("ptScreenPos", POINT),
    ]


class ICONINFO(ctypes.Structure):
    """Win32 ICONINFO structure (32 bytes on x64 with natural alignment)."""

    _fields_ = [
        ("fIcon", BOOL),
        ("xHotspot", DWORD),
        ("yHotspot", DWORD),
        ("hbmMask", ctypes.c_void_p),
        ("hbmColor", ctypes.c_void_p),
    ]


class SID_AND_ATTRIBUTES(ctypes.Structure):
    """Win32 SID_AND_ATTRIBUTES structure (16 bytes on x64)."""

    _fields_ = [
        ("Sid", ctypes.c_void_p),
        ("Attributes", DWORD),
    ]


class TOKEN_MANDATORY_LABEL(ctypes.Structure):
    """Win32 TOKEN_MANDATORY_LABEL structure (16 bytes on x64)."""

    _fields_ = [
        ("Label", SID_AND_ATTRIBUTES),
    ]


class TOKEN_ELEVATION(ctypes.Structure):
    """Win32 TOKEN_ELEVATION structure (4 bytes)."""

    _fields_ = [
        ("TokenIsElevated", DWORD),
    ]


# ---------------------------------------------- DXGI / D3D11 COM ABI definitions


class DXGI_OUTPUT_DESC(ctypes.Structure):
    """Win32 DXGI_OUTPUT_DESC structure (96 bytes on x64)."""

    _fields_ = [
        ("DeviceName", ctypes.c_uint16 * 32),
        ("DesktopCoordinates", RECT),
        ("AttachedToDesktop", BOOL),
        ("Rotation", ctypes.c_int32),
        ("Monitor", HMONITOR),
    ]

    def device_name(self) -> str:
        raw = struct.pack("<32H", *self.DeviceName)
        return raw.decode("utf-16-le", errors="ignore").split("\x00", 1)[0]


class DXGI_OUTDUPL_POINTER_POSITION(ctypes.Structure):
    """Win32 DXGI_OUTDUPL_POINTER_POSITION structure (12 bytes)."""

    _fields_ = [
        ("Position", POINT),
        ("Visible", BOOL),
    ]


class DXGI_OUTDUPL_FRAME_INFO(ctypes.Structure):
    """Win32 DXGI_OUTDUPL_FRAME_INFO structure (48 bytes)."""

    _fields_ = [
        ("LastPresentTime", ctypes.c_int64),
        ("LastMouseUpdateTime", ctypes.c_int64),
        ("AccumulatedFrames", DWORD),
        ("RectsCoalesced", BOOL),
        ("ProtectedContentMaskedOut", BOOL),
        ("PointerPosition", DXGI_OUTDUPL_POINTER_POSITION),
        ("TotalMetadataBufferSize", DWORD),
        ("PointerShapeBufferSize", DWORD),
    ]


class DXGI_SAMPLE_DESC(ctypes.Structure):
    """Win32 DXGI_SAMPLE_DESC structure (8 bytes)."""

    _fields_ = [
        ("Count", DWORD),
        ("Quality", DWORD),
    ]


class D3D11_TEXTURE2D_DESC(ctypes.Structure):
    """Win32 D3D11_TEXTURE2D_DESC structure (44 bytes)."""

    _fields_ = [
        ("Width", DWORD),
        ("Height", DWORD),
        ("MipLevels", DWORD),
        ("ArraySize", DWORD),
        ("Format", DWORD),
        ("SampleDesc", DXGI_SAMPLE_DESC),
        ("Usage", DWORD),
        ("BindFlags", DWORD),
        ("CPUAccessFlags", DWORD),
        ("MiscFlags", DWORD),
    ]


class D3D11_MAPPED_SUBRESOURCE(ctypes.Structure):
    """Win32 D3D11_MAPPED_SUBRESOURCE structure (16 bytes on x64)."""

    _fields_ = [
        ("pData", ctypes.c_void_p),
        ("RowPitch", DWORD),
        ("DepthPitch", DWORD),
    ]


# Official Windows SDK dxgi.h / dxgi1_2.h / d3d11.h interface GUIDs
IID_IDXGIFactory1 = GUID.from_string("{770AAE78-F26F-4DBA-A829-253C83D1B387}")
IID_IDXGIDevice = GUID.from_string("{54EC77FA-1377-44E6-8C32-88FD5F44C84C}")
IID_IDXGIAdapter = GUID.from_string("{2411E7E1-12AC-4CCF-BD14-9798E8534DC0}")
IID_IDXGIAdapter1 = GUID.from_string("{29038F61-3839-4626-91FD-086879011A05}")
IID_IDXGIOutput = GUID.from_string("{AE02EEDB-C735-4690-8D52-5A8DC20213AA}")
IID_IDXGIOutput1 = GUID.from_string("{00CDDEA8-939B-4B83-A340-A685226666CC}")
IID_IDXGIOutputDuplication = GUID.from_string("{191CFAC3-A341-470D-B26E-A864F428319C}")
IID_ID3D11Texture2D = GUID.from_string("{6F15AAF2-D208-4E89-9AB4-489535D34F9C}")

# Official 0-based COM vtable slot indices (verified against Windows SDK headers)
VTABLE_IUNKNOWN_QUERYINTERFACE = 0
VTABLE_IUNKNOWN_ADDREF = 1
VTABLE_IUNKNOWN_RELEASE = 2

VTABLE_IDXGIFACTORY1_ENUMADAPTERS1 = 12
VTABLE_IDXGIADAPTER_ENUMOUTPUTS = 7
VTABLE_IDXGIDEVICE_GETADAPTER = 7
VTABLE_IDXGIOUTPUT_GETDESC = 7
VTABLE_IDXGIOUTPUT1_DUPLICATEOUTPUT = 22
VTABLE_IDXGIOUTPUTDUPLICATION_ACQUIRENEXTFRAME = 8
VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME = 14

VTABLE_ID3D11DEVICE_CREATETEXTURE2D = 5
VTABLE_ID3D11TEXTURE2D_GETDESC = 10
VTABLE_ID3D11DEVICECONTEXT_MAP = 14
VTABLE_ID3D11DEVICECONTEXT_UNMAP = 15
VTABLE_ID3D11DEVICECONTEXT_COPYRESOURCE = 47

MONITORENUMPROC = _CALLBACK_FACTORY(BOOL, HMONITOR, HDC, ctypes.POINTER(RECT), ctypes.c_ssize_t)


def dxgi_error_name(hr: int) -> str:
    """Format a DXGI/COM HRESULT into a readable constant name."""
    signed = ctypes.c_int32(int(hr)).value
    mapping = {
        S_OK: "S_OK",
        E_ACCESSDENIED: "E_ACCESSDENIED",
        DXGI_ERROR_NOT_FOUND: "DXGI_ERROR_NOT_FOUND",
        DXGI_ERROR_UNSUPPORTED: "DXGI_ERROR_UNSUPPORTED",
        DXGI_ERROR_ACCESS_LOST: "DXGI_ERROR_ACCESS_LOST",
        DXGI_ERROR_WAIT_TIMEOUT: "DXGI_ERROR_WAIT_TIMEOUT",
        DXGI_ERROR_SESSION_DISCONNECTED: "DXGI_ERROR_SESSION_DISCONNECTED",
    }
    return mapping.get(signed, f"0x{signed & 0xFFFFFFFF:08X}")


# ===========================================================================
# Lazy Win32 DLL Accessors (guarded by sys.platform == "win32", mockable)
# ===========================================================================

_dll_cache: dict[str, Any] = {}


def _get_last_error() -> int:
    if hasattr(ctypes, "get_last_error"):
        return int(ctypes.get_last_error())
    return 0


def _configure_user32(dll: Any) -> Any:
    dll.EnumDisplayMonitors.argtypes = [HDC, ctypes.POINTER(RECT), MONITORENUMPROC, ctypes.c_ssize_t]
    dll.EnumDisplayMonitors.restype = BOOL
    dll.GetMonitorInfoW.argtypes = [HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    dll.GetMonitorInfoW.restype = BOOL
    dll.MonitorFromWindow.argtypes = [HWND, DWORD]
    dll.MonitorFromWindow.restype = HMONITOR
    dll.IsWindow.argtypes = [HWND]
    dll.IsWindow.restype = BOOL
    dll.IsWindowVisible.argtypes = [HWND]
    dll.IsWindowVisible.restype = BOOL
    dll.IsIconic.argtypes = [HWND]
    dll.IsIconic.restype = BOOL
    dll.GetWindowRect.argtypes = [HWND, ctypes.POINTER(RECT)]
    dll.GetWindowRect.restype = BOOL
    dll.GetDC.argtypes = [HWND]
    dll.GetDC.restype = HDC
    dll.GetWindowDC.argtypes = [HWND]
    dll.GetWindowDC.restype = HDC
    dll.ReleaseDC.argtypes = [HWND, HDC]
    dll.ReleaseDC.restype = ctypes.c_int
    dll.PrintWindow.argtypes = [HWND, HDC, DWORD]
    dll.PrintWindow.restype = BOOL
    dll.GetCursorInfo.argtypes = [ctypes.POINTER(CURSORINFO)]
    dll.GetCursorInfo.restype = BOOL
    dll.GetIconInfo.argtypes = [HCURSOR, ctypes.POINTER(ICONINFO)]
    dll.GetIconInfo.restype = BOOL
    dll.GetWindowThreadProcessId.argtypes = [HWND, ctypes.POINTER(DWORD)]
    dll.GetWindowThreadProcessId.restype = DWORD
    dll.WindowFromPoint.argtypes = [POINT]
    dll.WindowFromPoint.restype = HWND
    dll.GetAncestor.argtypes = [HWND, DWORD]
    dll.GetAncestor.restype = HWND
    return dll


def _configure_gdi32(dll: Any) -> Any:
    dll.CreateCompatibleDC.argtypes = [HDC]
    dll.CreateCompatibleDC.restype = HDC
    dll.DeleteDC.argtypes = [HDC]
    dll.DeleteDC.restype = BOOL
    dll.CreateDIBSection.argtypes = [
        HDC,
        ctypes.POINTER(BITMAPINFO),
        DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        HANDLE,
        DWORD,
    ]
    dll.CreateDIBSection.restype = HBITMAP
    dll.SelectObject.argtypes = [HDC, HGDIOBJ]
    dll.SelectObject.restype = HGDIOBJ
    dll.DeleteObject.argtypes = [HGDIOBJ]
    dll.DeleteObject.restype = BOOL
    dll.BitBlt.argtypes = [
        HDC,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        HDC,
        ctypes.c_int,
        ctypes.c_int,
        DWORD,
    ]
    dll.BitBlt.restype = BOOL
    dll.GdiFlush.argtypes = []
    dll.GdiFlush.restype = BOOL
    return dll


def _configure_dwmapi(dll: Any) -> Any:
    dll.DwmGetWindowAttribute.argtypes = [HWND, DWORD, ctypes.c_void_p, DWORD]
    dll.DwmGetWindowAttribute.restype = HRESULT
    return dll


def _configure_shcore(dll: Any) -> Any:
    dll.GetDpiForMonitor.argtypes = [HMONITOR, ctypes.c_int, ctypes.POINTER(DWORD), ctypes.POINTER(DWORD)]
    dll.GetDpiForMonitor.restype = HRESULT
    return dll


def _configure_kernel32(dll: Any) -> Any:
    dll.GetCurrentProcess.argtypes = []
    dll.GetCurrentProcess.restype = HANDLE
    dll.OpenProcess.argtypes = [DWORD, BOOL, DWORD]
    dll.OpenProcess.restype = HANDLE
    dll.CloseHandle.argtypes = [HANDLE]
    dll.CloseHandle.restype = BOOL
    return dll


def _configure_advapi32(dll: Any) -> Any:
    dll.OpenProcessToken.argtypes = [HANDLE, DWORD, ctypes.POINTER(HANDLE)]
    dll.OpenProcessToken.restype = BOOL
    dll.GetTokenInformation.argtypes = [HANDLE, ctypes.c_int, ctypes.c_void_p, DWORD, ctypes.POINTER(DWORD)]
    dll.GetTokenInformation.restype = BOOL
    dll.GetSidSubAuthorityCount.argtypes = [ctypes.c_void_p]
    dll.GetSidSubAuthorityCount.restype = ctypes.POINTER(BYTE)
    dll.GetSidSubAuthority.argtypes = [ctypes.c_void_p, DWORD]
    dll.GetSidSubAuthority.restype = ctypes.POINTER(DWORD)
    return dll


def _configure_dxgi(dll: Any) -> Any:
    dll.CreateDXGIFactory1.argtypes = [ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
    dll.CreateDXGIFactory1.restype = HRESULT
    return dll


def _configure_d3d11(dll: Any) -> Any:
    dll.D3D11CreateDevice.argtypes = [
        ctypes.c_void_p,
        ctypes.c_int,
        HANDLE,
        DWORD,
        ctypes.c_void_p,
        DWORD,
        DWORD,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    dll.D3D11CreateDevice.restype = HRESULT
    return dll


def _load_win_dll(name: str, configure: Callable[[Any], Any]) -> Any:
    if sys.platform != "win32":
        return None
    if name in _dll_cache:
        return _dll_cache[name]
    try:
        dll = ctypes.WinDLL(name, use_last_error=True)
        dll = configure(dll)
    except OSError:
        dll = None
    _dll_cache[name] = dll
    return dll


def _get_user32() -> Any:
    return _load_win_dll("user32", _configure_user32)


def _get_gdi32() -> Any:
    return _load_win_dll("gdi32", _configure_gdi32)


def _get_dwmapi() -> Any:
    return _load_win_dll("dwmapi", _configure_dwmapi)


def _get_shcore() -> Any:
    return _load_win_dll("shcore", _configure_shcore)


def _get_kernel32() -> Any:
    return _load_win_dll("kernel32", _configure_kernel32)


def _get_advapi32() -> Any:
    return _load_win_dll("advapi32", _configure_advapi32)


def _get_dxgi() -> Any:
    return _load_win_dll("dxgi", _configure_dxgi)


def _get_d3d11() -> Any:
    return _load_win_dll("d3d11", _configure_d3d11)


# ===========================================================================
# 2. Multi-Monitor Enumeration & Geometry Helpers
# ===========================================================================


@dataclass(frozen=True)
class MonitorInfo:
    """Physical display descriptor in virtual-screen coordinates."""

    index: int
    hmonitor: int
    device: str
    left: int
    top: int
    width: int
    height: int
    work_rect: tuple[int, int, int, int]
    dpi_x: int
    dpi_y: int
    scale: float
    is_primary: bool

    @property
    def right(self) -> int:
        return self.left + self.width

    @property
    def bottom(self) -> int:
        return self.top + self.height

    @property
    def rect(self) -> tuple[int, int, int, int]:
        """Return ``(left, top, width, height)``."""
        return (self.left, self.top, self.width, self.height)

    @property
    def bounds(self) -> tuple[int, int, int, int]:
        """Return ``(left, top, right, bottom)``."""
        return (self.left, self.top, self.right, self.bottom)


def enum_monitors() -> list[MonitorInfo]:
    """Enumerate attached monitors via ``EnumDisplayMonitors`` + ``GetDpiForMonitor``.

    Primary monitor is always sorted first as ``index == 0``.
    Returns ``[]`` on non-Windows when ``user32`` is unavailable.
    """
    user32 = _get_user32()
    if user32 is None:
        return []
    shcore = _get_shcore()
    raw: list[MonitorInfo] = []

    def _on_monitor(hmon: int, _hdc: Any, _lprect: Any, _lparam: int) -> int:
        mi = MONITORINFOEXW()
        mi.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if not user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
            return 1

        left = int(mi.rcMonitor.left)
        top = int(mi.rcMonitor.top)
        right = int(mi.rcMonitor.right)
        bottom = int(mi.rcMonitor.bottom)
        width = max(1, right - left)
        height = max(1, bottom - top)
        work = (
            int(mi.rcWork.left),
            int(mi.rcWork.top),
            int(mi.rcWork.right),
            int(mi.rcWork.bottom),
        )
        dpi_x, dpi_y = 96, 96
        if shcore is not None:
            dx = DWORD(96)
            dy = DWORD(96)
            try:
                hr = int(shcore.GetDpiForMonitor(hmon, MDT_EFFECTIVE_DPI, ctypes.byref(dx), ctypes.byref(dy)))
                if hr == S_OK and dx.value > 0 and dy.value > 0:
                    dpi_x, dpi_y = int(dx.value), int(dy.value)
            except Exception:
                pass
        raw.append(
            MonitorInfo(
                index=len(raw),
                hmonitor=int(hmon or 0),
                device=mi.device_name(),
                left=left,
                top=top,
                width=width,
                height=height,
                work_rect=work,
                dpi_x=dpi_x,
                dpi_y=dpi_y,
                scale=dpi_x / 96.0,
                is_primary=bool(mi.dwFlags & MONITORINFOF_PRIMARY),
            )
        )
        return 1

    cb = MONITORENUMPROC(_on_monitor)
    user32.EnumDisplayMonitors(None, None, cb, 0)
    raw.sort(key=lambda m: (not m.is_primary, m.left, m.top, m.device))
    return [
        MonitorInfo(
            index=i,
            hmonitor=m.hmonitor,
            device=m.device,
            left=m.left,
            top=m.top,
            width=m.width,
            height=m.height,
            work_rect=m.work_rect,
            dpi_x=m.dpi_x,
            dpi_y=m.dpi_y,
            scale=m.scale,
            is_primary=m.is_primary,
        )
        for i, m in enumerate(raw)
    ]


def monitor_for_point(monitors: Sequence[MonitorInfo], x: int, y: int) -> MonitorInfo | None:
    """Return the monitor containing ``(x, y)``, or the nearest monitor if outside."""
    if not monitors:
        return None
    px, py = int(x), int(y)
    for mon in monitors:
        if mon.left <= px < mon.right and mon.top <= py < mon.bottom:
            return mon

    def _dist_sq(m: MonitorInfo) -> tuple[int, int]:
        cx = min(max(px, m.left), m.right - 1)
        cy = min(max(py, m.top), m.bottom - 1)
        dx = px - cx
        dy = py - cy
        return (dx * dx + dy * dy, m.index)

    return min(monitors, key=_dist_sq)


def monitor_for_rect(monitors: Sequence[MonitorInfo], rect: tuple[int, int, int, int]) -> MonitorInfo | None:
    """Return the monitor with maximum overlap area with ``(left, top, right, bottom)``."""
    if not monitors:
        return None
    r_left, r_top, r_right, r_bottom = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
    if r_right <= r_left or r_bottom <= r_top:
        return monitor_for_point(monitors, r_left, r_top)

    best_mon: MonitorInfo | None = None
    best_area = 0
    for mon in monitors:
        ox = max(0, min(r_right, mon.right) - max(r_left, mon.left))
        oy = max(0, min(r_bottom, mon.bottom) - max(r_top, mon.top))
        area = ox * oy
        if area > best_area:
            best_area = area
            best_mon = mon

    if best_mon is not None:
        return best_mon
    return monitor_for_point(monitors, (r_left + r_right) // 2, (r_top + r_bottom) // 2)


def monitor_for_hwnd(hwnd: int, monitors: Sequence[MonitorInfo] | None = None) -> MonitorInfo | None:
    """Return the ``MonitorInfo`` hosting ``hwnd`` (or primary monitor fallback)."""
    mons = list(monitors) if monitors is not None else enum_monitors()
    if not mons:
        return None
    if hwnd:
        user32 = _get_user32()
        if user32 is not None:
            try:
                hmon = int(user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST) or 0)
                if hmon:
                    for mon in mons:
                        if mon.hmonitor == hmon:
                            return mon
            except Exception:
                pass
        bounds = get_extended_frame_bounds(hwnd)
        if bounds is not None:
            matched = monitor_for_rect(mons, bounds)
            if matched is not None:
                return matched
    return mons[0]


# ===========================================================================
# 3. DWM Extended Frame Bounds, Shadow Cropping & Cloaking
# ===========================================================================


def get_window_rect(hwnd: int) -> tuple[int, int, int, int] | None:
    """Query Win32 ``GetWindowRect(hwnd)`` as ``(left, top, right, bottom)``."""
    if not hwnd:
        return None
    user32 = _get_user32()
    if user32 is None:
        return None
    rc = RECT()
    if not user32.GetWindowRect(hwnd, ctypes.byref(rc)):
        return None
    if rc.right <= rc.left or rc.bottom <= rc.top:
        return None
    return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))


def get_extended_frame_bounds(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return visible DWM extended frame bounds, falling back to ``GetWindowRect``."""
    if not hwnd:
        return None
    dwmapi = _get_dwmapi()
    if dwmapi is not None:
        rc = RECT()
        try:
            hr = int(
                dwmapi.DwmGetWindowAttribute(
                    hwnd,
                    DWMWA_EXTENDED_FRAME_BOUNDS,
                    ctypes.byref(rc),
                    ctypes.sizeof(rc),
                )
            )
            if hr == S_OK and rc.right > rc.left and rc.bottom > rc.top:
                return (int(rc.left), int(rc.top), int(rc.right), int(rc.bottom))
        except Exception:
            pass
    return get_window_rect(hwnd)


def compute_dwm_crop(
    win_rect: tuple[int, int, int, int],
    ext_rect: tuple[int, int, int, int] | None,
) -> tuple[int, int, int, int]:
    """Compute safe local crop ``(x0, y0, x1, y1)`` removing Win10/11 DWM drop shadows.

    Maps ``ext_rect`` into ``win_rect``-local pixel coordinates and clamps safely
    to ``(0, 0, win_w, win_h)``. Returns the full window box if ``ext_rect`` is
    missing or disjoint.
    """
    w_left, w_top, w_right, w_bottom = (int(win_rect[0]), int(win_rect[1]), int(win_rect[2]), int(win_rect[3]))
    win_w = max(0, w_right - w_left)
    win_h = max(0, w_bottom - w_top)
    if win_w == 0 or win_h == 0:
        return (0, 0, 0, 0)
    if ext_rect is None:
        return (0, 0, win_w, win_h)

    e_left, e_top, e_right, e_bottom = (int(ext_rect[0]), int(ext_rect[1]), int(ext_rect[2]), int(ext_rect[3]))
    x0 = max(0, min(win_w, e_left - w_left))
    y0 = max(0, min(win_h, e_top - w_top))
    x1 = max(0, min(win_w, e_right - w_left))
    y1 = max(0, min(win_h, e_bottom - w_top))
    if x1 <= x0 or y1 <= y0:
        return (0, 0, win_w, win_h)
    return (x0, y0, x1, y1)


def is_window_cloaked(hwnd: int) -> bool:
    """Return ``True`` if ``hwnd`` is DWM-cloaked (``DWMWA_CLOAKED == 14``)."""
    if not hwnd:
        return False
    dwmapi = _get_dwmapi()
    if dwmapi is None:
        return False
    cloaked = DWORD(0)
    try:
        hr = int(dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)))
    except Exception:
        return False
    return hr == S_OK and cloaked.value != 0


# ===========================================================================
# 4. Dual-GPU Capture Failover Ladder (PrintWindow / DXGI / GDI BitBlt / mss)
# ===========================================================================


class CaptureBackendError(RuntimeError):
    """Structured error raised by a capture backend to trigger clean failover."""

    def __init__(self, backend: str, reason: str, *, hresult: int | None = None) -> None:
        self.backend = backend
        self.reason = reason
        self.hresult = hresult
        super().__init__(f"{backend}:{reason}")


@dataclass(frozen=True)
class CaptureResult:
    """Captured frame plus physical screen rect and backend telemetry."""

    image: Any
    rect: tuple[int, int, int, int]  # (left, top, phys_w, phys_h)
    backend: str
    monitor_index: int = 0
    hwnd: int = 0


def _is_blank_frame(img: Any) -> bool:
    """Return ``True`` if ``img`` is empty or every RGB pixel is pure black (0, 0, 0)."""
    buf: Any = getattr(img, "_buf", None)
    if buf is None:
        tobytes = getattr(img, "tobytes", None)
        if not callable(tobytes):
            return False
        buf = tobytes()
    n_bytes = len(buf)
    if n_bytes == 0:
        return True
    mode = getattr(img, "mode", "RGB")
    if mode == "RGBA":
        n_px = n_bytes // 4
        return buf[0::4].count(0) == n_px and buf[1::4].count(0) == n_px and buf[2::4].count(0) == n_px
    return buf.count(0) == n_bytes


def _com_vtable_fn(obj_ptr: int, slot: int, restype: Any, *argtypes: Any) -> Any:
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(ctypes.c_void_p(vtable_ptr), ctypes.POINTER(ctypes.c_void_p))[slot]
    proto = _CALLBACK_FACTORY(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(ptr: int | None) -> None:
    if ptr:
        with contextlib.suppress(Exception):
            fn = _com_vtable_fn(ptr, VTABLE_IUNKNOWN_RELEASE, DWORD)
            fn(ctypes.c_void_p(ptr))


def _dxgi_grab_monitor(monitor: MonitorInfo, timeout_ms: int = 120) -> Any:
    """One-shot dual-GPU-safe DXGI Desktop Duplication grab for ``monitor``.

    Enumerates every DXGI adapter via ``IDXGIFactory1::EnumAdapters1`` and
    creates the D3D11 device directly on the adapter owning the target output,
    preventing iGPU/dGPU adapter mismatch crashes. Raises ``CaptureBackendError``
    on ``DXGI_ERROR_ACCESS_LOST``, ``DXGI_ERROR_WAIT_TIMEOUT``, ``E_ACCESSDENIED``,
    or dual-GPU incompatibility so the caller fails over cleanly.
    """
    from .win_wic import RawImage

    dxgi = _get_dxgi()
    d3d11 = _get_d3d11()
    if dxgi is None or d3d11 is None:
        raise CaptureBackendError("dxgi", "dll_unavailable")

    factory = ctypes.c_void_p()
    adapter = ctypes.c_void_p()
    output = ctypes.c_void_p()
    output1 = ctypes.c_void_p()
    d3d_device = ctypes.c_void_p()
    d3d_ctx = ctypes.c_void_p()
    duplication = ctypes.c_void_p()
    desktop_res = ctypes.c_void_p()
    gpu_tex = ctypes.c_void_p()
    staging_tex = ctypes.c_void_p()
    frame_acquired = False
    mapped_flag = False

    try:
        hr = int(dxgi.CreateDXGIFactory1(ctypes.byref(IID_IDXGIFactory1), ctypes.byref(factory)))
        if hr != S_OK or not factory.value:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)

        enum_adapters1 = _com_vtable_fn(
            factory.value,
            VTABLE_IDXGIFACTORY1_ENUMADAPTERS1,
            HRESULT,
            DWORD,
            ctypes.POINTER(ctypes.c_void_p),
        )

        # Match output across every GPU adapter (dual-GPU laptop safe).
        matched_adapter = 0
        matched_output = 0
        a_idx = 0
        while True:
            cand_adapter = ctypes.c_void_p()
            hr_a = int(enum_adapters1(factory.value, a_idx, ctypes.byref(cand_adapter)))
            if hr_a == DXGI_ERROR_NOT_FOUND or not cand_adapter.value:
                break
            if hr_a != S_OK:
                break
            a_idx += 1

            enum_outputs = _com_vtable_fn(
                cand_adapter.value,
                VTABLE_IDXGIADAPTER_ENUMOUTPUTS,
                HRESULT,
                DWORD,
                ctypes.POINTER(ctypes.c_void_p),
            )
            o_idx = 0
            found_on_adapter = False
            while True:
                cand_output = ctypes.c_void_p()
                hr_o = int(enum_outputs(cand_adapter.value, o_idx, ctypes.byref(cand_output)))
                if hr_o == DXGI_ERROR_NOT_FOUND or not cand_output.value:
                    break
                if hr_o != S_OK:
                    break
                o_idx += 1

                get_desc = _com_vtable_fn(
                    cand_output.value,
                    VTABLE_IDXGIOUTPUT_GETDESC,
                    HRESULT,
                    ctypes.POINTER(DXGI_OUTPUT_DESC),
                )
                desc = DXGI_OUTPUT_DESC()
                if int(get_desc(cand_output.value, ctypes.byref(desc))) == S_OK and desc.AttachedToDesktop:
                    rc = desc.DesktopCoordinates
                    hmon_match = monitor.hmonitor and int(desc.Monitor or 0) == monitor.hmonitor
                    dev_match = bool(monitor.device) and desc.device_name() == monitor.device
                    rect_match = (
                        int(rc.left) == monitor.left
                        and int(rc.top) == monitor.top
                        and int(rc.right - rc.left) == monitor.width
                        and int(rc.bottom - rc.top) == monitor.height
                    )
                    if hmon_match or dev_match or rect_match:
                        matched_adapter = cand_adapter.value
                        matched_output = cand_output.value
                        found_on_adapter = True
                        break
                _com_release(cand_output.value)
            if found_on_adapter:
                break
            _com_release(cand_adapter.value)

        if not matched_adapter or not matched_output:
            raise CaptureBackendError("dxgi", "output_not_found", hresult=DXGI_ERROR_NOT_FOUND)
        adapter.value = matched_adapter
        output.value = matched_output

        # Create D3D11 device on the exact adapter owning this display output.
        hr = int(
            d3d11.D3D11CreateDevice(
                adapter.value,
                D3D_DRIVER_TYPE_UNKNOWN,
                None,
                0,
                None,
                0,
                D3D11_SDK_VERSION,
                ctypes.byref(d3d_device),
                None,
                ctypes.byref(d3d_ctx),
            )
        )
        if hr != S_OK or not d3d_device.value or not d3d_ctx.value:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)

        qi_output = _com_vtable_fn(
            output.value,
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            HRESULT,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(qi_output(output.value, ctypes.byref(IID_IDXGIOutput1), ctypes.byref(output1)))
        if hr != S_OK or not output1.value:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)

        dup_fn = _com_vtable_fn(
            output1.value,
            VTABLE_IDXGIOUTPUT1_DUPLICATEOUTPUT,
            HRESULT,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(dup_fn(output1.value, d3d_device.value, ctypes.byref(duplication)))
        if hr != S_OK or not duplication.value:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)

        acquire_fn = _com_vtable_fn(
            duplication.value,
            VTABLE_IDXGIOUTPUTDUPLICATION_ACQUIRENEXTFRAME,
            HRESULT,
            DWORD,
            ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO),
            ctypes.POINTER(ctypes.c_void_p),
        )
        release_frame_fn = _com_vtable_fn(
            duplication.value,
            VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME,
            HRESULT,
        )
        max_attempts = 3
        attempt_timeout_ms = max(10, min(int(timeout_ms), 40))
        frame_info = DXGI_OUTDUPL_FRAME_INFO()
        saw_no_present = False
        for attempt in range(max_attempts):
            frame_info = DXGI_OUTDUPL_FRAME_INFO()
            desktop_res = ctypes.c_void_p()
            hr = int(
                acquire_fn(
                    duplication.value,
                    DWORD(attempt_timeout_ms),
                    ctypes.byref(frame_info),
                    ctypes.byref(desktop_res),
                )
            )
            if hr != S_OK or not desktop_res.value:
                if saw_no_present and hr == DXGI_ERROR_WAIT_TIMEOUT:
                    raise CaptureBackendError("dxgi", "dxgi_no_present_frame", hresult=hr)
                raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)
            frame_acquired = True
            if frame_info.ProtectedContentMaskedOut != 0:
                raise CaptureBackendError("dxgi", "dxgi_no_present_frame")
            if frame_info.LastPresentTime != 0 and frame_info.AccumulatedFrames > 0:
                break
            saw_no_present = True
            if attempt < max_attempts - 1:
                _com_release(desktop_res.value)
                desktop_res.value = None
                release_frame_fn(duplication.value)
                frame_acquired = False

        if frame_info.LastPresentTime == 0 or frame_info.ProtectedContentMaskedOut != 0 or not desktop_res.value:
            raise CaptureBackendError("dxgi", "dxgi_no_present_frame")

        qi_res = _com_vtable_fn(
            desktop_res.value,
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            HRESULT,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(qi_res(desktop_res.value, ctypes.byref(IID_ID3D11Texture2D), ctypes.byref(gpu_tex)))
        if hr != S_OK or not gpu_tex.value:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)

        tex_desc = D3D11_TEXTURE2D_DESC()
        get_tex_desc = _com_vtable_fn(
            gpu_tex.value,
            VTABLE_ID3D11TEXTURE2D_GETDESC,
            None,
            ctypes.POINTER(D3D11_TEXTURE2D_DESC),
        )
        get_tex_desc(gpu_tex.value, ctypes.byref(tex_desc))

        w = int(tex_desc.Width)
        h = int(tex_desc.Height)
        if w <= 0 or h <= 0 or int(tex_desc.Format) != DXGI_FORMAT_B8G8R8A8_UNORM:
            raise CaptureBackendError("dxgi", f"unsupported_surface:{w}x{h}:fmt={tex_desc.Format}")

        staging_desc = D3D11_TEXTURE2D_DESC()
        staging_desc.Width = w
        staging_desc.Height = h
        staging_desc.MipLevels = 1
        staging_desc.ArraySize = 1
        staging_desc.Format = tex_desc.Format
        staging_desc.SampleDesc.Count = 1
        staging_desc.SampleDesc.Quality = 0
        staging_desc.Usage = D3D11_USAGE_STAGING
        staging_desc.BindFlags = 0
        staging_desc.CPUAccessFlags = D3D11_CPU_ACCESS_READ
        staging_desc.MiscFlags = 0

        create_tex = _com_vtable_fn(
            d3d_device.value,
            VTABLE_ID3D11DEVICE_CREATETEXTURE2D,
            HRESULT,
            ctypes.POINTER(D3D11_TEXTURE2D_DESC),
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(create_tex(d3d_device.value, ctypes.byref(staging_desc), None, ctypes.byref(staging_tex)))
        if hr != S_OK or not staging_tex.value:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)

        copy_res = _com_vtable_fn(
            d3d_ctx.value,
            VTABLE_ID3D11DEVICECONTEXT_COPYRESOURCE,
            None,
            ctypes.c_void_p,
            ctypes.c_void_p,
        )
        copy_res(d3d_ctx.value, staging_tex.value, gpu_tex.value)

        mapped = D3D11_MAPPED_SUBRESOURCE()
        map_fn = _com_vtable_fn(
            d3d_ctx.value,
            VTABLE_ID3D11DEVICECONTEXT_MAP,
            HRESULT,
            ctypes.c_void_p,
            DWORD,
            DWORD,
            DWORD,
            ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE),
        )
        hr = int(map_fn(d3d_ctx.value, staging_tex.value, 0, D3D11_MAP_READ, 0, ctypes.byref(mapped)))
        if hr != S_OK or not mapped.pData:
            raise CaptureBackendError("dxgi", dxgi_error_name(hr), hresult=hr)
        mapped_flag = True

        row_bytes = w * 4
        pitch = int(mapped.RowPitch)
        if pitch == row_bytes:
            bgra = ctypes.string_at(mapped.pData, row_bytes * h)
        else:
            rows = [ctypes.string_at(mapped.pData + y * pitch, row_bytes) for y in range(h)]
            bgra = b"".join(rows)
        return RawImage.from_bgra(w, h, bgra, strip_alpha=True)
    finally:
        if mapped_flag and d3d_ctx.value and staging_tex.value:
            with contextlib.suppress(Exception):
                unmap_fn = _com_vtable_fn(
                    d3d_ctx.value,
                    VTABLE_ID3D11DEVICECONTEXT_UNMAP,
                    None,
                    ctypes.c_void_p,
                    DWORD,
                )
                unmap_fn(d3d_ctx.value, staging_tex.value, 0)
        if frame_acquired and duplication.value:
            with contextlib.suppress(Exception):
                rel_fn = _com_vtable_fn(duplication.value, VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME, HRESULT)
                rel_fn(duplication.value)
        for ptr in (
            staging_tex.value,
            gpu_tex.value,
            desktop_res.value,
            duplication.value,
            output1.value,
            output.value,
            d3d_ctx.value,
            d3d_device.value,
            adapter.value,
            factory.value,
        ):
            _com_release(ptr)


def _gdi_bitblt_monitor(monitor: MonitorInfo) -> Any:
    """Capture ``monitor`` via Win32 GDI ``BitBlt(SRCCOPY | CAPTUREBLT)`` into a top-down DIB."""
    from .win_wic import RawImage

    user32 = _get_user32()
    gdi32 = _get_gdi32()
    if user32 is None or gdi32 is None:
        raise CaptureBackendError("gdi_bitblt", "dll_unavailable")

    w = max(1, int(monitor.width))
    h = max(1, int(monitor.height))
    hdc_screen = 0
    mem_dc = 0
    hbm = 0
    old_obj = 0
    try:
        hdc_screen = user32.GetDC(None)
        if not hdc_screen:
            raise CaptureBackendError("gdi_bitblt", f"GetDC_failed:{_get_last_error()}")
        mem_dc = gdi32.CreateCompatibleDC(hdc_screen)
        if not mem_dc:
            raise CaptureBackendError("gdi_bitblt", f"CreateCompatibleDC_failed:{_get_last_error()}")

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = w
        bmi.bmiHeader.biHeight = -h  # negative height => top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbm = gdi32.CreateDIBSection(
            mem_dc,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbm or not bits_ptr.value:
            raise CaptureBackendError("gdi_bitblt", f"CreateDIBSection_failed:{_get_last_error()}")

        old_obj = gdi32.SelectObject(mem_dc, hbm)
        ok = bool(gdi32.BitBlt(mem_dc, 0, 0, w, h, hdc_screen, monitor.left, monitor.top, SRCCOPY | CAPTUREBLT))
        if not ok:
            raise CaptureBackendError("gdi_bitblt", f"BitBlt_failed:{_get_last_error()}")
        gdi32.GdiFlush()
        raw_bgra = ctypes.string_at(bits_ptr.value, w * h * 4)
        return RawImage.from_bgra(w, h, raw_bgra, strip_alpha=True)
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if hbm:
            gdi32.DeleteObject(hbm)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if hdc_screen:
            user32.ReleaseDC(None, hdc_screen)


def _print_window_raw(hwnd: int, win_w: int, win_h: int) -> Any | None:
    """Capture ``hwnd`` via ``PrintWindow(PW_RENDERFULLCONTENT)`` into a top-down 32bpp DIB."""
    from .win_wic import RawImage

    user32 = _get_user32()
    gdi32 = _get_gdi32()
    if user32 is None or gdi32 is None:
        return None

    wdc = 0
    mem_dc = 0
    hbm = 0
    old_obj = 0
    try:
        wdc = user32.GetWindowDC(hwnd)
        if not wdc:
            return None
        mem_dc = gdi32.CreateCompatibleDC(wdc)
        if not mem_dc:
            return None

        bmi = BITMAPINFO()
        bmi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bmi.bmiHeader.biWidth = win_w
        bmi.bmiHeader.biHeight = -win_h  # negative height => top-down DIB
        bmi.bmiHeader.biPlanes = 1
        bmi.bmiHeader.biBitCount = 32
        bmi.bmiHeader.biCompression = BI_RGB

        bits_ptr = ctypes.c_void_p()
        hbm = gdi32.CreateDIBSection(
            mem_dc,
            ctypes.byref(bmi),
            DIB_RGB_COLORS,
            ctypes.byref(bits_ptr),
            None,
            0,
        )
        if not hbm or not bits_ptr.value:
            return None

        old_obj = gdi32.SelectObject(mem_dc, hbm)
        ok = bool(user32.PrintWindow(hwnd, mem_dc, PW_RENDERFULLCONTENT))
        if not ok:
            return None
        gdi32.GdiFlush()
        raw_bgra = ctypes.string_at(bits_ptr.value, win_w * win_h * 4)
        return RawImage.from_bgra(win_w, win_h, raw_bgra, strip_alpha=True)
    finally:
        if old_obj and mem_dc:
            gdi32.SelectObject(mem_dc, old_obj)
        if hbm:
            gdi32.DeleteObject(hbm)
        if mem_dc:
            gdi32.DeleteDC(mem_dc)
        if wdc:
            user32.ReleaseDC(hwnd, wdc)


class MultiMonitorCapturer:
    """Multi-monitor dual-GPU capture engine with deterministic failover ladder.

    Window capture tries ``PrintWindow(PW_RENDERFULLCONTENT)`` with DWM shadow
    cropping and blank-frame rejection, failing over to monitor crop on blank or
    cloaked frames. Monitor capture cascades cleanly through:
    ``dxgi`` -> ``gdi_bitblt`` -> ``mss`` (thread-local).

    All backends are injectable for deterministic offline unit tests.
    """

    def __init__(
        self,
        *,
        dxgi_backend: Callable[[MonitorInfo | None], Any] | None = None,
        gdi_backend: Callable[[MonitorInfo | None], Any] | None = None,
        mss_backend: Callable[[MonitorInfo | None], Any] | None = None,
        print_window_backend: Callable[[int], Any] | None = None,
        monitors_provider: Callable[[], Sequence[MonitorInfo]] | None = None,
        tls: threading.local | None = None,
    ) -> None:
        self._dxgi_backend = dxgi_backend
        self._gdi_backend = gdi_backend
        self._mss_backend = mss_backend
        self._print_window_backend = print_window_backend
        self._monitors_provider = monitors_provider
        self._tls = tls if tls is not None else threading.local()
        self.last_backend: str = ""
        self.failover_events: list[str] = []

    def _record_failover(self, event: str) -> None:
        self.failover_events.append(event)
        log.debug("capture failover: %s", event)

    def _get_sct(self) -> Any:
        sct = getattr(self._tls, "sct", None)
        if sct is None:
            import mss  # type: ignore[import-untyped]

            sct = mss.mss()
            self._tls.sct = sct
        return sct

    def list_monitors(self) -> list[MonitorInfo]:
        if self._monitors_provider is not None:
            return list(self._monitors_provider())
        return enum_monitors()

    def _resolve_monitor(self, monitor_index: int) -> tuple[MonitorInfo | None, int]:
        monitors = self.list_monitors()
        if not monitors:
            return None, max(0, int(monitor_index))
        idx = int(monitor_index)
        if 0 <= idx < len(monitors):
            return monitors[idx], idx
        return monitors[0], 0

    def _grab_mss(self, monitor: MonitorInfo | None, monitor_index: int) -> tuple[Any, tuple[int, int, int, int]]:
        from .win_wic import RawImage

        sct = self._get_sct()
        if monitor is not None:
            region = {
                "left": int(monitor.left),
                "top": int(monitor.top),
                "width": max(1, int(monitor.width)),
                "height": max(1, int(monitor.height)),
            }
            rect = (region["left"], region["top"], region["width"], region["height"])
        else:
            mons = sct.monitors
            if len(mons) > monitor_index + 1:
                mon = mons[monitor_index + 1]
            elif len(mons) > 1:
                mon = mons[1]
            else:
                mon = mons[0]
            region = mon
            rect = (
                int(mon["left"]),
                int(mon["top"]),
                max(1, int(mon["width"])),
                max(1, int(mon["height"])),
            )
        shot = sct.grab(region)
        sw, sh = int(shot.size[0]), int(shot.size[1])
        img = RawImage.from_bgra(sw, sh, bytes(shot.bgra), strip_alpha=True)
        return img, rect

    def _unwrap_backend_output(
        self,
        out: Any,
        monitor: MonitorInfo | None,
        backend_name: str,
        monitor_index: int,
    ) -> CaptureResult | None:
        if out is None:
            return None
        if isinstance(out, CaptureResult):
            return out
        if isinstance(out, tuple) and len(out) == 2:
            img, rect = out
            if img is None:
                return None
            return CaptureResult(image=img, rect=tuple(rect), backend=backend_name, monitor_index=monitor_index)
        rect = monitor.rect if monitor is not None else (0, 0, int(out.width), int(out.height))
        return CaptureResult(image=out, rect=rect, backend=backend_name, monitor_index=monitor_index)

    def capture_monitor(self, monitor_index: int = 0) -> CaptureResult:
        """Capture monitor ``monitor_index`` using failover ladder: ``dxgi`` -> ``gdi_bitblt`` -> ``mss``."""
        monitor, resolved_idx = self._resolve_monitor(monitor_index)

        # 1. DXGI OutputDuplication
        if self._dxgi_backend is not None or (IS_WIN and monitor is not None):
            try:
                raw_out = self._dxgi_backend(monitor) if self._dxgi_backend is not None else _dxgi_grab_monitor(monitor)  # type: ignore[arg-type]
                res = self._unwrap_backend_output(raw_out, monitor, "dxgi", resolved_idx)
                if res is not None:
                    if _is_blank_frame(res.image):
                        self._record_failover("dxgi:blank_frame")
                    else:
                        self.last_backend = "dxgi"
                        return res
                else:
                    self._record_failover("dxgi:empty")
            except CaptureBackendError as exc:
                self._record_failover(f"dxgi:{exc.reason}")
            except Exception as exc:
                self._record_failover(f"dxgi:{exc}")

        # 2. Pure Win32 GDI BitBlt
        if self._gdi_backend is not None or (IS_WIN and monitor is not None):
            try:
                raw_out = self._gdi_backend(monitor) if self._gdi_backend is not None else _gdi_bitblt_monitor(monitor)  # type: ignore[arg-type]
                res = self._unwrap_backend_output(raw_out, monitor, "gdi_bitblt", resolved_idx)
                if res is not None:
                    self.last_backend = "gdi_bitblt"
                    return res
                self._record_failover("gdi_bitblt:empty")
            except CaptureBackendError as exc:
                self._record_failover(f"gdi_bitblt:{exc.reason}")
            except Exception as exc:
                self._record_failover(f"gdi_bitblt:{exc}")

        # 3. Thread-local mss fallback
        try:
            if self._mss_backend is not None:
                raw_out = self._mss_backend(monitor)
                res = self._unwrap_backend_output(raw_out, monitor, "mss", resolved_idx)
            else:
                img, rect = self._grab_mss(monitor, resolved_idx)
                res = CaptureResult(image=img, rect=rect, backend="mss", monitor_index=resolved_idx)
            if res is not None:
                self.last_backend = "mss"
                return res
            self._record_failover("mss:empty")
        except Exception as exc:
            self._record_failover(f"mss:{exc}")
            raise CaptureBackendError("mss", str(exc)) from exc

        raise CaptureBackendError("capture", "all_backends_exhausted")

    def capture_window(self, hwnd: int, *, fallback_to_monitor: bool = True) -> CaptureResult | None:
        """Capture a single window via ``PrintWindow(PW_RENDERFULLCONTENT)`` with DWM shadow crop.

        Rejects blank/all-black frames and DWM-cloaked windows, automatically
        failing over to a monitor crop when ``fallback_to_monitor=True``.
        """
        if not hwnd:
            return None

        user32 = _get_user32()
        win_rect: tuple[int, int, int, int] | None = None
        ext_rect: tuple[int, int, int, int] | None = None
        cloaked = False

        if user32 is not None and self._print_window_backend is None:
            if not user32.IsWindow(hwnd):
                return None
            if not user32.IsWindowVisible(hwnd) or user32.IsIconic(hwnd):
                return None
            cloaked = is_window_cloaked(hwnd)
            win_rect = get_window_rect(hwnd)
            ext_rect = get_extended_frame_bounds(hwnd)
        else:
            cloaked = is_window_cloaked(hwnd)

        monitors = self.list_monitors()
        target_mon = monitor_for_hwnd(hwnd, monitors) if monitors else None
        mon_idx = target_mon.index if target_mon is not None else 0

        if cloaked:
            self._record_failover("print_window:cloaked")
            return (
                self._fallback_window_from_monitor(hwnd, ext_rect or win_rect, mon_idx) if fallback_to_monitor else None
            )

        img: Any = None
        crop_rect: tuple[int, int, int, int] | None = None
        try:
            if self._print_window_backend is not None:
                out = self._print_window_backend(hwnd)
                if isinstance(out, CaptureResult):
                    img = out.image
                    crop_rect = out.rect
                elif isinstance(out, tuple) and len(out) == 2:
                    img, crop_rect = out
                else:
                    img = out
            elif win_rect is not None:
                win_w = win_rect[2] - win_rect[0]
                win_h = win_rect[3] - win_rect[1]
                if win_w > 0 and win_h > 0:
                    raw_img = _print_window_raw(hwnd, win_w, win_h)
                    if raw_img is not None:
                        cx0, cy0, cx1, cy1 = compute_dwm_crop(win_rect, ext_rect)
                        if (cx0, cy0, cx1, cy1) != (0, 0, win_w, win_h):
                            img = raw_img.crop((cx0, cy0, cx1, cy1))
                        else:
                            img = raw_img
                        crop_rect = (win_rect[0] + cx0, win_rect[1] + cy0, cx1 - cx0, cy1 - cy0)
        except Exception as exc:
            self._record_failover(f"print_window:{exc}")
            img = None

        if img is None:
            self._record_failover("print_window:failed")
            return (
                self._fallback_window_from_monitor(hwnd, ext_rect or win_rect, mon_idx) if fallback_to_monitor else None
            )

        if _is_blank_frame(img):
            self._record_failover("print_window:blank")
            return (
                self._fallback_window_from_monitor(hwnd, ext_rect or win_rect, mon_idx) if fallback_to_monitor else None
            )

        if crop_rect is None:
            if ext_rect is not None:
                crop_rect = (ext_rect[0], ext_rect[1], ext_rect[2] - ext_rect[0], ext_rect[3] - ext_rect[1])
            elif win_rect is not None:
                crop_rect = (win_rect[0], win_rect[1], win_rect[2] - win_rect[0], win_rect[3] - win_rect[1])
            else:
                crop_rect = (0, 0, int(img.width), int(img.height))

        self.last_backend = "print_window"
        return CaptureResult(
            image=img,
            rect=crop_rect,
            backend="print_window",
            monitor_index=mon_idx,
            hwnd=int(hwnd),
        )

    def _fallback_window_from_monitor(
        self,
        hwnd: int,
        bounds: tuple[int, int, int, int] | None,
        mon_idx: int,
    ) -> CaptureResult:
        mon_res = self.capture_monitor(mon_idx)
        img = mon_res.image
        m_left, m_top, m_w, m_h = mon_res.rect
        if bounds is not None and hasattr(img, "crop"):
            bx0, by0, bx1, by1 = bounds
            # Map window bounds into monitor-image pixel space.
            sx = img.width / float(max(1, m_w))
            sy = img.height / float(max(1, m_h))
            x0 = max(0, min(img.width, int(round((bx0 - m_left) * sx))))
            y0 = max(0, min(img.height, int(round((by0 - m_top) * sy))))
            x1 = max(0, min(img.width, int(round((bx1 - m_left) * sx))))
            y1 = max(0, min(img.height, int(round((by1 - m_top) * sy))))
            if x1 > x0 and y1 > y0:
                cropped = img.crop((x0, y0, x1, y1))
                crop_phys_l = max(m_left, bx0)
                crop_phys_t = max(m_top, by0)
                crop_phys_r = min(m_left + m_w, bx1)
                crop_phys_b = min(m_top + m_h, by1)
                return CaptureResult(
                    image=cropped,
                    rect=(
                        crop_phys_l,
                        crop_phys_t,
                        max(1, crop_phys_r - crop_phys_l),
                        max(1, crop_phys_b - crop_phys_t),
                    ),
                    backend=mon_res.backend,
                    monitor_index=mon_res.monitor_index,
                    hwnd=int(hwnd),
                )
        return CaptureResult(
            image=img,
            rect=mon_res.rect,
            backend=mon_res.backend,
            monitor_index=mon_res.monitor_index,
            hwnd=int(hwnd),
        )

    def close(self) -> None:
        sct = getattr(self._tls, "sct", None)
        if sct is not None:
            with contextlib.suppress(Exception):
                sct.close()
            self._tls.sct = None


# ===========================================================================
# 5. Software Cursor Position & Compositing
# ===========================================================================

# Crisp 12x18 high-contrast black-outlined white pointer sprite (hotspot at 0,0).
_CURSOR_SPRITE: tuple[str, ...] = (
    "#...........",
    "##..........",
    "#W#.........",
    "#WW#........",
    "#WWW#.......",
    "#WWWW#......",
    "#WWWWW#.....",
    "#WWWWWW#....",
    "#WWWWWWW#...",
    "#WWWWWWWW#..",
    "#WWWWWWWWW#.",
    "#WWWWWW#####",
    "#WWW#WW#....",
    "#WW#.#WW#...",
    "#W#..#WW#...",
    "##....#WW#..",
    "#.....#WW#..",
    ".......##...",
)


def get_cursor_tip_position() -> tuple[int, int, bool] | None:
    """Query the true global pointer tip coordinates ``(x, y, visible)`` via ``GetCursorInfo``.

    Unlike ``get_cursor_position_and_hotspot()`` (which subtracts the active system
    cursor's ``(xHotspot, yHotspot)`` to compute the system cursor bitmap's top-left
    origin), this returns ``ptScreenPos`` directly so a ``(0, 0)``-anchored sprite
    such as ``composite_cursor()`` lands its arrow tip dead-on the active pointer
    position regardless of cursor shape (arrow, I-beam, crosshair, hand).
    Returns ``None`` if unavailable (e.g. non-Windows).
    """
    user32 = _get_user32()
    if user32 is None:
        return None

    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(ci)):
        return None

    cx = int(ci.ptScreenPos.x)
    cy = int(ci.ptScreenPos.y)
    return (cx, cy, bool(ci.flags & CURSOR_SHOWING))


def get_cursor_position_and_hotspot() -> tuple[int, int, bool] | None:
    """Query system cursor bitmap top-left origin adjusted by icon hotspot via ``GetCursorInfo``.

    Returns ``(x - xHotspot, y - yHotspot, visible)`` — the screen-space origin of
    the active Windows cursor bitmap — or ``None`` if unavailable. Always deletes
    ``hbmMask`` and ``hbmColor`` returned by ``GetIconInfo`` in a ``finally:`` block
    to prevent GDI handle exhaustion.

    For software sprites anchored at hotspot ``(0, 0)`` (like ``composite_cursor()``),
    use ``get_cursor_tip_position()`` so the rendered arrow tip lands dead-on ``(x, y)``.
    """
    user32 = _get_user32()
    gdi32 = _get_gdi32()
    if user32 is None:
        return None

    ci = CURSORINFO()
    ci.cbSize = ctypes.sizeof(CURSORINFO)
    if not user32.GetCursorInfo(ctypes.byref(ci)):
        return None

    cx = int(ci.ptScreenPos.x)
    cy = int(ci.ptScreenPos.y)
    if not (ci.flags & CURSOR_SHOWING):
        return (cx, cy, False)

    hx, hy = 0, 0
    if ci.hCursor:
        ii = ICONINFO()
        try:
            if user32.GetIconInfo(ci.hCursor, ctypes.byref(ii)):
                hx = int(ii.xHotspot)
                hy = int(ii.yHotspot)
        finally:
            if gdi32 is not None:
                if ii.hbmMask:
                    gdi32.DeleteObject(ii.hbmMask)
                if ii.hbmColor:
                    gdi32.DeleteObject(ii.hbmColor)
    return (cx - hx, cy - hy, True)


def composite_cursor(
    img: Any,
    cursor_x: int,
    cursor_y: int,
    origin_x: int = 0,
    origin_y: int = 0,
    scale_x: float = 1.0,
    scale_y: float = 1.0,
) -> Any:
    """Bake a crisp white/black-outlined cursor pointer onto a copy of ``img``.

    Returns an unmodified copy of ``img`` when the mapped cursor falls completely
    outside image bounds. Never mutates ``img`` in-place.
    """
    out = img.copy()
    px = int(round((cursor_x - origin_x) * scale_x))
    py = int(round((cursor_y - origin_y) * scale_y))
    sprite_h = len(_CURSOR_SPRITE)
    sprite_w = len(_CURSOR_SPRITE[0])

    if px >= out.width or py >= out.height or px + sprite_w <= 0 or py + sprite_h <= 0:
        return out

    mode = getattr(out, "mode", "RGB")
    if mode == "RGBA":
        black: Any = (0, 0, 0, 255)
        white: Any = (255, 255, 255, 255)
    elif mode == "L":
        black = 0
        white = 255
    else:
        black = (0, 0, 0)
        white = (255, 255, 255)

    for dy, row in enumerate(_CURSOR_SPRITE):
        y = py + dy
        if not (0 <= y < out.height):
            continue
        for dx, ch in enumerate(row):
            if ch == ".":
                continue
            x = px + dx
            if not (0 <= x < out.width):
                continue
            out.putpixel((x, y), black if ch == "#" else white)
    return out


# ===========================================================================
# 6. DisplayFrameFence (Thread-Safe Staleness & Freshness Guard)
# ===========================================================================


@dataclass(frozen=True)
class FrameStamp:
    """Immutable metadata record for a captured display frame."""

    seq: int
    captured_at: float
    rect: tuple[int, int, int, int]
    hwnd: int
    title: str
    pixel_hash: str
    backend: str


class DisplayFrameFence:
    """Thread-safe freshness fence detecting stale, expired, or window/rect-shifted frames."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._seq = 0
        self._latest: FrameStamp | None = None

    def record(
        self,
        rect: tuple[int, int, int, int],
        hwnd: int = 0,
        title: str = "",
        jpeg_bytes: bytes = b"",
        backend: str = "gdi_bitblt",
        now: float | None = None,
    ) -> FrameStamp:
        ts = time.monotonic() if now is None else float(now)
        pixel_hash = hashlib.blake2b(jpeg_bytes, digest_size=8).hexdigest() if jpeg_bytes else ""
        clean_rect = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
        with self._lock:
            self._seq += 1
            stamp = FrameStamp(
                seq=self._seq,
                captured_at=ts,
                rect=clean_rect,
                hwnd=int(hwnd),
                title=str(title),
                pixel_hash=pixel_hash,
                backend=str(backend),
            )
            self._latest = stamp
            return stamp

    def latest(self) -> FrameStamp | None:
        with self._lock:
            return self._latest

    def reset(self) -> None:
        with self._lock:
            self._latest = None

    def is_stale(
        self,
        *,
        max_age_s: float = 2.0,
        current_hwnd: int | None = None,
        current_rect: tuple[int, int, int, int] | None = None,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Return ``(True, reason)`` if the latest frame is missing, expired, or mismatched."""
        with self._lock:
            stamp = self._latest
        if stamp is None:
            return (True, "no_frame")
        ts = time.monotonic() if now is None else float(now)
        age = ts - stamp.captured_at
        if age < 0:
            return (True, "clock_skew")
        if age > max_age_s:
            return (True, f"expired:{age:.3f}s>{max_age_s:.3f}s")
        if current_hwnd is not None and int(current_hwnd) != stamp.hwnd:
            return (True, f"hwnd_changed:{stamp.hwnd}->{int(current_hwnd)}")
        if current_rect is not None:
            cur_r = (int(current_rect[0]), int(current_rect[1]), int(current_rect[2]), int(current_rect[3]))
            if cur_r != stamp.rect:
                return (True, f"rect_changed:{stamp.rect}->{cur_r}")
        return (False, "fresh")


# ===========================================================================
# 7. UIPI Integrity-Level Pre-Check
# ===========================================================================


@dataclass(frozen=True)
class UIPIStatus:
    """Result of Windows UIPI integrity/uiAccess pre-check for a target window."""

    blocked: bool
    target_elevated: bool
    self_integrity_rid: int
    target_integrity_rid: int
    target_ui_access: bool
    reason: str


def evaluate_uipi(
    self_rid: int,
    target_rid: int,
    *,
    self_ui_access: bool = False,
    target_ui_access: bool = False,
    target_elevated: bool = False,
    access_denied: bool = False,
) -> UIPIStatus:
    """Pure UIPI policy evaluator matching Windows User Interface Privilege Isolation rules.

    Input injection is blocked if:
    - ``access_denied`` (process/token open denied with ``ERROR_ACCESS_DENIED``), OR
    - ``target_rid > self_rid`` — EXCEPT when ``self_ui_access=True`` with
      ``self_rid >= SECURITY_MANDATORY_MEDIUM_RID`` and
      ``target_rid <= SECURITY_MANDATORY_HIGH_RID`` (Windows signed uiAccess rule), OR
    - ``target_rid == self_rid`` and ``target_ui_access`` and not ``self_ui_access``.
    """
    s_rid = int(self_rid)
    t_rid = int(target_rid)
    s_ui = bool(self_ui_access)
    t_ui = bool(target_ui_access)
    t_elev = bool(target_elevated or access_denied or t_rid >= SECURITY_MANDATORY_HIGH_RID)
    if access_denied:
        blocked = True
    elif s_ui and s_rid >= SECURITY_MANDATORY_MEDIUM_RID and t_rid <= SECURITY_MANDATORY_HIGH_RID:
        blocked = False
    else:
        blocked = bool((t_rid > s_rid) or (t_rid == s_rid and t_ui and not s_ui))
    return UIPIStatus(
        blocked=blocked,
        target_elevated=t_elev,
        self_integrity_rid=s_rid,
        target_integrity_rid=t_rid,
        target_ui_access=t_ui,
        reason=UIPI_BLOCKED_MESSAGE if blocked else "",
    )


def hwnd_at_point(x: int, y: int) -> int:
    """Return the top-level root HWND under physical screen coordinates ``(x, y)``.

    Uses ``user32!WindowFromPoint`` followed by ``user32!GetAncestor(hwnd, GA_ROOT)``.
    Returns ``0`` on non-Windows or if no window exists at ``(x, y)``.
    """
    user32 = _get_user32()
    if user32 is None:
        return 0
    try:
        pt = POINT(int(x), int(y))
        hwnd = int(user32.WindowFromPoint(pt) or 0)
        if not hwnd:
            return 0
        root = int(user32.GetAncestor(hwnd, GA_ROOT) or 0)
        return root or hwnd
    except Exception:
        return 0


def _query_token_security(
    kernel32: Any,
    advapi32: Any,
    pid: int | None,
) -> tuple[int, bool, bool, bool]:
    """Query ``(integrity_rid, ui_access, is_elevated, access_denied)`` for ``pid`` or current process."""
    hproc = 0
    close_proc = False
    htoken = HANDLE(0)
    try:
        if pid is None:
            hproc = kernel32.GetCurrentProcess()
        else:
            hproc = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, 0, int(pid))
            close_proc = bool(hproc)
            if not hproc:
                err = _get_last_error()
                if err == ERROR_ACCESS_DENIED:
                    return (SECURITY_MANDATORY_HIGH_RID, False, True, True)
                return (SECURITY_MANDATORY_MEDIUM_RID, False, False, False)

        if not advapi32.OpenProcessToken(hproc, TOKEN_QUERY, ctypes.byref(htoken)):
            err = _get_last_error()
            if err == ERROR_ACCESS_DENIED:
                return (SECURITY_MANDATORY_HIGH_RID, False, True, True)
            return (SECURITY_MANDATORY_MEDIUM_RID, False, False, False)

        tok_h = htoken.value
        # 1. Integrity Level (TokenIntegrityLevel = 25)
        rid = SECURITY_MANDATORY_MEDIUM_RID
        needed = DWORD(0)
        advapi32.GetTokenInformation(tok_h, TokenIntegrityLevel, None, 0, ctypes.byref(needed))
        if needed.value > 0:
            buf = ctypes.create_string_buffer(needed.value)
            ret_len = DWORD(0)
            if advapi32.GetTokenInformation(tok_h, TokenIntegrityLevel, buf, needed.value, ctypes.byref(ret_len)):
                label_ptr = ctypes.cast(buf, ctypes.POINTER(TOKEN_MANDATORY_LABEL))
                sid_ptr = label_ptr.contents.Label.Sid
                if sid_ptr:
                    cnt_ptr = advapi32.GetSidSubAuthorityCount(sid_ptr)
                    if cnt_ptr:
                        sub_count = int(cnt_ptr.contents.value)
                        if sub_count > 0:
                            rid_ptr = advapi32.GetSidSubAuthority(sid_ptr, sub_count - 1)
                            if rid_ptr:
                                rid = int(rid_ptr.contents.value)

        # 2. UIAccess (TokenUIAccess = 26)
        ui_val = DWORD(0)
        ret_len = DWORD(0)
        ui_access = False
        if advapi32.GetTokenInformation(
            tok_h,
            TokenUIAccess,
            ctypes.byref(ui_val),
            ctypes.sizeof(ui_val),
            ctypes.byref(ret_len),
        ):
            ui_access = bool(ui_val.value)

        # 3. Elevation (TokenElevation = 20)
        elev = TOKEN_ELEVATION()
        ret_len = DWORD(0)
        is_elevated = rid >= SECURITY_MANDATORY_HIGH_RID
        if advapi32.GetTokenInformation(
            tok_h,
            TokenElevation,
            ctypes.byref(elev),
            ctypes.sizeof(elev),
            ctypes.byref(ret_len),
        ):
            is_elevated = bool(elev.TokenIsElevated)

        return (rid, ui_access, is_elevated, False)
    finally:
        if htoken.value:
            kernel32.CloseHandle(htoken.value)
        if close_proc and hproc:
            kernel32.CloseHandle(hproc)


def check_uipi_access(hwnd: int) -> UIPIStatus:
    """Check whether Windows UIPI blocks input injection into ``hwnd``.

    Safe cross-platform: returns an unblocked Medium-integrity ``UIPIStatus``
    when Win32 DLLs are unavailable.
    """
    default_ok = UIPIStatus(
        blocked=False,
        target_elevated=False,
        self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_ui_access=False,
        reason="",
    )
    if not hwnd:
        return default_ok

    user32 = _get_user32()
    kernel32 = _get_kernel32()
    advapi32 = _get_advapi32()
    if user32 is None or kernel32 is None or advapi32 is None:
        return default_ok

    pid_dw = DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
    target_pid = int(pid_dw.value)
    if target_pid == 0:
        return default_ok

    self_rid, self_ui, _self_elev, _self_denied = _query_token_security(kernel32, advapi32, None)
    if target_pid == os.getpid():
        return evaluate_uipi(
            self_rid,
            self_rid,
            self_ui_access=self_ui,
            target_ui_access=self_ui,
            target_elevated=self_rid >= SECURITY_MANDATORY_HIGH_RID,
            access_denied=False,
        )

    target_rid, target_ui, target_elev, access_denied = _query_token_security(kernel32, advapi32, target_pid)
    return evaluate_uipi(
        self_rid,
        target_rid,
        self_ui_access=self_ui,
        target_ui_access=target_ui,
        target_elevated=target_elev,
        access_denied=access_denied,
    )


__all__ = [
    "BI_RGB",
    "BITMAPINFO",
    "BITMAPINFOHEADER",
    "CAPTUREBLT",
    "CURSORINFO",
    "CURSOR_SHOWING",
    "CaptureBackendError",
    "CaptureResult",
    "D3D11_CPU_ACCESS_READ",
    "D3D11_MAPPED_SUBRESOURCE",
    "D3D11_MAP_READ",
    "D3D11_SDK_VERSION",
    "D3D11_TEXTURE2D_DESC",
    "D3D11_USAGE_STAGING",
    "D3D_DRIVER_TYPE_UNKNOWN",
    "DIB_RGB_COLORS",
    "DWMWA_CLOAKED",
    "DWMWA_EXTENDED_FRAME_BOUNDS",
    "DXGI_ERROR_ACCESS_LOST",
    "DXGI_ERROR_NOT_FOUND",
    "DXGI_ERROR_SESSION_DISCONNECTED",
    "DXGI_ERROR_UNSUPPORTED",
    "DXGI_ERROR_WAIT_TIMEOUT",
    "DXGI_FORMAT_B8G8R8A8_UNORM",
    "DXGI_OUTDUPL_FRAME_INFO",
    "DXGI_OUTDUPL_POINTER_POSITION",
    "DXGI_OUTPUT_DESC",
    "DXGI_SAMPLE_DESC",
    "DisplayFrameFence",
    "ERROR_ACCESS_DENIED",
    "E_ACCESSDENIED",
    "FrameStamp",
    "GA_ROOT",
    "GUID",
    "ICONINFO",
    "IID_ID3D11Texture2D",
    "IID_IDXGIAdapter",
    "IID_IDXGIAdapter1",
    "IID_IDXGIDevice",
    "IID_IDXGIFactory1",
    "IID_IDXGIOutput",
    "IID_IDXGIOutput1",
    "IID_IDXGIOutputDuplication",
    "MDT_EFFECTIVE_DPI",
    "MONITORINFOEXW",
    "MONITORINFOF_PRIMARY",
    "MONITOR_DEFAULTTONEAREST",
    "MONITOR_DEFAULTTONULL",
    "MONITOR_DEFAULTTOPRIMARY",
    "MonitorInfo",
    "MultiMonitorCapturer",
    "POINT",
    "PROCESS_QUERY_LIMITED_INFORMATION",
    "PW_CLIENTONLY",
    "PW_RENDERFULLCONTENT",
    "RECT",
    "RGBQUAD",
    "SECURITY_MANDATORY_HIGH_RID",
    "SECURITY_MANDATORY_LOW_RID",
    "SECURITY_MANDATORY_MEDIUM_PLUS_RID",
    "SECURITY_MANDATORY_MEDIUM_RID",
    "SECURITY_MANDATORY_PROTECTED_PROCESS_RID",
    "SECURITY_MANDATORY_SYSTEM_RID",
    "SECURITY_MANDATORY_UNTRUSTED_RID",
    "SID_AND_ATTRIBUTES",
    "SRCCOPY",
    "S_OK",
    "TOKEN_ELEVATION",
    "TOKEN_MANDATORY_LABEL",
    "TOKEN_QUERY",
    "TokenElevation",
    "TokenIntegrityLevel",
    "TokenUIAccess",
    "UIPIStatus",
    "UIPI_BLOCKED_MESSAGE",
    "VTABLE_ID3D11DEVICECONTEXT_COPYRESOURCE",
    "VTABLE_ID3D11DEVICECONTEXT_MAP",
    "VTABLE_ID3D11DEVICECONTEXT_UNMAP",
    "VTABLE_ID3D11DEVICE_CREATETEXTURE2D",
    "VTABLE_ID3D11TEXTURE2D_GETDESC",
    "VTABLE_IDXGIADAPTER_ENUMOUTPUTS",
    "VTABLE_IDXGIDEVICE_GETADAPTER",
    "VTABLE_IDXGIFACTORY1_ENUMADAPTERS1",
    "VTABLE_IDXGIOUTPUT1_DUPLICATEOUTPUT",
    "VTABLE_IDXGIOUTPUTDUPLICATION_ACQUIRENEXTFRAME",
    "VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME",
    "VTABLE_IDXGIOUTPUT_GETDESC",
    "VTABLE_IUNKNOWN_ADDREF",
    "VTABLE_IUNKNOWN_QUERYINTERFACE",
    "VTABLE_IUNKNOWN_RELEASE",
    "check_uipi_access",
    "composite_cursor",
    "compute_dwm_crop",
    "dxgi_error_name",
    "enum_monitors",
    "evaluate_uipi",
    "get_cursor_position_and_hotspot",
    "get_cursor_tip_position",
    "get_extended_frame_bounds",
    "get_window_rect",
    "hwnd_at_point",
    "is_window_cloaked",
    "monitor_for_hwnd",
    "monitor_for_point",
    "monitor_for_rect",
]
