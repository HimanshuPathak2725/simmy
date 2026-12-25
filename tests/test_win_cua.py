"""Comprehensive cross-platform ABI, mock-COM, failover & security tests for ``simmy.win_cua``.

Runs 100% offline on Linux/macOS/Windows with 0 skips and ZERO unsigned binaries.
"""

from __future__ import annotations

import ast
import ctypes
from pathlib import Path
from typing import Any

import pytest

import simmy.win_cua as win_cua
from simmy._win32 import OUR_TAG
from simmy.brain.guards import NegationLock
from simmy.safety.gate import SafetyGate
from simmy.win_capture import (
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    UIPIStatus,
)
from simmy.win_cua import (
    ALLOWED_CDP_METHODS,
    CHROME_RENDER_WIDGET_CLASS,
    GUITHREADINFO,
    INACTIVE_CHROME_SHORTCUT_MAP,
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYBDINPUT,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MK_LBUTTON,
    MOUSEEVENTF_ABSOLUTE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MOVE,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_VIRTUALDESK,
    MOUSEINPUT,
    POINT,
    POINTER_FEEDBACK_DEFAULT,
    POINTER_FLAG_DOWN,
    POINTER_FLAG_INCONTACT,
    POINTER_FLAG_INRANGE,
    POINTER_FLAG_PRIMARY,
    POINTER_FLAG_UP,
    POINTER_FLAG_UPDATE,
    POINTER_INFO,
    POINTER_PEN_INFO,
    POINTER_TOUCH_INFO,
    POINTER_TYPE_INFO,
    PT_TOUCH,
    RECT,
    RUNG_1_UIA,
    RUNG_2_POSTMESSAGE,
    RUNG_3_STERILE_CDP,
    RUNG_4_FOREGROUND,
    RUNG_BLOCKED,
    RUNG_YIELDED_HUMAN,
    SM_CXVIRTUALSCREEN,
    SM_CYVIRTUALSCREEN,
    SM_XVIRTUALSCREEN,
    SM_YVIRTUALSCREEN,
    STERILE_PROFILE_PREFIX,
    TOUCH_MASK_CONTACTAREA,
    TOUCH_MASK_ORIENTATION,
    TOUCH_MASK_PRESSURE,
    WM_CHAR,
    WM_LBUTTONDOWN,
    WM_LBUTTONUP,
    WM_MOUSEMOVE,
    WM_MOUSEWHEEL,
    CuaAction,
    CuaExecutor,
    CuaResult,
    SterileCDPController,
    SyntheticTouchController,
    beside_popup,
    build_touch_pointer_info,
    build_unicode_send_inputs,
    check_cua_gates,
    compute_touch_offset,
    create_zero_focus_uia2,
    decode_unicode_key_events,
    encode_unicode_key_events,
    execute_uia_pattern,
    find_chrome_render_widget_hwnd,
    is_sterile_profile_path,
    pack_lparam_xy,
    popup_at,
    post_background_click,
    post_background_scroll,
    post_background_text,
    resolve_virtual_origin,
    send_foreground_unicode_text,
    translate_inactive_chrome_shortcut,
    validate_cdp_endpoint,
)
from simmy.win_uia import (
    ES_PASSWORD,
    STATE_SYSTEM_PROTECTED,
    VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
    VTABLE_ELEM_SET_FOCUS,
    VTABLE_INVOKE_INVOKE,
    VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW,
    VTABLE_SELECTION_ITEM_SELECT,
    VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE,
    VTABLE_TOGGLE_TOGGLE,
    VTABLE_UIA2_PUT_AUTO_SET_FOCUS,
    VTABLE_UIA2_PUT_CONNECTION_TIMEOUT,
    VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT,
    VTABLE_UNKNOWN_RELEASE,
    VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY,
    VTABLE_VALUE_SET_VALUE,
    ToggleState_On,
    UIA_EditControlTypeId,
    UIA_InvokePatternId,
    UIA_ScrollItemPatternId,
    UIA_SelectionItemPatternId,
    UIA_TogglePatternId,
    UIA_ValuePatternId,
)

_COM_FN = ctypes.WINFUNCTYPE if win_cua.IS_WIN else ctypes.CFUNCTYPE  # type: ignore[attr-defined]


class _ComObject(ctypes.Structure):
    _fields_ = [("lpVtbl", ctypes.c_void_p)]


def _uipi_ok(_hwnd: int) -> UIPIStatus:
    return UIPIStatus(
        blocked=False,
        target_elevated=False,
        self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_ui_access=False,
        reason="",
    )


def _uipi_blocked(_hwnd: int) -> UIPIStatus:
    return UIPIStatus(
        blocked=True,
        target_elevated=True,
        self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_integrity_rid=SECURITY_MANDATORY_HIGH_RID,
        target_ui_access=False,
        reason="Target window runs with higher privilege (UIPI blocked).",
    )


# ===========================================================================
# 1. Fixed-Width Win32 Synthetic Touch & Input ABI Tests
# ===========================================================================


def test_win32_synthetic_touch_abi_sizes_and_offsets() -> None:
    assert ctypes.sizeof(ctypes.c_void_p) == 8, "Expected 64-bit test platform for x64 WinSDK ABI checks"

    assert ctypes.sizeof(POINT) == 8
    assert ctypes.sizeof(RECT) == 16

    # POINTER_INFO: 96 bytes on x64, PerformanceCount at offset 80
    assert ctypes.sizeof(POINTER_INFO) == 96
    assert POINTER_INFO.pointerType.offset == 0
    assert POINTER_INFO.pointerId.offset == 4
    assert POINTER_INFO.frameId.offset == 8
    assert POINTER_INFO.pointerFlags.offset == 12
    assert POINTER_INFO.sourceDevice.offset == 16
    assert POINTER_INFO.hwndTarget.offset == 24
    assert POINTER_INFO.ptPixelLocation.offset == 32
    assert POINTER_INFO.ptHimetricLocation.offset == 40
    assert POINTER_INFO.ptPixelLocationRaw.offset == 48
    assert POINTER_INFO.ptHimetricLocationRaw.offset == 56
    assert POINTER_INFO.dwTime.offset == 64
    assert POINTER_INFO.historyCount.offset == 68
    assert POINTER_INFO.InputData.offset == 72
    assert POINTER_INFO.dwKeyStates.offset == 76
    assert POINTER_INFO.PerformanceCount.offset == 80
    assert POINTER_INFO.ButtonChangeType.offset == 88

    # POINTER_TOUCH_INFO (144B), POINTER_PEN_INFO (120B), POINTER_TYPE_INFO (152B, u at offset 8)
    assert ctypes.sizeof(POINTER_TOUCH_INFO) == 144
    assert POINTER_TOUCH_INFO.touchFlags.offset == 96
    assert POINTER_TOUCH_INFO.touchMask.offset == 100
    assert POINTER_TOUCH_INFO.rcContact.offset == 104
    assert POINTER_TOUCH_INFO.rcContactRaw.offset == 120
    assert POINTER_TOUCH_INFO.orientation.offset == 136
    assert POINTER_TOUCH_INFO.pressure.offset == 140

    assert ctypes.sizeof(POINTER_PEN_INFO) == 120
    assert POINTER_PEN_INFO.tiltX.offset == 112
    assert POINTER_PEN_INFO.tiltY.offset == 116

    assert ctypes.sizeof(POINTER_TYPE_INFO) == 152
    assert POINTER_TYPE_INFO.type.offset == 0
    assert POINTER_TYPE_INFO.u.offset == 8

    # GUITHREADINFO & SendInput structs
    assert ctypes.sizeof(GUITHREADINFO) == 72
    assert GUITHREADINFO.hwndFocus.offset == 16
    assert ctypes.sizeof(MOUSEINPUT) == 32
    assert ctypes.sizeof(KEYBDINPUT) == 24
    assert ctypes.sizeof(INPUT) == 40


def test_synthetic_touch_constants() -> None:
    assert PT_TOUCH == 2
    assert POINTER_FLAG_DOWN == 0x10000
    assert POINTER_FLAG_UPDATE == 0x20000
    assert POINTER_FLAG_UP == 0x40000
    assert POINTER_FLAG_INRANGE == 0x2
    assert POINTER_FLAG_INCONTACT == 0x4
    assert POINTER_FLAG_PRIMARY == 0x10
    assert TOUCH_MASK_CONTACTAREA == 0x1
    assert TOUCH_MASK_ORIENTATION == 0x2
    assert TOUCH_MASK_PRESSURE == 0x4
    assert SM_XVIRTUALSCREEN == 76
    assert SM_YVIRTUALSCREEN == 77


# ===========================================================================
# 2. Synthetic Touch Offset, Paired Injection, Guaranteed Lift & Cleanup
# ===========================================================================


