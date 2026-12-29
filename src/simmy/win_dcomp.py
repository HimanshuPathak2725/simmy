"""Pure-ctypes 144 FPS DirectComposition Ghost Cursor & Sparse Virtual Surface overlay.

Zero third-party native binaries (100% Windows 11 Smart App Control Enforce-mode
compatible): uses only Python stdlib ``ctypes`` plus ``simmy.win_wic.RawImage``.

Imports cleanly on Linux/macOS so all Win32/x64 ABI, OS build gating, ghost-cursor
kinematics, click-ripple rendering, mock-COM DirectComposition tree, VRAM ``Trim()``,
device-lost recovery, and frame-diffed GDI fallback tests run with 0 skips.

Architecture:
1. True OS build detection via ``ntdll!RtlGetVersion`` (never manifest-shimmed).
2. Cross-process click-through & capture-excluded window styles with build-gated
   ``WDA_EXCLUDEFROMCAPTURE`` (>= 19041) and ``DWMWA_USE_HOSTBACKDROPBRUSH`` (>= 22000).
3. Verified WinSDK COM GUIDs, ABI structs, and 0-based vtable slot indices for
   ``IDCompositionDevice``, ``IDCompositionTarget``, ``IDCompositionVisual``,
   ``IDCompositionSurface``, and ``IDCompositionVirtualSurface``.
4. 144 FPS Ghost Cursor ease-out cubic kinematics (zero redraws during glide —
   only ``SetOffsetX``/``SetOffsetY`` + ``Commit``), 72x72 click ripples, and a
   pre-rendered 24x24 Obsidian Simmy Bot sprite via ``RawImage``.
5. Sparse ``IDCompositionVirtualSurface`` with ``Trim(None, 0)`` idle VRAM release,
   device-lost detection, and strict reverse-order COM release.
6. Frame-diffed GDI fallback (``FrameDiffGDIFallback``) skipping identical frames
   via SHA-256 content digests so Windows tooltips are never dismissed.
7. High-level ``DirectCompositionOverlay`` host with automatic degradation from
   ``"dcomp"`` -> ``"gdi_fallback"`` (recreating HWND without immutable
   ``WS_EX_NOREDIRECTIONBITMAP``) and clean ``"headless"`` operation on CI/Linux.
"""

from __future__ import annotations

import contextlib
import ctypes
import hashlib
import logging
import math
import queue
import struct
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from enum import IntEnum
from typing import Any

from .win_wic import GUID, RawImage

log = logging.getLogger("simmy.win_dcomp")

IS_WIN = sys.platform == "win32"

# ===========================================================================
# 1. OS Build Constants, Window Styles & DirectComposition / DXGI Constants
# ===========================================================================

# Windows build gates
WIN10_2004_BUILD = 19041
WIN11_21H2_BUILD = 22000

# DWM & Display Affinity attributes
DWMWA_USE_HOSTBACKDROPBRUSH = 17
WDA_NONE = 0x00000000
WDA_MONITOR = 0x00000001
WDA_EXCLUDEFROMCAPTURE = 0x00000011

# Layered window attributes
LWA_COLORKEY = 0x00000001
LWA_ALPHA = 0x00000002

# Win32 window styles
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_LAYERED = 0x00080000
WS_EX_NOREDIRECTIONBITMAP = 0x00200000
WS_EX_NOACTIVATE = 0x08000000

# Cross-process click-through overlay styles:
# WS_EX_NOREDIRECTIONBITMAP is immutable post-CreateWindowExW and breaks
# UpdateLayeredWindow, so GDI fallback strictly omits it and recreates the HWND.
OVERLAY_EX_STYLE_DCOMP = (
    WS_EX_NOREDIRECTIONBITMAP | WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW
)
OVERLAY_EX_STYLE_GDI = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW

# Win32 message & presentation constants
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_DISPLAYCHANGE = 0x007E
WM_APP = 0x8000
SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SWP_NOACTIVATE = 0x0010
SWP_NOMOVE = 0x0002
SWP_NOSIZE = 0x0001
SWP_NOZORDER = 0x0004
BI_RGB = 0
DIB_RGB_COLORS = 0
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
ULW_ALPHA = 0x00000002
PM_REMOVE = 0x0001
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

DCOMP_OVERLAY_CLASS_NAME = "SimmyDCompOverlayWindow"
GDI_OVERLAY_CLASS_NAME = "SimmyGDIOverlayWindow"

# D3D11 / DXGI / DirectComposition constants & HRESULTs
D3D_DRIVER_TYPE_HARDWARE = 1
D3D_DRIVER_TYPE_WARP = 5
D3D11_SDK_VERSION = 7
D3D11_CREATE_DEVICE_BGRA_SUPPORT = 0x20
DXGI_FORMAT_B8G8R8A8_UNORM = 87
DXGI_ALPHA_MODE_PREMULTIPLIED = 1

S_OK = 0
E_FAIL = -2147467259  # 0x80004005
DXGI_ERROR_DEVICE_REMOVED = -2005270523  # 0x887A0005
DXGI_ERROR_DEVICE_RESET = -2005270521  # 0x887A0007
D2DERR_RECREATE_TARGET = -2003238900  # 0x8899000C

DEVICE_LOST_HRESULTS: frozenset[int] = frozenset(
    {
        DXGI_ERROR_DEVICE_REMOVED,
        DXGI_ERROR_DEVICE_RESET,
        D2DERR_RECREATE_TARGET,
    }
)

# Ghost cursor & click ripple constants
CURSOR_SPRITE_SIZE = 24
GLIDE_MIN_MS = 110.0
GLIDE_MAX_MS = 260.0
GLIDE_BASE_MS = 90.0
GLIDE_MS_PER_PX = 0.18

RIPPLE_START_RADIUS = 8.0
RIPPLE_END_RADIUS = 32.0
RIPPLE_MAX_ALPHA = 220
RIPPLE_DURATION_MS = 220.0
RIPPLE_DIRTY_SIZE = 72


# ===========================================================================
# 2. Cross-Platform Win32 / DirectComposition / Direct2D ABI Structs
# ===========================================================================
# Natural MSVC alignment on every structure — NEVER set `_pack_ = 1`.


class RTL_OSVERSIONINFOW(ctypes.Structure):
    """276-byte NT ``RTL_OSVERSIONINFOW`` structure (identical on Linux & Windows).

    Uses ``c_uint16 * 128`` instead of ``c_wchar * 128`` so ``sizeof`` is exactly
    276 bytes on both Linux (4-byte ``wchar_t``) and Windows (2-byte ``WCHAR``).
    """

    _fields_ = [
        ("dwOSVersionInfoSize", ctypes.c_uint32),
        ("dwMajorVersion", ctypes.c_uint32),
        ("dwMinorVersion", ctypes.c_uint32),
        ("dwBuildNumber", ctypes.c_uint32),
        ("dwPlatformId", ctypes.c_uint32),
        ("szCSDVersion", ctypes.c_uint16 * 128),
    ]

    def csd_version(self) -> str:
        raw = struct.pack("<128H", *self.szCSDVersion)
        return raw.decode("utf-16-le", errors="ignore").split("\x00", 1)[0]


class RTL_OSVERSIONINFOEXW(ctypes.Structure):
    """284-byte NT ``RTL_OSVERSIONINFOEXW`` structure (identical on Linux & Windows).

    Extends ``RTL_OSVERSIONINFOW`` with service pack, suite mask, and product type
    fields matching Microsoft's ``wdm.h`` / ``winnt.h`` layout.
    """

    _fields_ = [
        ("dwOSVersionInfoSize", ctypes.c_uint32),
        ("dwMajorVersion", ctypes.c_uint32),
        ("dwMinorVersion", ctypes.c_uint32),
        ("dwBuildNumber", ctypes.c_uint32),
        ("dwPlatformId", ctypes.c_uint32),
        ("szCSDVersion", ctypes.c_uint16 * 128),
        ("wServicePackMajor", ctypes.c_uint16),
        ("wServicePackMinor", ctypes.c_uint16),
        ("wSuiteMask", ctypes.c_uint16),
        ("wProductType", ctypes.c_ubyte),
        ("wReserved", ctypes.c_ubyte),
    ]

    def csd_version(self) -> str:
        raw = struct.pack("<128H", *self.szCSDVersion)
        return raw.decode("utf-16-le", errors="ignore").split("\x00", 1)[0]


class RECT(ctypes.Structure):
    """16-byte Win32 RECT structure."""

    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class POINT(ctypes.Structure):
    """8-byte Win32 POINT structure."""

    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
    ]


class SIZE(ctypes.Structure):
    """8-byte Win32 SIZE structure."""

    _fields_ = [
        ("cx", ctypes.c_int32),
        ("cy", ctypes.c_int32),
    ]


class D2D1_RECT_F(ctypes.Structure):
    """16-byte Direct2D D2D1_RECT_F structure."""

    _fields_ = [
        ("left", ctypes.c_float),
        ("top", ctypes.c_float),
        ("right", ctypes.c_float),
        ("bottom", ctypes.c_float),
    ]


class D2D1_COLOR_F(ctypes.Structure):
    """16-byte Direct2D D2D1_COLOR_F structure."""

    _fields_ = [
        ("r", ctypes.c_float),
        ("g", ctypes.c_float),
        ("b", ctypes.c_float),
        ("a", ctypes.c_float),
    ]


class D2D1_MATRIX_3X2_F(ctypes.Structure):
    """24-byte Direct2D D2D1_MATRIX_3X2_F affine transform matrix."""

    _fields_ = [
        ("_11", ctypes.c_float),
        ("_12", ctypes.c_float),
        ("_21", ctypes.c_float),
        ("_22", ctypes.c_float),
        ("_31", ctypes.c_float),
        ("_32", ctypes.c_float),
    ]


class D3D11_BOX(ctypes.Structure):
    """24-byte Direct3D 11 subresource update box."""

    _fields_ = [
        ("left", ctypes.c_uint32),
        ("top", ctypes.c_uint32),
        ("front", ctypes.c_uint32),
        ("right", ctypes.c_uint32),
        ("bottom", ctypes.c_uint32),
        ("back", ctypes.c_uint32),
    ]


class BITMAPINFOHEADER(ctypes.Structure):
    """40-byte Win32 BITMAPINFOHEADER structure for top-down 32bpp DIBs."""

    _fields_ = [
        ("biSize", ctypes.c_uint32),
        ("biWidth", ctypes.c_int32),
        ("biHeight", ctypes.c_int32),
        ("biPlanes", ctypes.c_uint16),
        ("biBitCount", ctypes.c_uint16),
        ("biCompression", ctypes.c_uint32),
        ("biSizeImage", ctypes.c_uint32),
        ("biXPelsPerMeter", ctypes.c_int32),
        ("biYPelsPerMeter", ctypes.c_int32),
        ("biClrUsed", ctypes.c_uint32),
        ("biClrImportant", ctypes.c_uint32),
    ]


class RGBQUAD(ctypes.Structure):
    """4-byte Win32 RGBQUAD structure."""

    _fields_ = [
        ("rgbBlue", ctypes.c_ubyte),
        ("rgbGreen", ctypes.c_ubyte),
        ("rgbRed", ctypes.c_ubyte),
        ("rgbReserved", ctypes.c_ubyte),
    ]


class BITMAPINFO(ctypes.Structure):
    """44-byte Win32 BITMAPINFO structure."""

    _fields_ = [
        ("bmiHeader", BITMAPINFOHEADER),
        ("bmiColors", RGBQUAD * 1),
    ]


class BLENDFUNCTION(ctypes.Structure):
    """4-byte Win32 BLENDFUNCTION structure for UpdateLayeredWindow."""

    _fields_ = [
        ("BlendOp", ctypes.c_ubyte),
        ("BlendFlags", ctypes.c_ubyte),
        ("SourceConstantAlpha", ctypes.c_ubyte),
        ("AlphaFormat", ctypes.c_ubyte),
    ]


# ===========================================================================
# 3. Official WinSDK COM GUIDs & 0-Based Vtable Slot Indices
# ===========================================================================

IID_IDXGIDevice = GUID.from_string("{54ec77fa-1377-44e6-8c32-88fd5f44c84c}")
IID_IDCompositionDevice = GUID.from_string("{c37ea93a-e7aa-450d-b16f-9746cb0407f3}")
IID_IDCompositionDesktopDevice = GUID.from_string("{5f4633fe-1e08-4cb8-8c75-ce24333f5602}")
IID_IDCompositionTarget = GUID.from_string("{eacdd04c-117e-4e17-88f4-d1b12b0e3d89}")
IID_IDCompositionVisual = GUID.from_string("{4d93059d-097b-4651-9a60-f0f25116e2f3}")
IID_IDCompositionSurface = GUID.from_string("{bb8a4953-2c99-4f5a-96f5-4819027fa3ac}")
IID_IDCompositionVirtualSurface = GUID.from_string("{ae471c51-5f53-4a24-8d3e-d0c39c30b3f0}")
IID_ID2D1DeviceContext = GUID.from_string("{e8f7fe7a-191c-466d-ad95-975678bda998}")
IID_IDXGISurface = GUID.from_string("{cafcb56c-6ac3-4889-bf47-9e23bbd260ec}")
IID_ID3D11Texture2D = GUID.from_string("{6f15aaf2-d208-4e89-9ab4-489535d34f9c}")

# IUnknown
VTABLE_IUNKNOWN_QUERYINTERFACE = 0
VTABLE_IUNKNOWN_ADDREF = 1
VTABLE_IUNKNOWN_RELEASE = 2

# IDCompositionDevice (inherits IUnknown 0..2; verified against WinSDK dcomp.h)
VTABLE_DCOMP_DEVICE_COMMIT = 3
VTABLE_DCOMP_DEVICE_WAIT_FOR_COMMIT_COMPLETION = 4
VTABLE_DCOMP_DEVICE_GET_FRAME_STATISTICS = 5
VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND = 6
VTABLE_DCOMP_DEVICE_CREATE_VISUAL = 7
VTABLE_DCOMP_DEVICE_CREATE_SURFACE = 8
VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE = 9
VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HANDLE = 10
VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HWND = 11
VTABLE_DCOMP_DEVICE_CREATE_TRANSLATE_TRANSFORM = 12
VTABLE_DCOMP_DEVICE_CREATE_SCALE_TRANSFORM = 13
VTABLE_DCOMP_DEVICE_CREATE_ANIMATION = 25

# IDCompositionTarget (inherits IUnknown 0..2)
VTABLE_DCOMP_TARGET_SET_ROOT = 3

# IDCompositionVisual (inherits IUnknown 0..2; MSVC reverses overloaded methods)
VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT = 4
VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT = 6
VTABLE_DCOMP_VISUAL_SET_CONTENT = 15
VTABLE_DCOMP_VISUAL_ADD_VISUAL = 16
VTABLE_DCOMP_VISUAL_REMOVE_VISUAL = 17
VTABLE_DCOMP_VISUAL_REMOVE_ALL_VISUALS = 18

