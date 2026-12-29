"""Native Windows WebView2 Composition + Win11 HostBackdropBrush + Win32PillFallback host.

Pure Python ``ctypes`` — zero third-party native wrappers and zero unsigned binaries
(100% Windows 11 Smart App Control Enforce-mode compatible when paired with the
Microsoft-signed ``WebView2Loader.dll`` staged in ``brain\\webview2\\``).

Imports cleanly on Linux/macOS so all COM ABI layout, vtable dispatch, COM callback
lifetime pinning, crash-loop fallback, deferred focus, DPI bounds sync, and idle
suspend/resume tests execute offline with 0 skips.

COM vtable slots and IIDs are verified directly against official Microsoft
``Microsoft.Web.WebView2`` SDK ``1.0.4443.33`` (``WebView2.h``) and Windows SDK
``windows.ui.composition.h`` / ``windows.ui.composition.interop.h``.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import queue
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .win_wic import GUID, S_FALSE, S_OK

log = logging.getLogger("simmy.win_webview2")

IS_WIN = sys.platform == "win32"

# ===========================================================================
# 1. Cross-Platform Win32 / COM / WebView2 / WinRT Constants
# ===========================================================================

# Fixed-width Win32 scalar aliases (LLP64-safe on LP64 Linux).
BYTE = ctypes.c_ubyte
WORD = ctypes.c_uint16
DWORD = ctypes.c_uint32
UINT = ctypes.c_uint32
UINT32 = ctypes.c_uint32
ULONG = ctypes.c_uint32
LONG = ctypes.c_int32
INT = ctypes.c_int32
BOOL = ctypes.c_int32
HRESULT = ctypes.c_int32
INT64 = ctypes.c_int64
HWND = ctypes.c_void_p
HANDLE = ctypes.c_void_p
HMODULE = ctypes.c_void_p
HINSTANCE = ctypes.c_void_p
HICON = ctypes.c_void_p
HCURSOR = ctypes.c_void_p
HBRUSH = ctypes.c_void_p
HMENU = ctypes.c_void_p
HDC = ctypes.c_void_p
HMONITOR = ctypes.c_void_p
HSTRING = ctypes.c_void_p
WPARAM = ctypes.c_size_t
LPARAM = ctypes.c_ssize_t
LRESULT = ctypes.c_ssize_t

_CALLBACK_FACTORY: Any = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)


def _win_dll(name: str, *, use_last_error: bool = True) -> Any:
    """Load a Windows system DLL via ``ctypes.WinDLL`` (typed cleanly on Linux mypy)."""
    win_dll_cls = getattr(ctypes, "WinDLL", None)
    if win_dll_cls is None:
        raise OSError(f"ctypes.WinDLL unavailable on platform {sys.platform}")
    return win_dll_cls(name, use_last_error=use_last_error)


def _win_last_error() -> int:
    fn = getattr(ctypes, "get_last_error", None)
    return int(fn()) if callable(fn) else 0


# COM HRESULT constants
E_NOINTERFACE = -2147467262  # 0x80004002
E_POINTER = -2147467261  # 0x80004003
E_FAIL = -2147467259  # 0x80004005
E_INVALIDARG = -2147024809  # 0x80070057

COINIT_APARTMENTTHREADED = 0x2
RO_INIT_SINGLETHREADED = 0

# Secure DLL loading flags (NEVER bare LoadLibraryW)
LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR = 0x00000100
LOAD_LIBRARY_SEARCH_SYSTEM32 = 0x00000800
SAFE_LOAD_LIBRARY_FLAGS = LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32

# Windows OS build thresholds
WIN10_2004_BUILD = 19041
WIN11_BUILD_THRESHOLD = 22000

# Window display affinity flags (SetWindowDisplayAffinity)
WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

GWL_EXSTYLE = -20

# Evergreen WebView2 Runtime client GUID & registry keys
WEBVIEW2_RUNTIME_GUID = "{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}"
WEBVIEW2_REGISTRY_PATHS: tuple[tuple[str, str], ...] = (
    ("HKLM", rf"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_RUNTIME_GUID}"),
    ("HKLM", rf"SOFTWARE\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_RUNTIME_GUID}"),
    ("HKCU", rf"Software\Microsoft\EdgeUpdate\Clients\{WEBVIEW2_RUNTIME_GUID}"),
)

# Win32 window styles
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_CLIPSIBLINGS = 0x04000000
WS_CLIPCHILDREN = 0x02000000

WS_EX_TOPMOST = 0x00000008
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_NOREDIRECTIONBITMAP = 0x00200000
WS_EX_NOACTIVATE = 0x08000000

GLASS_WINDOW_STYLE = WS_POPUP | WS_CLIPSIBLINGS | WS_CLIPCHILDREN
GLASS_WINDOW_EX_STYLE = WS_EX_NOACTIVATE | WS_EX_NOREDIRECTIONBITMAP | WS_EX_TOPMOST | WS_EX_TOOLWINDOW
FALLBACK_PILL_STYLE = WS_POPUP | WS_CLIPSIBLINGS | WS_CLIPCHILDREN
FALLBACK_PILL_EX_STYLE = WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW

# Win32 messages & activation results
WM_DESTROY = 0x0002
WM_SIZE = 0x0005
WM_SETFOCUS = 0x0007
WM_PAINT = 0x000F
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_ERASEBKGND = 0x0014
WM_SETCURSOR = 0x0020
WM_MOUSEACTIVATE = 0x0021
WM_WINDOWPOSCHANGED = 0x0047
WM_NCHITTEST = 0x0084
WM_MOUSEMOVE = 0x0200
WM_LBUTTONDOWN = 0x0201
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONDOWN = 0x0204
WM_RBUTTONUP = 0x0205
WM_RBUTTONDBLCLK = 0x0206
WM_MBUTTONDOWN = 0x0207
WM_MBUTTONUP = 0x0208
WM_MBUTTONDBLCLK = 0x0209
WM_MOUSEWHEEL = 0x020A
WM_XBUTTONDOWN = 0x020B
WM_XBUTTONUP = 0x020C
WM_XBUTTONDBLCLK = 0x020D
WM_MOUSEHWHEEL = 0x020E
WM_EXITSIZEMOVE = 0x0232
WM_MOUSELEAVE = 0x02A3
WM_DPICHANGED = 0x02E0
WM_APP = 0x8000
WM_APP_DEFERRED_FOCUS = WM_APP + 42
WM_APP_CRASH_FALLBACK = WM_APP + 43
WM_APP_REQUEST_FOCUS = WM_APP + 44
WM_APP_DISPATCH_QUEUE = WM_APP + 45

MA_ACTIVATE = 1
MA_NOACTIVATE = 3

SW_HIDE = 0
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

HWND_TOPMOST = -1
HWND_NOTOPMOST = -2

MONITOR_DEFAULTTONEAREST = 2
IDC_ARROW = 32512
TRANSPARENT_BKMODE = 1
DT_LEFT = 0x00000000
DT_VCENTER = 0x00000004
DT_SINGLELINE = 0x00000020
DT_END_ELLIPSIS = 0x00008000

# DWM attributes (dwmapi.h)
DWMWA_USE_HOSTBACKDROPBRUSH = 17
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_SYSTEMBACKDROP_TYPE = 38

DWMWCP_ROUND = 2
DWMSBT_NONE = 1
DWMSBT_MAINWINDOW = 2
DWMSBT_TRANSIENTWINDOW = 3

# WinRT DispatcherQueueOptions enums (DispatcherQueue.h)
DQTYPE_THREAD_CURRENT = 2
DQTAT_COM_STA = 2

# WebView2 enums (WebView2.h 1.0.4443.33)
COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC = 0
COREWEBVIEW2_MOVE_FOCUS_REASON_NEXT = 1
COREWEBVIEW2_MOVE_FOCUS_REASON_PREVIOUS = 2

COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL = 0
COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW = 1

COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_DENY = 0
COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_ALLOW = 1
COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_DENY_CORS = 2

COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED = 0
COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED = 1
COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_UNRESPONSIVE = 2
COREWEBVIEW2_PROCESS_FAILED_KIND_FRAME_RENDER_PROCESS_EXITED = 3
COREWEBVIEW2_PROCESS_FAILED_KIND_GPU_PROCESS_EXITED = 6

COREWEBVIEW2_MOUSE_EVENT_KIND_MOVE = 512
COREWEBVIEW2_MOUSE_EVENT_KIND_LEFT_BUTTON_DOWN = 513
COREWEBVIEW2_MOUSE_EVENT_KIND_LEFT_BUTTON_UP = 514
COREWEBVIEW2_MOUSE_EVENT_KIND_LEFT_BUTTON_DOUBLE_CLICK = 515
COREWEBVIEW2_MOUSE_EVENT_KIND_RIGHT_BUTTON_DOWN = 516
COREWEBVIEW2_MOUSE_EVENT_KIND_RIGHT_BUTTON_UP = 517
COREWEBVIEW2_MOUSE_EVENT_KIND_RIGHT_BUTTON_DOUBLE_CLICK = 518
COREWEBVIEW2_MOUSE_EVENT_KIND_MIDDLE_BUTTON_DOWN = 519
COREWEBVIEW2_MOUSE_EVENT_KIND_MIDDLE_BUTTON_UP = 520
COREWEBVIEW2_MOUSE_EVENT_KIND_MIDDLE_BUTTON_DOUBLE_CLICK = 521
COREWEBVIEW2_MOUSE_EVENT_KIND_WHEEL = 522
COREWEBVIEW2_MOUSE_EVENT_KIND_X_BUTTON_DOWN = 523
COREWEBVIEW2_MOUSE_EVENT_KIND_X_BUTTON_UP = 524
COREWEBVIEW2_MOUSE_EVENT_KIND_X_BUTTON_DOUBLE_CLICK = 525
COREWEBVIEW2_MOUSE_EVENT_KIND_HORIZONTAL_WHEEL = 526
COREWEBVIEW2_MOUSE_EVENT_KIND_LEAVE = 675

_WIN32_TO_WV2_MOUSE_EVENT: dict[int, int] = {
    WM_MOUSEMOVE: COREWEBVIEW2_MOUSE_EVENT_KIND_MOVE,
    WM_LBUTTONDOWN: COREWEBVIEW2_MOUSE_EVENT_KIND_LEFT_BUTTON_DOWN,
    WM_LBUTTONUP: COREWEBVIEW2_MOUSE_EVENT_KIND_LEFT_BUTTON_UP,
    WM_LBUTTONDBLCLK: COREWEBVIEW2_MOUSE_EVENT_KIND_LEFT_BUTTON_DOUBLE_CLICK,
    WM_RBUTTONDOWN: COREWEBVIEW2_MOUSE_EVENT_KIND_RIGHT_BUTTON_DOWN,
    WM_RBUTTONUP: COREWEBVIEW2_MOUSE_EVENT_KIND_RIGHT_BUTTON_UP,
    WM_RBUTTONDBLCLK: COREWEBVIEW2_MOUSE_EVENT_KIND_RIGHT_BUTTON_DOUBLE_CLICK,
    WM_MBUTTONDOWN: COREWEBVIEW2_MOUSE_EVENT_KIND_MIDDLE_BUTTON_DOWN,
    WM_MBUTTONUP: COREWEBVIEW2_MOUSE_EVENT_KIND_MIDDLE_BUTTON_UP,
    WM_MBUTTONDBLCLK: COREWEBVIEW2_MOUSE_EVENT_KIND_MIDDLE_BUTTON_DOUBLE_CLICK,
    WM_MOUSEWHEEL: COREWEBVIEW2_MOUSE_EVENT_KIND_WHEEL,
    WM_XBUTTONDOWN: COREWEBVIEW2_MOUSE_EVENT_KIND_X_BUTTON_DOWN,
    WM_XBUTTONUP: COREWEBVIEW2_MOUSE_EVENT_KIND_X_BUTTON_UP,
    WM_XBUTTONDBLCLK: COREWEBVIEW2_MOUSE_EVENT_KIND_X_BUTTON_DOUBLE_CLICK,
    WM_MOUSEHWHEEL: COREWEBVIEW2_MOUSE_EVENT_KIND_HORIZONTAL_WHEEL,
    WM_MOUSELEAVE: COREWEBVIEW2_MOUSE_EVENT_KIND_LEAVE,
}

# ===========================================================================
# 2. Cross-Platform Win32 / WebView2 / WinRT ABI Structs
#    Natural MSVC alignment on every structure — NEVER set `_pack_ = 1`.
# ===========================================================================


class COREWEBVIEW2_COLOR(ctypes.Structure):
    """4-byte WebView2 color struct (`BYTE A, R, G, B`, passed by value)."""

    _fields_ = [
        ("A", BYTE),
        ("R", BYTE),
        ("G", BYTE),
        ("B", BYTE),
    ]


TRANSPARENT_COLOR = COREWEBVIEW2_COLOR(0, 0, 0, 0)


class RECT(ctypes.Structure):
    """16-byte Win32 RECT structure."""

    _fields_ = [
        ("left", LONG),
        ("top", LONG),
        ("right", LONG),
        ("bottom", LONG),
    ]


class POINT(ctypes.Structure):
    """8-byte Win32 POINT structure."""

    _fields_ = [
        ("x", LONG),
        ("y", LONG),
    ]


class EventRegistrationToken(ctypes.Structure):
    """8-byte WinRT/WebView2 EventRegistrationToken (`__int64 value`)."""

    _fields_ = [("value", INT64)]


class Vector2(ctypes.Structure):
    """8-byte Windows.Foundation.Numerics.Vector2 (`float x, y`)."""

    _fields_ = [
        ("x", ctypes.c_float),
        ("y", ctypes.c_float),
    ]


class DispatcherQueueOptions(ctypes.Structure):
    """12-byte WinRT DispatcherQueueOptions structure."""

    _fields_ = [
        ("dwSize", DWORD),
        ("threadType", INT),
        ("apartmentType", INT),
    ]


class RTL_OSVERSIONINFOW(ctypes.Structure):
    """276-byte ntdll!RtlGetVersion output struct (UTF-16 WCHAR[128] safe on Linux)."""

    _fields_ = [
        ("dwOSVersionInfoSize", DWORD),
        ("dwMajorVersion", DWORD),
        ("dwMinorVersion", DWORD),
        ("dwBuildNumber", DWORD),
        ("dwPlatformId", DWORD),
        ("szCSDVersion", WORD * 128),
    ]


class MONITORINFO(ctypes.Structure):
    """40-byte Win32 MONITORINFO structure."""

    _fields_ = [
        ("cbSize", DWORD),
        ("rcMonitor", RECT),
        ("rcWork", RECT),
        ("dwFlags", DWORD),
    ]


class MSG(ctypes.Structure):
    """Win32 message queue structure."""

    _fields_ = [
        ("hwnd", HWND),
        ("message", UINT),
        ("wParam", WPARAM),
        ("lParam", LPARAM),
        ("time", DWORD),
        ("pt", POINT),
    ]


class PAINTSTRUCT(ctypes.Structure):
    """Win32 BeginPaint / EndPaint structure."""

    _fields_ = [
        ("hdc", HDC),
        ("fErase", BOOL),
        ("rcPaint", RECT),
        ("fRestore", BOOL),
        ("fIncUpdate", BOOL),
        ("rgbReserved", BYTE * 32),
    ]


_WNDPROC_TYPE = _CALLBACK_FACTORY(LRESULT, HWND, UINT, WPARAM, LPARAM)


class WNDCLASSEXW(ctypes.Structure):
    """Win32 RegisterClassExW structure."""

    _fields_ = [
        ("cbSize", UINT),
        ("style", UINT),
        ("lpfnWndProc", _WNDPROC_TYPE),
        ("cbClsExtra", INT),
        ("cbWndExtra", INT),
        ("hInstance", HINSTANCE),
        ("hIcon", HICON),
        ("hCursor", HCURSOR),
        ("hbrBackground", HBRUSH),
        ("lpszMenuName", ctypes.c_wchar_p),
        ("lpszClassName", ctypes.c_wchar_p),
        ("hIconSm", HICON),
    ]


# ===========================================================================
# 3. Verified WebView2 & WinRT Composition COM GUIDs and 0-Based Vtable Slots
# ===========================================================================

IID_IUnknown = GUID.from_string("{00000000-0000-0000-c000-000000000046}")

# Microsoft.Web.WebView2 1.0.4443.33 WebView2.h GUIDs
IID_ICoreWebView2Environment = GUID.from_string("{b96d755e-0319-4e92-a296-23436f46a1fc}")
IID_ICoreWebView2Environment3 = GUID.from_string("{80a22ae3-be7c-4ce2-afe1-5a50056cdeeb}")
IID_ICoreWebView2Controller = GUID.from_string("{4d00c0d1-9434-4eb6-8078-8697a560334f}")
IID_ICoreWebView2Controller2 = GUID.from_string("{c979903e-d4ca-4228-92eb-47ee3fa96eab}")
IID_ICoreWebView2CompositionController = GUID.from_string("{3df9b733-b9ae-4a15-86b4-eb9ee9826469}")
IID_ICoreWebView2 = GUID.from_string("{76eceacb-0462-4d94-ac83-423a6793775e}")
IID_ICoreWebView2_3 = GUID.from_string("{a0d6df20-3b92-416d-aa0c-437a9c727857}")
IID_ICoreWebView2_19 = GUID.from_string("{6921f954-79b0-437f-a997-c85811897c68}")
IID_ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler = GUID.from_string(
    "{4e8a3389-c9d8-4bd2-b6b5-124fee6cc14d}"
)
IID_ICoreWebView2CreateCoreWebView2CompositionControllerCompletedHandler = GUID.from_string(
    "{02fab84b-1428-4fb7-ad45-1b2e64736184}"
)
IID_ICoreWebView2WebMessageReceivedEventHandler = GUID.from_string("{57213f19-00e6-49fa-8e07-898ea01ecbd2}")
IID_ICoreWebView2WebMessageReceivedEventArgs = GUID.from_string("{0f99a40c-e962-4207-9e92-e3d542eff849}")
IID_ICoreWebView2ProcessFailedEventHandler = GUID.from_string("{79e0aea4-990b-42d9-aa1d-0fcc2e5bc7f1}")
IID_ICoreWebView2ProcessFailedEventArgs = GUID.from_string("{8155a9a4-1474-4a86-8cae-151b0fa6b8ca}")
IID_ICoreWebView2TrySuspendCompletedHandler = GUID.from_string("{00f206a7-9d17-4605-91f6-4e8e4de192e3}")

# WinRT Windows.UI.Composition GUIDs (windows.ui.composition.h / .interop.h)
IID_ICompositor = GUID.from_string("{b403ca50-7f8c-4e83-985f-cc45060036d8}")
IID_ICompositor3 = GUID.from_string("{c9dd8ef0-6eb1-4e3c-a658-675d9c64d4ab}")
IID_ICompositor5 = GUID.from_string("{48ea31ad-7fcd-4076-a79c-90cc4b852c9b}")
IID_ICompositor6 = GUID.from_string("{7a38b2bd-cec8-4eeb-830f-d8d07aedebc3}")
IID_ICompositorDesktopInterop = GUID.from_string("{29e691fa-4567-4dca-b319-d0f207eb6807}")
IID_ICompositionTarget = GUID.from_string("{a1bea8ba-d726-4663-8129-6b5e7927ffa6}")
IID_IContainerVisual = GUID.from_string("{02f6bc74-ed20-4773-afe6-d49b4a93db32}")
IID_IVisualCollection = GUID.from_string("{8b745505-fd3e-4a98-84a8-e949468c6bcb}")
IID_ISpriteVisual = GUID.from_string("{08e05581-1ad1-4f97-9757-402d76e4233b}")
IID_IVisual = GUID.from_string("{117e202d-a859-4c89-873b-c2aa566788e3}")
IID_ICompositionRoundedRectangleGeometry = GUID.from_string("{8770c822-1d50-4b8b-b013-7c9a0e46935f}")
IID_ICompositionGeometry = GUID.from_string("{e985217c-6a17-4207-abd8-5fd3dd612a9d}")
IID_ICompositionGeometricClip = GUID.from_string("{c840b581-81c9-4444-a2c1-ccaece3a50e5}")
IID_ICompositionClip = GUID.from_string("{1ccd2a52-cfc7-4ace-9983-146bb8eb6a3c}")
IID_ICompositionBrush = GUID.from_string("{ab0d7608-30c0-40e9-b568-b60a6bd1fb46}")
IID_ICompositionEffectBrush = GUID.from_string("{bf7f795e-83cc-44bf-a447-3e3c071789ec}")
IID_IInspectable = GUID.from_string("{af86e2e0-b12d-4c6a-9c5a-d7aa65101e90}")
IID_IGraphicsEffect = GUID.from_string("{cb51c0ce-8fe6-4636-b202-861faa07d8f3}")
IID_IGraphicsEffectSource = GUID.from_string("{2d8f9ddc-4339-4eb9-9216-f9deb75658a2}")
IID_IGraphicsEffectD2D1Interop = GUID.from_string("{2fc57384-a068-44d7-a331-30982fcf7177}")
CLSID_D2D1GaussianBlur = GUID.from_string("{1feb6d69-2fe6-4ac9-8c58-1d7f93e7a6a5}")
IID_IPropertyValueStatics = GUID.from_string("{629bdbc8-d932-4ff4-96b9-8d96c5c1e858}")
IID_ICompositionEffectSourceParameterFactory = GUID.from_string("{b3d9f276-aba3-4724-acf3-d0397464db1c}")

# DirectComposition fallback GUID (dcomp.h)
IID_IDCompositionDevice = GUID.from_string("{c37ea93a-e7aa-450d-b16f-9746cb0407f3}")

# Exact 0-based COM vtable slot indices — verified directly from Microsoft.Web.WebView2 1.0.4443.33 WebView2.h
VTABLE_IUNKNOWN_QUERYINTERFACE = 0
VTABLE_IUNKNOWN_ADDREF = 1
VTABLE_IUNKNOWN_RELEASE = 2
VTABLE_HANDLER_INVOKE = 3

# ICoreWebView2Environment / Environment2 / Environment3 (11 total slots: 0..10)
VTABLE_ENV_CREATE_CONTROLLER = 3
VTABLE_ENV3_CREATE_COMPOSITION_CONTROLLER = 9
VTABLE_ENV3_CREATE_POINTER_INFO = 10

# ICoreWebView2Controller (26 total slots: 0..25) & ICoreWebView2Controller2 (28 total slots: 0..27)
VTABLE_CTRL_GET_IS_VISIBLE = 3
VTABLE_CTRL_PUT_IS_VISIBLE = 4
VTABLE_CTRL_GET_BOUNDS = 5
VTABLE_CTRL_PUT_BOUNDS = 6
VTABLE_CTRL_SET_BOUNDS_AND_ZOOM_FACTOR = 11
VTABLE_CTRL_MOVE_FOCUS = 12
VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED = 23
VTABLE_CTRL_CLOSE = 24
VTABLE_CTRL_GET_COREWEBVIEW2 = 25
VTABLE_CTRL2_GET_DEFAULT_BACKGROUND_COLOR = 26
VTABLE_CTRL2_PUT_DEFAULT_BACKGROUND_COLOR = 27

# ICoreWebView2CompositionController (11 total slots: 0..10)
VTABLE_COMP_GET_ROOT_VISUAL_TARGET = 3
VTABLE_COMP_PUT_ROOT_VISUAL_TARGET = 4
VTABLE_COMP_SEND_MOUSE_INPUT = 5
VTABLE_COMP_SEND_POINTER_INPUT = 6
VTABLE_COMP_GET_CURSOR = 7
VTABLE_COMP_GET_SYSTEM_CURSOR_ID = 8
VTABLE_COMP_ADD_CURSOR_CHANGED = 9
VTABLE_COMP_REMOVE_CURSOR_CHANGED = 10

# ICoreWebView2 (61 total slots: 0..60)
VTABLE_WV2_GET_SETTINGS = 3
VTABLE_WV2_NAVIGATE = 5
VTABLE_WV2_NAVIGATE_TO_STRING = 6
VTABLE_WV2_ADD_PROCESS_FAILED = 25
VTABLE_WV2_REMOVE_PROCESS_FAILED = 26
VTABLE_WV2_POST_WEB_MESSAGE_AS_JSON = 32
VTABLE_WV2_ADD_WEB_MESSAGE_RECEIVED = 34
VTABLE_WV2_REMOVE_WEB_MESSAGE_RECEIVED = 35

# ICoreWebView2_3 (73 total slots: 0..72)
VTABLE_WV2_3_TRY_SUSPEND = 68
VTABLE_WV2_3_RESUME = 69
VTABLE_WV2_3_GET_IS_SUSPENDED = 70
VTABLE_WV2_3_SET_VIRTUAL_HOST_NAME_TO_FOLDER_MAPPING = 71
VTABLE_WV2_3_CLEAR_VIRTUAL_HOST_NAME_TO_FOLDER_MAPPING = 72

# ICoreWebView2_19 (121 total slots: 0..120)
VTABLE_WV2_19_GET_MEMORY_USAGE_TARGET_LEVEL = 119
VTABLE_WV2_19_PUT_MEMORY_USAGE_TARGET_LEVEL = 120

# Event args & settings interfaces
VTABLE_MSG_ARGS_GET_SOURCE = 3
VTABLE_MSG_ARGS_GET_WEB_MESSAGE_AS_JSON = 4
VTABLE_PROC_FAILED_ARGS_GET_KIND = 3
VTABLE_SETTINGS_PUT_IS_SCRIPT_ENABLED = 4
VTABLE_SETTINGS_PUT_IS_WEB_MESSAGE_ENABLED = 6
VTABLE_SETTINGS_PUT_IS_STATUS_BAR_ENABLED = 10
VTABLE_SETTINGS_PUT_ARE_DEV_TOOLS_ENABLED = 12
VTABLE_SETTINGS_PUT_ARE_DEFAULT_CONTEXT_MENUS_ENABLED = 14
VTABLE_SETTINGS_PUT_IS_ZOOM_CONTROL_ENABLED = 18

# WinRT Windows.UI.Composition 0-based vtable slots (IInspectable = 0..5)
VTABLE_COMPOSITOR_CREATE_CONTAINER_VISUAL = 9
VTABLE_COMPOSITOR_CREATE_EFFECT_FACTORY = 11
VTABLE_COMPOSITOR_CREATE_SPRITE_VISUAL = 22
VTABLE_COMPOSITOR3_CREATE_HOST_BACKDROP_BRUSH = 6
VTABLE_COMPOSITOR5_CREATE_ROUNDED_RECT_GEOMETRY = 20
VTABLE_COMPOSITOR6_CREATE_GEOMETRIC_CLIP = 6
VTABLE_COMPOSITOR6_CREATE_GEOMETRIC_CLIP_WITH_GEOMETRY = 7
VTABLE_COMPOSITOR_DESKTOP_INTEROP_CREATE_TARGET = 3
VTABLE_COMPOSITION_TARGET_PUT_ROOT = 7
VTABLE_EFFECT_FACTORY_CREATE_BRUSH = 6
VTABLE_EFFECT_BRUSH_SET_SOURCE_PARAMETER = 7
VTABLE_PROPERTY_VALUE_CREATE_UINT32 = 11
VTABLE_PROPERTY_VALUE_CREATE_SINGLE = 14
VTABLE_EFFECT_SRC_PARAM_FACTORY_CREATE = 6
VTABLE_CONTAINER_VISUAL_GET_CHILDREN = 6
VTABLE_VISUAL_COLLECTION_INSERT_AT_BOTTOM = 8
VTABLE_VISUAL_COLLECTION_INSERT_AT_TOP = 9
VTABLE_SPRITE_VISUAL_PUT_BRUSH = 7
VTABLE_VISUAL_PUT_CLIP = 15
VTABLE_VISUAL_PUT_SIZE = 36
VTABLE_ROUNDED_RECT_PUT_CORNER_RADIUS = 7
VTABLE_ROUNDED_RECT_PUT_SIZE = 11
VTABLE_GEOMETRIC_CLIP_PUT_GEOMETRY = 7

# DirectComposition fallback slots (IDCompositionDevice, IDCompositionTarget)
VTABLE_DCOMP_DEVICE_COMMIT = 3
VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND = 6
VTABLE_DCOMP_DEVICE_CREATE_VISUAL = 7
VTABLE_DCOMP_TARGET_SET_ROOT = 3


# ===========================================================================
# 4. Low-Level Cross-Platform COM Vtable Helpers
# ===========================================================================


def _com_call(
    ptr: int | ctypes.c_void_p,
    slot: int,
    restype: Any,
    argtypes: Sequence[Any],
    *args: Any,
) -> Any:
    """Invoke a 0-based COM vtable slot on an arbitrary interface pointer."""
    raw = int(ptr.value or 0) if isinstance(ptr, ctypes.c_void_p) else int(ptr)
    if not raw:
        raise ValueError("null COM interface pointer")
    vtable_ptr = ctypes.cast(raw, ctypes.POINTER(ctypes.c_void_p))[0]
    if not vtable_ptr:
        raise ValueError("null COM vtable pointer")
    fn_ptr = ctypes.cast(vtable_ptr, ctypes.POINTER(ctypes.c_void_p))[slot]
    if not fn_ptr:
        raise ValueError(f"null COM vtable entry at slot {slot}")
    fn = _CALLBACK_FACTORY(restype, ctypes.c_void_p, *argtypes)(fn_ptr)
    return fn(raw, *args)


def _com_query_interface_hr(ptr: int, iid: GUID) -> tuple[int, int]:
    """Call `IUnknown::QueryInterface` and return `(hr, out_ptr)`."""
    if not ptr:
        return (E_POINTER, 0)
    out = ctypes.c_void_p(0)
    hr = int(
        _com_call(
            ptr,
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            HRESULT,
            (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)),
            ctypes.byref(iid),
            ctypes.byref(out),
        )
    )
    return (hr, int(out.value or 0) if hr == S_OK else 0)


def _com_query_interface(ptr: int, iid: GUID) -> int | None:
    """Call `IUnknown::QueryInterface` and return pointer on `S_OK`, else `None`."""
    hr, out = _com_query_interface_hr(ptr, iid)
    return out if (hr == S_OK and out) else None


def _com_addref(ptr: int | None) -> int:
    if not ptr:
        return 0
    return int(_com_call(ptr, VTABLE_IUNKNOWN_ADDREF, ULONG, ()))


def _com_release(ptr: int | None) -> int:
    if not ptr:
        return 0
    return int(_com_call(ptr, VTABLE_IUNKNOWN_RELEASE, ULONG, ()))


# ===========================================================================
# 5. COM Callback Lifetime Pinning (`ComCallbackPinTable`)
# ===========================================================================


class _ComCallbackObject(ctypes.Structure):
    """Minimal COM object layout whose first pointer is `lpVtbl`."""

    _fields_ = [("lpVtbl", ctypes.c_void_p)]


@dataclass
class _PinnedComEntry:
    obj: _ComCallbackObject
    vtable: Any
    callbacks: list[Any]
    supported_iids: frozenset[bytes]
    refcount: int = 1


class ComCallbackPinTable:
    """Pins ctypes COM callback structs, vtables, and closures across async COM lifecycles.

    Entries are keyed by ``ctypes.addressof(obj)`` with lock-protected reference counting:
    ``AddRef`` increments the count and ``Release`` unpins the entry ONLY when the count
    reaches ``0``. Unknown IIDs in ``QueryInterface`` zero ``*ppv`` and return ``E_NOINTERFACE``.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._entries: dict[int, _PinnedComEntry] = {}

    @property
    def pinned_count(self) -> int:
        with self._lock:
            return len(self._entries)

    def is_pinned(self, addr: int) -> bool:
        with self._lock:
            return int(addr) in self._entries

    def refcount(self, addr: int) -> int:
        with self._lock:
            entry = self._entries.get(int(addr))
            return entry.refcount if entry is not None else 0

    def add_ref(self, addr: int) -> int:
        with self._lock:
            entry = self._entries.get(int(addr))
            if entry is None:
                return 0
            entry.refcount += 1
            return entry.refcount

    def release(self, addr: int) -> int:
        with self._lock:
            key = int(addr)
            entry = self._entries.get(key)
            if entry is None:
                return 0
            entry.refcount -= 1
            if entry.refcount <= 0:
                del self._entries[key]
                return 0
            return entry.refcount

    def create_handler(
        self,
        supported_iids: Iterable[GUID],
        invoke_fn: Callable[..., int],
        invoke_argtypes: Sequence[Any],
    ) -> int:
        """Allocate and pin a 4-slot COM callback handler (`QI`, `AddRef`, `Release`, `Invoke`)."""
        iid_bytes = frozenset({IID_IUnknown.to_bytes(), *(g.to_bytes() for g in supported_iids)})

        qi_type = _CALLBACK_FACTORY(
            HRESULT,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        addref_type = _CALLBACK_FACTORY(ULONG, ctypes.c_void_p)
        release_type = _CALLBACK_FACTORY(ULONG, ctypes.c_void_p)
        invoke_type = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, *invoke_argtypes)

        def _qi(this_ptr: int, riid_ptr: int, ppv_ptr: Any) -> int:
            if not ppv_ptr:
                return E_POINTER
            ppv_ptr[0] = 0
            if not riid_ptr:
                return E_INVALIDARG
            raw_iid = ctypes.string_at(riid_ptr, 16)
            with self._lock:
                entry = self._entries.get(int(this_ptr))
                if entry is None or raw_iid not in entry.supported_iids:
                    return E_NOINTERFACE
                entry.refcount += 1
            ppv_ptr[0] = int(this_ptr)
            return S_OK

        def _addref(this_ptr: int) -> int:
            return self.add_ref(int(this_ptr))

        def _release(this_ptr: int) -> int:
            return self.release(int(this_ptr))

        def _invoke(this_ptr: int, *args: Any) -> int:
            try:
                res = invoke_fn(*args)
                return S_OK if res is None else int(res)
            except Exception as exc:
                log.warning("WebView2 COM callback exception: %s", exc)
                return E_FAIL

        qi_cb = qi_type(_qi)
        addref_cb = addref_type(_addref)
        release_cb = release_type(_release)
        invoke_cb = invoke_type(_invoke)

        vtable = (ctypes.c_void_p * 4)(
            ctypes.cast(qi_cb, ctypes.c_void_p).value,
            ctypes.cast(addref_cb, ctypes.c_void_p).value,
            ctypes.cast(release_cb, ctypes.c_void_p).value,
            ctypes.cast(invoke_cb, ctypes.c_void_p).value,
        )
        obj = _ComCallbackObject(ctypes.addressof(vtable))
        addr = ctypes.addressof(obj)
        with self._lock:
            self._entries[addr] = _PinnedComEntry(
                obj=obj,
                vtable=vtable,
                callbacks=[qi_cb, addref_cb, release_cb, invoke_cb],
                supported_iids=iid_bytes,
                refcount=1,
            )
        return addr

    def clear(self) -> None:
        """Drop all pinned COM handlers during final teardown."""
        with self._lock:
            self._entries.clear()


