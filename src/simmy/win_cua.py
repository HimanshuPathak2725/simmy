"""4-rung background-first Windows Computer-Use Automation (CUA) execution ladder.

Zero unsigned native binaries — 100% pure-Python ``ctypes`` (Windows 11 Smart App
Control Enforce-mode compatible). All Win32 DLL loads are strictly guarded behind
``sys.platform == "win32"`` so Linux/macOS CI runs every ABI, mock-COM, failover,
and security test offline with 0 skips.

Architecture — 4-Rung Background-First Execution Ladder:
1. **Rung 1 — Gated UIA Patterns (Zero Focus Theft):**
   Creates ``IUIAutomation2`` with ``AutoSetFocus = False`` (NEVER calling
   ``IUIAutomationElement::SetFocus``) and executes ``invoke``, ``set_value``,
   ``toggle``, ``select``, and ``scroll_into_view`` via ``simmy.win_uia`` helpers.
   Strictly refuses password/sensitive controls, UIPI-blocked windows,
   ``NegationLock`` prohibitions, and unapproved ``SafetyGate`` verdicts.
2. **Rung 2 — Background ``PostMessageW`` + Inactive Chrome Toolbar + Popups:**
   Translates inactive Chromium hotkeys (``ctrl+t``, ``ctrl+l``, ``alt+left``,
   ``alt+right``, ``ctrl+w``, ``f5``/``ctrl+r``) to UIA toolbar targets, checks
   topmost obstructing popups (``popup_at`` / ``beside_popup``), and posts
   signed-safe 16-bit client coordinates (``pack_lparam_xy``) directly to
   ``Chrome_RenderWidgetHostHWND`` or ``GetGUIThreadInfo``'s focused child —
   NEVER calling ``AttachThreadInput`` or ``SetForegroundWindow``.
3. **Rung 3 — Strictly Opt-In Sterile Zero-Cookie CDP ONLY (``SterileCDPController``):**
   Hard security fence: refuses ``launch()``/``connect()`` with ``PermissionError``
   unless ``opt_in=True``; rejects any user browser profile path, symlink/junction,
   or non-loopback endpoint; ONLY launches a Simmy-owned incognito browser with a
   fresh ``tempfile.mkdtemp(prefix="simmy-sterile-cdp-")`` profile on ``127.0.0.1``
   and destroys process + profile directory on ``close()``.
4. **Rung 4 — Polite Foreground Fallback (``KEYEVENTF_UNICODE`` + Synthetic Touch):**
   Yields immediately when human input occurred within 250 ms
   (``win_audio.should_yield_to_human(250)`` -> ``CuaResult(ok=False, rung="yielded_human")``),
   encodes arbitrary Unicode/CJK/emoji text via UTF-16LE ``KEYEVENTF_UNICODE``
   (zero clipboard clobbering, zero drag-selection), and drives WinUI/DirectManipulation
   strokes/taps via fixed-width ``InjectSyntheticPointerInput`` with negative
   virtual-desktop origin compensation (``compute_touch_offset``) and guaranteed
   ``POINTER_FLAG_UP`` contact lift in ``finally:``.
"""

from __future__ import annotations

import contextlib
import ctypes
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from ._win32 import OUR_TAG
from .act.keys import parse_combo
from .commands import Command
from .decide.local import risky
from .win_audio import should_yield_to_human
from .win_capture import UIPIStatus, check_uipi_access
from .win_uia import (
    CLSID_CUIAutomation,
    CLSID_CUIAutomation8,
    IID_IUIAutomation,
    IID_IUIAutomation2,
    UIA_CONNECTION_TIMEOUT_MS,
    UIA_TRANSACTION_TIMEOUT_MS,
    VTABLE_UIA2_PUT_AUTO_SET_FOCUS,
    VTABLE_UIA2_PUT_CONNECTION_TIMEOUT,
    VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT,
    _com_vtable_fn,
    is_sensitive_element,
    uia_invoke_element,
    uia_scroll_into_view,
    uia_select_element,
    uia_set_value,
    uia_toggle_element,
)
from .win_wic import CLSCTX_INPROC_SERVER

log = logging.getLogger("simmy.win_cua")

IS_WIN = sys.platform == "win32"

# ===========================================================================
# 1. Exact Fixed-Width Win32 ABI Constants & Structures
# ===========================================================================
# All structs use ONLY fixed-width ctypes (c_int32, c_uint32, c_int64,
# c_uint64, c_uint16, c_void_p, c_size_t) with natural alignment (NEVER
# _pack_ = 1 and NEVER c_long/c_ulong) so Linux LP64 and Windows LLP64
# produce bit-identical x64 struct sizes and field offsets.

# Pointer / Synthetic Touch constants (WinSDK winuser.h)
PT_POINTER = 1
PT_TOUCH = 2
PT_PEN = 3
PT_MOUSE = 4
PT_TOUCHPAD = 5

POINTER_FEEDBACK_DEFAULT = 1
POINTER_FEEDBACK_INDIRECT = 2
POINTER_FEEDBACK_NONE = 3

POINTER_FLAG_NONE = 0x00000000
POINTER_FLAG_NEW = 0x00000001
POINTER_FLAG_INRANGE = 0x00000002
POINTER_FLAG_INCONTACT = 0x00000004
POINTER_FLAG_PRIMARY = 0x00000010
POINTER_FLAG_DOWN = 0x00010000
POINTER_FLAG_UPDATE = 0x00020000
POINTER_FLAG_UP = 0x00040000

TOUCH_MASK_NONE = 0x00000000
TOUCH_MASK_CONTACTAREA = 0x00000001
TOUCH_MASK_ORIENTATION = 0x00000002
TOUCH_MASK_PRESSURE = 0x00000004

SM_XVIRTUALSCREEN = 76
SM_YVIRTUALSCREEN = 77
SM_CXVIRTUALSCREEN = 78
SM_CYVIRTUALSCREEN = 79

# Win32 SendInput constants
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

# Win32 PostMessageW constants
WM_KEYDOWN = 0x0100
WM_KEYUP = 0x0101
WM_CHAR = 0x0102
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
WM_MOUSEHWHEEL = 0x020E

MK_LBUTTON = 0x0001
MK_RBUTTON = 0x0002
MK_MBUTTON = 0x0010

WHEEL_DELTA = 120

CHROME_RENDER_WIDGET_CLASS = "Chrome_RenderWidgetHostHWND"
STERILE_PROFILE_PREFIX = "simmy-sterile-cdp-"
DEFAULT_HUMAN_YIELD_MS = 250
_FILE_ATTRIBUTE_REPARSE_POINT = 0x0400
_MAX_CDP_RECV_FRAMES = 64

ALLOWED_CDP_METHODS: frozenset[str] = frozenset(
    {
        "Page.navigate",
        "Input.dispatchMouseEvent",
        "Input.dispatchKeyEvent",
        "Input.insertText",
        "Runtime.evaluate",
        "DOM.getDocument",
        "DOM.querySelector",
    }
)

# Canonical rung names
RUNG_1_UIA = "rung1_uia"
RUNG_2_POSTMESSAGE = "rung2_postmessage"
RUNG_3_STERILE_CDP = "rung3_sterile_cdp"
RUNG_4_FOREGROUND = "rung4_foreground"
RUNG_YIELDED_HUMAN = "yielded_human"
RUNG_BLOCKED = "blocked"


class POINT(ctypes.Structure):
    """8-byte Win32 POINT structure (two signed 32-bit integers)."""

    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
    ]


class RECT(ctypes.Structure):
    """16-byte Win32 RECT structure (four signed 32-bit integers)."""

    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class POINTER_INFO(ctypes.Structure):
    """96-byte (x64) WinSDK ``winuser.h`` ``POINTER_INFO`` structure (natural alignment)."""

    _fields_ = [
        ("pointerType", ctypes.c_uint32),
        ("pointerId", ctypes.c_uint32),
        ("frameId", ctypes.c_uint32),
        ("pointerFlags", ctypes.c_uint32),
        ("sourceDevice", ctypes.c_void_p),
        ("hwndTarget", ctypes.c_void_p),
        ("ptPixelLocation", POINT),
        ("ptHimetricLocation", POINT),
        ("ptPixelLocationRaw", POINT),
        ("ptHimetricLocationRaw", POINT),
        ("dwTime", ctypes.c_uint32),
        ("historyCount", ctypes.c_uint32),
        ("InputData", ctypes.c_int32),
        ("dwKeyStates", ctypes.c_uint32),
        ("PerformanceCount", ctypes.c_uint64),
        ("ButtonChangeType", ctypes.c_int32),
    ]


class POINTER_TOUCH_INFO(ctypes.Structure):
    """144-byte (x64) WinSDK ``winuser.h`` ``POINTER_TOUCH_INFO`` structure."""

    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("touchFlags", ctypes.c_uint32),
        ("touchMask", ctypes.c_uint32),
        ("rcContact", RECT),
        ("rcContactRaw", RECT),
        ("orientation", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
    ]


class POINTER_PEN_INFO(ctypes.Structure):
    """120-byte (x64) WinSDK ``winuser.h`` ``POINTER_PEN_INFO`` structure."""

    _fields_ = [
        ("pointerInfo", POINTER_INFO),
        ("penFlags", ctypes.c_uint32),
        ("penMask", ctypes.c_uint32),
        ("pressure", ctypes.c_uint32),
        ("rotation", ctypes.c_uint32),
        ("tiltX", ctypes.c_int32),
        ("tiltY", ctypes.c_int32),
    ]


class _POINTER_UNION(ctypes.Union):
    """144-byte (x64) union payload of Win32 ``POINTER_TYPE_INFO``."""

    _fields_ = [
        ("touchInfo", POINTER_TOUCH_INFO),
        ("penInfo", POINTER_PEN_INFO),
    ]


class POINTER_TYPE_INFO(ctypes.Structure):
    """152-byte (x64) WinSDK ``winuser.h`` ``POINTER_TYPE_INFO`` structure (``u`` at offset 8)."""

    _anonymous_ = ("u",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _POINTER_UNION),
    ]


class GUITHREADINFO(ctypes.Structure):
    """72-byte (x64) WinSDK ``winuser.h`` ``GUITHREADINFO`` structure."""

    _fields_ = [
        ("cbSize", ctypes.c_uint32),
        ("flags", ctypes.c_uint32),
        ("hwndActive", ctypes.c_void_p),
        ("hwndFocus", ctypes.c_void_p),
        ("hwndCapture", ctypes.c_void_p),
        ("hwndMenuOwner", ctypes.c_void_p),
        ("hwndMoveSize", ctypes.c_void_p),
        ("hwndCaret", ctypes.c_void_p),
        ("rcCaret", RECT),
    ]


class MOUSEINPUT(ctypes.Structure):
    """32-byte (x64) fixed-width Win32 ``MOUSEINPUT`` structure."""

    _fields_ = [
        ("dx", ctypes.c_int32),
        ("dy", ctypes.c_int32),
        ("mouseData", ctypes.c_uint32),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class KEYBDINPUT(ctypes.Structure):
    """24-byte (x64) fixed-width Win32 ``KEYBDINPUT`` structure."""

    _fields_ = [
        ("wVk", ctypes.c_uint16),
        ("wScan", ctypes.c_uint16),
        ("dwFlags", ctypes.c_uint32),
        ("time", ctypes.c_uint32),
        ("dwExtraInfo", ctypes.c_size_t),
    ]


class HARDWAREINPUT(ctypes.Structure):
    """8-byte fixed-width Win32 ``HARDWAREINPUT`` structure."""

    _fields_ = [
        ("uMsg", ctypes.c_uint32),
        ("wParamL", ctypes.c_uint16),
        ("wParamH", ctypes.c_uint16),
    ]


class _INPUT_UNION(ctypes.Union):
    """32-byte (x64) union payload of Win32 ``INPUT``."""

    _fields_ = [
        ("mi", MOUSEINPUT),
        ("ki", KEYBDINPUT),
        ("hi", HARDWAREINPUT),
    ]


class INPUT(ctypes.Structure):
    """40-byte (x64) fixed-width Win32 ``INPUT`` structure."""

    _anonymous_ = ("u",)
    _fields_ = [
        ("type", ctypes.c_uint32),
        ("u", _INPUT_UNION),
    ]


# ===========================================================================
# 2. Lazy Win32 User32 Bindings (Strictly Guarded Behind IS_WIN)
# ===========================================================================
# NOTE: AttachThreadInput and SetForegroundWindow are DELIBERATELY omitted.

_USER32_CACHE: Any = None
_USER32_LOCK = threading.Lock()


def _get_user32() -> Any:
    """Lazily load and configure ``user32.dll`` on Windows; returns ``None`` elsewhere."""
    global _USER32_CACHE
    if not IS_WIN:
        return None
    if _USER32_CACHE is not None:
        return _USER32_CACHE
    with _USER32_LOCK:
        if _USER32_CACHE is not None:
            return _USER32_CACHE
        win_dll_ctor = getattr(ctypes, "WinDLL", None)
        if win_dll_ctor is None:
            return None
        u = win_dll_ctor("user32", use_last_error=True)

        u.IsWindow.argtypes = [ctypes.c_void_p]
        u.IsWindow.restype = ctypes.c_int32
        u.PostMessageW.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t]
        u.PostMessageW.restype = ctypes.c_int32
        u.GetClassNameW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p, ctypes.c_int32]
        u.GetClassNameW.restype = ctypes.c_int32
        u.GetWindowThreadProcessId.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_uint32)]
        u.GetWindowThreadProcessId.restype = ctypes.c_uint32
        u.GetGUIThreadInfo.argtypes = [ctypes.c_uint32, ctypes.POINTER(GUITHREADINFO)]
        u.GetGUIThreadInfo.restype = ctypes.c_int32
        u.ScreenToClient.argtypes = [ctypes.c_void_p, ctypes.POINTER(POINT)]
        u.ScreenToClient.restype = ctypes.c_int32
        u.GetSystemMetrics.argtypes = [ctypes.c_int32]
        u.GetSystemMetrics.restype = ctypes.c_int32
        u.SendInput.argtypes = [ctypes.c_uint32, ctypes.POINTER(INPUT), ctypes.c_int32]
        u.SendInput.restype = ctypes.c_uint32

        win_fn_type = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)
        u._cua_wnd_enum_proc = win_fn_type(ctypes.c_int32, ctypes.c_void_p, ctypes.c_ssize_t)
        u.EnumChildWindows.argtypes = [ctypes.c_void_p, u._cua_wnd_enum_proc, ctypes.c_ssize_t]
        u.EnumChildWindows.restype = ctypes.c_int32

        create_dev = getattr(u, "CreateSyntheticPointerDevice", None)
        if create_dev is not None:
            create_dev.argtypes = [ctypes.c_uint32, ctypes.c_uint32, ctypes.c_int32]
            create_dev.restype = ctypes.c_void_p

        inject_ptr = getattr(u, "InjectSyntheticPointerInput", None)
        if inject_ptr is not None:
            inject_ptr.argtypes = [ctypes.c_void_p, ctypes.POINTER(POINTER_TYPE_INFO), ctypes.c_uint32]
            inject_ptr.restype = ctypes.c_int32

        destroy_dev = getattr(u, "DestroySyntheticPointerDevice", None)
        if destroy_dev is not None:
            destroy_dev.argtypes = [ctypes.c_void_p]
            destroy_dev.restype = None

        _USER32_CACHE = u
        return u