# IDCompositionSurface (inherits IUnknown 0..2; methods 3..7 including Scroll)
VTABLE_DCOMP_SURFACE_BEGIN_DRAW = 3
VTABLE_DCOMP_SURFACE_END_DRAW = 4
VTABLE_DCOMP_SURFACE_SUSPEND_DRAW = 5
VTABLE_DCOMP_SURFACE_RESUME_DRAW = 6
VTABLE_DCOMP_SURFACE_SCROLL = 7

# IDCompositionVirtualSurface (inherits IDCompositionSurface 0..7)
VTABLE_DCOMP_VIRTUAL_SURFACE_RESIZE = 8
VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM = 9

# ID3D11DeviceContext::UpdateSubresource (verified against d3d11.h)
VTABLE_D3D11_CONTEXT_UPDATE_SUBRESOURCE = 48


class IDCompositionDeviceVTable(IntEnum):
    """0-based COM vtable slot indices for ``IDCompositionDevice``."""

    QueryInterface = VTABLE_IUNKNOWN_QUERYINTERFACE
    AddRef = VTABLE_IUNKNOWN_ADDREF
    Release = VTABLE_IUNKNOWN_RELEASE
    Commit = VTABLE_DCOMP_DEVICE_COMMIT
    WaitForCommitCompletion = VTABLE_DCOMP_DEVICE_WAIT_FOR_COMMIT_COMPLETION
    GetFrameStatistics = VTABLE_DCOMP_DEVICE_GET_FRAME_STATISTICS
    CreateTargetForHwnd = VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND
    CreateVisual = VTABLE_DCOMP_DEVICE_CREATE_VISUAL
    CreateSurface = VTABLE_DCOMP_DEVICE_CREATE_SURFACE
    CreateVirtualSurface = VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE
    CreateSurfaceFromHandle = VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HANDLE
    CreateSurfaceFromHwnd = VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HWND
    CreateTranslateTransform = VTABLE_DCOMP_DEVICE_CREATE_TRANSLATE_TRANSFORM
    CreateScaleTransform = VTABLE_DCOMP_DEVICE_CREATE_SCALE_TRANSFORM
    CreateAnimation = VTABLE_DCOMP_DEVICE_CREATE_ANIMATION


class IDCompositionTargetVTable(IntEnum):
    """0-based COM vtable slot indices for ``IDCompositionTarget``."""

    QueryInterface = VTABLE_IUNKNOWN_QUERYINTERFACE
    AddRef = VTABLE_IUNKNOWN_ADDREF
    Release = VTABLE_IUNKNOWN_RELEASE
    SetRoot = VTABLE_DCOMP_TARGET_SET_ROOT


class IDCompositionVisualVTable(IntEnum):
    """0-based COM vtable slot indices for ``IDCompositionVisual``."""

    QueryInterface = VTABLE_IUNKNOWN_QUERYINTERFACE
    AddRef = VTABLE_IUNKNOWN_ADDREF
    Release = VTABLE_IUNKNOWN_RELEASE
    SetOffsetX_Float = VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT
    SetOffsetY_Float = VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT
    SetContent = VTABLE_DCOMP_VISUAL_SET_CONTENT
    AddVisual = VTABLE_DCOMP_VISUAL_ADD_VISUAL
    RemoveVisual = VTABLE_DCOMP_VISUAL_REMOVE_VISUAL
    RemoveAllVisuals = VTABLE_DCOMP_VISUAL_REMOVE_ALL_VISUALS


class IDCompositionSurfaceVTable(IntEnum):
    """0-based COM vtable slot indices for ``IDCompositionSurface``."""

    QueryInterface = VTABLE_IUNKNOWN_QUERYINTERFACE
    AddRef = VTABLE_IUNKNOWN_ADDREF
    Release = VTABLE_IUNKNOWN_RELEASE
    BeginDraw = VTABLE_DCOMP_SURFACE_BEGIN_DRAW
    EndDraw = VTABLE_DCOMP_SURFACE_END_DRAW
    SuspendDraw = VTABLE_DCOMP_SURFACE_SUSPEND_DRAW
    ResumeDraw = VTABLE_DCOMP_SURFACE_RESUME_DRAW
    Scroll = VTABLE_DCOMP_SURFACE_SCROLL


class IDCompositionVirtualSurfaceVTable(IntEnum):
    """0-based COM vtable slot indices for ``IDCompositionVirtualSurface``."""

    QueryInterface = VTABLE_IUNKNOWN_QUERYINTERFACE
    AddRef = VTABLE_IUNKNOWN_ADDREF
    Release = VTABLE_IUNKNOWN_RELEASE
    BeginDraw = VTABLE_DCOMP_SURFACE_BEGIN_DRAW
    EndDraw = VTABLE_DCOMP_SURFACE_END_DRAW
    SuspendDraw = VTABLE_DCOMP_SURFACE_SUSPEND_DRAW
    ResumeDraw = VTABLE_DCOMP_SURFACE_RESUME_DRAW
    Scroll = VTABLE_DCOMP_SURFACE_SCROLL
    Resize = VTABLE_DCOMP_VIRTUAL_SURFACE_RESIZE
    Trim = VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM


# ===========================================================================
# 4. OS Build Detection via ntdll!RtlGetVersion & Window Attribute Gating
# ===========================================================================


@dataclass(frozen=True)
class WindowsVersion:
    """True Windows kernel version queried via ``ntdll!RtlGetVersion``."""

    major: int
    minor: int
    build: int


def _configure_ntdll(dll: Any) -> Any:
    dll.RtlGetVersion.argtypes = [ctypes.POINTER(RTL_OSVERSIONINFOW)]
    dll.RtlGetVersion.restype = ctypes.c_int32
    return dll


def _configure_kernel32(dll: Any) -> Any:
    dll.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
    dll.GetModuleHandleW.restype = ctypes.c_void_p
    return dll


def _configure_user32(dll: Any) -> Any:
    dll.RegisterClassW.argtypes = [ctypes.c_void_p]
    dll.RegisterClassW.restype = ctypes.c_uint16
    dll.UnregisterClassW.argtypes = [ctypes.c_wchar_p, ctypes.c_void_p]
    dll.UnregisterClassW.restype = ctypes.c_int
    dll.CreateWindowExW.argtypes = [
        ctypes.c_uint32,
        ctypes.c_wchar_p,
        ctypes.c_wchar_p,
        ctypes.c_uint32,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_void_p,
    ]
    dll.CreateWindowExW.restype = ctypes.c_void_p
    dll.DefWindowProcW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_size_t,
        ctypes.c_ssize_t,
    ]
    dll.DefWindowProcW.restype = ctypes.c_ssize_t
    dll.DestroyWindow.argtypes = [ctypes.c_void_p]
    dll.DestroyWindow.restype = ctypes.c_int
    dll.PostMessageW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_size_t,
        ctypes.c_ssize_t,
    ]
    dll.PostMessageW.restype = ctypes.c_int
    dll.PostQuitMessage.argtypes = [ctypes.c_int]
    dll.PostQuitMessage.restype = None
    dll.PeekMessageW.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
    ]
    dll.PeekMessageW.restype = ctypes.c_int
    dll.TranslateMessage.argtypes = [ctypes.c_void_p]
    dll.TranslateMessage.restype = ctypes.c_int
    dll.DispatchMessageW.argtypes = [ctypes.c_void_p]
    dll.DispatchMessageW.restype = ctypes.c_ssize_t
    dll.SetLayeredWindowAttributes.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_ubyte,
        ctypes.c_uint32,
    ]
    dll.SetLayeredWindowAttributes.restype = ctypes.c_int
    dll.SetWindowDisplayAffinity.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    dll.SetWindowDisplayAffinity.restype = ctypes.c_int
    dll.GetDC.argtypes = [ctypes.c_void_p]
    dll.GetDC.restype = ctypes.c_void_p
    dll.ReleaseDC.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    dll.ReleaseDC.restype = ctypes.c_int
    dll.ShowWindow.argtypes = [ctypes.c_void_p, ctypes.c_int]
    dll.ShowWindow.restype = ctypes.c_int
    dll.SetWindowPos.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint32,
    ]
    dll.SetWindowPos.restype = ctypes.c_int
    dll.GetSystemMetrics.argtypes = [ctypes.c_int]
    dll.GetSystemMetrics.restype = ctypes.c_int
    dll.UpdateLayeredWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(POINT),
        ctypes.POINTER(SIZE),
        ctypes.c_void_p,
        ctypes.POINTER(POINT),
        ctypes.c_uint32,
        ctypes.POINTER(BLENDFUNCTION),
        ctypes.c_uint32,
    ]
    dll.UpdateLayeredWindow.restype = ctypes.c_int
    return dll


def _configure_gdi32(dll: Any) -> Any:
    dll.CreateCompatibleDC.argtypes = [ctypes.c_void_p]
    dll.CreateCompatibleDC.restype = ctypes.c_void_p
    dll.DeleteDC.argtypes = [ctypes.c_void_p]
    dll.DeleteDC.restype = ctypes.c_int
    dll.CreateDIBSection.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(BITMAPINFO),
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.c_uint32,
    ]
    dll.CreateDIBSection.restype = ctypes.c_void_p
    dll.SelectObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
    dll.SelectObject.restype = ctypes.c_void_p
    dll.DeleteObject.argtypes = [ctypes.c_void_p]
    dll.DeleteObject.restype = ctypes.c_int
    return dll


def _configure_d3d11(dll: Any) -> Any:
    dll.D3D11CreateDevice.argtypes = [
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    ]
    dll.D3D11CreateDevice.restype = ctypes.c_int32
    return dll


def _configure_dcomp(dll: Any) -> Any:
    dll.DCompositionCreateDevice.argtypes = [
        ctypes.c_void_p,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    ]
    dll.DCompositionCreateDevice.restype = ctypes.c_int32
    return dll


_DLL_CACHE: dict[str, Any] = {}
_DLL_LOCK = threading.Lock()


def _load_win_dll(name: str, configurator: Callable[[Any], Any] | None = None) -> Any:
    if sys.platform != "win32":
        return None
    cached = _DLL_CACHE.get(name)
    if cached is not None:
        return cached
    with _DLL_LOCK:
        cached = _DLL_CACHE.get(name)
        if cached is not None:
            return cached
        win_dll_cls = getattr(ctypes, "WinDLL", None)
        if win_dll_cls is None:
            return None
        try:
            dll = win_dll_cls(name, use_last_error=True)
        except OSError:
            return None
        if configurator is not None:
            configurator(dll)
        _DLL_CACHE[name] = dll
        return dll


def get_windows_version(*, ntdll: Any = None) -> WindowsVersion:
    """Query the true Windows kernel version via ``ntdll!RtlGetVersion``.

    Never calls manifest-shimmed legacy version APIs. Returns
    ``WindowsVersion(0, 0, 0)`` on non-Windows platforms when no mock ``ntdll``
    is supplied.
    """
    dll = ntdll if ntdll is not None else _load_win_dll("ntdll", _configure_ntdll)
    if dll is None:
        return WindowsVersion(0, 0, 0)
    info = RTL_OSVERSIONINFOW()
    info.dwOSVersionInfoSize = ctypes.sizeof(RTL_OSVERSIONINFOW)
    try:
        status = int(dll.RtlGetVersion(ctypes.byref(info)))
    except Exception:
        return WindowsVersion(0, 0, 0)
    if status != 0:
        return WindowsVersion(0, 0, 0)
    return WindowsVersion(
        major=int(info.dwMajorVersion),
        minor=int(info.dwMinorVersion),
        build=int(info.dwBuildNumber),
    )


def get_windows_build(*, ntdll: Any = None) -> int:
    """Return the true Windows OS build number via ``ntdll!RtlGetVersion``."""
    return get_windows_version(ntdll=ntdll).build


def supports_exclude_from_capture(build: int | None = None) -> bool:
    """Return True iff OS build >= 19041 (Win10 2004+).

    On older Windows 10 builds (< 19041), ``WDA_EXCLUDEFROMCAPTURE`` (0x11)
    degrades into a solid black box over the desktop!
    """
    b = get_windows_build() if build is None else int(build)
    return b >= WIN10_2004_BUILD


def supports_host_backdrop_brush(build: int | None = None) -> bool:
    """Return True iff OS build >= 22000 (Windows 11 ``DWMWA_USE_HOSTBACKDROPBRUSH``)."""
    b = get_windows_build() if build is None else int(build)
    return b >= WIN11_21H2_BUILD


def apply_overlay_window_attributes(
    hwnd: int,
    *,
    build: int | None = None,
    exclude_capture: bool = True,
    user32: Any = None,
    set_layered_alpha: bool = True,
) -> dict[str, bool]:
    """Configure cross-process click-through and build-gated capture exclusion on ``hwnd``.

    Calls ``SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA)`` (when
    ``set_layered_alpha=True``) and calls ``SetWindowDisplayAffinity(hwnd,
    WDA_EXCLUDEFROMCAPTURE)`` ONLY when ``exclude_capture`` is True AND
    ``supports_exclude_from_capture(build)`` holds (build >= 19041).
    """
    if not hwnd:
        return {"layered": False, "capture_excluded": False}
    u = user32 if user32 is not None else _load_win_dll("user32", _configure_user32)
    if u is None:
        return {"layered": False, "capture_excluded": False}

    layered_ok = False
    if set_layered_alpha:
        layered_ok = bool(u.SetLayeredWindowAttributes(hwnd, 0, 255, LWA_ALPHA))

    capture_excluded = False
    if exclude_capture and supports_exclude_from_capture(build):
        capture_excluded = bool(u.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE))

    return {"layered": layered_ok, "capture_excluded": capture_excluded}


# ===========================================================================
# 5. 144 FPS Ghost Cursor Math, Click Ripple & 24x24 Obsidian Sprite
# ===========================================================================


def clamp01(t: float) -> float:
    """Clamp ``t`` to ``[0.0, 1.0]``, treating non-finite values as ``0.0``."""
    v = float(t)
    if not math.isfinite(v) or v <= 0.0:
        return 0.0
    if v >= 1.0:
        return 1.0
    return v


def ease_out_cubic(t: float) -> float:
    """Deterministic ease-out cubic curve: ``1 - (1 - clamp01(t))^3``."""
    inv = 1.0 - clamp01(t)
    return 1.0 - inv * inv * inv


def glide_duration_ms(dist_px: float) -> float:
    """Compute Ghost Cursor glide duration in milliseconds clamped to ``[110, 260]``."""
    d = float(dist_px)
    if not math.isfinite(d) or d <= 0.0:
        return GLIDE_MIN_MS
    return max(GLIDE_MIN_MS, min(GLIDE_MAX_MS, GLIDE_BASE_MS + GLIDE_MS_PER_PX * d))