# Module-level pin table fallback for standalone async ``TrySuspend`` callbacks
# so handlers remain pinned until WebView2 calls ``Release()`` asynchronously.
_GLOBAL_SUSPEND_PINS = ComCallbackPinTable()


# ===========================================================================
# 6. Windows Build Detection, Secure Loader Lookup & Load, Evergreen Check
# ===========================================================================


def get_windows_build() -> int:
    """Return the Windows OS build number (e.g. ``22631`` on Win11) or ``0`` off Windows.

    Reuses ``simmy.win_dcomp.get_windows_build`` when present, with a direct
    ``ntdll!RtlGetVersion`` fallback so this module stays self-contained.
    """
    try:
        from . import win_dcomp  # type: ignore[attr-defined]

        fn = getattr(win_dcomp, "get_windows_build", None)
        if callable(fn):
            return int(fn())
    except Exception:
        pass

    if not IS_WIN:
        return 0
    try:
        ntdll = _win_dll("ntdll", use_last_error=False)
        ntdll.RtlGetVersion.argtypes = [ctypes.POINTER(RTL_OSVERSIONINFOW)]
        ntdll.RtlGetVersion.restype = LONG
        info = RTL_OSVERSIONINFOW()
        info.dwOSVersionInfoSize = ctypes.sizeof(RTL_OSVERSIONINFOW)
        if ntdll.RtlGetVersion(ctypes.byref(info)) == 0:
            return int(info.dwBuildNumber)
    except Exception as exc:
        log.debug("RtlGetVersion failed: %s", exc)
    return 0


def supports_host_backdrop_brush(build: int | None = None) -> bool:
    """Return ``True`` on Windows 11 (``build >= 22000``) where ``HostBackdropBrush`` works."""
    if build is not None:
        return int(build) >= WIN11_BUILD_THRESHOLD
    try:
        from . import win_dcomp  # type: ignore[attr-defined]

        fn = getattr(win_dcomp, "supports_host_backdrop_brush", None)
        if callable(fn):
            return bool(fn())
    except Exception:
        pass
    return get_windows_build() >= WIN11_BUILD_THRESHOLD


