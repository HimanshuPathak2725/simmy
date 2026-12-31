"""100% PSF-signed pure-Python native Windows engine for Simmy.

Runs with ZERO unsigned `.exe` binaries (100% Windows 11 Smart App Control
Enforce-mode compatible) using only Python stdlib `ctypes` + `mss` + `win_wic`.

Imports cleanly on non-Windows platforms so cross-platform unit tests never fail.

Subsystems:
1. Per-Monitor DPI awareness (`init_dpi`, `get_primary_display`)
2. Zero-yellow-border fast capture (`WinScreenCapture`)
3. Tagged `SendInput` driver + smooth drag/stroke + window/app/URL/media (`WinInputDriver`)
4. Foreground active window & UIA snapshot (`query_foreground_ax`)
5. Bidirectional 24 kHz mono PCM16 `winmm.dll` audio + adaptive echo barge-in
   (`audio_device_counts`, `pcm16_rms`, `MicRecorder`, `SpeakerPlayer`, `WinAudioEngine`)
6. Native glass window styling, single-instance guard, system tray & global hotkey host,
   and Escape double-tap kill hook
   (`SingleInstanceGuard`, `WinShellWindow`, `style_glass_window`, `resize_window`,
   `begin_window_drag`, `show_window`, `hide_window`, `is_window_visible`,
   `foreground_hwnd`, `restore_foreground`, `WinTrayHost`, `EscapeKillHook`)
7. Transparent click-through desktop overlay + floating 24x24 monochrome Simmy Bot
   cursor companion (`WinOverlayHost`)
"""

from __future__ import annotations

import array
import collections
import ctypes
import inspect
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import commands as _commands
from . import draw as _draw

IS_WIN = sys.platform == "win32"

if IS_WIN:
    import winreg
    from ctypes import wintypes

# ---------------------------------------------------------------------------
# Shared Constants
# ---------------------------------------------------------------------------

# Marks Simmy's own injected SendInput events in dwExtraInfo so hooks ignore them.
EVENT_TAG = 0x05C7D1FE

AUDIO_SAMPLE_RATE = 24_000
AUDIO_CHANNELS = 1
AUDIO_BITS_PER_SAMPLE = 16
MIC_CHUNK_BYTES = 1920  # 40 ms @ 24 kHz mono PCM16 = 960 samples
MIC_BUFFERS = 8

# Win32 constants (pure ints, safe cross-platform)
INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

MOUSEEVENTF_MOVE = 0x0001
MOUSEEVENTF_LEFTDOWN = 0x0002
MOUSEEVENTF_LEFTUP = 0x0004
MOUSEEVENTF_RIGHTDOWN = 0x0008
MOUSEEVENTF_RIGHTUP = 0x0010
MOUSEEVENTF_MIDDLEDOWN = 0x0020
MOUSEEVENTF_MIDDLEUP = 0x0040
MOUSEEVENTF_WHEEL = 0x0800
MOUSEEVENTF_HWHEEL = 0x1000
MOUSEEVENTF_VIRTUALDESK = 0x4000
MOUSEEVENTF_ABSOLUTE = 0x8000

KEYEVENTF_EXTENDEDKEY = 0x0001
KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

WHEEL_DELTA = 120
SCROLL_PX_PER_NOTCH = 120.0
MAX_WHEEL_DELTA = 30_000

SM_CXSCREEN = 0
SM_CYSCREEN = 1
SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

SW_HIDE = 0
SW_SHOWNORMAL = 1
SW_SHOWMINIMIZED = 2
SW_MAXIMIZE = 3
SW_SHOWNOACTIVATE = 4
SW_SHOW = 5
SW_MINIMIZE = 6
SW_RESTORE = 9

SWP_NOSIZE = 0x0001
SWP_NOMOVE = 0x0002
SWP_NOZORDER = 0x0004
SWP_NOACTIVATE = 0x0010
SWP_FRAMECHANGED = 0x0020
SWP_SHOWWINDOW = 0x0040

GWL_STYLE = -16
GWL_EXSTYLE = -20

WS_OVERLAPPED = 0x00000000
WS_POPUP = 0x80000000
WS_VISIBLE = 0x10000000
WS_CLIPSIBLINGS = 0x04000000
WS_CLIPCHILDREN = 0x02000000

WS_EX_DLGMODALFRAME = 0x00000001
WS_EX_TOPMOST = 0x00000008
WS_EX_TRANSPARENT = 0x00000020
WS_EX_TOOLWINDOW = 0x00000080
WS_EX_WINDOWEDGE = 0x00000100
WS_EX_CLIENTEDGE = 0x00000200
WS_EX_APPWINDOW = 0x00040000
WS_EX_LAYERED = 0x00080000
WS_EX_NOACTIVATE = 0x08000000

WDA_NONE = 0x00000000
WDA_EXCLUDEFROMCAPTURE = 0x00000011

DWMWA_NCRENDERING_POLICY = 2
DWMWA_CLOAKED = 14
DWMWA_USE_IMMERSIVE_DARK_MODE = 20
DWMWA_WINDOW_CORNER_PREFERENCE = 33
DWMWA_BORDER_COLOR = 34
DWMWA_SYSTEMBACKDROP_TYPE = 38

DWMNCRP_DISABLED = 1
DWMWCP_DONOTROUND = 1
DWMWCP_ROUND = 2
DWMSBT_NONE = 1
DWMSBT_TRANSIENTWINDOW = 3
DWMWA_COLOR_NONE = 0xFFFFFFFE

MONITOR_DEFAULTTONEAREST = 2
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
ERROR_ALREADY_EXISTS = 183

WM_NULL = 0x0000
WM_DESTROY = 0x0002
WM_CLOSE = 0x0010
WM_QUIT = 0x0012
WM_DISPLAYCHANGE = 0x007E
WM_NCLBUTTONDOWN = 0x00A1
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_SYSKEYDOWN = 0x0104
WM_SYSKEYUP = 0x0105
WM_COMMAND = 0x0111
WM_TIMER = 0x0113
WM_LBUTTONUP = 0x0202
WM_LBUTTONDBLCLK = 0x0203
WM_RBUTTONUP = 0x0205
WM_HOTKEY = 0x0312
WM_APP = 0x8000

HTCAPTION = 2

WH_KEYBOARD_LL = 13
VK_MENU = 0x12
VK_ESCAPE = 0x1B

MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
MOD_WIN = 0x0008
MOD_NOREPEAT = 0x4000

IMAGE_ICON = 1
LR_LOADFROMFILE = 0x00000010
LR_DEFAULTSIZE = 0x00000040

NIM_ADD = 0x00000000
NIM_MODIFY = 0x00000001
NIM_DELETE = 0x00000002
NIF_MESSAGE = 0x00000001
NIF_ICON = 0x00000002
NIF_TIP = 0x00000004

MF_STRING = 0x00000000
MF_SEPARATOR = 0x00000800
TPM_LEFTALIGN = 0x0000
TPM_RIGHTBUTTON = 0x0002
TPM_BOTTOMALIGN = 0x0020

BI_RGB = 0
DIB_RGB_COLORS = 0
AC_SRC_OVER = 0x00
AC_SRC_ALPHA = 0x01
ULW_ALPHA = 0x00000002

WAVE_FORMAT_PCM = 1
WAVE_MAPPER = 0xFFFFFFFF
CALLBACK_NULL = 0
WHDR_DONE = 0x00000001
MMSYSERR_NOERROR = 0

TRAY_CLASS_NAME = "SimmyTrayHostWindow"
OVERLAY_CLASS_NAME = "SimmyDesktopOverlayWindow"
WAKE_MESSAGE_NAME = "SimmyGlassWakeMessage_v1"

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
CLIP_FMT_EXCLUDE_MONITOR = "ExcludeClipboardContentFromMonitorProcessing"
CLIP_FMT_CAN_INCLUDE_HISTORY = "CanIncludeInClipboardHistory"

# ---------------------------------------------------------------------------
# Win32 64-bit-safe ctypes structures & lazy DLL bindings
# ---------------------------------------------------------------------------