@dataclass
class GhostCursorState:
    """Zero-redraw 144 FPS Ghost Cursor kinematics.

    During a glide, only ``IDCompositionVisual::SetOffsetX`` / ``SetOffsetY``
    plus ``Commit()`` are called — zero surface pixel redraws.
    """

    x: float = 0.0
    y: float = 0.0
    start_x: float = 0.0
    start_y: float = 0.0
    target_x: float = 0.0
    target_y: float = 0.0
    start_t: float = 0.0
    duration_s: float = 0.0
    visible: bool = False
    label: str = ""

    def __post_init__(self) -> None:
        if (
            self.duration_s == 0.0
            and self.start_x == 0.0
            and self.start_y == 0.0
            and self.target_x == 0.0
            and self.target_y == 0.0
            and (self.x != 0.0 or self.y != 0.0)
        ):
            self.start_x = self.x
            self.start_y = self.y
            self.target_x = self.x
            self.target_y = self.y

    def move_to(
        self,
        x: float,
        y: float,
        now: float | None = None,
        *,
        label: str | None = None,
        instant: bool = False,
    ) -> None:
        """Retarget the Ghost Cursor to ``(x, y)`` with ease-out cubic glide."""
        t = time.monotonic() if now is None else float(now)
        nx = float(x)
        ny = float(y)
        if label is not None:
            self.label = str(label).strip()[:120]

        if instant:
            self.x = nx
            self.y = ny
            self.start_x = nx
            self.start_y = ny
            self.target_x = nx
            self.target_y = ny
            self.start_t = t
            self.duration_s = 0.0
            self.visible = True
            return

        cur_x, cur_y, _ = self.sample(t)
        self.start_x = cur_x
        self.start_y = cur_y
        self.target_x = nx
        self.target_y = ny
        self.x = cur_x
        self.y = cur_y
        self.start_t = t
        dist = math.hypot(nx - cur_x, ny - cur_y)
        self.duration_s = (glide_duration_ms(dist) / 1000.0) if dist > 1e-6 else 0.0
        self.visible = True

    def sample(self, now: float | None = None) -> tuple[float, float, bool]:
        """Return ``(x, y, still_moving)`` interpolated at timestamp ``now``."""
        t = time.monotonic() if now is None else float(now)
        if self.duration_s <= 0.0:
            self.x = self.target_x
            self.y = self.target_y
            return (self.x, self.y, False)

        elapsed = t - self.start_t
        if elapsed <= 0.0:
            self.x = self.start_x
            self.y = self.start_y
            return (self.x, self.y, True)

        if elapsed >= self.duration_s:
            self.x = self.target_x
            self.y = self.target_y
            return (self.x, self.y, False)

        e = ease_out_cubic(elapsed / self.duration_s)
        self.x = self.start_x + (self.target_x - self.start_x) * e
        self.y = self.start_y + (self.target_y - self.start_y) * e
        return (self.x, self.y, True)


@dataclass
class ClickRippleState:
    """Expanding click feedback ring (8 -> 32 px, alpha 220 -> 0 over 220 ms) in a 72x72 rect."""

    x: float
    y: float
    start_t: float = field(default_factory=time.monotonic)
    duration_s: float = RIPPLE_DURATION_MS / 1000.0
    dirty_size: int = RIPPLE_DIRTY_SIZE
    color: tuple[int, int, int] = (245, 245, 247)

    def dirty_rect(self) -> tuple[int, int, int, int]:
        """Return the tight ``(left, top, right, bottom)`` 72x72 update rectangle."""
        sz = max(2, int(self.dirty_size))
        half = sz // 2
        cx = int(round(self.x))
        cy = int(round(self.y))
        left = cx - half
        top = cy - half
        return (left, top, left + sz, top + sz)

    def sample(self, now: float | None = None) -> tuple[float, int, bool]:
        """Return ``(radius_px, alpha_0_255, active)`` at timestamp ``now``."""
        t = time.monotonic() if now is None else float(now)
        if self.duration_s <= 0.0:
            return (RIPPLE_END_RADIUS, 0, False)
        elapsed = t - self.start_t
        if elapsed >= self.duration_s:
            return (RIPPLE_END_RADIUS, 0, False)
        u = clamp01(elapsed / self.duration_s)
        e = ease_out_cubic(u)
        radius = RIPPLE_START_RADIUS + (RIPPLE_END_RADIUS - RIPPLE_START_RADIUS) * e
        alpha = int(round(RIPPLE_MAX_ALPHA * (1.0 - e)))
        return (radius, alpha, True)

    def is_active(self, now: float | None = None) -> bool:
        return self.sample(now)[2]

    def render_frame(self, now: float | None = None) -> RawImage:
        """Render this ripple frame into a tight ``dirty_size x dirty_size`` RGBA ``RawImage``."""
        sz = max(2, int(self.dirty_size))
        img = RawImage.new("RGBA", (sz, sz), (0, 0, 0, 0))
        radius, alpha, active = self.sample(now)
        if not active or alpha <= 0:
            return img
        cx = sz // 2
        cy = sz // 2
        r_px = max(1, min(cx - 2, int(round(radius))))
        halo_a = max(0, min(255, int(round(alpha * 0.65))))
        if halo_a > 0:
            img.draw_circle(cx, cy, r_px, (16, 16, 18, halo_a), fill=None, width=4)
        cr, cg, cb = self.color
        img.draw_circle(cx, cy, r_px, (cr, cg, cb, alpha), fill=None, width=2)
        return img


MOOD_PALETTES: dict[str, dict[str, tuple[int, int, int]]] = {
    "idle": {
        "accent": (226, 232, 244),
        "halo": (203, 213, 225),
        "core": (248, 250, 252),
        "rim": (242, 245, 250),
        "body": (16, 17, 23),
    },
    "listening": {
        "accent": (103, 232, 249),
        "halo": (129, 140, 248),
        "core": (224, 249, 255),
        "rim": (165, 243, 252),
        "body": (13, 20, 28),
    },
    "thinking": {
        "accent": (167, 139, 250),
        "halo": (196, 181, 253),
        "core": (237, 233, 254),
        "rim": (216, 180, 254),
        "body": (18, 15, 29),
    },
    "working": {
        "accent": (56, 189, 248),
        "halo": (125, 211, 252),
        "core": (240, 249, 255),
        "rim": (224, 242, 254),
        "body": (12, 18, 26),
    },
    "happy": {
        "accent": (52, 211, 153),
        "halo": (167, 243, 208),
        "core": (236, 253, 245),
        "rim": (167, 243, 208),
        "body": (12, 22, 20),
    },
    "approval": {
        "accent": (251, 191, 36),
        "halo": (253, 230, 138),
        "core": (255, 251, 235),
        "rim": (253, 224, 71),
        "body": (24, 19, 12),
    },
    "paused": {
        "accent": (148, 163, 184),
        "halo": (100, 116, 139),
        "core": (203, 213, 225),
        "rim": (148, 163, 184),
        "body": (18, 20, 25),
    },
    "error": {
        "accent": (251, 113, 133),
        "halo": (253, 164, 175),
        "core": (255, 241, 242),
        "rim": (253, 164, 175),
        "body": (26, 14, 18),
    },
}

_DEFAULT_MOOD_MORPH: dict[str, float] = {
    "idle": 0.0,
    "listening": 0.0,
    "thinking": 0.0,
    "working": 1.0,
    "happy": 0.0,
    "approval": 0.0,
    "paused": 0.0,
    "error": 0.0,
}

# Minimalist directional cursor vertices in normalized [0, 1] space
_CURSOR_P0: tuple[float, float] = (0.16, 0.12)
_CURSOR_P1: tuple[float, float] = (0.84, 0.49)
_CURSOR_P2: tuple[float, float] = (0.52, 0.55)
_CURSOR_P3: tuple[float, float] = (0.37, 0.86)
_CURSOR_EDGES: tuple[tuple[tuple[float, float], tuple[float, float]], ...] = (
    (_CURSOR_P0, _CURSOR_P1),
    (_CURSOR_P1, _CURSOR_P2),
    (_CURSOR_P2, _CURSOR_P3),
    (_CURSOR_P3, _CURSOR_P0),
)


def _normalize_mood_name(mood: str) -> str:
    m = str(mood or "idle").strip().lower()
    if m in MOOD_PALETTES:
        return m
    if m in ("busy", "acting", "running"):
        return "working"
    if m == "speaking":
        return "happy"
    if m in ("confirm", "waiting_approval"):
        return "approval"
    return "idle"


def _dist_to_segment(px: float, py: float, ax: float, ay: float, bx: float, by: float) -> float:
    dx = bx - ax
    dy = by - ay
    len_sq = dx * dx + dy * dy
    if len_sq <= 1e-12:
        return math.hypot(px - ax, py - ay)
    t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / len_sq))
    return math.hypot(px - (ax + t * dx), py - (ay + t * dy))


def _point_in_triangle(
    px: float,
    py: float,
    ax: float,
    ay: float,
    bx: float,
    by: float,
    cx: float,
    cy: float,
) -> bool:
    d1 = (px - bx) * (ay - by) - (ax - bx) * (py - by)
    d2 = (px - cx) * (by - cy) - (bx - cx) * (py - cy)
    d3 = (px - ax) * (cy - ay) - (cx - ax) * (py - ay)
    has_neg = (d1 < 0.0) or (d2 < 0.0) or (d3 < 0.0)
    has_pos = (d1 > 0.0) or (d2 > 0.0) or (d3 > 0.0)
    return not (has_neg and has_pos)


def _cursor_sdf(nx: float, ny: float) -> float:
    """Signed distance to the sleek micro-beveled minimalist cursor silhouette."""
    min_d = 1e9
    for (ax, ay), (bx, by) in _CURSOR_EDGES:
        d = _dist_to_segment(nx, ny, ax, ay, bx, by)
        if d < min_d:
            min_d = d
    inside = _point_in_triangle(
        nx,
        ny,
        _CURSOR_P0[0],
        _CURSOR_P0[1],
        _CURSOR_P1[0],
        _CURSOR_P1[1],
        _CURSOR_P2[0],
        _CURSOR_P2[1],
    ) or _point_in_triangle(
        nx,
        ny,
        _CURSOR_P0[0],
        _CURSOR_P0[1],
        _CURSOR_P2[0],
        _CURSOR_P2[1],
        _CURSOR_P3[0],
        _CURSOR_P3[1],
    )
    signed = -min_d if inside else min_d
    # Subtle micro-bevel corner radius (Apple / Linear crisp pointer)
    return signed - 0.022


def _lerp_rgb(c0: tuple[int, int, int], c1: tuple[int, int, int], t: float) -> tuple[float, float, float]:
    u = clamp01(t)
    inv = 1.0 - u
    return (c0[0] * inv + c1[0] * u, c0[1] * inv + c1[1] * u, c0[2] * inv + c1[2] * u)


def render_mood_cursor_sprite(
    mood: str = "working",
    *,
    morph: float = 1.0,
    size: int = 32,
) -> RawImage:
    """Render an anti-aliased Liquid-Glass mood-aware Dot <-> Cursor morph sprite.

    - ``morph = 0.0``: luminous floating Dot/Orb with specular highlight & mood halo ring.
    - ``morph = 1.0``: minimalist directional Cursor pointer with integrated glowing mood core.
    - ``0.0 < morph < 1.0``: smooth SDF geometric interpolation between Dot and Cursor.
    """
    sz = max(8, int(size))
    u = clamp01(morph)
    norm_mood = _normalize_mood_name(mood)
    pal = MOOD_PALETTES[norm_mood]
    accent_rgb = pal["accent"]
    halo_rgb = pal["halo"]
    core_rgb = pal["core"]
    rim_rgb = pal["rim"]
    body_rgb = pal["body"]

    img = RawImage.new("RGBA", (sz, sz), (0, 0, 0, 0))
    px_unit = 1.0 / float(sz)
    aa_w = 1.15 * px_unit

    # Integrated luminous mood core glides smoothly from orb center to cursor heart
    core_cx = 0.50 * (1.0 - u) + 0.42 * u
    core_cy = 0.50 * (1.0 - u) + 0.46 * u
    core_r = 0.125 * (1.0 - u) + 0.092 * u
    core_glow_r = core_r * 2.15

    # Specular highlight catchlight near top-left dome
    spec_cx = 0.39 * (1.0 - u) + 0.31 * u
    spec_cy = 0.36 * (1.0 - u) + 0.31 * u

    halo_width = 0.155 * (1.0 - 0.32 * u)
    is_muted = norm_mood == "paused"
    halo_strength = 0.42 if is_muted else 0.74
    core_strength = 0.68 if is_muted else 1.0

    for py in range(sz):
        ny = (py + 0.5) * px_unit
        for px in range(sz):
            nx = (px + 0.5) * px_unit

            d_orb = math.hypot(nx - 0.50, ny - 0.50) - 0.285
            d_cur = _cursor_sdf(nx, ny)
            d_shape = (1.0 - u) * d_orb + u * d_cur

            # Anti-aliased body coverage
            body_cov = clamp01(0.5 - d_shape / aa_w)

            # Outer luminous mood halo + delicate orbital ring in Dot mode
            halo_a = 0.0
            hr, hg, hb = float(halo_rgb[0]), float(halo_rgb[1]), float(halo_rgb[2])
            if d_shape > -aa_w and d_shape < halo_width:
                t_out = clamp01(max(0.0, d_shape) / halo_width)
                soft_falloff = (1.0 - t_out) * (1.0 - t_out)
                halo_a = soft_falloff * halo_strength * 0.58

                # Subtle concentric halo ring for the luminous Dot (fades as it morphs to Cursor)
                dot_weight = 1.0 - u
                if dot_weight > 0.05 and d_shape > 0.0:
                    ring_center = 0.082
                    ring_w = max(0.024, 1.35 * px_unit)
                    ring_dist = abs(d_shape - ring_center)
                    if ring_dist < ring_w * 2.2:
                        ring_val = math.exp(-((ring_dist / ring_w) ** 2)) * dot_weight * (0.36 if is_muted else 0.68)
                        halo_a = min(0.92, halo_a + ring_val)
                        hr, hg, hb = _lerp_rgb(halo_rgb, accent_rgb, 0.55)

            # Ensure extreme corner pixels remain cleanly transparent
            dist_center = math.hypot(nx - 0.50, ny - 0.50)
            if dist_center > 0.485 and body_cov <= 0.0:
                halo_a = 0.0

            if body_cov <= 0.0 and halo_a <= 0.004:
                continue

            if body_cov > 0.0:
                # Frosted obsidian liquid-glass interior with subtle top-left directional depth
                grad_t = clamp01((nx * 0.55 + ny * 0.75) * 0.85)
                br = body_rgb[0] + (1.0 - grad_t) * 20.0
                bg = body_rgb[1] + (1.0 - grad_t) * 22.0
                bb = body_rgb[2] + (1.0 - grad_t) * 26.0

                # Subtle internal mood ambient refraction
                br = br * 0.86 + accent_rgb[0] * 0.14
                bg = bg * 0.86 + accent_rgb[1] * 0.14
                bb = bb * 0.86 + accent_rgb[2] * 0.14

                # Top-left liquid glass specular catchlight
                d_spec = math.hypot((nx - spec_cx) * 1.1, (ny - spec_cy) * 1.25)
                if d_spec < 0.24:
                    spec_v = math.exp(-((d_spec / 0.115) ** 2)) * 0.34
                    br += (255.0 - br) * spec_v
                    bg += (255.0 - bg) * spec_v
                    bb += (255.0 - bb) * spec_v

                # Integrated glowing mood core dot + radial bloom
                d_core = math.hypot(nx - core_cx, ny - core_cy)
                if d_core < core_glow_r:
                    bloom = math.exp(-((d_core / (core_r * 1.35)) ** 2)) * 0.62 * core_strength
                    br = br * (1.0 - bloom) + accent_rgb[0] * bloom
                    bg = bg * (1.0 - bloom) + accent_rgb[1] * bloom
                    bb = bb * (1.0 - bloom) + accent_rgb[2] * bloom
                core_cov = clamp01(0.5 - (d_core - core_r) / (1.1 * px_unit)) * core_strength
                if core_cov > 0.0:
                    br = br * (1.0 - core_cov) + core_rgb[0] * core_cov
                    bg = bg * (1.0 - core_cov) + core_rgb[1] * core_cov
                    bb = bb * (1.0 - core_cov) + core_rgb[2] * core_cov

                # Crisp 1px refractive specular rim (stronger on top-left catchlight)
                rim_dist = abs(d_shape + 0.65 * px_unit)
                if rim_dist < 1.9 * px_unit:
                    rim_band = math.exp(-((rim_dist / (0.88 * px_unit)) ** 2))
                    top_left_boost = clamp01(1.15 - (nx + ny) * 0.52)
                    rim_mix = rim_band * (0.42 + 0.48 * top_left_boost)
                    rr, rg, rb = _lerp_rgb(rim_rgb, (255, 255, 255), top_left_boost * 0.55)
                    br = br * (1.0 - rim_mix) + rr * rim_mix
                    bg = bg * (1.0 - rim_mix) + rg * rim_mix
                    bb = bb * (1.0 - rim_mix) + rb * rim_mix

                body_a = body_cov * 0.96
                if body_cov < 0.999 and halo_a > 0.0:
                    # Source-over composite: body over luminous halo
                    out_a = body_a + halo_a * (1.0 - body_a)
                    if out_a > 1e-6:
                        inv_a = 1.0 / out_a
                        fr = (br * body_a + hr * halo_a * (1.0 - body_a)) * inv_a
                        fg = (bg * body_a + hg * halo_a * (1.0 - body_a)) * inv_a
                        fb = (bb * body_a + hb * halo_a * (1.0 - body_a)) * inv_a
                        img.putpixel(
                            (px, py),
                            (
                                max(0, min(255, int(round(fr)))),
                                max(0, min(255, int(round(fg)))),
                                max(0, min(255, int(round(fb)))),
                                max(0, min(255, int(round(out_a * 255.0)))),
                            ),
                        )
                else:
                    img.putpixel(
                        (px, py),
                        (
                            max(0, min(255, int(round(br)))),
                            max(0, min(255, int(round(bg)))),
                            max(0, min(255, int(round(bb)))),
                            max(0, min(255, int(round(body_a * 255.0)))),
                        ),
                    )
            else:
                img.putpixel(
                    (px, py),
                    (
                        max(0, min(255, int(round(hr)))),
                        max(0, min(255, int(round(hg)))),
                        max(0, min(255, int(round(hb)))),
                        max(0, min(255, int(round(halo_a * 255.0)))),
                    ),
                )

    return img