def find_webview2_loader(
    *,
    install_root: Path | None = None,
    executable: Path | None = None,
    repo_root: Path | None = None,
) -> Path | None:
    """Locate Microsoft-signed ``WebView2Loader.dll`` in ``brain\\webview2\\`` or dev staging."""
    candidates: list[Path] = []
    if install_root is not None:
        candidates.append(Path(install_root) / "brain" / "webview2" / "WebView2Loader.dll")

    exe = Path(executable if executable is not None else sys.executable).resolve()
    # Installed MSI/portable layout: <install_root>\brain\python\pythonw.exe
    candidates.append(exe.parent.parent / "webview2" / "WebView2Loader.dll")
    candidates.append(exe.parent.parent.parent / "brain" / "webview2" / "WebView2Loader.dll")

    base = Path(repo_root) if repo_root is not None else Path(__file__).resolve().parent.parent.parent
    candidates.append(base / "packaging" / "windows" / "out" / "stage" / "brain" / "webview2" / "WebView2Loader.dll")
    candidates.append(base / "brain" / "webview2" / "WebView2Loader.dll")
    if install_root is None and repo_root is None:
        local_app = os.environ.get("LOCALAPPDATA", "")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "Simmy" / "brain" / "webview2" / "WebView2Loader.dll")

    seen: set[Path] = set()
    for path in candidates:
        if path in seen:
            continue
        seen.add(path)
        if path.is_file():
            return path
    return None


def load_webview2_loader(path: Path, *, kernel32: Any | None = None) -> int:
    """Load ``WebView2Loader.dll`` via ``LoadLibraryExW`` with strict DLL search flags.

    Always passes ``LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32``
    (``0x00000900``) and NEVER calls bare ``LoadLibraryW``.
    """
    dll_path = Path(path).resolve()
    if not dll_path.is_file():
        raise FileNotFoundError(f"WebView2Loader.dll not found: {dll_path}")

    k32 = kernel32
    if k32 is None:
        if not IS_WIN:
            raise OSError("Loading WebView2Loader.dll requires Windows")
        k32 = _win_dll("kernel32")

    load_ex = k32.LoadLibraryExW
    if hasattr(load_ex, "argtypes"):
        with contextlib.suppress(TypeError, AttributeError):
            load_ex.argtypes = [ctypes.c_wchar_p, HANDLE, DWORD]
            load_ex.restype = HMODULE

    handle = load_ex(str(dll_path), None, SAFE_LOAD_LIBRARY_FLAGS)
    handle_int = int(handle or 0)
    if not handle_int:
        err = _win_last_error() if IS_WIN else 0
        raise OSError(err, f"LoadLibraryExW failed for {dll_path}")
    return handle_int


def is_webview2_runtime_installed(*, winreg_mod: Any | None = None) -> bool:
    """Return ``True`` if Microsoft Edge WebView2 Evergreen Runtime is registered."""
    reg = winreg_mod
    if reg is None:
        if not IS_WIN:
            return False
        try:
            import winreg as _winreg  # type: ignore[import-not-found]

            reg = _winreg
        except ImportError:
            return False

    roots = {
        "HKLM": getattr(reg, "HKEY_LOCAL_MACHINE", None),
        "HKCU": getattr(reg, "HKEY_CURRENT_USER", None),
    }
    for root_name, subkey in WEBVIEW2_REGISTRY_PATHS:
        root_key = roots.get(root_name)
        if root_key is None:
            continue
        try:
            with reg.OpenKey(root_key, subkey) as key:
                val, _kind = reg.QueryValueEx(key, "pv")
                ver = str(val or "").strip()
                if ver and ver != "0.0.0.0":
                    return True
        except OSError:
            continue
    return False


# ===========================================================================
# 7. Crash-Loop Fallback Guard & Window / DPI / Focus / Idle Policies
# ===========================================================================