# ===========================================================================
# 3. Synthetic Touch Controller (InjectSyntheticPointerInput)
# ===========================================================================


def compute_touch_offset(vleft: int, vtop: int) -> tuple[int, int]:
    """Compute coordinate offset ``(-vleft, -vtop)`` for negative-origin multi-monitor setups.

    Windows ``InjectSyntheticPointerInput`` maps touch coordinates relative to
    virtual-desktop origin ``(SM_XVIRTUALSCREEN, SM_YVIRTUALSCREEN)``; when a
    secondary monitor sits left of or above primary (e.g. ``vtop = -255``),
    adding ``(-vleft, -vtop)`` prevents systematic vertical/horizontal drift.
    """
    return (-int(vleft), -int(vtop))


def resolve_virtual_origin(
    vleft: int | None = None,
    vtop: int | None = None,
    *,
    get_system_metrics_fn: Callable[[int], int] | None = None,
) -> tuple[int, int]:
    """Resolve ``(vleft, vtop)`` from explicit overrides, injectable metrics, or Win32."""
    if vleft is not None and vtop is not None:
        return (int(vleft), int(vtop))
    metrics_fn = get_system_metrics_fn
    if metrics_fn is None and IS_WIN:
        u = _get_user32()
        if u is not None:
            metrics_fn = lambda idx: int(u.GetSystemMetrics(idx))  # noqa: E731
    eff_left = int(vleft) if vleft is not None else (int(metrics_fn(SM_XVIRTUALSCREEN)) if metrics_fn else 0)
    eff_top = int(vtop) if vtop is not None else (int(metrics_fn(SM_YVIRTUALSCREEN)) if metrics_fn else 0)
    return (eff_left, eff_top)


def _safe_system_metric(
    metrics_fn: Callable[[int], int] | None,
    index: int,
    default: int,
) -> int:
    if metrics_fn is None:
        return default
    try:
        return int(metrics_fn(index))
    except Exception:
        return default


def resolve_virtual_screen_metrics(
    vleft: int | None = None,
    vtop: int | None = None,
    *,
    get_system_metrics_fn: Callable[[int], int] | None = None,
) -> tuple[int, int, int, int]:
    """Resolve virtual-desktop ``(vleft, vtop, vwidth, vheight)`` with ``1920x1080`` fallback."""
    metrics_fn = get_system_metrics_fn
    if metrics_fn is None and IS_WIN:
        u = _get_user32()
        if u is not None:
            metrics_fn = lambda idx: int(u.GetSystemMetrics(idx))  # noqa: E731
    eff_left = int(vleft) if vleft is not None else _safe_system_metric(metrics_fn, SM_XVIRTUALSCREEN, 0)
    eff_top = int(vtop) if vtop is not None else _safe_system_metric(metrics_fn, SM_YVIRTUALSCREEN, 0)
    raw_w = _safe_system_metric(metrics_fn, SM_CXVIRTUALSCREEN, 0)
    raw_h = _safe_system_metric(metrics_fn, SM_CYVIRTUALSCREEN, 0)
    eff_width = raw_w if raw_w > 0 else 1920
    eff_height = raw_h if raw_h > 0 else 1080
    return (eff_left, eff_top, eff_width, eff_height)


def build_touch_pointer_info(
    x: int,
    y: int,
    *,
    flags: int,
    pointer_id: int = 0,
    contact_radius: int = 2,
    pressure: int = 512,
    orientation: int = 0,
    vleft: int = 0,
    vtop: int = 0,
) -> POINTER_TYPE_INFO:
    """Construct a populated ``POINTER_TYPE_INFO`` for ``PT_TOUCH`` with virtual-desktop offset."""
    ox, oy = compute_touch_offset(vleft, vtop)
    ax = int(x) + ox
    ay = int(y) + oy
    radius = max(1, int(contact_radius))

    pti = POINTER_TYPE_INFO()
    pti.type = PT_TOUCH

    ti = pti.u.touchInfo
    ti.pointerInfo.pointerType = PT_TOUCH
    ti.pointerInfo.pointerId = int(pointer_id)
    ti.pointerInfo.pointerFlags = int(flags)
    ti.pointerInfo.ptPixelLocation = POINT(ax, ay)
    ti.pointerInfo.ptPixelLocationRaw = POINT(ax, ay)
    ti.touchFlags = 0
    ti.touchMask = TOUCH_MASK_CONTACTAREA | TOUCH_MASK_ORIENTATION | TOUCH_MASK_PRESSURE
    ti.rcContact = RECT(ax - radius, ay - radius, ax + radius, ay + radius)
    ti.rcContactRaw = RECT(ax - radius, ay - radius, ax + radius, ay + radius)
    ti.orientation = int(orientation) % 360
    ti.pressure = max(0, min(1024, int(pressure)))
    return pti


class SyntheticTouchController:
    """WinUI/DirectManipulation synthetic touch driver via ``InjectSyntheticPointerInput``.

    Guarantees:
    - Creates a ``PT_TOUCH`` device via ``CreateSyntheticPointerDevice(PT_TOUCH, 1, 1)``.
    - Compensates negative multi-monitor virtual desktop origins via ``compute_touch_offset``.
    - Always injects paired ``DOWN|INRANGE|INCONTACT|PRIMARY`` -> ``UPDATE`` ->
      ``UP|PRIMARY``, lifting contact unconditionally in ``finally:`` even if a
      mid-stroke check or injection step raises.
    - Cleanly destroys the device via ``DestroySyntheticPointerDevice`` in ``close()``.
    - Accepts injectable Win32 hooks for 100% offline Linux/macOS CI testing.
    """

    DOWN_FLAGS = POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_PRIMARY
    UPDATE_FLAGS = POINTER_FLAG_UPDATE | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_PRIMARY
    UP_FLAGS = POINTER_FLAG_UP | POINTER_FLAG_PRIMARY

    def __init__(
        self,
        *,
        create_device_fn: Callable[[int, int, int], int] | None = None,
        inject_fn: Callable[[int, POINTER_TYPE_INFO, int], bool] | None = None,
        destroy_device_fn: Callable[[int], None] | None = None,
        get_system_metrics_fn: Callable[[int], int] | None = None,
        sleep_fn: Callable[[float], None] | None = None,
    ) -> None:
        self._create_device_fn = create_device_fn
        self._inject_fn = inject_fn
        self._destroy_device_fn = destroy_device_fn
        self._get_system_metrics_fn = get_system_metrics_fn
        self._sleep_fn = sleep_fn if sleep_fn is not None else time.sleep
        self._device: int = 0
        self._lock = threading.Lock()

    @property
    def device_handle(self) -> int:
        return self._device

    def ensure_device(self) -> int:
        """Lazily allocate the Win32 ``PT_TOUCH`` synthetic pointer device."""
        with self._lock:
            if self._device:
                return self._device
            if self._create_device_fn is not None:
                handle = int(self._create_device_fn(PT_TOUCH, 1, POINTER_FEEDBACK_DEFAULT) or 0)
            else:
                u = _get_user32()
                create_dev = getattr(u, "CreateSyntheticPointerDevice", None) if u is not None else None
                if create_dev is None:
                    raise RuntimeError("CreateSyntheticPointerDevice is unavailable on this platform")
                handle = int(create_dev(PT_TOUCH, 1, POINTER_FEEDBACK_DEFAULT) or 0)
            if not handle:
                raise OSError("CreateSyntheticPointerDevice(PT_TOUCH, 1, 1) returned NULL")
            self._device = handle
            return handle

    def _inject_one(self, handle: int, pti: POINTER_TYPE_INFO) -> None:
        if self._inject_fn is not None:
            ok = bool(self._inject_fn(handle, pti, 1))
        else:
            u = _get_user32()
            inject_ptr = getattr(u, "InjectSyntheticPointerInput", None) if u is not None else None
            if inject_ptr is None:
                raise RuntimeError("InjectSyntheticPointerInput is unavailable on this platform")
            ok = bool(inject_ptr(ctypes.c_void_p(handle), ctypes.byref(pti), 1))
        if not ok:
            raise OSError("InjectSyntheticPointerInput returned FALSE")

    def stroke(
        self,
        points: Sequence[tuple[int | float, int | float]],
        *,
        vleft: int | None = None,
        vtop: int | None = None,
        step_delay_s: float = 0.004,
        pointer_id: int = 0,
        contact_radius: int = 2,
        pressure: int = 512,
        check_fn: Callable[[int, tuple[int, int]], None] | None = None,
    ) -> int:
        """Inject a continuous touch stroke across ``points``, always lifting contact in ``finally:``."""
        pts = [(int(round(p[0])), int(round(p[1]))) for p in points]
        if not pts:
            return 0

        eff_vleft, eff_vtop = resolve_virtual_origin(
            vleft,
            vtop,
            get_system_metrics_fn=self._get_system_metrics_fn,
        )
        handle = self.ensure_device()
        delay = max(0.0, float(step_delay_s))

        contact_down = False
        last_pt = pts[0]
        injected = 0
        active_exc: BaseException | None = None

        try:
            if check_fn is not None:
                check_fn(0, pts[0])

            down_info = build_touch_pointer_info(
                pts[0][0],
                pts[0][1],
                flags=self.DOWN_FLAGS,
                pointer_id=pointer_id,
                contact_radius=contact_radius,
                pressure=pressure,
                vleft=eff_vleft,
                vtop=eff_vtop,
            )
            self._inject_one(handle, down_info)
            contact_down = True
            last_pt = pts[0]
            injected += 1

            for idx, pt in enumerate(pts[1:], start=1):
                if delay > 0:
                    self._sleep_fn(delay)
                if check_fn is not None:
                    check_fn(idx, pt)
                upd_info = build_touch_pointer_info(
                    pt[0],
                    pt[1],
                    flags=self.UPDATE_FLAGS,
                    pointer_id=pointer_id,
                    contact_radius=contact_radius,
                    pressure=pressure,
                    vleft=eff_vleft,
                    vtop=eff_vtop,
                )
                self._inject_one(handle, upd_info)
                last_pt = pt
                injected += 1
        except BaseException as exc:
            active_exc = exc
            raise
        finally:
            if contact_down:
                up_info = build_touch_pointer_info(
                    last_pt[0],
                    last_pt[1],
                    flags=self.UP_FLAGS,
                    pointer_id=pointer_id,
                    contact_radius=contact_radius,
                    pressure=0,
                    vleft=eff_vleft,
                    vtop=eff_vtop,
                )
                if active_exc is not None:
                    with contextlib.suppress(Exception):
                        self._inject_one(handle, up_info)
                        injected += 1
                else:
                    self._inject_one(handle, up_info)
                    injected += 1
        return injected

    def tap(
        self,
        point: tuple[int | float, int | float],
        *,
        vleft: int | None = None,
        vtop: int | None = None,
        step_delay_s: float = 0.004,
        pointer_id: int = 0,
        contact_radius: int = 2,
        pressure: int = 512,
        check_fn: Callable[[int, tuple[int, int]], None] | None = None,
    ) -> int:
        """Inject a paired ``DOWN`` -> ``UP`` synthetic touch tap at ``point``."""
        return self.stroke(
            [point],
            vleft=vleft,
            vtop=vtop,
            step_delay_s=step_delay_s,
            pointer_id=pointer_id,
            contact_radius=contact_radius,
            pressure=pressure,
            check_fn=check_fn,
        )

    def close(self) -> None:
        """Destroy the synthetic pointer device handle cleanly (idempotent)."""
        with self._lock:
            handle = self._device
            self._device = 0
        if not handle:
            return
        if self._destroy_device_fn is not None:
            self._destroy_device_fn(handle)
            return
        u = _get_user32()
        destroy_dev = getattr(u, "DestroySyntheticPointerDevice", None) if u is not None else None
        if destroy_dev is not None:
            destroy_dev(ctypes.c_void_p(handle))

    def __enter__(self) -> SyntheticTouchController:
        self.ensure_device()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