def render_ghost_cursor_sprite(
    size: int = CURSOR_SPRITE_SIZE,
    *,
    working: bool = True,
    mood: str | None = None,
    morph: float | None = None,
) -> RawImage:
    """Pre-render the crisp 24x24 Obsidian Simmy cursor sprite as an RGBA ``RawImage``.

    When ``mood`` or ``morph`` is explicitly provided, delegates to
    :func:`render_mood_cursor_sprite` for mood-aware Dot <-> Cursor morph sprites.
    Default invocation (``render_ghost_cursor_sprite(size=24)``) remains 100%
    backwards-compatible with upgraded Liquid-Glass obsidian sheen and specular rim.
    """
    if mood is not None or morph is not None:
        resolved_mood = mood if mood is not None else ("working" if working else "idle")
        resolved_morph = _DEFAULT_MOOD_MORPH.get(_normalize_mood_name(resolved_mood), 1.0) if morph is None else morph
        return render_mood_cursor_sprite(resolved_mood, morph=resolved_morph, size=size)

    sz = max(8, int(size))
    img = RawImage.new("RGBA", (sz, sz), (0, 0, 0, 0))

    # Rounded squircle Liquid-Glass matte obsidian body (transparent outer corners)
    cr = max(3, min(sz // 3, int(round(sz * 0.28))))
    r_inner_sq = (cr + 0.5) * (cr + 0.5)
    inv_sz = 1.0 / float(max(1, sz - 1))

    for py in range(1, sz - 1):
        ny = py * inv_sz
        for px in range(1, sz - 1):
            in_body = True
            if px < cr and py < cr:
                dx, dy = px - cr, py - cr
                in_body = (dx * dx + dy * dy) <= r_inner_sq
            elif px >= sz - cr and py < cr:
                dx, dy = px - (sz - 1 - cr), py - cr
                in_body = (dx * dx + dy * dy) <= r_inner_sq
            elif px < cr and py >= sz - cr:
                dx, dy = px - cr, py - (sz - 1 - cr)
                in_body = (dx * dx + dy * dy) <= r_inner_sq
            elif px >= sz - cr and py >= sz - cr:
                dx, dy = px - (sz - 1 - cr), py - (sz - 1 - cr)
                in_body = (dx * dx + dy * dy) <= r_inner_sq
            if in_body:
                # Subtle top refractive sheen while keeping deep obsidian core (R <= 26)
                sheen = max(0.0, 1.0 - ny * 1.65)
                r_v = int(round(13 + sheen * 11))
                g_v = int(round(14 + sheen * 12))
                b_v = int(round(19 + sheen * 14))
                img.putpixel((px, py), (r_v, g_v, b_v, 246))

    # Crisp 1px refractive silver-alabaster squircle rim
    rim_col = (242, 245, 250, 224)
    img.draw_rect(0, 0, sz - 1, sz - 1, rim_col, width=1, radius=cr)

    # Pure-white luminous minimalist geometric eyes
    cx = (sz - 1) * 0.5
    cy = (sz - 1) * 0.5
    eye_col = (250, 252, 255, 255)
    eye_dx = sz * 0.195
    eye_y = cy - sz * 0.05
    ew = max(2.0, sz * 0.145)
    eh = max(3.0, sz * (0.21 if working else 0.26))
    for sign in (-1.0, 1.0):
        ex = cx + sign * eye_dx
        img.fill_rect(
            int(round(ex - ew * 0.5)),
            int(round(eye_y - eh * 0.5)),
            int(round(ex + ew * 0.5)),
            int(round(eye_y + eh * 0.5)),
            eye_col,
        )

    # Focused angled brows when working
    if working and sz >= 16:
        brow_col = (245, 248, 252, 222)
        bh = sz * 0.095
        by_out = eye_y - sz * 0.175
        by_in = eye_y - sz * 0.135
        img.draw_line(
            int(round(cx - eye_dx - bh)),
            int(round(by_out)),
            int(round(cx - eye_dx + bh)),
            int(round(by_in)),
            brow_col,
            width=1,
        )
        img.draw_line(
            int(round(cx + eye_dx - bh)),
            int(round(by_in)),
            int(round(cx + eye_dx + bh)),
            int(round(by_out)),
            brow_col,
            width=1,
        )

    # Subtle luminous smile
    my = cy + sz * 0.21
    mw = sz * (0.115 if working else 0.13)
    dip = max(0.8, sz * 0.035)
    smile_col = (248, 250, 255, 232)
    img.draw_line(
        int(round(cx - mw)),
        int(round(my - 0.5)),
        int(round(cx)),
        int(round(my + dip)),
        smile_col,
        width=1,
    )
    img.draw_line(
        int(round(cx)),
        int(round(my + dip)),
        int(round(cx + mw)),
        int(round(my - 0.5)),
        smile_col,
        width=1,
    )
    return img


# ===========================================================================
# 6. Sparse IDCompositionVirtualSurface & Device-Lost Recovery
# ===========================================================================


def is_device_lost_hr(hr: int) -> bool:
    """Return True if ``hr`` signals DXGI device removal/reset or D2D target recreation."""
    s32 = ctypes.c_int32(int(hr)).value
    return s32 in DEVICE_LOST_HRESULTS


def _com_vtable_fn(obj_ptr: int, slot: int, restype: Any, *argtypes: Any) -> Any:
    """Bind a COM interface vtable method at ``slot`` on Windows."""
    win_functype = getattr(ctypes, "WINFUNCTYPE", None)
    if win_functype is None:
        raise RuntimeError("DirectComposition vtable dispatch requires Windows")
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(ctypes.c_void_p(vtable_ptr), ctypes.POINTER(ctypes.c_void_p))[slot]
    proto = win_functype(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


class DirectCompositionTree:
    """Minimal DirectComposition visual tree with sparse virtual surface & device-lost hygiene.

    Holds the Direct3D / Direct2D / DirectComposition COM handles and supports
    injectable ``com_call`` / ``com_release`` hooks so full vtable dispatch,
    ``Trim()``, and reverse-order COM release are testable offline on Linux.
    """

    RELEASE_ORDER: tuple[str, ...] = (
        "virtual_surface",
        "annotation_visual",
        "cursor_surface",
        "cursor_visual",
        "root_visual",
        "target",
        "device",
        "d2d_device",
        "d3d_context",
        "d3d_device",
    )

    def __init__(
        self,
        *,
        d3d_device: int = 0,
        d3d_context: int = 0,
        d2d_device: int = 0,
        device: int = 0,
        target: int = 0,
        root_visual: int = 0,
        cursor_visual: int = 0,
        cursor_surface: int = 0,
        annotation_visual: int = 0,
        virtual_surface: int = 0,
        com_call: Callable[..., int] | None = None,
        com_release: Callable[[int], None] | None = None,
    ) -> None:
        self.d3d_device: int = int(d3d_device)
        self.d3d_context: int = int(d3d_context)
        self.d2d_device: int = int(d2d_device)
        self.device: int = int(device)
        self.target: int = int(target)
        self.root_visual: int = int(root_visual)
        self.cursor_visual: int = int(cursor_visual)
        self.cursor_surface: int = int(cursor_surface)
        self.annotation_visual: int = int(annotation_visual)
        self.virtual_surface: int = int(virtual_surface)

        self._com_call = com_call
        self._com_release = com_release

        self.device_lost: bool = False
        self.last_hr: int = S_OK
        self.surface_width: int = 0
        self.surface_height: int = 0
        self.cursor_size: int = CURSOR_SPRITE_SIZE
        self.commit_count: int = 0
        self.trim_count: int = 0
        self.last_trim_rect_count: int = 0

    @staticmethod
    def is_device_lost_hr(hr: int) -> bool:
        return is_device_lost_hr(hr)

    def _call(self, ptr: int, slot: int, restype: Any, argtypes: tuple[Any, ...], *args: Any) -> int:
        if self._com_call is not None:
            res = self._com_call(ptr, slot, *args)
            return 0 if restype is None or res is None else int(res)
        fn = _com_vtable_fn(ptr, slot, restype, *argtypes)
        if restype is None:
            fn(ctypes.c_void_p(ptr), *args)
            return 0
        return int(fn(ctypes.c_void_p(ptr), *args))

    def _release_ptr(self, ptr: int) -> None:
        if not ptr:
            return
        try:
            if self._com_release is not None:
                self._com_release(ptr)
            elif self._com_call is not None:
                self._com_call(ptr, VTABLE_IUNKNOWN_RELEASE)
            elif sys.platform == "win32":
                fn = _com_vtable_fn(ptr, VTABLE_IUNKNOWN_RELEASE, ctypes.c_uint32)
                fn(ctypes.c_void_p(ptr))
        except Exception:
            pass

    def _check_hr(self, hr: int) -> bool:
        s32 = ctypes.c_int32(int(hr)).value
        self.last_hr = s32
        if is_device_lost_hr(s32):
            self.device_lost = True
            self.release_all()
            return False
        return s32 >= 0

    def create_native_devices(self) -> bool:
        """Create D3D11 + DXGI + IDCompositionDevice on Windows (no-op if already populated)."""
        if self.device:
            return True
        if sys.platform != "win32":
            return False
        d3d11 = _load_win_dll("d3d11", _configure_d3d11)
        dcomp = _load_win_dll("dcomp", _configure_dcomp)
        if d3d11 is None or dcomp is None:
            return False

        d3d_dev = ctypes.c_void_p()
        d3d_ctx = ctypes.c_void_p()
        created = False
        for driver in (D3D_DRIVER_TYPE_HARDWARE, D3D_DRIVER_TYPE_WARP):
            hr = int(
                d3d11.D3D11CreateDevice(
                    None,
                    driver,
                    None,
                    D3D11_CREATE_DEVICE_BGRA_SUPPORT,
                    None,
                    0,
                    D3D11_SDK_VERSION,
                    ctypes.byref(d3d_dev),
                    None,
                    ctypes.byref(d3d_ctx),
                )
            )
            if hr >= 0 and d3d_dev.value and d3d_ctx.value:
                created = True
                break
        if not created:
            return False

        self.d3d_device = int(d3d_dev.value)
        self.d3d_context = int(d3d_ctx.value)

        dxgi_dev = ctypes.c_void_p()
        hr_qi = self._call(
            self.d3d_device,
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            ctypes.c_int32,
            (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)),
            ctypes.byref(IID_IDXGIDevice),
            ctypes.byref(dxgi_dev),
        )
        if hr_qi < 0 or not dxgi_dev.value:
            self.release_all()
            return False

        dxgi_ptr = int(dxgi_dev.value)
        try:
            dcomp_dev = ctypes.c_void_p()
            hr_dc = int(
                dcomp.DCompositionCreateDevice(
                    ctypes.c_void_p(dxgi_ptr),
                    ctypes.byref(IID_IDCompositionDevice),
                    ctypes.byref(dcomp_dev),
                )
            )
            if hr_dc < 0 or not dcomp_dev.value:
                self.release_all()
                return False
            self.device = int(dcomp_dev.value)
            return True
        finally:
            self._release_ptr(dxgi_ptr)

    def initialize(
        self,
        hwnd: int,
        width: int,
        height: int,
        *,
        cursor_size: int = CURSOR_SPRITE_SIZE,
    ) -> bool:
        """Build the DirectComposition visual tree bound to ``hwnd``.

        Creates ``target``, ``root_visual``, ``annotation_visual``, sparse
        ``virtual_surface``, ``cursor_visual``, and ``cursor_surface``. Releases
        all partial COM interfaces on any error.
        """
        if not self.device and not self.create_native_devices():
            return False

        w = max(1, int(width))
        h = max(1, int(height))
        csz = max(8, int(cursor_size))
        self.device_lost = False

        # 1. CreateTargetForHwnd
        target_p = ctypes.c_void_p()
        hr = self._call(
            self.device,
            VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND,
            ctypes.c_int32,
            (ctypes.c_void_p, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)),
            ctypes.c_void_p(hwnd),
            1,
            ctypes.byref(target_p),
        )
        if not self._check_hr(hr) or not target_p.value:
            self.release_all()
            return False
        self.target = int(target_p.value)

        # 2. Root visual & SetRoot
        root_p = ctypes.c_void_p()
        hr = self._call(
            self.device,
            VTABLE_DCOMP_DEVICE_CREATE_VISUAL,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_void_p),),
            ctypes.byref(root_p),
        )
        if not self._check_hr(hr) or not root_p.value:
            self.release_all()
            return False
        self.root_visual = int(root_p.value)

        hr = self._call(
            self.target,
            VTABLE_DCOMP_TARGET_SET_ROOT,
            ctypes.c_int32,
            (ctypes.c_void_p,),
            ctypes.c_void_p(self.root_visual),
        )
        if not self._check_hr(hr):
            self.release_all()
            return False

        # 3. Annotation visual + sparse IDCompositionVirtualSurface
        ann_vis_p = ctypes.c_void_p()
        hr = self._call(
            self.device,
            VTABLE_DCOMP_DEVICE_CREATE_VISUAL,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_void_p),),
            ctypes.byref(ann_vis_p),
        )
        if not self._check_hr(hr) or not ann_vis_p.value:
            self.release_all()
            return False
        self.annotation_visual = int(ann_vis_p.value)

        vsurf_p = ctypes.c_void_p()
        hr = self._call(
            self.device,
            VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            w,
            h,
            DXGI_FORMAT_B8G8R8A8_UNORM,
            DXGI_ALPHA_MODE_PREMULTIPLIED,
            ctypes.byref(vsurf_p),
        )
        if not self._check_hr(hr) or not vsurf_p.value:
            self.release_all()
            return False
        self.virtual_surface = int(vsurf_p.value)

        hr = self._call(
            self.annotation_visual,
            VTABLE_DCOMP_VISUAL_SET_CONTENT,
            ctypes.c_int32,
            (ctypes.c_void_p,),
            ctypes.c_void_p(self.virtual_surface),
        )
        if not self._check_hr(hr):
            self.release_all()
            return False

        hr = self._call(
            self.root_visual,
            VTABLE_DCOMP_VISUAL_ADD_VISUAL,
            ctypes.c_int32,
            (ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p),
            ctypes.c_void_p(self.annotation_visual),
            0,
            None,
        )
        if not self._check_hr(hr):
            self.release_all()
            return False

        # 4. Ghost Cursor visual + dedicated 24x24 surface (above annotations)
        cur_vis_p = ctypes.c_void_p()
        hr = self._call(
            self.device,
            VTABLE_DCOMP_DEVICE_CREATE_VISUAL,
            ctypes.c_int32,
            (ctypes.POINTER(ctypes.c_void_p),),
            ctypes.byref(cur_vis_p),
        )
        if not self._check_hr(hr) or not cur_vis_p.value:
            self.release_all()
            return False
        self.cursor_visual = int(cur_vis_p.value)

        csurf_p = ctypes.c_void_p()
        hr = self._call(
            self.device,
            VTABLE_DCOMP_DEVICE_CREATE_SURFACE,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_uint32, ctypes.POINTER(ctypes.c_void_p)),
            csz,
            csz,
            DXGI_FORMAT_B8G8R8A8_UNORM,
            DXGI_ALPHA_MODE_PREMULTIPLIED,
            ctypes.byref(csurf_p),
        )
        if not self._check_hr(hr) or not csurf_p.value:
            self.release_all()
            return False
        self.cursor_surface = int(csurf_p.value)

        hr = self._call(
            self.cursor_visual,
            VTABLE_DCOMP_VISUAL_SET_CONTENT,
            ctypes.c_int32,
            (ctypes.c_void_p,),
            ctypes.c_void_p(self.cursor_surface),
        )
        if not self._check_hr(hr):
            self.release_all()
            return False

        hr = self._call(
            self.root_visual,
            VTABLE_DCOMP_VISUAL_ADD_VISUAL,
            ctypes.c_int32,
            (ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p),
            ctypes.c_void_p(self.cursor_visual),
            1,
            ctypes.c_void_p(self.annotation_visual),
        )
        if not self._check_hr(hr):
            self.release_all()
            return False

        # Keep cursor hidden offscreen until `move_cursor()` / `show_action_bot()` makes it visible
        # so no stray 24x24 orb sits frozen at (0, 0) on startup or after `clear()`.
        self._call(
            self.cursor_visual,
            VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT,
            ctypes.c_int32,
            (ctypes.c_float,),
            float(-10000.0),
        )
        self._call(
            self.cursor_visual,
            VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT,
            ctypes.c_int32,
            (ctypes.c_float,),
            float(-10000.0),
        )
        self.surface_width = w
        self.surface_height = h
        self.cursor_size = csz
        return self.commit()

    def commit(self) -> bool:
        """Call ``IDCompositionDevice::Commit``."""
        if not self.device or self.device_lost:
            return False
        hr = self._call(self.device, VTABLE_DCOMP_DEVICE_COMMIT, ctypes.c_int32, ())
        if not self._check_hr(hr):
            return False
        self.commit_count += 1
        return True

    def set_cursor_offset(self, x: float, y: float) -> bool:
        """Move the Ghost Cursor visual via ``SetOffsetX_Float``, ``SetOffsetY_Float``, ``Commit``."""
        if not self.device or not self.cursor_visual or self.device_lost:
            return False
        hr_x = self._call(
            self.cursor_visual,
            VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT,
            ctypes.c_int32,
            (ctypes.c_float,),
            float(x),
        )
        if not self._check_hr(hr_x):
            return False
        hr_y = self._call(
            self.cursor_visual,
            VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT,
            ctypes.c_int32,
            (ctypes.c_float,),
            float(y),
        )
        if not self._check_hr(hr_y):
            return False
        return self.commit()

    def trim_annotations(self, active_rects: list[tuple[int, int, int, int]]) -> bool:
        """Release unused GPU tiles on ``IDCompositionVirtualSurface`` via ``Trim()``.

        When ``active_rects`` is empty, calls ``Trim(None, 0)`` to drop idle VRAM
        to ~0 MB. Commits the device when bound.
        """
        if not self.virtual_surface or self.device_lost:
            return False
        count = len(active_rects)
        if count == 0:
            hr = self._call(
                self.virtual_surface,
                VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM,
                ctypes.c_int32,
                (ctypes.POINTER(RECT), ctypes.c_uint32),
                None,
                0,
            )
        else:
            rect_arr = (RECT * count)(*(RECT(int(x0), int(y0), int(x1), int(y1)) for x0, y0, x1, y1 in active_rects))
            hr = self._call(
                self.virtual_surface,
                VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM,
                ctypes.c_int32,
                (ctypes.POINTER(RECT), ctypes.c_uint32),
                rect_arr,
                count,
            )
        if not self._check_hr(hr):
            return False
        self.trim_count += 1
        self.last_trim_rect_count = count
        if self.device:
            return self.commit()
        return True

    def resize_virtual_surface(self, width: int, height: int) -> bool:
        """Resize the sparse ``IDCompositionVirtualSurface`` on display change."""
        if not self.virtual_surface or self.device_lost:
            return False
        w = max(1, int(width))
        h = max(1, int(height))
        hr = self._call(
            self.virtual_surface,
            VTABLE_DCOMP_VIRTUAL_SURFACE_RESIZE,
            ctypes.c_int32,
            (ctypes.c_uint32, ctypes.c_uint32),
            w,
            h,
        )
        if not self._check_hr(hr):
            return False
        self.surface_width = w
        self.surface_height = h
        if self.device:
            return self.commit()
        return True

    def upload_surface_rgba(
        self,
        surface_ptr: int,
        img: RawImage,
        update_rect: tuple[int, int, int, int] | None = None,
    ) -> bool:
        """Upload a ``RawImage`` (premultiplied BGRA) into a DirectComposition surface."""
        if not surface_ptr or self.device_lost:
            return False
        bgra = img.to_premultiplied_bgra()
        rect_arg: Any = None
        if update_rect is not None:
            rect_obj = RECT(int(update_rect[0]), int(update_rect[1]), int(update_rect[2]), int(update_rect[3]))
            rect_arg = ctypes.byref(rect_obj)

        surf_out = ctypes.c_void_p()
        offset = POINT()
        hr_begin = self._call(
            surface_ptr,
            VTABLE_DCOMP_SURFACE_BEGIN_DRAW,
            ctypes.c_int32,
            (ctypes.POINTER(RECT), ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(POINT)),
            rect_arg,
            ctypes.byref(IID_IDXGISurface),
            ctypes.byref(surf_out),
            ctypes.byref(offset),
        )
        if not self._check_hr(hr_begin):
            return False

        dxgi_surf_ptr = int(surf_out.value) if surf_out.value else 0
        tex_ptr = 0
        try:
            if dxgi_surf_ptr and self.d3d_context and self._com_call is None and sys.platform == "win32":
                tex_out = ctypes.c_void_p()
                hr_qi = self._call(
                    dxgi_surf_ptr,
                    VTABLE_IUNKNOWN_QUERYINTERFACE,
                    ctypes.c_int32,
                    (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)),
                    ctypes.byref(IID_ID3D11Texture2D),
                    ctypes.byref(tex_out),
                )
                if hr_qi >= 0 and tex_out.value:
                    tex_ptr = int(tex_out.value)
                    box = D3D11_BOX(
                        int(offset.x),
                        int(offset.y),
                        0,
                        int(offset.x) + img.width,
                        int(offset.y) + img.height,
                        1,
                    )
                    src_buf = (ctypes.c_ubyte * len(bgra)).from_buffer_copy(bgra)
                    self._call(
                        self.d3d_context,
                        VTABLE_D3D11_CONTEXT_UPDATE_SUBRESOURCE,
                        None,
                        (
                            ctypes.c_void_p,
                            ctypes.c_uint32,
                            ctypes.POINTER(D3D11_BOX),
                            ctypes.c_void_p,
                            ctypes.c_uint32,
                            ctypes.c_uint32,
                        ),
                        ctypes.c_void_p(tex_ptr),
                        0,
                        ctypes.byref(box),
                        ctypes.addressof(src_buf),
                        img.width * 4,
                        len(bgra),
                    )
        finally:
            if tex_ptr:
                self._release_ptr(tex_ptr)
            if dxgi_surf_ptr:
                self._release_ptr(dxgi_surf_ptr)
            hr_end = self._call(surface_ptr, VTABLE_DCOMP_SURFACE_END_DRAW, ctypes.c_int32, ())

        if not self._check_hr(hr_end):
            return False
        if self.device:
            return self.commit()
        return True

    def release_all(self) -> list[str]:
        """Release every active COM interface in strict reverse dependency order.

        Order:
        ``virtual_surface -> annotation_visual -> cursor_surface -> cursor_visual ->
        root_visual -> target -> device -> d2d_device -> d3d_context -> d3d_device``
        """
        released: list[str] = []
        for attr in self.RELEASE_ORDER:
            ptr = int(getattr(self, attr, 0) or 0)
            if ptr:
                setattr(self, attr, 0)
                self._release_ptr(ptr)
                released.append(attr)
        return released