class CrashLoopGuard:
    """Trips fallback when ``>= max_crashes`` WebView2 process failures occur in ``window_s``."""

    def __init__(
        self,
        *,
        max_crashes: int = 2,
        window_s: float = 60.0,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.max_crashes = max(1, int(max_crashes))
        self.window_s = max(0.1, float(window_s))
        self._clock = clock or time.monotonic
        self._lock = threading.Lock()
        self._timestamps: list[float] = []
        self._tripped = False

    @property
    def tripped(self) -> bool:
        with self._lock:
            return self._tripped

    def crash_count(self, *, now: float | None = None) -> int:
        ts = float(self._clock() if now is None else now)
        cutoff = ts - self.window_s
        with self._lock:
            self._timestamps = [t for t in self._timestamps if t >= cutoff]
            return len(self._timestamps)

    def record_crash(self, now: float | None = None) -> bool:
        """Record a crash timestamp and return ``True`` when the fallback threshold is reached."""
        ts = float(self._clock() if now is None else now)
        cutoff = ts - self.window_s
        with self._lock:
            self._timestamps = [t for t in self._timestamps if t >= cutoff]
            self._timestamps.append(ts)
            if len(self._timestamps) >= self.max_crashes:
                self._tripped = True
                return True
            return False

    def reset(self) -> None:
        with self._lock:
            self._timestamps.clear()
            self._tripped = False


def clamp_window_position(
    x: int,
    y: int,
    width: int,
    height: int,
    work_area: tuple[int, int, int, int],
) -> tuple[int, int]:
    """Clamp top-left ``(x, y)`` into the monitor work area ``(left, top, right, bottom)``."""
    wa_left, wa_top, wa_right, wa_bottom = (int(v) for v in work_area)
    w = max(1, int(width))
    h = max(1, int(height))
    max_x = max(wa_left, wa_right - w)
    max_y = max(wa_top, wa_bottom - h)
    return (min(max(int(x), wa_left), max_x), min(max(int(y), wa_top), max_y))


def point_in_zones(x: int, y: int, zones: Sequence[tuple[int, int, int, int]]) -> bool:
    """Return ``True`` if client coordinate ``(x, y)`` lies inside any ``(x0, y0, x1, y1)`` zone."""
    for x0, y0, x1, y1 in zones:
        if x0 <= x <= x1 and y0 <= y <= y1:
            return True
    return False


def parse_web_message_json(raw_json: str) -> dict[str, Any] | None:
    """Decode a WebView2 ``TryGetWebMessageAsJson`` payload into a dict.

    Unwraps both direct ``chrome.webview.postMessage(obj)`` JSON objects and
    legacy double-encoded ``chrome.webview.postMessage(JSON.stringify(obj))``
    JSON strings.
    """
    try:
        parsed: Any = json.loads(raw_json)
        if isinstance(parsed, str):
            parsed = json.loads(parsed)
    except (ValueError, TypeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def extract_wheel_delta_u32(wparam: int) -> int:
    """Extract the signed 16-bit Win32 wheel delta and sign-extend to ``UINT32``.

    ``ICoreWebView2CompositionController::SendMouseInput`` expects a ``UINT32``
    carrying the signed 32-bit wheel delta (so ``-120`` becomes ``0xFFFFFF88``
    rather than ``+65416``).
    """
    raw = (int(wparam) >> 16) & 0xFFFF
    signed = raw - 0x10000 if raw >= 0x8000 else raw
    return signed & 0xFFFFFFFF


def apply_capture_exclusion(
    hwnd: int,
    *,
    exclude_capture: bool = True,
    build: int | None = None,
    user32: Any | None = None,
    env: Mapping[str, str] | None = None,
) -> bool:
    """Apply ``WDA_EXCLUDEFROMCAPTURE`` (``0x11``) when Windows build >= 19041.

    Respects ``exclude_capture=False`` and ``SIMMY_ALLOW_CAPTURE_TEST=1``.
    """
    hwnd_int = int(hwnd)
    if not hwnd_int or not exclude_capture:
        return False
    environ = os.environ if env is None else env
    if environ.get("SIMMY_ALLOW_CAPTURE_TEST") == "1":
        return False
    os_build = get_windows_build() if build is None else int(build)
    if os_build < WIN10_2004_BUILD:
        return False
    u32 = user32
    if u32 is None:
        if not IS_WIN:
            return False
        u32 = _win_dll("user32", use_last_error=True)
    fn = getattr(u32, "SetWindowDisplayAffinity", None)
    if not callable(fn):
        return False
    with contextlib.suppress(TypeError, AttributeError):
        fn.argtypes = [HWND, DWORD]
        fn.restype = BOOL
    return bool(fn(hwnd_int, WDA_EXCLUDEFROMCAPTURE))


def should_activate_on_click(
    interactive_focus_enabled: bool,
    focus_zones: Sequence[tuple[int, int, int, int]],
    click_point: tuple[int, int] | None = None,
) -> bool:
    """Return ``True`` when a mouse click should activate keyboard focus.

    When ``interactive_focus_enabled`` is ``False``, activation is disabled.
    When ``focus_zones`` are explicitly configured, activation is restricted to
    clicks inside one of those client-coordinate rectangles. Otherwise any click
    inside the glass window activates focus.
    """
    if not interactive_focus_enabled:
        return False
    if focus_zones:
        if click_point is None:
            return False
        return point_in_zones(int(click_point[0]), int(click_point[1]), focus_zones)
    return True


def handle_mouse_activate(interactive_zone_active: bool) -> int:
    """Return ``MA_ACTIVATE`` only when clicking an interactive input zone, else ``MA_NOACTIVATE``."""
    return MA_ACTIVATE if interactive_zone_active else MA_NOACTIVATE


def handle_request_focus(
    hwnd: int,
    *,
    user32: Any,
    post_deferred_focus: bool = True,
) -> int:
    """Activate a ``WS_EX_NOACTIVATE`` window and post deferred ``WM_APP_DEFERRED_FOCUS``.

    Temporarily clears ``WS_EX_NOACTIVATE`` so ``SetForegroundWindow`` and
    ``SetFocus`` transfer real keyboard focus, restores the extended style, and
    posts ``WM_APP_DEFERRED_FOCUS`` so WebView2 calls ``MoveFocus(0)`` off-stack.
    """
    hwnd_int = int(hwnd)
    if not hwnd_int:
        return 0
    cleared_noactivate = False
    orig_ex_style = 0
    get_long = getattr(user32, "GetWindowLongW", None)
    set_long = getattr(user32, "SetWindowLongW", None)
    if callable(get_long) and callable(set_long):
        with contextlib.suppress(TypeError, AttributeError):
            get_long.argtypes = [HWND, INT]
            get_long.restype = LONG
            set_long.argtypes = [HWND, INT, LONG]
            set_long.restype = LONG
        orig_ex_style = int(get_long(hwnd_int, GWL_EXSTYLE))
        if orig_ex_style & WS_EX_NOACTIVATE:
            set_long(hwnd_int, GWL_EXSTYLE, orig_ex_style & ~WS_EX_NOACTIVATE)
            cleared_noactivate = True
    try:
        set_fg = getattr(user32, "SetForegroundWindow", None)
        if callable(set_fg):
            with contextlib.suppress(TypeError, AttributeError):
                set_fg.argtypes = [HWND]
                set_fg.restype = BOOL
            set_fg(hwnd_int)
        set_focus = getattr(user32, "SetFocus", None)
        if callable(set_focus):
            with contextlib.suppress(TypeError, AttributeError):
                set_focus.argtypes = [HWND]
                set_focus.restype = HWND
            set_focus(hwnd_int)
    finally:
        if cleared_noactivate and callable(set_long):
            set_long(hwnd_int, GWL_EXSTYLE, orig_ex_style)
    if post_deferred_focus:
        post_msg = getattr(user32, "PostMessageW", None)
        if callable(post_msg):
            with contextlib.suppress(TypeError, AttributeError):
                post_msg.argtypes = [HWND, UINT, WPARAM, LPARAM]
                post_msg.restype = BOOL
            post_msg(hwnd_int, WM_APP_DEFERRED_FOCUS, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC, 0)
    return 0


def handle_wm_windowposchanged(
    hwnd: int,
    wparam: int,
    lparam: int,
    *,
    controller_ptr: int | None,
    def_window_proc: Callable[[int, int, int, int], Any],
) -> int:
    """Notify WebView2 of parent position changes and forward to ``DefWindowProcW``.

    Returning ``0`` without calling ``DefWindowProcW`` suppresses Win32
    ``WM_SIZE`` and ``WM_MOVE`` generation.
    """
    if controller_ptr:
        with contextlib.suppress(Exception):
            _com_call(
                controller_ptr,
                VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED,
                HRESULT,
                (),
            )
    return int(def_window_proc(int(hwnd), WM_WINDOWPOSCHANGED, int(wparam), int(lparam)))


def configure_webview2_settings(
    settings_ptr: int,
    *,
    env: Mapping[str, str] | None = None,
) -> None:
    """Configure hardened minimal ``ICoreWebView2Settings`` flags.

    Disables DevTools unless ``SIMMY_DEVTOOLS=1`` is explicitly set.
    """
    environ = os.environ if env is None else env
    devtools_enabled = 1 if environ.get("SIMMY_DEVTOOLS") == "1" else 0
    _com_call(settings_ptr, VTABLE_SETTINGS_PUT_IS_SCRIPT_ENABLED, HRESULT, (BOOL,), 1)
    _com_call(settings_ptr, VTABLE_SETTINGS_PUT_IS_WEB_MESSAGE_ENABLED, HRESULT, (BOOL,), 1)
    _com_call(settings_ptr, VTABLE_SETTINGS_PUT_IS_STATUS_BAR_ENABLED, HRESULT, (BOOL,), 0)
    _com_call(settings_ptr, VTABLE_SETTINGS_PUT_ARE_DEV_TOOLS_ENABLED, HRESULT, (BOOL,), devtools_enabled)
    _com_call(settings_ptr, VTABLE_SETTINGS_PUT_ARE_DEFAULT_CONTEXT_MENUS_ENABLED, HRESULT, (BOOL,), 0)
    _com_call(settings_ptr, VTABLE_SETTINGS_PUT_IS_ZOOM_CONTROL_ENABLED, HRESULT, (BOOL,), 0)


def handle_wm_setfocus(hwnd: int, *, post_message: Callable[[int, int, int, int], Any]) -> int:
    """Post deferred ``WM_APP_DEFERRED_FOCUS`` instead of calling ``MoveFocus`` synchronously.

    Calling ``ICoreWebView2Controller::MoveFocus`` synchronously inside ``WM_SETFOCUS``
    detaches CJK IME composition candidate windows to ``(0, 0)``.
    """
    post_message(int(hwnd), WM_APP_DEFERRED_FOCUS, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC, 0)
    return 0


def handle_deferred_focus(
    controller_ptr: int | None,
    reason: int = COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC,
) -> int:
    """Execute deferred ``ICoreWebView2Controller::MoveFocus`` on the STA message loop."""
    if not controller_ptr:
        return S_FALSE
    return int(_com_call(controller_ptr, VTABLE_CTRL_MOVE_FOCUS, HRESULT, (INT,), int(reason)))


def handle_wm_dpichanged(
    hwnd: int,
    suggested_rect: RECT,
    *,
    controller_ptr: int | None,
    set_window_pos: Callable[[int, int, int, int, int, int, int], Any],
    on_resize_visuals: Callable[[int, int], None] | None = None,
) -> tuple[int, int]:
    """Apply Win32 ``WM_DPICHANGED`` suggested ``RECT*`` and synchronize WebView2 bounds."""
    x = int(suggested_rect.left)
    y = int(suggested_rect.top)
    w = max(1, int(suggested_rect.right) - x)
    h = max(1, int(suggested_rect.bottom) - y)
    set_window_pos(int(hwnd), 0, x, y, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
    if on_resize_visuals is not None:
        on_resize_visuals(w, h)
    if controller_ptr:
        bounds = RECT(0, 0, w, h)
        _com_call(controller_ptr, VTABLE_CTRL_PUT_BOUNDS, HRESULT, (RECT,), bounds)
        _com_call(controller_ptr, VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED, HRESULT, ())
    return (w, h)


class MoveDebouncer:
    """Debounces ``WM_EXITSIZEMOVE`` window-position updates with monitor work-area clamping."""

    def __init__(
        self,
        callback: Callable[[int, int], None] | None,
        *,
        delay_s: float = 0.15,
    ) -> None:
        self._callback = callback
        self._delay_s = max(0.0, float(delay_s))
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        self._pending: tuple[int, int] | None = None

    def schedule(
        self,
        x: int,
        y: int,
        width: int,
        height: int,
        work_area: tuple[int, int, int, int],
    ) -> tuple[int, int]:
        clamped = clamp_window_position(x, y, width, height, work_area)
        if self._callback is None:
            return clamped
        if self._delay_s <= 0.0:
            self._callback(clamped[0], clamped[1])
            return clamped
        with self._lock:
            self._pending = clamped
            if self._timer is not None:
                self._timer.cancel()
            timer = threading.Timer(self._delay_s, self._fire)
            timer.daemon = True
            self._timer = timer
            timer.start()
        return clamped

    def _fire(self) -> None:
        with self._lock:
            pos = self._pending
            self._pending = None
            self._timer = None
        if pos is not None and self._callback is not None:
            with contextlib.suppress(Exception):
                self._callback(pos[0], pos[1])

    def cancel(self) -> None:
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()
                self._timer = None
            self._pending = None


def suspend_webview_idle(
    controller_ptr: int,
    webview_ptr: int,
    *,
    pin_table: ComCallbackPinTable | None = None,
    on_suspended: Callable[[bool], None] | None = None,
) -> dict[str, Any]:
    """Hide WebView2 FIRST, call ``ICoreWebView2_3::TrySuspend``, and lower memory target level.

    Per WebView2 contract, ``put_IsVisible(False)`` MUST run BEFORE ``TrySuspend``.
    ``ICoreWebView2_19::put_MemoryUsageTargetLevel(LOW)`` cleanly tolerates ``E_NOINTERFACE``
    on older Evergreen WebView2 runtimes.
    """
    pins = pin_table if pin_table is not None else _GLOBAL_SUSPEND_PINS
    vis_hr = int(_com_call(controller_ptr, VTABLE_CTRL_PUT_IS_VISIBLE, HRESULT, (BOOL,), 0))

    try_suspend_hr = E_NOINTERFACE
    wv3_hr, wv3_ptr = _com_query_interface_hr(webview_ptr, IID_ICoreWebView2_3)
    if wv3_hr == S_OK and wv3_ptr:
        handler_ptr = 0
        try:

            def _on_complete(err_code: int, is_successful: int) -> int:
                if on_suspended is not None:
                    with contextlib.suppress(Exception):
                        on_suspended(err_code == S_OK and bool(is_successful))
                return S_OK

            handler_ptr = pins.create_handler(
                (IID_ICoreWebView2TrySuspendCompletedHandler,),
                _on_complete,
                (HRESULT, BOOL),
            )
            try_suspend_hr = int(_com_call(wv3_ptr, VTABLE_WV2_3_TRY_SUSPEND, HRESULT, (ctypes.c_void_p,), handler_ptr))
        finally:
            if handler_ptr:
                pins.release(handler_ptr)
            _com_release(wv3_ptr)

    mem_hr, wv19_ptr = _com_query_interface_hr(webview_ptr, IID_ICoreWebView2_19)
    memory_level_supported = False
    memory_level_hr = mem_hr
    if mem_hr == S_OK and wv19_ptr:
        memory_level_supported = True
        try:
            memory_level_hr = int(
                _com_call(
                    wv19_ptr,
                    VTABLE_WV2_19_PUT_MEMORY_USAGE_TARGET_LEVEL,
                    HRESULT,
                    (INT,),
                    COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW,
                )
            )
        finally:
            _com_release(wv19_ptr)
    elif mem_hr != E_NOINTERFACE:
        log.debug("QueryInterface(ICoreWebView2_19) returned HRESULT=%d", mem_hr)

    return {
        "hidden": vis_hr == S_OK,
        "visibility_hr": vis_hr,
        "try_suspend_hr": try_suspend_hr,
        "memory_level_hr": memory_level_hr,
        "memory_level_supported": memory_level_supported,
    }


def resume_webview_from_idle(controller_ptr: int, webview_ptr: int) -> dict[str, Any]:
    """Restore memory target level (if supported), call ``Resume()``, and show WebView2."""
    mem_hr, wv19_ptr = _com_query_interface_hr(webview_ptr, IID_ICoreWebView2_19)
    if mem_hr == S_OK and wv19_ptr:
        try:
            _com_call(
                wv19_ptr,
                VTABLE_WV2_19_PUT_MEMORY_USAGE_TARGET_LEVEL,
                HRESULT,
                (INT,),
                COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL,
            )
        finally:
            _com_release(wv19_ptr)

    resume_hr = E_NOINTERFACE
    wv3_hr, wv3_ptr = _com_query_interface_hr(webview_ptr, IID_ICoreWebView2_3)
    if wv3_hr == S_OK and wv3_ptr:
        try:
            resume_hr = int(_com_call(wv3_ptr, VTABLE_WV2_3_RESUME, HRESULT, ()))
        finally:
            _com_release(wv3_ptr)

    vis_hr = int(_com_call(controller_ptr, VTABLE_CTRL_PUT_IS_VISIBLE, HRESULT, (BOOL,), 1))
    return {
        "resumed": resume_hr == S_OK,
        "resume_hr": resume_hr,
        "visible": vis_hr == S_OK,
        "visibility_hr": vis_hr,
    }


# ===========================================================================
# 8. Win11 HostBackdropBrush + Rounded-Pill Composition Visual Tree
# ===========================================================================


class Win11BackdropCompositor:
    """Manages Win11 ``Windows.UI.Composition`` HostBackdropBrush + rounded-pill visual tree.

    Visual hierarchy:
      ``DesktopWindowTarget`` -> ``root_visual`` (clipped by ``CompositionRoundedRectangleGeometry``)
        - bottom: ``backdrop_visual`` (``SpriteVisual`` with ``CreateHostBackdropBrush()``)
        - top:    ``webview_visual`` (``ContainerVisual`` passed to ``put_RootVisualTarget``)

    On Windows 10 (``build < 22000``) or if WinRT composition is unavailable, degrades cleanly
    to DirectComposition ``IDCompositionDevice`` (solid visual root for WebView2).
    """

    def __init__(self, hwnd: int, width: int, height: int, *, corner_radius: float = 24.0) -> None:
        self.hwnd = int(hwnd)
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        self.corner_radius = max(0.0, float(corner_radius))
        self.host_backdrop_active = False
        self.gaussian_blur_active = False

        # COM pointers owned by this compositor (released on STA thread in close())
        self._dqc_ptr = 0
        self._compositor_ptr = 0
        self._desktop_target_ptr = 0
        self._root_visual_ptr = 0
        self._backdrop_visual_ptr = 0
        self._backdrop_brush_ptr = 0
        self._blur_effect_factory_ptr = 0
        self._blur_effect_brush_ptr = 0
        self._blur_keepalive: list[Any] = []
        self._pill_geometry_ptr = 0
        self._pill_clip_ptr = 0
        self._webview_visual_ptr = 0

        # DirectComposition fallback pointers
        self._dcomp_device_ptr = 0
        self._dcomp_target_ptr = 0

        # WinRT RoInitialize pairing state (P2-2)
        self._ro_initialized = False
        self._combase: Any = None

    @property
    def webview_visual_ptr(self) -> int:
        return self._webview_visual_ptr

    def initialize(self) -> int:
        """Create visual tree and return the COM visual pointer for ``put_RootVisualTarget``."""
        if not IS_WIN or not self.hwnd:
            return 0
        if supports_host_backdrop_brush():
            vis = self._init_win11_host_backdrop()
            if vis:
                self.host_backdrop_active = True
                return vis
        return self._init_dcomp_fallback()

    def _apply_dwm_host_backdrop(self) -> None:
        try:
            dwmapi = _win_dll("dwmapi", use_last_error=True)
            dwmapi.DwmSetWindowAttribute.argtypes = [HWND, DWORD, ctypes.c_void_p, DWORD]
            dwmapi.DwmSetWindowAttribute.restype = HRESULT
            enable = BOOL(1)
            dwmapi.DwmSetWindowAttribute(
                self.hwnd, DWMWA_USE_HOSTBACKDROPBRUSH, ctypes.byref(enable), ctypes.sizeof(enable)
            )
            dwmapi.DwmSetWindowAttribute(
                self.hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(enable), ctypes.sizeof(enable)
            )
        except Exception as exc:
            log.debug("DwmSetWindowAttribute(HOSTBACKDROPBRUSH) skipped: %s", exc)
        # Unlock Win32 HostBackdrop sampling for WS_EX_NOREDIRECTIONBITMAP windows on Windows 11.
        try:
            user32 = _win_dll("user32", use_last_error=True)
            set_wca = getattr(user32, "SetWindowCompositionAttribute", None)
            if set_wca is not None:

                class _AccentPolicy(ctypes.Structure):
                    _fields_ = [
                        ("AccentState", INT),
                        ("AccentFlags", DWORD),
                        ("GradientColor", DWORD),
                        ("AnimationId", INT),
                    ]

                class _WcaData(ctypes.Structure):
                    _fields_ = [
                        ("Attribute", INT),
                        ("Data", ctypes.c_void_p),
                        ("SizeOfData", ctypes.c_size_t),
                    ]

                set_wca.argtypes = [HWND, ctypes.POINTER(_WcaData)]
                set_wca.restype = BOOL
                accent = _AccentPolicy(5, 0, 0, 0)  # ACCENT_ENABLE_HOSTBACKDROP = 5
                wca = _WcaData(19, ctypes.addressof(accent), ctypes.sizeof(accent))  # WCA_ACCENT_POLICY = 19
                set_wca(self.hwnd, ctypes.byref(wca))
        except Exception as exc:
            log.debug("SetWindowCompositionAttribute(ACCENT_ENABLE_HOSTBACKDROP) skipped: %s", exc)

    def _try_wrap_gaussian_blur_brush(
        self,
        combase: Any,
        comp_ptr: int,
        host_backdrop_brush_ptr: int,
        *,
        blur_sigma: float = 24.0,
    ) -> int:
        """Wrap ``CreateHostBackdropBrush()`` in a GPU ``D2D1GaussianBlur`` CompositionEffectBrush.

        Returns an owned ``ICompositionBrush`` pointer on success, or ``0`` to fall back to the
        unblurred ``HostBackdropBrush`` (for example under mock COM in unit tests or older drivers).
        """
        try:
            ro_get_fac = getattr(combase, "RoGetActivationFactory", None)
            if ro_get_fac is None:
                return 0
            with contextlib.suppress(TypeError, AttributeError):
                ro_get_fac.argtypes = [HSTRING, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)]
                ro_get_fac.restype = HRESULT

            def _make_hstr(text: str) -> HSTRING:
                hs = HSTRING(0)
                if int(combase.WindowsCreateString(text, len(text), ctypes.byref(hs))) != S_OK or not hs.value:
                    raise OSError(f"WindowsCreateString failed for {text!r}")
                self._blur_keepalive.append(hs)
                return hs

            pv_stat = ctypes.c_void_p(0)
            if (
                int(
                    ro_get_fac(
                        _make_hstr("Windows.Foundation.PropertyValue"),
                        ctypes.byref(IID_IPropertyValueStatics),
                        ctypes.byref(pv_stat),
                    )
                )
                != S_OK
                or not pv_stat.value
            ):
                return 0
            pv_ptr = int(pv_stat.value)

            def _pv_single(val: float) -> int:
                out = ctypes.c_void_p(0)
                hr = int(
                    _com_call(
                        pv_ptr,
                        VTABLE_PROPERTY_VALUE_CREATE_SINGLE,
                        HRESULT,
                        (ctypes.c_float, ctypes.POINTER(ctypes.c_void_p)),
                        float(val),
                        ctypes.byref(out),
                    )
                )
                if hr != S_OK or not out.value:
                    raise OSError(f"CreateSingle failed: {hr:#x}")
                return int(out.value)

            def _pv_uint32(val: int) -> int:
                out = ctypes.c_void_p(0)
                hr = int(
                    _com_call(
                        pv_ptr,
                        VTABLE_PROPERTY_VALUE_CREATE_UINT32,
                        HRESULT,
                        (UINT32, ctypes.POINTER(ctypes.c_void_p)),
                        int(val),
                        ctypes.byref(out),
                    )
                )
                if hr != S_OK or not out.value:
                    raise OSError(f"CreateUInt32 failed: {hr:#x}")
                return int(out.value)

            esp_fac = ctypes.c_void_p(0)
            if (
                int(
                    ro_get_fac(
                        _make_hstr("Windows.UI.Composition.CompositionEffectSourceParameter"),
                        ctypes.byref(IID_ICompositionEffectSourceParameterFactory),
                        ctypes.byref(esp_fac),
                    )
                )
                != S_OK
                or not esp_fac.value
            ):
                _com_release(pv_ptr)
                return 0
            esp_fac_ptr = int(esp_fac.value)
            src_param = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    esp_fac_ptr,
                    VTABLE_EFFECT_SRC_PARAM_FACTORY_CREATE,
                    HRESULT,
                    (HSTRING, ctypes.POINTER(ctypes.c_void_p)),
                    _make_hstr("backdrop"),
                    ctypes.byref(src_param),
                )
            )
            if hr != S_OK or not src_param.value:
                _com_release(esp_fac_ptr)
                _com_release(pv_ptr)
                return 0
            src_ges = _com_query_interface(int(src_param.value), IID_IGraphicsEffectSource)
            _com_release(int(src_param.value))
            _com_release(esp_fac_ptr)
            if not src_ges:
                _com_release(pv_ptr)
                return 0

            # D2D1GaussianBlur properties: 0=StandardDeviation (float), 1=Optimization (Balanced=1), 2=BorderMode (Hard=1)
            props = [_pv_single(blur_sigma), _pv_uint32(1), _pv_uint32(1)]
            _com_release(pv_ptr)

            qi_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p))
            ar_t = _CALLBACK_FACTORY(ULONG, ctypes.c_void_p)
            rl_t = _CALLBACK_FACTORY(ULONG, ctypes.c_void_p)
            gi_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(ULONG), ctypes.POINTER(ctypes.c_void_p))
            grcn_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
            gtl_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(INT))
            gn_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p))
            pn_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.c_void_p)
            gei_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(GUID))
            gnpm_t = _CALLBACK_FACTORY(
                HRESULT, ctypes.c_void_p, ctypes.c_wchar_p, ctypes.POINTER(UINT), ctypes.POINTER(INT)
            )
            gpc_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(UINT))
            gp_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, UINT, ctypes.POINTER(ctypes.c_void_p))
            gs_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, UINT, ctypes.POINTER(ctypes.c_void_p))
            gsc_t = _CALLBACK_FACTORY(HRESULT, ctypes.c_void_p, ctypes.POINTER(UINT))

            class _EffVt(ctypes.Structure):
                _fields_ = [
                    ("QueryInterface", qi_t),
                    ("AddRef", ar_t),
                    ("Release", rl_t),
                    ("GetIids", gi_t),
                    ("GetRuntimeClassName", grcn_t),
                    ("GetTrustLevel", gtl_t),
                    ("get_Name", gn_t),
                    ("put_Name", pn_t),
                ]

            class _IntVt(ctypes.Structure):
                _fields_ = [
                    ("QueryInterface", qi_t),
                    ("AddRef", ar_t),
                    ("Release", rl_t),
                    ("GetEffectId", gei_t),
                    ("GetNamedPropertyMapping", gnpm_t),
                    ("GetPropertyCount", gpc_t),
                    ("GetProperty", gp_t),
                    ("GetSource", gs_t),
                    ("GetSourceCount", gsc_t),
                ]

            class _BlurObj(ctypes.Structure):
                _fields_ = [
                    ("lpVtbl", ctypes.POINTER(_EffVt)),
                    ("lpInteropVtbl", ctypes.POINTER(_IntVt)),
                ]

            obj = _BlurObj()
            ref = [1]
            name_hs = _make_hstr("SimmyAcrylicBlur")
            cls_hs = _make_hstr("GaussianBlurEffect")
            base_addr = ctypes.addressof(obj)
            interop_addr = base_addr + ctypes.sizeof(ctypes.c_void_p)
            eq_base = {
                bytes(IID_IUnknown),
                bytes(IID_IInspectable),
                bytes(IID_IGraphicsEffect),
                bytes(IID_IGraphicsEffectSource),
            }
            eq_interop = bytes(IID_IGraphicsEffectD2D1Interop)

            def _do_qi(_this: int, riid: Any, ppv: Any) -> int:
                raw = bytes(riid.contents)
                if raw in eq_base:
                    ppv[0] = base_addr
                    ref[0] += 1
                    return S_OK
                if raw == eq_interop:
                    ppv[0] = interop_addr
                    ref[0] += 1
                    return S_OK
                ppv[0] = 0
                return E_NOINTERFACE

            def _do_ar(_t: int) -> int:
                ref[0] += 1
                return ref[0]

            def _do_rl(_t: int) -> int:
                ref[0] = max(0, ref[0] - 1)
                return ref[0]

            def _do_gi(_t: int, c: Any, a: Any) -> int:
                c[0] = 0
                a[0] = 0
                return S_OK

            def _do_grcn(_t: int, o: Any) -> int:
                o[0] = cls_hs.value
                return S_OK

            def _do_gtl(_t: int, o: Any) -> int:
                o[0] = 0
                return S_OK

            def _do_gn(_t: int, o: Any) -> int:
                o[0] = name_hs.value
                return S_OK

            def _do_pn(_t: int, _v: int) -> int:
                return S_OK

            def _do_gei(_t: int, o: Any) -> int:
                ctypes.memmove(o, ctypes.byref(CLSID_D2D1GaussianBlur), ctypes.sizeof(GUID))
                return S_OK

            def _do_gnpm(_t: int, _n: Any, idx: Any, mp: Any) -> int:
                mp[0] = 1
                idx[0] = 0
                return S_OK

            def _do_gpc(_t: int, o: Any) -> int:
                o[0] = 3
                return S_OK

            def _do_gp(_t: int, idx: int, o: Any) -> int:
                if 0 <= idx < 3:
                    _com_addref(props[idx])
                    o[0] = props[idx]
                    return S_OK
                return E_INVALIDARG

            def _do_gs(_t: int, idx: int, o: Any) -> int:
                if idx == 0:
                    _com_addref(src_ges)
                    o[0] = src_ges
                    return S_OK
                return E_INVALIDARG

            def _do_gsc(_t: int, o: Any) -> int:
                o[0] = 1
                return S_OK

            cbs = (
                qi_t(_do_qi),
                ar_t(_do_ar),
                rl_t(_do_rl),
                gi_t(_do_gi),
                grcn_t(_do_grcn),
                gtl_t(_do_gtl),
                gn_t(_do_gn),
                pn_t(_do_pn),
                gei_t(_do_gei),
                gnpm_t(_do_gnpm),
                gpc_t(_do_gpc),
                gp_t(_do_gp),
                gs_t(_do_gs),
                gsc_t(_do_gsc),
            )
            vt1 = _EffVt(cbs[0], cbs[1], cbs[2], cbs[3], cbs[4], cbs[5], cbs[6], cbs[7])
            vt2 = _IntVt(cbs[0], cbs[1], cbs[2], cbs[8], cbs[9], cbs[10], cbs[11], cbs[12], cbs[13])
            obj.lpVtbl = ctypes.pointer(vt1)
            obj.lpInteropVtbl = ctypes.pointer(vt2)
            self._blur_keepalive.append((obj, vt1, vt2, cbs, props, src_ges))

            eff_fac = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    comp_ptr,
                    VTABLE_COMPOSITOR_CREATE_EFFECT_FACTORY,
                    HRESULT,
                    (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                    ctypes.byref(obj),
                    ctypes.byref(eff_fac),
                )
            )
            if hr != S_OK or not eff_fac.value:
                return 0
            self._blur_effect_factory_ptr = int(eff_fac.value)

            eff_brush = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    self._blur_effect_factory_ptr,
                    VTABLE_EFFECT_FACTORY_CREATE_BRUSH,
                    HRESULT,
                    (ctypes.POINTER(ctypes.c_void_p),),
                    ctypes.byref(eff_brush),
                )
            )
            if hr != S_OK or not eff_brush.value:
                return 0
            self._blur_effect_brush_ptr = int(eff_brush.value)

            hb_comp_brush = _com_query_interface(host_backdrop_brush_ptr, IID_ICompositionBrush)
            ieff_brush = _com_query_interface(self._blur_effect_brush_ptr, IID_ICompositionEffectBrush)
            if not hb_comp_brush or not ieff_brush:
                _com_release(hb_comp_brush)
                _com_release(ieff_brush)
                return 0
            try:
                hr = int(
                    _com_call(
                        ieff_brush,
                        VTABLE_EFFECT_BRUSH_SET_SOURCE_PARAMETER,
                        HRESULT,
                        (HSTRING, ctypes.c_void_p),
                        _make_hstr("backdrop"),
                        hb_comp_brush,
                    )
                )
            finally:
                _com_release(hb_comp_brush)
                _com_release(ieff_brush)
            if hr != S_OK:
                return 0

            return _com_query_interface(self._blur_effect_brush_ptr, IID_ICompositionBrush) or 0
        except Exception as exc:
            log.debug("GaussianBlur Acrylic brush unavailable, using raw HostBackdropBrush: %s", exc)
            return 0

    def _init_win11_host_backdrop(self) -> int:
        self._apply_dwm_host_backdrop()
        try:
            core_msg = _win_dll("CoreMessaging", use_last_error=True)
            combase = _win_dll("combase", use_last_error=True)
        except OSError as exc:
            log.debug("WinRT composition DLLs unavailable: %s", exc)
            return 0

        succeeded = False
        try:
            # 1. Create DispatcherQueueController bound to current STA thread
            with contextlib.suppress(TypeError, AttributeError):
                core_msg.CreateDispatcherQueueController.argtypes = [
                    DispatcherQueueOptions,
                    ctypes.POINTER(ctypes.c_void_p),
                ]
                core_msg.CreateDispatcherQueueController.restype = HRESULT
            opts = DispatcherQueueOptions(ctypes.sizeof(DispatcherQueueOptions), DQTYPE_THREAD_CURRENT, DQTAT_COM_STA)
            dqc_out = ctypes.c_void_p(0)
            hr = int(core_msg.CreateDispatcherQueueController(opts, ctypes.byref(dqc_out)))
            if hr != S_OK or not dqc_out.value:
                return 0
            self._dqc_ptr = int(dqc_out.value)

            # 2. RoInitialize + Activate Windows.UI.Composition.Compositor
            with contextlib.suppress(TypeError, AttributeError):
                combase.RoInitialize.argtypes = [INT]
                combase.RoInitialize.restype = HRESULT
                combase.WindowsCreateString.argtypes = [ctypes.c_wchar_p, UINT32, ctypes.POINTER(HSTRING)]
                combase.WindowsCreateString.restype = HRESULT
                combase.WindowsDeleteString.argtypes = [HSTRING]
                combase.WindowsDeleteString.restype = HRESULT
                combase.RoActivateInstance.argtypes = [HSTRING, ctypes.POINTER(ctypes.c_void_p)]
                combase.RoActivateInstance.restype = HRESULT
            ro_hr = int(combase.RoInitialize(RO_INIT_SINGLETHREADED))
            if ro_hr in (S_OK, S_FALSE):
                self._ro_initialized = True
                self._combase = combase

            cls_name = "Windows.UI.Composition.Compositor"
            hstr = HSTRING(0)
            if int(combase.WindowsCreateString(cls_name, len(cls_name), ctypes.byref(hstr))) != S_OK:
                return 0
            insp = ctypes.c_void_p(0)
            try:
                hr = int(combase.RoActivateInstance(hstr, ctypes.byref(insp)))
            finally:
                combase.WindowsDeleteString(hstr)
            if hr != S_OK or not insp.value:
                return 0

            insp_ptr = int(insp.value)
            comp_ptr = _com_query_interface(insp_ptr, IID_ICompositor)
            _com_release(insp_ptr)
            if not comp_ptr:
                return 0
            self._compositor_ptr = comp_ptr

            # 3. CreateDesktopWindowTarget for our HWND
            interop_ptr = _com_query_interface(comp_ptr, IID_ICompositorDesktopInterop)
            if not interop_ptr:
                return 0
            try:
                target_out = ctypes.c_void_p(0)
                hr = int(
                    _com_call(
                        interop_ptr,
                        VTABLE_COMPOSITOR_DESKTOP_INTEROP_CREATE_TARGET,
                        HRESULT,
                        (HWND, BOOL, ctypes.POINTER(ctypes.c_void_p)),
                        self.hwnd,
                        0,
                        ctypes.byref(target_out),
                    )
                )
            finally:
                _com_release(interop_ptr)
            if hr != S_OK or not target_out.value:
                return 0
            self._desktop_target_ptr = int(target_out.value)

            # 4. Create root ContainerVisual and attach to CompositionTarget
            root_out = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    comp_ptr,
                    VTABLE_COMPOSITOR_CREATE_CONTAINER_VISUAL,
                    HRESULT,
                    (ctypes.POINTER(ctypes.c_void_p),),
                    ctypes.byref(root_out),
                )
            )
            if hr != S_OK or not root_out.value:
                return 0
            self._root_visual_ptr = int(root_out.value)

            ctarget_ptr = _com_query_interface(self._desktop_target_ptr, IID_ICompositionTarget)
            root_vis_ptr = _com_query_interface(self._root_visual_ptr, IID_IVisual)
            if not ctarget_ptr or not root_vis_ptr:
                _com_release(ctarget_ptr)
                _com_release(root_vis_ptr)
                return 0
            try:
                _com_call(ctarget_ptr, VTABLE_COMPOSITION_TARGET_PUT_ROOT, HRESULT, (ctypes.c_void_p,), root_vis_ptr)
            finally:
                _com_release(ctarget_ptr)
                _com_release(root_vis_ptr)

            # 5. Create SpriteVisual + HostBackdropBrush
            sprite_out = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    comp_ptr,
                    VTABLE_COMPOSITOR_CREATE_SPRITE_VISUAL,
                    HRESULT,
                    (ctypes.POINTER(ctypes.c_void_p),),
                    ctypes.byref(sprite_out),
                )
            )
            if hr == S_OK and sprite_out.value:
                self._backdrop_visual_ptr = int(sprite_out.value)
                comp3_ptr = _com_query_interface(comp_ptr, IID_ICompositor3)
                if comp3_ptr:
                    try:
                        brush_out = ctypes.c_void_p(0)
                        bhr = int(
                            _com_call(
                                comp3_ptr,
                                VTABLE_COMPOSITOR3_CREATE_HOST_BACKDROP_BRUSH,
                                HRESULT,
                                (ctypes.POINTER(ctypes.c_void_p),),
                                ctypes.byref(brush_out),
                            )
                        )
                        if bhr == S_OK and brush_out.value:
                            self._backdrop_brush_ptr = int(brush_out.value)
                            comp_brush_ptr = self._try_wrap_gaussian_blur_brush(
                                combase, comp_ptr, self._backdrop_brush_ptr
                            )
                            if comp_brush_ptr:
                                self.gaussian_blur_active = True
                            else:
                                comp_brush_ptr = _com_query_interface(self._backdrop_brush_ptr, IID_ICompositionBrush)
                            if comp_brush_ptr:
                                try:
                                    _com_call(
                                        self._backdrop_visual_ptr,
                                        VTABLE_SPRITE_VISUAL_PUT_BRUSH,
                                        HRESULT,
                                        (ctypes.c_void_p,),
                                        comp_brush_ptr,
                                    )
                                finally:
                                    _com_release(comp_brush_ptr)
                    finally:
                        _com_release(comp3_ptr)

            # 6. Rounded-pill clip geometry (CompositionRoundedRectangleGeometry)
            comp5_ptr = _com_query_interface(comp_ptr, IID_ICompositor5)
            comp6_ptr = _com_query_interface(comp_ptr, IID_ICompositor6)
            if comp5_ptr and comp6_ptr:
                try:
                    geom_out = ctypes.c_void_p(0)
                    ghr = int(
                        _com_call(
                            comp5_ptr,
                            VTABLE_COMPOSITOR5_CREATE_ROUNDED_RECT_GEOMETRY,
                            HRESULT,
                            (ctypes.POINTER(ctypes.c_void_p),),
                            ctypes.byref(geom_out),
                        )
                    )
                    if ghr == S_OK and geom_out.value:
                        self._pill_geometry_ptr = int(geom_out.value)
                        base_geom = _com_query_interface(self._pill_geometry_ptr, IID_ICompositionGeometry)
                        if base_geom:
                            try:
                                clip_out = ctypes.c_void_p(0)
                                chr_ = int(
                                    _com_call(
                                        comp6_ptr,
                                        VTABLE_COMPOSITOR6_CREATE_GEOMETRIC_CLIP_WITH_GEOMETRY,
                                        HRESULT,
                                        (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
                                        base_geom,
                                        ctypes.byref(clip_out),
                                    )
                                )
                                if chr_ == S_OK and clip_out.value:
                                    self._pill_clip_ptr = int(clip_out.value)
                                    base_clip = _com_query_interface(self._pill_clip_ptr, IID_ICompositionClip)
                                    rvis = _com_query_interface(self._root_visual_ptr, IID_IVisual)
                                    if base_clip and rvis:
                                        _com_call(
                                            rvis,
                                            VTABLE_VISUAL_PUT_CLIP,
                                            HRESULT,
                                            (ctypes.c_void_p,),
                                            base_clip,
                                        )
                                    _com_release(base_clip)
                                    _com_release(rvis)
                            finally:
                                _com_release(base_geom)
                finally:
                    _com_release(comp5_ptr)
                    _com_release(comp6_ptr)
            else:
                _com_release(comp5_ptr)
                _com_release(comp6_ptr)

            # 7. Create child ContainerVisual for WebView2 on top of backdrop
            wv_out = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    comp_ptr,
                    VTABLE_COMPOSITOR_CREATE_CONTAINER_VISUAL,
                    HRESULT,
                    (ctypes.POINTER(ctypes.c_void_p),),
                    ctypes.byref(wv_out),
                )
            )
            if hr != S_OK or not wv_out.value:
                return 0
            self._webview_visual_ptr = int(wv_out.value)

            children_out = ctypes.c_void_p(0)
            hr = int(
                _com_call(
                    self._root_visual_ptr,
                    VTABLE_CONTAINER_VISUAL_GET_CHILDREN,
                    HRESULT,
                    (ctypes.POINTER(ctypes.c_void_p),),
                    ctypes.byref(children_out),
                )
            )
            if hr == S_OK and children_out.value:
                children_ptr = int(children_out.value)
                try:
                    if self._backdrop_visual_ptr:
                        bvis = _com_query_interface(self._backdrop_visual_ptr, IID_IVisual)
                        if bvis:
                            try:
                                _com_call(
                                    children_ptr,
                                    VTABLE_VISUAL_COLLECTION_INSERT_AT_BOTTOM,
                                    HRESULT,
                                    (ctypes.c_void_p,),
                                    bvis,
                                )
                            finally:
                                _com_release(bvis)
                    wvis = _com_query_interface(self._webview_visual_ptr, IID_IVisual)
                    if wvis:
                        try:
                            _com_call(
                                children_ptr,
                                VTABLE_VISUAL_COLLECTION_INSERT_AT_TOP,
                                HRESULT,
                                (ctypes.c_void_p,),
                                wvis,
                            )
                        finally:
                            _com_release(wvis)
                finally:
                    _com_release(children_ptr)

            self.resize(self.width, self.height)
            succeeded = True
            return self._webview_visual_ptr
        except Exception as exc:
            log.debug("Win11 HostBackdropBrush initialization fell back: %s", exc)
            return 0
        finally:
            if not succeeded:
                self.close()

    def _init_dcomp_fallback(self) -> int:
        try:
            dcomp = _win_dll("dcomp", use_last_error=True)
            dcomp.DCompositionCreateDevice.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            dcomp.DCompositionCreateDevice.restype = HRESULT
            dev_out = ctypes.c_void_p(0)
            if (
                int(dcomp.DCompositionCreateDevice(None, ctypes.byref(IID_IDCompositionDevice), ctypes.byref(dev_out)))
                != S_OK
                or not dev_out.value
            ):
                return 0
            self._dcomp_device_ptr = int(dev_out.value)

            tgt_out = ctypes.c_void_p(0)
            if (
                int(
                    _com_call(
                        self._dcomp_device_ptr,
                        VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND,
                        HRESULT,
                        (HWND, BOOL, ctypes.POINTER(ctypes.c_void_p)),
                        self.hwnd,
                        1,
                        ctypes.byref(tgt_out),
                    )
                )
                != S_OK
                or not tgt_out.value
            ):
                self.close()
                return 0
            self._dcomp_target_ptr = int(tgt_out.value)

            vis_out = ctypes.c_void_p(0)
            if (
                int(
                    _com_call(
                        self._dcomp_device_ptr,
                        VTABLE_DCOMP_DEVICE_CREATE_VISUAL,
                        HRESULT,
                        (ctypes.POINTER(ctypes.c_void_p),),
                        ctypes.byref(vis_out),
                    )
                )
                != S_OK
                or not vis_out.value
            ):
                self.close()
                return 0
            self._webview_visual_ptr = int(vis_out.value)
            _com_call(
                self._dcomp_target_ptr,
                VTABLE_DCOMP_TARGET_SET_ROOT,
                HRESULT,
                (ctypes.c_void_p,),
                self._webview_visual_ptr,
            )
            _com_call(self._dcomp_device_ptr, VTABLE_DCOMP_DEVICE_COMMIT, HRESULT, ())
            return self._webview_visual_ptr
        except Exception as exc:
            log.debug("DirectComposition fallback failed: %s", exc)
            self.close()
            return 0

    def resize(
        self,
        width: int,
        height: int,
        *,
        corner_radius: float | None = None,
        show_backdrop: bool = True,
    ) -> None:
        self.width = max(1, int(width))
        self.height = max(1, int(height))
        if corner_radius is not None:
            self.corner_radius = max(0.0, float(corner_radius))
        if not IS_WIN:
            return
        size_vec = Vector2(float(self.width), float(self.height))
        zero_vec = Vector2(0.0, 0.0)
        for raw_ptr in (self._root_visual_ptr, self._backdrop_visual_ptr, self._webview_visual_ptr):
            if not raw_ptr:
                continue
            vis = _com_query_interface(raw_ptr, IID_IVisual)
            if vis:
                try:
                    vec = zero_vec if (raw_ptr == self._backdrop_visual_ptr and not show_backdrop) else size_vec
                    _com_call(vis, VTABLE_VISUAL_PUT_SIZE, HRESULT, (Vector2,), vec)
                finally:
                    _com_release(vis)
        if self._pill_geometry_ptr:
            rad = min(self.corner_radius, float(min(self.width, self.height)) / 2.0)
            with contextlib.suppress(Exception):
                _com_call(self._pill_geometry_ptr, VTABLE_ROUNDED_RECT_PUT_SIZE, HRESULT, (Vector2,), size_vec)
                _com_call(
                    self._pill_geometry_ptr,
                    VTABLE_ROUNDED_RECT_PUT_CORNER_RADIUS,
                    HRESULT,
                    (Vector2,),
                    Vector2(rad, rad),
                )
        if self._dcomp_device_ptr:
            with contextlib.suppress(Exception):
                self.commit()

    def commit(self) -> int:
        """Commit pending DirectComposition visual tree changes (required on Windows 10 fallback)."""
        if not self._dcomp_device_ptr:
            return S_FALSE
        return int(_com_call(self._dcomp_device_ptr, VTABLE_DCOMP_DEVICE_COMMIT, HRESULT, ()))

    def close(self) -> None:
        for attr in (
            "_webview_visual_ptr",
            "_pill_clip_ptr",
            "_pill_geometry_ptr",
            "_blur_effect_brush_ptr",
            "_blur_effect_factory_ptr",
            "_backdrop_brush_ptr",
            "_backdrop_visual_ptr",
            "_root_visual_ptr",
            "_desktop_target_ptr",
            "_compositor_ptr",
            "_dqc_ptr",
            "_dcomp_target_ptr",
            "_dcomp_device_ptr",
        ):
            ptr = getattr(self, attr, 0)
            if ptr:
                setattr(self, attr, 0)
                with contextlib.suppress(Exception):
                    _com_release(ptr)
        self._blur_keepalive.clear()
        self.host_backdrop_active = False
        self.gaussian_blur_active = False
        if self._ro_initialized:
            self._ro_initialized = False
            combase = self._combase
            self._combase = None
            with contextlib.suppress(Exception):
                if combase is None and IS_WIN:
                    combase = _win_dll("combase", use_last_error=True)
                if combase is not None:
                    ro_uninit = getattr(combase, "RoUninitialize", None)
                    if callable(ro_uninit):
                        with contextlib.suppress(TypeError, AttributeError):
                            ro_uninit.argtypes = []
                            ro_uninit.restype = None
                        ro_uninit()