def test_compute_touch_offset_negative_multi_monitor() -> None:
    assert compute_touch_offset(0, -255) == (0, 255)
    assert compute_touch_offset(-1920, -255) == (1920, 255)
    assert compute_touch_offset(0, 0) == (0, 0)
    assert compute_touch_offset(100, -50) == (-100, 50)

    # Resolve virtual origin via injectable GetSystemMetrics hook
    metrics = {SM_XVIRTUALSCREEN: -1280, SM_YVIRTUALSCREEN: -255}
    assert resolve_virtual_origin(None, None, get_system_metrics_fn=metrics.__getitem__) == (-1280, -255)

    pti = build_touch_pointer_info(
        100,
        -55,
        flags=POINTER_FLAG_DOWN | POINTER_FLAG_INRANGE | POINTER_FLAG_INCONTACT | POINTER_FLAG_PRIMARY,
        vleft=0,
        vtop=-255,
        contact_radius=3,
    )
    assert pti.type == PT_TOUCH
    assert pti.touchInfo.pointerInfo.ptPixelLocation.x == 100
    assert pti.touchInfo.pointerInfo.ptPixelLocation.y == 200
    assert pti.touchInfo.rcContact.left == 97
    assert pti.touchInfo.rcContact.top == 197
    assert pti.touchInfo.rcContact.right == 103
    assert pti.touchInfo.rcContact.bottom == 203


def test_synthetic_touch_stroke_and_tap_lifecycle() -> None:
    created: list[tuple[int, int, int]] = []
    injected: list[tuple[int, int, int, int]] = []
    destroyed: list[int] = []
    sleeps: list[float] = []

    def _create(pt: int, max_cnt: int, mode: int) -> int:
        created.append((pt, max_cnt, mode))
        return 0x55AA

    def _inject(handle: int, pti: POINTER_TYPE_INFO, count: int) -> bool:
        assert count == 1
        pi = pti.u.touchInfo.pointerInfo
        injected.append((handle, pi.pointerFlags, pi.ptPixelLocation.x, pi.ptPixelLocation.y))
        return True

    def _destroy(handle: int) -> None:
        destroyed.append(handle)

    ctrl = SyntheticTouchController(
        create_device_fn=_create,
        inject_fn=_inject,
        destroy_device_fn=_destroy,
        sleep_fn=sleeps.append,
    )
    count = ctrl.stroke([(10, -255), (20, -155), (30, 0)], vleft=0, vtop=-255, step_delay_s=0.004)
    assert count == 4
    assert created == [(PT_TOUCH, 1, POINTER_FEEDBACK_DEFAULT)]
    assert sleeps == [0.004, 0.004]
    assert injected == [
        (0x55AA, SyntheticTouchController.DOWN_FLAGS, 10, 0),
        (0x55AA, SyntheticTouchController.UPDATE_FLAGS, 20, 100),
        (0x55AA, SyntheticTouchController.UPDATE_FLAGS, 30, 255),
        (0x55AA, SyntheticTouchController.UP_FLAGS, 30, 255),
    ]

    injected.clear()
    tap_count = ctrl.tap((40, -55), vleft=0, vtop=-255)
    assert tap_count == 2
    assert injected == [
        (0x55AA, SyntheticTouchController.DOWN_FLAGS, 40, 200),
        (0x55AA, SyntheticTouchController.UP_FLAGS, 40, 200),
    ]

    ctrl.close()
    ctrl.close()  # idempotent
    assert destroyed == [0x55AA]
    assert ctrl.device_handle == 0


def test_synthetic_touch_guarantees_up_lift_when_mid_stroke_check_raises() -> None:
    events: list[tuple[int, int, int]] = []
    destroyed: list[int] = []

    def _inject(_handle: int, pti: POINTER_TYPE_INFO, _count: int) -> bool:
        pi = pti.u.touchInfo.pointerInfo
        events.append((pi.pointerFlags, pi.ptPixelLocation.x, pi.ptPixelLocation.y))
        return True

    def _check(step_idx: int, _pt: tuple[int, int]) -> None:
        if step_idx == 2:
            raise RuntimeError("mid-stroke human takeover abort")

    with SyntheticTouchController(
        create_device_fn=lambda *_: 0x7777,
        inject_fn=_inject,
        destroy_device_fn=destroyed.append,
        sleep_fn=lambda _s: None,
    ) as ctrl:
        with pytest.raises(RuntimeError, match="human takeover"):
            ctrl.stroke([(10, 10), (20, 20), (30, 30), (40, 40)], vleft=0, vtop=-255, check_fn=_check)

    # DOWN at (10, 265) -> UPDATE at (20, 275) -> check raises on step 2 -> UP STILL LIFTED at (20, 275)!
    assert events == [
        (SyntheticTouchController.DOWN_FLAGS, 10, 265),
        (SyntheticTouchController.UPDATE_FLAGS, 20, 275),
        (SyntheticTouchController.UP_FLAGS, 20, 275),
    ]
    assert destroyed == [0x7777]


def test_synthetic_touch_attempts_up_lift_when_update_inject_fails() -> None:
    seen_flags: list[int] = []

    def _inject(_handle: int, pti: POINTER_TYPE_INFO, _count: int) -> bool:
        flags = pti.u.touchInfo.pointerInfo.pointerFlags
        seen_flags.append(flags)
        if flags == SyntheticTouchController.UPDATE_FLAGS:
            return False  # Trigger OSError on UPDATE
        return True

    ctrl = SyntheticTouchController(
        create_device_fn=lambda *_: 0x8888,
        inject_fn=_inject,
        destroy_device_fn=lambda _h: None,
        sleep_fn=lambda _s: None,
    )
    with pytest.raises(OSError, match="InjectSyntheticPointerInput returned FALSE"):
        ctrl.stroke([(0, 0), (10, 10)], step_delay_s=0.0)
    ctrl.close()
    assert seen_flags == [
        SyntheticTouchController.DOWN_FLAGS,
        SyntheticTouchController.UPDATE_FLAGS,
        SyntheticTouchController.UP_FLAGS,
    ]


# ===========================================================================
# 3. Rung 1 — Gated UIA Patterns (Zero Focus Theft) & Mock COM Dispatch
# ===========================================================================


def test_create_zero_focus_uia2_sets_auto_set_focus_false() -> None:
    calls: list[tuple[str, int]] = []

    def _noop_release(_this: int) -> int:
        return 0

    def _put_auto(_this: int, val: int) -> int:
        calls.append(("put_AutoSetFocus", int(val)))
        return 0

    def _put_conn(_this: int, ms: int) -> int:
        calls.append(("put_ConnectionTimeout", int(ms)))
        return 0

    def _put_tx(_this: int, ms: int) -> int:
        calls.append(("put_TransactionTimeout", int(ms)))
        return 0

    cb_rel = _COM_FN(ctypes.c_uint32, ctypes.c_void_p)(_noop_release)
    cb_auto = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32)(_put_auto)
    cb_conn = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32)(_put_conn)
    cb_tx = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_uint32)(_put_tx)

    vtable = (ctypes.c_void_p * 64)()
    vtable[VTABLE_UNKNOWN_RELEASE] = ctypes.cast(cb_rel, ctypes.c_void_p)
    vtable[VTABLE_UIA2_PUT_AUTO_SET_FOCUS] = ctypes.cast(cb_auto, ctypes.c_void_p)
    vtable[VTABLE_UIA2_PUT_CONNECTION_TIMEOUT] = ctypes.cast(cb_conn, ctypes.c_void_p)
    vtable[VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT] = ctypes.cast(cb_tx, ctypes.c_void_p)
    com_obj = _ComObject(ctypes.addressof(vtable))
    obj_addr = ctypes.addressof(com_obj)

    class _FakeOle32:
        def CoCreateInstance(self, _clsid: Any, _outer: Any, _ctx: int, _iid: Any, ppv: Any) -> int:
            ctypes.cast(ppv, ctypes.POINTER(ctypes.c_void_p))[0] = obj_addr
            return 0

    ptr, is_uia2 = create_zero_focus_uia2(_FakeOle32())
    assert ptr == obj_addr
    assert is_uia2 is True
    assert ("put_AutoSetFocus", 0) in calls
    assert ("put_ConnectionTimeout", 1500) in calls
    assert ("put_TransactionTimeout", 1500) in calls