# ===========================================================================
# 7. Frame-Diffed GDI Fallback (Tooltip-Safe UpdateLayeredWindow)
# ===========================================================================


def compute_bgra_dirty_bbox(
    prev_bgra: bytes,
    cur_bgra: bytes,
    width: int,
    height: int,
) -> tuple[int, int, int, int] | None:
    """Compute exclusive ``(x0, y0, x1, y1)`` pixel diff bbox between two BGRA buffers."""
    w = int(width)
    h = int(height)
    expected = w * h * 4
    if w <= 0 or h <= 0 or len(prev_bgra) != expected or len(cur_bgra) != expected:
        return None
    if prev_bgra == cur_bgra:
        return None

    stride = w * 4
    mv_a = memoryview(prev_bgra)
    mv_b = memoryview(cur_bgra)
    min_x = w
    max_x = -1
    min_y = h
    max_y = -1

    for y in range(h):
        off = y * stride
        ra = mv_a[off : off + stride]
        rb = mv_b[off : off + stride]
        if ra == rb:
            continue
        if y < min_y:
            min_y = y
        if y > max_y:
            max_y = y
        for x in range(w):
            px = x * 4
            if ra[px : px + 4] != rb[px : px + 4]:
                if x < min_x:
                    min_x = x
                if x > max_x:
                    max_x = x

    if max_x < min_x or max_y < min_y:
        return None
    return (min_x, min_y, max_x + 1, max_y + 1)