def attach_root_visual_and_commit(
    comp_ptr: int,
    visual_ptr: int,
    compositor: Win11BackdropCompositor | None,
) -> int:
    """Attach WebView2's composition visual target and commit DirectComposition (Win10 fallback)."""
    hr = int(_com_call(comp_ptr, VTABLE_COMP_PUT_ROOT_VISUAL_TARGET, HRESULT, (ctypes.c_void_p,), visual_ptr))
    if compositor is not None:
        with contextlib.suppress(Exception):
            compositor.commit()
    return hr


# ===========================================================================
# 9. Zero-Port Native Win32 Pill Fallback (`Win32PillFallback`)
# ===========================================================================


_LIVE_WIN32_HOSTS_LOCK = threading.Lock()
_LIVE_WIN32_HOSTS: set[Any] = set()
_ORPHAN_WNDPROC_PINS: list[Any] = []
_WIN_CLASS_COUNTER: int = 0


def _next_win_class_name(prefix: str) -> str:
    global _WIN_CLASS_COUNTER
    with _LIVE_WIN32_HOSTS_LOCK:
        _WIN_CLASS_COUNTER += 1
        seq = _WIN_CLASS_COUNTER
    return f"{prefix}_{seq}"


class Win32PillFallback:
    """Zero-port native Win32 floating status pill used when WebView2 is absent or crashes.

    Uses ``DWMWA_SYSTEMBACKDROP_TYPE`` (Win11 TransientWindow / Acrylic) + rounded
    corners + crisp native GDI status text on Windows, and runs cleanly headless on
    non-Windows platforms for offline testing.
    """

    backend_name: str = "win32_pill"

    def __init__(
        self,
        *,
        width: int = 360,
        height: int = 52,
        x: int | None = None,
        y: int | None = None,
        exclude_capture: bool = True,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_window_moved: Callable[[int, int], None] | None = None,
        on_close: Callable[[], None] | None = None,
    ) -> None:
        self.width = max(44, int(width))
        self.height = max(36, int(height))
        self.position: tuple[int, int] = (48 if x is None else int(x), 48 if y is None else int(y))
        self.exclude_capture: bool = bool(exclude_capture)
        self.capture_excluded: bool = False
        self.on_message = on_message
        self.on_window_moved = on_window_moved
        self.on_close = on_close
        self.state: str = "idle"
        self.status_text: str = "Simmy Ready"
        self.last_payload: dict[str, Any] | None = None
        self.visible: bool = False
        self.running: bool = False
        self.hwnd: int = 0

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._wndproc_ref: Any = None
        self._internal_close: bool = False
        self._last_show_activate: bool = False

    def start(self) -> bool:
        with self._lock:
            if self.running:
                return True
            self._internal_close = False
            self.running = True
            self.visible = True
        if IS_WIN:
            self._ready.clear()
            self._thread = threading.Thread(target=self._run_win32_loop, name="simmy-win32-pill", daemon=True)
            self._thread.start()
            self._ready.wait(timeout=3.0)
        return True

    def stop(self) -> None:
        with self._lock:
            self._internal_close = True
            if not self.running:
                return
            self.running = False
            self.visible = False
            hwnd = self.hwnd
            thread = self._thread
            self._thread = None
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                with contextlib.suppress(TypeError, AttributeError):
                    user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                    user32.PostMessageW.restype = BOOL
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if thread is not None and thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=2.0)

    def close(self) -> None:
        self.stop()

    def _handle_wm_close(self, *, destroy_hwnd: Callable[[], Any] | None = None) -> int:
        """Destroy the native pill HWND and fire ``on_close`` only on user-initiated close."""
        with self._lock:
            internal = self._internal_close
            cb = self.on_close
            self.running = False
            self.visible = False
        if destroy_hwnd is not None:
            with contextlib.suppress(Exception):
                destroy_hwnd()
        if not internal and cb is not None:
            with contextlib.suppress(Exception):
                cb()
        return 0

    def post_json(self, payload: dict[str, Any] | str) -> bool:
        if isinstance(payload, str):
            try:
                parsed = json.loads(payload)
            except ValueError:
                parsed = {"type": "log", "line": payload}
        elif isinstance(payload, dict):
            parsed = dict(payload)
        else:
            parsed = {"type": "state", "action_status": str(payload)}

        with self._lock:
            self.last_payload = parsed
            kind = str(parsed.get("type") or "")
            if kind == "state":
                if parsed.get("state"):
                    self.state = str(parsed["state"])
                action = str(parsed.get("action_status") or "").strip()
                self.status_text = action if action else f"Simmy: {self.state}"
            elif kind == "transcript":
                text = str(parsed.get("text") or "").strip()
                if text:
                    self.status_text = text[:96]
            elif kind == "log":
                line = str(parsed.get("line") or "").strip()
                if line:
                    self.status_text = line[:96]
            elif "status" in parsed or "message" in parsed:
                self.status_text = str(parsed.get("message") or parsed.get("status") or self.status_text)[:96]
            hwnd = self.hwnd
            active = self.running

        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                user32.InvalidateRect.argtypes = [HWND, ctypes.POINTER(RECT), BOOL]
                user32.InvalidateRect.restype = BOOL
                user32.InvalidateRect(hwnd, None, 1)
        return active

    def show(self, *, activate: bool = False) -> None:
        with self._lock:
            self.visible = True
            self._last_show_activate = bool(activate)
            hwnd = self.hwnd
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                with contextlib.suppress(TypeError, AttributeError):
                    user32.ShowWindow.argtypes = [HWND, INT]
                    user32.ShowWindow.restype = BOOL
                user32.ShowWindow(hwnd, SW_SHOW if activate else SW_SHOWNOACTIVATE)
                if activate:
                    with contextlib.suppress(TypeError, AttributeError):
                        user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                        user32.PostMessageW.restype = BOOL
                    user32.PostMessageW(hwnd, WM_APP_REQUEST_FOCUS, 0, 0)

    def request_focus(self) -> None:
        """Post ``WM_APP_REQUEST_FOCUS`` to activate the Win32 pill window on its UI thread."""
        with self._lock:
            hwnd = self.hwnd
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                with contextlib.suppress(TypeError, AttributeError):
                    user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                    user32.PostMessageW.restype = BOOL
                user32.PostMessageW(hwnd, WM_APP_REQUEST_FOCUS, 0, 0)

    def hide(self) -> None:
        with self._lock:
            self.visible = False
            hwnd = self.hwnd
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                user32.ShowWindow.argtypes = [HWND, INT]
                user32.ShowWindow.restype = BOOL
                user32.ShowWindow(hwnd, SW_HIDE)

    def resize(self, width: int, height: int) -> None:
        w = max(44, int(width))
        h = max(36, int(height))
        with self._lock:
            self.width = w
            self.height = h
            hwnd = self.hwnd
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                user32.SetWindowPos.argtypes = [HWND, HWND, INT, INT, INT, INT, UINT]
                user32.SetWindowPos.restype = BOOL
                user32.SetWindowPos(hwnd, 0, 0, 0, w, h, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)

    def set_position(self, x: int, y: int) -> None:
        px, py = int(x), int(y)
        with self._lock:
            self.position = (px, py)
            hwnd = self.hwnd
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                user32.SetWindowPos.argtypes = [HWND, HWND, INT, INT, INT, INT, UINT]
                user32.SetWindowPos.restype = BOOL
                user32.SetWindowPos(hwnd, 0, px, py, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)

    def _run_win32_loop(self) -> None:  # pragma: no cover - Windows-only native message loop
        with _LIVE_WIN32_HOSTS_LOCK:
            _LIVE_WIN32_HOSTS.add(self)
        try:
            user32 = _win_dll("user32", use_last_error=True)
            gdi32 = _win_dll("gdi32", use_last_error=True)
            kernel32 = _win_dll("kernel32", use_last_error=True)

            user32.DefWindowProcW.argtypes = [HWND, UINT, WPARAM, LPARAM]
            user32.DefWindowProcW.restype = LRESULT
            user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
            user32.RegisterClassExW.restype = WORD
            user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, HINSTANCE]
            user32.UnregisterClassW.restype = BOOL
            user32.CreateWindowExW.argtypes = [
                DWORD,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                DWORD,
                INT,
                INT,
                INT,
                INT,
                HWND,
                HMENU,
                HINSTANCE,
                ctypes.c_void_p,
            ]
            user32.CreateWindowExW.restype = HWND
            user32.ShowWindow.argtypes = [HWND, INT]
            user32.ShowWindow.restype = BOOL
            user32.DestroyWindow.argtypes = [HWND]
            user32.DestroyWindow.restype = BOOL
            user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
            user32.PostMessageW.restype = BOOL
            user32.PostQuitMessage.argtypes = [INT]
            user32.PostQuitMessage.restype = None
            user32.GetWindowLongW.argtypes = [HWND, INT]
            user32.GetWindowLongW.restype = LONG
            user32.SetWindowLongW.argtypes = [HWND, INT, LONG]
            user32.SetWindowLongW.restype = LONG
            user32.SetForegroundWindow.argtypes = [HWND]
            user32.SetForegroundWindow.restype = BOOL
            user32.SetFocus.argtypes = [HWND]
            user32.SetFocus.restype = HWND
            user32.SetWindowDisplayAffinity.argtypes = [HWND, DWORD]
            user32.SetWindowDisplayAffinity.restype = BOOL
            user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), HWND, UINT, UINT]
            user32.GetMessageW.restype = BOOL
            user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
            user32.TranslateMessage.restype = BOOL
            user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
            user32.DispatchMessageW.restype = LRESULT
            user32.BeginPaint.argtypes = [HWND, ctypes.POINTER(PAINTSTRUCT)]
            user32.BeginPaint.restype = HDC
            user32.EndPaint.argtypes = [HWND, ctypes.POINTER(PAINTSTRUCT)]
            user32.EndPaint.restype = BOOL
            user32.GetClientRect.argtypes = [HWND, ctypes.POINTER(RECT)]
            user32.GetClientRect.restype = BOOL
            user32.FillRect.argtypes = [HDC, ctypes.POINTER(RECT), HBRUSH]
            user32.FillRect.restype = INT
            user32.DrawTextW.argtypes = [HDC, ctypes.c_wchar_p, INT, ctypes.POINTER(RECT), UINT]
            user32.DrawTextW.restype = INT
            user32.LoadCursorW.argtypes = [HINSTANCE, ctypes.c_void_p]
            user32.LoadCursorW.restype = HCURSOR
            gdi32.CreateSolidBrush.argtypes = [DWORD]
            gdi32.CreateSolidBrush.restype = HBRUSH
            gdi32.DeleteObject.argtypes = [HANDLE]
            gdi32.DeleteObject.restype = BOOL
            gdi32.SetBkMode.argtypes = [HDC, INT]
            gdi32.SetBkMode.restype = INT
            gdi32.SetTextColor.argtypes = [HDC, DWORD]
            gdi32.SetTextColor.restype = DWORD
            kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
            kernel32.GetModuleHandleW.restype = HMODULE

            def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_MOUSEACTIVATE:
                    return MA_NOACTIVATE
                if msg == WM_APP_REQUEST_FOCUS:
                    handle_request_focus(hwnd, user32=user32, post_deferred_focus=False)
                    return 0
                if msg == WM_PAINT:
                    ps = PAINTSTRUCT()
                    hdc = user32.BeginPaint(hwnd, ctypes.byref(ps))
                    if hdc:
                        rc = RECT()
                        user32.GetClientRect(hwnd, ctypes.byref(rc))
                        brush = gdi32.CreateSolidBrush(0x00221C18)
                        user32.FillRect(hdc, ctypes.byref(rc), brush)
                        gdi32.DeleteObject(brush)
                        gdi32.SetBkMode(hdc, TRANSPARENT_BKMODE)
                        gdi32.SetTextColor(hdc, 0x00F5F5F5)
                        rc.left += 16
                        rc.right -= 16
                        with self._lock:
                            label = self.status_text
                        user32.DrawTextW(
                            hdc,
                            label,
                            -1,
                            ctypes.byref(rc),
                            DT_LEFT | DT_VCENTER | DT_SINGLELINE | DT_END_ELLIPSIS,
                        )
                        user32.EndPaint(hwnd, ctypes.byref(ps))
                    return 0
                if msg == WM_CLOSE:
                    return self._handle_wm_close(destroy_hwnd=lambda: user32.DestroyWindow(hwnd))
                if msg == WM_DESTROY:
                    with self._lock:
                        if self.hwnd == hwnd:
                            self.hwnd = 0
                    user32.PostQuitMessage(0)
                    return 0
                return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

            self._wndproc_ref = _WNDPROC_TYPE(_wndproc)
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = _next_win_class_name("SimmyWin32PillFallback")
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
            wc.lpszClassName = cls_name
            user32.RegisterClassExW(ctypes.byref(wc))
            self._registered_cls_name = cls_name
            self._registered_hinst = hinst

            px, py = self.position
            hwnd = user32.CreateWindowExW(
                FALLBACK_PILL_EX_STYLE,
                cls_name,
                "Simmy",
                FALLBACK_PILL_STYLE,
                px,
                py,
                self.width,
                self.height,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                self._ready.set()
                return

            with self._lock:
                self.hwnd = int(hwnd)

            with contextlib.suppress(Exception):
                self.capture_excluded = apply_capture_exclusion(
                    self.hwnd,
                    exclude_capture=self.exclude_capture,
                    user32=user32,
                )

            with contextlib.suppress(Exception):
                dwmapi = _win_dll("dwmapi", use_last_error=True)
                dwmapi.DwmSetWindowAttribute.argtypes = [HWND, DWORD, ctypes.c_void_p, DWORD]
                dwmapi.DwmSetWindowAttribute.restype = HRESULT
                dark = BOOL(1)
                dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark), 4)
                corner = DWORD(DWMWCP_ROUND)
                dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner), 4)
                if supports_host_backdrop_brush():
                    backdrop = DWORD(DWMSBT_TRANSIENTWINDOW)
                    dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(backdrop), 4)

            if self.visible:
                if self._last_show_activate:
                    user32.ShowWindow(hwnd, SW_SHOW)
                    handle_request_focus(hwnd, user32=user32, post_deferred_focus=False)
                else:
                    user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            self._ready.set()

            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            log.debug("Win32PillFallback message loop ended: %s", exc)
        finally:
            with self._lock:
                self.hwnd = 0
            cls_reg = getattr(self, "_registered_cls_name", None)
            hinst_reg = getattr(self, "_registered_hinst", None)
            if cls_reg:
                unreg_ok = False
                with contextlib.suppress(Exception):
                    unreg_ok = bool(user32.UnregisterClassW(cls_reg, hinst_reg))
                if not unreg_ok and getattr(self, "_wndproc_ref", None) is not None:
                    with _LIVE_WIN32_HOSTS_LOCK:
                        _ORPHAN_WNDPROC_PINS.append(self._wndproc_ref)
                self._registered_cls_name = None
            self._ready.set()
            with _LIVE_WIN32_HOSTS_LOCK:
                _LIVE_WIN32_HOSTS.discard(self)