def test_rung1_uia_patterns_mock_com_never_calls_set_focus() -> None:
    events: list[str] = []
    set_focus_called = False
    allocated_bstrs: dict[int, str] = {}
    freed_bstrs: list[int] = []

    class _FakeOleAut32:
        def __init__(self) -> None:
            self._bufs: list[Any] = []

        def SysAllocString(self, text: str) -> int:
            buf = ctypes.create_unicode_buffer(text)
            self._bufs.append(buf)
            addr = ctypes.addressof(buf)
            allocated_bstrs[addr] = text
            return addr

        def SysFreeString(self, ptr: ctypes.c_void_p) -> None:
            addr = int(ptr.value or 0) if isinstance(ptr, ctypes.c_void_p) else int(ptr)
            freed_bstrs.append(addr)

    oleaut32 = _FakeOleAut32()

    def _rel(_this: int) -> int:
        return 0

    cb_rel = _COM_FN(ctypes.c_uint32, ctypes.c_void_p)(_rel)

    # Pattern objects
    def _invoke(_this: int) -> int:
        events.append("invoke")
        return 0

    def _set_val(_this: int, bstr_ptr: int) -> int:
        events.append(f"set_value:{allocated_bstrs.get(int(bstr_ptr), '')}")
        return 0

    def _get_ro(_this: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_int32))[0] = 0
        return 0

    def _toggle(_this: int) -> int:
        events.append("toggle")
        return 0

    def _get_toggle_state(_this: int, out_p: Any) -> int:
        ctypes.cast(out_p, ctypes.POINTER(ctypes.c_int32))[0] = ToggleState_On
        return 0

    def _select(_this: int) -> int:
        events.append("select")
        return 0

    def _scroll(_this: int) -> int:
        events.append("scroll_into_view")
        return 0

    cb_inv = _COM_FN(ctypes.c_int32, ctypes.c_void_p)(_invoke)
    cb_setv = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_set_val)
    cb_ro = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_get_ro)
    cb_tog = _COM_FN(ctypes.c_int32, ctypes.c_void_p)(_toggle)
    cb_tog_st = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_get_toggle_state)
    cb_sel = _COM_FN(ctypes.c_int32, ctypes.c_void_p)(_select)
    cb_scr = _COM_FN(ctypes.c_int32, ctypes.c_void_p)(_scroll)

    def _make_pat(slots: dict[int, Any]) -> tuple[_ComObject, Any]:
        vt = (ctypes.c_void_p * 8)()
        vt[VTABLE_UNKNOWN_RELEASE] = ctypes.cast(cb_rel, ctypes.c_void_p)
        for idx, cb in slots.items():
            vt[idx] = ctypes.cast(cb, ctypes.c_void_p)
        return _ComObject(ctypes.addressof(vt)), vt

    pat_inv, _vt1 = _make_pat({VTABLE_INVOKE_INVOKE: cb_inv})
    pat_val, _vt2 = _make_pat({VTABLE_VALUE_SET_VALUE: cb_setv, VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY: cb_ro})
    pat_tog, _vt3 = _make_pat({VTABLE_TOGGLE_TOGGLE: cb_tog, VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE: cb_tog_st})
    pat_sel, _vt4 = _make_pat({VTABLE_SELECTION_ITEM_SELECT: cb_sel})
    pat_scr, _vt5 = _make_pat({VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW: cb_scr})

    pattern_map = {
        UIA_InvokePatternId: ctypes.addressof(pat_inv),
        UIA_ValuePatternId: ctypes.addressof(pat_val),
        UIA_TogglePatternId: ctypes.addressof(pat_tog),
        UIA_SelectionItemPatternId: ctypes.addressof(pat_sel),
        UIA_ScrollItemPatternId: ctypes.addressof(pat_scr),
    }

    def _set_focus(_this: int) -> int:
        nonlocal set_focus_called
        set_focus_called = True
        return 0

    def _get_pat_as(_this: int, pat_id: int, _riid: Any, out_pp: Any) -> int:
        addr = pattern_map.get(int(pat_id), 0)
        ctypes.cast(out_pp, ctypes.POINTER(ctypes.c_void_p))[0] = addr
        return 0 if addr else -2147467262

    cb_focus = _COM_FN(ctypes.c_int32, ctypes.c_void_p)(_set_focus)
    cb_get_pat = _COM_FN(ctypes.c_int32, ctypes.c_void_p, ctypes.c_int32, ctypes.c_void_p, ctypes.c_void_p)(_get_pat_as)
    elem_vt = (ctypes.c_void_p * 20)()
    elem_vt[VTABLE_UNKNOWN_RELEASE] = ctypes.cast(cb_rel, ctypes.c_void_p)
    elem_vt[VTABLE_ELEM_SET_FOCUS] = ctypes.cast(cb_focus, ctypes.c_void_p)
    elem_vt[VTABLE_ELEM_GET_CURRENT_PATTERN_AS] = ctypes.cast(cb_get_pat, ctypes.c_void_p)
    elem_obj = _ComObject(ctypes.addressof(elem_vt))
    elem_ptr = ctypes.addressof(elem_obj)

    r1 = execute_uia_pattern("invoke", elem_ptr, uipi_checker=_uipi_ok)
    r2 = execute_uia_pattern("set_value", elem_ptr, text="hello", oleaut32=oleaut32, uipi_checker=_uipi_ok)
    r3 = execute_uia_pattern("toggle", elem_ptr, uipi_checker=_uipi_ok)
    r4 = execute_uia_pattern("select", elem_ptr, uipi_checker=_uipi_ok)
    r5 = execute_uia_pattern("scroll_into_view", elem_ptr, uipi_checker=_uipi_ok)

    assert all(r.ok and r.rung_used == RUNG_1_UIA for r in (r1, r2, r3, r4, r5))
    assert r3.data["toggle_state"] == "on"
    assert events == ["invoke", "set_value:hello", "toggle", "select", "scroll_into_view"]
    assert set_focus_called is False
    assert len(freed_bstrs) == 1  # BSTR freed in finally


def test_rung1_refuses_sensitive_uipi_negation_and_safety_gate() -> None:
    # Sensitive password control refused
    r_pwd = execute_uia_pattern(
        "set_value",
        0x1000,
        text="secret",
        target_element={"role": "edit", "name": "Password", "is_password": True},
        uipi_checker=_uipi_ok,
    )
    assert not r_pwd.ok and r_pwd.blocked and r_pwd.block_reason == "sensitive_element"

    # MSAA protected & ES_PASSWORD style refused
    r_msaa = execute_uia_pattern(
        "set_value",
        0x1000,
        text="1234",
        target_element={"role": "edit", "name": "Code", "msaa_state": STATE_SYSTEM_PROTECTED},
        uipi_checker=_uipi_ok,
    )
    assert not r_msaa.ok and r_msaa.block_reason == "sensitive_element"

    r_es = execute_uia_pattern(
        "set_value",
        0x1000,
        text="1234",
        target_element={"control_type": UIA_EditControlTypeId, "win32_style": ES_PASSWORD},
        uipi_checker=_uipi_ok,
    )
    assert not r_es.ok and r_es.block_reason == "sensitive_element"

    # UIPI blocked refused
    r_uipi = execute_uia_pattern("invoke", 0x1000, hwnd=0xCAFE, uipi_checker=_uipi_blocked)
    assert not r_uipi.ok and r_uipi.blocked and r_uipi.block_reason == "uipi_blocked"

    # NegationLock refused
    lock = NegationLock()
    lock.update_from_turn("Please fill the form, but don't submit it.", from_user=True)
    r_neg = execute_uia_pattern(
        "invoke",
        0x1000,
        target="Submit Order",
        target_element={"role": "button", "name": "Submit Order"},
        negation_lock=lock,
        uipi_checker=_uipi_ok,
    )
    assert not r_neg.ok and r_neg.blocked and r_neg.block_reason == "negation_lock"

    # SafetyGate deny & unconfirmed refused
    gate = SafetyGate(platform="windows")
    r_deny = execute_uia_pattern(
        "set_value",
        0x1000,
        text="rm -rf /",
        safety_gate=gate,
        confirmed=True,  # Deny rules hold even when confirmed=True!
        uipi_checker=_uipi_ok,
    )
    assert not r_deny.ok and r_deny.blocked and r_deny.block_reason == "safety_gate_denied"

    r_conf = execute_uia_pattern(
        "set_value",
        0x1000,
        text="line1\nline2",
        safety_gate=gate,
        confirmed=False,
        uipi_checker=_uipi_ok,
    )
    assert not r_conf.ok and r_conf.blocked and r_conf.block_reason == "safety_gate_confirm_required"


# ===========================================================================
# 4. Rung 2 — Inactive Chrome Toolbar Translation, Popups, PostMessageW
# ===========================================================================


def test_inactive_chrome_shortcut_translation() -> None:
    expected = {
        "ctrl+t": "New Tab",
        "ctrl+l": "Address and search bar",
        "alt+left": "Back",
        "alt+right": "Forward",
        "ctrl+w": "Close",
        "f5": "Reload",
        "ctrl+r": "Reload",
    }
    assert INACTIVE_CHROME_SHORTCUT_MAP == expected
    for combo, toolbar_name in expected.items():
        assert translate_inactive_chrome_shortcut(combo, is_chromium=True, is_foreground=False) == toolbar_name
        # Foreground passes through untouched
        assert translate_inactive_chrome_shortcut(combo, is_chromium=True, is_foreground=True) is None
        # Non-Chromium passes through untouched
        assert translate_inactive_chrome_shortcut(combo, is_chromium=False, is_foreground=False) is None

    # Normalization of modifier aliases, spacing, and ordering
    assert translate_inactive_chrome_shortcut("Control + T", is_chromium=True, is_foreground=False) == "New Tab"
    assert translate_inactive_chrome_shortcut("OPTION+LEFT", is_chromium=True, is_foreground=False) == "Back"
    assert translate_inactive_chrome_shortcut("ctrl+shift+i", is_chromium=True, is_foreground=False) is None