class FrameDiffGDIFallback:
    """Frame-diffed GDI layered window presenter.

    Maintains the SHA-256 content digest and dirty bounding box of the last
    presented premultiplied BGRA frame. Identical frames are skipped so
    ``UpdateLayeredWindow`` is never redundantly invoked (preventing Windows
    from dismissing active application tooltips).
    """

    def __init__(self) -> None:
        self.last_digest: bytes | None = None
        self.last_frame_bytes: bytes | None = None
        self.last_size: tuple[int, int] = (0, 0)
        self.last_dirty_bbox: tuple[int, int, int, int] | None = None
        self.skipped_identical_frames: int = 0
        self.presented_frames: int = 0

    def should_present(
        self,
        bgra_bytes: bytes,
        *,
        width: int = 0,
        height: int = 0,
    ) -> bool:
        """Return False if ``bgra_bytes`` matches the last presented SHA-256 digest."""
        digest = hashlib.sha256(bgra_bytes).digest()
        if self.last_digest is not None and digest == self.last_digest:
            self.skipped_identical_frames += 1
            self.last_dirty_bbox = None
            return False

        w = int(width)
        h = int(height)
        has_dims = w > 0 and h > 0 and len(bgra_bytes) == w * h * 4
        if has_dims:
            if self.last_frame_bytes is not None and self.last_size == (w, h):
                self.last_dirty_bbox = compute_bgra_dirty_bbox(self.last_frame_bytes, bgra_bytes, w, h)
            else:
                self.last_dirty_bbox = (0, 0, w, h)
            self.last_frame_bytes = bytes(bgra_bytes)
            self.last_size = (w, h)
        else:
            self.last_dirty_bbox = None
            self.last_frame_bytes = None
            self.last_size = (0, 0)

        self.last_digest = digest
        self.presented_frames += 1
        return True

    def reset(self, *, reset_counters: bool = False) -> None:
        """Clear cached digest/frame state (e.g. on overlay clear or HWND recreation)."""
        self.last_digest = None
        self.last_frame_bytes = None
        self.last_size = (0, 0)
        self.last_dirty_bbox = None
        if reset_counters:
            self.skipped_identical_frames = 0
            self.presented_frames = 0

    def present(
        self,
        hwnd: int,
        img: RawImage,
        *,
        origin: tuple[int, int] = (0, 0),
        user32: Any = None,
        gdi32: Any = None,
    ) -> bool:
        """Present ``img`` to ``hwnd`` via ``UpdateLayeredWindow`` only if pixels changed."""
        bgra = img.to_premultiplied_bgra()
        if not self.should_present(bgra, width=img.width, height=img.height):
            return False
        if not hwnd:
            return True

        u = user32 if user32 is not None else _load_win_dll("user32", _configure_user32)
        g = gdi32 if gdi32 is not None else _load_win_dll("gdi32", _configure_gdi32)
        if u is None or g is None or not hasattr(u, "GetDC") or not hasattr(u, "UpdateLayeredWindow"):
            return True

        screen_dc = u.GetDC(None)
        mem_dc = g.CreateCompatibleDC(screen_dc)
        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = img.width
        bi.bmiHeader.biHeight = -img.height  # top-down DIB
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = BI_RGB

        bits = ctypes.c_void_p()
        dib = g.CreateDIBSection(mem_dc, ctypes.byref(bi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not dib or not bits.value:
            if dib:
                g.DeleteObject(dib)
            g.DeleteDC(mem_dc)
            u.ReleaseDC(None, screen_dc)
            return False

        old_bmp = g.SelectObject(mem_dc, dib)
        try:
            ctypes.memmove(bits.value, bgra, len(bgra))
            dst = POINT(int(origin[0]), int(origin[1]))
            src = POINT(0, 0)
            sz = SIZE(img.width, img.height)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
            return bool(
                u.UpdateLayeredWindow(
                    hwnd,
                    screen_dc,
                    ctypes.byref(dst),
                    ctypes.byref(sz),
                    mem_dc,
                    ctypes.byref(src),
                    0,
                    ctypes.byref(blend),
                    ULW_ALPHA,
                )
            )
        finally:
            g.SelectObject(mem_dc, old_bmp)
            g.DeleteObject(dib)
            g.DeleteDC(mem_dc)
            u.ReleaseDC(None, screen_dc)


# ===========================================================================
# 8. High-Level DirectCompositionOverlay Host
# ===========================================================================


@dataclass
class OverlayAnnotation:
    """Single overlay annotation drawn onto the sparse virtual surface or GDI fallback."""

    kind: str
    rect: tuple[int, int, int, int]
    text: str = ""
    color: str = "#F5F5F7"
    expires_at: float | None = None


_NAMED_COLORS: dict[str, tuple[int, int, int, int]] = {
    "white": (245, 245, 247, 240),
    "black": (16, 16, 18, 240),
    "red": (239, 68, 68, 240),
    "green": (34, 197, 94, 240),
    "blue": (59, 130, 246, 240),
    "teal": (20, 184, 166, 240),
    "amber": (245, 158, 11, 240),
    "yellow": (250, 204, 21, 240),
    "cyan": (6, 182, 212, 240),
    "gray": (156, 163, 175, 240),
    "grey": (156, 163, 175, 240),
    "orange": (249, 115, 22, 240),
    "purple": (168, 85, 247, 240),
    "pink": (236, 72, 153, 240),
    "indigo": (99, 102, 241, 240),
}


def _parse_hex_rgba(color: str) -> tuple[int, int, int, int]:
    spec = (color or "#F5F5F7").strip()
    low = spec.lower()
    if low in _NAMED_COLORS:
        return _NAMED_COLORS[low]
    if spec.startswith("#"):
        hx = spec[1:]
        if len(hx) == 3:
            with contextlib.suppress(ValueError):
                return (int(hx[0] * 2, 16), int(hx[1] * 2, 16), int(hx[2] * 2, 16), 240)
        if len(hx) == 6:
            with contextlib.suppress(ValueError):
                return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), 240)
        if len(hx) == 8:
            with contextlib.suppress(ValueError):
                return (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16), int(hx[6:8], 16))
    return (245, 245, 247, 240)