# ===========================================================================
# 4. Shared Action / Result Models & Pre-Execution Security Gates
# ===========================================================================


@dataclass
class CuaAction:
    """Structured action dispatched through the 4-rung CUA execution ladder."""

    op: str
    hwnd: int = 0
    target: str = ""
    text: str = ""
    keys: str = ""
    url: str = ""
    x: int | None = None
    y: int | None = None
    dx: int = 0
    dy: int = 0
    button: str = "left"
    points: tuple[tuple[int, int], ...] = ()
    elem_ptr: int = 0
    target_element: dict[str, Any] | None = None
    popups: Sequence[dict[str, Any]] = ()
    is_chromium: bool = False
    is_foreground: bool = False
    use_touch: bool = False
    submit: bool = False
    confirmed: bool = False
    allow_foreground: bool = True
    is_screen_coords: bool = True
    vleft: int | None = None
    vtop: int | None = None
    cdp_method: str = ""
    cdp_params: dict[str, Any] = field(default_factory=dict)


@dataclass
class CuaResult:
    """Outcome of a 4-rung CUA execution attempt."""

    ok: bool
    rung: str = "none"
    rung_used: str = ""
    attempted_rungs: list[str] = field(default_factory=list)
    blocked: bool = False
    block_reason: str = ""
    detail: str = ""
    data: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if self.rung_used and self.rung == "none":
            self.rung = self.rung_used
        elif not self.rung_used:
            self.rung_used = self.rung


def _is_action_sensitive(action: CuaAction) -> bool:
    """Check 4-layer password/credential sensitivity on ``action.target_element`` / target / hwnd."""
    op_low = (action.op or "").strip().lower()
    is_text_op = op_low in ("type", "set_value", "fill", "fill_field")
    checked_hwnds: set[int] = set()
    el = action.target_element
    if el is not None:
        raw_ct = el.get("control_type")
        ct = int(raw_ct) if isinstance(raw_ct, int) and not isinstance(raw_ct, bool) else None
        raw_role = str(el.get("role") or (raw_ct if isinstance(raw_ct, str) else "") or "").strip()
        eff_role = raw_role if (raw_role or ct is not None) else ("edit" if is_text_op else "")
        el_hwnd = int(el.get("hwnd") or action.hwnd or 0)
        if el_hwnd:
            checked_hwnds.add(el_hwnd)
        if is_sensitive_element(
            is_password=bool(el.get("is_password", False)),
            control_type=ct,
            role=eff_role,
            name=str(el.get("name") or el.get("title") or action.target or ""),
            label=str(el.get("label") or el.get("title") or ""),
            placeholder=str(el.get("placeholder") or ""),
            automation_id=str(el.get("automation_id") or el.get("id") or ""),
            help_text=str(el.get("help_text") or ""),
            hwnd=el_hwnd,
            win32_style=int(el.get("win32_style") or 0),
            password_char=int(el.get("password_char") or 0),
            msaa_state=int(el.get("msaa_state") or 0),
        ):
            return True

    action_hwnd = int(action.hwnd or 0)
    if is_text_op and action.target:
        if action_hwnd:
            checked_hwnds.add(action_hwnd)
        if is_sensitive_element(
            role="edit",
            name=action.target,
            label=action.target,
            hwnd=action_hwnd,
        ):
            return True

    if action_hwnd and action_hwnd not in checked_hwnds:
        if is_sensitive_element(hwnd=action_hwnd):
            return True

    return False


def _validate_cdp_navigation_url(raw_url: str) -> tuple[bool, str]:
    """Strictly require credential-free ``http://`` or ``https://`` URLs for CDP navigation."""
    u = (raw_url or "").strip()
    if not u or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in u):
        return (False, "invalid_navigation_url")
    try:
        parsed = urlsplit(u)
    except ValueError:
        return (False, "invalid_navigation_url")
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("http", "https") or not parsed.netloc:
        return (False, f"disallowed_navigation_scheme:{scheme or 'empty'}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return (False, "navigation_url_credentials_forbidden")
    return (True, "ok")


def _action_to_command(action: CuaAction) -> Command | None:
    """Project a ``CuaAction`` onto a ``simmy.commands.Command`` for ``SafetyGate`` checks."""
    cdp_method = (action.cdp_method or "").strip()
    if cdp_method == "Page.navigate":
        u = str((action.cdp_params or {}).get("url") or action.url or action.text or "")
        return Command("url", {"url": u}, f'url "{u}"')
    if cdp_method == "Input.insertText":
        txt = str((action.cdp_params or {}).get("text") or action.text or "")
        return Command("type", {"text": txt}, f'type "{txt}"')

    op = (action.op or "").strip().lower()
    if op in ("type", "set_value", "fill", "fill_field"):
        return Command("type", {"text": action.text}, f'type "{action.text}"')
    if op in ("press", "key", "hotkey"):
        raw_keys = (action.keys or "").strip()
        if not raw_keys:
            return None
        try:
            keys = parse_combo(raw_keys)
        except Exception:
            keys = None
        if not keys:
            return None
        return Command("press", {"keys": keys}, f"press {raw_keys}")
    if op in ("url", "navigate"):
        u = action.url or action.text
        return Command("url", {"url": u}, f'url "{u}"')
    if op in ("scroll", "scroll_into_view"):
        return Command(
            "scroll",
            {"x": int(action.x or 0), "y": int(action.y or 0), "dx": int(action.dx), "dy": int(action.dy)},
            "scroll",
        )
    if op in ("stroke", "drag", "draw"):
        return Command("drag_path", {"points": list(action.points)}, "drag_path")
    return Command(
        "click",
        {
            "x": int(action.x or 0),
            "y": int(action.y or 0),
            "button": action.button,
            "count": 2 if op == "double" else 1,
        },
        f"click {action.target}".strip(),
    )


def _target_label_for_risk(action: CuaAction) -> str:
    parts: list[str] = []
    if action.target:
        parts.append(action.target)
    if action.target_element:
        for key in ("name", "title", "label"):
            val = action.target_element.get(key)
            if isinstance(val, str) and val.strip():
                parts.append(val.strip())
    return " ".join(parts)


def check_cua_gates(
    action: CuaAction,
    *,
    safety_gate: Any = None,
    negation_lock: Any = None,
    uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
    check_popups: bool = True,
) -> CuaResult | None:
    """Run all pre-execution security and safety gates; return a blocked ``CuaResult`` or ``None``."""
    # 1. Defense-in-depth password/credential control refusal
    if _is_action_sensitive(action):
        return CuaResult(
            ok=False,
            rung=RUNG_BLOCKED,
            blocked=True,
            block_reason="sensitive_element",
            detail="Refusing interaction with password or sensitive credential control.",
        )

    op = (action.op or "").strip().lower()
    cdp_method = (action.cdp_method or "").strip()

    # 1b. Strict CDP method allowlist & Page.navigate http(s)-only URL fence
    nav_url: str | None = None
    if cdp_method:
        if cdp_method not in ALLOWED_CDP_METHODS:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="cdp_method_disallowed",
                detail=f"CDP method {cdp_method!r} is not in the safe allowlist.",
            )
        if cdp_method == "Page.navigate":
            nav_url = str((action.cdp_params or {}).get("url") or action.url or action.text or "").strip()
    elif op in ("navigate", "url"):
        nav_url = str(action.url or action.text or "").strip()

    if nav_url is not None:
        ok_nav, nav_reason = _validate_cdp_navigation_url(nav_url)
        if not ok_nav:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="disallowed_navigation_url",
                detail=f"Only http:// and https:// navigation URLs are allowed ({nav_reason}).",
            )

    # 1c. Reject invalid/unknown keyboard combos before SafetyGate or execution
    if op in ("press", "key", "hotkey") and not cdp_method:
        if _action_to_command(action) is None:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="invalid_keys",
                detail=f"Invalid or unknown key combination: {action.keys!r}",
            )

    # 2. User-only NegationLock check
    if negation_lock is not None:
        if op in ("press", "key", "hotkey"):
            tool_name = "press"
            args: dict[str, Any] = {"keys": action.keys, "key": action.keys}
        elif op in ("type", "set_value", "fill", "fill_field"):
            tool_name = "type_text"
            args = {"text": action.text, "submit": action.submit, "press_enter": action.submit}
        elif op in ("close", "delete", "save"):
            tool_name = op
            args = {"target": action.target, "name": action.target}
        else:
            tool_name = "click"
            args = {"target": action.target, "name": action.target}
        reason = negation_lock.check_action(tool_name, args, target_element=action.target_element)
        if reason:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="negation_lock",
                detail=str(reason),
            )

    # 3. SafetyGate rule_check + confirmation floor
    if safety_gate is not None:
        cmd = _action_to_command(action)
        if cmd is None:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="invalid_keys",
                detail=f"Invalid or unknown key combination: {action.keys!r}",
            )
        verdict = safety_gate.rule_check(cmd)
        if verdict is None and nav_url is not None and cmd.verb != "url":
            verdict = safety_gate.rule_check(Command("url", {"url": nav_url}, f'url "{nav_url}"'))
        confirmations = bool(getattr(safety_gate, "confirmations", True))
        confirm_every = bool(getattr(safety_gate, "confirm_every_action", False))
        if verdict is not None:
            if verdict.action == "deny":
                return CuaResult(
                    ok=False,
                    rung=RUNG_BLOCKED,
                    blocked=True,
                    block_reason="safety_gate_denied",
                    detail=str(verdict.reason or "Denied by SafetyGate"),
                )
            if verdict.action == "confirm" and (confirmations or confirm_every) and not action.confirmed:
                return CuaResult(
                    ok=False,
                    rung=RUNG_BLOCKED,
                    blocked=True,
                    block_reason="safety_gate_confirm_required",
                    detail=str(verdict.reason or "Confirmation required by SafetyGate"),
                )
        else:
            if confirm_every and not action.confirmed:
                return CuaResult(
                    ok=False,
                    rung=RUNG_BLOCKED,
                    blocked=True,
                    block_reason="safety_gate_confirm_required",
                    detail="confirm_every_action is enabled",
                )
            if (
                confirmations
                and not action.confirmed
                and op in ("click", "invoke", "toggle", "select", "double", "right_click", "tap")
            ):
                label = _target_label_for_risk(action)
                if label and risky(label):
                    return CuaResult(
                        ok=False,
                        rung=RUNG_BLOCKED,
                        blocked=True,
                        block_reason="safety_gate_confirm_required",
                        detail=f"Risky target requires confirmation: {label}",
                    )

    # 4. Windows UIPI integrity/uiAccess pre-check
    if action.hwnd:
        uipi = uipi_checker(int(action.hwnd))
        if uipi.blocked:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="uipi_blocked",
                detail=uipi.reason or "Target window is protected by Windows UIPI.",
            )

    # 5. Obstructing popup/menu/dialog check
    if check_popups and action.x is not None and action.y is not None and action.popups:
        target_in_popup = bool(action.target_element and action.target_element.get("in_popup"))
        if not target_in_popup:
            obstructing = popup_at(int(action.x), int(action.y), action.popups)
            if obstructing is not None:
                popup_hwnd = int(obstructing.get("hwnd") or 0)
                if not popup_hwnd or popup_hwnd != int(action.hwnd or 0):
                    rect = _popup_rect_ltrb(obstructing)
                    dismiss_pt = beside_popup(rect, action.popups) if rect is not None else None
                    return CuaResult(
                        ok=False,
                        rung=RUNG_BLOCKED,
                        blocked=True,
                        block_reason="popup_obstructed",
                        detail="Target coordinates are obscured by an active popup/menu/dialog.",
                        data={"popup": obstructing, "dismiss_point": dismiss_pt},
                    )
    return None


# ===========================================================================
# 5. Rung 1 — Gated UIA Patterns (Zero Focus Theft)
# ===========================================================================


def disable_uia2_auto_set_focus(uia2_ptr: int) -> bool:
    """Call ``IUIAutomation2::put_AutoSetFocus(FALSE)`` (slot 59) so UIA never steals focus."""
    if not uia2_ptr:
        return False
    try:
        put_auto = _com_vtable_fn(uia2_ptr, VTABLE_UIA2_PUT_AUTO_SET_FOCUS, ctypes.c_int32, ctypes.c_int32)
        return int(put_auto(ctypes.c_void_p(uia2_ptr), 0)) >= 0
    except Exception:
        return False


def create_zero_focus_uia2(ole32: Any) -> tuple[int, bool]:
    """Create ``CUIAutomation8`` (``IUIAutomation2``) with ``AutoSetFocus = False`` and 1500ms timeouts.

    Falls back to ``CUIAutomation`` (``IUIAutomation``) only if ``CUIAutomation8`` is unavailable.
    NEVER invokes ``IUIAutomationElement::SetFocus``.
    """
    ptr = ctypes.c_void_p()
    hr = int(
        ole32.CoCreateInstance(
            ctypes.byref(CLSID_CUIAutomation8),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IUIAutomation2),
            ctypes.byref(ptr),
        )
    )
    if hr >= 0 and ptr.value:
        uia2 = int(ptr.value)
        disable_uia2_auto_set_focus(uia2)
        with contextlib.suppress(Exception):
            put_conn = _com_vtable_fn(uia2, VTABLE_UIA2_PUT_CONNECTION_TIMEOUT, ctypes.c_int32, ctypes.c_uint32)
            put_conn(ctypes.c_void_p(uia2), UIA_CONNECTION_TIMEOUT_MS)
            put_tx = _com_vtable_fn(uia2, VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT, ctypes.c_int32, ctypes.c_uint32)
            put_tx(ctypes.c_void_p(uia2), UIA_TRANSACTION_TIMEOUT_MS)
        return (uia2, True)

    ptr2 = ctypes.c_void_p()
    hr2 = int(
        ole32.CoCreateInstance(
            ctypes.byref(CLSID_CUIAutomation),
            None,
            CLSCTX_INPROC_SERVER,
            ctypes.byref(IID_IUIAutomation),
            ctypes.byref(ptr2),
        )
    )
    if hr2 >= 0 and ptr2.value:
        return (int(ptr2.value), False)
    return (0, False)