def test_popup_at_and_beside_popup() -> None:
    popups = [
        {"id": "bottom", "x": 100, "y": 100, "w": 200, "h": 150, "z": 1},
        {"id": "top", "left": 120, "top": 120, "right": 260, "bottom": 220, "z": 10},
        {"id": "hidden", "x": 100, "y": 100, "w": 300, "h": 300, "z": 99, "visible": False},
        {"id": "cloaked", "x": 100, "y": 100, "w": 300, "h": 300, "z": 99, "cloaked": True},
    ]
    hit = popup_at(150, 150, popups)
    assert hit is not None and hit["id"] == "top"
    hit_outer = popup_at(105, 105, popups)
    assert hit_outer is not None and hit_outer["id"] == "bottom"
    assert popup_at(50, 50, popups) is None

    # Prefer left of obstructing popup
    pt_left = beside_popup((130, 130, 210, 180), popups, prefer_side="left")
    assert pt_left is not None
    assert popup_at(pt_left[0], pt_left[1], popups) is None
    assert pt_left[0] < 100

    # Prefer right
    pt_right = beside_popup((130, 130, 210, 180), popups, prefer_side="right")
    assert pt_right is not None
    assert popup_at(pt_right[0], pt_right[1], popups) is None
    assert pt_right[0] >= 300

    # Left edge flush popup falls back cleanly to right side
    edge_popups = [{"id": "edge", "left": 0, "top": 100, "right": 200, "bottom": 300}]
    pt_edge = beside_popup((20, 150, 100, 200), edge_popups, prefer_side="left")
    assert pt_edge is not None
    assert pt_edge[0] > 200
    assert popup_at(pt_edge[0], pt_edge[1], edge_popups) is None

    # Full-bounds obstruction returns None; empty popups returns None
    assert (
        beside_popup((0, 0, 200, 200), [{"left": 0, "top": 0, "right": 200, "bottom": 200}], bounds=(0, 0, 200, 200))
        is None
    )
    assert beside_popup((10, 10, 50, 50), []) is None


def test_pack_lparam_xy_positive_and_negative_masking() -> None:
    lp_pos = pack_lparam_xy(320, 240)
    assert (lp_pos & 0xFFFF) == 320
    assert ((lp_pos >> 16) & 0xFFFF) == 240

    lp_neg = pack_lparam_xy(-12, -34)
    assert lp_neg == (((-34 & 0xFFFF) << 16) | (-12 & 0xFFFF))
    assert ctypes.c_int16(lp_neg & 0xFFFF).value == -12
    assert ctypes.c_int16((lp_neg >> 16) & 0xFFFF).value == -34


def test_post_background_click_text_scroll_targeting_and_guards() -> None:
    posted: list[tuple[int, int, int, int]] = []

    def _post(hwnd: int, msg: int, wp: int, lp: int) -> bool:
        posted.append((hwnd, msg, wp, lp))
        return True

    # Chromium child lookup via enum_children_fn + get_class_fn
    class_map = {0x100: "Chrome_WidgetWin_1", 0x200: "Intermediate D3D Window", 0x300: CHROME_RENDER_WIDGET_CLASS}
    chrome_child = find_chrome_render_widget_hwnd(
        0x100,
        enum_children_fn=lambda _h: [0x200, 0x300],
        get_class_fn=lambda h: class_map.get(h, ""),
    )
    assert chrome_child == 0x300

    # Background click targets Chrome_RenderWidgetHostHWND
    res_click = post_background_click(
        0x100,
        45,
        -5,
        is_chromium=True,
        post_message_fn=_post,
        is_window_fn=lambda h: h in (0x100, 0x300),
        uipi_checker=_uipi_ok,
        find_chrome_child_fn=lambda _h: 0x300,
    )
    assert res_click.ok and res_click.target_hwnd == 0x300
    expected_lp = pack_lparam_xy(45, -5)
    assert posted == [
        (0x300, WM_MOUSEMOVE, 0, expected_lp),
        (0x300, WM_LBUTTONDOWN, MK_LBUTTON, expected_lp),
        (0x300, WM_LBUTTONUP, 0, expected_lp),
    ]

    # Classic Win32 text targets GetGUIThreadInfo focused child
    posted.clear()
    res_text = post_background_text(
        0x500,
        "Hi🚀",
        is_chromium=False,
        post_message_fn=_post,
        is_window_fn=lambda h: h in (0x500, 0x501),
        uipi_checker=_uipi_ok,
        gui_focus_fn=lambda _h: 0x501,
    )
    assert res_text.ok and res_text.target_hwnd == 0x501
    assert [msg for _, msg, _, _ in posted] == [WM_CHAR, WM_CHAR, WM_CHAR, WM_CHAR]
    decoded = b"".join(wp.to_bytes(2, "little") for _, _, wp, _ in posted).decode("utf-16-le")
    assert decoded == "Hi🚀"

    # Background scroll targets Chrome_RenderWidgetHostHWND
    posted.clear()
    res_scroll = post_background_scroll(
        0x100,
        80,
        90,
        delta_y=-120,
        is_chromium=True,
        post_message_fn=_post,
        is_window_fn=lambda h: h in (0x100, 0x300),
        uipi_checker=_uipi_ok,
        find_chrome_child_fn=lambda _h: 0x300,
    )
    assert res_scroll.ok and res_scroll.target_hwnd == 0x300
    assert posted == [(0x300, WM_MOUSEWHEEL, (-120 & 0xFFFF) << 16, pack_lparam_xy(80, 90))]

    # Invalid window and UIPI-blocked window rejected
    res_inv = post_background_click(0x999, 10, 10, post_message_fn=_post, is_window_fn=lambda _h: False)
    assert not res_inv.ok and res_inv.reason == "invalid_window"

    res_uipi = post_background_click(
        0x100, 10, 10, post_message_fn=_post, is_window_fn=lambda _h: True, uipi_checker=_uipi_blocked
    )
    assert not res_uipi.ok and "UIPI" in res_uipi.reason


# ===========================================================================
# 5. Rung 3 — Strictly Opt-In Sterile Zero-Cookie CDP Security Fence
# ===========================================================================


def test_sterile_cdp_profile_path_security_fence(tmp_path: Path) -> None:
    # Default browser user-data paths MUST be rejected
    forbidden_paths = [
        tmp_path / "User Data",
        tmp_path / "Google" / "Chrome" / "User Data",
        tmp_path / "Microsoft" / "Edge" / "User Data",
        tmp_path / "AppData" / "Local" / "Google" / "Chrome",
        tmp_path / "AppData" / "Local" / "Microsoft" / "Edge",
        tmp_path / "Mozilla" / "Firefox" / "Profiles",
        tmp_path / "BraveSoftware" / "Brave-Browser",
        Path("AppData\\Local\\Google\\Chrome\\User Data"),
        Path("AppData\\Local\\Microsoft\\Edge\\User Data"),
    ]
    for bad in forbidden_paths:
        ok, reason = is_sterile_profile_path(bad, temp_root=tmp_path)
        assert not ok, f"Expected rejection for {bad}"
        assert "forbidden_browser_profile_marker" in reason

    # Symlink MUST be rejected
    real_dir = tmp_path / f"{STERILE_PROFILE_PREFIX}real"
    real_dir.mkdir()
    link_dir = tmp_path / f"{STERILE_PROFILE_PREFIX}link"
    link_dir.symlink_to(real_dir, target_is_directory=True)
    ok_sym, reason_sym = is_sterile_profile_path(link_dir, temp_root=tmp_path)
    assert not ok_sym and "symlink" in reason_sym

    # Path traversal MUST be rejected
    ok_trav, reason_trav = is_sterile_profile_path(tmp_path / "a" / ".." / "b", temp_root=tmp_path)
    assert not ok_trav and "traversal" in reason_trav

    # Outside temp_root MUST be rejected
    outside = tmp_path.parent / "not_under_temp_root"
    ok_out, reason_out = is_sterile_profile_path(outside, temp_root=tmp_path)
    assert not ok_out and reason_out == "outside_sterile_temp_root"

    # Valid sterile temp dir ACCEPTED
    ok_good, reason_good = is_sterile_profile_path(real_dir, temp_root=tmp_path)
    assert ok_good and reason_good == "ok"

    # Default temp_root=None enforces simmy-sterile-cdp- prefix inside system temp dir
    import shutil
    import tempfile

    sys_sterile = Path(tempfile.mkdtemp(prefix=STERILE_PROFILE_PREFIX))
    sys_plain = Path(tempfile.mkdtemp(prefix="other-app-profile-"))
    try:
        assert is_sterile_profile_path(sys_sterile) == (True, "ok")
        ok_plain, reason_plain = is_sterile_profile_path(sys_plain)
        assert not ok_plain and reason_plain == "missing_simmy_sterile_prefix"
    finally:
        shutil.rmtree(sys_sterile, ignore_errors=True)
        shutil.rmtree(sys_plain, ignore_errors=True)