if IS_WIN:
    ULONG_PTR = ctypes.c_size_t
    LONG_PTR = ctypes.c_ssize_t
    LRESULT = LONG_PTR

    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    HOOKPROC = ctypes.WINFUNCTYPE(LRESULT, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM)
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    class MOUSEINPUT(ctypes.Structure):
        _fields_ = [
            ("dx", wintypes.LONG),
            ("dy", wintypes.LONG),
            ("mouseData", wintypes.DWORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class KEYBDINPUT(ctypes.Structure):
        _fields_ = [
            ("wVk", wintypes.WORD),
            ("wScan", wintypes.WORD),
            ("dwFlags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class HARDWAREINPUT(ctypes.Structure):
        _fields_ = [
            ("uMsg", wintypes.DWORD),
            ("wParamL", wintypes.WORD),
            ("wParamH", wintypes.WORD),
        ]

    class _INPUTUNION(ctypes.Union):
        _fields_ = [
            ("mi", MOUSEINPUT),
            ("ki", KEYBDINPUT),
            ("hi", HARDWAREINPUT),
        ]

    class INPUT(ctypes.Structure):
        _anonymous_ = ("u",)
        _fields_ = [
            ("type", wintypes.DWORD),
            ("u", _INPUTUNION),
        ]

    class KBDLLHOOKSTRUCT(ctypes.Structure):
        _fields_ = [
            ("vkCode", wintypes.DWORD),
            ("scanCode", wintypes.DWORD),
            ("flags", wintypes.DWORD),
            ("time", wintypes.DWORD),
            ("dwExtraInfo", ULONG_PTR),
        ]

    class MONITORINFO(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
        ]

    class WAVEFORMATEX(ctypes.Structure):
        _pack_ = 1
        _fields_ = [
            ("wFormatTag", wintypes.WORD),
            ("nChannels", wintypes.WORD),
            ("nSamplesPerSec", wintypes.DWORD),
            ("nAvgBytesPerSec", wintypes.DWORD),
            ("nBlockAlign", wintypes.WORD),
            ("wBitsPerSample", wintypes.WORD),
            ("cbSize", wintypes.WORD),
        ]

    class WAVEHDR(ctypes.Structure):
        _fields_ = [
            ("lpData", ctypes.c_void_p),
            ("dwBufferLength", wintypes.DWORD),
            ("dwBytesRecorded", wintypes.DWORD),
            ("dwUser", ULONG_PTR),
            ("dwFlags", wintypes.DWORD),
            ("dwLoops", wintypes.DWORD),
            ("lpNext", ctypes.c_void_p),
            ("reserved", ULONG_PTR),
        ]

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", ctypes.c_ubyte * 8),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    class WNDCLASSW(ctypes.Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class BITMAPINFOHEADER(ctypes.Structure):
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

    class RGBQUAD(ctypes.Structure):
        _fields_ = [
            ("rgbBlue", wintypes.BYTE),
            ("rgbGreen", wintypes.BYTE),
            ("rgbRed", wintypes.BYTE),
            ("rgbReserved", wintypes.BYTE),
        ]

    class BITMAPINFO(ctypes.Structure):
        _fields_ = [
            ("bmiHeader", BITMAPINFOHEADER),
            ("bmiColors", RGBQUAD * 1),
        ]

    class BLENDFUNCTION(ctypes.Structure):
        _fields_ = [
            ("BlendOp", wintypes.BYTE),
            ("BlendFlags", wintypes.BYTE),
            ("SourceConstantAlpha", wintypes.BYTE),
            ("AlphaFormat", wintypes.BYTE),
        ]

    class ICONINFO(ctypes.Structure):
        _fields_ = [
            ("fIcon", wintypes.BOOL),
            ("xHotspot", wintypes.DWORD),
            ("yHotspot", wintypes.DWORD),
            ("hbmMask", wintypes.HBITMAP),
            ("hbmColor", wintypes.HBITMAP),
        ]


class _Win32API:
    """Lazily initialized, strictly typed 64-bit-safe Win32 DLL bindings."""

    def __init__(self) -> None:
        if not IS_WIN:
            raise RuntimeError("Win32 API is only available on Windows")

        self.user32 = ctypes.WinDLL("user32", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.gdi32 = ctypes.WinDLL("gdi32", use_last_error=True)
        self.shell32 = ctypes.WinDLL("shell32", use_last_error=True)
        self.winmm = ctypes.WinDLL("winmm", use_last_error=True)
        try:
            self.dwmapi: Any = ctypes.WinDLL("dwmapi", use_last_error=True)
        except OSError:
            self.dwmapi = None
        try:
            self.shcore: Any = ctypes.WinDLL("shcore", use_last_error=True)
        except OSError:
            self.shcore = None

        u = self.user32
        k = self.kernel32
        g = self.gdi32
        sh = self.shell32
        mm = self.winmm

        # DPI
        if hasattr(u, "SetProcessDpiAwarenessContext"):
            u.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
            u.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
        if hasattr(u, "SetProcessDPIAware"):
            u.SetProcessDPIAware.argtypes = []
            u.SetProcessDPIAware.restype = wintypes.BOOL
        if hasattr(u, "GetDpiForWindow"):
            u.GetDpiForWindow.argtypes = [wintypes.HWND]
            u.GetDpiForWindow.restype = wintypes.UINT
        if self.shcore is not None:
            self.shcore.SetProcessDpiAwareness.argtypes = [ctypes.c_int]
            self.shcore.SetProcessDpiAwareness.restype = ctypes.c_long
            self.shcore.GetProcessDpiAwareness.argtypes = [wintypes.HANDLE, ctypes.POINTER(ctypes.c_int)]
            self.shcore.GetProcessDpiAwareness.restype = ctypes.c_long

        # Metrics & monitors
        u.GetSystemMetrics.argtypes = [ctypes.c_int]
        u.GetSystemMetrics.restype = ctypes.c_int
        u.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.MonitorFromWindow.restype = wintypes.HMONITOR
        u.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        u.MonitorFromPoint.restype = wintypes.HMONITOR
        u.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFO)]
        u.GetMonitorInfoW.restype = wintypes.BOOL

        # Input
        u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
        u.SendInput.restype = wintypes.UINT
        u.MapVirtualKeyW.argtypes = [wintypes.UINT, wintypes.UINT]
        u.MapVirtualKeyW.restype = wintypes.UINT
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
        u.GetCursorPos.restype = wintypes.BOOL
        u.ReleaseCapture.argtypes = []
        u.ReleaseCapture.restype = wintypes.BOOL

        # Windows & Enumeration
        u.EnumWindows.argtypes = [WNDENUMPROC, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL
        u.EnumChildWindows.argtypes = [wintypes.HWND, WNDENUMPROC, wintypes.LPARAM]
        u.EnumChildWindows.restype = wintypes.BOOL
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.IsZoomed.argtypes = [wintypes.HWND]
        u.IsZoomed.restype = wintypes.BOOL
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = wintypes.HWND
        u.SetForegroundWindow.argtypes = [wintypes.HWND]
        u.SetForegroundWindow.restype = wintypes.BOOL
        u.BringWindowToTop.argtypes = [wintypes.HWND]
        u.BringWindowToTop.restype = wintypes.BOOL
        u.AttachThreadInput.argtypes = [wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        u.AttachThreadInput.restype = wintypes.BOOL
        u.IsWindow.argtypes = [wintypes.HWND]
        u.IsWindow.restype = wintypes.BOOL
        u.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        u.ShowWindow.restype = wintypes.BOOL
        u.SetWindowPos.argtypes = [
            wintypes.HWND,
            wintypes.HWND,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u.SetWindowPos.restype = wintypes.BOOL
        u.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
        u.FindWindowW.restype = wintypes.HWND
        u.SetWindowDisplayAffinity.argtypes = [wintypes.HWND, wintypes.DWORD]
        u.SetWindowDisplayAffinity.restype = wintypes.BOOL

        self.GetWindowLongPtrW = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
        self.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        self.GetWindowLongPtrW.restype = LONG_PTR
        self.SetWindowLongPtrW = getattr(u, "SetWindowLongPtrW", u.SetWindowLongW)
        self.SetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int, LONG_PTR]
        self.SetWindowLongPtrW.restype = LONG_PTR

        # Messages, windows, hooks, hotkeys, menus, timers, icons
        u.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
        u.RegisterClassW.restype = wintypes.ATOM
        u.CreateWindowExW.argtypes = [
            wintypes.DWORD,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.DWORD,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            wintypes.HMENU,
            wintypes.HINSTANCE,
            ctypes.c_void_p,
        ]
        u.CreateWindowExW.restype = wintypes.HWND
        u.DestroyWindow.argtypes = [wintypes.HWND]
        u.DestroyWindow.restype = wintypes.BOOL
        u.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.DefWindowProcW.restype = LRESULT
        u.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostMessageW.restype = wintypes.BOOL
        u.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
        u.PostThreadMessageW.restype = wintypes.BOOL
        u.PostQuitMessage.argtypes = [ctypes.c_int]
        u.PostQuitMessage.restype = None
        u.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
        u.RegisterWindowMessageW.restype = wintypes.UINT
        u.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        u.GetMessageW.restype = ctypes.c_int
        u.PeekMessageW.argtypes = [
            ctypes.POINTER(wintypes.MSG),
            wintypes.HWND,
            wintypes.UINT,
            wintypes.UINT,
            wintypes.UINT,
        ]
        u.PeekMessageW.restype = wintypes.BOOL
        u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.TranslateMessage.restype = wintypes.BOOL
        u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
        u.DispatchMessageW.restype = LRESULT

        u.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        u.RegisterHotKey.restype = wintypes.BOOL
        u.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        u.UnregisterHotKey.restype = wintypes.BOOL

        u.SetWindowsHookExW.argtypes = [ctypes.c_int, HOOKPROC, wintypes.HINSTANCE, wintypes.DWORD]
        u.SetWindowsHookExW.restype = wintypes.HANDLE
        u.UnhookWindowsHookEx.argtypes = [wintypes.HANDLE]
        u.UnhookWindowsHookEx.restype = wintypes.BOOL
        u.CallNextHookEx.argtypes = [wintypes.HANDLE, ctypes.c_int, wintypes.WPARAM, wintypes.LPARAM]
        u.CallNextHookEx.restype = LRESULT

        u.CreatePopupMenu.argtypes = []
        u.CreatePopupMenu.restype = wintypes.HMENU
        u.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ULONG_PTR, wintypes.LPCWSTR]
        u.AppendMenuW.restype = wintypes.BOOL
        u.TrackPopupMenu.argtypes = [
            wintypes.HMENU,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.HWND,
            ctypes.POINTER(wintypes.RECT),
        ]
        u.TrackPopupMenu.restype = wintypes.BOOL
        u.DestroyMenu.argtypes = [wintypes.HMENU]
        u.DestroyMenu.restype = wintypes.BOOL

        u.SetTimer.argtypes = [wintypes.HWND, ULONG_PTR, wintypes.UINT, ctypes.c_void_p]
        u.SetTimer.restype = ULONG_PTR
        u.KillTimer.argtypes = [wintypes.HWND, ULONG_PTR]
        u.KillTimer.restype = wintypes.BOOL

        u.LoadImageW.argtypes = [
            wintypes.HINSTANCE,
            wintypes.LPCWSTR,
            wintypes.UINT,
            ctypes.c_int,
            ctypes.c_int,
            wintypes.UINT,
        ]
        u.LoadImageW.restype = wintypes.HANDLE
        u.CreateIconIndirect.argtypes = [ctypes.POINTER(ICONINFO)]
        u.CreateIconIndirect.restype = wintypes.HICON
        u.DestroyIcon.argtypes = [wintypes.HICON]
        u.DestroyIcon.restype = wintypes.BOOL

        u.GetDC.argtypes = [wintypes.HWND]
        u.GetDC.restype = wintypes.HDC
        u.ReleaseDC.argtypes = [wintypes.HWND, wintypes.HDC]
        u.ReleaseDC.restype = ctypes.c_int
        u.UpdateLayeredWindow.argtypes = [
            wintypes.HWND,
            wintypes.HDC,
            ctypes.POINTER(wintypes.POINT),
            ctypes.POINTER(wintypes.SIZE),
            wintypes.HDC,
            ctypes.POINTER(wintypes.POINT),
            wintypes.COLORREF,
            ctypes.POINTER(BLENDFUNCTION),
            wintypes.DWORD,
        ]
        u.UpdateLayeredWindow.restype = wintypes.BOOL

        # Clipboard
        u.RegisterClipboardFormatW.argtypes = [wintypes.LPCWSTR]
        u.RegisterClipboardFormatW.restype = wintypes.UINT
        u.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
        u.IsClipboardFormatAvailable.restype = wintypes.BOOL
        u.GetClipboardSequenceNumber.argtypes = []
        u.GetClipboardSequenceNumber.restype = wintypes.DWORD
        u.OpenClipboard.argtypes = [wintypes.HWND]
        u.OpenClipboard.restype = wintypes.BOOL
        u.CloseClipboard.argtypes = []
        u.CloseClipboard.restype = wintypes.BOOL
        u.EmptyClipboard.argtypes = []
        u.EmptyClipboard.restype = wintypes.BOOL
        u.GetClipboardData.argtypes = [wintypes.UINT]
        u.GetClipboardData.restype = wintypes.HANDLE
        u.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
        u.SetClipboardData.restype = wintypes.HANDLE

        # GDI
        g.CreateCompatibleDC.argtypes = [wintypes.HDC]
        g.CreateCompatibleDC.restype = wintypes.HDC
        g.DeleteDC.argtypes = [wintypes.HDC]
        g.DeleteDC.restype = wintypes.BOOL
        g.CreateDIBSection.argtypes = [
            wintypes.HDC,
            ctypes.POINTER(BITMAPINFO),
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_void_p),
            wintypes.HANDLE,
            wintypes.DWORD,
        ]
        g.CreateDIBSection.restype = wintypes.HBITMAP
        g.SelectObject.argtypes = [wintypes.HDC, wintypes.HGDIOBJ]
        g.SelectObject.restype = wintypes.HGDIOBJ
        g.DeleteObject.argtypes = [wintypes.HGDIOBJ]
        g.DeleteObject.restype = wintypes.BOOL

        # Kernel32
        k.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        k.OpenProcess.restype = wintypes.HANDLE
        k.QueryFullProcessImageNameW.argtypes = [
            wintypes.HANDLE,
            wintypes.DWORD,
            wintypes.LPWSTR,
            ctypes.POINTER(wintypes.DWORD),
        ]
        k.QueryFullProcessImageNameW.restype = wintypes.BOOL
        k.CloseHandle.argtypes = [wintypes.HANDLE]
        k.CloseHandle.restype = wintypes.BOOL
        k.GetCurrentThreadId.argtypes = []
        k.GetCurrentThreadId.restype = wintypes.DWORD
        k.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
        k.GetModuleHandleW.restype = wintypes.HMODULE
        k.CreateMutexW.argtypes = [ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
        k.CreateMutexW.restype = wintypes.HANDLE
        k.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
        k.GlobalAlloc.restype = wintypes.HGLOBAL
        k.GlobalLock.argtypes = [wintypes.HGLOBAL]
        k.GlobalLock.restype = ctypes.c_void_p
        k.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
        k.GlobalUnlock.restype = wintypes.BOOL
        k.GlobalSize.argtypes = [wintypes.HGLOBAL]
        k.GlobalSize.restype = ctypes.c_size_t
        k.GlobalFree.argtypes = [wintypes.HGLOBAL]
        k.GlobalFree.restype = wintypes.HGLOBAL

        # Shell32
        sh.ShellExecuteW.argtypes = [
            wintypes.HWND,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            wintypes.LPCWSTR,
            ctypes.c_int,
        ]
        sh.ShellExecuteW.restype = LONG_PTR
        sh.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
        sh.Shell_NotifyIconW.restype = wintypes.BOOL

        # DWM
        if self.dwmapi is not None:
            self.dwmapi.DwmSetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            self.dwmapi.DwmSetWindowAttribute.restype = ctypes.c_long
            self.dwmapi.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            self.dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long

        # WinMM audio
        mm.waveInGetNumDevs.argtypes = []
        mm.waveInGetNumDevs.restype = wintypes.UINT
        mm.waveOutGetNumDevs.argtypes = []
        mm.waveOutGetNumDevs.restype = wintypes.UINT
        mm.waveInOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(WAVEFORMATEX),
            ULONG_PTR,
            ULONG_PTR,
            wintypes.DWORD,
        ]
        mm.waveInOpen.restype = wintypes.UINT
        mm.waveInPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        mm.waveInPrepareHeader.restype = wintypes.UINT
        mm.waveInUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        mm.waveInUnprepareHeader.restype = wintypes.UINT
        mm.waveInAddBuffer.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        mm.waveInAddBuffer.restype = wintypes.UINT
        mm.waveInStart.argtypes = [wintypes.HANDLE]
        mm.waveInStart.restype = wintypes.UINT
        mm.waveInStop.argtypes = [wintypes.HANDLE]
        mm.waveInStop.restype = wintypes.UINT
        mm.waveInReset.argtypes = [wintypes.HANDLE]
        mm.waveInReset.restype = wintypes.UINT
        mm.waveInClose.argtypes = [wintypes.HANDLE]
        mm.waveInClose.restype = wintypes.UINT

        mm.waveOutOpen.argtypes = [
            ctypes.POINTER(wintypes.HANDLE),
            wintypes.UINT,
            ctypes.POINTER(WAVEFORMATEX),
            ULONG_PTR,
            ULONG_PTR,
            wintypes.DWORD,
        ]
        mm.waveOutOpen.restype = wintypes.UINT
        mm.waveOutPrepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        mm.waveOutPrepareHeader.restype = wintypes.UINT
        mm.waveOutUnprepareHeader.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        mm.waveOutUnprepareHeader.restype = wintypes.UINT
        mm.waveOutWrite.argtypes = [wintypes.HANDLE, ctypes.POINTER(WAVEHDR), wintypes.UINT]
        mm.waveOutWrite.restype = wintypes.UINT
        mm.waveOutReset.argtypes = [wintypes.HANDLE]
        mm.waveOutReset.restype = wintypes.UINT
        mm.waveOutClose.argtypes = [wintypes.HANDLE]
        mm.waveOutClose.restype = wintypes.UINT


_WIN_API: _Win32API | None = None
_WIN_API_LOCK = threading.Lock()


def _api() -> _Win32API:
    global _WIN_API
    if _WIN_API is None:
        with _WIN_API_LOCK:
            if _WIN_API is None:
                _WIN_API = _Win32API()
    return _WIN_API


# ===========================================================================
# 1. Per-Monitor DPI Awareness & Display Geometry
# ===========================================================================

_DPI_INITIALIZED = False
_DPI_LOCK = threading.Lock()


def init_dpi() -> bool:
    """Enable Per-Monitor DPI Awareness v2 (fallback v1) once per process."""
    global _DPI_INITIALIZED
    if not IS_WIN:
        return False
    if _DPI_INITIALIZED:
        return True
    with _DPI_LOCK:
        if _DPI_INITIALIZED:
            return True
        api = _api()
        set_ctx = getattr(api.user32, "SetProcessDpiAwarenessContext", None)
        if set_ctx is not None:
            # DPI_AWARENESS_CONTEXT_PER_MONITOR_AWARE_V2 = (DPI_AWARENESS_CONTEXT)-4
            if set_ctx(ctypes.c_void_p(-4)):
                _DPI_INITIALIZED = True
                return True
        if api.shcore is not None:
            # PROCESS_PER_MONITOR_DPI_AWARE = 2
            hr = api.shcore.SetProcessDpiAwareness(2)
            # S_OK (0) or E_ACCESSDENIED (0x80070005 / -2147024891) if already set
            if hr == 0 or (hr & 0xFFFFFFFF) == 0x80070005:
                _DPI_INITIALIZED = True
                return True
        set_legacy = getattr(api.user32, "SetProcessDPIAware", None)
        if set_legacy is not None:
            set_legacy()
        _DPI_INITIALIZED = True
        return True


def get_virtual_screen() -> tuple[int, int, int, int]:
    """Return `(left, top, width, height)` of the Windows virtual desktop in physical pixels."""
    if not IS_WIN:
        return (0, 0, 1920, 1080)
    init_dpi()
    u = _api().user32
    vx = int(u.GetSystemMetrics(SM_XVIRTUALSCREEN))
    vy = int(u.GetSystemMetrics(SM_YVIRTUALSCREEN))
    vw = max(1, int(u.GetSystemMetrics(SM_CXVIRTUALSCREEN)))
    vh = max(1, int(u.GetSystemMetrics(SM_CYVIRTUALSCREEN)))
    return (vx, vy, vw, vh)


def get_primary_display() -> dict[str, Any]:
    """Return primary display geometry in physical pixels plus real DPI scale."""
    init_dpi()
    left, top, w, h = 0, 0, 1920, 1080
    scale = 1.0
    used_mss = False
    try:
        import mss  # type: ignore[import-untyped]

        with mss.MSS() as sct:
            mon = sct.monitors[1] if len(sct.monitors) > 1 else sct.monitors[0]
            left = int(mon.get("left", 0))
            top = int(mon.get("top", 0))
            w = max(1, int(mon.get("width", 1920)))
            h = max(1, int(mon.get("height", 1080)))
            used_mss = True
    except Exception:
        used_mss = False

    if IS_WIN:
        api = _api()
        u = api.user32
        if not used_mss:
            w = max(1, int(u.GetSystemMetrics(SM_CXSCREEN)))
            h = max(1, int(u.GetSystemMetrics(SM_CYSCREEN)))
            left, top = 0, 0
        try:
            if api.shcore is not None and hasattr(api.shcore, "GetDpiForMonitor"):
                hmon = u.MonitorFromPoint(wintypes.POINT(left + 1, top + 1), 1)  # MONITOR_DEFAULTTOPRIMARY = 1
                if hmon:
                    dx_dpi = wintypes.UINT(96)
                    dy_dpi = wintypes.UINT(96)
                    if api.shcore.GetDpiForMonitor(hmon, 0, ctypes.byref(dx_dpi), ctypes.byref(dy_dpi)) == 0:
                        if dx_dpi.value >= 96:
                            scale = round(float(dx_dpi.value) / 96.0, 4)
            elif hasattr(u, "GetDpiForSystem"):
                sys_dpi = int(u.GetDpiForSystem() or 96)
                if sys_dpi >= 96:
                    scale = round(float(sys_dpi) / 96.0, 4)
        except Exception:
            pass

    return {
        "id": 1,
        "x": left,
        "y": top,
        "width": w,
        "height": h,
        "width_pt": w,
        "height_pt": h,
        "scale": scale,
        "origin": [left, top],
    }


# ===========================================================================
# 2. WinScreenCapture (Multi-monitor dual-GPU capture + DisplayFrameFence)
# ===========================================================================


class WinScreenCapture:
    """Multi-monitor dual-GPU screen capture with failover, optional cursor baking,
    and ``DisplayFrameFence`` freshness tracking (zero yellow WGC border).

    Preserves the backwards-compatible ``grab(max_width=1280, quality=82)``
    return tuple ``(jpeg_bytes, width, height, (left, top, phys_w, phys_h))``.
    """

    def __init__(self, monitor_index: int = 0, bake_cursor: bool = False) -> None:
        from .win_capture import DisplayFrameFence, MultiMonitorCapturer

        self._tls = threading.local()
        self.monitor_index = int(monitor_index)
        self.bake_cursor = bool(bake_cursor)
        self.capturer = MultiMonitorCapturer(tls=self._tls)
        self.fence = DisplayFrameFence()
        self.last_backend: str = ""

    def _get_sct(self) -> Any:
        return self.capturer._get_sct()

    def grab(
        self,
        max_width: int = 1280,
        quality: int = 82,
        *,
        monitor_index: int | None = None,
        bake_cursor: bool | None = None,
    ) -> tuple[bytes, int, int, tuple[int, int, int, int]]:
        """Capture monitor display, optionally bake cursor, scale to ``max_width``, encode JPEG.

        Returns ``(jpeg_bytes, width, height, (left, top, phys_w, phys_h))``.
        """
        from .win_capture import composite_cursor, get_cursor_tip_position

        init_dpi()
        mon_idx = self.monitor_index if monitor_index is None else int(monitor_index)
        do_cursor = self.bake_cursor if bake_cursor is None else bool(bake_cursor)

        res = self.capturer.capture_monitor(mon_idx)
        img = res.image
        left, top, phys_w, phys_h = res.rect
        out_w, out_h = int(img.width), int(img.height)

        if max_width > 0 and out_w > max_width:
            scale = max_width / float(out_w)
            out_w = int(max_width)
            out_h = max(1, round(out_h * scale))
            img = img.resize((out_w, out_h))

        if do_cursor:
            cur = get_cursor_tip_position()
            if cur is not None and cur[2]:
                img = composite_cursor(
                    img,
                    cur[0],
                    cur[1],
                    origin_x=left,
                    origin_y=top,
                    scale_x=out_w / float(max(1, phys_w)),
                    scale_y=out_h / float(max(1, phys_h)),
                )

        q = max(1, min(95, int(quality)))
        jpeg = img.to_jpeg(quality=q)
        self.last_backend = res.backend

        fg = 0
        if IS_WIN:
            try:
                fg = foreground_hwnd()
            except Exception:
                fg = 0
        self.fence.record((left, top, phys_w, phys_h), hwnd=fg, title="", jpeg_bytes=jpeg, backend=res.backend)
        return jpeg, out_w, out_h, (left, top, phys_w, phys_h)

    def is_frame_stale(
        self,
        *,
        max_age_s: float = 2.0,
        current_hwnd: int | None = None,
        current_rect: tuple[int, int, int, int] | None = None,
        now: float | None = None,
    ) -> tuple[bool, str]:
        """Return ``(True, reason)`` if the last captured frame is missing, expired, or shifted."""
        return self.fence.is_stale(
            max_age_s=max_age_s,
            current_hwnd=current_hwnd,
            current_rect=current_rect,
            now=now,
        )

    def close(self) -> None:
        self.capturer.close()


def check_target_uipi(hwnd: int) -> Any:
    """Pre-check Windows UIPI integrity/uiAccess access for target ``hwnd``."""
    from .win_capture import check_uipi_access

    return check_uipi_access(hwnd)


# ===========================================================================
# 3. Pure-Python Coordinate, Key, App, URL & Window-Arrange Helpers
# ===========================================================================

VK_NAMES: dict[str, int] = {
    **{ch: ord(ch.upper()) for ch in "abcdefghijklmnopqrstuvwxyz"},
    **{ch: ord(ch) for ch in "0123456789"},
    "=": 0xBB,
    "+": 0xBB,
    "-": 0xBD,
    "[": 0xDB,
    "]": 0xDD,
    "'": 0xDE,
    ";": 0xBA,
    "\\": 0xDC,
    ",": 0xBC,
    "/": 0xBF,
    ".": 0xBE,
    "`": 0xC0,
    "return": 0x0D,
    "enter": 0x0D,
    "tab": 0x09,
    "space": 0x20,
    "delete": 0x08,  # Backspace in simmy's canonical key table
    "backspace": 0x08,
    "forwarddelete": 0x2E,  # Windows VK_DELETE
    "del": 0x2E,
    "escape": 0x1B,
    "esc": 0x1B,
    "home": 0x24,
    "end": 0x23,
    "pageup": 0x21,
    "pagedown": 0x22,
    "left": 0x25,
    "up": 0x26,
    "right": 0x27,
    "down": 0x28,
    "insert": 0x2D,
    "help": 0x2F,
    "capslock": 0x14,
    "f1": 0x70,
    "f2": 0x71,
    "f3": 0x72,
    "f4": 0x73,
    "f5": 0x74,
    "f6": 0x75,
    "f7": 0x76,
    "f8": 0x77,
    "f9": 0x78,
    "f10": 0x79,
    "f11": 0x7A,
    "f12": 0x7B,
    "volumeup": 0xAF,
    "volumedown": 0xAE,
    "mute": 0xAD,
    "mediastop": 0xB2,
    # Modifiers (simmy canonical names + common aliases)
    "cmd": 0x5B,
    "win": 0x5B,
    "super": 0x5B,
    "shift": 0xA0,
    "option": 0xA4,
    "alt": 0xA4,
    "control": 0xA2,
    "ctrl": 0xA2,
    "rightcmd": 0x5C,
    "rightwin": 0x5C,
    "rightshift": 0xA1,
    "rightoption": 0xA5,
    "rightalt": 0xA5,
    "rightcontrol": 0xA3,
    "rightctrl": 0xA3,
}

EXTENDED_VKS: frozenset[int] = frozenset(
    {
        0x2D,
        0x2E,
        0x24,
        0x23,
        0x21,
        0x22,
        0x25,
        0x26,
        0x27,
        0x28,
        0x90,
        0x2C,
        0x91,
        0x5B,
        0x5C,
        0xA3,
        0xA5,
        0xAD,
        0xAE,
        0xAF,
        0xB0,
        0xB1,
        0xB2,
        0xB3,
    }
)

MODIFIER_CANONICAL: frozenset[str] = frozenset(
    {
        "cmd",
        "win",
        "super",
        "shift",
        "option",
        "alt",
        "control",
        "ctrl",
        "rightcmd",
        "rightwin",
        "rightshift",
        "rightoption",
        "rightalt",
        "rightcontrol",
        "rightctrl",
    }
)

MEDIA_VKS: dict[str, int] = {
    "play_pause": 0xB3,
    "toggle": 0xB3,
    "play": 0xB3,
    "pause": 0xB3,
    "next": 0xB0,
    "prev": 0xB1,
    "vol_up": 0xAF,
    "vol_down": 0xAE,
    "mute": 0xAD,
}

BUTTON_DOWN_FLAGS: dict[str, int] = {
    "left": MOUSEEVENTF_LEFTDOWN,
    "right": MOUSEEVENTF_RIGHTDOWN,
    "middle": MOUSEEVENTF_MIDDLEDOWN,
}

BUTTON_UP_FLAGS: dict[str, int] = {
    "left": MOUSEEVENTF_LEFTUP,
    "right": MOUSEEVENTF_RIGHTUP,
    "middle": MOUSEEVENTF_MIDDLEUP,
}

ARRANGE_LAYOUTS: frozenset[str] = frozenset(
    {
        "left",
        "right",
        "top",
        "bottom",
        "top-left",
        "top-right",
        "bottom-left",
        "bottom-right",
        "maximize",
        "minimize",
        "restore",
        "center",
    }
)

IGNORED_SHELL_CLASSES: frozenset[str] = frozenset(
    {
        "progman",
        "workerw",
        "shell_traywnd",
        "shell_secondarytraywnd",
        "notifyiconoverflowwindow",
        "toplevelwindowforoverflowxamlisland",
        "simmydesktopoverlaywindow",
        "simmytrayhostwindow",
    }
)

IGNORED_WINDOW_PROCS: frozenset[str] = frozenset(
    {
        "simmy",
        "simmy-app",
        "simmy-desktop",
        "textinputhost",
        "shellexperiencehost",
        "startmenuexperiencehost",
        "searchhost",
        "searchapp",
        "lockapp",
    }
)

BROWSER_STEMS: frozenset[str] = frozenset({"chrome", "msedge", "firefox", "brave", "opera", "vivaldi", "arc"})

EXPLORER_FOLDER_CLASSES: frozenset[str] = frozenset({"cabinetwclass", "explorewclass"})

TERMINAL_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "windowsterminal.exe",
        "wt.exe",
        "openconsole.exe",
        "powershell.exe",
        "pwsh.exe",
        "cmd.exe",
        "conhost.exe",
        "mintty.exe",
        "alacritty.exe",
        "wezterm-gui.exe",
        "wezterm.exe",
        "kitty.exe",
        "hyper.exe",
        "tabby.exe",
        "conemu.exe",
        "conemu64.exe",
        "cmder.exe",
        "putty.exe",
        "git-bash.exe",
        "bash.exe",
        "ubuntu.exe",
        "wsl.exe",
    }
)


def frame_to_screen(
    x: float,
    y: float,
    frame_w: int,
    frame_h: int,
    display_rect: tuple[int, int, int, int],
) -> tuple[float, float]:
    """Map a frame pixel `(x, y)` to physical virtual-screen coordinates."""
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    left, top, phys_w, phys_h = display_rect
    cx = min(max(float(x), 0.0), float(fw - 1))
    cy = min(max(float(y), 0.0), float(fh - 1))
    sx = left + (cx + 0.5) * phys_w / fw
    sy = top + (cy + 0.5) * phys_h / fh
    return sx, sy


def normalize_absolute(
    x: float,
    y: float,
    vleft: int,
    vtop: int,
    vwidth: int,
    vheight: int,
) -> tuple[int, int]:
    """Convert virtual-screen physical pixel `(x, y)` to Win32 SendInput `0..65535`."""

    def _axis(val: float, origin: int, span: int) -> int:
        if span <= 1:
            return 0
        scaled = round((val - origin) * 65535.0 / (span - 1))
        return max(0, min(65535, int(scaled)))

    return _axis(x, vleft, vwidth), _axis(y, vtop, vheight)


def scroll_pixels_to_wheel_delta(px: int | float, *, vertical: bool = True) -> int:
    """Convert Simmy screenshot-pixel scroll delta to signed Win32 wheel data.

    Simmy convention:
      - vertical (`dy`): positive = scroll DOWN, negative = scroll UP
      - horizontal (`dx`): positive = scroll RIGHT, negative = scroll LEFT
    Win32 SendInput convention:
      - `MOUSEEVENTF_WHEEL`: negative = DOWN, positive = UP
      - `MOUSEEVENTF_HWHEEL`: positive = RIGHT, negative = LEFT

    One standard Windows wheel detent (`WHEEL_DELTA = 120`) scrolls ~120 px (3 lines).
    Values are quantized to detents (minimum 1 detent for non-zero deltas so Win32 apps
    such as File Explorer always scroll) and clamped strictly inside signed 16-bit range.
    """
    val = float(px)
    if val == 0.0 or not math.isfinite(val):
        return 0
    notches = max(1, round(abs(val) / SCROLL_PX_PER_NOTCH))
    mag = min(MAX_WHEEL_DELTA, notches * WHEEL_DELTA)
    if vertical:
        return -mag if val > 0 else mag
    return mag if val > 0 else -mag


def validate_http_url(raw: str) -> str:
    """Strictly validate an `http://` or `https://` URL with host and no whitespace/control chars."""
    url = (raw or "").strip()
    if not url or len(url) > 2_000 or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise ValueError("bad_command: invalid URL")
    parts = urlsplit(url)
    if parts.scheme.lower() not in {"http", "https"} or not parts.netloc:
        raise ValueError("bad_command: url must use http:// or https:// with a host")
    return url


def validate_app_name(raw: str) -> str:
    """Validate an app name (no paths, quotes, control chars, or non-.exe extensions)."""
    name = (raw or "").strip()
    if not name or len(name) > 128 or any(ord(c) < 32 or c in "/\\:\"'" for c in name):
        raise ValueError("bad_command: open expects an application name without path or arguments")
    ext = Path(name).suffix
    if ext and ext.lower() != ".exe":
        raise ValueError("bad_command: Windows app names must be executable names")
    return name


def arrange_rect(work_area: tuple[int, int, int, int], layout: str) -> tuple[int, int, int, int] | None:
    """Compute `(x, y, width, height)` inside monitor `work_area = (left, top, right, bottom)`."""
    left, top, right, bottom = work_area
    total_w = right - left
    total_h = bottom - top
    if total_w <= 0 or total_h <= 0:
        return None
    half_w = total_w // 2
    half_h = total_h // 2
    rem_w = total_w - half_w
    rem_h = total_h - half_h
    lay = layout.strip().lower()
    if lay == "left":
        return (left, top, half_w, total_h)
    if lay == "right":
        return (left + half_w, top, rem_w, total_h)
    if lay == "top":
        return (left, top, total_w, half_h)
    if lay == "bottom":
        return (left, top + half_h, total_w, rem_h)
    if lay == "top-left":
        return (left, top, half_w, half_h)
    if lay == "top-right":
        return (left + half_w, top, rem_w, half_h)
    if lay == "bottom-left":
        return (left, top + half_h, half_w, rem_h)
    if lay == "bottom-right":
        return (left + half_w, top + half_h, rem_w, rem_h)
    if lay == "center":
        cw = max(1, min(total_w, round(total_w * 0.78)))
        ch = max(1, min(total_h, round(total_h * 0.82)))
        cx = left + (total_w - cw) // 2
        cy = top + (total_h - ch) // 2
        return (cx, cy, cw, ch)
    return None


@dataclass(frozen=True)
class AppSpec:
    exes: tuple[str, ...]
    shortcuts: tuple[str, ...]
    process_stems: tuple[str, ...]
    title_hints: tuple[str, ...]
    uri: str | None = None
    known_subpaths: tuple[str, ...] = ()
    prefer_focus_existing: bool = False

    @property
    def is_explorer(self) -> bool:
        return any(s.lower() == "explorer" for s in self.process_stems)


_APP_SPECS: dict[str, AppSpec] = {}


def _register_app(aliases: tuple[str, ...], spec: AppSpec) -> None:
    for alias in aliases:
        _APP_SPECS[alias] = spec


_register_app(
    ("chrome", "google chrome"),
    AppSpec(
        exes=("chrome.exe",),
        shortcuts=("google chrome", "chrome"),
        process_stems=("chrome",),
        title_hints=("google chrome",),
        known_subpaths=("Google\\Chrome\\Application\\chrome.exe",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("edge", "microsoft edge", "msedge"),
    AppSpec(
        exes=("msedge.exe",),
        shortcuts=("microsoft edge", "edge"),
        process_stems=("msedge",),
        title_hints=("microsoft edge",),
        known_subpaths=("Microsoft\\Edge\\Application\\msedge.exe",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("vs code", "vscode", "visual studio code", "code"),
    AppSpec(
        exes=("Code.exe",),
        shortcuts=("visual studio code", "vs code"),
        process_stems=("code",),
        title_hints=("visual studio code",),
        known_subpaths=("Programs\\Microsoft VS Code\\Code.exe", "Microsoft VS Code\\Code.exe"),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("calculator", "calc"),
    AppSpec(
        exes=("calc.exe",),
        shortcuts=("calculator",),
        process_stems=("calculatorapp", "calculator", "calc"),
        title_hints=("calculator",),
        prefer_focus_existing=False,
    ),
)
_register_app(
    ("paint", "ms paint", "mspaint"),
    AppSpec(
        exes=("mspaint.exe",),
        shortcuts=("paint",),
        process_stems=("mspaint",),
        title_hints=("paint",),
        known_subpaths=("Microsoft\\WindowsApps\\mspaint.exe",),
        prefer_focus_existing=False,
    ),
)
_register_app(
    ("notepad",),
    AppSpec(
        exes=("notepad.exe",),
        shortcuts=("notepad",),
        process_stems=("notepad",),
        title_hints=("notepad",),
        known_subpaths=("Microsoft\\WindowsApps\\notepad.exe",),
        prefer_focus_existing=False,
    ),
)
_register_app(
    ("file explorer", "explorer", "windows explorer", "file manager", "files", "this pc", "my computer"),
    AppSpec(
        exes=("explorer.exe",),
        shortcuts=("file explorer",),
        process_stems=("explorer",),
        title_hints=("file explorer",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("terminal", "windows terminal", "wt"),
    AppSpec(
        exes=("wt.exe",),
        shortcuts=("windows terminal", "terminal"),
        process_stems=("windowsterminal", "wt"),
        title_hints=("windows terminal",),
        known_subpaths=("Microsoft\\WindowsApps\\wt.exe",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("command prompt", "cmd"),
    AppSpec(
        exes=("cmd.exe",),
        shortcuts=("command prompt",),
        process_stems=("cmd",),
        title_hints=("command prompt",),
        prefer_focus_existing=False,
    ),
)
_register_app(
    ("powershell", "windows powershell", "pwsh"),
    AppSpec(
        exes=("powershell.exe", "pwsh.exe"),
        shortcuts=("windows powershell", "powershell"),
        process_stems=("powershell", "pwsh"),
        title_hints=("windows powershell", "powershell"),
        known_subpaths=("PowerShell\\7\\pwsh.exe",),
        prefer_focus_existing=False,
    ),
)
_register_app(
    ("task manager", "taskmgr"),
    AppSpec(
        exes=("taskmgr.exe",),
        shortcuts=("task manager",),
        process_stems=("taskmgr",),
        title_hints=("task manager",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("snipping tool", "snippingtool"),
    AppSpec(
        exes=("SnippingTool.exe",),
        shortcuts=("snipping tool",),
        process_stems=("snippingtool", "screensketch"),
        title_hints=("snipping tool",),
        known_subpaths=("Microsoft\\WindowsApps\\SnippingTool.exe",),
        prefer_focus_existing=False,
    ),
)
_register_app(
    ("settings", "windows settings"),
    AppSpec(
        exes=(),
        shortcuts=("settings",),
        process_stems=("systemsettings",),
        title_hints=("settings",),
        uri="ms-settings:",
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("word", "microsoft word", "winword"),
    AppSpec(
        exes=("WINWORD.EXE",),
        shortcuts=("word", "microsoft word"),
        process_stems=("winword",),
        title_hints=("word",),
        known_subpaths=(
            "Microsoft Office\\root\\Office16\\WINWORD.EXE",
            "Microsoft Office\\Office16\\WINWORD.EXE",
        ),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("excel", "microsoft excel"),
    AppSpec(
        exes=("EXCEL.EXE",),
        shortcuts=("excel", "microsoft excel"),
        process_stems=("excel",),
        title_hints=("excel",),
        known_subpaths=(
            "Microsoft Office\\root\\Office16\\EXCEL.EXE",
            "Microsoft Office\\Office16\\EXCEL.EXE",
        ),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("firefox", "mozilla firefox"),
    AppSpec(
        exes=("firefox.exe",),
        shortcuts=("firefox", "mozilla firefox"),
        process_stems=("firefox",),
        title_hints=("mozilla firefox", "firefox"),
        known_subpaths=("Mozilla Firefox\\firefox.exe",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("brave", "brave browser"),
    AppSpec(
        exes=("brave.exe",),
        shortcuts=("brave", "brave browser"),
        process_stems=("brave",),
        title_hints=("brave",),
        known_subpaths=("BraveSoftware\\Brave-Browser\\Application\\brave.exe",),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("spotify",),
    AppSpec(
        exes=("Spotify.exe",),
        shortcuts=("spotify",),
        process_stems=("spotify",),
        title_hints=("spotify",),
        known_subpaths=("Spotify\\Spotify.exe", "Microsoft\\WindowsApps\\Spotify.exe"),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("whatsapp", "whats app", "what's app"),
    AppSpec(
        exes=("WhatsApp.exe",),
        shortcuts=("whatsapp",),
        process_stems=("whatsapp", "whatsapp.root"),
        title_hints=("whatsapp",),
        known_subpaths=("WhatsApp\\WhatsApp.exe", "Microsoft\\WindowsApps\\WhatsApp.exe"),
        prefer_focus_existing=True,
    ),
)
_register_app(
    ("discord",),
    AppSpec(
        exes=("Discord.exe",),
        shortcuts=("discord",),
        process_stems=("discord",),
        title_hints=("discord",),
        known_subpaths=("Discord\\Discord.exe",),
        prefer_focus_existing=True,
    ),
)


def resolve_app(name: str) -> AppSpec:
    """Resolve an app name or alias to an `AppSpec`."""
    collapsed = " ".join(name.strip().split()).lower()
    key = collapsed[:-4] if collapsed.endswith(".exe") else collapsed
    spec = _APP_SPECS.get(key)
    if spec is not None:
        return spec
    trimmed = name.strip()
    exe = trimmed if trimmed.lower().endswith(".exe") else f"{trimmed}.exe"
    return AppSpec(
        exes=(exe,),
        shortcuts=(key,),
        process_stems=(key,),
        title_hints=(key,),
        prefer_focus_existing=False,
    )


_SHORTCUT_SPLIT_RE = re.compile(r"[\s\-_()\[\]]+")


def score_shortcut_match(stem: str, query: str) -> tuple[int, int] | None:
    """Score a Start Menu `.lnk` stem against `query`. Lower `(tier, len)` is better."""
    s = stem.strip().lower()
    q = query.strip().lower()
    if not s or not q:
        return None
    if (s.startswith("uninstall ") or " uninstall" in s) and "uninstall" not in q:
        return None
    if s == q:
        return (0, len(s))
    s_words = [w for w in _SHORTCUT_SPLIT_RE.split(s) if w]
    q_words = [w for w in _SHORTCUT_SPLIT_RE.split(q) if w]
    if q_words and len(s_words) >= len(q_words):
        n = len(q_words)
        if s_words[:n] == q_words or s_words[-n:] == q_words:
            return (1, len(s))
        if any(s_words[i : i + n] == q_words for i in range(len(s_words) - n + 1)):
            return (2, len(s))
        if all(qw in s_words for qw in q_words):
            return (3, len(s))
    if len(q) >= 5 and q in s:
        return (4, len(s))
    return None


def select_best_shortcut(candidates: list[tuple[str, Path]], queries: tuple[str, ...] | list[str]) -> Path | None:
    best_key: tuple[int, int, int] | None = None
    best_path: Path | None = None
    for stem, path in candidates:
        for q_idx, q in enumerate(queries):
            scored = score_shortcut_match(stem, q)
            if scored is not None:
                key = (scored[0], q_idx, scored[1])
                if best_key is None or key < best_key:
                    best_key = key
                    best_path = path
    return best_path


# ---------------------------------------------------------------------------
# Win32 Window Enumeration & App Discovery Helpers
# ---------------------------------------------------------------------------


@dataclass
class _WindowCandidate:
    hwnd: int
    pid: int
    on_screen: bool
    iconic: bool
    exe_stem: str
    cls: str
    title: str


def _pid_image_path(pid: int) -> str:
    if not IS_WIN or pid <= 0:
        return ""
    k = _api().kernel32
    handle = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        k.CloseHandle(handle)


def _exe_stem_from_path(image_path: str) -> str:
    if not image_path:
        return ""
    base = image_path.replace("/", "\\").rsplit("\\", 1)[-1].lower()
    return base[:-4] if base.endswith(".exe") else base


def _is_window_cloaked(hwnd: int) -> bool:
    if not IS_WIN or not hwnd:
        return False
    dwm = _api().dwmapi
    if dwm is None:
        return False
    cloaked = wintypes.DWORD(0)
    hr = dwm.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    return hr == 0 and cloaked.value != 0


def _window_text(hwnd: int) -> str:
    if not IS_WIN or not hwnd:
        return ""
    u = _api().user32
    length = u.GetWindowTextLengthW(hwnd)
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    u.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _window_class(hwnd: int) -> str:
    if not IS_WIN or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = _api().user32.GetClassNameW(hwnd, buf, len(buf))
    return buf.value[: max(0, n)]


def _effective_owner_pid(hwnd: int, own_cls: str, pid: int, stem: str) -> int:
    """Resolve UWP Store app owner PID inside `ApplicationFrameWindow`."""
    if not IS_WIN or own_cls != "ApplicationFrameWindow" or stem != "applicationframehost":
        return pid
    u = _api().user32
    found_pid = pid

    def _child_cb(child_hwnd: int, _lp: int) -> bool:
        nonlocal found_pid
        if _window_class(child_hwnd) == "Windows.UI.Core.CoreWindow":
            cpid = wintypes.DWORD(0)
            u.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
            if cpid.value and cpid.value != pid:
                found_pid = int(cpid.value)
                return False
        return True

    cb = WNDENUMPROC(_child_cb)
    u.EnumChildWindows(hwnd, cb, 0)
    return found_pid


def get_window_pid(hwnd: int) -> int:
    """Return the owning process ID for ``hwnd``, or ``0`` on non-Windows/failure."""
    if not IS_WIN or not hwnd:
        return 0
    try:
        pid_dw = wintypes.DWORD(0)
        _api().user32.GetWindowThreadProcessId(int(hwnd), ctypes.byref(pid_dw))
        return int(pid_dw.value)
    except Exception:
        return 0


def get_hwnd_process_name(hwnd: int) -> str:
    """Return the executable basename (e.g. ``'WindowsTerminal.exe'``) owning ``hwnd``, or ``''``."""
    if not IS_WIN or not hwnd:
        return ""
    try:
        raw_pid = get_window_pid(int(hwnd))
        if raw_pid <= 0:
            return ""
        image_path = _pid_image_path(raw_pid)
        raw_stem = _exe_stem_from_path(image_path)
        if raw_stem == "applicationframehost":
            cls = _window_class(int(hwnd))
            eff_pid = _effective_owner_pid(int(hwnd), cls, raw_pid, raw_stem)
            if eff_pid and eff_pid != raw_pid:
                eff_path = _pid_image_path(eff_pid)
                if eff_path:
                    image_path = eff_path
        if not image_path:
            return ""
        return image_path.replace("/", "\\").rsplit("\\", 1)[-1]
    except Exception:
        return ""


def is_terminal_hwnd(hwnd: int, *, process_name_fn: Callable[[int], str] | None = None) -> bool:
    """Return True if ``hwnd`` belongs to a known terminal emulator process."""
    if not hwnd:
        return False
    resolver = process_name_fn or get_hwnd_process_name
    try:
        name = (resolver(int(hwnd)) or "").strip().lower()
    except Exception:
        return False
    if not name:
        return False
    base = name.replace("/", "\\").rsplit("\\", 1)[-1]
    return base in TERMINAL_PROCESS_NAMES or (not base.endswith(".exe") and f"{base}.exe" in TERMINAL_PROCESS_NAMES)


def _collect_window_candidates() -> list[_WindowCandidate]:
    if not IS_WIN:
        return []
    u = _api().user32
    candidates: list[_WindowCandidate] = []
    pid_cache: dict[int, str] = {}

    def _stem_for(pid_val: int) -> str:
        if pid_val not in pid_cache:
            pid_cache[pid_val] = _exe_stem_from_path(_pid_image_path(pid_val))
        return pid_cache[pid_val]

    def _visit(hwnd: int, _lp: int) -> bool:
        if not u.IsWindowVisible(hwnd):
            return True
        cls = _window_class(hwnd)
        if cls.lower() in IGNORED_SHELL_CLASSES:
            return True
        cloaked = _is_window_cloaked(hwnd)
        iconic = bool(u.IsIconic(hwnd))
        rect = wintypes.RECT()
        has_rect = bool(u.GetWindowRect(hwnd, ctypes.byref(rect)))
        w = (rect.right - rect.left) if has_rect else 0
        h = (rect.bottom - rect.top) if has_rect else 0
        on_screen = (not cloaked) and (not iconic) and w > 1 and h > 1

        pid_dw = wintypes.DWORD(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
        raw_pid = int(pid_dw.value)
        raw_stem = _stem_for(raw_pid)
        eff_pid = _effective_owner_pid(hwnd, cls, raw_pid, raw_stem)
        stem = _stem_for(eff_pid) if eff_pid != raw_pid else raw_stem
        title = _window_text(hwnd)
        candidates.append(
            _WindowCandidate(
                hwnd=int(hwnd),
                pid=eff_pid,
                on_screen=on_screen,
                iconic=iconic,
                exe_stem=stem,
                cls=cls,
                title=title,
            )
        )
        return True

    cb = WNDENUMPROC(_visit)
    u.EnumWindows(cb, 0)
    return candidates


def _is_eligible_window(c: _WindowCandidate, exclude_pids: set[int]) -> bool:
    if c.pid in exclude_pids:
        return False
    if c.cls.lower() in IGNORED_SHELL_CLASSES:
        return False
    if c.exe_stem in IGNORED_WINDOW_PROCS:
        return False
    if c.exe_stem == "explorer" and c.cls.lower() not in EXPLORER_FOLDER_CLASSES:
        return False
    return True


def _matches_spec_exe(c: _WindowCandidate, spec: AppSpec) -> bool:
    if not c.exe_stem:
        return False
    if c.exe_stem == "explorer":
        return spec.is_explorer and c.cls.lower() in EXPLORER_FOLDER_CLASSES
    return c.exe_stem in spec.process_stems


def _matches_spec_title(c: _WindowCandidate, spec: AppSpec) -> bool:
    if not spec.title_hints:
        return False
    if c.exe_stem == "explorer" or c.exe_stem in BROWSER_STEMS:
        return False
    title = c.title.strip().lower()
    if not title:
        return False
    for hint in spec.title_hints:
        if (
            title == hint
            or title == f"administrator: {hint}"
            or title.endswith(f" - {hint}")
            or title.endswith(f" \u2014 {hint}")
            or title.endswith(f" \u2013 {hint}")
        ):
            return True
    return False


def _select_matching_windows(
    candidates: list[_WindowCandidate],
    spec: AppSpec,
    exclude_pids: set[int],
    include_minimized: bool = True,
) -> list[int]:
    eligible = [c for c in candidates if _is_eligible_window(c, exclude_pids)]
    on_exe = [c.hwnd for c in eligible if c.on_screen and _matches_spec_exe(c, spec)]
    if on_exe:
        return on_exe
    on_title = [c.hwnd for c in eligible if c.on_screen and _matches_spec_title(c, spec)]
    if on_title:
        return on_title
    if not include_minimized:
        return []
    ic_exe = [c.hwnd for c in eligible if c.iconic and _matches_spec_exe(c, spec)]
    if ic_exe:
        return ic_exe
    return [c.hwnd for c in eligible if c.iconic and _matches_spec_title(c, spec)]


def _select_window_for_target(
    candidates: list[_WindowCandidate],
    target: str,
    exclude_pids: set[int],
    allow_active: bool = False,
) -> int | None:
    if allow_active and target.strip().lower() == "_active":
        for c in candidates:
            if _is_eligible_window(c, exclude_pids) and c.on_screen and c.title.strip():
                return c.hwnd
        for c in candidates:
            if _is_eligible_window(c, exclude_pids) and c.on_screen:
                return c.hwnd
        return None

    spec = resolve_app(target)
    matched = _select_matching_windows(candidates, spec, exclude_pids, include_minimized=True)
    if matched:
        return matched[0]

    needle = target.strip().lower()
    if not needle:
        return None
    eligible = [c for c in candidates if _is_eligible_window(c, exclude_pids)]
    for c in eligible:
        if c.on_screen and needle in c.title.lower():
            return c.hwnd
    for c in eligible:
        if c.iconic and needle in c.title.lower():
            return c.hwnd
    return None


def _focus_hwnd(hwnd: int) -> bool:
    """Reliably bring `hwnd` to the foreground (even from a background/helper thread)."""
    if not IS_WIN or not hwnd:
        return False
    api = _api()
    u = api.user32
    k = api.kernel32
    if not u.IsWindow(hwnd):
        return False
    if u.IsIconic(hwnd):
        u.ShowWindow(hwnd, SW_RESTORE)
    else:
        u.ShowWindow(hwnd, SW_SHOW)

    fg = int(u.GetForegroundWindow() or 0)
    if fg == hwnd:
        return True

    cur_tid = int(k.GetCurrentThreadId())
    fg_tid = int(u.GetWindowThreadProcessId(fg, None)) if fg else 0
    tgt_tid = int(u.GetWindowThreadProcessId(hwnd, None))
    attached_fg = False
    attached_tgt = False
    try:
        if fg_tid and fg_tid != cur_tid:
            attached_fg = bool(u.AttachThreadInput(cur_tid, fg_tid, True))
        if tgt_tid and tgt_tid != cur_tid and tgt_tid != fg_tid:
            attached_tgt = bool(u.AttachThreadInput(cur_tid, tgt_tid, True))
        u.BringWindowToTop(hwnd)
        ok = bool(u.SetForegroundWindow(hwnd))
        if not ok or int(u.GetForegroundWindow() or 0) != hwnd:
            # Windows 11 Foreground Lock bypass: send an unassigned VK (0xFF) key-up pulse instead
            # of bare VK_MENU (Alt), which avoids accidentally activating VS Code/Chrome/Explorer menu bars.
            nop_up = INPUT()
            nop_up.type = INPUT_KEYBOARD
            nop_up.ki = KEYBDINPUT(0xFF, 0, KEYEVENTF_KEYUP, 0, EVENT_TAG)
            arr = (INPUT * 1)(nop_up)
            u.SendInput(1, arr, ctypes.sizeof(INPUT))
            u.ShowWindow(hwnd, SW_RESTORE if u.IsIconic(hwnd) else SW_SHOW)
            u.BringWindowToTop(hwnd)
            ok = bool(u.SetForegroundWindow(hwnd))
        return ok or int(u.GetForegroundWindow() or 0) == hwnd
    finally:
        if attached_tgt:
            u.AttachThreadInput(cur_tid, tgt_tid, False)
        if attached_fg:
            u.AttachThreadInput(cur_tid, fg_tid, False)


def _find_exe_in_system_or_path(exe: str) -> Path | None:
    try:
        cwd_resolved = Path.cwd().resolve()
    except OSError:
        cwd_resolved = None

    dirs: list[Path] = []
    sys_root = os.environ.get("SystemRoot") or os.environ.get("WINDIR")
    if sys_root:
        sr = Path(sys_root)
        dirs.append(sr / "System32")
        dirs.append(sr)
    path_env = os.environ.get("PATH", "")
    for entry in path_env.split(os.pathsep):
        if entry:
            dirs.append(Path(entry))
    local_app = os.environ.get("LOCALAPPDATA")
    if local_app:
        dirs.append(Path(local_app) / "Microsoft" / "WindowsApps")

    for d in dirs:
        if not d.is_absolute():
            continue
        try:
            if cwd_resolved is not None and d.resolve() == cwd_resolved:
                continue
        except OSError:
            pass
        candidate = d / exe
        if candidate.is_file():
            return candidate
    return None


def _find_known_install(subpaths: tuple[str, ...]) -> Path | None:
    if not subpaths:
        return None
    roots = [
        Path(v)
        for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "APPDATA")
        if (v := os.environ.get(k)) and Path(v).is_absolute()
    ]
    for sub in subpaths:
        for root in roots:
            candidate = root / sub
            if candidate.is_file():
                return candidate
    return None


def _find_in_app_paths(exe: str) -> Path | None:
    if not IS_WIN:
        return None
    subkey = f"SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths\\{exe}"
    for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        try:
            with winreg.OpenKey(hive, subkey) as key:
                val, _kind = winreg.QueryValueEx(key, None)
            if isinstance(val, str):
                expanded = os.path.expandvars(val).strip().strip('"')
                if expanded:
                    p = Path(expanded)
                    if p.is_file():
                        return p
        except OSError:
            continue
    return None


def _find_start_menu_shortcut(queries: tuple[str, ...]) -> Path | None:
    roots = []
    for env_key in ("APPDATA", "ProgramData"):
        val = os.environ.get(env_key)
        if val:
            p = Path(val) / "Microsoft" / "Windows" / "Start Menu" / "Programs"
            if p.is_dir():
                roots.append(p)
    candidates: list[tuple[str, Path]] = []
    for root in roots:
        try:
            for p in root.rglob("*.lnk"):
                candidates.append((p.stem, p))
        except OSError:
            continue
    return select_best_shortcut(candidates, queries)


def _shell_execute_open(target: str) -> None:
    if not IS_WIN:
        raise RuntimeError("ShellExecuteW is only available on Windows")
    rc = _api().shell32.ShellExecuteW(None, "open", target, None, None, SW_SHOWNORMAL)
    if rc <= 32:
        raise OSError(f"ShellExecuteW failed with code {rc}")


# ===========================================================================
# 3. WinInputDriver (Tagged SendInput + Smooth Drag/Stroke + Superpowers)
# ===========================================================================


class WinInputDriver:
    """Native Windows input & OS control driver with tagged `SendInput` events."""

    EVENT_TAG = EVENT_TAG

    def __init__(self, exclude_pids: set[int] | None = None) -> None:
        self._held_keys: list[str] = []
        self._held_buttons: list[str] = []
        self._exclude_pids: set[int] = set(exclude_pids or ()) | {os.getpid()}
        self._lock = threading.Lock()

    def add_exclude_pid(self, pid: int) -> None:
        if pid > 0:
            self._exclude_pids.add(int(pid))

    def held_items(self) -> list[str]:
        with self._lock:
            return list(self._held_keys) + [f"mouse:{b}" for b in self._held_buttons]

    # --- Low-level SendInput helpers ---

    def _make_mouse(self, flags: int, dx: int = 0, dy: int = 0, data: int = 0) -> Any:
        inp = INPUT()
        inp.type = INPUT_MOUSE
        inp.mi = MOUSEINPUT(int(dx), int(dy), int(data) & 0xFFFFFFFF, int(flags), 0, EVENT_TAG)
        return inp

    def _make_key(self, vk: int = 0, scan: int = 0, flags: int = 0) -> Any:
        inp = INPUT()
        inp.type = INPUT_KEYBOARD
        inp.ki = KEYBDINPUT(int(vk) & 0xFFFF, int(scan) & 0xFFFF, int(flags), 0, EVENT_TAG)
        return inp

    def _send(self, inputs: list[Any]) -> None:
        if not inputs or not IS_WIN:
            return
        u = _api().user32
        arr = (INPUT * len(inputs))(*inputs)
        sent = u.SendInput(len(inputs), arr, ctypes.sizeof(INPUT))
        if sent != len(inputs):
            err = ctypes.get_last_error()
            raise OSError(
                err or 1,
                f"SendInput failed ({sent}/{len(inputs)} events); target window may be elevated (UIPI)",
            )
        from .win_audio import record_own_send_input

        record_own_send_input()

    def _move_screen(self, sx: float, sy: float) -> None:
        vleft, vtop, vw, vh = get_virtual_screen()
        nx, ny = normalize_absolute(sx, sy, vleft, vtop, vw, vh)
        self._send([self._make_mouse(MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK, nx, ny)])

    def _vk_input(self, vk: int, up: bool) -> Any:
        scan = int(_api().user32.MapVirtualKeyW(vk, 0)) & 0xFF
        flags = KEYEVENTF_KEYUP if up else 0
        if vk in EXTENDED_VKS:
            flags |= KEYEVENTF_EXTENDEDKEY
        return self._make_key(vk=vk, scan=scan, flags=flags)

    def _send_vk(self, vk: int, up: bool) -> None:
        if not IS_WIN:
            return
        self._send([self._vk_input(vk, up=up)])

    def _speed_factor(self, speed: str) -> float:
        s = (speed or "balanced").strip().lower()
        if s == "fast":
            return 0.72
        if s == "careful":
            return 1.35
        if s in ("slow", "deliberate"):
            return 1.50
        return 1.0

    # --- Held-key management ---

    def release_all(self) -> list[str]:
        """Release all currently held keys and mouse buttons."""
        with self._lock:
            keys = list(reversed(self._held_keys))
            buttons = list(reversed(self._held_buttons))
            self._held_keys.clear()
            self._held_buttons.clear()

        released: list[str] = []
        if IS_WIN:
            inputs: list[Any] = []
            for btn in buttons:
                flag = BUTTON_UP_FLAGS.get(btn)
                if flag is not None:
                    inputs.append(self._make_mouse(flag))
                released.append(f"mouse:{btn}")
            for k in keys:
                vk = VK_NAMES.get(k)
                if vk is not None:
                    inputs.append(self._vk_input(vk, up=True))
                released.append(k)
            if inputs:
                try:
                    self._send(inputs)
                except OSError:
                    pass
        else:
            released.extend(f"mouse:{b}" for b in buttons)
            released.extend(keys)
        return released

    # --- High-level verb implementations ---

    def _do_click(self, sx: float, sy: float, button: str, count: int, factor: float) -> None:
        down_flag = BUTTON_DOWN_FLAGS.get(button)
        up_flag = BUTTON_UP_FLAGS.get(button)
        if down_flag is None or up_flag is None:
            raise ValueError(f"unknown mouse button {button!r}")
        vleft, vtop, vw, vh = get_virtual_screen()
        nx, ny = normalize_absolute(sx, sy, vleft, vtop, vw, vh)
        abs_move = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
        self._send([self._make_mouse(abs_move, nx, ny)])
        time.sleep(max(0.010, 0.018 * factor))
        for i in range(max(1, count)):
            # Pin exact absolute coordinates on both down & up so micro-drift during click-down
            # never turns a link click into a text-highlight drag.
            self._send([self._make_mouse(abs_move | down_flag, nx, ny)])
            time.sleep(max(0.012, 0.018 * factor))
            self._send([self._make_mouse(abs_move | up_flag, nx, ny)])
            if i + 1 < count:
                time.sleep(max(0.030, 0.045 * factor))

    def _do_drag(
        self,
        sx1: float,
        sy1: float,
        sx2: float,
        sy2: float,
        factor: float,
        button: str = "left",
    ) -> None:
        # Smooth Windows drag kinematics:
        # arrive + 35ms -> MouseDown + 55ms -> 12 interpolated steps -> 65ms settle -> MouseUp
        down_flag = BUTTON_DOWN_FLAGS.get(button, MOUSEEVENTF_LEFTDOWN)
        up_flag = BUTTON_UP_FLAGS.get(button, MOUSEEVENTF_LEFTUP)
        self._move_screen(sx1, sy1)
        time.sleep(max(0.025, 0.035 * factor))
        self._send([self._make_mouse(down_flag)])
        time.sleep(max(0.040, 0.055 * factor))
        steps = 12
        step_sleep = max(0.008, 0.012 * factor)
        for i in range(1, steps + 1):
            t = i / float(steps)
            ix = sx1 + (sx2 - sx1) * t
            iy = sy1 + (sy2 - sy1) * t
            self._move_screen(ix, iy)
            time.sleep(step_sleep)
        time.sleep(max(0.045, 0.065 * factor))
        self._send([self._make_mouse(up_flag)])

    def _do_drag_path(self, screen_pts: list[tuple[float, float]], factor: float) -> None:
        # Smooth single-brush-down multi-vertex stroke:
        # arrive + 25ms -> MouseDown + 30ms -> interpolated segments -> 35ms -> MouseUp
        if len(screen_pts) < 2:
            return
        x0, y0 = screen_pts[0]
        self._move_screen(x0, y0)
        time.sleep(max(0.018, 0.025 * factor))
        self._send([self._make_mouse(MOUSEEVENTF_LEFTDOWN)])
        time.sleep(max(0.022, 0.030 * factor))
        step_sleep = max(0.004, 0.006 * factor)
        for (ax, ay), (bx, by) in zip(screen_pts, screen_pts[1:]):
            dist = math.hypot(bx - ax, by - ay)
            seg_steps = max(2, min(18, int(round(dist / 12.0))))
            for i in range(1, seg_steps + 1):
                t = i / float(seg_steps)
                self._move_screen(ax + (bx - ax) * t, ay + (by - ay) * t)
                time.sleep(step_sleep)
        time.sleep(max(0.025, 0.035 * factor))
        self._send([self._make_mouse(MOUSEEVENTF_LEFTUP)])

    def _do_scroll(self, sx: float, sy: float, dx: int, dy: int, factor: float) -> None:
        self._move_screen(sx, sy)
        time.sleep(max(0.008, 0.012 * factor))
        inputs: list[Any] = []
        v_delta = scroll_pixels_to_wheel_delta(dy, vertical=True)
        h_delta = scroll_pixels_to_wheel_delta(dx, vertical=False)
        if v_delta:
            inputs.append(self._make_mouse(MOUSEEVENTF_WHEEL, data=v_delta))
        if h_delta:
            inputs.append(self._make_mouse(MOUSEEVENTF_HWHEEL, data=h_delta))
        if inputs:
            self._send(inputs)

    def _do_type(self, text: str) -> None:
        if not text or not IS_WIN:
            return
        batch: list[Any] = []

        def _flush(pause_s: float = 0.005) -> None:
            if batch:
                self._send(batch)
                batch.clear()
                if pause_s > 0:
                    time.sleep(pause_s)

        for ch in text:
            if ch == "\n":
                # Flush typed text and pause briefly before Enter so ConPTY/Terminal/TUI CLIs
                # never drop or transpose trailing Enter.
                _flush(0.025)
                self._send([self._vk_input(0x0D, up=False), self._vk_input(0x0D, up=True)])
                time.sleep(0.012)
            elif ch == "\r":
                continue
            elif ch == "\t":
                _flush(0.008)
                self._send([self._vk_input(0x09, up=False), self._vk_input(0x09, up=True)])
                time.sleep(0.006)
            else:
                encoded = ch.encode("utf-16-le")
                for i in range(0, len(encoded), 2):
                    code_unit = encoded[i] | (encoded[i + 1] << 8)
                    batch.append(self._make_key(vk=0, scan=code_unit, flags=KEYEVENTF_UNICODE))
                    batch.append(self._make_key(vk=0, scan=code_unit, flags=KEYEVENTF_UNICODE | KEYEVENTF_KEYUP))
            if len(batch) >= 16:
                _flush()
        _flush(0.0)

    def _do_press(self, keys: list[str], factor: float) -> None:
        if not keys:
            raise ValueError("press requires at least one key")
        vks: list[int] = []
        for k in keys:
            vk = VK_NAMES.get(k.lower())
            if vk is None:
                raise ValueError(f"unknown Windows key {k!r}")
            vks.append(vk)
        if not IS_WIN:
            return
        mods = [vk for k, vk in zip(keys, vks) if k.lower() in MODIFIER_CANONICAL]
        mains = [vk for k, vk in zip(keys, vks) if k.lower() not in MODIFIER_CANONICAL]
        # Press modifiers, then main keys; release main keys, then modifiers in reverse.
        down_order = mods + mains
        up_order = list(reversed(mains)) + list(reversed(mods))
        self._send([self._vk_input(vk, up=False) for vk in down_order])
        time.sleep(max(0.012, 0.020 * factor))
        self._send([self._vk_input(vk, up=True) for vk in up_order])

    def _do_hold(self, args: dict[str, Any]) -> None:
        key = str(args.get("key", "")).lower()
        if key == "mouse":
            btn = str(args.get("button", "left")).lower()
            flag = BUTTON_DOWN_FLAGS.get(btn)
            if flag is None:
                raise ValueError(f"unknown mouse button {btn!r}")
            if IS_WIN:
                self._send([self._make_mouse(flag)])
            with self._lock:
                if btn not in self._held_buttons:
                    self._held_buttons.append(btn)
            return
        vk = VK_NAMES.get(key)
        if vk is None:
            raise ValueError(f"unknown Windows key {key!r}")
        if IS_WIN:
            self._send_vk(vk, up=False)
        with self._lock:
            if key not in self._held_keys:
                self._held_keys.append(key)

    def _do_release(self, args: dict[str, Any]) -> list[str]:
        key = str(args.get("key", "")).lower()
        if key == "all":
            return self.release_all()
        if key == "mouse":
            btn = str(args.get("button", "left")).lower()
            flag = BUTTON_UP_FLAGS.get(btn)
            if flag is None:
                raise ValueError(f"unknown mouse button {btn!r}")
            if IS_WIN:
                self._send([self._make_mouse(flag)])
            with self._lock:
                if btn in self._held_buttons:
                    self._held_buttons.remove(btn)
            return [f"mouse:{btn}"]
        vk = VK_NAMES.get(key)
        if vk is None:
            raise ValueError(f"unknown Windows key {key!r}")
        if IS_WIN:
            self._send_vk(vk, up=True)
        with self._lock:
            if key in self._held_keys:
                self._held_keys.remove(key)
        return [key]

    def _wait_for_app_window(self, spec: AppSpec, before_hwnds: set[int]) -> int | None:
        last_seen: list[int] = []
        for _ in range(24):
            time.sleep(0.075)
            now = _select_matching_windows(
                _collect_window_candidates(), spec, self._exclude_pids, include_minimized=False
            )
            if now:
                last_seen = now
            fresh = [h for h in now if h not in before_hwnds]
            target = fresh[0] if fresh else (now[0] if (not before_hwnds and now) else None)
            if target is not None:
                _focus_hwnd(target)
                return target
        if last_seen:
            _focus_hwnd(last_seen[0])
            return last_seen[0]
        return None

    def _do_open_app(self, raw_name: str) -> str:
        name = validate_app_name(raw_name)
        spec = resolve_app(name)
        if not IS_WIN:
            return "noop"

        candidates = _collect_window_candidates()
        if spec.prefer_focus_existing:
            existing = _select_matching_windows(candidates, spec, self._exclude_pids, include_minimized=True)
            if existing:
                _focus_hwnd(existing[0])
                return "window-focus"

        before = set(_select_matching_windows(candidates, spec, self._exclude_pids, include_minimized=False))

        if spec.uri:
            _shell_execute_open(spec.uri)
            self._wait_for_app_window(spec, before)
            return "uri-launch"

        for exe in spec.exes:
            found = (
                _find_exe_in_system_or_path(exe) or _find_known_install(spec.known_subpaths) or _find_in_app_paths(exe)
            )
            if found is not None:
                subprocess.Popen(
                    [str(found)],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    close_fds=True,
                )
                self._wait_for_app_window(spec, before)
                return "process-launch"

        shortcut = _find_start_menu_shortcut(spec.shortcuts)
        if shortcut is not None:
            _shell_execute_open(str(shortcut))
            self._wait_for_app_window(spec, before)
            return "start-menu-shortcut"

        raise FileNotFoundError(f"open_not_found: no app named {name!r} was found")

    def _do_close_app(self, raw_name: str) -> str:
        name = validate_app_name(raw_name)
        spec = resolve_app(name)
        if not IS_WIN:
            return "noop"
        targets = _select_matching_windows(
            _collect_window_candidates(), spec, self._exclude_pids, include_minimized=True
        )
        if not targets:
            raise FileNotFoundError(f"close_not_found: no open window for {name!r} was found")
        u = _api().user32
        posted = 0
        for hwnd in targets:
            if u.PostMessageW(hwnd, WM_CLOSE, 0, 0):
                posted += 1
        if posted == 0:
            raise OSError(f"close_not_found: could not close {name!r}")
        return "wm-close"

    def _do_open_url(self, raw_url: str) -> str:
        url = validate_http_url(raw_url)
        if not IS_WIN:
            return "noop"
        _shell_execute_open(url)
        return "shell-url"

    def _do_focus_win(self, target: str) -> str:
        t = target.strip()
        if not t or len(t) > 200:
            raise ValueError("bad_command: invalid window target")
        if not IS_WIN:
            return "noop"
        hwnd = _select_window_for_target(_collect_window_candidates(), t, self._exclude_pids, allow_active=False)
        if hwnd is None:
            raise FileNotFoundError(f"focus_not_found: no window matching {t!r} was found")
        _focus_hwnd(hwnd)
        return "window-focus"

    def _do_arrange(self, target: str, layout: str) -> str:
        t = target.strip()
        lay = layout.strip().lower()
        if not t or len(t) > 200:
            raise ValueError("bad_command: invalid window target")
        if lay not in ARRANGE_LAYOUTS:
            raise ValueError(f"bad_command: unsupported arrange layout {lay!r}")
        if not IS_WIN:
            return "noop"

        hwnd = _select_window_for_target(_collect_window_candidates(), t, self._exclude_pids, allow_active=True)
        if hwnd is None:
            raise FileNotFoundError(f"arrange_not_found: no window matching {t!r} was found")

        u = _api().user32
        if lay == "maximize":
            u.ShowWindow(hwnd, SW_MAXIMIZE)
            u.SetForegroundWindow(hwnd)
            return "window-arrange"
        if lay == "minimize":
            u.ShowWindow(hwnd, SW_MINIMIZE)
            return "window-arrange"
        if lay == "restore":
            u.ShowWindow(hwnd, SW_RESTORE)
            u.SetForegroundWindow(hwnd)
            return "window-arrange"

        mon = u.MonitorFromWindow(hwnd, MONITOR_DEFAULTTONEAREST)
        mi = MONITORINFO()
        mi.cbSize = ctypes.sizeof(MONITORINFO)
        if not u.GetMonitorInfoW(mon, ctypes.byref(mi)):
            raise OSError("arrange_failed: could not query monitor work area")
        work = (int(mi.rcWork.left), int(mi.rcWork.top), int(mi.rcWork.right), int(mi.rcWork.bottom))
        rect = arrange_rect(work, lay)
        if rect is None:
            raise ValueError(f"arrange_failed: invalid monitor work area for {lay!r}")
        rx, ry, rw, rh = rect
        u.ShowWindow(hwnd, SW_RESTORE)
        if not u.SetWindowPos(hwnd, None, rx, ry, rw, rh, SWP_NOZORDER | SWP_SHOWWINDOW):
            raise ctypes.WinError(ctypes.get_last_error())
        u.SetForegroundWindow(hwnd)
        return "window-arrange"

    def _do_media(self, action: str) -> str:
        act = action.strip().lower()
        vk = MEDIA_VKS.get(act)
        if vk is None:
            raise ValueError(f"bad_command: unknown media action {action!r}")
        if not IS_WIN:
            return "noop"
        self._send(
            [
                self._make_key(vk=vk, scan=0, flags=KEYEVENTF_EXTENDEDKEY),
                self._make_key(vk=vk, scan=0, flags=KEYEVENTF_EXTENDEDKEY | KEYEVENTF_KEYUP),
            ]
        )
        return "media-key"

    # --- Direct screen-coordinate methods ---

    def move(self, x: float, y: float) -> None:
        init_dpi()
        self._move_screen(x, y)

    def click(self, x: float, y: float, button: str = "left", count: int = 1, speed: str = "balanced") -> None:
        init_dpi()
        self._do_click(x, y, button, count, self._speed_factor(speed))

    def double_click(self, x: float, y: float, speed: str = "balanced") -> None:
        init_dpi()
        self._do_click(x, y, "left", 2, self._speed_factor(speed))

    def drag(
        self,
        x1: float,
        y1: float,
        x2: float,
        y2: float,
        button: str = "left",
        speed: str = "balanced",
    ) -> None:
        init_dpi()
        self._do_drag(x1, y1, x2, y2, self._speed_factor(speed), button=button)

    def drag_path(self, points: list[tuple[float, float]], speed: str = "balanced") -> None:
        init_dpi()
        self._do_drag_path(points, self._speed_factor(speed))

    def scroll(self, x: float, y: float, dx: int, dy: int, speed: str = "balanced") -> None:
        init_dpi()
        self._do_scroll(x, y, dx, dy, self._speed_factor(speed))

    def type_text(self, text: str) -> None:
        self._do_type(text)

    type = type_text

    def press(self, keys: list[str] | str, speed: str = "balanced") -> None:
        key_list = [keys] if isinstance(keys, str) else list(keys)
        self._do_press(key_list, self._speed_factor(speed))

    def hold_mouse(self, button: str = "left") -> None:
        self._do_hold({"key": "mouse", "button": button})

    def release_mouse(self, button: str = "left") -> list[str]:
        return self._do_release({"key": "mouse", "button": button})

    def hold_key(self, key: str) -> None:
        self._do_hold({"key": key})

    def release_key(self, key: str) -> list[str]:
        return self._do_release({"key": key})

    def open_app(self, name: str) -> bool:
        try:
            self._do_open_app(name)
            return True
        except FileNotFoundError:
            return False

    def close_app(self, name: str) -> bool:
        self._do_close_app(name)
        return True

    def open_url(self, url: str) -> bool:
        self._do_open_url(url)
        return True

    def focus_window(self, target: str) -> bool:
        self._do_focus_win(target)
        return True

    def arrange_window(self, target: str, layout: str) -> bool:
        self._do_arrange(target, layout)
        return True

    def media(self, action: str) -> bool:
        self._do_media(action)
        return True

    # --- Public line executor ---

    def execute_line(
        self,
        line: str,
        frame_w: int,
        frame_h: int,
        display_rect: tuple[int, int, int, int],
        speed: str = "balanced",
        mode: str = "drive",
    ) -> tuple[bool, dict[str, Any], str | None]:
        """Parse and execute one Simmy command line on Windows."""
        parsed = _commands.parse_line(line, width=frame_w, height=frame_h)
        if parsed is None:
            return True, {"via": "noop"}, None
        if isinstance(parsed, _commands.Rejected):
            return False, {}, f"bad_command: {parsed.reason}"

        verb = parsed.verb
        args = parsed.args
        mode_low = (mode or "drive").strip().lower()

        if mode_low == "dry-run":
            return True, {"via": "dry-run", "verb": verb}, None

        is_draw_or_noop = verb in _commands.GUIDE_VERBS
        if mode_low == "guide" and not is_draw_or_noop:
            return False, {}, "guide_mode"

        if verb in _commands.SHOW_VERBS or verb in {"say", "done", "note", "task", "inspect"}:
            return True, {"via": "guide" if mode_low == "guide" else "noop", "verb": verb}, None

        factor = self._speed_factor(speed)
        init_dpi()

        try:
            if verb == "wait":
                ms = max(0, min(_commands.MAX_WAIT_MS, int(args["ms"])))
                time.sleep(ms / 1000.0)
                return True, {"via": "sleep", "ms": ms}, None

            if verb == "move":
                sx, sy = frame_to_screen(args["x"], args["y"], frame_w, frame_h, display_rect)
                self._move_screen(sx, sy)
                return True, {"via": "sendinput", "verb": verb, "x": sx, "y": sy}, None

            if verb == "click":
                sx, sy = frame_to_screen(args["x"], args["y"], frame_w, frame_h, display_rect)
                btn = str(args.get("button", "left"))
                cnt = int(args.get("count", 1))
                self._do_click(sx, sy, btn, cnt, factor)
                return True, {"via": "sendinput", "verb": verb, "button": btn, "count": cnt, "x": sx, "y": sy}, None

            if verb == "double":
                sx, sy = frame_to_screen(args["x"], args["y"], frame_w, frame_h, display_rect)
                self._do_click(sx, sy, "left", 2, factor)
                return True, {"via": "sendinput", "verb": verb, "x": sx, "y": sy}, None

            if verb == "drag":
                sx1, sy1 = frame_to_screen(args["x1"], args["y1"], frame_w, frame_h, display_rect)
                sx2, sy2 = frame_to_screen(args["x2"], args["y2"], frame_w, frame_h, display_rect)
                self._do_drag(sx1, sy1, sx2, sy2, factor)
                return True, {"via": "sendinput", "verb": verb, "x1": sx1, "y1": sy1, "x2": sx2, "y2": sy2}, None

            if verb == "drag_path":
                pts = [frame_to_screen(px, py, frame_w, frame_h, display_rect) for px, py in args["points"]]
                self._do_drag_path(pts, factor)
                return True, {"via": "sendinput", "verb": verb, "points": len(pts)}, None

            if verb == "scroll":
                sx, sy = frame_to_screen(args["x"], args["y"], frame_w, frame_h, display_rect)
                self._do_scroll(sx, sy, int(args["dx"]), int(args["dy"]), factor)
                return True, {"via": "sendinput", "verb": verb, "x": sx, "y": sy}, None

            if verb == "type":
                text = str(args["text"])
                self._do_type(text)
                return True, {"via": "sendinput-unicode", "verb": verb, "chars": len(text)}, None

            if verb == "press":
                keys = list(args["keys"])
                self._do_press(keys, factor)
                return True, {"via": "sendinput", "verb": verb, "keys": keys}, None

            if verb == "hold":
                self._do_hold(args)
                return True, {"via": "sendinput", "verb": verb, "key": args.get("key")}, None

            if verb == "release":
                released = self._do_release(args)
                return True, {"via": "sendinput", "verb": verb, "released": released}, None

            if verb == "open":
                via = self._do_open_app(str(args["text"]))
                return True, {"via": via, "verb": verb, "app": args["text"]}, None

            if verb == "close":
                via = self._do_close_app(str(args["text"]))
                return True, {"via": via, "verb": verb, "app": args["text"]}, None

            if verb == "url":
                via = self._do_open_url(str(args["url"]))
                return True, {"via": via, "verb": verb, "url": args["url"]}, None

            if verb == "focus_win":
                via = self._do_focus_win(str(args["text"]))
                return True, {"via": via, "verb": verb, "target": args["text"]}, None

            if verb == "arrange":
                via = self._do_arrange(str(args["text"]), str(args["layout"]))
                return True, {"via": via, "verb": verb, "target": args["text"], "layout": args["layout"]}, None

            if verb == "media":
                via = self._do_media(str(args["action"]))
                return True, {"via": via, "verb": verb, "action": args["action"]}, None

            return False, {}, f"unsupported_verb: {verb}"
        except Exception as exc:
            return False, {}, str(exc)


# ===========================================================================
# 3b. Password-Manager Clipboard Exclusion & Atomic Selection Capture
# ===========================================================================


def get_clipboard_sequence_number() -> int:
    """Return the Win32 clipboard sequence number, or ``0`` on non-Windows/failure."""
    if not IS_WIN:
        return 0
    try:
        return int(_api().user32.GetClipboardSequenceNumber() or 0)
    except Exception:
        return 0


def is_clipboard_excluded_by_os() -> bool:
    """Return True when the Windows clipboard carries native password-manager exclusion markers.

    Checks ``ExcludeClipboardContentFromMonitorProcessing`` (presence excludes)
    and ``CanIncludeInClipboardHistory`` (4-byte DWORD value ``0`` excludes).
    Returns ``False`` on non-Windows and fails safe on unexpected exceptions.
    """
    if not IS_WIN:
        return False
    try:
        api = _api()
        u = api.user32
        k = api.kernel32

        cf_exclude = int(u.RegisterClipboardFormatW(CLIP_FMT_EXCLUDE_MONITOR) or 0)
        if cf_exclude and bool(u.IsClipboardFormatAvailable(cf_exclude)):
            return True

        cf_history = int(u.RegisterClipboardFormatW(CLIP_FMT_CAN_INCLUDE_HISTORY) or 0)
        if cf_history and bool(u.IsClipboardFormatAvailable(cf_history)):
            opened = False
            for _ in range(3):
                if u.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.01)
            if not opened:
                return True
            try:
                handle = u.GetClipboardData(cf_history)
                if not handle:
                    return True
                ptr = k.GlobalLock(handle)
                if not ptr:
                    return True
                try:
                    size = int(k.GlobalSize(handle) or 0)
                    if size >= 4:
                        return int(ctypes.c_uint32.from_address(ptr).value) == 0
                    return True
                finally:
                    k.GlobalUnlock(handle)
            finally:
                u.CloseClipboard()
        return False
    except Exception:
        return False


def _win_read_clipboard_text() -> str:
    """Best-effort Unicode text read from the Windows clipboard."""
    if not IS_WIN:
        return ""
    try:
        api = _api()
        u = api.user32
        k = api.kernel32
        opened = False
        for _ in range(4):
            if u.OpenClipboard(None):
                opened = True
                break
            time.sleep(0.01)
        if not opened:
            return ""
        try:
            if not u.IsClipboardFormatAvailable(CF_UNICODETEXT):
                return ""
            handle = u.GetClipboardData(CF_UNICODETEXT)
            if not handle:
                return ""
            ptr = k.GlobalLock(handle)
            if not ptr:
                return ""
            try:
                max_chars = min(int(k.GlobalSize(handle) or 0) // 2, 1_000_000)
                if max_chars <= 0:
                    return ""
                return ctypes.wstring_at(ptr, max_chars).split("\x00", 1)[0]
            finally:
                k.GlobalUnlock(handle)
        finally:
            u.CloseClipboard()
    except Exception:
        return ""


def _win_write_clipboard_text(text: str) -> bool:
    """Best-effort Unicode text write to the Windows clipboard."""
    if not IS_WIN or not isinstance(text, str):
        return False
    try:
        api = _api()
        u = api.user32
        k = api.kernel32
        encoded = (text + "\x00").encode("utf-16-le")
        hmem = k.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
        if not hmem:
            return False
        owned = True
        try:
            ptr = k.GlobalLock(hmem)
            if not ptr:
                return False
            try:
                ctypes.memmove(ptr, encoded, len(encoded))
            finally:
                k.GlobalUnlock(hmem)

            opened = False
            for _ in range(4):
                if u.OpenClipboard(None):
                    opened = True
                    break
                time.sleep(0.01)
            if not opened:
                return False
            try:
                if not u.EmptyClipboard():
                    return False
                if not u.SetClipboardData(CF_UNICODETEXT, hmem):
                    return False
                owned = False
                return True
            finally:
                u.CloseClipboard()
        finally:
            if owned:
                k.GlobalFree(hmem)
    except Exception:
        return False


def _win_send_ctrl_c() -> None:
    """Send tagged Ctrl+C via SendInput on Windows after waiting briefly for physical Alt release."""
    if not IS_WIN:
        return
    try:
        u = _api().user32
        for _ in range(12):
            if not (int(u.GetAsyncKeyState(VK_MENU)) & 0x8000):
                break
            time.sleep(0.01)
    except Exception:
        pass
    WinInputDriver().press(["ctrl", "c"], speed="fast")


def capture_selected_text_atomic(
    target_hwnd: int = 0,
    *,
    timeout_s: float = 0.22,
    poll_interval_s: float = 0.015,
    restore_delay_s: float = 0.16,
    get_seq: Callable[[], int] | None = None,
    get_text: Callable[[], str] | None = None,
    set_text: Callable[[str], Any] | None = None,
    is_excluded: Callable[[], bool] | None = None,
    is_terminal: Callable[[int], bool] | None = None,
    send_copy: Callable[[], Any] | None = None,
    get_fg: Callable[[], int] | None = None,
    sleep_fn: Callable[[float], Any] | None = None,
    clock_fn: Callable[[], float] | None = None,
) -> str:
    """Atomically capture selected text via clipboard sequence-number polling and restore prior clipboard.

    All OS hooks are injectable so unit tests run 100% offline cross-platform.
    """
    _is_terminal = is_terminal or is_terminal_hwnd
    if target_hwnd:
        try:
            if bool(_is_terminal(int(target_hwnd))):
                return ""
        except Exception:
            return ""

    if not IS_WIN and get_seq is None and send_copy is None:
        return ""

    _get_seq = get_seq or get_clipboard_sequence_number
    _get_text = get_text or _win_read_clipboard_text
    _set_text = set_text or _win_write_clipboard_text
    _is_excluded = is_excluded or is_clipboard_excluded_by_os
    _send_copy = send_copy or _win_send_ctrl_c
    _get_fg = get_fg or foreground_hwnd
    _sleep = sleep_fn or time.sleep
    _clock = clock_fn or time.monotonic

    try:
        # 1. Never inspect or touch an OS-excluded (password-manager) clipboard.
        if bool(_is_excluded()):
            return ""

        # 2. Verify target window (if nonzero) matches foreground before touching clipboard or sending Ctrl+C.
        if target_hwnd and int(_get_fg() or 0) != int(target_hwnd):
            return ""

        # 3. Snapshot sequence number and non-excluded prior clipboard text.
        seq_before = int(_get_seq() or 0)
        prior_raw = _get_text()
        prior_text = prior_raw if isinstance(prior_raw, str) else ""

        # 4. Trigger Ctrl+C (or injected copy hook).
        _send_copy()

        # 5. Poll sequence number until clipboard updates or timeout_s elapses.
        timeout = max(0.0, float(timeout_s))
        poll = max(0.001, float(poll_interval_s))
        start = float(_clock())
        deadline = start + timeout
        max_stalled = max(2, int(math.ceil(timeout / poll)) + 1)
        stalled = 0
        last_now = start
        changed = False
        seq_after_copy = seq_before

        while True:
            cur_seq = int(_get_seq() or 0)
            if cur_seq != seq_before:
                seq_after_copy = cur_seq
                changed = True
                break
            now = float(_clock())
            if now >= deadline:
                break
            remaining = deadline - now
            _sleep(min(poll, remaining))
            after = float(_clock())
            if after <= last_now:
                stalled += 1
                if stalled >= max_stalled:
                    cur_seq = int(_get_seq() or 0)
                    if cur_seq != seq_before:
                        seq_after_copy = cur_seq
                        changed = True
                    break
            else:
                stalled = 0
                last_now = after

        if not changed:
            return ""

        # 6. Re-check OS exclusion after copy so password-manager selections are never read.
        if bool(_is_excluded()):
            return ""

        captured_raw = _get_text()
        captured = captured_raw if isinstance(captured_raw, str) else ""

        # 7. Restore prior clipboard text after a brief settle delay only if untouched and not excluded.
        if captured != prior_text:
            delay = max(0.0, float(restore_delay_s))
            if delay > 0.0:
                _sleep(delay)
            try:
                if int(_get_seq() or 0) == seq_after_copy and not bool(_is_excluded()):
                    _set_text(prior_text)
            except Exception:
                pass

        return captured
    except Exception:
        return ""


# ===========================================================================
# 4. Foreground Active Window & UIA Snapshot
# ===========================================================================


def _fallback_query_foreground_window(
    exclude_pids: set[int] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Fallback active-window title scan used only if ``win_uia`` raises unexpectedly."""
    if not IS_WIN:
        return None, []
    try:
        excl = set(exclude_pids or ()) | {os.getpid()}
        u = _api().user32
        fg = int(u.GetForegroundWindow() or 0)
        if fg:
            cls = _window_class(fg)
            if cls.lower() not in IGNORED_SHELL_CLASSES and u.IsWindowVisible(fg) and not _is_window_cloaked(fg):
                pid_dw = wintypes.DWORD(0)
                u.GetWindowThreadProcessId(fg, ctypes.byref(pid_dw))
                raw_pid = int(pid_dw.value)
                raw_stem = _exe_stem_from_path(_pid_image_path(raw_pid))
                eff_pid = _effective_owner_pid(fg, cls, raw_pid, raw_stem)
                stem = _exe_stem_from_path(_pid_image_path(eff_pid)) if eff_pid != raw_pid else raw_stem
                title = " ".join(_window_text(fg).split()).strip()
                if (
                    eff_pid not in excl
                    and stem not in IGNORED_WINDOW_PROCS
                    and not (stem == "explorer" and cls.lower() not in EXPLORER_FOLDER_CLASSES)
                    and (stem or title)
                ):
                    label = f"{stem} — {title}" if (stem and title) else (title or stem)
                    return label[:240], []

        # Foreground belongs to Simmy or Windows shell: pick topmost visible user window in Z-order.
        for c in _collect_window_candidates():
            if not _is_eligible_window(c, excl) or not c.on_screen:
                continue
            title = " ".join(c.title.split()).strip()
            if not (c.exe_stem or title):
                continue
            label = f"{c.exe_stem} — {title}" if (c.exe_stem and title) else (title or c.exe_stem)
            return label[:240], []
        return None, []
    except Exception:
        return None, []


def query_foreground_ax(
    frame_w: int = 1280,
    frame_h: int = 720,
    display_rect: tuple[int, int, int, int] | None = None,
    exclude_pids: set[int] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Identify the active user window and UIA elements via ``simmy.win_uia``.

    Returns ``("proc — Window Title", elements)``. Falls back cleanly to a
    lightweight foreground window-title scan only if ``win_uia`` raises.
    """
    try:
        from .win_uia import query_foreground_ax as _uia_query_foreground_ax

        return _uia_query_foreground_ax(
            frame_w=frame_w,
            frame_h=frame_h,
            display_rect=display_rect,
            exclude_pids=exclude_pids,
        )
    except Exception:
        return _fallback_query_foreground_window(exclude_pids=exclude_pids)


# ===========================================================================
# 5. Pure ctypes winmm.dll Bidirectional 24 kHz Mono PCM16 Audio Engine
# ===========================================================================


def audio_device_counts() -> tuple[int, int]:
    """Return `(input_device_count, output_device_count)` via `winmm.dll`."""
    if not IS_WIN:
        return (0, 0)
    mm = _api().winmm
    return (int(mm.waveInGetNumDevs()), int(mm.waveOutGetNumDevs()))


def pcm16_rms(pcm: bytes) -> float:
    """Fast pure-Python normalized RMS amplitude in `0.0..1.0` for little-endian PCM16."""
    n = len(pcm) // 2
    if n == 0:
        return 0.0
    samples = array.array("h")
    samples.frombytes(pcm[: n * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    total_sq = sum(s * s for s in samples)
    rms = math.sqrt(total_sq / float(n)) / 32768.0
    return max(0.0, min(1.0, rms))


def _make_pcm_format() -> Any:
    block_align = AUDIO_CHANNELS * (AUDIO_BITS_PER_SAMPLE // 8)
    fmt = WAVEFORMATEX()
    fmt.wFormatTag = WAVE_FORMAT_PCM
    fmt.nChannels = AUDIO_CHANNELS
    fmt.nSamplesPerSec = AUDIO_SAMPLE_RATE
    fmt.nAvgBytesPerSec = AUDIO_SAMPLE_RATE * block_align
    fmt.nBlockAlign = block_align
    fmt.wBitsPerSample = AUDIO_BITS_PER_SAMPLE
    fmt.cbSize = 0
    return fmt


class _CallableBool:
    """Boolean flag that works both as a property (`if sp.is_speaking:`) and call (`sp.is_speaking()`)."""

    __slots__ = ("_val",)

    def __init__(self, val: bool) -> None:
        self._val = bool(val)

    def __bool__(self) -> bool:
        return self._val

    def __call__(self) -> bool:
        return self._val

    def __eq__(self, other: object) -> bool:
        if isinstance(other, _CallableBool):
            return self._val == other._val
        if isinstance(other, bool):
            return self._val == other
        return NotImplemented

    def __repr__(self) -> str:
        return repr(self._val)


class MicRecorder:
    """24 kHz mono PCM16 microphone capture (40 ms = 1920-byte chunks) via `winmm.dll`."""

    def __init__(self, on_chunk: Callable[[bytes], None] | None = None) -> None:
        self._on_chunk = on_chunk
        self._stop_evt = threading.Event()
        self._muted = False
        self._level = 0.0
        self._chunks: collections.deque[bytes] = collections.deque(maxlen=64)
        self._chunks_lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    def drain(self) -> list[bytes]:
        """Drain buffered 24 kHz mono PCM16 chunks without blocking."""
        with self._chunks_lock:
            if not self._chunks:
                return []
            out = list(self._chunks)
            self._chunks.clear()
            return out

    @property
    def level(self) -> float:
        return self._level

    @property
    def muted(self) -> bool:
        return self._muted

    def set_muted(self, muted: bool) -> None:
        self._muted = bool(muted)
        if self._muted:
            self._level = 0.0

    @property
    def is_running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> None:
        if not IS_WIN:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            in_cnt, _ = audio_device_counts()
            if in_cnt == 0:
                raise RuntimeError("No Windows microphone input device found.")
            self._stop_evt.clear()
            ready: queue.Queue[str | None] = queue.Queue(maxsize=1)
            t = threading.Thread(target=self._run, args=(ready,), name="simmy-mic", daemon=True)
            t.start()
            self._thread = t
        try:
            err = ready.get(timeout=3.0)
        except queue.Empty:
            self.stop()
            raise RuntimeError("Timed out opening Windows microphone") from None
        if err is not None:
            self.stop()
            raise RuntimeError(err)

    def _run(self, ready: queue.Queue[str | None]) -> None:
        mm = _api().winmm
        fmt = _make_pcm_format()
        hwi = wintypes.HANDLE()
        rc = mm.waveInOpen(ctypes.byref(hwi), WAVE_MAPPER, ctypes.byref(fmt), 0, 0, CALLBACK_NULL)
        if rc != MMSYSERR_NOERROR or not hwi.value:
            ready.put(f"Could not open Windows microphone (winmm error {rc}). Check Windows Privacy > Microphone.")
            return

        hdr_size = ctypes.sizeof(WAVEHDR)
        bufs = [ctypes.create_string_buffer(MIC_CHUNK_BYTES) for _ in range(MIC_BUFFERS)]
        hdrs: list[Any] = []
        for b in bufs:
            h = WAVEHDR()
            h.lpData = ctypes.addressof(b)
            h.dwBufferLength = MIC_CHUNK_BYTES
            h.dwBytesRecorded = 0
            h.dwUser = 0
            h.dwFlags = 0
            h.dwLoops = 0
            h.lpNext = None
            h.reserved = 0
            hdrs.append(h)

        for h in hdrs:
            mm.waveInPrepareHeader(hwi, ctypes.byref(h), hdr_size)
            mm.waveInAddBuffer(hwi, ctypes.byref(h), hdr_size)

        rc = mm.waveInStart(hwi)
        if rc != MMSYSERR_NOERROR:
            mm.waveInReset(hwi)
            for h in hdrs:
                mm.waveInUnprepareHeader(hwi, ctypes.byref(h), hdr_size)
            mm.waveInClose(hwi)
            ready.put(f"Could not start microphone capture (winmm error {rc}).")
            return

        ready.put(None)
        try:
            while not self._stop_evt.is_set():
                any_done = False
                for buf, h in zip(bufs, hdrs):
                    if h.dwFlags & WHDR_DONE:
                        any_done = True
                        rec = min(int(h.dwBytesRecorded), MIC_CHUNK_BYTES)
                        rec -= rec % 2
                        if rec >= 2 and not self._muted:
                            chunk = buf.raw[:rec]
                            self._level = pcm16_rms(chunk)
                            cb = self._on_chunk
                            if cb is not None:
                                try:
                                    cb(chunk)
                                except Exception:
                                    pass
                            else:
                                with self._chunks_lock:
                                    self._chunks.append(chunk)
                        else:
                            self._level = 0.0
                        h.dwBytesRecorded = 0
                        h.dwFlags &= ~WHDR_DONE
                        mm.waveInAddBuffer(hwi, ctypes.byref(h), hdr_size)
                if not any_done:
                    self._stop_evt.wait(0.008)
        finally:
            mm.waveInStop(hwi)
            mm.waveInReset(hwi)
            for h in hdrs:
                mm.waveInUnprepareHeader(hwi, ctypes.byref(h), hdr_size)
            mm.waveInClose(hwi)
            self._level = 0.0

    def stop(self) -> None:
        self._stop_evt.set()
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)
        self._level = 0.0


class SpeakerPlayer:
    """24 kHz mono PCM16 speaker output with instant `waveOutReset` barge-in flush."""

    def __init__(self) -> None:
        self._cmd_q: queue.Queue[tuple[str, bytes | None]] = queue.Queue()
        self._speaking = False
        self._output_level = 0.0
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def is_speaking(self) -> _CallableBool:
        return _CallableBool(self._speaking)

    @property
    def output_level(self) -> float:
        return self._output_level

    def start(self) -> None:
        if not IS_WIN:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            _, out_cnt = audio_device_counts()
            if out_cnt == 0:
                raise RuntimeError("No Windows audio playback device found.")
            ready: queue.Queue[str | None] = queue.Queue(maxsize=1)
            t = threading.Thread(target=self._run, args=(ready,), name="simmy-speaker", daemon=True)
            t.start()
            self._thread = t
        try:
            err = ready.get(timeout=3.0)
        except queue.Empty:
            self.stop()
            raise RuntimeError("Timed out opening Windows audio output") from None
        if err is not None:
            self.stop()
            raise RuntimeError(err)

    def play(self, pcm: bytes) -> None:
        if not pcm or len(pcm) < 2 or not IS_WIN:
            return
        if self._thread is None or not self._thread.is_alive():
            self.start()
        self._cmd_q.put(("play", bytes(pcm)))

    def flush(self) -> None:
        """Immediately stop playback and drain all queued buffers for barge-in."""
        self._output_level = 0.0
        if self._thread is not None and self._thread.is_alive():
            self._cmd_q.put(("flush", None))
        else:
            self._speaking = False

    def stop(self) -> None:
        with self._lock:
            t = self._thread
            self._thread = None
        if t is not None and t.is_alive():
            self._cmd_q.put(("stop", None))
            if t is not threading.current_thread():
                t.join(timeout=2.0)
        self._speaking = False
        self._output_level = 0.0

    def _run(self, ready: queue.Queue[str | None]) -> None:
        mm = _api().winmm
        fmt = _make_pcm_format()
        hwo = wintypes.HANDLE()
        rc = mm.waveOutOpen(ctypes.byref(hwo), WAVE_MAPPER, ctypes.byref(fmt), 0, 0, CALLBACK_NULL)
        if rc != MMSYSERR_NOERROR or not hwo.value:
            ready.put(f"Could not open Windows audio output (winmm error {rc}).")
            return
        ready.put(None)

        hdr_size = ctypes.sizeof(WAVEHDR)
        # Keep (c_char_array, WAVEHDR, rms) alive while winmm owns the buffer!
        active: list[tuple[Any, Any, float]] = []
        smoothed = 0.0

        def _reclaim() -> None:
            nonlocal active
            still: list[tuple[Any, Any, float]] = []
            for buf, hdr, rms in active:
                if hdr.dwFlags & WHDR_DONE:
                    mm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), hdr_size)
                else:
                    still.append((buf, hdr, rms))
            active = still

        try:
            while True:
                _reclaim()
                if not active:
                    self._speaking = False
                    smoothed = 0.0
                    self._output_level = 0.0
                else:
                    self._speaking = True
                    active_max = max(item[2] for item in active)
                    smoothed = max(active_max, smoothed * 0.85)
                    self._output_level = max(0.0, min(1.0, smoothed))

                try:
                    kind, payload = self._cmd_q.get(timeout=0.012)
                except queue.Empty:
                    continue

                if kind == "stop":
                    break
                if kind == "flush":
                    mm.waveOutReset(hwo)
                    for _buf, hdr, _rms in active:
                        mm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), hdr_size)
                    active.clear()
                    # Drop any queued play commands ahead of flush.
                    should_exit = False
                    while True:
                        try:
                            nk, _ = self._cmd_q.get_nowait()
                        except queue.Empty:
                            break
                        if nk == "stop":
                            should_exit = True
                            break
                    smoothed = 0.0
                    self._speaking = False
                    self._output_level = 0.0
                    if should_exit:
                        break
                    continue

                if kind == "play" and payload:
                    length = len(payload) - (len(payload) % 2)
                    if length < 2:
                        continue
                    chunk = payload[:length]
                    rms = pcm16_rms(chunk)
                    cbuf = ctypes.create_string_buffer(chunk, length)
                    hdr = WAVEHDR()
                    hdr.lpData = ctypes.addressof(cbuf)
                    hdr.dwBufferLength = length
                    hdr.dwBytesRecorded = 0
                    hdr.dwUser = 0
                    hdr.dwFlags = 0
                    hdr.dwLoops = 0
                    hdr.lpNext = None
                    hdr.reserved = 0
                    if mm.waveOutPrepareHeader(hwo, ctypes.byref(hdr), hdr_size) == MMSYSERR_NOERROR:
                        mm.waveOutWrite(hwo, ctypes.byref(hdr), hdr_size)
                        active.append((cbuf, hdr, rms))
                        self._speaking = True
                        active_max = max(item[2] for item in active)
                        smoothed = max(active_max, smoothed * 0.85)
                        self._output_level = max(0.0, min(1.0, smoothed))
        finally:
            mm.waveOutReset(hwo)
            for _buf, hdr, _rms in active:
                mm.waveOutUnprepareHeader(hwo, ctypes.byref(hdr), hdr_size)
            active.clear()
            mm.waveOutClose(hwo)
            self._speaking = False
            self._output_level = 0.0


class WinAudioEngine:
    """Bidirectional 24 kHz mono PCM16 audio engine with adaptive speaker echo barge-in."""

    def __init__(
        self,
        on_mic_chunk: Callable[[bytes], None] | None = None,
        on_barge_in: Callable[[], None] | None = None,
        *,
        barge_in_frames: int = 3,
        base_barge_in_floor: float = 0.055,
        echo_ratio: float = 0.65,
    ) -> None:
        self._user_on_mic_chunk = on_mic_chunk
        self._on_barge_in = on_barge_in
        self._barge_in_frames = max(1, int(barge_in_frames))
        self._base_floor = float(base_barge_in_floor)
        self._echo_ratio = float(echo_ratio)
        self._voiced_streak = 0
        self.speaker = SpeakerPlayer()
        self.mic = MicRecorder(on_chunk=self._handle_mic_chunk)

    def echo_threshold(self) -> float:
        """Current adaptive RMS threshold required to barge in over speaker playback."""
        if not self.speaker.is_speaking:
            return 0.015
        return max(self._base_floor, self.speaker.output_level * self._echo_ratio + 0.030)

    def _handle_mic_chunk(self, chunk: bytes) -> None:
        rms = self.mic.level
        if self.speaker.is_speaking:
            if rms >= self.echo_threshold():
                self._voiced_streak += 1
                if self._voiced_streak >= self._barge_in_frames:
                    self._voiced_streak = 0
                    self.speaker.flush()
                    if self._on_barge_in is not None:
                        try:
                            self._on_barge_in()
                        except Exception:
                            pass
            else:
                self._voiced_streak = 0
        else:
            self._voiced_streak = 0

        if self._user_on_mic_chunk is not None:
            self._user_on_mic_chunk(chunk)

    def start(self, *, start_mic: bool = True, start_speaker: bool = True) -> None:
        if start_speaker:
            self.speaker.start()
        if start_mic:
            self.mic.start()

    def stop(self) -> None:
        self.mic.stop()
        self.speaker.stop()
        self._voiced_streak = 0

    def play(self, pcm: bytes) -> None:
        self.speaker.play(pcm)

    def flush(self) -> None:
        self.speaker.flush()

    def set_muted(self, muted: bool) -> None:
        self.mic.set_muted(muted)

    @property
    def mic_level(self) -> float:
        return self.mic.level

    @property
    def output_level(self) -> float:
        return self.speaker.output_level

    @property
    def is_speaking(self) -> bool:
        return self.speaker.is_speaking


# ===========================================================================
# 6. WinShellWindow, SingleInstanceGuard, WinTrayHost & EscapeKillHook
# ===========================================================================

_SAVED_WIN_POS: dict[int, tuple[int, int]] = {}
_SAVED_POS_LOCK = threading.Lock()


def _window_dpi_scale(hwnd: int) -> float:
    if not IS_WIN or not hwnd:
        return 1.0
    fn = getattr(_api().user32, "GetDpiForWindow", None)
    if fn is None:
        return 1.0
    dpi = int(fn(hwnd))
    return (dpi / 96.0) if dpi > 0 else 1.0


def _primary_work_area() -> tuple[int, int, int, int]:
    if not IS_WIN:
        return (0, 0, 1920, 1040)
    u = _api().user32
    pt = wintypes.POINT(0, 0)
    mon = u.MonitorFromPoint(pt, MONITOR_DEFAULTTONEAREST)
    mi = MONITORINFO()
    mi.cbSize = ctypes.sizeof(MONITORINFO)
    if mon and u.GetMonitorInfoW(mon, ctypes.byref(mi)):
        return (int(mi.rcWork.left), int(mi.rcWork.top), int(mi.rcWork.right), int(mi.rcWork.bottom))
    return (0, 0, max(640, int(u.GetSystemMetrics(SM_CXSCREEN))), max(480, int(u.GetSystemMetrics(SM_CYSCREEN))))


def _apply_frameless_rgn(hwnd: int, phys_w: int, phys_h: int, top_px: int, side_px: int, radius_px: int) -> None:
    """Clip Chromium/Edge's internal --app titlebar AND outer DWM frame cleanly away,
    matching the exact HTML viewport edge-to-edge with zero ghost box behind it."""
    if not IS_WIN or not hwnd:
        return
    api = _api()
    gdi32 = api.gdi32
    u = api.user32
    if not getattr(gdi32, "_simmy_rgn_configured", False):
        gdi32.CreateRoundRectRgn.argtypes = [
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
            ctypes.c_int,
        ]
        gdi32.CreateRoundRectRgn.restype = ctypes.c_void_p
        u.SetWindowRgn.argtypes = [wintypes.HWND, ctypes.c_void_p, wintypes.BOOL]
        u.SetWindowRgn.restype = ctypes.c_int
        u.GetClientRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        u.GetClientRect.restype = wintypes.BOOL
        u.ClientToScreen.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.POINT)]
        u.ClientToScreen.restype = wintypes.BOOL
        gdi32._simmy_rgn_configured = True
    # Default fallback if we haven't received JS inner_h measurement yet:
    # Edge --app titlebar is ~32 logical px at 100%-200% DPI.
    wr = wintypes.RECT()
    cr = wintypes.RECT()
    pt = wintypes.POINT(0, 0)
    if (
        u.GetWindowRect(hwnd, ctypes.byref(wr))
        and u.GetClientRect(hwnd, ctypes.byref(cr))
        and u.ClientToScreen(hwnd, ctypes.byref(pt))
    ):
        cl_left = max(0, int(pt.x - wr.left))
        cl_top = max(0, int(pt.y - wr.top))
        cl_w = max(1, int(cr.right - cr.left))
        cl_h = max(1, int(cr.bottom - cr.top))
        # Edge's HTML viewport fills the bottom `phys_h` pixels of the client rect and
        # the full client width `cl_w`, with the internal --app titlebar at the top!
        # Anchoring bottom to `cl_top + cl_h` and top to `cl_top + max(0, cl_h - phys_h)`
        # hits pixel y=0 of .glass-shell with 1-pixel accuracy across EVERY DPI!
        if cl_h >= phys_h:
            top = cl_top + (cl_h - phys_h)
            bottom = cl_top + cl_h + 1
        else:
            top = max(cl_top, int(top_px))
            bottom = cl_top + cl_h + 1
        left = cl_left
        right = cl_left + min(cl_w, max(1, int(phys_w))) + 1
        if right - left < 120 or bottom - top < 36:
            left = max(0, int(side_px))
            top = max(0, int(top_px))
            right = left + max(1, int(phys_w)) + 1
            bottom = top + max(1, int(phys_h)) + 1
    else:
        left = max(0, int(side_px))
        top = max(0, int(top_px))
        right = left + max(1, int(phys_w)) + 1
        bottom = top + max(1, int(phys_h)) + 1
    diam = max(4, int(radius_px) * 2)
    rgn = gdi32.CreateRoundRectRgn(left, top, right, bottom, diam, diam)
    if rgn:
        if not u.SetWindowRgn(hwnd, rgn, True):
            gdi32.DeleteObject(rgn)


def style_glass_window(
    hwnd: int,
    dark: bool = True,
    width: int | None = None,
    height: int | None = None,
    x: int | None = None,
    y: int | None = None,
    exclude_capture: bool = True,
    *,
    exclude_from_capture: bool | None = None,
    topmost: bool = True,
    logical: bool = True,
    top_crop: int = 33,
    side_crop: int = 0,
) -> bool:
    """Strip native titlebar/frame and apply Windows 11 Acrylic rounded glass chrome."""
    if not IS_WIN or not hwnd:
        return False
    init_dpi()
    api = _api()
    u = api.user32

    style = WS_POPUP | WS_VISIBLE | WS_CLIPCHILDREN | WS_CLIPSIBLINGS
    api.SetWindowLongPtrW(hwnd, GWL_STYLE, style)

    ex = int(api.GetWindowLongPtrW(hwnd, GWL_EXSTYLE))
    ex &= ~(WS_EX_TOOLWINDOW | WS_EX_DLGMODALFRAME | WS_EX_CLIENTEDGE | WS_EX_WINDOWEDGE)
    ex |= WS_EX_APPWINDOW
    if topmost:
        ex |= WS_EX_TOPMOST
    else:
        ex &= ~WS_EX_TOPMOST
    api.SetWindowLongPtrW(hwnd, GWL_EXSTYLE, ex)

    if api.dwmapi is not None:
        dark_val = wintypes.BOOL(1 if dark else 0)
        api.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_USE_IMMERSIVE_DARK_MODE, ctypes.byref(dark_val), ctypes.sizeof(dark_val)
        )
        # Disable DWM non-client rendering, drop-shadow box, DWM corner override, border, and
        # Acrylic backdrop so NO ghost rectangle ever renders behind our exact SetWindowRgn shell!
        ncrp_val = wintypes.DWORD(DWMNCRP_DISABLED)
        api.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_NCRENDERING_POLICY, ctypes.byref(ncrp_val), ctypes.sizeof(ncrp_val)
        )
        corner_val = wintypes.DWORD(DWMWCP_DONOTROUND)
        api.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_WINDOW_CORNER_PREFERENCE, ctypes.byref(corner_val), ctypes.sizeof(corner_val)
        )
        backdrop_val = wintypes.DWORD(DWMSBT_NONE)
        api.dwmapi.DwmSetWindowAttribute(
            hwnd, DWMWA_SYSTEMBACKDROP_TYPE, ctypes.byref(backdrop_val), ctypes.sizeof(backdrop_val)
        )
        border_val = wintypes.DWORD(DWMWA_COLOR_NONE)
        api.dwmapi.DwmSetWindowAttribute(hwnd, DWMWA_BORDER_COLOR, ctypes.byref(border_val), ctypes.sizeof(border_val))

    do_exclude = exclude_capture if exclude_from_capture is None else bool(exclude_from_capture)
    u.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE if do_exclude else WDA_NONE)

    insert_after = wintypes.HWND(-1) if topmost else wintypes.HWND(-2)
    if width is None or height is None:
        return bool(
            u.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_FRAMECHANGED | SWP_SHOWWINDOW)
        )

    scale = _window_dpi_scale(hwnd) if logical else 1.0
    phys_w = max(1, round(width * scale))
    phys_h = max(1, round(height * scale))
    top_px = max(0, round(top_crop * scale)) if logical else max(0, int(top_crop))
    side_px = max(0, round((side_crop / 2.0) * scale)) if logical else max(0, int(side_crop // 2))
    outer_w = phys_w + side_px * 2
    outer_h = phys_h + top_px + side_px

    wl, wt, wr, _wb = _primary_work_area()
    pos_x = int(x) if x is not None else int(wl + (wr - wl - outer_w) // 2)
    pos_y = int(y) if y is not None else int(wt + round(18 * scale) - top_px)

    ok = bool(
        u.SetWindowPos(
            hwnd,
            insert_after,
            pos_x,
            pos_y,
            outer_w,
            outer_h,
            SWP_FRAMECHANGED | SWP_SHOWWINDOW,
        )
    )
    if top_px > 0 or side_px > 0:
        _apply_frameless_rgn(hwnd, phys_w, phys_h, top_px, side_px, round(14 * scale))
    with _SAVED_POS_LOCK:
        _SAVED_WIN_POS[hwnd] = (pos_x, pos_y)
    return ok


def resize_window(
    hwnd: int,
    width: int,
    height: int,
    *,
    x: int | None = None,
    y: int | None = None,
    logical: bool = True,
    top_crop: int = 33,
    side_crop: int = 0,
    radius: int = 14,
) -> bool:
    """Smoothly resize (and optionally reposition) a native window respecting DPI scaling & exact frameless crop."""
    if not IS_WIN or not hwnd:
        return False
    scale = _window_dpi_scale(hwnd) if logical else 1.0
    phys_w = max(1, round(width * scale))
    phys_h = max(1, round(height * scale))
    top_px = max(0, round(top_crop * scale)) if logical else max(0, int(top_crop))
    side_px = max(0, round((side_crop / 2.0) * scale)) if logical else max(0, int(side_crop // 2))
    outer_w = phys_w + side_px * 2
    outer_h = phys_h + top_px + side_px
    if x is not None and y is not None:
        ok = bool(
            _api().user32.SetWindowPos(hwnd, None, int(x), int(y), outer_w, outer_h, SWP_NOZORDER | SWP_NOACTIVATE)
        )
        if ok:
            with _SAVED_POS_LOCK:
                _SAVED_WIN_POS[hwnd] = (int(x), int(y))
    else:
        ok = bool(
            _api().user32.SetWindowPos(hwnd, None, 0, 0, outer_w, outer_h, SWP_NOMOVE | SWP_NOZORDER | SWP_NOACTIVATE)
        )
    if top_px > 0 or side_px > 0:
        _apply_frameless_rgn(hwnd, phys_w, phys_h, top_px, side_px, round(max(0, radius) * scale))
    return ok


def get_window_rect_phys(hwnd: int) -> tuple[int, int, int, int] | None:
    """Return physical `(left, top, width, height)` of `hwnd`."""
    if not IS_WIN or not hwnd:
        return None
    r = wintypes.RECT()
    if not _api().user32.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    return (int(r.left), int(r.top), max(1, int(r.right - r.left)), max(1, int(r.bottom - r.top)))


def get_work_area_logical(hwnd: int = 0) -> tuple[int, int, int, int]:
    """Return primary work area as `(left_phys, top_phys, width_logical, height_logical)`."""
    if not IS_WIN:
        return (0, 0, 1280, 720)
    wl, wt, wr, wb = _primary_work_area()
    scale = _window_dpi_scale(hwnd) if hwnd else 1.0
    return (int(wl), int(wt), max(320, round((wr - wl) / scale)), max(240, round((wb - wt) / scale)))


def move_window_by(hwnd: int, dx: int, dy: int) -> tuple[int, int] | None:
    """Move a window smoothly by physical `(dx, dy)` pixels."""
    if not IS_WIN or not hwnd:
        return None
    u = _api().user32
    r = wintypes.RECT()
    if not u.GetWindowRect(hwnd, ctypes.byref(r)):
        return None
    nx = int(r.left) + int(dx)
    ny = int(r.top) + int(dy)
    vl, vt, vw, vh = get_virtual_screen()
    w = max(1, int(r.right - r.left))
    nx = max(vl - w + 80, min(vl + vw - 80, nx))
    ny = max(vt - 80, min(vt + vh - 60, ny))
    if u.SetWindowPos(hwnd, None, nx, ny, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE):
        with _SAVED_POS_LOCK:
            _SAVED_WIN_POS[hwnd] = (nx, ny)
        return (nx, ny)
    return None


def minimize_window(hwnd: int) -> bool:
    """Minimize window cleanly to the Windows Taskbar."""
    if not IS_WIN or not hwnd:
        return False
    return bool(_api().user32.ShowWindow(hwnd, SW_MINIMIZE))


def set_window_topmost(hwnd: int, topmost: bool) -> bool:
    """Toggle Always-on-Top pinning without stealing focus or resizing."""
    if not IS_WIN or not hwnd:
        return False
    insert_after = wintypes.HWND(-1) if topmost else wintypes.HWND(-2)
    return bool(_api().user32.SetWindowPos(hwnd, insert_after, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE))


_ACTIVE_DRAG_LOCK = threading.Lock()
_ACTIVE_DRAG_GEN = 0


def begin_window_drag(
    hwnd: int,
    *,
    frameless: bool = False,
    on_done: Callable[[int, int], None] | None = None,
) -> bool:
    """Native 120 FPS Win32 GetCursorPos window drag — works reliably on frameless WebView2
    and Edge --app windows with zero DPI drift and zero Chromium HTCAPTION quirks."""
    global _ACTIVE_DRAG_GEN
    if not IS_WIN or not hwnd:
        return False
    u = _api().user32
    if not getattr(u, "_simmy_drag_configured", False):
        u.GetAsyncKeyState.argtypes = [ctypes.c_int]
        u.GetAsyncKeyState.restype = ctypes.c_short
        u._simmy_drag_configured = True

    start_pt = wintypes.POINT()
    start_rect = wintypes.RECT()
    if not u.GetCursorPos(ctypes.byref(start_pt)) or not u.GetWindowRect(hwnd, ctypes.byref(start_rect)):
        return False
    # If left mouse button is already released (e.g. click), don't spin a drag thread.
    if not (u.GetAsyncKeyState(0x01) & 0x8000):
        return False

    with _ACTIVE_DRAG_LOCK:
        _ACTIVE_DRAG_GEN += 1
        my_gen = _ACTIVE_DRAG_GEN

    sx, sy = int(start_pt.x), int(start_pt.y)
    wx0, wy0 = int(start_rect.left), int(start_rect.top)
    win_w = max(1, int(start_rect.right - start_rect.left))
    vl, vt, vw, vh = get_virtual_screen()
    min_y = vt if frameless else (vt - 80)

    def _drag_loop() -> None:
        last_x, last_y = wx0, wy0
        pt = wintypes.POINT()
        deadline = time.monotonic() + 30.0
        try:
            while time.monotonic() < deadline:
                if _ACTIVE_DRAG_GEN != my_gen:
                    return
                if not (u.GetAsyncKeyState(0x01) & 0x8000):
                    break
                if not u.IsWindow(hwnd):
                    return
                if u.GetCursorPos(ctypes.byref(pt)):
                    nx = wx0 + (int(pt.x) - sx)
                    ny = wy0 + (int(pt.y) - sy)
                    nx = max(vl - win_w + 80, min(vl + vw - 80, nx))
                    ny = max(min_y, min(vt + vh - 60, ny))
                    if nx != last_x or ny != last_y:
                        u.SetWindowPos(hwnd, None, nx, ny, 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)
                        last_x, last_y = nx, ny
                        with _SAVED_POS_LOCK:
                            _SAVED_WIN_POS[hwnd] = (nx, ny)
                time.sleep(0.008)  # ~120 FPS
        finally:
            if on_done is not None and (last_x != wx0 or last_y != wy0):
                try:
                    on_done(last_x, last_y)
                except Exception:
                    pass

    t = threading.Thread(target=_drag_loop, name="simmy-win-drag", daemon=True)
    t.start()
    return True


def foreground_hwnd() -> int:
    if not IS_WIN:
        return 0
    return int(_api().user32.GetForegroundWindow() or 0)


def restore_foreground(hwnd: int) -> bool:
    if not IS_WIN or not hwnd:
        return False
    return _focus_hwnd(int(hwnd))


def is_window_visible(hwnd: int) -> bool:
    if not IS_WIN or not hwnd:
        return False
    u = _api().user32
    if not u.IsWindowVisible(hwnd):
        return False
    rect = wintypes.RECT()
    if u.GetWindowRect(hwnd, ctypes.byref(rect)):
        return rect.left > -10_000 and rect.top > -10_000
    return True


def show_window(hwnd: int, focus: bool = True) -> None:
    if not IS_WIN or not hwnd:
        return
    u = _api().user32
    with _SAVED_POS_LOCK:
        saved = _SAVED_WIN_POS.get(hwnd)
    rect = wintypes.RECT()
    offscreen = bool(u.GetWindowRect(hwnd, ctypes.byref(rect))) and (rect.left <= -10_000 or rect.top <= -10_000)
    if offscreen and saved is not None:
        flags = SWP_NOSIZE if focus else (SWP_NOSIZE | SWP_NOACTIVATE)
        u.SetWindowPos(hwnd, wintypes.HWND(-1), saved[0], saved[1], 0, 0, flags)
    else:
        flags = (SWP_NOMOVE | SWP_NOSIZE) if focus else (SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
        u.SetWindowPos(hwnd, wintypes.HWND(-1), 0, 0, 0, 0, flags)
    if focus:
        u.ShowWindow(hwnd, SW_SHOW)
        u.ShowWindow(hwnd, SW_RESTORE)
        u.SetForegroundWindow(hwnd)
    else:
        u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)


def hide_window(hwnd: int) -> None:
    if not IS_WIN or not hwnd:
        return
    u = _api().user32
    rect = wintypes.RECT()
    if u.GetWindowRect(hwnd, ctypes.byref(rect)) and rect.left > -10_000 and rect.top > -10_000:
        with _SAVED_POS_LOCK:
            _SAVED_WIN_POS[hwnd] = (int(rect.left), int(rect.top))
    u.ShowWindow(hwnd, SW_HIDE)


class WinShellWindow:
    """Object-oriented wrapper around Simmy's floating native glass HWND."""

    def __init__(self, hwnd: int) -> None:
        self.hwnd = int(hwnd)

    def style_glass(
        self,
        dark: bool = True,
        width: int = 560,
        height: int = 64,
        x: int | None = None,
        y: int | None = None,
        exclude_capture: bool = True,
    ) -> bool:
        return style_glass_window(
            self.hwnd, dark=dark, width=width, height=height, x=x, y=y, exclude_capture=exclude_capture
        )

    def resize(self, width: int, height: int, *, logical: bool = True) -> bool:
        return resize_window(self.hwnd, width, height, logical=logical)

    def begin_drag(self) -> bool:
        return begin_window_drag(self.hwnd)

    def show(self, focus: bool = True) -> None:
        show_window(self.hwnd, focus=focus)

    def hide(self) -> None:
        hide_window(self.hwnd)

    def is_visible(self) -> bool:
        return is_window_visible(self.hwnd)


class SingleInstanceGuard:
    """Named Windows mutex preventing duplicate Simmy instances and waking the running one."""

    def __init__(
        self,
        name: str = "Local\\SimmyGlassHost_v1",
        *,
        wake_msg_name: str = WAKE_MESSAGE_NAME,
        tray_class_name: str = TRAY_CLASS_NAME,
    ) -> None:
        self.name = name
        self.acquired = True
        self._handle: int | None = None
        if not IS_WIN:
            return
        api = _api()
        handle = api.kernel32.CreateMutexW(None, True, name)
        last_err = ctypes.get_last_error()
        if not handle:
            self.acquired = False
            return
        if last_err == ERROR_ALREADY_EXISTS:
            api.kernel32.CloseHandle(handle)
            self.acquired = False
            msg = api.user32.RegisterWindowMessageW(wake_msg_name)
            existing = api.user32.FindWindowW(tray_class_name, None)
            if existing and msg:
                api.user32.PostMessageW(existing, msg, 0, 0)
            return
        self._handle = int(handle)
        self.acquired = True

    @property
    def already_running(self) -> bool:
        return not self.acquired

    def acquire(self) -> bool:
        return self.acquired

    def release(self) -> None:
        h = self._handle
        self._handle = None
        if h and IS_WIN:
            _api().kernel32.CloseHandle(h)

    close = release

    def __enter__(self) -> "SingleInstanceGuard":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.release()

    def __del__(self) -> None:
        try:
            self.release()
        except Exception:
            pass


def parse_hotkey(spec: str) -> tuple[int, int, str]:
    """Parse a human shortcut spec like `'Ctrl+Shift+Space'` into `(modifiers, vk, normalized)`."""
    mods = MOD_NOREPEAT
    mod_names: list[str] = []
    vk_info: tuple[int, str] | None = None

    for raw in (spec or "").split("+"):
        tok = raw.strip()
        if not tok:
            continue
        low = tok.lower()
        if low in {"ctrl", "control"}:
            if not (mods & MOD_CONTROL):
                mods |= MOD_CONTROL
                mod_names.append("Ctrl")
        elif low == "shift":
            if not (mods & MOD_SHIFT):
                mods |= MOD_SHIFT
                mod_names.append("Shift")
        elif low in {"alt", "option"}:
            if not (mods & MOD_ALT):
                mods |= MOD_ALT
                mod_names.append("Alt")
        elif low in {"win", "super", "cmd"}:
            if not (mods & MOD_WIN):
                mods |= MOD_WIN
                mod_names.append("Win")
        elif low == "space":
            vk_info = (0x20, "Space")
        elif low == "tab":
            vk_info = (0x09, "Tab")
        elif low in {"enter", "return"}:
            vk_info = (0x0D, "Enter")
        elif low in {"slash", "/"}:
            vk_info = (0xBF, "/")
        elif low in {"grave", "`"}:
            vk_info = (0xC0, "`")
        elif low.startswith("f") and low[1:].isdigit() and 1 <= int(low[1:]) <= 12:
            n = int(low[1:])
            vk_info = (0x70 + n - 1, f"F{n}")
        elif len(low) == 1 and low.isascii() and low.isalnum():
            ch = low.upper()
            vk_info = (ord(ch), ch)
        else:
            raise ValueError(f"Unsupported shortcut key {raw!r}")

    if not mod_names:
        raise ValueError("Global shortcut must include at least one modifier (Ctrl, Alt, Shift, or Win).")
    if vk_info is None:
        raise ValueError("Global shortcut needs a main key (e.g. Space, K, F9).")
    return mods, vk_info[0], "+".join([*mod_names, vk_info[1]])


def _create_fallback_simmy_hicon() -> int:
    """Synthesize a crisp 32x32 monochrome obsidian Simmy HICON via win_wic + GDI."""
    if not IS_WIN:
        return 0
    try:
        from .win_wic import RawImage

        size = 32
        img = RawImage.new("RGBA", (size, size), (0, 0, 0, 0))
        img.fill_rect(2, 2, size - 3, size - 3, (16, 16, 18, 255))
        img.draw_rect(1, 1, size - 2, size - 2, (245, 245, 247, 235), width=2, radius=9)
        # Eyes + smile
        img.fill_rect(9, 10, 13, 18, (248, 248, 250, 255))
        img.fill_rect(19, 10, 23, 18, (248, 248, 250, 255))
        img.draw_line(12, 22, 16, 24, (248, 248, 250, 240), width=2)
        img.draw_line(16, 24, 20, 22, (248, 248, 250, 240), width=2)
        bgra = img.to_premultiplied_bgra()

        api = _api()
        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = size
        bi.bmiHeader.biHeight = -size
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = BI_RGB

        hdc = api.gdi32.CreateCompatibleDC(None)
        bits = ctypes.c_void_p()
        color_bmp = api.gdi32.CreateDIBSection(hdc, ctypes.byref(bi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not color_bmp or not bits.value:
            api.gdi32.DeleteDC(hdc)
            return 0
        ctypes.memmove(bits.value, bgra, len(bgra))
        mask_bits = ctypes.c_void_p()
        mask_bmp = api.gdi32.CreateDIBSection(hdc, ctypes.byref(bi), DIB_RGB_COLORS, ctypes.byref(mask_bits), None, 0)
        info = ICONINFO(True, 0, 0, mask_bmp, color_bmp)
        hicon = int(api.user32.CreateIconIndirect(ctypes.byref(info)) or 0)
        api.gdi32.DeleteObject(color_bmp)
        if mask_bmp:
            api.gdi32.DeleteObject(mask_bmp)
        api.gdi32.DeleteDC(hdc)
        return hicon
    except Exception:
        return 0


_NATIVE_WM_NCDESTROY = 0x0082
_NATIVE_WNDPROC_LOCK = threading.Lock()
_NATIVE_HWND_HANDLERS: dict[int, Callable[[int, int, int, int], int]] = {}
_NATIVE_REGISTERED_CLASSES: set[str] = set()
_NATIVE_IMMORTAL_WNDPROC: Any = None


def _ensure_native_window_class(u: Any, hinst: Any, cls_name: str) -> Any:
    """Register ``cls_name`` once with a process-immortal WNDPROC dispatcher."""
    global _NATIVE_IMMORTAL_WNDPROC
    with _NATIVE_WNDPROC_LOCK:
        if _NATIVE_IMMORTAL_WNDPROC is None:

            def _dispatch(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
                hwnd_int = int(hwnd or 0)
                with _NATIVE_WNDPROC_LOCK:
                    fn = _NATIVE_HWND_HANDLERS.get(hwnd_int)
                if fn is not None:
                    try:
                        res = int(fn(hwnd_int, msg, wparam, lparam))
                        if msg == _NATIVE_WM_NCDESTROY:
                            with _NATIVE_WNDPROC_LOCK:
                                _NATIVE_HWND_HANDLERS.pop(hwnd_int, None)
                        return res
                    except Exception:
                        pass
                if msg == _NATIVE_WM_NCDESTROY:
                    with _NATIVE_WNDPROC_LOCK:
                        _NATIVE_HWND_HANDLERS.pop(hwnd_int, None)
                return int(u.DefWindowProcW(hwnd, msg, wparam, lparam))

            _NATIVE_IMMORTAL_WNDPROC = WNDPROC(_dispatch)

        if cls_name not in _NATIVE_REGISTERED_CLASSES:
            wc = WNDCLASSW()
            wc.lpfnWndProc = _NATIVE_IMMORTAL_WNDPROC
            wc.hInstance = hinst
            wc.lpszClassName = cls_name
            u.RegisterClassW(ctypes.byref(wc))
            _NATIVE_REGISTERED_CLASSES.add(cls_name)
        return _NATIVE_IMMORTAL_WNDPROC


class WinTrayHost:
    """Native Windows system-tray icon, context menu, global hotkey & single-instance wake host."""

    _HOTKEY_ID = 1
    _HOTKEY_UNDO_ID = 2
    _HOTKEY_SELECTION_ID = 3
    _HOTKEY_DICTATE_ID = 4
    _WM_TRAY_ICON = WM_APP + 1
    _WM_REBIND_HOTKEY = WM_APP + 2
    _MENU_TOGGLE = 1001
    _MENU_VOICE = 1002
    _MENU_SETTINGS = 1003
    _MENU_QUIT = 1004

    def __init__(
        self,
        hotkey_spec: str = "Ctrl+Shift+Space",
        icon_path: str | Path | None = None,
        on_event: Callable[..., None] | None = None,
        *,
        hotkey: str | None = None,
        on_toggle: Callable[[], None] | None = None,
        on_show: Callable[[], None] | None = None,
        on_voice: Callable[[], None] | None = None,
        on_settings: Callable[[], None] | None = None,
        on_clear_overlays: Callable[[], None] | None = None,
        on_stop: Callable[[], None] | None = None,
        on_quit: Callable[[], None] | None = None,
        on_hotkey: Callable[[], None] | None = None,
        on_undo: Callable[[], None] | None = None,
        on_selection_action: Callable[[], None] | None = None,
        on_dictation: Callable[[], None] | None = None,
        auto_start: bool = True,
    ) -> None:
        self._hotkey_spec = hotkey or hotkey_spec
        self._icon_path = Path(icon_path) if icon_path is not None else None
        self._on_event = on_event
        self._on_event_arity = self._detect_arity(on_event)
        self._named_cbs: dict[str, Callable[[], None] | None] = {
            "toggle": on_toggle or on_hotkey,
            "wake": on_show or on_toggle,
            "toggle_voice": on_voice,
            "settings": on_settings,
            "clear_overlays": on_clear_overlays,
            "stop": on_stop,
            "quit": on_quit,
            "undo_last": on_undo,
            "selection_action": on_selection_action,
            "toggle_dictation": on_dictation,
        }
        self._hwnd = 0
        self._wake_msg = 0
        self._pending_hotkey: str | None = None
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._wndproc_ref: Any = None  # prevent GC of Win32 callback!
        if auto_start and IS_WIN:
            self.start()

    @staticmethod
    def _detect_arity(cb: Callable[..., None] | None) -> int:
        if cb is None:
            return 0
        try:
            params = [
                p
                for p in inspect.signature(cb).parameters.values()
                if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
            ]
            return 2 if len(params) >= 2 else 1
        except (TypeError, ValueError):
            return 1

    def _emit(self, kind: str, **payload: Any) -> None:
        named = self._named_cbs.get(kind)
        if named is not None:
            try:
                named()
            except Exception:
                pass
        cb = self._on_event
        if cb is None:
            return
        try:
            if self._on_event_arity >= 2:
                cb(kind, payload)
            else:
                cb({"type": kind, **payload})
        except Exception:
            pass

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def start(self) -> None:
        if not IS_WIN:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ready: queue.Queue[tuple[int, str | None]] = queue.Queue(maxsize=1)
            t = threading.Thread(target=self._run, args=(ready,), name="simmy-tray-host", daemon=True)
            t.start()
            self._thread = t
        try:
            hwnd, err = ready.get(timeout=3.0)
        except queue.Empty:
            raise RuntimeError("Timed out starting Windows tray host") from None
        if err is not None:
            raise RuntimeError(err)
        self._hwnd = hwnd

    def set_hotkey(self, spec: str) -> None:
        """Re-register the global hotkey live."""
        with self._lock:
            self._pending_hotkey = spec
            self._hotkey_spec = spec
            hwnd = self._hwnd
        if IS_WIN and hwnd:
            _api().user32.PostMessageW(hwnd, self._WM_REBIND_HOTKEY, 0, 0)

    def stop(self) -> None:
        with self._lock:
            hwnd = self._hwnd
            t = self._thread
            self._hwnd = 0
            self._thread = None
        if IS_WIN and hwnd:
            _api().user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _bind_hotkey(self, hwnd: int, spec: str) -> None:
        u = _api().user32
        u.UnregisterHotKey(hwnd, self._HOTKEY_ID)
        try:
            mods, vk, norm = parse_hotkey(spec)
        except ValueError as exc:
            self._emit("hotkey_conflict", spec=spec, reason=str(exc))
            return
        if u.RegisterHotKey(hwnd, self._HOTKEY_ID, mods, vk):
            self._emit("hotkey_registered", spec=norm)
        else:
            err = ctypes.get_last_error()
            self._emit("hotkey_conflict", spec=norm, reason=f"Shortcut already in use (Win32 error {err})")

    def _bind_optional_hotkeys(self, hwnd: int) -> dict[int, bool]:
        """Register optional global hotkeys (Ctrl+Alt+Z undo, Ctrl+Alt+A selection, Ctrl+Alt+D dictate).

        Silently tolerates RegisterHotKey returning False when another app owns them.
        """
        u = _api().user32
        mods = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT
        results: dict[int, bool] = {}
        for hk_id, vk in (
            (self._HOTKEY_UNDO_ID, ord("Z")),
            (self._HOTKEY_SELECTION_ID, ord("A")),
            (self._HOTKEY_DICTATE_ID, ord("D")),
        ):
            try:
                u.UnregisterHotKey(hwnd, hk_id)
                results[hk_id] = bool(u.RegisterHotKey(hwnd, hk_id, mods, vk))
            except Exception:
                results[hk_id] = False
        return results

    def _unbind_all_hotkeys(self, hwnd: int) -> None:
        """Unregister primary and optional global hotkeys cleanly during teardown."""
        u = _api().user32
        for hk_id in (
            self._HOTKEY_ID,
            self._HOTKEY_UNDO_ID,
            self._HOTKEY_SELECTION_ID,
            self._HOTKEY_DICTATE_ID,
        ):
            try:
                u.UnregisterHotKey(hwnd, hk_id)
            except Exception:
                pass

    def _dispatch_hotkey(self, hk_id: int) -> bool:
        """Dispatch a WM_HOTKEY identifier to its corresponding tray event."""
        if hk_id == self._HOTKEY_ID:
            self._emit("toggle", prev_foreground=foreground_hwnd())
            return True
        if hk_id == self._HOTKEY_UNDO_ID:
            self._emit("undo_last", prev_foreground=foreground_hwnd())
            return True
        if hk_id == self._HOTKEY_SELECTION_ID:
            self._emit("selection_action", prev_foreground=foreground_hwnd())
            return True
        if hk_id == self._HOTKEY_DICTATE_ID:
            self._emit("toggle_dictation", prev_foreground=foreground_hwnd())
            return True
        return False

    def _load_icon(self) -> int:
        u = _api().user32
        if self._icon_path is not None and self._icon_path.is_file():
            h = int(
                u.LoadImageW(
                    None,
                    str(self._icon_path),
                    IMAGE_ICON,
                    32,
                    32,
                    LR_LOADFROMFILE | LR_DEFAULTSIZE,
                )
                or 0
            )
            if h:
                return h
        return _create_fallback_simmy_hicon()

    def _show_menu(self, hwnd: int) -> None:
        u = _api().user32
        menu = u.CreatePopupMenu()
        if not menu:
            return
        try:
            u.AppendMenuW(menu, MF_STRING, self._MENU_TOGGLE, "Open / Hide Simmy")
            u.AppendMenuW(menu, MF_STRING, self._MENU_VOICE, "Toggle Voice")
            u.AppendMenuW(menu, MF_STRING, self._MENU_SETTINGS, "Settings")
            u.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            u.AppendMenuW(menu, MF_STRING, self._MENU_QUIT, "Quit Simmy")
            pt = wintypes.POINT()
            u.GetCursorPos(ctypes.byref(pt))
            u.SetForegroundWindow(hwnd)
            u.TrackPopupMenu(menu, TPM_LEFTALIGN | TPM_BOTTOMALIGN | TPM_RIGHTBUTTON, pt.x, pt.y, 0, hwnd, None)
            u.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            u.DestroyMenu(menu)

    def _run(self, ready: queue.Queue[tuple[int, str | None]]) -> None:
        api = _api()
        u = api.user32
        k = api.kernel32
        sh = api.shell32

        self._wake_msg = int(u.RegisterWindowMessageW(WAKE_MESSAGE_NAME))
        hinst = k.GetModuleHandleW(None)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            try:
                if self._wake_msg and msg == self._wake_msg:
                    self._emit("wake", prev_foreground=foreground_hwnd(), force_show=True)
                    return 0
                if msg == WM_HOTKEY and self._dispatch_hotkey(int(wparam) & 0xFFFF):
                    return 0
                if msg == self._WM_TRAY_ICON:
                    mouse_msg = int(lparam) & 0xFFFF
                    if mouse_msg == WM_LBUTTONUP:
                        self._emit("toggle", prev_foreground=foreground_hwnd())
                    elif mouse_msg == WM_RBUTTONUP:
                        self._show_menu(hwnd)
                    return 0
                if msg == self._WM_REBIND_HOTKEY:
                    with self._lock:
                        spec = self._pending_hotkey
                        self._pending_hotkey = None
                    if spec:
                        self._bind_hotkey(hwnd, spec)
                    return 0
                if msg == WM_COMMAND:
                    cmd_id = int(wparam) & 0xFFFF
                    if cmd_id == self._MENU_TOGGLE:
                        self._emit("toggle", prev_foreground=foreground_hwnd())
                    elif cmd_id == self._MENU_VOICE:
                        self._emit("toggle_voice")
                    elif cmd_id == self._MENU_SETTINGS:
                        self._emit("settings", prev_foreground=foreground_hwnd())
                    elif cmd_id == self._MENU_QUIT:
                        self._emit("quit")
                    return 0
                if msg == WM_CLOSE:
                    u.DestroyWindow(hwnd)
                    return 0
                if msg == WM_DESTROY:
                    self._unbind_all_hotkeys(hwnd)
                    u.PostQuitMessage(0)
                    return 0
            except Exception:
                pass
            return int(u.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = _ensure_native_window_class(u, hinst, TRAY_CLASS_NAME)

        hwnd = int(
            u.CreateWindowExW(
                0,
                TRAY_CLASS_NAME,
                "SimmyTray",
                WS_OVERLAPPED,
                0,
                0,
                0,
                0,
                None,
                None,
                hinst,
                None,
            )
            or 0
        )
        if not hwnd:
            ready.put((0, f"Failed to create tray host window (Win32 error {ctypes.get_last_error()})"))
            return
        with _NATIVE_WNDPROC_LOCK:
            _NATIVE_HWND_HANDLERS[hwnd] = _wndproc

        hicon = self._load_icon()
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = hwnd
        nid.uID = 1
        nid.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
        nid.uCallbackMessage = self._WM_TRAY_ICON
        nid.hIcon = hicon
        nid.szTip = f"Simmy — {self._hotkey_spec}"[:127]
        sh.Shell_NotifyIconW(NIM_ADD, ctypes.byref(nid))

        self._bind_hotkey(hwnd, self._hotkey_spec)
        self._bind_optional_hotkeys(hwnd)
        ready.put((hwnd, None))

        msg = wintypes.MSG()
        try:
            while True:
                ret = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        finally:
            self._unbind_all_hotkeys(hwnd)
            sh.Shell_NotifyIconW(NIM_DELETE, ctypes.byref(nid))
            if hicon:
                u.DestroyIcon(hicon)
            with _NATIVE_WNDPROC_LOCK:
                _NATIVE_HWND_HANDLERS.pop(hwnd, None)


class EscapeKillHook:
    """Low-level `WH_KEYBOARD_LL` hook detecting Escape pressed twice within 1.0 s.

    Ignores Simmy's own injected events carrying `EVENT_TAG` in `dwExtraInfo`.
    """

    def __init__(self, on_kill: Callable[[], None], window_s: float = 1.0, *, auto_start: bool = True) -> None:
        self._on_kill = on_kill
        self._window_s = float(window_s)
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._hook_ref: Any = None
        self._lock = threading.Lock()
        if auto_start and IS_WIN:
            self.start()

    def start(self) -> None:
        if not IS_WIN:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ready: queue.Queue[str | None] = queue.Queue(maxsize=1)
            t = threading.Thread(target=self._run, args=(ready,), name="simmy-esc-kill", daemon=True)
            t.start()
            self._thread = t
        try:
            err = ready.get(timeout=2.0)
            if err is not None:
                raise RuntimeError(err)
        except queue.Empty:
            pass

    def stop(self) -> None:
        with self._lock:
            tid = self._thread_id
            t = self._thread
            self._thread_id = None
            self._thread = None
        if IS_WIN and tid:
            _api().user32.PostThreadMessageW(int(tid), WM_QUIT, 0, 0)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _run(self, ready: queue.Queue[str | None]) -> None:
        api = _api()
        u = api.user32
        k = api.kernel32

        msg = wintypes.MSG()
        # Ensure this thread has a Win32 message queue before PostThreadMessageW can arrive.
        u.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)

        last_esc_ts = 0.0
        esc_is_down = False

        def _kb_proc(n_code: int, wparam: int, lparam: int) -> int:
            nonlocal last_esc_ts, esc_is_down
            if n_code >= 0:
                try:
                    info = KBDLLHOOKSTRUCT.from_address(int(lparam))
                    if int(info.dwExtraInfo) != EVENT_TAG and int(info.vkCode) == VK_ESCAPE:
                        wp = int(wparam)
                        if wp in (WM_KEYDOWN, WM_SYSKEYDOWN):
                            if not esc_is_down:
                                esc_is_down = True
                                now = time.monotonic()
                                if last_esc_ts > 0.0 and (now - last_esc_ts) <= self._window_s:
                                    last_esc_ts = 0.0
                                    threading.Thread(target=self._invoke_kill, daemon=True).start()
                                else:
                                    last_esc_ts = now
                        elif wp in (WM_KEYUP, WM_SYSKEYUP):
                            esc_is_down = False
                except Exception:
                    pass
            return int(u.CallNextHookEx(None, n_code, wparam, lparam))

        self._hook_ref = HOOKPROC(_kb_proc)
        hmod = k.GetModuleHandleW(None)
        hook = u.SetWindowsHookExW(WH_KEYBOARD_LL, self._hook_ref, hmod, 0)
        if not hook:
            ready.put(f"SetWindowsHookExW failed (Win32 error {ctypes.get_last_error()})")
            return
        self._thread_id = int(k.GetCurrentThreadId())
        ready.put(None)
        try:
            while True:
                ret = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
        finally:
            u.UnhookWindowsHookEx(hook)
            self._thread_id = None

    def _invoke_kill(self) -> None:
        try:
            self._on_kill()
        except Exception:
            pass


# ===========================================================================
# 7. WinOverlayHost (Transparent Click-Through Overlay + 24x24 Simmy Bot Badge)
# ===========================================================================

_NAMED_COLORS: dict[str, tuple[int, int, int, int]] = {
    "red": (239, 68, 68, 240),
    "orange": (249, 115, 22, 240),
    "yellow": (250, 204, 21, 240),
    "green": (34, 197, 94, 240),
    "mint": (52, 211, 153, 240),
    "teal": (20, 184, 166, 240),
    "cyan": (6, 182, 212, 240),
    "blue": (59, 130, 246, 240),
    "indigo": (99, 102, 241, 240),
    "purple": (168, 85, 247, 240),
    "pink": (236, 72, 153, 240),
    "brown": (180, 120, 72, 240),
    "gray": (156, 163, 175, 240),
    "white": (245, 245, 247, 238),
    "black": (16, 16, 18, 240),
}

_OBSIDIAN_FILL = (16, 16, 18, 232)
_OBSIDIAN_OUTLINE = (16, 16, 18, 200)
_MONO_WHITE = (245, 245, 247, 238)
_OBSIDIAN_TEXT = (16, 16, 18, 255)


def parse_overlay_color(spec: str | None) -> tuple[int, int, int, int]:
    """Parse a named draw color or `#RRGGBB[AA]` into `(R, G, B, A)`."""
    if not spec:
        return _MONO_WHITE
    low = spec.strip().lower()
    if low in _NAMED_COLORS:
        return _NAMED_COLORS[low]
    if low.startswith("#") and len(low) in (7, 9):
        try:
            r = int(low[1:3], 16)
            g = int(low[3:5], 16)
            b = int(low[5:7], 16)
            a = int(low[7:9], 16) if len(low) == 9 else 240
            return (r, g, b, max(0x40, a))
        except ValueError:
            pass
    return _MONO_WHITE


def _is_light_rgba(rgba: tuple[int, int, int, int]) -> bool:
    return (rgba[0] * 299 + rgba[1] * 587 + rgba[2] * 114) // 1000 >= 165


@dataclass
class _OverlayItem:
    kind: str  # box, circle, ellipse, line, arrow, stroke, step, point, action_bot, label, card, answer
    data: dict[str, Any]
    color: tuple[int, int, int, int] = _MONO_WHITE
    width: int = 3
    label: str = ""
    item_id: str | None = None
    keep: bool = False
    expires_at: float | None = None


class WinOverlayHost:
    """Transparent, click-through, capture-excluded Win32 desktop overlay rendered via win_wic."""

    _WM_OVERLAY_UPDATE = WM_APP + 10
    _TIMER_EXPIRE = 1
    _MAX_OVERLAYS = 24
    _MAX_KEPT = 8

    def __init__(self, *, auto_start: bool = True) -> None:
        self._items: list[_OverlayItem] = []
        self._lock = threading.Lock()
        self._paused = False
        self._hwnd = 0
        self._visible = False
        self._vrect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._thread: threading.Thread | None = None
        self._wndproc_ref: Any = None
        if auto_start and IS_WIN:
            self.start()

    @property
    def hwnd(self) -> int:
        return self._hwnd

    def set_paused(self, paused: bool) -> None:
        self._paused = bool(paused)
        if self._paused:
            self.clear()

    def is_paused(self) -> bool:
        return self._paused

    def start(self) -> None:
        if not IS_WIN:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            ready: queue.Queue[tuple[int, str | None]] = queue.Queue(maxsize=1)
            t = threading.Thread(target=self._run, args=(ready,), name="simmy-overlay", daemon=True)
            t.start()
            self._thread = t
        try:
            hwnd, err = ready.get(timeout=3.0)
        except queue.Empty:
            raise RuntimeError("Timed out starting Windows overlay window") from None
        if err is not None:
            raise RuntimeError(err)
        self._hwnd = hwnd

    def stop(self) -> None:
        with self._lock:
            hwnd = self._hwnd
            t = self._thread
            self._hwnd = 0
            self._thread = None
            self._items.clear()
        if IS_WIN and hwnd:
            _api().user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=2.0)

    def _poke(self) -> None:
        hwnd = self._hwnd
        if IS_WIN and hwnd:
            _api().user32.PostMessageW(hwnd, self._WM_OVERLAY_UPDATE, 0, 0)

    def _add_item_locked(self, item: _OverlayItem) -> None:
        if item.item_id:
            self._items = [it for it in self._items if it.item_id != item.item_id]
        if item.keep:
            kept_idx = [i for i, it in enumerate(self._items) if it.keep]
            if len(kept_idx) >= self._MAX_KEPT:
                self._items.pop(kept_idx[0])
        while len(self._items) >= self._MAX_OVERLAYS:
            ephemeral = next((i for i, it in enumerate(self._items) if not it.keep), 0)
            self._items.pop(ephemeral)
        self._items.append(item)

    def _expire_locked(self, now: float | None = None) -> bool:
        t = time.monotonic() if now is None else now
        before = len(self._items)
        self._items = [it for it in self._items if it.expires_at is None or it.expires_at > t]
        return len(self._items) != before

    def active_count(self) -> int:
        with self._lock:
            self._expire_locked()
            return len(self._items)

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
        self._poke()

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
        """Show the floating 24x24 matte obsidian monochrome Simmy Bot cursor badge."""
        if self._paused:
            return
        sx, sy = float(x), float(y)
        if frame_w and frame_h and display_rect is not None:
            sx, sy = frame_to_screen(sx, sy, frame_w, frame_h, display_rect)
        ttl = max(300, int(ttl_ms))
        item = _OverlayItem(
            kind="action_bot",
            data={"x": sx, "y": sy},
            color=_MONO_WHITE,
            width=2,
            label=(label or "").strip()[:120],
            item_id="_simmy_action",
            keep=False,
            expires_at=time.monotonic() + ttl / 1000.0,
        )
        with self._lock:
            self._add_item_locked(item)
        self._poke()

    def apply_draw_line(
        self,
        raw_line: str,
        frame_w: int,
        frame_h: int,
        display_rect: tuple[int, int, int, int],
        ttl_ms: int = 5000,
    ) -> tuple[bool, str | None]:
        """Parse and apply one draw/point line onto the transparent desktop overlay."""
        parsed = _commands.parse_line(raw_line, width=frame_w, height=frame_h)
        if parsed is None:
            return True, None
        if isinstance(parsed, _commands.Rejected):
            return False, f"bad_command: {parsed.reason}"

        verb = _draw.base_verb(parsed.verb)
        a = parsed.args

        if verb == "clear":
            self.clear()
            return True, None

        if self._paused and verb != "erase":
            return False, "draw_paused"

        def _pt(fx: float, fy: float) -> tuple[float, float]:
            return frame_to_screen(fx, fy, frame_w, frame_h, display_rect)

        def _scale_wh(fw_px: float, fh_px: float) -> tuple[float, float]:
            _, _, phys_w, phys_h = display_rect
            return fw_px * phys_w / max(1, frame_w), fh_px * phys_h / max(1, frame_h)

        if verb == "erase":
            with self._lock:
                if "id" in a:
                    target_id = str(a["id"])
                    self._items = [it for it in self._items if it.item_id != target_id]
                elif "w" in a:
                    ex, ey = _pt(a["x"], a["y"])
                    ew, eh = _scale_wh(a["w"], a["h"])
                    self._items = [it for it in self._items if not self._item_in_rect(it, ex, ey, ew, eh)]
            self._poke()
            return True, None

        col = parse_overlay_color(a.get("color"))
        width = int(a.get("width", 14 if verb == "marker" else 3))
        keep = bool(a.get("keep", False))
        item_id = a.get("id")
        expires_at = None if keep else (time.monotonic() + max(400, int(ttl_ms)) / 1000.0)
        label = str(a.get("label", "") or "")

        item: _OverlayItem | None = None

        if verb in ("box", "highlight"):
            sx, sy = _pt(a["x"], a["y"])
            sw, sh = _scale_wh(a["w"], a["h"])
            item = _OverlayItem("box", {"rect": (sx, sy, sw, sh)}, col, width, label, item_id, keep, expires_at)
        elif verb == "ellipse":
            sx, sy = _pt(a["x"], a["y"])
            sw, sh = _scale_wh(a["w"], a["h"])
            item = _OverlayItem("ellipse", {"rect": (sx, sy, sw, sh)}, col, width, label, item_id, keep, expires_at)
        elif verb == "circle":
            sx, sy = _pt(a["x"], a["y"])
            rw, rh = _scale_wh(a["r"], a["r"])
            r = (rw + rh) * 0.5
            item = _OverlayItem("circle", {"cx": sx, "cy": sy, "r": r}, col, width, label, item_id, keep, expires_at)
        elif verb == "line":
            x1, y1 = _pt(a["x1"], a["y1"])
            x2, y2 = _pt(a["x2"], a["y2"])
            item = _OverlayItem(
                "line", {"x1": x1, "y1": y1, "x2": x2, "y2": y2}, col, width, "", item_id, keep, expires_at
            )
        elif verb == "arrow":
            x1, y1 = _pt(a["x1"], a["y1"])
            x2, y2 = _pt(a["x2"], a["y2"])
            item = _OverlayItem(
                "arrow",
                {"x1": x1, "y1": y1, "x2": x2, "y2": y2, "straight": bool(a.get("straight", False))},
                col,
                width,
                label,
                item_id,
                keep,
                expires_at,
            )
        elif verb == "stroke":
            pts = [_pt(px, py) for px, py in a["pts"]]
            item = _OverlayItem(
                "stroke", {"points": pts, "highlighter": False}, col, width, "", item_id, keep, expires_at
            )
        elif verb in ("pen", "marker"):
            cx, cy = float(a["x"]), float(a["y"])
            pts = [_pt(cx, cy)]
            for dx, dy in a["moves"]:
                cx += dx
                cy += dy
                pts.append(_pt(cx, cy))
            item = _OverlayItem(
                "stroke",
                {"points": pts, "highlighter": verb == "marker"},
                col,
                width,
                "",
                item_id,
                keep,
                expires_at,
            )
        elif verb == "step":
            sx, sy = _pt(a["x"], a["y"])
            item = _OverlayItem(
                "step",
                {"n": int(a["n"]), "x": sx, "y": sy},
                col,
                width,
                label,
                item_id,
                keep,
                expires_at,
            )
        elif verb == "point_at":
            sx, sy = _pt(a["x"], a["y"])
            item = _OverlayItem("point", {"x": sx, "y": sy}, col, width, label, item_id, keep, expires_at)
        elif verb in ("label", "text"):
            sx, sy = _pt(a["x"], a["y"])
            item = _OverlayItem(
                "label", {"x": sx, "y": sy, "text": str(a["text"])}, col, width, "", item_id, keep, expires_at
            )
        elif verb == "card":
            sx, sy = _pt(a["x"], a["y"])
            item = _OverlayItem(
                "card", {"x": sx, "y": sy, "text": str(a["text"])}, col, width, "", item_id, keep, expires_at
            )
        elif verb == "answer":
            ax = ay = None
            if "x" in a and "y" in a:
                ax, ay = _pt(a["x"], a["y"])
            item = _OverlayItem(
                "answer",
                {"x": ax, "y": ay, "text": str(a["text"])},
                col,
                width,
                "",
                item_id,
                keep,
                expires_at,
            )
        else:
            return False, f"unsupported_draw_verb: {verb}"

        with self._lock:
            self._add_item_locked(item)
        self._poke()
        return True, None

    @staticmethod
    def _item_in_rect(it: _OverlayItem, rx: float, ry: float, rw: float, rh: float) -> bool:
        d = it.data
        if "rect" in d:
            ax, ay = d["rect"][0] + d["rect"][2] * 0.5, d["rect"][1] + d["rect"][3] * 0.5
        elif "cx" in d:
            ax, ay = d["cx"], d["cy"]
        elif "x1" in d:
            ax, ay = (d["x1"] + d["x2"]) * 0.5, (d["y1"] + d["y2"]) * 0.5
        elif "points" in d and d["points"]:
            ax, ay = d["points"][0]
        else:
            ax, ay = float(d.get("x") or 0.0), float(d.get("y") or 0.0)
        return rx <= ax <= rx + rw and ry <= ay <= ry + rh

    # --- win_wic RawImage rendering ---

    def _measure_text(self, text: str, scale: int = 2) -> tuple[int, int]:
        if not text:
            return (0, 8 * scale)
        from .win_wic import RawImage

        scratch = RawImage.new("RGBA", (1, 1), (0, 0, 0, 0))
        w, h = scratch.draw_text(0, 0, text, (0, 0, 0, 0), scale=scale)
        if w <= 1 and len(text) > 0:
            w = len(text) * 6 * scale
            h = max(int(h), 8 * scale)
        return (int(w), int(h))

    @staticmethod
    def _draw_polyline(
        img: Any,
        pts: list[tuple[float, float]],
        color: tuple[int, int, int, int],
        width: int,
    ) -> None:
        for (ax, ay), (bx, by) in zip(pts, pts[1:]):
            img.draw_line(int(round(ax)), int(round(ay)), int(round(bx)), int(round(by)), color, width=width)

    @staticmethod
    def _draw_ellipse(
        img: Any,
        x0: float,
        y0: float,
        x1: float,
        y1: float,
        color: tuple[int, int, int, int],
        width: int,
    ) -> None:
        cx = (x0 + x1) * 0.5
        cy = (y0 + y1) * 0.5
        rx = max(1.0, abs(x1 - x0) * 0.5)
        ry = max(1.0, abs(y1 - y0) * 0.5)
        steps = 36
        pts = [
            (cx + rx * math.cos(2.0 * math.pi * i / steps), cy + ry * math.sin(2.0 * math.pi * i / steps))
            for i in range(steps + 1)
        ]
        WinOverlayHost._draw_polyline(img, pts, color, width)

    @staticmethod
    def _draw_filled_triangle(
        img: Any,
        p0: tuple[float, float],
        p1: tuple[float, float],
        p2: tuple[float, float],
        fill: tuple[int, int, int, int],
        outline: tuple[int, int, int, int],
    ) -> None:
        verts = sorted([p0, p1, p2], key=lambda p: p[1])
        y_min = int(math.floor(verts[0][1]))
        y_max = int(math.ceil(verts[2][1]))
        edges = [(p0, p1), (p1, p2), (p2, p0)]
        for y in range(y_min, y_max + 1):
            xs: list[float] = []
            for (ax, ay), (bx, by) in edges:
                if (ay <= y < by) or (by <= y < ay):
                    t = (y - ay) / (by - ay)
                    xs.append(ax + t * (bx - ax))
            if len(xs) >= 2:
                xs.sort()
                img.draw_line(int(round(xs[0])), y, int(round(xs[-1])), y, fill, width=1)
        WinOverlayHost._draw_polyline(img, [p0, p1, p2, p0], outline, width=1)

    def _draw_simmy_bot_badge(self, img: Any, cx: float, cy: float, size: float = 24.0, working: bool = True) -> None:
        """Render the crisp 24x24 matte obsidian monochrome Simmy Bot cursor companion badge."""
        ox, oy, vw, vh = self._vrect
        half = size * 0.5
        margin = half + 4.0
        lx = max(margin, min(vw - margin, cx - ox))
        ly = max(margin, min(vh - margin, cy - oy))
        x0 = int(round(lx - half))
        y0 = int(round(ly - half))
        x1 = int(round(lx + half))
        y1 = int(round(ly + half))
        cr = int(round(max(4.0, min(10.0, size * 0.30))))

        # Ambient drop shadow
        img.fill_rect(x0 - 2, y0 - 1, x1 + 2, y1 + 2, (0, 0, 0, 82))
        # Matte obsidian squircle + crisp 1px white rim
        img.fill_rect(x0 + 1, y0 + 1, x1 - 1, y1 - 1, (16, 16, 18, 242))
        img.draw_rect(x0, y0, x1, y1, (245, 245, 247, 205), width=1, radius=cr)
        # Pure-white minimalist geometric eyes
        eye_col = (248, 248, 250, 255)
        eye_dx = size * 0.195
        eye_y = ly - size * 0.05
        ew = size * 0.145
        eh = size * (0.21 if working else 0.26)
        for sign in (-1.0, 1.0):
            ex = lx + sign * eye_dx
            img.fill_rect(
                int(round(ex - ew * 0.5)),
                int(round(eye_y - eh * 0.5)),
                int(round(ex + ew * 0.5)),
                int(round(eye_y + eh * 0.5)),
                eye_col,
            )

        if working:
            brow_col = (248, 248, 250, 215)
            bh = size * 0.095
            by_out = eye_y - size * 0.175
            by_in = eye_y - size * 0.135
            img.draw_line(
                int(round(lx - eye_dx - bh)),
                int(round(by_out)),
                int(round(lx - eye_dx + bh)),
                int(round(by_in)),
                brow_col,
                width=1,
            )
            img.draw_line(
                int(round(lx + eye_dx - bh)),
                int(round(by_in)),
                int(round(lx + eye_dx + bh)),
                int(round(by_out)),
                brow_col,
                width=1,
            )

        # Subtle monochrome smile
        my = ly + size * 0.21
        mw = size * (0.115 if working else 0.13)
        dip = 0.8 if working else 1.0
        smile_col = (248, 248, 250, 220 if working else 235)
        img.draw_line(
            int(round(lx - mw)),
            int(round(my - 0.6)),
            int(round(lx)),
            int(round(my + dip)),
            smile_col,
            width=1,
        )
        img.draw_line(
            int(round(lx)),
            int(round(my + dip)),
            int(round(lx + mw)),
            int(round(my - 0.6)),
            smile_col,
            width=1,
        )

    def _draw_pill(self, img: Any, gx: float, gy: float, accent: tuple[int, int, int, int], text: str) -> None:
        label = (text or "").strip()
        if not label:
            return
        ox, oy, vw, vh = self._vrect
        tw, th = self._measure_text(label, scale=2)
        pw = max(56.0, min(380.0, float(tw) + 24.0))
        ph = max(28.0, float(th) + 12.0)
        px = int(round(max(6.0, min(vw - pw - 6.0, gx - ox))))
        py = int(round(max(6.0, min(vh - ph - 6.0, gy - oy))))
        pw_i = int(round(pw))
        ph_i = int(round(ph))
        img.fill_rect(px, py, px + pw_i, py + ph_i, _OBSIDIAN_FILL)
        img.draw_rect(px, py, px + pw_i, py + ph_i, (accent[0], accent[1], accent[2], 195), width=1, radius=7)
        img.fill_rect(px + 1, py + 4, px + 5, py + ph_i - 4, accent)
        img.draw_text(px + 10, py + max(4, (ph_i - th) // 2), label, _MONO_WHITE, scale=2)

    def _wrap_text(self, text: str, max_w: float, scale: int = 2) -> list[str]:
        out: list[str] = []
        for para in text.splitlines() or [""]:
            words = para.split(" ")
            cur = ""
            for w in words:
                cand = f"{cur} {w}".strip() if cur else w
                cw, _ = self._measure_text(cand, scale=scale)
                if cw <= max_w or not cur:
                    cur = cand
                else:
                    out.append(cur)
                    cur = w
            out.append(cur)
        return out

    def _draw_card(
        self,
        img: Any,
        gx: float,
        gy: float,
        accent: tuple[int, int, int, int],
        text: str,
        *,
        card_w: float = 320.0,
        max_h: float = 280.0,
    ) -> None:
        ox, oy, vw, vh = self._vrect
        lines = self._wrap_text(text.strip(), card_w - 30.0, scale=2)
        line_h = 20.0
        ch = max(52.0, min(max_h, len(lines) * line_h + 24.0))
        px = int(round(max(10.0, min(vw - card_w - 10.0, gx - ox))))
        py = int(round(max(10.0, min(vh - ch - 10.0, gy - oy))))
        cw_i = int(round(card_w))
        ch_i = int(round(ch))
        img.fill_rect(px, py, px + cw_i, py + ch_i, _OBSIDIAN_FILL)
        img.draw_rect(px, py, px + cw_i, py + ch_i, (accent[0], accent[1], accent[2], 200), width=2, radius=10)
        img.fill_rect(px + 1, py + 9, px + 5, py + ch_i - 9, (accent[0], accent[1], accent[2], 240))
        ty = py + 11
        max_lines = max(1, int((ch - 20.0) // line_h))
        for ln in lines[:max_lines]:
            img.draw_text(px + 14, ty, ln, _MONO_WHITE, scale=2)
            ty += int(line_h)

    def render_image(self, items: list[_OverlayItem], vrect: tuple[int, int, int, int]) -> Any:
        """Render current overlay items to a win_wic RawImage RGBA buffer spanning `vrect`."""
        from .win_wic import RawImage

        ox, oy, vw, vh = vrect
        img = RawImage.new("RGBA", (max(1, vw), max(1, vh)), (0, 0, 0, 0))

        for it in items:
            col = it.color
            w = max(1, int(it.width))
            d = it.data
            kind = it.kind

            if kind == "box":
                rx, ry, rw, rh = d["rect"]
                x0 = int(round(rx - ox))
                y0 = int(round(ry - oy))
                x1 = int(round(rx + rw - ox))
                y1 = int(round(ry + rh - oy))
                fill = (16, 16, 18, 28) if _is_light_rgba(col) else (col[0], col[1], col[2], 32)
                img.fill_rect(x0, y0, x1, y1, fill)
                img.draw_rect(x0, y0, x1, y1, _OBSIDIAN_OUTLINE, width=w + 2, radius=8)
                img.draw_rect(x0, y0, x1, y1, col, width=w, radius=8)
                if it.label:
                    self._draw_pill(img, rx, ry - 32, col, it.label)

            elif kind == "circle":
                cx = int(round(d["cx"] - ox))
                cy = int(round(d["cy"] - oy))
                r = max(1, int(round(d["r"])))
                fill = (16, 16, 18, 26) if _is_light_rgba(col) else (col[0], col[1], col[2], 30)
                img.draw_circle(cx, cy, r, _OBSIDIAN_OUTLINE, fill=fill, width=w + 2)
                img.draw_circle(cx, cy, r, col, fill=None, width=w)
                if it.label:
                    self._draw_pill(img, d["cx"] - d["r"], d["cy"] - d["r"] - 32, col, it.label)

            elif kind == "ellipse":
                rx, ry, rw, rh = d["rect"]
                x0, y0, x1, y1 = rx - ox, ry - oy, rx + rw - ox, ry + rh - oy
                self._draw_ellipse(img, x0, y0, x1, y1, _OBSIDIAN_OUTLINE, width=w + 2)
                self._draw_ellipse(img, x0, y0, x1, y1, col, width=w)
                if it.label:
                    self._draw_pill(img, rx, ry - 32, col, it.label)

            elif kind == "line":
                x1 = int(round(d["x1"] - ox))
                y1 = int(round(d["y1"] - oy))
                x2 = int(round(d["x2"] - ox))
                y2 = int(round(d["y2"] - oy))
                img.draw_line(x1, y1, x2, y2, _OBSIDIAN_OUTLINE, width=w + 2)
                img.draw_line(x1, y1, x2, y2, col, width=w)

            elif kind == "arrow":
                x1, y1 = d["x1"] - ox, d["y1"] - oy
                x2, y2 = d["x2"] - ox, d["y2"] - oy
                if d.get("straight"):
                    pts = [(x1, y1), (x2, y2)]
                    tx, ty = x2 - x1, y2 - y1
                else:
                    mx, my = (x1 + x2) * 0.5, (y1 + y2) * 0.5
                    dx, dy = x2 - x1, y2 - y1
                    dist = max(1.0, math.hypot(dx, dy))
                    bend = max(10.0, min(48.0, dist * 0.18))
                    cx, cy = mx - (dy / dist) * bend, my + (dx / dist) * bend
                    pts = []
                    for i in range(25):
                        t = i / 24.0
                        u = 1.0 - t
                        pts.append((u * u * x1 + 2 * u * t * cx + t * t * x2, u * u * y1 + 2 * u * t * cy + t * t * y2))
                    tx, ty = x2 - cx, y2 - cy
                self._draw_polyline(img, pts, _OBSIDIAN_OUTLINE, width=w + 2)
                self._draw_polyline(img, pts, col, width=w)
                tlen = max(1.0, math.hypot(tx, ty))
                ux, uy = tx / tlen, ty / tlen
                head = max(11.0, min(22.0, w * 4.2))
                s, c_val = math.sin(0.52), math.cos(0.52)
                lx, ly = x2 - head * (ux * c_val - uy * s), y2 - head * (ux * s + uy * c_val)
                rx, ry = x2 - head * (ux * c_val + uy * s), y2 - head * (-ux * s + uy * c_val)
                self._draw_filled_triangle(img, (x2, y2), (lx, ly), (rx, ry), col, _OBSIDIAN_OUTLINE)
                if it.label:
                    self._draw_pill(img, d["x1"], d["y1"] - 30, col, it.label)

            elif kind == "stroke":
                pts = [(px - ox, py - oy) for px, py in d["points"]]
                scol = (col[0], col[1], col[2], 110) if d.get("highlighter") else col
                if len(pts) >= 2:
                    self._draw_polyline(img, pts, scol, width=w)

            elif kind == "step":
                cx = int(round(d["x"] - ox))
                cy = int(round(d["y"] - oy))
                light = _is_light_rgba(col)
                ring = _OBSIDIAN_FILL if light else _MONO_WHITE
                fg = _OBSIDIAN_TEXT if light else _MONO_WHITE
                img.draw_circle(cx, cy, 16, ring, fill=col, width=2)
                txt = str(d["n"])
                tw, th = self._measure_text(txt, scale=2)
                img.draw_text(int(round(cx - tw * 0.5)), int(round(cy - th * 0.5)), txt, fg, scale=2)
                if it.label:
                    self._draw_pill(img, d["x"] + 22, d["y"] - 14, col, it.label)

            elif kind in ("point", "action_bot"):
                cx = int(round(d["x"] - ox))
                cy = int(round(d["y"] - oy))
                img.draw_circle(cx, cy, 18, (16, 16, 18, 56), fill=(16, 16, 18, 56), width=1)
                img.draw_circle(cx, cy, 15, _OBSIDIAN_OUTLINE, fill=None, width=4)
                img.draw_circle(cx, cy, 15, col, fill=None, width=2)
                img.draw_circle(cx, cy, 4, _OBSIDIAN_OUTLINE, fill=col, width=1)
                if kind == "action_bot":
                    self._draw_simmy_bot_badge(img, d["x"] + 22.0, d["y"] - 22.0, size=24.0, working=True)
                    if it.label:
                        self._draw_pill(img, d["x"] + 40.0, d["y"] - 14.0, col, it.label)
                elif it.label:
                    self._draw_pill(img, d["x"] + 22.0, d["y"] - 14.0, col, it.label)

            elif kind == "label":
                self._draw_pill(img, d["x"], d["y"], col, d["text"])

            elif kind == "card":
                self._draw_card(img, d["x"], d["y"], col, d["text"], card_w=320.0, max_h=280.0)

            elif kind == "answer":
                prim_w = max(640, int(_api().user32.GetSystemMetrics(SM_CXSCREEN))) if IS_WIN else 1920
                ax = d["x"] if d.get("x") is not None else max(20.0, prim_w - 444.0)
                ay = d["y"] if d.get("y") is not None else 92.0
                self._draw_card(img, ax, ay, col, d["text"], card_w=420.0, max_h=420.0)

        return img

    # --- Win32 layered window thread ---

    def _present_layered(self, hwnd: int) -> None:
        with self._lock:
            self._expire_locked()
            snapshot = list(self._items)

        api = _api()
        u = api.user32
        g = api.gdi32

        if not snapshot:
            if self._visible:
                u.ShowWindow(hwnd, SW_HIDE)
                self._visible = False
            return

        vx, vy, vw, vh = self._vrect
        img = self.render_image(snapshot, self._vrect)
        # Premultiplied top-down BGRA bytes via win_wic (zero Pillow dependency).
        bgra = img.to_premultiplied_bgra()

        screen_dc = u.GetDC(None)
        mem_dc = g.CreateCompatibleDC(screen_dc)
        bi = BITMAPINFO()
        bi.bmiHeader.biSize = ctypes.sizeof(BITMAPINFOHEADER)
        bi.bmiHeader.biWidth = vw
        bi.bmiHeader.biHeight = -vh  # top-down DIB
        bi.bmiHeader.biPlanes = 1
        bi.bmiHeader.biBitCount = 32
        bi.bmiHeader.biCompression = BI_RGB

        bits = ctypes.c_void_p()
        dib = g.CreateDIBSection(mem_dc, ctypes.byref(bi), DIB_RGB_COLORS, ctypes.byref(bits), None, 0)
        if not dib or not bits.value:
            g.DeleteDC(mem_dc)
            u.ReleaseDC(None, screen_dc)
            return

        old_bmp = g.SelectObject(mem_dc, dib)
        try:
            ctypes.memmove(bits.value, bgra, len(bgra))
            if not self._visible:
                u.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
                u.SetWindowPos(hwnd, wintypes.HWND(-1), vx, vy, vw, vh, SWP_NOACTIVATE)
                self._visible = True
            dst = wintypes.POINT(vx, vy)
            src = wintypes.POINT(0, 0)
            sz = wintypes.SIZE(vw, vh)
            blend = BLENDFUNCTION(AC_SRC_OVER, 0, 255, AC_SRC_ALPHA)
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
        finally:
            g.SelectObject(mem_dc, old_bmp)
            g.DeleteObject(dib)
            g.DeleteDC(mem_dc)
            u.ReleaseDC(None, screen_dc)

    def _run(self, ready: queue.Queue[tuple[int, str | None]]) -> None:
        init_dpi()
        api = _api()
        u = api.user32
        k = api.kernel32
        hinst = k.GetModuleHandleW(None)

        def _wndproc(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
            try:
                if msg == self._WM_OVERLAY_UPDATE:
                    self._present_layered(hwnd)
                    return 0
                if msg == WM_TIMER and int(wparam) == self._TIMER_EXPIRE:
                    with self._lock:
                        changed = self._expire_locked()
                    if changed:
                        self._present_layered(hwnd)
                    return 0
                if msg == WM_DISPLAYCHANGE:
                    self._vrect = get_virtual_screen()
                    vx, vy, vw, vh = self._vrect
                    u.SetWindowPos(hwnd, wintypes.HWND(-1), vx, vy, vw, vh, SWP_NOACTIVATE)
                    self._present_layered(hwnd)
                    return 0
                if msg == WM_CLOSE:
                    u.DestroyWindow(hwnd)
                    return 0
                if msg == WM_DESTROY:
                    u.PostQuitMessage(0)
                    return 0
            except Exception:
                pass
            return int(u.DefWindowProcW(hwnd, msg, wparam, lparam))

        self._wndproc_ref = _ensure_native_window_class(u, hinst, OVERLAY_CLASS_NAME)

        self._vrect = get_virtual_screen()
        vx, vy, vw, vh = self._vrect
        ex = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_TOPMOST | WS_EX_NOACTIVATE | WS_EX_TOOLWINDOW
        hwnd = int(
            u.CreateWindowExW(
                ex,
                OVERLAY_CLASS_NAME,
                "Simmy Overlay",
                WS_POPUP,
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
        if not hwnd:
            ready.put((0, f"Failed to create overlay window (Win32 error {ctypes.get_last_error()})"))
            return
        with _NATIVE_WNDPROC_LOCK:
            _NATIVE_HWND_HANDLERS[hwnd] = _wndproc

        u.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        u.SetTimer(hwnd, self._TIMER_EXPIRE, 250, None)
        ready.put((hwnd, None))

        msg = wintypes.MSG()
        try:
            while True:
                ret = u.GetMessageW(ctypes.byref(msg), None, 0, 0)
                if ret <= 0:
                    break
                u.TranslateMessage(ctypes.byref(msg))
                u.DispatchMessageW(ctypes.byref(msg))
        finally:
            u.KillTimer(hwnd, self._TIMER_EXPIRE)
            self._visible = False
            with _NATIVE_WNDPROC_LOCK:
                _NATIVE_HWND_HANDLERS.pop(hwnd, None)


__all__ = [
    "AUDIO_BITS_PER_SAMPLE",
    "AUDIO_CHANNELS",
    "AUDIO_SAMPLE_RATE",
    "ARRANGE_LAYOUTS",
    "AppSpec",
    "EVENT_TAG",
    "EscapeKillHook",
    "IS_WIN",
    "MEDIA_VKS",
    "MIC_CHUNK_BYTES",
    "MicRecorder",
    "SingleInstanceGuard",
    "SpeakerPlayer",
    "TERMINAL_PROCESS_NAMES",
    "VK_NAMES",
    "WinAudioEngine",
    "WinInputDriver",
    "WinOverlayHost",
    "WinScreenCapture",
    "WinShellWindow",
    "WinTrayHost",
    "arrange_rect",
    "audio_device_counts",
    "begin_window_drag",
    "capture_selected_text_atomic",
    "check_target_uipi",
    "foreground_hwnd",
    "frame_to_screen",
    "get_clipboard_sequence_number",
    "get_hwnd_process_name",
    "get_primary_display",
    "get_virtual_screen",
    "get_window_pid",
    "hide_window",
    "init_dpi",
    "is_clipboard_excluded_by_os",
    "is_terminal_hwnd",
    "is_window_visible",
    "normalize_absolute",
    "parse_hotkey",
    "parse_overlay_color",
    "pcm16_rms",
    "query_foreground_ax",
    "resolve_app",
    "resize_window",
    "restore_foreground",
    "score_shortcut_match",
    "scroll_pixels_to_wheel_delta",
    "select_best_shortcut",
    "show_window",
    "style_glass_window",
    "validate_app_name",
    "validate_http_url",
]