def execute_uia_pattern(
    pattern_op: str,
    elem_ptr: int,
    *,
    text: str = "",
    oleaut32: Any = None,
    hwnd: int = 0,
    target: str = "",
    target_element: dict[str, Any] | None = None,
    safety_gate: Any = None,
    negation_lock: Any = None,
    confirmed: bool = False,
    uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
) -> CuaResult:
    """Execute a Rung 1 UIA Control Pattern with full security gating and zero focus theft.

    Supports: ``invoke``, ``set_value``, ``toggle``, ``select``, ``scroll_into_view``.
    NEVER calls ``IUIAutomationElement::SetFocus``.
    """
    op = (pattern_op or "").strip().lower()
    action = CuaAction(
        op=op,
        hwnd=hwnd,
        target=target,
        text=text,
        elem_ptr=elem_ptr,
        target_element=target_element,
        confirmed=confirmed,
    )
    blocked = check_cua_gates(
        action,
        safety_gate=safety_gate,
        negation_lock=negation_lock,
        uipi_checker=uipi_checker,
        check_popups=False,
    )
    if blocked is not None:
        return blocked

    if not elem_ptr:
        return CuaResult(
            ok=False,
            rung=RUNG_1_UIA,
            attempted_rungs=[RUNG_1_UIA],
            detail="Missing UIA element pointer",
        )

    if op == "invoke":
        ok = uia_invoke_element(elem_ptr)
        return CuaResult(
            ok=ok,
            rung=RUNG_1_UIA,
            attempted_rungs=[RUNG_1_UIA],
            detail="" if ok else "InvokePattern unavailable or failed",
            data={"pattern": "invoke"},
        )

    if op == "set_value":
        eff_oleaut32 = oleaut32
        if eff_oleaut32 is None and IS_WIN:
            from . import win_uia as _win_uia

            with contextlib.suppress(Exception):
                eff_oleaut32 = _win_uia._apis().oleaut32
        if eff_oleaut32 is None:
            return CuaResult(
                ok=False,
                rung=RUNG_1_UIA,
                attempted_rungs=[RUNG_1_UIA],
                detail="oleaut32 unavailable for ValuePattern.SetValue",
                data={"pattern": "set_value"},
            )
        ok = uia_set_value(elem_ptr, text, eff_oleaut32)
        return CuaResult(
            ok=ok,
            rung=RUNG_1_UIA,
            attempted_rungs=[RUNG_1_UIA],
            detail="" if ok else "ValuePattern unavailable, read-only, or failed",
            data={"pattern": "set_value"},
        )

    if op == "toggle":
        new_state = uia_toggle_element(elem_ptr)
        ok = new_state is not None
        return CuaResult(
            ok=ok,
            rung=RUNG_1_UIA,
            attempted_rungs=[RUNG_1_UIA],
            detail="" if ok else "TogglePattern unavailable or failed",
            data={"pattern": "toggle", "toggle_state": new_state},
        )

    if op == "select":
        ok = uia_select_element(elem_ptr)
        return CuaResult(
            ok=ok,
            rung=RUNG_1_UIA,
            attempted_rungs=[RUNG_1_UIA],
            detail="" if ok else "SelectionItemPattern unavailable or failed",
            data={"pattern": "select"},
        )

    if op == "scroll_into_view":
        ok = uia_scroll_into_view(elem_ptr)
        return CuaResult(
            ok=ok,
            rung=RUNG_1_UIA,
            attempted_rungs=[RUNG_1_UIA],
            detail="" if ok else "ScrollItemPattern unavailable or failed",
            data={"pattern": "scroll_into_view"},
        )

    return CuaResult(
        ok=False,
        rung=RUNG_1_UIA,
        attempted_rungs=[RUNG_1_UIA],
        detail=f"Unsupported UIA pattern operation: {op!r}",
    )


# ===========================================================================
# 6. Rung 2 — Background PostMessageW + Inactive Chrome Toolbar + Popups
# ===========================================================================

INACTIVE_CHROME_SHORTCUT_MAP: dict[str, str] = {
    "ctrl+t": "New Tab",
    "ctrl+l": "Address and search bar",
    "alt+left": "Back",
    "alt+right": "Forward",
    "ctrl+w": "Close",
    "f5": "Reload",
    "ctrl+r": "Reload",
}

_MOD_CANON_MAP: dict[str, str] = {
    "ctrl": "ctrl",
    "control": "ctrl",
    "lctrl": "ctrl",
    "rctrl": "ctrl",
    "rightctrl": "ctrl",
    "rightcontrol": "ctrl",
    "alt": "alt",
    "option": "alt",
    "lalt": "alt",
    "ralt": "alt",
    "rightalt": "alt",
    "rightoption": "alt",
    "shift": "shift",
    "lshift": "shift",
    "rshift": "shift",
    "rightshift": "shift",
    "win": "win",
    "cmd": "win",
    "super": "win",
    "meta": "win",
}
_MOD_ORDER = ("ctrl", "alt", "shift", "win")


def _normalize_shortcut_keys(keys: str) -> str:
    raw_tokens = [tok.strip().lower() for tok in (keys or "").replace(" ", "").split("+") if tok.strip()]
    if not raw_tokens:
        return ""
    mods: set[str] = set()
    rest: list[str] = []
    for tok in raw_tokens:
        mapped = _MOD_CANON_MAP.get(tok)
        if mapped is not None:
            mods.add(mapped)
        else:
            rest.append(tok)
    ordered = [m for m in _MOD_ORDER if m in mods] + rest
    return "+".join(ordered)


def translate_inactive_chrome_shortcut(
    keys: str,
    *,
    is_chromium: bool,
    is_foreground: bool,
) -> str | None:
    """Translate inactive Chromium browser shortcuts into exact UIA toolbar button names.

    When a Chromium window is inactive (not foreground), posted keyboard shortcuts
    are dropped by Chrome's accelerator table; translating to the corresponding
    UIA toolbar target enables zero-focus-theft background execution.
    Returns ``None`` when foreground, non-Chromium, or unmapped.
    """
    if not is_chromium or is_foreground or not keys:
        return None
    norm = _normalize_shortcut_keys(keys)
    return INACTIVE_CHROME_SHORTCUT_MAP.get(norm)


def _popup_rect_ltrb(popup: Mapping[str, Any]) -> tuple[int, int, int, int] | None:
    """Extract normalized ``(left, top, right, bottom)`` from a popup dict."""
    if all(k in popup for k in ("left", "top", "right", "bottom")):
        l, t, r, b = int(popup["left"]), int(popup["top"]), int(popup["right"]), int(popup["bottom"])
    elif all(k in popup for k in ("x", "y", "w", "h")):
        l, t = int(popup["x"]), int(popup["y"])
        r, b = l + int(popup["w"]), t + int(popup["h"])
    elif "rect" in popup and isinstance(popup["rect"], (tuple, list)) and len(popup["rect"]) == 4:
        l, t, r, b = (int(v) for v in popup["rect"])
    else:
        return None
    if r <= l or b <= t:
        return None
    return (l, t, r, b)


def _visible_popups_topmost(popups: Sequence[dict[str, Any]]) -> list[tuple[dict[str, Any], tuple[int, int, int, int]]]:
    """Filter to visible non-cloaked popups ordered topmost-first."""
    items: list[tuple[int, int, dict[str, Any], tuple[int, int, int, int]]] = []
    has_explicit_z = any(("z" in p or "z_order" in p) for p in popups if isinstance(p, Mapping))
    for idx, popup in enumerate(popups):
        if not isinstance(popup, Mapping):
            continue
        if popup.get("visible", True) is False or popup.get("hidden", False) or popup.get("cloaked", False):
            continue
        rect = _popup_rect_ltrb(popup)
        if rect is None:
            continue
        z_raw = popup.get("z", popup.get("z_order", 0))
        z_val = int(z_raw) if isinstance(z_raw, (int, float)) and not isinstance(z_raw, bool) else 0
        items.append((z_val, idx, popup, rect))
    if has_explicit_z:
        # Higher z is topmost; tie-break preserving front-to-back input order
        items.sort(key=lambda row: (-row[0], row[1]))
    return [(row[2], row[3]) for row in items]


def popup_at(x: int, y: int, popups: Sequence[dict[str, Any]]) -> dict[str, Any] | None:
    """Return the topmost visible popup/menu/dialog covering ``(x, y)``, or ``None``."""
    ix, iy = int(x), int(y)
    for popup, (l, t, r, b) in _visible_popups_topmost(popups):
        if l <= ix < r and t <= iy < b:
            return popup
    return None


def _rects_overlap(a: tuple[int, int, int, int], b: tuple[int, int, int, int]) -> bool:
    return a[0] < b[2] and a[2] > b[0] and a[1] < b[3] and a[3] > b[1]


def beside_popup(
    target_rect: tuple[int, int, int, int],
    popups: Sequence[dict[str, Any]],
    *,
    prefer_side: str = "left",
    margin: int = 12,
    bounds: tuple[int, int, int, int] | None = None,
) -> tuple[int, int] | None:
    """Compute a safe neutral point ``(x, y)`` outside obstructing popups.

    Useful for cleanly dismissing an obstructing dropdown/menu without hitting
    unintended buttons inside it. Returns ``None`` when no visible popups exist
    or no unobstructed neutral point fits within ``bounds``.
    """
    tl, tt, tr, tb = (int(v) for v in target_rect)
    if tr <= tl or tb <= tt:
        return None
    visible = _visible_popups_topmost(popups)
    if not visible:
        return None

    popup_rects = [rect for _, rect in visible]
    obstructing = [r for r in popup_rects if _rects_overlap((tl, tt, tr, tb), r)]
    focus_rects = obstructing if obstructing else popup_rects

    # Bounding boxes of obstructing popups and of all visible popups
    ul = min(r[0] for r in focus_rects)
    ut = min(r[1] for r in focus_rects)
    ur = max(r[2] for r in focus_rects)
    ub = max(r[3] for r in focus_rects)

    al = min(r[0] for r in popup_rects)
    at = min(r[1] for r in popup_rects)
    ar = max(r[2] for r in popup_rects)
    ab = max(r[3] for r in popup_rects)

    gap = max(1, int(margin))
    side_list = ["left", "right", "top", "bottom"]
    pref = (prefer_side or "left").strip().lower()
    if pref in side_list:
        side_order = [pref] + [s for s in side_list if s != pref]
    else:
        side_order = side_list

    # Anchor near target center, clamped into obstructing popup span
    tcx = (tl + tr) // 2
    tcy = (tt + tb) // 2
    anchor_x = max(ul, min(ur - 1, tcx))
    anchor_y = max(ut, min(ub - 1, tcy))

    min_x = bounds[0] if bounds is not None else min(0, tl, al)
    min_y = bounds[1] if bounds is not None else min(0, tt, at)
    max_x = bounds[2] if bounds is not None else None
    max_y = bounds[3] if bounds is not None else None

    def _in_bounds(px: int, py: int, limit: tuple[int, int, int, int] | None = None) -> bool:
        if px < min_x or py < min_y:
            return False
        if max_x is not None and px >= max_x:
            return False
        if max_y is not None and py >= max_y:
            return False
        if limit is not None:
            return limit[0] <= px < limit[2] and limit[1] <= py < limit[3]
        return True

    def _side_point(box: tuple[int, int, int, int], side: str, ax: int, ay: int) -> tuple[int, int]:
        bl, bt, br, bb = box
        if side == "left":
            return (bl - gap, ay)
        if side == "right":
            return (br + gap, ay)
        if side == "top":
            return (ax, bt - gap)
        return (ax, bb + gap)

    # Check whether target_rect acts as an enclosing container (e.g. a window rect)
    target_encloses = tl < ul or tr > ur or tt < ut or tb > ub
    boxes = [(ul, ut, ur, ub)]
    if (al, at, ar, ab) != (ul, ut, ur, ub):
        boxes.append((al, at, ar, ab))

    passes: list[tuple[int, int, int, int] | None] = [(tl, tt, tr, tb), None] if target_encloses else [None]
    for limit_box in passes:
        for box in boxes:
            for side in side_order:
                cx, cy = _side_point(box, side, anchor_x, anchor_y)
                if _in_bounds(cx, cy, limit_box) and popup_at(cx, cy, popups) is None:
                    return (cx, cy)
            # Also try midpoints of box edges if anchor_x/anchor_y collided with another popup
            bx_mid = (box[0] + box[2]) // 2
            by_mid = (box[1] + box[3]) // 2
            for side in side_order:
                cx, cy = _side_point(box, side, bx_mid, by_mid)
                if _in_bounds(cx, cy, limit_box) and popup_at(cx, cy, popups) is None:
                    return (cx, cy)
    return None


def pack_lparam_xy(x: int, y: int) -> int:
    """Pack signed 16-bit client coordinates ``(x, y)`` into Win32 ``LPARAM``."""
    return ((int(y) & 0xFFFF) << 16) | (int(x) & 0xFFFF)


@dataclass
class BackgroundPostResult:
    """Outcome of a Rung 2 background ``PostMessageW`` operation."""

    ok: bool
    target_hwnd: int = 0
    reason: str = ""
    messages: list[tuple[int, int, int, int]] = field(default_factory=list)

    def __bool__(self) -> bool:
        return self.ok