def test_validate_cdp_endpoint_security_fence() -> None:
    # Loopback numeric endpoints accepted
    for good in (
        "ws://127.0.0.1:9222/devtools/browser/abc-123",
        "http://127.0.0.1:9222/json/version",
        "ws://[::1]:9333/devtools/browser/xyz",
        "http://[::1]:9333/json",
    ):
        ok, reason = validate_cdp_endpoint(good)
        assert ok, f"Expected valid endpoint {good}, got {reason}"

    # Remote hosts, hostnames, credentials, bad schemes, missing ports rejected
    for bad in (
        "ws://192.168.1.50:9222/devtools/browser/abc",
        "http://example.com:9222/json/version",
        "ws://0.0.0.0:9222/devtools/browser/abc",
        "ws://localhost:9222/devtools/browser/abc",
        "ws://user:pass@127.0.0.1:9222/devtools/browser/abc",
        "http://secret@127.0.0.1:9222/json",
        "wss://127.0.0.1:9222/devtools/browser/abc",
        "https://127.0.0.1:9222/json",
        "ws://127.0.0.1/devtools/browser/abc",
        "ws://127.0.0.1:9222",
        "file:///etc/passwd",
        "",
    ):
        ok, _ = validate_cdp_endpoint(bad)
        assert not ok, f"Expected rejection for {bad}"


def test_sterile_cdp_controller_opt_in_and_cleanup(tmp_path: Path) -> None:
    # Default opt_in=False refuses EVERY CDP operation
    ctrl_off = SterileCDPController()
    assert ctrl_off.opt_in is False
    with pytest.raises(PermissionError):
        ctrl_off.launch()
    with pytest.raises(PermissionError):
        ctrl_off.connect("ws://127.0.0.1:9222/devtools/browser/1")
    with pytest.raises(PermissionError):
        ctrl_off.send_cdp_command("Page.navigate", {"url": "https://example.com"})

    # opt_in=True still refuses attaching to pre-existing external debug ports
    class _FakeProc:
        def __init__(self) -> None:
            self.terminated = False

        def terminate(self) -> None:
            self.terminated = True

        def wait(self, timeout: float | None = None) -> int:
            return 0

    spawned_argvs: list[list[str]] = []
    procs: list[_FakeProc] = []

    def _launcher(argv: list[str]) -> _FakeProc:
        spawned_argvs.append(list(argv))
        p = _FakeProc()
        procs.append(p)
        return p

    ctrl_on = SterileCDPController(
        opt_in=True,
        temp_root=tmp_path,
        process_launcher=_launcher,
        endpoint_resolver=lambda _p, _d: "ws://127.0.0.1:41234/devtools/browser/simmy-owned",
        command_transport=lambda ep, method, params: {"endpoint": ep, "method": method, "params": params},
    )

    with pytest.raises(PermissionError, match="external or user browser"):
        ctrl_on.connect("ws://127.0.0.1:9222/devtools/browser/user-chrome")

    # Launch creates sterile temp dir, sets all hard-fence flags, and validates loopback endpoint
    ep = ctrl_on.launch()
    assert ep == "ws://127.0.0.1:41234/devtools/browser/simmy-owned"
    assert ctrl_on.is_active is True
    prof = ctrl_on.profile_dir
    assert prof is not None and prof.is_dir() and prof.name.startswith(STERILE_PROFILE_PREFIX)
    argv = spawned_argvs[0]
    assert f"--user-data-dir={prof}" in argv
    assert "--remote-debugging-address=127.0.0.1" in argv
    assert "--remote-debugging-port=0" in argv
    assert "--no-first-run" in argv
    assert "--disable-extensions" in argv
    assert "--disable-sync" in argv
    assert "--incognito" in argv

    # Refuses connecting to a mismatched URL even while active
    with pytest.raises(PermissionError, match="non-owned"):
        ctrl_on.connect("ws://127.0.0.1:9222/devtools/browser/other")

    reply = ctrl_on.send_cdp_command("Page.navigate", {"url": "https://example.com"})
    assert reply["method"] == "Page.navigate"

    # close() terminates process AND deletes sterile profile directory
    ctrl_on.close()
    assert procs[0].terminated is True
    assert not prof.exists()
    assert ctrl_on.is_active is False

    # Bad remote endpoint returned during launch cleans up process + temp dir!
    bad_procs: list[_FakeProc] = []
    before_dirs = set(tmp_path.iterdir())
    ctrl_bad = SterileCDPController(
        opt_in=True,
        temp_root=tmp_path,
        process_launcher=lambda _a: bad_procs.append(_FakeProc()) or bad_procs[-1],
        endpoint_resolver=lambda _p, _d: "ws://10.0.0.9:9222/devtools/browser/evil",
    )
    with pytest.raises(PermissionError, match="non_loopback"):
        ctrl_bad.launch()
    assert bad_procs[0].terminated is True
    assert set(tmp_path.iterdir()) == before_dirs


# ===========================================================================
# 6. Rung 4 — UTF-16LE KEYEVENTF_UNICODE Encoding & Human Yield
# ===========================================================================


def test_encode_unicode_key_events_cjk_hindi_emoji_ascii_roundtrip() -> None:
    sample = "Hello 你好世界 こんにちは नमस्ते 🚀👨‍👩‍👧‍👦🎉!"
    events = encode_unicode_key_events(sample)

    raw_utf16 = sample.encode("utf-16-le")
    expected_units = len(raw_utf16) // 2
    assert len(events) == expected_units * 2

    # Every UTF-16LE code unit appears as paired (unit, False) then (unit, True)
    for idx in range(expected_units):
        unit = int.from_bytes(raw_utf16[idx * 2 : idx * 2 + 2], "little")
        assert events[idx * 2] == (unit, False)
        assert events[idx * 2 + 1] == (unit, True)

    # Exact UTF-16LE surrogate pair check for rocket emoji U+1F680 (0xD83D, 0xDE80)
    rocket = encode_unicode_key_events("🚀")
    assert rocket == [(0xD83D, False), (0xD83D, True), (0xDE80, False), (0xDE80, True)]
    assert decode_unicode_key_events(events) == sample

    # Verify INPUT structs carry KEYEVENTF_UNICODE, wVk=0, and OUR_TAG
    inputs = build_unicode_send_inputs("A🚀")
    assert len(inputs) == 6
    assert inputs[0].type == INPUT_KEYBOARD
    assert inputs[0].ki.wVk == 0
    assert inputs[0].ki.wScan == ord("A")
    assert inputs[0].ki.dwFlags == KEYEVENTF_UNICODE
    assert inputs[0].ki.dwExtraInfo == OUR_TAG
    assert inputs[1].ki.dwFlags == (KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
    assert inputs[2].ki.wScan == 0xD83D
    assert inputs[4].ki.wScan == 0xDE80


def test_send_foreground_unicode_yields_to_human_and_respects_uipi() -> None:
    dispatched: list[int] = []
    res_yield = send_foreground_unicode_text(
        "hello",
        human_yield_ms=250,
        human_yield_checker=lambda ms: ms == 250,
        send_inputs_fn=lambda inps: dispatched.append(len(inps)) or len(inps),
    )
    assert not res_yield.ok
    assert res_yield.rung == RUNG_YIELDED_HUMAN
    assert res_yield.rung_used == RUNG_YIELDED_HUMAN
    assert dispatched == []

    res_uipi = send_foreground_unicode_text(
        "hello",
        hwnd=0xABCD,
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_blocked,
        send_inputs_fn=lambda inps: dispatched.append(len(inps)) or len(inps),
    )
    assert not res_uipi.ok and res_uipi.blocked and res_uipi.block_reason == "uipi_blocked"
    assert dispatched == []

    res_ok = send_foreground_unicode_text(
        "你好🚀",
        hwnd=0x1234,
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        send_inputs_fn=lambda inps: dispatched.append(len(inps)) or len(inps),
    )
    assert res_ok.ok and res_ok.rung_used == RUNG_4_FOREGROUND
    assert dispatched == [8]  # 2 CJK BMP + 2 surrogate units = 4 units * 2 (down/up) = 8


# ===========================================================================
# 7. Unified 4-Rung Failover Ladder & Security Gate Orchestration
# ===========================================================================


def test_executor_rung1_succeeds_and_stops_early() -> None:
    trace: list[str] = []
    ex = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        uia_runner=lambda _a: trace.append("r1") or True,
        rung2_runner=lambda _a: trace.append("r2") or True,
        rung4_runner=lambda _a: trace.append("r4") or True,
    )
    res = ex.execute(CuaAction(op="click", hwnd=0x100, x=20, y=30, target="Save"))
    assert res.ok
    assert res.rung_used == RUNG_1_UIA
    assert res.attempted_rungs == [RUNG_1_UIA]
    assert trace == ["r1"]