# ===========================================================================
# 10. Native Composition WebView2 Glass Host (`WebView2GlassHost`)
# ===========================================================================


class WebView2GlassHost:
    """Native ``ICoreWebView2CompositionController`` host with Win11 HostBackdropBrush
    and automatic degradation to ``Win32PillFallback`` on missing runtime or crash loop.
    """

    def __init__(
        self,
        html_path: str | Path,
        user_data_dir: str | Path | None = None,
        on_message: Callable[[dict[str, Any]], None] | None = None,
        on_window_moved: Callable[[int, int], None] | None = None,
        on_fallback: Callable[[str], None] | None = None,
        on_close: Callable[[], None] | None = None,
        *,
        width: int = 640,
        height: int = 64,
        x: int | None = None,
        y: int | None = None,
        corner_radius: float = 24.0,
        exclude_capture: bool = True,
        max_crashes: int = 2,
        crash_window_s: float = 60.0,
        runtime_checker: Callable[[], bool] | None = None,
        loader_finder: Callable[[], Path | None] | None = None,
        fallback_factory: Callable[..., Win32PillFallback] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        self.html_path = Path(html_path)
        self.user_data_dir = Path(user_data_dir) if user_data_dir is not None else None
        self.on_message = on_message
        self.on_window_moved = on_window_moved
        self.on_fallback = on_fallback
        self.on_close = on_close

        self.width = max(44, int(width))
        self.height = max(36, int(height))
        self.corner_radius = max(0.0, float(corner_radius))
        self.position: tuple[int, int] = (48 if x is None else int(x), 48 if y is None else int(y))
        self.exclude_capture: bool = bool(exclude_capture)
        self.capture_excluded: bool = False

        self._runtime_checker = runtime_checker or is_webview2_runtime_installed
        self._loader_finder = loader_finder or find_webview2_loader
        self._fallback_factory = fallback_factory or Win32PillFallback
        self._crash_guard = CrashLoopGuard(max_crashes=max_crashes, window_s=crash_window_s, clock=clock)
        self._move_debouncer = MoveDebouncer(on_window_moved)
        self._pins = ComCallbackPinTable()

        self._lock = threading.Lock()
        self._sta_queue: queue.SimpleQueue[Callable[[], None]] = queue.SimpleQueue()
        self._pending_json: list[str] = []
        self._last_payload: dict[str, Any] | str | None = None
        self._focus_zones: list[tuple[int, int, int, int]] = []
        self._interactive_focus_enabled: bool = True
        self._suspended: bool = False
        self._visible: bool = False
        self._running: bool = False
        self._last_show_activate: bool = False
        self._fallback_triggered: bool = False
        self._pending_crash_kind: int | None = None
        self._internal_close: bool = False

        self._fallback: Win32PillFallback | None = None
        self._fallback_reason: str | None = None

        # Native STA / COM handles
        self._sta_thread: threading.Thread | None = None
        self._sta_ready = threading.Event()
        self._sta_init_error: str | None = None
        self._wndproc_ref: Any = None
        self._loader_handle: int = 0
        self._hwnd: int = 0
        self._compositor: Win11BackdropCompositor | None = None
        self._env_ptr: int = 0
        self._comp_ctrl_ptr: int = 0
        self._ctrl_ptr: int = 0
        self._webview_ptr: int = 0
        self._msg_token = EventRegistrationToken(0)
        self._proc_failed_token = EventRegistrationToken(0)
        self._webview_ready: bool = False

    @property
    def backend_name(self) -> str:
        with self._lock:
            return self._fallback.backend_name if self._fallback is not None else "webview2"

    @property
    def fallback(self) -> Win32PillFallback | None:
        with self._lock:
            return self._fallback

    @property
    def fallback_reason(self) -> str | None:
        with self._lock:
            return self._fallback_reason

    @property
    def is_suspended(self) -> bool:
        with self._lock:
            return self._suspended

    @property
    def hwnd(self) -> int:
        with self._lock:
            if self._fallback is not None:
                return self._fallback.hwnd
            return self._hwnd

    def set_focus_zones(self, zones: Sequence[tuple[int, int, int, int]]) -> None:
        """Configure client-coordinate interactive text-input zones allowed to activate the window."""
        with self._lock:
            self._focus_zones = [(int(a), int(b), int(c), int(d)) for a, b, c, d in zones]

    def set_interactive_focus(self, enabled: bool) -> None:
        """Toggle whether mouse clicks may activate the window for text input."""
        with self._lock:
            self._interactive_focus_enabled = bool(enabled)

    def start(self) -> bool:
        """Start the native WebView2 host, or automatically degrade to ``Win32PillFallback``."""
        with self._lock:
            if self._running:
                return True
            self._internal_close = False
            self._fallback_triggered = False
            self._pending_crash_kind = None
            self._running = True
            self._visible = True

        if not self._runtime_checker():
            self._activate_fallback("webview2_runtime_missing")
            return True

        loader_path = self._loader_finder()
        if loader_path is None:
            self._activate_fallback("webview2_loader_missing")
            return True

        if not IS_WIN:
            self._activate_fallback("non_windows_platform")
            return True

        self._sta_ready.clear()
        self._sta_init_error = None
        self._sta_thread = threading.Thread(
            target=self._run_sta_thread,
            args=(loader_path,),
            name="simmy-webview2-sta",
            daemon=True,
        )
        self._sta_thread.start()
        self._sta_ready.wait(timeout=8.0)

        if self._sta_init_error is not None or not self._hwnd:
            reason = self._sta_init_error or "webview2_init_timeout"
            self._teardown_webview2_sta()
            self._activate_fallback(reason)
        return True

    def stop(self) -> None:
        """Cleanly close WebView2 COM objects, stop STA loop, and stop any active fallback."""
        self._move_debouncer.cancel()
        with self._lock:
            self._internal_close = True
            self._running = False
            self._visible = False
            fb = self._fallback
        self._teardown_webview2_sta()
        if fb is not None:
            fb.stop()

    def close(self) -> None:
        self.stop()

    def post_json(self, payload: dict[str, Any] | str) -> bool:
        """Send a JSON message to WebView2 (via ``PostWebMessageAsJson``) or ``Win32PillFallback``."""
        with self._lock:
            self._last_payload = payload
            fb = self._fallback
        if fb is not None:
            return fb.post_json(payload)

        text = payload if isinstance(payload, str) else json.dumps(payload, allow_nan=False)
        with self._lock:
            if not self._webview_ready or not self._webview_ptr:
                self._pending_json.append(text)
                return self._running
        self._post_to_sta(lambda: self._sta_post_web_message(text))
        return True

    def show(self, *, activate: bool = False) -> None:
        act = bool(activate)
        with self._lock:
            self._visible = True
            self._last_show_activate = act
            fb = self._fallback
        if fb is not None:
            fb.show(activate=act)
            return
        self._post_to_sta(lambda: self._sta_show(activate=act))

    def request_focus(self) -> None:
        """Activate the native glass window and move keyboard focus into WebView2."""
        with self._lock:
            fb = self._fallback
            hwnd = self._hwnd
        if fb is not None:
            fb.request_focus()
            return
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                with contextlib.suppress(TypeError, AttributeError):
                    user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                    user32.PostMessageW.restype = BOOL
                user32.PostMessageW(hwnd, WM_APP_REQUEST_FOCUS, 0, 0)
            return
        self._post_to_sta(self._sta_request_focus)

    def hide(self) -> None:
        with self._lock:
            self._visible = False
            fb = self._fallback
        if fb is not None:
            fb.hide()
            return
        self._post_to_sta(self._sta_hide)

    def resize(self, width: int, height: int) -> None:
        w = max(44, int(width))
        h = max(36, int(height))
        with self._lock:
            self.width = w
            self.height = h
            fb = self._fallback
        if fb is not None:
            fb.resize(w, h)
            return
        self._post_to_sta(lambda: self._sta_resize(w, h))

    def set_position(self, x: int, y: int) -> None:
        px, py = int(x), int(y)
        with self._lock:
            self.position = (px, py)
            fb = self._fallback
        if fb is not None:
            fb.set_position(px, py)
            return
        self._post_to_sta(lambda: self._sta_set_position(px, py))

    def set_theme(self, dark: bool) -> None:
        """Update Win11 immersive dark-mode attribute on the STA thread without disturbing glass styles."""
        flag = bool(dark)
        self._post_to_sta(lambda: self._sta_set_theme(flag))

    def suspend_idle(self) -> dict[str, Any]:
        """Suspend idle WebView2 (hides BEFORE ``TrySuspend``, lowers memory target level)."""
        with self._lock:
            self._suspended = True
            fb = self._fallback
            ctrl = self._ctrl_ptr
            wv = self._webview_ptr
            sta = self._sta_thread
        if fb is not None:
            fb.hide()
            return {"fallback": True, "hidden": True}
        if not ctrl or not wv:
            return {"hidden": False, "try_suspend_hr": E_NOINTERFACE, "memory_level_supported": False}
        if sta is not None and sta.is_alive() and threading.current_thread() is not sta:
            done = threading.Event()
            box: dict[str, Any] = {}

            def _do() -> None:
                try:
                    with self._lock:
                        c_ptr = self._ctrl_ptr
                        w_ptr = self._webview_ptr
                    if c_ptr and w_ptr:
                        box.update(suspend_webview_idle(c_ptr, w_ptr, pin_table=self._pins))
                finally:
                    done.set()

            self._post_to_sta(_do)
            done.wait(timeout=1.0)
            return box
        return suspend_webview_idle(ctrl, wv, pin_table=self._pins)

    def resume_from_idle(self) -> dict[str, Any]:
        """Resume suspended WebView2 and make it visible again."""
        with self._lock:
            self._suspended = False
            fb = self._fallback
            ctrl = self._ctrl_ptr
            wv = self._webview_ptr
            sta = self._sta_thread
        if fb is not None:
            fb.show()
            return {"fallback": True, "visible": True}
        if not ctrl or not wv:
            return {"resumed": False, "visible": False}
        if sta is not None and sta.is_alive() and threading.current_thread() is not sta:
            done = threading.Event()
            box: dict[str, Any] = {}

            def _do() -> None:
                try:
                    with self._lock:
                        c_ptr = self._ctrl_ptr
                        w_ptr = self._webview_ptr
                    if c_ptr and w_ptr:
                        box.update(resume_webview_from_idle(c_ptr, w_ptr))
                finally:
                    done.set()

            self._post_to_sta(_do)
            done.wait(timeout=1.0)
            return box
        return resume_webview_from_idle(ctrl, wv)

    def handle_process_failed(
        self,
        kind: int,
        *,
        now: float | None = None,
        post_message: Callable[[int, int, int, int], Any] | None = None,
    ) -> bool:
        """Handle a WebView2 ``ProcessFailed`` event; defer fallback via ``WM_APP_CRASH_FALLBACK``.

        NEVER releases WebView2 COM objects or clears ``self._pins`` synchronously inside
        the COM callback when an STA HWND / dispatcher is active, preventing use-after-free
        when WebView2 calls ``pf_handler->Release()`` after ``_on_process_failed`` returns.
        """
        with self._lock:
            if self._fallback_triggered:
                return True
        tripped = self._crash_guard.record_crash(now=now)
        if not tripped:
            log.warning("WebView2 process failed (kind=%d); below crash-loop threshold", kind)
            return False
        log.error("WebView2 crash loop detected (kind=%d); scheduling deferred Win32PillFallback", kind)
        with self._lock:
            if self._fallback_triggered:
                return True
            self._fallback_triggered = True
            self._pending_crash_kind = int(kind)
            hwnd = self._hwnd

        if post_message is not None:
            post_message(int(hwnd), WM_APP_CRASH_FALLBACK, int(kind), 0)
            return True

        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                with contextlib.suppress(TypeError, AttributeError):
                    user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                    user32.PostMessageW.restype = BOOL
                user32.PostMessageW(hwnd, WM_APP_CRASH_FALLBACK, int(kind), 0)
            return True

        # Headless / non-Windows path (no active Win32 STA message pump).
        self._handle_crash_fallback(int(kind))
        return True

    def _handle_crash_fallback(
        self,
        kind: int,
        *,
        destroy_hwnd: Callable[[], Any] | None = None,
    ) -> Win32PillFallback:
        """Run deferred crash-loop teardown and transition cleanly to ``Win32PillFallback``.

        Releases WebView2 COM objects WITHOUT clearing ``self._pins``; COM callback
        pins are cleared strictly after ``DestroyWindow`` and STA message loop exit.
        """
        with self._lock:
            self._internal_close = True
            self._fallback_triggered = True
        self._release_webview2_objects()
        fb = self._activate_fallback(f"webview2_crash_loop:kind={int(kind)}")
        if destroy_hwnd is not None:
            with contextlib.suppress(Exception):
                destroy_hwnd()
        return fb

    def _handle_wm_close(self, *, destroy_hwnd: Callable[[], Any] | None = None) -> int:
        """Close the native glass HWND and invoke ``on_close`` ONLY on user-initiated close."""
        with self._lock:
            internal = self._internal_close or self._fallback_triggered
            cb = self.on_close
            if not internal:
                self._running = False
                self._visible = False
        self._release_webview2_objects()
        if destroy_hwnd is not None:
            with contextlib.suppress(Exception):
                destroy_hwnd()
        if not internal and cb is not None:
            with contextlib.suppress(Exception):
                cb()
        return 0

    def _activate_fallback(self, reason: str) -> Win32PillFallback:
        with self._lock:
            if self._fallback is not None:
                return self._fallback
            px, py = self.position
            fb = self._fallback_factory(
                width=self.width,
                height=self.height,
                x=px,
                y=py,
                exclude_capture=self.exclude_capture,
                on_message=self.on_message,
                on_window_moved=self.on_window_moved,
                on_close=self.on_close,
            )
            fb.set_position(px, py)
            self._fallback = fb
            self._fallback_reason = reason
            last_payload = self._last_payload

        fb.start()
        if last_payload is not None:
            fb.post_json(last_payload)
        if self.on_fallback is not None:
            with contextlib.suppress(Exception):
                self.on_fallback(reason)
        return fb

    def _post_to_sta(self, fn: Callable[[], None]) -> None:
        self._sta_queue.put(fn)
        hwnd = self._hwnd
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                user32.PostMessageW.restype = BOOL
                user32.PostMessageW(hwnd, WM_APP_DISPATCH_QUEUE, 0, 0)

    def _drain_sta_queue(self) -> None:
        while True:
            try:
                fn = self._sta_queue.get_nowait()
            except queue.Empty:
                break
            try:
                fn()
            except Exception as exc:
                log.debug("WebView2 STA task error: %s", exc)

    def _release_webview2_objects(self) -> None:
        with self._lock:
            wv = self._webview_ptr
            ctrl = self._ctrl_ptr
            comp = self._comp_ctrl_ptr
            env = self._env_ptr
            self._webview_ptr = 0
            self._ctrl_ptr = 0
            self._comp_ctrl_ptr = 0
            self._env_ptr = 0
            self._webview_ready = False
            compositor = self._compositor
            self._compositor = None

        if wv:
            with contextlib.suppress(Exception):
                if self._msg_token.value:
                    _com_call(
                        wv, VTABLE_WV2_REMOVE_WEB_MESSAGE_RECEIVED, HRESULT, (EventRegistrationToken,), self._msg_token
                    )
                    self._msg_token = EventRegistrationToken(0)
                if self._proc_failed_token.value:
                    _com_call(
                        wv,
                        VTABLE_WV2_REMOVE_PROCESS_FAILED,
                        HRESULT,
                        (EventRegistrationToken,),
                        self._proc_failed_token,
                    )
                    self._proc_failed_token = EventRegistrationToken(0)
                _com_release(wv)
        if ctrl:
            with contextlib.suppress(Exception):
                _com_call(ctrl, VTABLE_CTRL_CLOSE, HRESULT, ())
                _com_release(ctrl)
        if comp:
            with contextlib.suppress(Exception):
                _com_call(comp, VTABLE_COMP_PUT_ROOT_VISUAL_TARGET, HRESULT, (ctypes.c_void_p,), None)
                _com_release(comp)
        if env:
            with contextlib.suppress(Exception):
                _com_release(env)
        if compositor is not None:
            with contextlib.suppress(Exception):
                compositor.close()

    def _teardown_webview2_sta(self) -> None:
        with self._lock:
            self._internal_close = True
        thread = self._sta_thread
        hwnd = self._hwnd
        self._sta_thread = None
        if thread is None:
            self._release_webview2_objects()
            self._pins.clear()
            return
        if IS_WIN and hwnd:
            with contextlib.suppress(Exception):
                user32 = _win_dll("user32", use_last_error=True)
                with contextlib.suppress(TypeError, AttributeError):
                    user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
                    user32.PostMessageW.restype = BOOL
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=3.0)

    # ------------------------------------------------------- STA thread helpers
    def _sta_post_web_message(self, text: str) -> None:
        if not self._webview_ptr:
            return
        _com_call(self._webview_ptr, VTABLE_WV2_POST_WEB_MESSAGE_AS_JSON, HRESULT, (ctypes.c_wchar_p,), text)

    def _sta_set_theme(self, dark: bool) -> None:
        if not self._hwnd or not IS_WIN:
            return
        with contextlib.suppress(Exception):
            dwmapi = _win_dll("dwmapi", use_last_error=True)
            dwmapi.DwmSetWindowAttribute.argtypes = [HWND, DWORD, ctypes.c_void_p, DWORD]
            dwmapi.DwmSetWindowAttribute.restype = HRESULT
            val = BOOL(1 if dark else 0)
            dwmapi.DwmSetWindowAttribute(
                self._hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(val), ctypes.sizeof(val)
            )

    def _sta_show(self, *, activate: bool = False) -> None:
        if self._hwnd and IS_WIN:
            user32 = _win_dll("user32", use_last_error=True)
            with contextlib.suppress(TypeError, AttributeError):
                user32.ShowWindow.argtypes = [HWND, INT]
                user32.ShowWindow.restype = BOOL
                user32.IsIconic.argtypes = [HWND]
                user32.IsIconic.restype = BOOL
            is_iconic = False
            with contextlib.suppress(Exception):
                is_iconic = bool(user32.IsIconic(self._hwnd))
            if is_iconic:
                user32.ShowWindow(self._hwnd, 9)  # SW_RESTORE
            else:
                user32.ShowWindow(self._hwnd, SW_SHOW if activate else SW_SHOWNOACTIVATE)
            if activate:
                handle_request_focus(self._hwnd, user32=user32, post_deferred_focus=True)
        if self._ctrl_ptr:
            _com_call(self._ctrl_ptr, VTABLE_CTRL_PUT_IS_VISIBLE, HRESULT, (BOOL,), 1)
            if activate and not (self._hwnd and IS_WIN):
                handle_deferred_focus(self._ctrl_ptr, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC)

    def _sta_request_focus(self) -> None:
        if self._hwnd and IS_WIN:
            user32 = _win_dll("user32", use_last_error=True)
            handle_request_focus(self._hwnd, user32=user32, post_deferred_focus=True)
        elif self._ctrl_ptr:
            handle_deferred_focus(self._ctrl_ptr, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC)

    def _sta_hide(self) -> None:
        if self._ctrl_ptr:
            _com_call(self._ctrl_ptr, VTABLE_CTRL_PUT_IS_VISIBLE, HRESULT, (BOOL,), 0)
        if self._hwnd and IS_WIN:
            user32 = _win_dll("user32", use_last_error=True)
            user32.ShowWindow.argtypes = [HWND, INT]
            user32.ShowWindow.restype = BOOL
            user32.ShowWindow(self._hwnd, SW_HIDE)

    def _sta_resize(self, w: int, h: int) -> None:
        dpi_scale = 1.0
        if self._hwnd and IS_WIN:
            user32 = _win_dll("user32", use_last_error=True)
            user32.SetWindowPos.argtypes = [HWND, HWND, INT, INT, INT, INT, UINT]
            user32.SetWindowPos.restype = BOOL
            user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(RECT)]
            user32.GetWindowRect.restype = BOOL
            rc = RECT()
            moved = False
            if user32.GetWindowRect(self._hwnd, ctypes.byref(rc)):
                wa = self._query_monitor_work_area(self._hwnd)
                cx, cy = clamp_window_position(int(rc.left), int(rc.top), w, h, wa)
                if cx != int(rc.left) or cy != int(rc.top):
                    user32.SetWindowPos(self._hwnd, 0, cx, cy, w, h, SWP_NOZORDER | SWP_NOACTIVATE)
                    with self._lock:
                        self.position = (cx, cy)
                    moved = True
            if not moved:
                user32.SetWindowPos(self._hwnd, 0, 0, 0, w, h, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
            with contextlib.suppress(Exception):
                get_dpi = getattr(user32, "GetDpiForWindow", None)
                if get_dpi is not None:
                    get_dpi.argtypes = [HWND]
                    get_dpi.restype = UINT
                    dpi_val = int(get_dpi(self._hwnd) or 96)
                    if dpi_val > 0:
                        dpi_scale = dpi_val / 96.0
        if self._compositor is not None:
            logical_w = w / max(0.5, dpi_scale)
            logical_h = h / max(0.5, dpi_scale)
            is_orb = logical_w <= 72 and logical_h <= 72
            if is_orb:
                rad = float(min(w, h)) / 2.0
            elif logical_h <= 104:
                rad = min(float(h) / 2.0, 29.0 * dpi_scale)
            else:
                rad = 20.0 * dpi_scale
            self._compositor.resize(w, h, corner_radius=rad, show_backdrop=not is_orb)
        if self._ctrl_ptr:
            _com_call(self._ctrl_ptr, VTABLE_CTRL_PUT_BOUNDS, HRESULT, (RECT,), RECT(0, 0, w, h))
            _com_call(self._ctrl_ptr, VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED, HRESULT, ())

    def _sta_set_position(self, x: int, y: int) -> None:
        if self._hwnd and IS_WIN:
            user32 = _win_dll("user32", use_last_error=True)
            user32.SetWindowPos.argtypes = [HWND, HWND, INT, INT, INT, INT, UINT]
            user32.SetWindowPos.restype = BOOL
            user32.SetWindowPos(self._hwnd, 0, x, y, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
        if self._ctrl_ptr:
            _com_call(self._ctrl_ptr, VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED, HRESULT, ())

    def _query_monitor_work_area(self, hwnd: int) -> tuple[int, int, int, int]:  # pragma: no cover - Windows-only
        user32 = _win_dll("user32", use_last_error=True)
        user32.MonitorFromWindow.argtypes = [HWND, DWORD]
        user32.MonitorFromWindow.restype = HMONITOR
        user32.GetMonitorInfoW.argtypes = [HMONITOR, ctypes.POINTER(MONITORINFO)]
        user32.GetMonitorInfoW.restype = BOOL
        hmon = user32.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        if hmon:
            mi = MONITORINFO()
            mi.cbSize = ctypes.sizeof(MONITORINFO)
            if user32.GetMonitorInfoW(hmon, ctypes.byref(mi)):
                r = mi.rcWork
                return (int(r.left), int(r.top), int(r.right), int(r.bottom))
        return (0, 0, 1920, 1080)

    def _run_sta_thread(self, loader_path: Path) -> None:  # pragma: no cover - Windows-only native STA loop
        with _LIVE_WIN32_HOSTS_LOCK:
            _LIVE_WIN32_HOSTS.add(self)
        ole32 = _win_dll("ole32", use_last_error=True)
        user32 = _win_dll("user32", use_last_error=True)
        kernel32 = _win_dll("kernel32", use_last_error=True)

        ole32.OleInitialize.argtypes = [ctypes.c_void_p]
        ole32.OleInitialize.restype = HRESULT
        ole32.OleUninitialize.argtypes = []
        ole32.OleUninitialize.restype = None
        ole32.CoTaskMemFree.argtypes = [ctypes.c_void_p]
        ole32.CoTaskMemFree.restype = None

        user32.DefWindowProcW.argtypes = [HWND, UINT, WPARAM, LPARAM]
        user32.DefWindowProcW.restype = LRESULT
        user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
        user32.RegisterClassExW.restype = WORD
        user32.UnregisterClassW.argtypes = [ctypes.c_wchar_p, HINSTANCE]
        user32.UnregisterClassW.restype = BOOL
        user32.CreateWindowExW.argtypes = [
            DWORD,
            ctypes.c_wchar_p,
            ctypes.c_wchar_p,
            DWORD,
            INT,
            INT,
            INT,
            INT,
            HWND,
            HMENU,
            HINSTANCE,
            ctypes.c_void_p,
        ]
        user32.CreateWindowExW.restype = HWND
        user32.ShowWindow.argtypes = [HWND, INT]
        user32.ShowWindow.restype = BOOL
        user32.DestroyWindow.argtypes = [HWND]
        user32.DestroyWindow.restype = BOOL
        user32.PostMessageW.argtypes = [HWND, UINT, WPARAM, LPARAM]
        user32.PostMessageW.restype = BOOL
        user32.PostQuitMessage.argtypes = [INT]
        user32.PostQuitMessage.restype = None
        user32.GetMessageW.argtypes = [ctypes.POINTER(MSG), HWND, UINT, UINT]
        user32.GetMessageW.restype = BOOL
        user32.TranslateMessage.argtypes = [ctypes.POINTER(MSG)]
        user32.TranslateMessage.restype = BOOL
        user32.DispatchMessageW.argtypes = [ctypes.POINTER(MSG)]
        user32.DispatchMessageW.restype = LRESULT
        user32.SetWindowPos.argtypes = [HWND, HWND, INT, INT, INT, INT, UINT]
        user32.SetWindowPos.restype = BOOL
        user32.GetWindowRect.argtypes = [HWND, ctypes.POINTER(RECT)]
        user32.GetWindowRect.restype = BOOL
        user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
        user32.GetCursorPos.restype = BOOL
        user32.ScreenToClient.argtypes = [HWND, ctypes.POINTER(POINT)]
        user32.ScreenToClient.restype = BOOL
        user32.LoadCursorW.argtypes = [HINSTANCE, ctypes.c_void_p]
        user32.LoadCursorW.restype = HCURSOR
        user32.GetWindowLongW.argtypes = [HWND, INT]
        user32.GetWindowLongW.restype = LONG
        user32.SetWindowLongW.argtypes = [HWND, INT, LONG]
        user32.SetWindowLongW.restype = LONG
        user32.SetForegroundWindow.argtypes = [HWND]
        user32.SetForegroundWindow.restype = BOOL
        user32.SetFocus.argtypes = [HWND]
        user32.SetFocus.restype = HWND
        user32.SetWindowDisplayAffinity.argtypes = [HWND, DWORD]
        user32.SetWindowDisplayAffinity.restype = BOOL

        kernel32.GetModuleHandleW.argtypes = [ctypes.c_wchar_p]
        kernel32.GetModuleHandleW.restype = HMODULE
        kernel32.GetProcAddress.argtypes = [HMODULE, ctypes.c_char_p]
        kernel32.GetProcAddress.restype = ctypes.c_void_p

        ole_hr = int(ole32.OleInitialize(None))
        ole_inited = ole_hr in (S_OK, S_FALSE)

        try:
            self._loader_handle = load_webview2_loader(loader_path, kernel32=kernel32)
            create_env_addr = kernel32.GetProcAddress(self._loader_handle, b"CreateCoreWebView2EnvironmentWithOptions")
            if not create_env_addr:
                self._sta_init_error = "webview2_loader_missing_export"
                self._sta_ready.set()
                return

            create_env_fn = _CALLBACK_FACTORY(
                HRESULT,
                ctypes.c_wchar_p,
                ctypes.c_wchar_p,
                ctypes.c_void_p,
                ctypes.c_void_p,
            )(create_env_addr)

            def _is_in_focus_zone(hwnd: int, click_point: tuple[int, int] | None = None) -> bool:
                with self._lock:
                    enabled = self._interactive_focus_enabled
                    zones = list(self._focus_zones)
                if not enabled:
                    return False
                if not zones:
                    return True
                if click_point is None:
                    pt = POINT()
                    if not (user32.GetCursorPos(ctypes.byref(pt)) and user32.ScreenToClient(hwnd, ctypes.byref(pt))):
                        return False
                    click_point = (int(pt.x), int(pt.y))
                return should_activate_on_click(enabled, zones, click_point)

            def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                if msg == WM_MOUSEACTIVATE:
                    return handle_mouse_activate(_is_in_focus_zone(hwnd))
                if msg == WM_SETFOCUS:
                    return handle_wm_setfocus(hwnd, post_message=user32.PostMessageW)
                if msg == WM_APP_DEFERRED_FOCUS:
                    handle_deferred_focus(self._ctrl_ptr, int(wparam))
                    return 0
                if msg == WM_APP_REQUEST_FOCUS:
                    handle_request_focus(hwnd, user32=user32, post_deferred_focus=True)
                    return 0
                if msg == WM_APP_CRASH_FALLBACK:
                    self._handle_crash_fallback(
                        int(wparam),
                        destroy_hwnd=lambda: user32.DestroyWindow(hwnd),
                    )
                    return 0
                if msg == WM_APP_DISPATCH_QUEUE:
                    self._drain_sta_queue()
                    return 0
                if msg == WM_DPICHANGED and lparam:
                    suggested = ctypes.cast(lparam, ctypes.POINTER(RECT)).contents
                    new_dpi = int(wparam & 0xFFFF) or 96
                    dpi_sc = max(1.0, float(new_dpi) / 96.0)

                    def _dpi_resize_visuals(vw: int, vh: int) -> None:
                        if self._compositor is None:
                            return
                        lw = vw / dpi_sc
                        lh = vh / dpi_sc
                        is_orb = lw <= 72 and lh <= 72
                        rad = (
                            float(min(vw, vh)) / 2.0
                            if is_orb
                            else (min(float(vh) / 2.0, 29.0 * dpi_sc) if lh <= 104 else 20.0 * dpi_sc)
                        )
                        self._compositor.resize(vw, vh, corner_radius=rad, show_backdrop=not is_orb)

                    w, h = handle_wm_dpichanged(
                        hwnd,
                        suggested,
                        controller_ptr=self._ctrl_ptr,
                        set_window_pos=user32.SetWindowPos,
                        on_resize_visuals=_dpi_resize_visuals,
                    )
                    with self._lock:
                        self.width = w
                        self.height = h
                        self.position = (int(suggested.left), int(suggested.top))
                    return 0
                if msg == WM_EXITSIZEMOVE:
                    rc = RECT()
                    if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                        wa = self._query_monitor_work_area(hwnd)
                        clamped = self._move_debouncer.schedule(
                            int(rc.left),
                            int(rc.top),
                            int(rc.right) - int(rc.left),
                            int(rc.bottom) - int(rc.top),
                            wa,
                        )
                        with self._lock:
                            self.position = clamped
                    return 0
                if msg == WM_WINDOWPOSCHANGED:
                    return handle_wm_windowposchanged(
                        hwnd,
                        wparam,
                        lparam,
                        controller_ptr=self._ctrl_ptr,
                        def_window_proc=user32.DefWindowProcW,
                    )
                if msg == WM_LBUTTONDOWN:
                    with contextlib.suppress(Exception):
                        user32.SetCapture(hwnd)
                    click_pt = (
                        ctypes.c_int16(lparam & 0xFFFF).value,
                        ctypes.c_int16((lparam >> 16) & 0xFFFF).value,
                    )
                    fg_now = 0
                    with contextlib.suppress(Exception):
                        fg_now = int(user32.GetForegroundWindow() or 0)
                    if fg_now != hwnd and _is_in_focus_zone(hwnd, click_pt):
                        handle_request_focus(hwnd, user32=user32, post_deferred_focus=True)
                elif msg == WM_LBUTTONUP:
                    with contextlib.suppress(Exception):
                        user32.ReleaseCapture()
                if msg in _WIN32_TO_WV2_MOUSE_EVENT and self._comp_ctrl_ptr:
                    ev_kind = _WIN32_TO_WV2_MOUSE_EVENT[msg]
                    vkeys = int(wparam) & 0xFFFF
                    if msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                        mdata = extract_wheel_delta_u32(wparam)
                    else:
                        mdata = (int(wparam) >> 16) & 0xFFFF
                    pt = POINT(ctypes.c_int16(lparam & 0xFFFF).value, ctypes.c_int16((lparam >> 16) & 0xFFFF).value)
                    if msg in (WM_MOUSEWHEEL, WM_MOUSEHWHEEL):
                        user32.ScreenToClient(hwnd, ctypes.byref(pt))
                    with contextlib.suppress(Exception):
                        _com_call(
                            self._comp_ctrl_ptr,
                            VTABLE_COMP_SEND_MOUSE_INPUT,
                            HRESULT,
                            (INT, INT, UINT32, POINT),
                            ev_kind,
                            vkeys,
                            mdata,
                            pt,
                        )
                    return 0
                if msg == WM_CLOSE:
                    return self._handle_wm_close(destroy_hwnd=lambda: user32.DestroyWindow(hwnd))
                if msg == WM_DESTROY:
                    with self._lock:
                        if self._hwnd == hwnd:
                            self._hwnd = 0
                    user32.PostQuitMessage(0)
                    return 0
                return int(user32.DefWindowProcW(hwnd, msg, wparam, lparam))

            self._wndproc_ref = _WNDPROC_TYPE(_wndproc)
            hinst = kernel32.GetModuleHandleW(None)
            cls_name = _next_win_class_name("SimmyWebView2Glass")
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.hCursor = user32.LoadCursorW(None, ctypes.c_void_p(IDC_ARROW))
            wc.lpszClassName = cls_name
            user32.RegisterClassExW(ctypes.byref(wc))
            self._registered_cls_name = cls_name
            self._registered_hinst = hinst

            px, py = self.position
            hwnd = user32.CreateWindowExW(
                GLASS_WINDOW_EX_STYLE,
                cls_name,
                "Simmy",
                GLASS_WINDOW_STYLE,
                px,
                py,
                self.width,
                self.height,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                self._sta_init_error = "create_window_failed"
                self._sta_ready.set()
                return
            self._hwnd = int(hwnd)

            with contextlib.suppress(Exception):
                self.capture_excluded = apply_capture_exclusion(
                    self._hwnd,
                    exclude_capture=self.exclude_capture,
                    user32=user32,
                )

            self._compositor = Win11BackdropCompositor(
                self._hwnd, self.width, self.height, corner_radius=self.corner_radius
            )
            visual_ptr = self._compositor.initialize()
            if not visual_ptr:
                self._sta_init_error = "composition_visual_init_failed"
                self._sta_ready.set()
                return

            def _on_message_received(_sender: int, args_ptr: int) -> int:
                if not args_ptr:
                    return S_OK
                raw_ptr = ctypes.c_void_p(0)
                hr = int(
                    _com_call(
                        args_ptr,
                        VTABLE_MSG_ARGS_GET_WEB_MESSAGE_AS_JSON,
                        HRESULT,
                        (ctypes.POINTER(ctypes.c_void_p),),
                        ctypes.byref(raw_ptr),
                    )
                )
                if hr == S_OK and raw_ptr.value:
                    try:
                        text = ctypes.wstring_at(raw_ptr.value)
                    finally:
                        ole32.CoTaskMemFree(raw_ptr.value)
                    if self.on_message is not None:
                        try:
                            parsed = parse_web_message_json(text)
                            if parsed is not None:
                                self.on_message(parsed)
                        except Exception as exc:
                            log.debug("Failed to handle WebView2 web message: %s", exc)
                return S_OK

            def _on_process_failed(_sender: int, args_ptr: int) -> int:
                kind = COREWEBVIEW2_PROCESS_FAILED_KIND_BROWSER_PROCESS_EXITED
                if args_ptr:
                    k_out = INT(0)
                    if (
                        int(
                            _com_call(
                                args_ptr,
                                VTABLE_PROC_FAILED_ARGS_GET_KIND,
                                HRESULT,
                                (ctypes.POINTER(INT),),
                                ctypes.byref(k_out),
                            )
                        )
                        == S_OK
                    ):
                        kind = int(k_out.value)
                self.handle_process_failed(kind, post_message=user32.PostMessageW)
                return S_OK

            def _on_comp_created(err_code: int, comp_ptr: int) -> int:
                if err_code != S_OK or not comp_ptr:
                    self._sta_init_error = f"composition_controller_failed:{err_code}"
                    self._sta_ready.set()
                    return S_OK
                _com_addref(comp_ptr)
                self._comp_ctrl_ptr = int(comp_ptr)
                ctrl_ptr = _com_query_interface(comp_ptr, IID_ICoreWebView2Controller)
                if not ctrl_ptr:
                    self._sta_init_error = "controller_qi_failed"
                    self._sta_ready.set()
                    return S_OK
                self._ctrl_ptr = ctrl_ptr

                # Transparent background so Win11 HostBackdropBrush shines through
                ctrl2_ptr = _com_query_interface(ctrl_ptr, IID_ICoreWebView2Controller2)
                if ctrl2_ptr:
                    try:
                        _com_call(
                            ctrl2_ptr,
                            VTABLE_CTRL2_PUT_DEFAULT_BACKGROUND_COLOR,
                            HRESULT,
                            (COREWEBVIEW2_COLOR,),
                            TRANSPARENT_COLOR,
                        )
                    finally:
                        _com_release(ctrl2_ptr)

                attach_root_visual_and_commit(comp_ptr, visual_ptr, self._compositor)
                _com_call(ctrl_ptr, VTABLE_CTRL_PUT_BOUNDS, HRESULT, (RECT,), RECT(0, 0, self.width, self.height))
                _com_call(ctrl_ptr, VTABLE_CTRL_PUT_IS_VISIBLE, HRESULT, (BOOL,), 1 if self._visible else 0)

                wv_out = ctypes.c_void_p(0)
                if (
                    int(
                        _com_call(
                            ctrl_ptr,
                            VTABLE_CTRL_GET_COREWEBVIEW2,
                            HRESULT,
                            (ctypes.POINTER(ctypes.c_void_p),),
                            ctypes.byref(wv_out),
                        )
                    )
                    != S_OK
                    or not wv_out.value
                ):
                    self._sta_init_error = "get_corewebview2_failed"
                    self._sta_ready.set()
                    return S_OK
                self._webview_ptr = int(wv_out.value)

                # Configure secure minimal WebView2 settings
                settings_out = ctypes.c_void_p(0)
                if (
                    int(
                        _com_call(
                            self._webview_ptr,
                            VTABLE_WV2_GET_SETTINGS,
                            HRESULT,
                            (ctypes.POINTER(ctypes.c_void_p),),
                            ctypes.byref(settings_out),
                        )
                    )
                    == S_OK
                    and settings_out.value
                ):
                    s_ptr = int(settings_out.value)
                    try:
                        configure_webview2_settings(s_ptr)
                    finally:
                        _com_release(s_ptr)

                msg_handler = self._pins.create_handler(
                    (IID_ICoreWebView2WebMessageReceivedEventHandler,),
                    _on_message_received,
                    (ctypes.c_void_p, ctypes.c_void_p),
                )
                try:
                    _com_call(
                        self._webview_ptr,
                        VTABLE_WV2_ADD_WEB_MESSAGE_RECEIVED,
                        HRESULT,
                        (ctypes.c_void_p, ctypes.POINTER(EventRegistrationToken)),
                        msg_handler,
                        ctypes.byref(self._msg_token),
                    )
                finally:
                    self._pins.release(msg_handler)

                pf_handler = self._pins.create_handler(
                    (IID_ICoreWebView2ProcessFailedEventHandler,),
                    _on_process_failed,
                    (ctypes.c_void_p, ctypes.c_void_p),
                )
                try:
                    _com_call(
                        self._webview_ptr,
                        VTABLE_WV2_ADD_PROCESS_FAILED,
                        HRESULT,
                        (ctypes.c_void_p, ctypes.POINTER(EventRegistrationToken)),
                        pf_handler,
                        ctypes.byref(self._proc_failed_token),
                    )
                finally:
                    self._pins.release(pf_handler)

                # Navigate to local HTML via virtual host mapping (or NavigateToString fallback)
                navigated = False
                if self.html_path.is_file():
                    wv3_ptr = _com_query_interface(self._webview_ptr, IID_ICoreWebView2_3)
                    if wv3_ptr:
                        try:
                            mhr = int(
                                _com_call(
                                    wv3_ptr,
                                    VTABLE_WV2_3_SET_VIRTUAL_HOST_NAME_TO_FOLDER_MAPPING,
                                    HRESULT,
                                    (ctypes.c_wchar_p, ctypes.c_wchar_p, INT),
                                    "simmy.local",
                                    str(self.html_path.resolve().parent),
                                    COREWEBVIEW2_HOST_RESOURCE_ACCESS_KIND_ALLOW,
                                )
                            )
                            if mhr == S_OK:
                                uri = f"https://simmy.local/{self.html_path.name}"
                                _com_call(self._webview_ptr, VTABLE_WV2_NAVIGATE, HRESULT, (ctypes.c_wchar_p,), uri)
                                navigated = True
                        finally:
                            _com_release(wv3_ptr)
                    if not navigated:
                        html_text = self.html_path.read_text(encoding="utf-8")
                        _com_call(
                            self._webview_ptr,
                            VTABLE_WV2_NAVIGATE_TO_STRING,
                            HRESULT,
                            (ctypes.c_wchar_p,),
                            html_text,
                        )

                with self._lock:
                    self._webview_ready = True
                    queued = list(self._pending_json)
                    self._pending_json.clear()
                for msg_text in queued:
                    self._sta_post_web_message(msg_text)

                if self._visible:
                    if self._last_show_activate:
                        user32.ShowWindow(self._hwnd, SW_SHOW)
                        handle_request_focus(self._hwnd, user32=user32, post_deferred_focus=True)
                    else:
                        user32.ShowWindow(self._hwnd, SW_SHOWNOACTIVATE)
                self._sta_ready.set()
                return S_OK

            def _on_env_created(err_code: int, env_ptr: int) -> int:
                if err_code != S_OK or not env_ptr:
                    self._sta_init_error = f"environment_failed:{err_code}"
                    self._sta_ready.set()
                    return S_OK
                _com_addref(env_ptr)
                self._env_ptr = int(env_ptr)
                env3_ptr = _com_query_interface(env_ptr, IID_ICoreWebView2Environment3)
                if not env3_ptr:
                    self._sta_init_error = "environment3_qi_failed"
                    self._sta_ready.set()
                    return S_OK
                comp_handler = self._pins.create_handler(
                    (IID_ICoreWebView2CreateCoreWebView2CompositionControllerCompletedHandler,),
                    _on_comp_created,
                    (HRESULT, ctypes.c_void_p),
                )
                try:
                    chr_ = int(
                        _com_call(
                            env3_ptr,
                            VTABLE_ENV3_CREATE_COMPOSITION_CONTROLLER,
                            HRESULT,
                            (HWND, ctypes.c_void_p),
                            self._hwnd,
                            comp_handler,
                        )
                    )
                    if chr_ != S_OK:
                        self._sta_init_error = f"create_composition_controller_hr:{chr_}"
                        self._sta_ready.set()
                finally:
                    self._pins.release(comp_handler)
                    _com_release(env3_ptr)
                return S_OK

            env_handler = self._pins.create_handler(
                (IID_ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler,),
                _on_env_created,
                (HRESULT, ctypes.c_void_p),
            )
            user_data = str(self.user_data_dir) if self.user_data_dir is not None else None
            if user_data:
                os.makedirs(user_data, exist_ok=True)
            try:
                hr = int(create_env_fn(None, user_data, None, env_handler))
            finally:
                self._pins.release(env_handler)

            if hr != S_OK:
                self._sta_init_error = f"create_environment_hr:{hr}"
                self._sta_ready.set()
                return

            msg = MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception as exc:
            self._sta_init_error = f"sta_exception:{exc}"
            self._sta_ready.set()
        finally:
            self._release_webview2_objects()
            with self._lock:
                rem_hwnd = self._hwnd
                self._hwnd = 0
            if rem_hwnd:
                with contextlib.suppress(Exception):
                    user32.DestroyWindow(rem_hwnd)
            cls_reg = getattr(self, "_registered_cls_name", None)
            hinst_reg = getattr(self, "_registered_hinst", None)
            if cls_reg:
                unreg_ok = False
                with contextlib.suppress(Exception):
                    unreg_ok = bool(user32.UnregisterClassW(cls_reg, hinst_reg))
                if not unreg_ok and getattr(self, "_wndproc_ref", None) is not None:
                    with _LIVE_WIN32_HOSTS_LOCK:
                        _ORPHAN_WNDPROC_PINS.append(self._wndproc_ref)
                self._registered_cls_name = None
            self._pins.clear()
            if ole_inited:
                with contextlib.suppress(Exception):
                    ole32.OleUninitialize()
            self._sta_ready.set()
            with _LIVE_WIN32_HOSTS_LOCK:
                _LIVE_WIN32_HOSTS.discard(self)