def _default_is_window(hwnd: int) -> bool:
    if not hwnd:
        return False
    u = _get_user32()
    if u is None:
        return False
    return bool(u.IsWindow(ctypes.c_void_p(int(hwnd))))


def _default_window_class(hwnd: int) -> str:
    if not hwnd:
        return ""
    u = _get_user32()
    if u is None:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = int(u.GetClassNameW(ctypes.c_void_p(int(hwnd)), buf, len(buf)))
    return buf.value[: max(0, n)]


def find_chrome_render_widget_hwnd(
    hwnd: int,
    *,
    enum_children_fn: Callable[[int], Sequence[int]] | None = None,
    get_class_fn: Callable[[int], str] | None = None,
) -> int:
    """Locate Chromium's ``Chrome_RenderWidgetHostHWND`` child under ``hwnd`` (or 0)."""
    if not hwnd:
        return 0
    cls_fn = get_class_fn if get_class_fn is not None else _default_window_class
    if cls_fn(hwnd).lower() == CHROME_RENDER_WIDGET_CLASS.lower():
        return int(hwnd)

    children: list[int] = []
    if enum_children_fn is not None:
        children = [int(c) for c in enum_children_fn(hwnd)]
    elif IS_WIN:
        u = _get_user32()
        if u is not None:

            def _cb(child_hwnd: int, _lp: int) -> int:
                if child_hwnd:
                    children.append(int(child_hwnd))
                return 1

            cb = u._cua_wnd_enum_proc(_cb)
            u.EnumChildWindows(ctypes.c_void_p(int(hwnd)), cb, 0)

    for child in children:
        if cls_fn(child).lower() == CHROME_RENDER_WIDGET_CLASS.lower():
            return int(child)
    return 0


def get_gui_focused_child(
    hwnd: int,
    *,
    is_window_fn: Callable[[int], bool] | None = None,
) -> int:
    """Read the target thread's focused child HWND via ``GetGUIThreadInfo`` (NEVER ``AttachThreadInput``)."""
    if not hwnd or not IS_WIN:
        return 0
    u = _get_user32()
    if u is None:
        return 0
    pid = ctypes.c_uint32(0)
    tid = int(u.GetWindowThreadProcessId(ctypes.c_void_p(int(hwnd)), ctypes.byref(pid)))
    if not tid:
        return 0
    gti = GUITHREADINFO()
    gti.cbSize = ctypes.sizeof(GUITHREADINFO)
    if not u.GetGUIThreadInfo(tid, ctypes.byref(gti)):
        return 0
    focused = int(gti.hwndFocus or 0)
    if not focused:
        return 0
    valid_fn = is_window_fn if is_window_fn is not None else _default_is_window
    return focused if valid_fn(focused) else 0


def resolve_background_target_hwnd(
    hwnd: int,
    *,
    kind: str = "click",
    is_chromium: bool | None = None,
    find_chrome_child_fn: Callable[[int], int] | None = None,
    gui_focus_fn: Callable[[int], int] | None = None,
    is_window_fn: Callable[[int], bool] | None = None,
) -> int:
    """Resolve the best background message target HWND without stealing focus.

    - Chromium windows route clicks/scrolls/text to ``Chrome_RenderWidgetHostHWND``.
    - Classic Win32 windows route text (and focused input) via ``GetGUIThreadInfo``.
    - NEVER calls ``AttachThreadInput`` or ``SetForegroundWindow``.
    """
    if not hwnd:
        return 0
    valid_fn = is_window_fn if is_window_fn is not None else _default_is_window
    chrome_fn = find_chrome_child_fn if find_chrome_child_fn is not None else find_chrome_render_widget_hwnd
    focus_fn = gui_focus_fn if gui_focus_fn is not None else get_gui_focused_child

    if is_chromium is not False:
        chrome_child = int(chrome_fn(hwnd) or 0)
        if chrome_child and valid_fn(chrome_child):
            return chrome_child

    if kind in ("text", "key"):
        focused = int(focus_fn(hwnd) or 0)
        if focused and valid_fn(focused):
            return focused
    return int(hwnd)


def _default_post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> bool:
    u = _get_user32()
    if u is None:
        return False
    return bool(u.PostMessageW(ctypes.c_void_p(int(hwnd)), int(msg), int(wparam), int(lparam)))


def _default_screen_to_client(hwnd: int, x: int, y: int) -> tuple[int, int]:
    u = _get_user32()
    if u is None:
        return (int(x), int(y))
    pt = POINT(int(x), int(y))
    if u.ScreenToClient(ctypes.c_void_p(int(hwnd)), ctypes.byref(pt)):
        return (int(pt.x), int(pt.y))
    return (int(x), int(y))


def post_background_click(
    hwnd: int,
    x: int,
    y: int,
    *,
    button: str = "left",
    double: bool = False,
    is_chromium: bool | None = None,
    is_screen_coords: bool = False,
    post_message_fn: Callable[[int, int, int, int], bool] | None = None,
    is_window_fn: Callable[[int], bool] | None = None,
    uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
    find_chrome_child_fn: Callable[[int], int] | None = None,
    gui_focus_fn: Callable[[int], int] | None = None,
    screen_to_client_fn: Callable[[int, int, int], tuple[int, int]] | None = None,
) -> BackgroundPostResult:
    """Post a background mouse click via ``PostMessageW`` without focus theft."""
    valid_fn = is_window_fn if is_window_fn is not None else _default_is_window
    if not hwnd or not valid_fn(int(hwnd)):
        return BackgroundPostResult(ok=False, reason="invalid_window")
    uipi = uipi_checker(int(hwnd))
    if uipi.blocked:
        return BackgroundPostResult(ok=False, reason=uipi.reason or "uipi_blocked")

    target = resolve_background_target_hwnd(
        int(hwnd),
        kind="click",
        is_chromium=is_chromium,
        find_chrome_child_fn=find_chrome_child_fn,
        gui_focus_fn=gui_focus_fn,
        is_window_fn=valid_fn,
    )
    if not target or not valid_fn(target):
        return BackgroundPostResult(ok=False, reason="invalid_target_window")

    cx, cy = (int(x), int(y))
    if is_screen_coords:
        conv_fn = screen_to_client_fn if screen_to_client_fn is not None else _default_screen_to_client
        cx, cy = conv_fn(target, cx, cy)

    lparam = pack_lparam_xy(cx, cy)
    btn = (button or "left").strip().lower()
    if btn == "right":
        down_msg, up_msg, dbl_msg, mk = WM_RBUTTONDOWN, WM_RBUTTONUP, WM_RBUTTONDBLCLK, MK_RBUTTON
    elif btn == "middle":
        down_msg, up_msg, dbl_msg, mk = WM_MBUTTONDOWN, WM_MBUTTONUP, WM_MBUTTONDBLCLK, MK_MBUTTON
    else:
        down_msg, up_msg, dbl_msg, mk = WM_LBUTTONDOWN, WM_LBUTTONUP, WM_LBUTTONDBLCLK, MK_LBUTTON

    seq: list[tuple[int, int, int]] = [
        (WM_MOUSEMOVE, 0, lparam),
        (down_msg, mk, lparam),
        (up_msg, 0, lparam),
    ]
    if double:
        seq.extend([(dbl_msg, mk, lparam), (up_msg, 0, lparam)])

    post_fn = post_message_fn if post_message_fn is not None else _default_post_message
    posted: list[tuple[int, int, int, int]] = []
    for msg, wp, lp in seq:
        if not post_fn(target, msg, wp, lp):
            return BackgroundPostResult(ok=False, target_hwnd=target, reason="post_message_failed", messages=posted)
        posted.append((target, msg, wp, lp))
    return BackgroundPostResult(ok=True, target_hwnd=target, messages=posted)


def post_background_text(
    hwnd: int,
    text: str,
    *,
    is_chromium: bool | None = None,
    post_message_fn: Callable[[int, int, int, int], bool] | None = None,
    is_window_fn: Callable[[int], bool] | None = None,
    uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
    find_chrome_child_fn: Callable[[int], int] | None = None,
    gui_focus_fn: Callable[[int], int] | None = None,
) -> BackgroundPostResult:
    """Post UTF-16LE ``WM_CHAR`` units to a background window without stealing focus."""
    valid_fn = is_window_fn if is_window_fn is not None else _default_is_window
    if not hwnd or not valid_fn(int(hwnd)):
        return BackgroundPostResult(ok=False, reason="invalid_window")
    uipi = uipi_checker(int(hwnd))
    if uipi.blocked:
        return BackgroundPostResult(ok=False, reason=uipi.reason or "uipi_blocked")

    target = resolve_background_target_hwnd(
        int(hwnd),
        kind="text",
        is_chromium=is_chromium,
        find_chrome_child_fn=find_chrome_child_fn,
        gui_focus_fn=gui_focus_fn,
        is_window_fn=valid_fn,
    )
    if not target or not valid_fn(target):
        return BackgroundPostResult(ok=False, reason="invalid_target_window")

    post_fn = post_message_fn if post_message_fn is not None else _default_post_message
    raw = (text or "").encode("utf-16-le")
    posted: list[tuple[int, int, int, int]] = []
    for i in range(0, len(raw), 2):
        code_unit = int.from_bytes(raw[i : i + 2], "little")
        if not post_fn(target, WM_CHAR, code_unit, 1):
            return BackgroundPostResult(ok=False, target_hwnd=target, reason="post_message_failed", messages=posted)
        posted.append((target, WM_CHAR, code_unit, 1))
    return BackgroundPostResult(ok=True, target_hwnd=target, messages=posted)


def post_background_scroll(
    hwnd: int,
    x: int,
    y: int,
    *,
    delta_y: int = 0,
    delta_x: int = 0,
    is_chromium: bool | None = None,
    post_message_fn: Callable[[int, int, int, int], bool] | None = None,
    is_window_fn: Callable[[int], bool] | None = None,
    uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
    find_chrome_child_fn: Callable[[int], int] | None = None,
    gui_focus_fn: Callable[[int], int] | None = None,
) -> BackgroundPostResult:
    """Post ``WM_MOUSEWHEEL`` / ``WM_MOUSEHWHEEL`` to a background window without focus theft."""
    valid_fn = is_window_fn if is_window_fn is not None else _default_is_window
    if not hwnd or not valid_fn(int(hwnd)):
        return BackgroundPostResult(ok=False, reason="invalid_window")
    uipi = uipi_checker(int(hwnd))
    if uipi.blocked:
        return BackgroundPostResult(ok=False, reason=uipi.reason or "uipi_blocked")

    target = resolve_background_target_hwnd(
        int(hwnd),
        kind="scroll",
        is_chromium=is_chromium,
        find_chrome_child_fn=find_chrome_child_fn,
        gui_focus_fn=gui_focus_fn,
        is_window_fn=valid_fn,
    )
    if not target or not valid_fn(target):
        return BackgroundPostResult(ok=False, reason="invalid_target_window")

    post_fn = post_message_fn if post_message_fn is not None else _default_post_message
    lparam = pack_lparam_xy(x, y)
    posted: list[tuple[int, int, int, int]] = []
    if int(delta_y) != 0:
        wparam = (int(delta_y) & 0xFFFF) << 16
        if not post_fn(target, WM_MOUSEWHEEL, wparam, lparam):
            return BackgroundPostResult(ok=False, target_hwnd=target, reason="post_message_failed", messages=posted)
        posted.append((target, WM_MOUSEWHEEL, wparam, lparam))
    if int(delta_x) != 0:
        wparam = (int(delta_x) & 0xFFFF) << 16
        if not post_fn(target, WM_MOUSEHWHEEL, wparam, lparam):
            return BackgroundPostResult(ok=False, target_hwnd=target, reason="post_message_failed", messages=posted)
        posted.append((target, WM_MOUSEHWHEEL, wparam, lparam))
    if not posted:
        return BackgroundPostResult(ok=False, target_hwnd=target, reason="zero_scroll_delta")
    return BackgroundPostResult(ok=True, target_hwnd=target, messages=posted)


# ===========================================================================
# 7. Rung 3 — Strictly Opt-In Sterile Zero-Cookie CDP ONLY
# ===========================================================================

_FORBIDDEN_PROFILE_MARKERS: tuple[str, ...] = (
    "user data",
    "google/chrome",
    "google-chrome",
    "microsoft/edge",
    "microsoft-edge",
    "chromium",
    "mozilla",
    "bravesoftware",
    "appdata/local/google",
    "appdata/local/microsoft/edge",
    "opera software",
    "vivaldi",
    "ui-profile",
    "webview2-profile",
)


def _is_link_or_junction(path: Path) -> bool:
    try:
        if path.is_symlink():
            return True
    except OSError:
        return True
    isjunction = getattr(os.path, "isjunction", None)
    if callable(isjunction):
        try:
            if isjunction(path):
                return True
        except OSError:
            return True
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    attrs = getattr(st, "st_file_attributes", 0)
    return bool(attrs & _FILE_ATTRIBUTE_REPARSE_POINT)


def _has_link_or_junction_in_ancestry(path: Path) -> bool:
    """Return True if *path* or any parent ancestor (pre-resolve) is a symlink or NTFS junction."""
    if _is_link_or_junction(path):
        return True
    abs_path = Path(os.path.abspath(str(path)))
    cur = abs_path
    while cur.parent != cur:
        if _is_link_or_junction(cur):
            return True
        cur = cur.parent
    return False


def _contains_forbidden_profile_marker(path_str: str) -> str | None:
    norm = path_str.replace("\\", "/").lower()
    for marker in _FORBIDDEN_PROFILE_MARKERS:
        if marker in norm:
            return marker
    return None