def test_executor_rung1_fails_falls_to_rung2_and_chrome_toolbar() -> None:
    trace: list[str] = []
    ex = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        uia_runner=lambda _a: trace.append("r1") or False,
        rung2_runner=lambda _a: trace.append("r2") or True,
        rung4_runner=lambda _a: trace.append("r4") or True,
    )
    res = ex.execute(CuaAction(op="click", hwnd=0x100, x=20, y=30, target="Next"))
    assert res.ok
    assert res.rung_used == RUNG_2_POSTMESSAGE
    assert res.attempted_rungs == [RUNG_1_UIA, RUNG_2_POSTMESSAGE]
    assert trace == ["r1", "r2"]

    # Inactive Chrome shortcut translates to UIA toolbar button in Rung 2
    invoked: list[tuple[int, str]] = []
    ex_chrome = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        uia_toolbar_invoker=lambda hwnd, name: invoked.append((hwnd, name)) or True,
    )
    res_tab = ex_chrome.execute(CuaAction(op="press", hwnd=0x200, keys="ctrl+t", is_chromium=True, is_foreground=False))
    assert res_tab.ok and res_tab.rung_used == RUNG_2_POSTMESSAGE
    assert invoked == [(0x200, "New Tab")]
    assert res_tab.data["toolbar_target"] == "New Tab"


def test_executor_rung1_and_rung2_fail_skips_unopted_cdp_and_falls_to_rung4(tmp_path: Path) -> None:
    dispatched: list[int] = []
    cdp_disabled = SterileCDPController(opt_in=False)

    ex = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        cdp_controller=cdp_disabled,
        uia_runner=lambda _a: False,
        rung2_runner=lambda _a: False,
        send_inputs_fn=lambda inps: dispatched.append(len(inps)) or len(inps),
    )
    res = ex.execute(CuaAction(op="type", hwnd=0x100, text="こんにちは🚀"))
    assert res.ok
    assert res.rung_used == RUNG_4_FOREGROUND
    # Rung 3 skipped completely when opt_in=False!
    assert res.attempted_rungs == [RUNG_1_UIA, RUNG_2_POSTMESSAGE, RUNG_4_FOREGROUND]
    assert dispatched == [14]

    # When CDP IS opted-in & active, Rung 3 executes before Rung 4!
    class _FakeProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    cdp_active = SterileCDPController(
        opt_in=True,
        temp_root=tmp_path,
        process_launcher=lambda _a: _FakeProc(),
        endpoint_resolver=lambda _p, _d: "ws://127.0.0.1:45678/devtools/browser/test",
        command_transport=lambda _ep, method, params: {"ok": True, "method": method, "params": params},
    )
    cdp_active.launch()
    try:
        ex_cdp = CuaExecutor(
            human_yield_checker=lambda _ms: False,
            uipi_checker=_uipi_ok,
            cdp_controller=cdp_active,
            uia_runner=lambda _a: False,
            rung2_runner=lambda _a: False,
        )
        res_cdp = ex_cdp.execute(CuaAction(op="type", hwnd=0x100, text="hello"))
        assert res_cdp.ok
        assert res_cdp.rung_used == RUNG_3_STERILE_CDP
        assert res_cdp.attempted_rungs == [RUNG_1_UIA, RUNG_2_POSTMESSAGE, RUNG_3_STERILE_CDP]
    finally:
        cdp_active.close()


def test_executor_respects_human_yield_uipi_negation_safety_password_and_popups() -> None:
    touch_events: list[tuple[int, int]] = []
    touch = SyntheticTouchController(
        create_device_fn=lambda *_: 0x9999,
        inject_fn=lambda _h, pti, _c: (
            touch_events.append(
                (pti.u.touchInfo.pointerInfo.ptPixelLocation.x, pti.u.touchInfo.pointerInfo.ptPixelLocation.y)
            )
            or True
        ),
        destroy_device_fn=lambda _h: None,
        sleep_fn=lambda _s: None,
    )

    # 1. Human yield blocks Rung 4
    ex_yield = CuaExecutor(
        human_yield_checker=lambda _ms: True,
        uipi_checker=_uipi_ok,
        touch_controller=touch,
        uia_runner=lambda _a: False,
        rung2_runner=lambda _a: False,
    )
    res_y = ex_yield.execute(CuaAction(op="type", hwnd=0x100, text="hello"))
    assert not res_y.ok
    assert res_y.rung == RUNG_YIELDED_HUMAN
    assert res_y.attempted_rungs == [RUNG_1_UIA, RUNG_2_POSTMESSAGE]

    # 2. UIPI blocked stops before any rung
    ex_uipi = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_blocked,
        uia_runner=lambda _a: True,
    )
    res_u = ex_uipi.execute(CuaAction(op="click", hwnd=0x900, x=10, y=10))
    assert not res_u.ok and res_u.blocked and res_u.rung == RUNG_BLOCKED and res_u.block_reason == "uipi_blocked"
    assert res_u.attempted_rungs == []

    # 3. NegationLock blocks before any rung
    lock = NegationLock()
    lock.update_from_turn("Draft only, don't send or delete anything.", from_user=True)
    ex_ok = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        touch_controller=touch,
        uia_runner=lambda _a: True,
    )
    res_neg = ex_ok.execute(
        CuaAction(op="click", hwnd=0x100, target="Send", target_element={"role": "button", "name": "Send"}),
        negation_lock=lock,
    )
    assert not res_neg.ok and res_neg.blocked and res_neg.block_reason == "negation_lock"
    assert res_neg.attempted_rungs == []

    # 4. SafetyGate blocks dangerous shell text & unconfirmed shift+del & risky target
    gate = SafetyGate(platform="windows")
    res_shell = ex_ok.execute(CuaAction(op="type", hwnd=0x100, text="powershell -enc AAAA"), safety_gate=gate)
    assert not res_shell.ok and res_shell.blocked and res_shell.block_reason == "safety_gate_denied"

    res_del = ex_ok.execute(CuaAction(op="press", hwnd=0x100, keys="shift+del"), safety_gate=gate)
    assert not res_del.ok and res_del.blocked and res_del.block_reason == "safety_gate_confirm_required"

    res_pay = ex_ok.execute(
        CuaAction(op="click", hwnd=0x100, target="Pay Now", target_element={"role": "button", "name": "Pay Now"}),
        safety_gate=gate,
    )
    assert not res_pay.ok and res_pay.blocked and res_pay.block_reason == "safety_gate_confirm_required"

    # 5. Password field blocked before any rung
    res_pwd = ex_ok.execute(
        CuaAction(op="type", hwnd=0x100, text="hunter2", target="Master Password"),
    )
    assert not res_pwd.ok and res_pwd.blocked and res_pwd.block_reason == "sensitive_element"

    # 6. Popup obstruction blocks and suggests safe dismiss point; in_popup target succeeds
    popups = [{"id": "dropdown", "left": 100, "top": 100, "right": 300, "bottom": 250}]
    res_obs = ex_ok.execute(CuaAction(op="click", hwnd=0x100, x=150, y=150, popups=popups))
    assert not res_obs.ok and res_obs.blocked and res_obs.block_reason == "popup_obstructed"
    dismiss_pt = res_obs.data["dismiss_point"]
    assert dismiss_pt is not None and popup_at(dismiss_pt[0], dismiss_pt[1], popups) is None

    res_in_pop = ex_ok.execute(
        CuaAction(
            op="click",
            hwnd=0x100,
            x=150,
            y=150,
            popups=popups,
            target_element={"role": "menuitem", "name": "Copy", "in_popup": True},
        )
    )
    assert res_in_pop.ok and res_in_pop.rung_used == RUNG_1_UIA

    # 7. Synthetic Touch stroke through Rung 4 with negative virtual origin
    res_stroke = ex_ok.execute(CuaAction(op="stroke", points=((10, -255), (20, -155)), vleft=0, vtop=-255))
    assert res_stroke.ok and res_stroke.rung_used == RUNG_4_FOREGROUND
    assert res_stroke.data["method"] == "synthetic_touch"
    assert touch_events == [(10, 0), (20, 100), (20, 100)]
    ex_ok.close()


def test_cua_result_rung_and_rung_used_sync() -> None:
    r1 = CuaResult(ok=False, rung="yielded_human")
    assert r1.rung == "yielded_human" and r1.rung_used == "yielded_human"

    r2 = CuaResult(ok=True, rung_used=RUNG_2_POSTMESSAGE)
    assert r2.rung == RUNG_2_POSTMESSAGE and r2.rung_used == RUNG_2_POSTMESSAGE


# ===========================================================================
# 8. AST Static Invariants (Protocol Spec, Focus/ABI/CI Safety)
# ===========================================================================


def test_ast_forbids_emit_request_focus_theft_and_lp64_c_long() -> None:
    src_path = Path(win_cua.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))

    forbidden_methods = {"emit", "request"}
    forbidden_apis = {"AttachThreadInput", "SetForegroundWindow", "SetFocus"}
    forbidden_types = {"c_long", "c_ulong"}

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name not in forbidden_methods, f"Forbidden method name {node.name!r} at line {node.lineno}"
        elif isinstance(node, ast.Attribute):
            assert node.attr not in forbidden_methods, f"Forbidden attribute .{node.attr} at line {node.lineno}"
            assert node.attr not in forbidden_apis, f"Forbidden Win32 API .{node.attr} at line {node.lineno}"
            assert node.attr not in forbidden_types, f"Forbidden LP64/LLP64 type .{node.attr} at line {node.lineno}"
        elif isinstance(node, ast.Name):
            assert node.id not in forbidden_apis, f"Forbidden symbol {node.id!r} at line {node.lineno}"
            assert node.id not in forbidden_types, f"Forbidden type {node.id!r} at line {node.lineno}"