def _draw_annotation_on(img: RawImage, ann: OverlayAnnotation, x0: int, y0: int, x1: int, y1: int) -> None:
    """Draw ``ann`` (box, circle, arrow, or line + optional text) onto ``img`` within ``(x0, y0, x1, y1)``."""
    col = _parse_hex_rgba(ann.color)
    kind = (ann.kind or "box").strip().lower()
    w = max(1, x1 - x0 + 1)
    h = max(1, y1 - y0 + 1)

    if kind in ("circle", "ring", "point"):
        cx = (x0 + x1) // 2
        cy = (y0 + y1) // 2
        radius = max(1, min(w, h) // 2 - 2)
        img.draw_circle(cx, cy, radius, col, fill=(col[0], col[1], col[2], 30), width=2)
    elif kind == "arrow":
        pad_x = 2 if w > 5 else 0
        pad_y = 2 if h > 5 else 0
        ax0 = x0 + pad_x
        ay0 = y0 + pad_y
        ax1 = x1 - pad_x
        ay1 = y1 - pad_y
        img.draw_line(ax0, ay0, ax1, ay1, col, width=2)
        dx = float(ax1 - ax0)
        dy = float(ay1 - ay0)
        length = math.hypot(dx, dy)
        if length >= 4.0:
            ux = dx / length
            uy = dy / length
            head_len = min(14.0, max(5.0, length * 0.25))
            angle = math.radians(28.0)
            cos_a = math.cos(angle)
            sin_a = math.sin(angle)
            wx1 = int(round(ax1 + head_len * (-ux * cos_a + uy * sin_a)))
            wy1 = int(round(ay1 + head_len * (-ux * sin_a - uy * cos_a)))
            wx2 = int(round(ax1 + head_len * (-ux * cos_a - uy * sin_a)))
            wy2 = int(round(ay1 + head_len * (ux * sin_a - uy * cos_a)))
            img.draw_line(ax1, ay1, wx1, wy1, col, width=2)
            img.draw_line(ax1, ay1, wx2, wy2, col, width=2)
    elif kind == "line":
        pad_x = 2 if w > 5 else 0
        pad_y = 2 if h > 5 else 0
        img.draw_line(x0 + pad_x, y0 + pad_y, x1 - pad_x, y1 - pad_y, col, width=2)
    else:
        img.fill_rect(x0, y0, x1, y1, (col[0], col[1], col[2], 30))
        img.draw_rect(x0, y0, x1, y1, col, width=2, radius=min(6, w // 4, h // 4))

    if ann.text:
        img.draw_text(x0 + 6, y0 + 6, ann.text[:48], (245, 245, 247, 245), scale=1)


def _get_virtual_screen_rect(user32: Any = None) -> tuple[int, int, int, int]:
    u = user32 if user32 is not None else _load_win_dll("user32", _configure_user32)
    if u is None:
        return (0, 0, 1920, 1080)
    try:
        vx = int(u.GetSystemMetrics(SM_XVIRTUALSCREEN))
        vy = int(u.GetSystemMetrics(SM_YVIRTUALSCREEN))
        vw = max(1, int(u.GetSystemMetrics(SM_CXVIRTUALSCREEN)))
        vh = max(1, int(u.GetSystemMetrics(SM_CYVIRTUALSCREEN)))
        return (vx, vy, vw, vh)
    except Exception:
        return (0, 0, 1920, 1080)


_WM_NCDESTROY = 0x0082
_DCOMP_WNDPROC_LOCK = threading.Lock()
_DCOMP_HWND_MAP: dict[int, DirectCompositionOverlay] = {}
_DCOMP_REGISTERED_CLASSES: set[str] = set()
_DCOMP_IMMORTAL_WNDPROC: Any = None


def _ensure_dcomp_window_class(u: Any, hinst: Any, cls_name: str) -> Any:
    """Register ``cls_name`` once with a process-immortal WNDPROC dispatcher.

    A single module-level ctypes ``WINFUNCTYPE`` trampoline routes messages by
    ``hwnd`` through ``_DCOMP_HWND_MAP`` so repeated overlay lifetimes (or
    DComp->GDI fallback recreations) can never hit ``ERROR_CLASS_ALREADY_EXISTS``
    pointing at a garbage-collected per-instance callback.
    """
    global _DCOMP_IMMORTAL_WNDPROC
    from ctypes import wintypes

    wndproc_t = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    class _WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", wndproc_t),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    with _DCOMP_WNDPROC_LOCK:
        if _DCOMP_IMMORTAL_WNDPROC is None:

            def _dispatch(hwnd_v: int, msg: int, wparam: int, lparam: int) -> int:
                hwnd_int = int(hwnd_v or 0)
                with _DCOMP_WNDPROC_LOCK:
                    inst = _DCOMP_HWND_MAP.get(hwnd_int)
                if inst is not None:
                    try:
                        return inst._handle_win32_wndproc(u, hwnd_int, msg, wparam, lparam)
                    except Exception:
                        pass
                if msg == _WM_NCDESTROY:
                    with _DCOMP_WNDPROC_LOCK:
                        _DCOMP_HWND_MAP.pop(hwnd_int, None)
                return int(u.DefWindowProcW(hwnd_v, msg, wparam, lparam))

            _DCOMP_IMMORTAL_WNDPROC = wndproc_t(_dispatch)

        if cls_name not in _DCOMP_REGISTERED_CLASSES:
            wc = _WNDCLASSW()
            wc.lpfnWndProc = _DCOMP_IMMORTAL_WNDPROC
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            u.RegisterClassW(ctypes.byref(wc))
            _DCOMP_REGISTERED_CLASSES.add(cls_name)
        return _DCOMP_IMMORTAL_WNDPROC


class DirectCompositionOverlay:
    """144 FPS DirectComposition Ghost Cursor & Sparse Virtual Surface overlay host.

    Compatible with ``SimmyHost``. Automatically degrades from ``"dcomp"`` to
    ``"gdi_fallback"`` (recreating the HWND strictly without immutable
    ``WS_EX_NOREDIRECTIONBITMAP``) on missing DirectComposition or repeated
    device loss, and operates cleanly as ``"headless"`` on Linux/CI.
    """

    _MAX_ANNOTATIONS = 32
    _MAX_RIPPLES = 8
    _WM_WAKE = WM_APP + 21

    def __init__(
        self,
        *,
        auto_start: bool = False,
        force_headless: bool = False,
        exclude_capture: bool = True,
        max_device_lost_recoveries: int = 2,
        target_fps: int = 144,
        build: int | None = None,
        clock: Callable[[], float] = time.monotonic,
        tree_factory: Callable[[int, int, int], DirectCompositionTree | None] | None = None,
        hwnd_factory: Callable[[int, tuple[int, int, int, int]], int] | None = None,
        hwnd_destroyer: Callable[[int], None] | None = None,
        user32: Any = None,
        gdi32: Any = None,
        virtual_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080),
    ) -> None:
        self._lock = threading.RLock()
        self._force_headless = bool(force_headless)
        self._exclude_capture = bool(exclude_capture)
        self._max_device_lost_recoveries = max(0, int(max_device_lost_recoveries))
        self._target_fps = max(30, min(240, int(target_fps)))
        self._build = build
        self._clock = clock
        self._tree_factory = tree_factory
        self._hwnd_factory = hwnd_factory
        self._hwnd_destroyer = hwnd_destroyer
        self._user32 = user32
        self._gdi32 = gdi32
        self._vrect: tuple[int, int, int, int] = tuple(int(v) for v in virtual_rect)  # type: ignore[assignment]

        self._backend_name: str = "headless"
        self._device_lost_recoveries: int = 0
        self._running: bool = False
        self._hwnd: int = 0
        self._hwnd_ex_style: int = 0
        self._tree: DirectCompositionTree | None = None
        self._gdi = FrameDiffGDIFallback()

        self.cursor = GhostCursorState()
        self._mood: str = "working"
        self._morph: float = 1.0
        self._cursor_sprite: RawImage = render_ghost_cursor_sprite(CURSOR_SPRITE_SIZE, working=True)
        self._cursor_sprite_dirty: bool = False
        self._annotations: list[OverlayAnnotation] = []
        self._pending_uploads: list[OverlayAnnotation] = []
        self._annotations_dirty: bool = False
        self._pending_trim_clear: bool = False
        self._ripples: list[ClickRippleState] = []
        self._last_cursor_pushed: tuple[float, float] | None = None

        self._thread: threading.Thread | None = None
        self._stop_evt = threading.Event()
        self._wake_evt = threading.Event()
        self._wndproc_ref: Any = None

        if auto_start:
            self.start()

    # ----------------------------------------------------------- properties
    @property
    def backend_name(self) -> str:
        return self._backend_name

    @property
    def device_lost_recoveries(self) -> int:
        return self._device_lost_recoveries

    @property
    def hwnd(self) -> int:
        return self._hwnd

    @property
    def hwnd_ex_style(self) -> int:
        return self._hwnd_ex_style

    @property
    def tree(self) -> DirectCompositionTree | None:
        return self._tree

    @property
    def gdi_fallback(self) -> FrameDiffGDIFallback:
        return self._gdi

    @property
    def cursor_sprite(self) -> RawImage:
        return self._cursor_sprite

    @property
    def mood(self) -> str:
        return self._mood

    @property
    def morph(self) -> float:
        return self._morph

    # ----------------------------------------------------------- lifecycle
    def start(self) -> str:
        """Start the overlay host and return the active backend name."""
        with self._lock:
            if self._running:
                return self._backend_name

            # Injectable mock mode (Linux/CI or unit tests): run synchronously
            if self._tree_factory is not None or self._hwnd_factory is not None:
                self._init_backend_locked()
                self._running = True
                return self._backend_name

            # Non-Windows or explicit dry-check headless mode: zero DLL loads
            if self._force_headless or sys.platform != "win32":
                self._backend_name = "headless"
                self._running = True
                return self._backend_name

            # Real Windows: own HWND + DirectComposition on dedicated Win32 thread
            self._stop_evt.clear()
            self._wake_evt.clear()
            ready: queue.Queue[str | None] = queue.Queue(maxsize=1)
            t = threading.Thread(target=self._win_thread_main, args=(ready,), name="simmy-dcomp-overlay", daemon=True)
            t.start()
            self._thread = t

        try:
            err = ready.get(timeout=3.0)
        except queue.Empty:
            err = "timed out initializing DirectComposition overlay"
        if err is not None:
            log.warning("DirectComposition overlay startup note: %s", err)
        with self._lock:
            self._running = True
            return self._backend_name

    def stop(self) -> None:
        """Stop the overlay, release all COM/HWND resources cleanly."""
        self._stop_evt.set()
        self._wake_evt.set()
        with self._lock:
            t = self._thread
            self._thread = None
            hwnd = self._hwnd
            self._running = False
            if t is None:
                # Synchronous / mock / headless cleanup
                if self._tree is not None:
                    self._tree.release_all()
                    self._tree = None
                if hwnd:
                    self._destroy_hwnd_locked(hwnd)
                self._annotations.clear()
                self._pending_uploads.clear()
                self._annotations_dirty = False
                self._pending_trim_clear = False
                self._cursor_sprite_dirty = False
                self._ripples.clear()
                self.cursor.visible = False
                self._gdi.reset()
                return

        if sys.platform == "win32" and hwnd:
            u = _load_win_dll("user32", _configure_user32)
            if u is not None and hasattr(u, "PostMessageW"):
                with contextlib.suppress(Exception):
                    u.PostMessageW(ctypes.c_void_p(hwnd), WM_CLOSE, 0, 0)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    close = stop

    def __enter__(self) -> DirectCompositionOverlay:
        self.start()
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.stop()

    # ----------------------------------------------------------- public API
    def set_mood(self, mood: str, *, morph: float | None = None) -> RawImage:
        """Update the overlay presence mood and Dot <-> Cursor morph factor.

        Defaults ``morph=1.0`` (minimalist Cursor pointer) when ``mood == "working"``
        and ``morph=0.0`` (luminous floating Dot/Orb) for calm/listening/thinking/
        happy/approval/paused/error moods. Re-renders the cursor sprite and schedules
        or uploads it to the active DirectComposition / GDI surface cleanly.
        """
        with self._lock:
            norm_mood = _normalize_mood_name(mood)
            target_morph = _DEFAULT_MOOD_MORPH.get(norm_mood, 0.0) if morph is None else clamp01(morph)
            sprite_size = self._tree.cursor_size if self._tree is not None else self._cursor_sprite.width
            sprite_size = max(8, int(sprite_size or CURSOR_SPRITE_SIZE))
            sprite = render_mood_cursor_sprite(norm_mood, morph=target_morph, size=sprite_size)
            self._mood = norm_mood
            self._morph = target_morph
            self._cursor_sprite = sprite
            self._cursor_sprite_dirty = True

            if self._thread is not None:
                self._wake_win_thread_locked()
                return sprite

            if self._backend_name == "dcomp" and self._tree is not None and self._tree.cursor_surface:
                self._cursor_sprite_dirty = False
                ok = self._tree.upload_surface_rgba(self._tree.cursor_surface, sprite)
                if not ok and self._tree.device_lost:
                    self._handle_device_lost_locked()
            elif self._backend_name == "gdi_fallback":
                self._cursor_sprite_dirty = False
                if self.cursor.visible:
                    self._present_gdi_locked(self._clock())
            else:
                self._cursor_sprite_dirty = False
            return sprite

    def move_cursor(self, x: float, y: float, label: str = "") -> None:
        """Glide the Ghost Cursor smoothly to screen coordinate ``(x, y)``."""
        with self._lock:
            now = self._clock()
            self.cursor.move_to(float(x), float(y), now=now, label=label)
            if self._thread is None:
                self._step_locked(now)
            else:
                self._wake_win_thread_locked()

    def show_action_bot(
        self,
        x: float,
        y: float,
        label: str = "",
        ttl_ms: int = 900,
        *,
        frame_w: int | None = None,
        frame_h: int | None = None,
        display_rect: tuple[int, int, int, int] | None = None,
    ) -> None:
        """``SimmyHost``-compatible alias moving the Ghost Cursor to ``(x, y)``."""
        _ = ttl_ms
        sx, sy = float(x), float(y)
        if frame_w and frame_h and display_rect is not None:
            left, top, phys_w, phys_h = display_rect
            sx = left + (sx + 0.5) * phys_w / max(1, int(frame_w))
            sy = top + (sy + 0.5) * phys_h / max(1, int(frame_h))
        self.move_cursor(sx, sy, label=label)

    def click_ripple(self, x: float, y: float) -> ClickRippleState:
        """Spawn an expanding click ripple (8 -> 32 px over 220 ms) at ``(x, y)``."""
        with self._lock:
            now = self._clock()
            ripple = ClickRippleState(x=float(x), y=float(y), start_t=now)
            if len(self._ripples) >= self._MAX_RIPPLES:
                self._ripples.pop(0)
            self._ripples.append(ripple)
            if self._thread is None:
                self._step_locked(now)
            else:
                self._wake_win_thread_locked()
            return ripple

    def add_annotation(
        self,
        kind: str,
        rect: tuple[int, int, int, int],
        text: str = "",
        color: str = "#F5F5F7",
        ttl_ms: int = 6000,
    ) -> OverlayAnnotation:
        """Add an overlay annotation into ``rect = (left, top, right, bottom)``."""
        with self._lock:
            now = self._clock()
            self._expire_locked(now)
            expires_at = (now + max(1, int(ttl_ms)) / 1000.0) if int(ttl_ms) > 0 else None
            norm_rect = (int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3]))
            ann = OverlayAnnotation(
                kind=str(kind or "box").strip().lower(),
                rect=norm_rect,
                text=str(text or ""),
                color=str(color or "#F5F5F7"),
                expires_at=expires_at,
            )
            if len(self._annotations) >= self._MAX_ANNOTATIONS:
                dropped = self._annotations.pop(0)
                if dropped in self._pending_uploads:
                    self._pending_uploads.remove(dropped)
            self._annotations.append(ann)
            self._pending_uploads.append(ann)
            self._annotations_dirty = True
            if self._thread is None:
                self._sync_annotations_locked(now)
            else:
                self._wake_win_thread_locked()
            return ann

    def clear(self) -> None:
        """Clear all annotations and ripples, trimming DirectComposition virtual VRAM to ~0 MB."""
        with self._lock:
            self._annotations.clear()
            self._pending_uploads.clear()
            self._ripples.clear()
            self.cursor.visible = False
            self._last_cursor_pushed = None
            self._gdi.reset()
            self._annotations_dirty = True
            self._pending_trim_clear = True
            if self._thread is not None:
                self._wake_win_thread_locked()
                return
            if self._backend_name == "dcomp" and self._tree is not None:
                self._pending_trim_clear = False
                self._annotations_dirty = False
                with contextlib.suppress(Exception):
                    self._tree.set_cursor_offset(-10000.0, -10000.0)
                ok = self._tree.trim_annotations([])
                if not ok and self._tree.device_lost:
                    self._handle_device_lost_locked()
            elif self._backend_name == "gdi_fallback":
                self._pending_trim_clear = False
                self._annotations_dirty = False
                self._present_gdi_locked(self._clock())
            else:
                self._pending_trim_clear = False
                self._annotations_dirty = False

    def count(self) -> int:
        """Return the number of currently active (non-expired) annotations."""
        with self._lock:
            self._expire_locked(self._clock())
            return len(self._annotations)

    active_count = count

    def step(self, now: float | None = None) -> bool:
        """Advance animations by one frame at ``now``. Returns True while animations remain active."""
        with self._lock:
            t = self._clock() if now is None else float(now)
            return self._step_locked(t)

    # ----------------------------------------------------------- internal helpers
    def _create_hwnd_locked(self, ex_style: int) -> int:
        if self._hwnd_factory is not None:
            hwnd = int(self._hwnd_factory(ex_style, self._vrect) or 0)
            self._hwnd = hwnd
            self._hwnd_ex_style = ex_style if hwnd else 0
            return hwnd
        if sys.platform != "win32":
            return 0
        return self._create_native_win32_hwnd_locked(ex_style)

    def _destroy_hwnd_locked(self, hwnd: int) -> None:
        if not hwnd:
            return
        if self._hwnd == hwnd:
            self._hwnd = 0
            self._hwnd_ex_style = 0
        if self._hwnd_destroyer is not None:
            with contextlib.suppress(Exception):
                self._hwnd_destroyer(hwnd)
            return
        if sys.platform == "win32":
            u = self._user32 if self._user32 is not None else _load_win_dll("user32", _configure_user32)
            if u is not None:
                with contextlib.suppress(Exception):
                    u.DestroyWindow(ctypes.c_void_p(hwnd))
        with _DCOMP_WNDPROC_LOCK:
            _DCOMP_HWND_MAP.pop(int(hwnd), None)

    def _create_dcomp_tree_locked(self, hwnd: int, width: int, height: int) -> DirectCompositionTree | None:
        if self._tree_factory is not None:
            return self._tree_factory(hwnd, width, height)
        if sys.platform != "win32":
            return None
        tree = DirectCompositionTree()
        if tree.initialize(hwnd, width, height, cursor_size=CURSOR_SPRITE_SIZE):
            return tree
        tree.release_all()
        return None

    def _init_backend_locked(self) -> None:
        _, _, vw, vh = self._vrect
        # Attempt DirectComposition path first with WS_EX_NOREDIRECTIONBITMAP
        dcomp_hwnd = self._create_hwnd_locked(OVERLAY_EX_STYLE_DCOMP)
        if dcomp_hwnd:
            apply_overlay_window_attributes(
                dcomp_hwnd,
                build=self._build,
                exclude_capture=self._exclude_capture,
                user32=self._user32,
                set_layered_alpha=True,
            )
            tree = self._create_dcomp_tree_locked(dcomp_hwnd, vw, vh)
            if tree is not None and not tree.device_lost:
                if not tree.cursor_surface or tree.upload_surface_rgba(tree.cursor_surface, self._cursor_sprite):
                    if not tree.device_lost:
                        self._tree = tree
                        self._backend_name = "dcomp"
                        return
            if tree is not None:
                tree.release_all()
            # WS_EX_NOREDIRECTIONBITMAP is immutable — MUST destroy and recreate for GDI fallback!
            self._destroy_hwnd_locked(dcomp_hwnd)

        self._degrade_to_gdi_fallback_locked()

    def _degrade_to_gdi_fallback_locked(self) -> None:
        """Recreate overlay HWND without ``WS_EX_NOREDIRECTIONBITMAP`` and activate GDI fallback."""
        if self._tree is not None:
            self._tree.release_all()
            self._tree = None
        if self._hwnd:
            self._destroy_hwnd_locked(self._hwnd)

        gdi_hwnd = self._create_hwnd_locked(OVERLAY_EX_STYLE_GDI)
        if gdi_hwnd:
            apply_overlay_window_attributes(
                gdi_hwnd,
                build=self._build,
                exclude_capture=self._exclude_capture,
                user32=self._user32,
                set_layered_alpha=False,
            )
            self._gdi.reset()
            self._backend_name = "gdi_fallback"
            return

        self._gdi.reset()
        self._backend_name = "headless"

    def _handle_device_lost_locked(self) -> bool:
        """Recover from DXGI/D2D device loss or degrade cleanly to GDI fallback."""
        if self._tree is not None:
            self._tree.release_all()
            self._tree = None

        if self._device_lost_recoveries < self._max_device_lost_recoveries and self._hwnd:
            self._device_lost_recoveries += 1
            _, _, vw, vh = self._vrect
            rebuilt = self._create_dcomp_tree_locked(self._hwnd, vw, vh)
            if rebuilt is not None and not rebuilt.device_lost:
                if not rebuilt.cursor_surface or rebuilt.upload_surface_rgba(
                    rebuilt.cursor_surface, self._cursor_sprite
                ):
                    if not rebuilt.device_lost:
                        self._tree = rebuilt
                        self._backend_name = "dcomp"
                        if self._annotations:
                            self._pending_uploads = list(self._annotations)
                            self._annotations_dirty = True
                        return True
            if rebuilt is not None:
                rebuilt.release_all()

        self._degrade_to_gdi_fallback_locked()
        return False

    def _expire_locked(self, now: float) -> tuple[bool, bool]:
        before_ann = len(self._annotations)
        self._annotations = [a for a in self._annotations if a.expires_at is None or a.expires_at > now]
        ann_changed = len(self._annotations) != before_ann

        before_rip = len(self._ripples)
        self._ripples = [r for r in self._ripples if r.is_active(now)]
        rip_changed = len(self._ripples) != before_rip
        return ann_changed, rip_changed

    def _active_rects_locked(self, now: float) -> list[tuple[int, int, int, int]]:
        ox, oy, vw, vh = self._vrect
        rects: list[tuple[int, int, int, int]] = []
        for ann in self._annotations:
            x0 = max(0, min(vw, ann.rect[0] - ox))
            y0 = max(0, min(vh, ann.rect[1] - oy))
            x1 = max(0, min(vw, ann.rect[2] - ox))
            y1 = max(0, min(vh, ann.rect[3] - oy))
            if x1 > x0 and y1 > y0:
                rects.append((x0, y0, x1, y1))
        for rip in self._ripples:
            if rip.is_active(now):
                rx0, ry0, rx1, ry1 = rip.dirty_rect()
                x0 = max(0, min(vw, rx0 - ox))
                y0 = max(0, min(vh, ry0 - oy))
                x1 = max(0, min(vw, rx1 - ox))
                y1 = max(0, min(vh, ry1 - oy))
                if x1 > x0 and y1 > y0:
                    rects.append((x0, y0, x1, y1))
        return rects

    def _render_annotation_image(self, ann: OverlayAnnotation, w: int, h: int) -> RawImage:
        img = RawImage.new("RGBA", (max(1, w), max(1, h)), (0, 0, 0, 0))
        _draw_annotation_on(img, ann, 0, 0, img.width - 1, img.height - 1)
        return img

    def _sync_annotations_locked(self, now: float | None = None) -> None:
        t = self._clock() if now is None else float(now)
        self._annotations_dirty = False
        pending = list(self._pending_uploads)
        self._pending_uploads.clear()

        if self._backend_name == "dcomp" and self._tree is not None:
            rects = self._active_rects_locked(t)
            if not self._tree.trim_annotations(rects) and self._tree.device_lost:
                self._handle_device_lost_locked()
                return
            if self._annotations and self._tree is not None and self._tree.virtual_surface:
                active_ids = {id(a) for a in self._annotations}
                to_upload = [a for a in pending if id(a) in active_ids]
                if not to_upload:
                    to_upload = [self._annotations[-1]]
                ox, oy, vw, vh = self._vrect
                for ann in to_upload:
                    x0 = max(0, min(vw, ann.rect[0] - ox))
                    y0 = max(0, min(vh, ann.rect[1] - oy))
                    x1 = max(0, min(vw, ann.rect[2] - ox))
                    y1 = max(0, min(vh, ann.rect[3] - oy))
                    if x1 > x0 and y1 > y0:
                        patch = self._render_annotation_image(ann, x1 - x0, y1 - y0)
                        if (
                            not self._tree.upload_surface_rgba(self._tree.virtual_surface, patch, (x0, y0, x1, y1))
                            and self._tree.device_lost
                        ):
                            self._handle_device_lost_locked()
                            return
        elif self._backend_name == "gdi_fallback":
            self._present_gdi_locked(t)

    def _render_gdi_composite_locked(self, now: float) -> RawImage:
        ox, oy, vw, vh = self._vrect
        # Keep composite compact when virtual rect is small (or match vrect)
        img = RawImage.new("RGBA", (max(1, vw), max(1, vh)), (0, 0, 0, 0))
        for ann in self._annotations:
            x0 = ann.rect[0] - ox
            y0 = ann.rect[1] - oy
            x1 = ann.rect[2] - ox
            y1 = ann.rect[3] - oy
            _draw_annotation_on(img, ann, x0, y0, x1, y1)
        for rip in self._ripples:
            radius, alpha, active = rip.sample(now)
            if active and alpha > 0:
                cx = int(round(rip.x - ox))
                cy = int(round(rip.y - oy))
                img.draw_circle(cx, cy, max(1, int(round(radius))), (*rip.color, alpha), fill=None, width=2)
        if self.cursor.visible:
            sp = self._cursor_sprite
            cx = int(round(self.cursor.x - ox - sp.width * 0.5))
            cy = int(round(self.cursor.y - oy - sp.height * 0.5))
            for sy in range(sp.height):
                dy = cy + sy
                if not (0 <= dy < img.height):
                    continue
                for sx in range(sp.width):
                    dx = cx + sx
                    if not (0 <= dx < img.width):
                        continue
                    px = sp.getpixel((sx, sy))
                    if isinstance(px, tuple) and len(px) == 4 and px[3] > 0:
                        img.putpixel((dx, dy), px)
        return img

    def _present_gdi_locked(self, now: float) -> bool:
        img = self._render_gdi_composite_locked(now)
        ox, oy, _, _ = self._vrect
        return self._gdi.present(
            self._hwnd,
            img,
            origin=(ox, oy),
            user32=self._user32,
            gdi32=self._gdi32,
        )

    def _step_locked(self, now: float) -> bool:
        ann_changed, rip_changed = self._expire_locked(now)
        cx, cy, cursor_moving = self.cursor.sample(now)
        ripples_active = bool(self._ripples)

        if self._backend_name == "dcomp" and self._tree is not None:
            if self._pending_trim_clear:
                self._pending_trim_clear = False
                if not self._annotations:
                    self._annotations_dirty = False
                ok = self._tree.trim_annotations([])
                if not ok and self._tree.device_lost:
                    self._handle_device_lost_locked()
                    return cursor_moving or ripples_active

            if self._annotations_dirty:
                self._sync_annotations_locked(now)
                if self._tree is None or self._backend_name != "dcomp":
                    return cursor_moving or ripples_active

            if self._cursor_sprite_dirty and self._tree.cursor_surface:
                self._cursor_sprite_dirty = False
                ok = self._tree.upload_surface_rgba(self._tree.cursor_surface, self._cursor_sprite)
                if not ok and self._tree.device_lost:
                    self._handle_device_lost_locked()
                    return cursor_moving or ripples_active

            if self.cursor.visible:
                ox, oy, _, _ = self._vrect
                half_w = self._cursor_sprite.width * 0.5
                half_h = self._cursor_sprite.height * 0.5
                off_x = cx - ox - half_w
                off_y = cy - oy - half_h
                if self._last_cursor_pushed != (off_x, off_y):
                    ok = self._tree.set_cursor_offset(off_x, off_y)
                    if ok:
                        self._last_cursor_pushed = (off_x, off_y)
                    elif self._tree.device_lost:
                        self._handle_device_lost_locked()
                        return cursor_moving or ripples_active

            if self._tree is not None and self._tree.virtual_surface:
                if ripples_active:
                    ox, oy, vw, vh = self._vrect
                    for rip in self._ripples:
                        rx0, ry0, rx1, ry1 = rip.dirty_rect()
                        x0 = max(0, min(vw, rx0 - ox))
                        y0 = max(0, min(vh, ry0 - oy))
                        x1 = max(0, min(vw, rx1 - ox))
                        y1 = max(0, min(vh, ry1 - oy))
                        if x1 > x0 and y1 > y0:
                            frame = rip.render_frame(now)
                            if (x1 - x0, y1 - y0) != frame.size:
                                cx0 = x0 - (rx0 - ox)
                                cy0 = y0 - (ry0 - oy)
                                frame = frame.crop((cx0, cy0, cx0 + (x1 - x0), cy0 + (y1 - y0)))
                            ok = self._tree.upload_surface_rgba(self._tree.virtual_surface, frame, (x0, y0, x1, y1))
                            if not ok and self._tree.device_lost:
                                self._handle_device_lost_locked()
                                return cursor_moving or ripples_active
                elif ann_changed or rip_changed:
                    rects = self._active_rects_locked(now)
                    ok = self._tree.trim_annotations(rects)
                    if not ok and self._tree.device_lost:
                        self._handle_device_lost_locked()
                        return cursor_moving or ripples_active

        elif self._backend_name == "gdi_fallback":
            self._pending_trim_clear = False
            self._annotations_dirty = False
            self._pending_uploads.clear()
            self._present_gdi_locked(now)
        else:
            self._pending_trim_clear = False
            self._annotations_dirty = False
            self._pending_uploads.clear()

        return cursor_moving or ripples_active

    # ----------------------------------------------------------- Windows thread
    def _wake_win_thread_locked(self) -> None:
        self._wake_evt.set()
        if sys.platform == "win32" and self._hwnd:
            u = _load_win_dll("user32", _configure_user32)
            if u is not None and hasattr(u, "PostMessageW"):
                with contextlib.suppress(Exception):
                    u.PostMessageW(ctypes.c_void_p(self._hwnd), self._WM_WAKE, 0, 0)

    def _handle_win32_wndproc(self, u: Any, hwnd_v: int, msg: int, wparam: int, lparam: int) -> int:
        if msg == WM_DISPLAYCHANGE:
            with self._lock:
                self._vrect = _get_virtual_screen_rect(u)
                vx, vy, vw, vh = self._vrect
                u.SetWindowPos(ctypes.c_void_p(hwnd_v), ctypes.c_void_p(-1), vx, vy, vw, vh, SWP_NOACTIVATE)
                if self._tree is not None:
                    self._tree.resize_virtual_surface(vw, vh)
            return 0
        if msg == WM_CLOSE:
            u.DestroyWindow(ctypes.c_void_p(hwnd_v))
            return 0
        if msg == WM_DESTROY:
            # Only post WM_QUIT when shutting down; never during DComp->GDI HWND swap!
            if self._stop_evt.is_set():
                u.PostQuitMessage(0)
            return 0
        if msg == _WM_NCDESTROY:
            with _DCOMP_WNDPROC_LOCK:
                _DCOMP_HWND_MAP.pop(hwnd_v, None)
        return int(u.DefWindowProcW(hwnd_v, msg, wparam, lparam))

    def _create_native_win32_hwnd_locked(self, ex_style: int) -> int:
        if sys.platform != "win32":
            return 0

        u = _load_win_dll("user32", _configure_user32)
        k = _load_win_dll("kernel32", _configure_kernel32)
        if u is None or k is None:
            return 0

        cls_name = DCOMP_OVERLAY_CLASS_NAME if (ex_style & WS_EX_NOREDIRECTIONBITMAP) else GDI_OVERLAY_CLASS_NAME
        hinst = k.GetModuleHandleW(None)
        self._wndproc_ref = _ensure_dcomp_window_class(u, hinst, cls_name)

        self._vrect = _get_virtual_screen_rect(u)
        vx, vy, vw, vh = self._vrect
        hwnd_val = int(
            u.CreateWindowExW(
                ex_style,
                cls_name,
                "Simmy DirectComposition Overlay",
                WS_POPUP | WS_VISIBLE,
                vx,
                vy,
                vw,
                vh,
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        self._hwnd = hwnd_val
        self._hwnd_ex_style = ex_style if hwnd_val else 0
        if hwnd_val:
            with _DCOMP_WNDPROC_LOCK:
                _DCOMP_HWND_MAP[hwnd_val] = self
            u.ShowWindow(ctypes.c_void_p(hwnd_val), SW_SHOWNOACTIVATE)
        return hwnd_val

    def _win_thread_main(self, ready: queue.Queue[str | None]) -> None:
        if sys.platform != "win32":
            ready.put(None)
            return
        from ctypes import wintypes

        u = _load_win_dll("user32", _configure_user32)
        try:
            with self._lock:
                self._init_backend_locked()
            ready.put(None)
        except Exception as exc:
            ready.put(str(exc))
            return

        if u is None:
            return
        frame_dt = 1.0 / float(self._target_fps)
        msg = wintypes.MSG()
        try:
            while not self._stop_evt.is_set():
                while u.PeekMessageW(ctypes.byref(msg), None, 0, 0, PM_REMOVE):
                    if int(msg.message) == 0x0012:  # WM_QUIT
                        return
                    u.TranslateMessage(ctypes.byref(msg))
                    u.DispatchMessageW(ctypes.byref(msg))
                with self._lock:
                    self._wake_evt.clear()
                    animating = self._step_locked(self._clock())
                if not self._stop_evt.is_set():
                    self._wake_evt.wait(frame_dt if animating else 0.05)
        finally:
            with self._lock:
                if self._tree is not None:
                    self._tree.release_all()
                    self._tree = None
                if self._hwnd:
                    self._destroy_hwnd_locked(self._hwnd)


__all__ = [
    "BITMAPINFO",
    "BITMAPINFOHEADER",
    "BLENDFUNCTION",
    "CURSOR_SPRITE_SIZE",
    "ClickRippleState",
    "D2D1_COLOR_F",
    "D2D1_MATRIX_3X2_F",
    "D2D1_RECT_F",
    "D2DERR_RECREATE_TARGET",
    "D3D11_BOX",
    "D3D11_CREATE_DEVICE_BGRA_SUPPORT",
    "D3D11_SDK_VERSION",
    "D3D_DRIVER_TYPE_HARDWARE",
    "D3D_DRIVER_TYPE_WARP",
    "DEVICE_LOST_HRESULTS",
    "DWMWA_USE_HOSTBACKDROPBRUSH",
    "DXGI_ALPHA_MODE_PREMULTIPLIED",
    "DXGI_ERROR_DEVICE_REMOVED",
    "DXGI_ERROR_DEVICE_RESET",
    "DXGI_FORMAT_B8G8R8A8_UNORM",
    "DirectCompositionOverlay",
    "DirectCompositionTree",
    "FrameDiffGDIFallback",
    "GUID",
    "GhostCursorState",
    "IDCompositionDeviceVTable",
    "IDCompositionSurfaceVTable",
    "IDCompositionTargetVTable",
    "IDCompositionVirtualSurfaceVTable",
    "IDCompositionVisualVTable",
    "IID_ID2D1DeviceContext",
    "IID_ID3D11Texture2D",
    "IID_IDCompositionDesktopDevice",
    "IID_IDCompositionDevice",
    "IID_IDCompositionSurface",
    "IID_IDCompositionTarget",
    "IID_IDCompositionVirtualSurface",
    "IID_IDCompositionVisual",
    "IID_IDXGIDevice",
    "IID_IDXGISurface",
    "IS_WIN",
    "LWA_ALPHA",
    "LWA_COLORKEY",
    "MOOD_PALETTES",
    "OVERLAY_EX_STYLE_DCOMP",
    "OVERLAY_EX_STYLE_GDI",
    "OverlayAnnotation",
    "POINT",
    "RECT",
    "RGBQUAD",
    "RIPPLE_DIRTY_SIZE",
    "RIPPLE_DURATION_MS",
    "RIPPLE_END_RADIUS",
    "RIPPLE_MAX_ALPHA",
    "RIPPLE_START_RADIUS",
    "RTL_OSVERSIONINFOEXW",
    "RTL_OSVERSIONINFOW",
    "SIZE",
    "S_OK",
    "VTABLE_D3D11_CONTEXT_UPDATE_SUBRESOURCE",
    "VTABLE_DCOMP_DEVICE_COMMIT",
    "VTABLE_DCOMP_DEVICE_CREATE_ANIMATION",
    "VTABLE_DCOMP_DEVICE_CREATE_SCALE_TRANSFORM",
    "VTABLE_DCOMP_DEVICE_CREATE_SURFACE",
    "VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HANDLE",
    "VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HWND",
    "VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND",
    "VTABLE_DCOMP_DEVICE_CREATE_TRANSLATE_TRANSFORM",
    "VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE",
    "VTABLE_DCOMP_DEVICE_CREATE_VISUAL",
    "VTABLE_DCOMP_DEVICE_GET_FRAME_STATISTICS",
    "VTABLE_DCOMP_DEVICE_WAIT_FOR_COMMIT_COMPLETION",
    "VTABLE_DCOMP_SURFACE_BEGIN_DRAW",
    "VTABLE_DCOMP_SURFACE_END_DRAW",
    "VTABLE_DCOMP_SURFACE_RESUME_DRAW",
    "VTABLE_DCOMP_SURFACE_SCROLL",
    "VTABLE_DCOMP_SURFACE_SUSPEND_DRAW",
    "VTABLE_DCOMP_TARGET_SET_ROOT",
    "VTABLE_DCOMP_VIRTUAL_SURFACE_RESIZE",
    "VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM",
    "VTABLE_DCOMP_VISUAL_ADD_VISUAL",
    "VTABLE_DCOMP_VISUAL_REMOVE_ALL_VISUALS",
    "VTABLE_DCOMP_VISUAL_REMOVE_VISUAL",
    "VTABLE_DCOMP_VISUAL_SET_CONTENT",
    "VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT",
    "VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT",
    "VTABLE_IUNKNOWN_ADDREF",
    "VTABLE_IUNKNOWN_QUERYINTERFACE",
    "VTABLE_IUNKNOWN_RELEASE",
    "WDA_EXCLUDEFROMCAPTURE",
    "WDA_MONITOR",
    "WDA_NONE",
    "WIN10_2004_BUILD",
    "WIN11_21H2_BUILD",
    "WS_EX_LAYERED",
    "WS_EX_NOACTIVATE",
    "WS_EX_NOREDIRECTIONBITMAP",
    "WS_EX_TOOLWINDOW",
    "WS_EX_TOPMOST",
    "WS_EX_TRANSPARENT",
    "WindowsVersion",
    "apply_overlay_window_attributes",
    "clamp01",
    "compute_bgra_dirty_bbox",
    "ease_out_cubic",
    "get_windows_build",
    "get_windows_version",
    "glide_duration_ms",
    "is_device_lost_hr",
    "render_ghost_cursor_sprite",
    "render_mood_cursor_sprite",
    "supports_exclude_from_capture",
    "supports_host_backdrop_brush",
]