def is_sterile_profile_path(
    profile_dir: Path | str,
    temp_root: Path | None = None,
) -> tuple[bool, str]:
    """Hard security fence validating that ``profile_dir`` is an isolated Simmy temp profile.

    Rejects:
    - Any path containing ``User Data``, ``Google\\Chrome``, ``google-chrome``,
      ``Microsoft\\Edge``, ``microsoft-edge``, ``chromium``, ``Mozilla``,
      ``BraveSoftware``, ``AppData\\Local\\Google``, ``AppData\\Local\\Microsoft\\Edge``,
      ``ui-profile``, or ``webview2-profile`` (case-insensitive, either slash).
    - Any path traversal (``..``), symlink, or Windows directory junction in
      ``root_path``, ``profile_dir``, or any parent ancestor before resolution.
    - Any path outside Simmy's sterile temp root (and when ``temp_root`` is
      omitted, requires a ``simmy-sterile-cdp-`` directory inside ``tempfile.gettempdir()``).
    """
    raw_str = str(profile_dir or "").strip()
    if not raw_str:
        return (False, "empty_profile_path")

    marker = _contains_forbidden_profile_marker(raw_str)
    if marker is not None:
        return (False, f"forbidden_browser_profile_marker:{marker}")

    raw_path = Path(raw_str)
    if ".." in raw_path.parts:
        return (False, "path_traversal_rejected")

    explicit_root = temp_root is not None
    root_path = Path(temp_root) if temp_root is not None else Path(tempfile.gettempdir())
    if _has_link_or_junction_in_ancestry(root_path):
        return (False, "symlink_or_junction_rejected")
    if _has_link_or_junction_in_ancestry(raw_path):
        return (False, "symlink_or_junction_rejected")

    try:
        root_resolved = root_path.resolve()
        target_resolved = raw_path.resolve()
    except OSError:
        return (False, "path_resolution_failed")

    resolved_marker = _contains_forbidden_profile_marker(str(target_resolved))
    if resolved_marker is not None:
        return (False, f"forbidden_browser_profile_marker:{resolved_marker}")

    if target_resolved == root_resolved or not target_resolved.is_relative_to(root_resolved):
        return (False, "outside_sterile_temp_root")

    # Walk components under root_path to catch intermediate symlinks/junctions
    rel_parts = target_resolved.relative_to(root_resolved).parts
    if not rel_parts:
        return (False, "outside_sterile_temp_root")

    cur = root_resolved
    for part in rel_parts:
        cur = cur / part
        if _is_link_or_junction(cur):
            return (False, "symlink_or_junction_rejected")

    if target_resolved.exists() and not target_resolved.is_dir():
        return (False, "profile_path_is_not_directory")

    if not explicit_root and not any(part.startswith(STERILE_PROFILE_PREFIX) for part in rel_parts):
        return (False, "missing_simmy_sterile_prefix")

    return (True, "ok")


def validate_cdp_endpoint(url: str) -> tuple[bool, str]:
    """Strictly allow ONLY credential-free loopback CDP endpoints on ``127.0.0.1`` or ``[::1]``."""
    raw = (url or "").strip()
    if not raw or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in raw):
        return (False, "invalid_endpoint_characters")
    try:
        parsed = urlsplit(raw)
    except ValueError:
        return (False, "invalid_cdp_url")
    scheme = parsed.scheme.lower()
    if scheme not in ("ws", "http"):
        return (False, f"disallowed_cdp_scheme:{scheme}")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return (False, "cdp_credentials_forbidden")
    host = (parsed.hostname or "").lower()
    if host not in ("127.0.0.1", "::1"):
        return (False, f"non_loopback_cdp_host:{host or 'empty'}")
    try:
        port = parsed.port
    except ValueError:
        return (False, "invalid_cdp_port")
    if port is None or not (1 <= int(port) <= 65535):
        return (False, "missing_or_invalid_cdp_port")
    if scheme == "ws" and not parsed.path.startswith("/"):
        return (False, "missing_ws_path")
    return (True, "ok")