# ===========================================================================
# 9. Adversarial Regression Tests (P0-8, P1-1, P1-2, P1-3, P2-3)
# ===========================================================================


def test_rung4_mouse_click_normalizes_virtual_desktop_and_emits_move_first() -> None:
    captured: list[list[INPUT]] = []

    def _send(inputs: Any) -> int:
        captured.append(list(inputs))
        return len(inputs)

    metrics = {
        SM_XVIRTUALSCREEN: -1920,
        SM_YVIRTUALSCREEN: -255,
        SM_CXVIRTUALSCREEN: 3840,
        SM_CYVIRTUALSCREEN: 1335,
    }
    ex = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        uia_runner=lambda _a: False,
        rung2_runner=lambda _a: False,
        get_system_metrics_fn=metrics.__getitem__,
        send_inputs_fn=_send,
    )

    # Single click at (0, 0) on multi-monitor virtual desktop
    res = ex.execute(CuaAction(op="click", hwnd=0x100, x=0, y=0))
    assert res.ok and res.rung_used == RUNG_4_FOREGROUND
    assert len(captured) == 1
    inps = captured[0]
    assert len(inps) == 3
    expected_move_flags = MOUSEEVENTF_MOVE | MOUSEEVENTF_ABSOLUTE | MOUSEEVENTF_VIRTUALDESK
    expected_nx = int(round(((0 - (-1920)) * 65535) / (3840 - 1)))
    expected_ny = int(round(((0 - (-255)) * 65535) / (1335 - 1)))
    assert inps[0].type == INPUT_MOUSE
    assert inps[0].mi.dwFlags == expected_move_flags
    assert inps[0].mi.dx == expected_nx
    assert inps[0].mi.dy == expected_ny
    assert inps[0].mi.dwExtraInfo == OUR_TAG
    assert inps[1].mi.dwFlags == MOUSEEVENTF_LEFTDOWN
    assert inps[2].mi.dwFlags == MOUSEEVENTF_LEFTUP

    # Right click with out-of-range coordinates clamps to 0..65535 and emits RIGHTDOWN/RIGHTUP
    captured.clear()
    res_r = ex.execute(CuaAction(op="right_click", hwnd=0x100, x=99999, y=-99999))
    assert res_r.ok and len(captured[0]) == 3
    assert captured[0][0].mi.dx == 65535
    assert captured[0][0].mi.dy == 0
    assert captured[0][1].mi.dwFlags == MOUSEEVENTF_RIGHTDOWN
    assert captured[0][2].mi.dwFlags == MOUSEEVENTF_RIGHTUP

    # Double click emits MOVE + DOWN + UP + DOWN + UP (5 events), falling back to 1920x1080
    captured.clear()
    ex_default = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        uia_runner=lambda _a: False,
        rung2_runner=lambda _a: False,
        get_system_metrics_fn=lambda _idx: 0,
        send_inputs_fn=_send,
    )
    res_dbl = ex_default.execute(CuaAction(op="double", hwnd=0x100, x=960, y=540))
    assert res_dbl.ok and len(captured[0]) == 5
    assert captured[0][0].mi.dwFlags == expected_move_flags
    assert captured[0][0].mi.dx == int(round((960 * 65535) / 1919))
    assert captured[0][0].mi.dy == int(round((540 * 65535) / 1079))


def test_rung2_transforms_screen_coords_to_chrome_child_client_space() -> None:
    posted: list[tuple[int, int, int, int]] = []
    converted: list[tuple[int, int, int]] = []

    def _s2c(target_hwnd: int, sx: int, sy: int) -> tuple[int, int]:
        converted.append((target_hwnd, sx, sy))
        return (sx - 120, sy - 85)

    def _post(h: int, m: int, w: int, lp: int) -> bool:
        posted.append((h, m, w, lp))
        return True

    ex = CuaExecutor(
        human_yield_checker=lambda _ms: False,
        uipi_checker=_uipi_ok,
        uia_runner=lambda _a: False,
        post_message_fn=_post,
        is_window_fn=lambda h: h in (0x100, 0x300),
        find_chrome_child_fn=lambda _h: 0x300,
        screen_to_client_fn=_s2c,
    )

    # Default CuaAction.is_screen_coords is True -> converts against Chrome_RenderWidgetHostHWND (0x300)
    action = CuaAction(op="click", hwnd=0x100, x=520, y=385, is_chromium=True)
    assert action.is_screen_coords is True
    res = ex.execute(action)
    assert res.ok and res.rung_used == RUNG_2_POSTMESSAGE
    assert converted == [(0x300, 520, 385)]
    expected_lp = pack_lparam_xy(400, 300)
    assert posted == [
        (0x300, WM_MOUSEMOVE, 0, expected_lp),
        (0x300, WM_LBUTTONDOWN, MK_LBUTTON, expected_lp),
        (0x300, WM_LBUTTONUP, 0, expected_lp),
    ]

    # Explicit is_screen_coords=False passes client coordinates directly
    posted.clear()
    converted.clear()
    res_client = ex.execute(CuaAction(op="click", hwnd=0x100, x=45, y=60, is_chromium=True, is_screen_coords=False))
    assert res_client.ok
    assert converted == []
    assert posted[1][3] == pack_lparam_xy(45, 60)


def test_gates_unknown_keys_cdp_allowlist_password_roleless_hwnd_and_right_click(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    gate = SafetyGate(platform="windows")

    # 1. Unknown / empty keys rejected cleanly without TypeError in SafetyGate.rule_check
    res_bad_key = check_cua_gates(CuaAction(op="press", keys="not_a_real_key"), safety_gate=gate, uipi_checker=_uipi_ok)
    assert res_bad_key is not None and res_bad_key.blocked and res_bad_key.block_reason == "invalid_keys"

    res_empty_key = check_cua_gates(CuaAction(op="press", keys=""), safety_gate=gate, uipi_checker=_uipi_ok)
    assert res_empty_key is not None and res_empty_key.blocked and res_empty_key.block_reason == "invalid_keys"

    # 2. CDP method allowlist and Page.navigate strict http(s) + SafetyGate URL checks
    assert "Page.navigate" in ALLOWED_CDP_METHODS
    for bad_method in ("Browser.setDownloadBehavior", "Network.getAllCookies", "Fetch.enable", "Page.printToPDF"):
        r_bad_m = check_cua_gates(
            CuaAction(op="cdp", cdp_method=bad_method, cdp_params={}),
            safety_gate=gate,
            uipi_checker=_uipi_ok,
        )
        assert r_bad_m is not None and r_bad_m.blocked and r_bad_m.block_reason == "cdp_method_disallowed"

    for bad_url in (
        "file:///etc/passwd",
        "javascript:alert(1)",
        "chrome://settings",
        "data:text/html,<h1>x</h1>",
    ):
        r_bad_u = check_cua_gates(
            CuaAction(op="cdp", cdp_method="Page.navigate", cdp_params={"url": bad_url}),
            safety_gate=gate,
            uipi_checker=_uipi_ok,
        )
        assert r_bad_u is not None and r_bad_u.blocked and r_bad_u.block_reason == "disallowed_navigation_url"
        # Also blocked even without SafetyGate
        r_bad_u_nogate = check_cua_gates(
            CuaAction(op="cdp", cdp_method="Page.navigate", cdp_params={"url": bad_url}),
            uipi_checker=_uipi_ok,
        )
        assert r_bad_u_nogate is not None and r_bad_u_nogate.blocked

    r_meta = check_cua_gates(
        CuaAction(
            op="cdp",
            cdp_method="Page.navigate",
            cdp_params={"url": "http://169.254.169.254/latest/meta-data/"},
        ),
        safety_gate=gate,
        uipi_checker=_uipi_ok,
    )
    assert r_meta is not None and r_meta.blocked and r_meta.block_reason == "safety_gate_denied"

    r_checkout = check_cua_gates(
        CuaAction(op="cdp", cdp_method="Page.navigate", cdp_params={"url": "https://example.com/checkout"}),
        safety_gate=gate,
        uipi_checker=_uipi_ok,
    )
    assert r_checkout is not None and r_checkout.blocked and r_checkout.block_reason == "safety_gate_confirm_required"

    r_ok_nav = check_cua_gates(
        CuaAction(op="cdp", cdp_method="Page.navigate", cdp_params={"url": "https://example.com/docs"}),
        safety_gate=gate,
        uipi_checker=_uipi_ok,
    )
    assert r_ok_nav is None

    # 3. Roleless target_element {"name": "Password"} caught on type / set_value / fill / fill_field
    for text_op in ("type", "set_value", "fill", "fill_field"):
        r_roleless = check_cua_gates(
            CuaAction(op=text_op, text="hunter2", target_element={"name": "Password"}),
            uipi_checker=_uipi_ok,
        )
        assert r_roleless is not None and r_roleless.blocked and r_roleless.block_reason == "sensitive_element"

    # 4. Non-zero hwnd checked via Win32 ES_PASSWORD/EM_GETPASSWORDCHAR even when target_element is None and target == ""
    import simmy.win_uia as win_uia

    probed_hwnds: list[int] = []

    def _probe_pwd_hwnd(h: int) -> bool:
        probed_hwnds.append(h)
        return h == 0xBEEF

    monkeypatch.setattr(win_uia, "IS_WIN", True)
    monkeypatch.setattr(win_uia, "_hwnd_is_password_edit", _probe_pwd_hwnd)
    r_hwnd_pwd = check_cua_gates(CuaAction(op="type", hwnd=0xBEEF, text="secret"), uipi_checker=_uipi_ok)
    assert probed_hwnds == [0xBEEF]
    assert r_hwnd_pwd is not None and r_hwnd_pwd.blocked and r_hwnd_pwd.block_reason == "sensitive_element"

    # 5. right_click on risky target requires confirmation
    r_rc = check_cua_gates(
        CuaAction(op="right_click", hwnd=0x100, target="Delete Account"),
        safety_gate=gate,
        uipi_checker=_uipi_ok,
    )
    assert r_rc is not None and r_rc.blocked and r_rc.block_reason == "safety_gate_confirm_required"


def test_sterile_cdp_malformed_ipv6_symlink_ancestors_and_markers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 1. Malformed IPv6 URLs return (False, "invalid_cdp_url") cleanly without raising ValueError
    for bad_ipv6 in ("ws://[::1/devtools/browser/1", "http://[::1:9222/json", "ws://[invalid]:9222/devtools/a"):
        ok, reason = validate_cdp_endpoint(bad_ipv6)
        assert not ok and reason == "invalid_cdp_url"

    # 2. Additional forbidden browser & WebView2 profile markers
    for marker_path in (
        tmp_path / "google-chrome" / "Default",
        tmp_path / "microsoft-edge" / "Default",
        tmp_path / "chromium" / "Default",
        tmp_path / "ui-profile" / "session",
        tmp_path / "webview2-profile" / "EBWebView",
    ):
        ok, reason = is_sterile_profile_path(marker_path, temp_root=tmp_path)
        assert not ok and "forbidden_browser_profile_marker" in reason

    # 3. Symlink temp_root rejected by is_sterile_profile_path and SterileCDPController.launch()
    real_root = tmp_path / "real_root"
    real_root.mkdir()
    sym_root = tmp_path / "sym_root"
    sym_root.symlink_to(real_root, target_is_directory=True)
    ok_sr, reason_sr = is_sterile_profile_path(sym_root / f"{STERILE_PROFILE_PREFIX}a", temp_root=sym_root)
    assert not ok_sr and reason_sr == "symlink_or_junction_rejected"

    ctrl_sym = SterileCDPController(opt_in=True, temp_root=sym_root)
    with pytest.raises(PermissionError, match="symlink"):
        ctrl_sym.launch()

    # 4. Relative path traversing a symlink ancestor rejected BEFORE resolving
    sym_sub = real_root / "sym_sub"
    target_sub = real_root / "actual_sub"
    target_sub.mkdir()
    sym_sub.symlink_to(target_sub, target_is_directory=True)
    monkeypatch.chdir(real_root)
    ok_rel, reason_rel = is_sterile_profile_path(
        Path("sym_sub") / f"{STERILE_PROFILE_PREFIX}rel",
        temp_root=real_root,
    )
    assert not ok_rel and reason_rel == "symlink_or_junction_rejected"

    # 5. Windows FILE_ATTRIBUTE_REPARSE_POINT (0x0400) detection in _is_link_or_junction
    class _FakeStat:
        st_file_attributes = 0x0400

    monkeypatch.setattr(win_cua.os, "lstat", lambda _p: _FakeStat())
    assert win_cua._is_link_or_junction(target_sub) is True


def test_synthetic_touch_tap_and_stroke_auto_query_virtual_origin() -> None:
    injected: list[tuple[int, int, int]] = []
    metrics = {SM_XVIRTUALSCREEN: -1920, SM_YVIRTUALSCREEN: -255}

    def _inject(_handle: int, pti: POINTER_TYPE_INFO, _count: int) -> bool:
        pi = pti.u.touchInfo.pointerInfo
        injected.append((pi.pointerFlags, pi.ptPixelLocation.x, pi.ptPixelLocation.y))
        return True

    ctrl = SyntheticTouchController(
        create_device_fn=lambda *_: 0x4242,
        inject_fn=_inject,
        destroy_device_fn=lambda _h: None,
        get_system_metrics_fn=metrics.__getitem__,
        sleep_fn=lambda _s: None,
    )
    # Default vleft=None, vtop=None MUST auto-query metrics and compensate (-(-1920), -(-255))
    assert ctrl.tap((10, -55)) == 2
    assert injected == [
        (SyntheticTouchController.DOWN_FLAGS, 1930, 200),
        (SyntheticTouchController.UP_FLAGS, 1930, 200),
    ]

    injected.clear()
    assert ctrl.stroke([(0, -255), (10, -155)], step_delay_s=0.0) == 3
    assert injected == [
        (SyntheticTouchController.DOWN_FLAGS, 1920, 0),
        (SyntheticTouchController.UPDATE_FLAGS, 1930, 100),
        (SyntheticTouchController.UP_FLAGS, 1930, 100),
    ]
    ctrl.close()


def test_cdp_session_hygiene_frame_filtering_and_active_port(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json
    import sys
    import threading
    import types

    # 1. _read_devtools_active_port rejects symlink DevToolsActivePort
    prof_sym = tmp_path / "prof_sym"
    prof_sym.mkdir()
    real_port_file = tmp_path / "outside_port"
    real_port_file.write_text("9222\n/devtools/browser/1\n", encoding="utf-8")
    (prof_sym / "DevToolsActivePort").symlink_to(real_port_file)
    with pytest.raises(PermissionError, match="symlink"):
        win_cua._read_devtools_active_port(prof_sym, timeout_s=0.2)

    # 2. _read_devtools_active_port tolerates partial/non-integer write then succeeds once complete
    prof_partial = tmp_path / "prof_partial"
    prof_partial.mkdir()
    port_path = prof_partial / "DevToolsActivePort"
    port_path.write_text("partial\n/devtools/browser/1\n", encoding="utf-8")

    def _finish_write() -> None:
        import time

        time.sleep(0.06)
        port_path.write_text("9333\n/devtools/browser/abc\n", encoding="utf-8")

    t = threading.Thread(target=_finish_write, daemon=True)
    t.start()
    ep = win_cua._read_devtools_active_port(prof_partial, timeout_s=1.0)
    t.join(timeout=1.0)
    assert ep == "ws://127.0.0.1:9333/devtools/browser/abc"

    # 3. send_cdp_command skips unsolicited CDP event frames until matching id
    sent_payloads: list[dict[str, Any]] = []
    frames = [
        json.dumps({"method": "Page.frameNavigated", "params": {}}),
        json.dumps({"id": 999, "result": {"wrong": True}}),
        json.dumps({"id": 1, "result": {"frameId": "F1"}}),
    ]

    class _FakeSock:
        def __init__(self) -> None:
            self._idx = 0

        def __enter__(self) -> _FakeSock:
            return self

        def __exit__(self, *args: object) -> None:
            return None

        def send(self, data: str) -> None:
            sent_payloads.append(json.loads(data))

        def recv(self, timeout: float | None = None) -> str:
            msg = frames[self._idx]
            self._idx += 1
            return msg

    fake_ws_mod = types.ModuleType("websockets")
    fake_sync_mod = types.ModuleType("websockets.sync")
    fake_client_mod = types.ModuleType("websockets.sync.client")
    fake_client_mod.connect = lambda *_a, **_kw: _FakeSock()  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "websockets", fake_ws_mod)
    monkeypatch.setitem(sys.modules, "websockets.sync", fake_sync_mod)
    monkeypatch.setitem(sys.modules, "websockets.sync.client", fake_client_mod)

    class _FakeProc:
        def terminate(self) -> None:
            pass

        def wait(self, timeout: float | None = None) -> int:
            return 0

    ctrl = SterileCDPController(
        opt_in=True,
        temp_root=tmp_path,
        process_launcher=lambda _a: _FakeProc(),
        endpoint_resolver=lambda _p, _d: "ws://127.0.0.1:41234/devtools/browser/simmy",
    )
    ctrl.launch()
    try:
        reply = ctrl.send_cdp_command("Page.navigate", {"url": "https://example.com"})
        assert reply == {"id": 1, "result": {"frameId": "F1"}}
        assert sent_payloads == [{"id": 1, "method": "Page.navigate", "params": {"url": "https://example.com"}}]
    finally:
        ctrl.close()