def _discover_chromium_executable() -> Path | None:
    """Locate a local Chromium/Chrome/Edge executable for sterile launch."""
    candidates: list[Path] = []
    if IS_WIN:
        for env_key in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
            base = os.environ.get(env_key)
            if not base:
                continue
            bp = Path(base)
            candidates.append(bp / "Google" / "Chrome" / "Application" / "chrome.exe")
            candidates.append(bp / "Microsoft" / "Edge" / "Application" / "msedge.exe")
    else:
        for name in ("google-chrome", "chromium", "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(Path(found))
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _read_devtools_active_port(profile_dir: Path, *, timeout_s: float = 5.0) -> str:
    """Poll Chrome/Edge's ``DevToolsActivePort`` file inside ``profile_dir`` for loopback WS URL."""
    if _has_link_or_junction_in_ancestry(profile_dir):
        raise PermissionError(f"Refusing symlink or junction profile directory: {profile_dir}")
    port_file = profile_dir / "DevToolsActivePort"
    deadline = time.monotonic() + max(0.1, float(timeout_s))
    while time.monotonic() < deadline:
        if _is_link_or_junction(port_file):
            raise PermissionError(f"Refusing symlink or junction DevToolsActivePort: {port_file}")
        if port_file.is_file():
            with contextlib.suppress(OSError, ValueError, UnicodeDecodeError):
                lines = [ln.strip() for ln in port_file.read_text(encoding="utf-8").splitlines() if ln.strip()]
                if len(lines) >= 2:
                    port = int(lines[0])
                    if 1 <= port <= 65535:
                        ws_path = lines[1] if lines[1].startswith("/") else f"/{lines[1]}"
                        return f"ws://127.0.0.1:{port}{ws_path}"
        time.sleep(0.05)
    raise TimeoutError(f"DevToolsActivePort did not appear in {profile_dir}")


class SterileCDPController:
    """Strictly opt-in sterile zero-cookie CDP browser controller (Rung 3).

    Security Invariants:
    - Refuses ``launch()``, ``connect()``, and ``send_cdp_command()`` with
      ``PermissionError`` whenever ``opt_in=False``.
    - NEVER attaches to existing user browser debug ports.
    - Launches ONLY a Simmy-owned incognito browser with a fresh
      ``tempfile.mkdtemp(prefix="simmy-sterile-cdp-")`` profile directory,
      ``--remote-debugging-address=127.0.0.1``, ``--remote-debugging-port=0``,
      ``--no-first-run``, ``--disable-extensions``, ``--disable-sync``,
      and ``--incognito``.
    - Terminates the process and removes ``profile_dir`` via ``shutil.rmtree`` in ``close()``.
    """

    def __init__(
        self,
        *,
        opt_in: bool = False,
        browser_executable: str | Path | None = None,
        temp_root: Path | None = None,
        process_launcher: Callable[[list[str]], Any] | None = None,
        endpoint_resolver: Callable[[Any, Path], str] | None = None,
        command_transport: Callable[[str, str, dict[str, Any]], dict[str, Any]] | None = None,
    ) -> None:
        self.opt_in: bool = bool(opt_in)
        self._browser_executable = Path(browser_executable) if browser_executable is not None else None
        self._temp_root = Path(temp_root) if temp_root is not None else None
        self._process_launcher = process_launcher
        self._endpoint_resolver = endpoint_resolver
        self._command_transport = command_transport

        self.profile_dir: Path | None = None
        self.endpoint_url: str | None = None
        self.launch_argv: list[str] = []
        self._process: Any = None
        self._owned_session: bool = False
        self._cmd_seq: int = 0
        self._lock = threading.Lock()

    @property
    def is_active(self) -> bool:
        return bool(self.opt_in and self._owned_session and self.endpoint_url and self.profile_dir)

    def _require_opt_in(self) -> None:
        if not self.opt_in:
            raise PermissionError("Sterile CDP is strictly opt-in (opt_in=False); refusing CDP operation.")

    def build_launch_args(self, executable: str | Path, profile_dir: Path) -> list[str]:
        """Validate ``profile_dir`` sterility and construct sterile zero-cookie launch flags."""
        self._require_opt_in()
        ok, reason = is_sterile_profile_path(profile_dir, temp_root=self._temp_root)
        if not ok:
            raise PermissionError(f"Non-sterile CDP profile path rejected: {reason}")
        return [
            str(executable),
            f"--user-data-dir={profile_dir}",
            "--remote-debugging-address=127.0.0.1",
            "--remote-debugging-port=0",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-extensions",
            "--disable-sync",
            "--incognito",
        ]

    def launch(self, *, browser_executable: str | Path | None = None) -> str:
        """Launch a Simmy-owned sterile zero-cookie browser and return its validated loopback CDP URL."""
        self._require_opt_in()
        with self._lock:
            if self._owned_session and self.endpoint_url:
                return self.endpoint_url

            base_dir = str(self._temp_root) if self._temp_root is not None else None
            if self._temp_root is not None:
                root_marker = _contains_forbidden_profile_marker(str(self._temp_root))
                if root_marker is not None:
                    raise PermissionError(
                        f"Refusing non-sterile temp_root: forbidden_browser_profile_marker:{root_marker}"
                    )
                if ".." in self._temp_root.parts:
                    raise PermissionError("Refusing temp_root with path traversal")
                if _has_link_or_junction_in_ancestry(self._temp_root):
                    raise PermissionError("Refusing symlink or junction temp_root")
                self._temp_root.mkdir(parents=True, exist_ok=True)
            profile_dir = Path(tempfile.mkdtemp(prefix=STERILE_PROFILE_PREFIX, dir=base_dir))

            proc: Any = None
            try:
                ok_prof, prof_reason = is_sterile_profile_path(profile_dir, temp_root=self._temp_root)
                if not ok_prof:
                    raise PermissionError(f"Refusing non-sterile profile dir: {prof_reason}")

                exe = (
                    Path(browser_executable)
                    if browser_executable is not None
                    else (self._browser_executable or _discover_chromium_executable())
                )
                if exe is None and self._process_launcher is None:
                    raise FileNotFoundError("No Chromium/Edge executable found for sterile CDP launch")
                exe_str = str(exe) if exe is not None else "chromium"

                argv = self.build_launch_args(exe_str, profile_dir)
                if self._process_launcher is not None:
                    proc = self._process_launcher(argv)
                else:
                    proc = subprocess.Popen(
                        argv,
                        stdout=subprocess.DEVNULL,
                        stderr=subprocess.DEVNULL,
                    )

                if self._endpoint_resolver is not None:
                    endpoint = self._endpoint_resolver(proc, profile_dir)
                else:
                    endpoint = _read_devtools_active_port(profile_dir)

                ok_ep, ep_reason = validate_cdp_endpoint(endpoint)
                if not ok_ep:
                    raise PermissionError(f"Refusing invalid CDP endpoint {endpoint!r}: {ep_reason}")

                self.profile_dir = profile_dir
                self.endpoint_url = endpoint
                self.launch_argv = list(argv)
                self._process = proc
                self._owned_session = True
                return endpoint
            except BaseException:
                self._terminate_process(proc)
                with contextlib.suppress(OSError):
                    shutil.rmtree(profile_dir, ignore_errors=True)
                raise

    def connect(self, endpoint_url: str | None = None) -> str:
        """Verify and return the Simmy-owned sterile CDP endpoint.

        NEVER attaches to external or pre-existing user browser debug ports.
        """
        self._require_opt_in()
        if endpoint_url is not None:
            ok_ep, ep_reason = validate_cdp_endpoint(endpoint_url)
            if not ok_ep:
                raise PermissionError(f"Refusing invalid CDP endpoint {endpoint_url!r}: {ep_reason}")
        if not self._owned_session or not self.endpoint_url or self.profile_dir is None:
            raise PermissionError(
                "Refusing to attach to external or user browser debug port; call launch() for a Simmy-owned session."
            )
        if endpoint_url is not None and endpoint_url != self.endpoint_url:
            raise PermissionError("Refusing to attach to non-owned CDP endpoint URL.")
        ok_prof, prof_reason = is_sterile_profile_path(self.profile_dir, temp_root=self._temp_root)
        if not ok_prof:
            raise PermissionError(f"Profile sterility check failed: {prof_reason}")
        ok_ep, ep_reason = validate_cdp_endpoint(self.endpoint_url)
        if not ok_ep:
            raise PermissionError(f"Invalid CDP endpoint: {ep_reason}")
        return self.endpoint_url

    def send_cdp_command(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        """Send one CDP protocol command over the validated Simmy-owned sterile loopback endpoint."""
        endpoint = self.connect()
        payload_params = dict(params or {})
        if self._command_transport is not None:
            return dict(self._command_transport(endpoint, str(method), payload_params))

        with self._lock:
            self._cmd_seq += 1
            msg_id = self._cmd_seq
        import websockets.sync.client as ws_sync  # type: ignore[import-untyped]

        deadline = time.monotonic() + 5.0
        with ws_sync.connect(endpoint, open_timeout=2.0, close_timeout=1.0) as sock:
            sock.send(json.dumps({"id": msg_id, "method": str(method), "params": payload_params}))
            for _ in range(_MAX_CDP_RECV_FRAMES):
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                raw_reply = sock.recv(timeout=remaining)
                decoded = json.loads(raw_reply)
                if isinstance(decoded, dict) and decoded.get("id") == msg_id:
                    return decoded
            raise TimeoutError(f"CDP command {method!r} (id={msg_id}) did not receive matching response")

    @staticmethod
    def _terminate_process(proc: Any) -> None:
        if proc is None:
            return
        with contextlib.suppress(Exception):
            terminate = getattr(proc, "terminate", None)
            if callable(terminate):
                terminate()
            wait = getattr(proc, "wait", None)
            if callable(wait):
                try:
                    wait(timeout=2.0)
                except Exception:
                    kill = getattr(proc, "kill", None)
                    if callable(kill):
                        kill()

    def close(self) -> None:
        """Terminate the owned sterile browser process and delete its temporary profile directory."""
        with self._lock:
            proc = self._process
            prof = self.profile_dir
            self._process = None
            self.profile_dir = None
            self.endpoint_url = None
            self.launch_argv = []
            self._owned_session = False

        self._terminate_process(proc)
        if prof is not None:
            ok_prof, _ = is_sterile_profile_path(prof, temp_root=self._temp_root)
            if ok_prof and prof.exists():
                shutil.rmtree(prof, ignore_errors=True)

    def __enter__(self) -> SterileCDPController:
        self.launch()
        return self

    def __exit__(self, *args: object) -> None:
        self.close()


# ===========================================================================
# 8. Rung 4 — Polite Foreground Fallback (KEYEVENTF_UNICODE + Human Yield)
# ===========================================================================


def encode_unicode_key_events(text: str) -> list[tuple[int, bool]]:
    """Encode arbitrary Unicode/CJK/emoji text into exact UTF-16LE ``(code_unit, is_key_up)`` pairs.

    Each 16-bit UTF-16LE code unit (including surrogate pairs for non-BMP emoji)
    emits paired ``(unit, False)`` (key-down with ``KEYEVENTF_UNICODE``) followed
    by ``(unit, True)`` (key-up with ``KEYEVENTF_UNICODE | KEYEVENTF_KEYUP``).
    Never uses the clipboard and never drag-selects text.
    """
    if not text:
        return []
    raw = text.encode("utf-16-le")
    events: list[tuple[int, bool]] = []
    for i in range(0, len(raw), 2):
        code_unit = int.from_bytes(raw[i : i + 2], "little")
        events.append((code_unit, False))
        events.append((code_unit, True))
    return events


def decode_unicode_key_events(events: Sequence[tuple[int, bool]]) -> str:
    """Round-trip helper decoding ``encode_unicode_key_events`` output back to Python ``str``."""
    raw = bytearray()
    for code_unit, is_key_up in events:
        if not is_key_up:
            raw.extend(int(code_unit & 0xFFFF).to_bytes(2, "little"))
    return bytes(raw).decode("utf-16-le")


def build_unicode_send_inputs(text: str, *, extra_info: int = OUR_TAG) -> list[INPUT]:
    """Convert ``text`` into tagged Win32 ``INPUT`` structures using ``KEYEVENTF_UNICODE``
    (mapping ``\\n`` -> ``VK_RETURN`` and ``\\t`` -> ``VK_TAB`` for terminal compatibility)."""
    inputs: list[INPUT] = []
    for ch in text:
        if ch == "\r":
            continue
        if ch == "\n":
            for up in (False, True):
                inp = INPUT()
                inp.type = INPUT_KEYBOARD
                inp.ki = KEYBDINPUT(0x0D, 0, KEYEVENTF_KEYUP if up else 0, 0, int(extra_info))
                inputs.append(inp)
            continue
        if ch == "\t":
            for up in (False, True):
                inp = INPUT()
                inp.type = INPUT_KEYBOARD
                inp.ki = KEYBDINPUT(0x09, 0, KEYEVENTF_KEYUP if up else 0, 0, int(extra_info))
                inputs.append(inp)
            continue
        for code_unit, is_key_up in encode_unicode_key_events(ch):
            flags = KEYEVENTF_UNICODE | (KEYEVENTF_KEYUP if is_key_up else 0)
            inp = INPUT()
            inp.type = INPUT_KEYBOARD
            inp.ki = KEYBDINPUT(0, code_unit, flags, 0, int(extra_info))
            inputs.append(inp)
    return inputs


def _default_send_inputs(inputs: Sequence[INPUT]) -> int:
    if not inputs:
        return 0
    u = _get_user32()
    if u is None:
        return 0
    arr = (INPUT * len(inputs))(*inputs)
    return int(u.SendInput(len(inputs), arr, ctypes.sizeof(INPUT)))


def send_foreground_unicode_text(
    text: str,
    *,
    hwnd: int = 0,
    human_yield_ms: int = DEFAULT_HUMAN_YIELD_MS,
    human_yield_checker: Callable[[int], bool] = should_yield_to_human,
    uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
    send_inputs_fn: Callable[[Sequence[INPUT]], int] | None = None,
) -> CuaResult:
    """Politely inject Unicode text via ``SendInput(KEYEVENTF_UNICODE)`` with human-yield & UIPI checks."""
    if human_yield_checker(int(human_yield_ms)):
        return CuaResult(
            ok=False,
            rung=RUNG_YIELDED_HUMAN,
            attempted_rungs=[],
            detail=f"Yielded to active human input (<{human_yield_ms}ms).",
        )
    if hwnd:
        uipi = uipi_checker(int(hwnd))
        if uipi.blocked:
            return CuaResult(
                ok=False,
                rung=RUNG_BLOCKED,
                blocked=True,
                block_reason="uipi_blocked",
                detail=uipi.reason or "Target window is protected by Windows UIPI.",
            )

    inputs = build_unicode_send_inputs(text)
    if not inputs:
        return CuaResult(
            ok=True,
            rung=RUNG_4_FOREGROUND,
            attempted_rungs=[RUNG_4_FOREGROUND],
            data={"method": "unicode_send_input", "events_sent": 0},
        )
    dispatch = send_inputs_fn if send_inputs_fn is not None else _default_send_inputs
    sent = int(dispatch(inputs))
    ok = sent == len(inputs)
    return CuaResult(
        ok=ok,
        rung=RUNG_4_FOREGROUND,
        attempted_rungs=[RUNG_4_FOREGROUND],
        detail="" if ok else f"SendInput injected {sent}/{len(inputs)} Unicode events",
        data={"method": "unicode_send_input", "events_sent": sent},
    )


# ===========================================================================
# 9. Unified 4-Rung CUA Orchestrator
# ===========================================================================


class CuaExecutor:
    """Unified 4-rung background-first desktop automation orchestrator.

    Execution order:
    0. Mandatory pre-checks: ``is_sensitive_element``, ``NegationLock``,
       ``SafetyGate.rule_check`` + confirmation floor, ``check_uipi_access``,
       and ``popup_at`` obstruction check.
    1. Rung 1 — Gated UIA Patterns (zero focus theft, ``AutoSetFocus = False``).
    2. Rung 2 — Background ``PostMessageW`` / ``Chrome_RenderWidgetHostHWND`` +
       inactive Chrome toolbar shortcut translation.
    3. Rung 3 — Strictly opt-in ``SterileCDPController`` (only if ``opt_in=True``
       and an owned sterile session is active).
    4. Rung 4 — Polite Foreground Fallback (``win_audio.should_yield_to_human(250)``
       -> ``KEYEVENTF_UNICODE`` / ``SyntheticTouchController`` / tagged ``SendInput``).
    """

    def __init__(
        self,
        *,
        human_yield_ms: int = DEFAULT_HUMAN_YIELD_MS,
        human_yield_checker: Callable[[int], bool] = should_yield_to_human,
        uipi_checker: Callable[[int], UIPIStatus] = check_uipi_access,
        touch_controller: SyntheticTouchController | None = None,
        cdp_controller: SterileCDPController | None = None,
        oleaut32: Any = None,
        uia_runner: Callable[[CuaAction], bool | dict[str, Any]] | None = None,
        uia_toolbar_invoker: Callable[[int, str], bool] | None = None,
        rung2_runner: Callable[[CuaAction], bool | BackgroundPostResult] | None = None,
        rung3_runner: Callable[[CuaAction, SterileCDPController], bool | dict[str, Any]] | None = None,
        rung4_runner: Callable[[CuaAction], bool | dict[str, Any]] | None = None,
        post_message_fn: Callable[[int, int, int, int], bool] | None = None,
        is_window_fn: Callable[[int], bool] | None = None,
        find_chrome_child_fn: Callable[[int], int] | None = None,
        gui_focus_fn: Callable[[int], int] | None = None,
        screen_to_client_fn: Callable[[int, int, int], tuple[int, int]] | None = None,
        get_system_metrics_fn: Callable[[int], int] | None = None,
        send_inputs_fn: Callable[[Sequence[INPUT]], int] | None = None,
    ) -> None:
        self.human_yield_ms = max(0, int(human_yield_ms))
        self._human_yield_checker = human_yield_checker
        self._uipi_checker = uipi_checker
        self.touch = touch_controller if touch_controller is not None else SyntheticTouchController()
        self.cdp = cdp_controller
        self._oleaut32 = oleaut32
        self._uia_runner = uia_runner
        self._uia_toolbar_invoker = uia_toolbar_invoker
        self._rung2_runner = rung2_runner
        self._rung3_runner = rung3_runner
        self._rung4_runner = rung4_runner
        self._post_message_fn = post_message_fn
        self._is_window_fn = is_window_fn
        self._find_chrome_child_fn = find_chrome_child_fn
        self._gui_focus_fn = gui_focus_fn
        self._screen_to_client_fn = screen_to_client_fn
        self._get_system_metrics_fn = get_system_metrics_fn
        self._send_inputs_fn = send_inputs_fn

    def _resolve_uia_pattern_op(self, action: CuaAction) -> str | None:
        op = (action.op or "").strip().lower()
        if op in ("invoke", "set_value", "toggle", "select", "scroll_into_view"):
            return op
        if op in ("type", "fill", "fill_field"):
            return "set_value"
        if op == "click":
            role = str((action.target_element or {}).get("role") or "").strip().lower()
            if role == "checkbox":
                return "toggle"
            if role in ("tabitem", "listitem", "radiobutton", "treeitem"):
                return "select"
            return "invoke"
        return None

    def _try_rung1(self, action: CuaAction) -> tuple[bool, bool, dict[str, Any]]:
        """Attempt Rung 1 (UIA Patterns). Returns ``(attempted, succeeded, data)``."""
        pattern_op = self._resolve_uia_pattern_op(action)
        if pattern_op is None:
            return (False, False, {})
        if self._uia_runner is not None:
            raw = self._uia_runner(action)
            if isinstance(raw, dict):
                return (True, bool(raw.get("ok", False)), raw)
            return (True, bool(raw), {"pattern": pattern_op})
        if not action.elem_ptr:
            return (False, False, {})
        res = execute_uia_pattern(
            pattern_op,
            action.elem_ptr,
            text=action.text,
            oleaut32=self._oleaut32,
            hwnd=action.hwnd,
            target=action.target,
            target_element=action.target_element,
            confirmed=action.confirmed,
            uipi_checker=self._uipi_checker,
        )
        return (True, res.ok, res.data)

    def _try_rung2(self, action: CuaAction) -> tuple[bool, bool, dict[str, Any]]:
        """Attempt Rung 2 (Background PostMessageW / Inactive Chrome toolbar). Returns ``(attempted, ok, data)``."""
        op = (action.op or "").strip().lower()

        # Inactive Chromium hotkey -> UIA toolbar target translation
        if op in ("press", "key", "hotkey"):
            toolbar_target = translate_inactive_chrome_shortcut(
                action.keys,
                is_chromium=action.is_chromium,
                is_foreground=action.is_foreground,
            )
            if toolbar_target is not None:
                if self._uia_toolbar_invoker is not None:
                    ok = bool(self._uia_toolbar_invoker(action.hwnd, toolbar_target))
                    return (
                        True,
                        ok,
                        {"translated_shortcut": action.keys, "toolbar_target": toolbar_target},
                    )
                if self._rung2_runner is not None:
                    raw = self._rung2_runner(action)
                    ok = bool(raw)
                    return (
                        True,
                        ok,
                        {"translated_shortcut": action.keys, "toolbar_target": toolbar_target},
                    )
                return (
                    True,
                    False,
                    {"translated_shortcut": action.keys, "toolbar_target": toolbar_target},
                )
            return (False, False, {})

        if self._rung2_runner is not None:
            if op in ("click", "double", "right_click", "type", "set_value", "fill", "fill_field", "scroll"):
                raw = self._rung2_runner(action)
                if isinstance(raw, BackgroundPostResult):
                    return (True, raw.ok, {"target_hwnd": raw.target_hwnd, "messages": raw.messages})
                return (True, bool(raw), {})
            return (False, False, {})

        if not action.hwnd:
            return (False, False, {})

        if op in ("click", "double", "right_click") and action.x is not None and action.y is not None:
            btn = "right" if op == "right_click" else action.button
            res = post_background_click(
                action.hwnd,
                action.x,
                action.y,
                button=btn,
                double=(op == "double"),
                is_chromium=action.is_chromium,
                is_screen_coords=action.is_screen_coords,
                post_message_fn=self._post_message_fn,
                is_window_fn=self._is_window_fn,
                uipi_checker=self._uipi_checker,
                find_chrome_child_fn=self._find_chrome_child_fn,
                gui_focus_fn=self._gui_focus_fn,
                screen_to_client_fn=self._screen_to_client_fn,
            )
            return (True, res.ok, {"target_hwnd": res.target_hwnd, "messages": res.messages, "reason": res.reason})

        if op in ("type", "set_value", "fill", "fill_field") and action.text:
            res = post_background_text(
                action.hwnd,
                action.text,
                is_chromium=action.is_chromium,
                post_message_fn=self._post_message_fn,
                is_window_fn=self._is_window_fn,
                uipi_checker=self._uipi_checker,
                find_chrome_child_fn=self._find_chrome_child_fn,
                gui_focus_fn=self._gui_focus_fn,
            )
            return (True, res.ok, {"target_hwnd": res.target_hwnd, "messages": res.messages, "reason": res.reason})

        if op == "scroll" and action.x is not None and action.y is not None:
            res = post_background_scroll(
                action.hwnd,
                action.x,
                action.y,
                delta_y=action.dy,
                delta_x=action.dx,
                is_chromium=action.is_chromium,
                post_message_fn=self._post_message_fn,
                is_window_fn=self._is_window_fn,
                uipi_checker=self._uipi_checker,
                find_chrome_child_fn=self._find_chrome_child_fn,
                gui_focus_fn=self._gui_focus_fn,
            )
            return (True, res.ok, {"target_hwnd": res.target_hwnd, "messages": res.messages, "reason": res.reason})

        return (False, False, {})

    def _try_rung3(self, action: CuaAction) -> tuple[bool, bool, dict[str, Any]]:
        """Attempt Rung 3 ONLY when ``self.cdp`` is explicitly ``opt_in=True`` and active."""
        if self.cdp is None or not self.cdp.opt_in or not self.cdp.is_active:
            return (False, False, {})

        if self._rung3_runner is not None:
            raw = self._rung3_runner(action, self.cdp)
            if isinstance(raw, dict):
                return (True, bool(raw.get("ok", False)), raw)
            return (True, bool(raw), {})

        op = (action.op or "").strip().lower()
        try:
            if action.cdp_method:
                reply = self.cdp.send_cdp_command(action.cdp_method, action.cdp_params)
                return (True, "error" not in reply, {"cdp_reply": reply})
            if op in ("navigate", "url") and (action.url or action.text):
                reply = self.cdp.send_cdp_command("Page.navigate", {"url": action.url or action.text})
                return (True, "error" not in reply, {"cdp_reply": reply})
            if op in ("type", "set_value", "fill", "fill_field") and action.text:
                reply = self.cdp.send_cdp_command("Input.insertText", {"text": action.text})
                return (True, "error" not in reply, {"cdp_reply": reply})
            if op in ("click", "double", "right_click") and action.x is not None and action.y is not None:
                btn = "right" if op == "right_click" else action.button
                clicks = 2 if op == "double" else 1
                self.cdp.send_cdp_command(
                    "Input.dispatchMouseEvent",
                    {"type": "mousePressed", "x": action.x, "y": action.y, "button": btn, "clickCount": clicks},
                )
                reply = self.cdp.send_cdp_command(
                    "Input.dispatchMouseEvent",
                    {"type": "mouseReleased", "x": action.x, "y": action.y, "button": btn, "clickCount": clicks},
                )
                return (True, "error" not in reply, {"cdp_reply": reply})
        except Exception as exc:
            return (True, False, {"error": str(exc)})
        return (False, False, {})

    def _try_rung4(self, action: CuaAction) -> CuaResult:
        """Attempt Rung 4 (Polite Foreground Unicode / Synthetic Touch) respecting human yield."""
        if self._human_yield_checker(self.human_yield_ms):
            return CuaResult(
                ok=False,
                rung=RUNG_YIELDED_HUMAN,
                detail=f"Yielded to active human input (<{self.human_yield_ms}ms).",
            )
        if action.hwnd:
            uipi = self._uipi_checker(int(action.hwnd))
            if uipi.blocked:
                return CuaResult(
                    ok=False,
                    rung=RUNG_BLOCKED,
                    blocked=True,
                    block_reason="uipi_blocked",
                    detail=uipi.reason or "Target window is protected by Windows UIPI.",
                )

        if self._rung4_runner is not None:
            raw = self._rung4_runner(action)
            if isinstance(raw, dict):
                return CuaResult(ok=bool(raw.get("ok", False)), rung=RUNG_4_FOREGROUND, data=raw)
            return CuaResult(ok=bool(raw), rung=RUNG_4_FOREGROUND)

        op = (action.op or "").strip().lower()
        if op in ("stroke", "draw") and action.points:
            count = self.touch.stroke(action.points, vleft=action.vleft, vtop=action.vtop)
            return CuaResult(
                ok=count > 0,
                rung=RUNG_4_FOREGROUND,
                data={"method": "synthetic_touch", "events_injected": count},
            )
        if (op == "tap" or (op == "click" and action.use_touch)) and action.x is not None and action.y is not None:
            count = self.touch.tap((action.x, action.y), vleft=action.vleft, vtop=action.vtop)
            return CuaResult(
                ok=count > 0,
                rung=RUNG_4_FOREGROUND,
                data={"method": "synthetic_touch", "events_injected": count},
            )
        if op in ("type", "set_value", "fill", "fill_field"):
            return send_foreground_unicode_text(
                action.text,
                hwnd=action.hwnd,
                human_yield_ms=self.human_yield_ms,
                human_yield_checker=lambda _ms: False,  # Already verified above
                uipi_checker=self._uipi_checker,
                send_inputs_fn=self._send_inputs_fn,
            )
        if op in ("click", "double", "right_click") and action.x is not None and action.y is not None:
            btn = "right" if op == "right_click" else (action.button or "left").strip().lower()
            if btn == "right":
                down_flag, up_flag = MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP
            elif btn == "middle":
                down_flag, up_flag = MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP
            else:
                down_flag, up_flag = MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP

            vleft, vtop, vwidth, vheight = resolve_virtual_screen_metrics(
                action.vleft,
                action.vtop,
                get_system_metrics_fn=self._get_system_metrics_fn or self.touch._get_system_metrics_fn,
            )
            nx = max(0, min(65535, int(round(((int(action.x) - vleft) * 65535) / max(1, vwidth - 1)))))
            ny = max(0, min(65535, int(round(((int(action.y) - vtop) * 65535) / max(1, vheight - 1)))))

            clicks = 2 if op == "double" else 1
            inputs: list[INPUT] = []
            move_inp = INPUT()
            move_inp.type = INPUT_MOUSE
            move_inp.mi = MOUSEINPUT(
                nx,
                ny,
                0,
                MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK,
                0,
                OUR_TAG,
            )
            inputs.append(move_inp)
            for _ in range(clicks):
                for flag in (down_flag, up_flag):
                    inp = INPUT()
                    inp.type = INPUT_MOUSE
                    inp.mi = MOUSEINPUT(0, 0, 0, flag, 0, OUR_TAG)
                    inputs.append(inp)
            dispatch = self._send_inputs_fn if self._send_inputs_fn is not None else _default_send_inputs
            sent = int(dispatch(inputs))
            return CuaResult(
                ok=sent == len(inputs),
                rung=RUNG_4_FOREGROUND,
                data={"method": "send_input_mouse", "events_sent": sent},
            )

        return CuaResult(
            ok=False,
            rung=RUNG_4_FOREGROUND,
            detail=f"No foreground handler available for op={op!r}",
        )

    def execute(
        self,
        action: CuaAction,
        *,
        safety_gate: Any = None,
        negation_lock: Any = None,
    ) -> CuaResult:
        """Execute ``action`` down the 4-rung ladder with mandatory pre-execution security gates."""
        blocked = check_cua_gates(
            action,
            safety_gate=safety_gate,
            negation_lock=negation_lock,
            uipi_checker=self._uipi_checker,
            check_popups=True,
        )
        if blocked is not None:
            return blocked

        attempted: list[str] = []

        # Rung 1 — Gated UIA Patterns (Zero Focus Theft)
        r1_tried, r1_ok, r1_data = self._try_rung1(action)
        if r1_tried:
            attempted.append(RUNG_1_UIA)
            if r1_ok:
                return CuaResult(ok=True, rung=RUNG_1_UIA, attempted_rungs=attempted, data=r1_data)

        # Rung 2 — Background PostMessageW / Chrome_RenderWidgetHostHWND / Chrome Toolbar
        r2_tried, r2_ok, r2_data = self._try_rung2(action)
        if r2_tried:
            attempted.append(RUNG_2_POSTMESSAGE)
            if r2_ok:
                return CuaResult(ok=True, rung=RUNG_2_POSTMESSAGE, attempted_rungs=attempted, data=r2_data)

        # Rung 3 — Strictly Opt-In Sterile Zero-Cookie CDP ONLY
        r3_tried, r3_ok, r3_data = self._try_rung3(action)
        if r3_tried:
            attempted.append(RUNG_3_STERILE_CDP)
            if r3_ok:
                return CuaResult(ok=True, rung=RUNG_3_STERILE_CDP, attempted_rungs=attempted, data=r3_data)

        # Rung 4 — Polite Foreground Fallback (KEYEVENTF_UNICODE / Synthetic Touch)
        if not action.allow_foreground:
            return CuaResult(
                ok=False,
                rung="none",
                attempted_rungs=attempted,
                detail="All background rungs failed and foreground fallback is disabled.",
            )

        r4_res = self._try_rung4(action)
        if r4_res.rung == RUNG_YIELDED_HUMAN or r4_res.blocked:
            r4_res.attempted_rungs = list(attempted)
            return r4_res
        attempted.append(RUNG_4_FOREGROUND)
        r4_res.attempted_rungs = attempted
        return r4_res

    def close(self) -> None:
        """Release synthetic touch device and sterile CDP session cleanly."""
        self.touch.close()
        if self.cdp is not None:
            self.cdp.close()


__all__ = [
    "ALLOWED_CDP_METHODS",
    "BackgroundPostResult",
    "CHROME_RENDER_WIDGET_CLASS",
    "CuaAction",
    "CuaExecutor",
    "CuaResult",
    "DEFAULT_HUMAN_YIELD_MS",
    "GUITHREADINFO",
    "HARDWAREINPUT",
    "INACTIVE_CHROME_SHORTCUT_MAP",
    "INPUT",
    "INPUT_KEYBOARD",
    "INPUT_MOUSE",
    "IS_WIN",
    "KEYBDINPUT",
    "KEYEVENTF_EXTENDEDKEY",
    "KEYEVENTF_KEYUP",
    "KEYEVENTF_UNICODE",
    "MK_LBUTTON",
    "MK_MBUTTON",
    "MK_RBUTTON",
    "MOUSEEVENTF_ABSOLUTE",
    "MOUSEEVENTF_LEFTDOWN",
    "MOUSEEVENTF_LEFTUP",
    "MOUSEEVENTF_MIDDLEDOWN",
    "MOUSEEVENTF_MIDDLEUP",
    "MOUSEEVENTF_MOVE",
    "MOUSEEVENTF_RIGHTDOWN",
    "MOUSEEVENTF_RIGHTUP",
    "MOUSEEVENTF_VIRTUALDESK",
    "MOUSEINPUT",
    "POINT",
    "POINTER_FEEDBACK_DEFAULT",
    "POINTER_FEEDBACK_INDIRECT",
    "POINTER_FEEDBACK_NONE",
    "POINTER_FLAG_DOWN",
    "POINTER_FLAG_INCONTACT",
    "POINTER_FLAG_INRANGE",
    "POINTER_FLAG_NEW",
    "POINTER_FLAG_NONE",
    "POINTER_FLAG_PRIMARY",
    "POINTER_FLAG_UP",
    "POINTER_FLAG_UPDATE",
    "POINTER_INFO",
    "POINTER_PEN_INFO",
    "POINTER_TOUCH_INFO",
    "POINTER_TYPE_INFO",
    "PT_MOUSE",
    "PT_PEN",
    "PT_POINTER",
    "PT_TOUCH",
    "PT_TOUCHPAD",
    "RECT",
    "RUNG_1_UIA",
    "RUNG_2_POSTMESSAGE",
    "RUNG_3_STERILE_CDP",
    "RUNG_4_FOREGROUND",
    "RUNG_BLOCKED",
    "RUNG_YIELDED_HUMAN",
    "SM_CXVIRTUALSCREEN",
    "SM_CYVIRTUALSCREEN",
    "SM_XVIRTUALSCREEN",
    "SM_YVIRTUALSCREEN",
    "STERILE_PROFILE_PREFIX",
    "SterileCDPController",
    "SyntheticTouchController",
    "TOUCH_MASK_CONTACTAREA",
    "TOUCH_MASK_NONE",
    "TOUCH_MASK_ORIENTATION",
    "TOUCH_MASK_PRESSURE",
    "WHEEL_DELTA",
    "WM_CHAR",
    "WM_KEYDOWN",
    "WM_KEYUP",
    "WM_LBUTTONDBLCLK",
    "WM_LBUTTONDOWN",
    "WM_LBUTTONUP",
    "WM_MBUTTONDBLCLK",
    "WM_MBUTTONDOWN",
    "WM_MBUTTONUP",
    "WM_MOUSEHWHEEL",
    "WM_MOUSEMOVE",
    "WM_MOUSEWHEEL",
    "WM_RBUTTONDBLCLK",
    "WM_RBUTTONDOWN",
    "WM_RBUTTONUP",
    "beside_popup",
    "build_touch_pointer_info",
    "build_unicode_send_inputs",
    "check_cua_gates",
    "compute_touch_offset",
    "create_zero_focus_uia2",
    "decode_unicode_key_events",
    "disable_uia2_auto_set_focus",
    "encode_unicode_key_events",
    "execute_uia_pattern",
    "find_chrome_render_widget_hwnd",
    "get_gui_focused_child",
    "is_sterile_profile_path",
    "pack_lparam_xy",
    "popup_at",
    "post_background_click",
    "post_background_scroll",
    "post_background_text",
    "resolve_background_target_hwnd",
    "resolve_virtual_origin",
    "resolve_virtual_screen_metrics",
    "send_foreground_unicode_text",
    "translate_inactive_chrome_shortcut",
    "validate_cdp_endpoint",
]
