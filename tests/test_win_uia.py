"""Comprehensive cross-platform ABI, mock-COM, security, watchdog & logic tests for `simmy.win_uia`.

Runs 100% offline on Linux/macOS/Windows with 0 skips and ZERO `comtypes` dependency.
"""

from __future__ import annotations

import ast
import ctypes
import threading
import time
from pathlib import Path
from typing import Any

import pytest

import simmy.win_uia as win_uia
from simmy.win_uia import (
    CLSID_CUIAutomation,
    CLSID_CUIAutomation8,
    COINIT_APARTMENTTHREADED,
    DWMWA_CLOAKED,
    EM_GETPASSWORDCHAR,
    ES_PASSWORD,
    GUID,
    IID_IAccessible,
    IID_IUIAutomation,
    IID_IUIAutomation2,
    IID_IUIAutomationCacheRequest,
    IID_IUIAutomationCondition,
    IID_IUIAutomationElement,
    IID_IUIAutomationElementArray,
    IID_IUIAutomationInvokePattern,
    IID_IUIAutomationScrollItemPattern,
    IID_IUIAutomationSelectionItemPattern,
    IID_IUIAutomationTextPattern,
    IID_IUIAutomationTogglePattern,
    IID_IUIAutomationValuePattern,
    MAX_FIND_VALUE_READS,
    MAX_ORPHAN_THREADS,
    MAX_PROTOCOL_ELEMENTS,
    MAX_SUMMARY_CHARS,
    MSAA_TIMEOUT_S,
    OBJID_CLIENT,
    POINT,
    RECT,
    STATE_SYSTEM_PROTECTED,
    VARIANT,
    VT_ARRAY_R8,
    VT_BOOL,
    VT_BSTR,
    VT_EMPTY,
    VT_I4,
    VTABLE_ACC_GET_CHILD_COUNT,
    VTABLE_ACC_GET_HELP,
    VTABLE_ACC_GET_NAME,
    VTABLE_ACC_GET_ROLE,
    VTABLE_ACC_GET_STATE,
    VTABLE_ACC_GET_VALUE,
    VTABLE_ACC_LOCATION,
    VTABLE_CACHE_ADD_PATTERN,
    VTABLE_CACHE_ADD_PROPERTY,
    VTABLE_CACHE_PUT_TREE_SCOPE,
    VTABLE_ELEM_ARRAY_GET_ELEMENT,
    VTABLE_ELEM_ARRAY_GET_LENGTH,
    VTABLE_ELEM_FIND_ALL_BUILD_CACHE,
    VTABLE_ELEM_GET_CACHED_AUTOMATION_ID,
    VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE,
    VTABLE_ELEM_GET_CACHED_CLASS_NAME,
    VTABLE_ELEM_GET_CACHED_CONTROL_TYPE,
    VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS,
    VTABLE_ELEM_GET_CACHED_HELP_TEXT,
    VTABLE_ELEM_GET_CACHED_IS_ENABLED,
    VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN,
    VTABLE_ELEM_GET_CACHED_IS_PASSWORD,
    VTABLE_ELEM_GET_CACHED_NAME,
    VTABLE_ELEM_GET_CACHED_NATIVE_WINDOW_HANDLE,
    VTABLE_ELEM_GET_CACHED_PROCESS_ID,
    VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE,
    VTABLE_ELEM_GET_CURRENT_AUTOMATION_ID,
    VTABLE_ELEM_GET_CURRENT_CONTROL_TYPE,
    VTABLE_ELEM_GET_CURRENT_HELP_TEXT,
    VTABLE_ELEM_GET_CURRENT_IS_PASSWORD,
    VTABLE_ELEM_GET_CURRENT_NAME,
    VTABLE_ELEM_GET_CURRENT_NATIVE_WINDOW_HANDLE,
    VTABLE_ELEM_GET_CURRENT_PATTERN,
    VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
    VTABLE_ELEM_GET_CURRENT_PROCESS_ID,
    VTABLE_ELEM_GET_CURRENT_PROPERTY_VALUE,
    VTABLE_INVOKE_INVOKE,
    VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW,
    VTABLE_SELECTION_ITEM_SELECT,
    VTABLE_TEXT_GET_SELECTION,
    VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT,
    VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH,
    VTABLE_TEXT_RANGE_GET_TEXT,
    VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE,
    VTABLE_TOGGLE_TOGGLE,
    VTABLE_UIA2_PUT_CONNECTION_TIMEOUT,
    VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT,
    VTABLE_UIA_CREATE_AND_CONDITION,
    VTABLE_UIA_CREATE_CACHE_REQUEST,
    VTABLE_UIA_CREATE_PROPERTY_CONDITION,
    VTABLE_UIA_CREATE_TRUE_CONDITION,
    VTABLE_UIA_ELEMENT_FROM_HANDLE,
    VTABLE_UIA_GET_FOCUSED_ELEMENT,
    VTABLE_UNKNOWN_ADDREF,
    VTABLE_UNKNOWN_QUERYINTERFACE,
    VTABLE_UNKNOWN_RELEASE,
    VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY,
    VTABLE_VALUE_GET_CURRENT_VALUE,
    VTABLE_VALUE_SET_VALUE,
    WS_POPUP,
    ExpandCollapseState_Collapsed,
    ToggleState_On,
    TreeScope_Descendants,
    TreeScope_Element,
    TreeScope_Subtree,
    UIA_AutomationIdPropertyId,
    UIA_BoundingRectanglePropertyId,
    UIA_ButtonControlTypeId,
    UIA_ComboBoxControlTypeId,
    UIA_ControlTypePropertyId,
    UIA_DocumentControlTypeId,
    UIA_EditControlTypeId,
    UIA_ExpandCollapseStatePropertyId,
    UIA_HasKeyboardFocusPropertyId,
    UIA_HelpTextPropertyId,
    UIA_InvokePatternId,
    UIA_IsDialogPropertyId,
    UIA_IsEnabledPropertyId,
    UIA_IsOffscreenPropertyId,
    UIA_IsPasswordPropertyId,
    UIA_NamePropertyId,
    UIA_ProcessIdPropertyId,
    UIA_ScrollItemPatternId,
    UIA_SelectionItemPatternId,
    UIA_TextPatternId,
    UIA_TogglePatternId,
    UIA_ToggleToggleStatePropertyId,
    UIA_ValuePatternId,
    UIA_ValueValuePropertyId,
    UIACircuitOpenError,
    UIASnapshot,
    UIATimeoutError,
    UIAWorker,
    _ComSession,
    _create_uia_instance,
    _extract_rect_from_variant,
    _find_and_scroll_in_worker,
    _make_variant_i4,
    _msaa_query_guarded,
    _uia_create_property_condition,
    _uia_scan_hwnds_in_worker,
    extract_window_context,
    find_elements,
    format_uia_summary,
    is_popup_window_info,
    is_sensitive_element,
    msaa_query_window,
    query_foreground_ax,
    query_foreground_ax_rich,
    rank_and_cap_elements,
    resolve_foreground_hwnd,
    sanitize_uia_element,
    screen_rect_to_frame,
    to_protocol_element,
    uia_get_selected_text,
    uia_get_value,
    uia_invoke_element,
    uia_scroll_into_view,
    uia_select_element,
    uia_set_value,
    uia_toggle_element,
)

# ===========================================================================
# Mock COM Infrastructure (real in-memory ctypes vtables on Linux/Windows)
# ===========================================================================


class _MockCOMObject:
    """In-memory COM interface object with a real ctypes vtable for cross-platform ABI tests."""

    def __init__(self, num_slots: int = 90) -> None:
        self._callbacks: list[Any] = []
        self._vtable = (ctypes.c_void_p * num_slots)()
        self._vtable_ptr = ctypes.c_void_p(ctypes.addressof(self._vtable))
        self.refcount = 1
        self.release_calls = 0

        def _qi(_this: int, _riid: Any, _ppv: Any) -> int:
            return -2147467262  # E_NOINTERFACE

        def _addref(_this: int) -> int:
            self.refcount += 1
            return self.refcount

        def _release(_this: int) -> int:
            self.release_calls += 1
            self.refcount -= 1
            return max(0, self.refcount)

        self.set_slot(
            VTABLE_UNKNOWN_QUERYINTERFACE, _qi, ctypes.c_int32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )
        self.set_slot(VTABLE_UNKNOWN_ADDREF, _addref, ctypes.c_uint32)
        self.set_slot(VTABLE_UNKNOWN_RELEASE, _release, ctypes.c_uint32)

    @property
    def ptr(self) -> int:
        return ctypes.addressof(self._vtable_ptr)

    def set_slot(self, slot: int, fn: Any, restype: Any, *argtypes: Any) -> None:
        cb = win_uia._COM_FUNCTYPE(restype, ctypes.c_void_p, *argtypes)(fn)
        self._callbacks.append(cb)
        self._vtable[slot] = ctypes.cast(cb, ctypes.c_void_p)


class _MockOleAut32:
    """Tracks every BSTR, VARIANT, and SAFEARRAY allocation & deallocation."""

    def __init__(self) -> None:
        self._bstrs: dict[int, ctypes.Array[ctypes.c_wchar]] = {}
        self.bstr_allocs = 0
        self.bstr_frees = 0
        self.variant_clears = 0
        self._safearrays: dict[int, ctypes.Array[ctypes.c_double]] = {}
        self.safearray_access = 0
        self.safearray_unaccess = 0
        self.safearray_destroys = 0

    def alloc_bstr(self, text: str) -> int:
        buf = ctypes.create_unicode_buffer(text)
        addr = ctypes.addressof(buf)
        self._bstrs[addr] = buf
        self.bstr_allocs += 1
        return addr

    def SysAllocString(self, text: str) -> int:
        return self.alloc_bstr(text)

    def SysStringLen(self, ptr: ctypes.c_void_p) -> int:
        addr = int(ptr.value or 0)
        buf = self._bstrs.get(addr)
        if buf is None:
            return 0
        return len(buf.value)

    def SysFreeString(self, ptr: ctypes.c_void_p) -> None:
        addr = int(ptr.value or 0)
        assert addr in self._bstrs, f"SysFreeString called on unknown or already-freed BSTR {addr:#x}"
        del self._bstrs[addr]
        self.bstr_frees += 1

    def alloc_safearray_r8(self, values: tuple[float, ...]) -> int:
        arr = (ctypes.c_double * len(values))(*values)
        addr = ctypes.addressof(arr)
        self._safearrays[addr] = arr
        return addr

    def SafeArrayGetLBound(self, psa: ctypes.c_void_p, _dim: int, plb: Any) -> int:
        assert int(psa.value or 0) in self._safearrays
        plb._obj.value = 0
        return 0

    def SafeArrayGetUBound(self, psa: ctypes.c_void_p, _dim: int, pub: Any) -> int:
        arr = self._safearrays[int(psa.value or 0)]
        pub._obj.value = len(arr) - 1
        return 0

    def SafeArrayAccessData(self, psa: ctypes.c_void_p, ppdata: Any) -> int:
        arr = self._safearrays[int(psa.value or 0)]
        ppdata._obj.value = ctypes.addressof(arr)
        self.safearray_access += 1
        return 0

    def SafeArrayUnaccessData(self, psa: ctypes.c_void_p) -> int:
        assert int(psa.value or 0) in self._safearrays
        self.safearray_unaccess += 1
        return 0

    def SafeArrayDestroy(self, psa: ctypes.c_void_p) -> int:
        addr = int(psa.value or 0)
        assert addr in self._safearrays, f"SafeArrayDestroy double-free or invalid ptr {addr:#x}"
        del self._safearrays[addr]
        self.safearray_destroys += 1
        return 0

    def VariantClear(self, pvar: Any) -> int:
        v = pvar._obj
        self.variant_clears += 1
        if v.vt == VT_BSTR and v.val.pVal:
            self.SysFreeString(ctypes.c_void_p(int(v.val.pVal)))
        elif v.vt == VT_ARRAY_R8 and v.val.pVal:
            # Would raise AssertionError if double-freed after SafeArrayDestroy!
            self.SafeArrayDestroy(ctypes.c_void_p(int(v.val.pVal)))
        v.vt = VT_EMPTY
        v.val.pVal = None
        return 0


# ===========================================================================
# 1. ABI Layout, GUIDs, Structs & 0-Based Vtable Slot Verification Tests
# ===========================================================================


def test_com_struct_sizes_and_variant_natural_alignment():
    assert ctypes.sizeof(GUID) == 16
    assert ctypes.sizeof(RECT) == 16
    assert ctypes.sizeof(POINT) == 8

    expected_variant_size = 24 if ctypes.sizeof(ctypes.c_void_p) == 8 else 16
    assert ctypes.sizeof(VARIANT) == expected_variant_size
    assert VARIANT.vt.offset == 0
    assert VARIANT.wReserved1.offset == 2
    assert VARIANT.wReserved2.offset == 4
    assert VARIANT.wReserved3.offset == 6
    assert VARIANT.val.offset == 8


def test_all_uia_and_msaa_guids_match_winsdk():
    expected: list[tuple[GUID, str]] = [
        (CLSID_CUIAutomation8, "{e22ad333-b25f-460c-83d0-0581107395c9}"),
        (CLSID_CUIAutomation, "{ff48dba4-60ef-4201-aa87-54103eef594e}"),
        (IID_IUIAutomation, "{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}"),
        (IID_IUIAutomation2, "{34723aff-0c9d-49d0-9896-7ab52df8cd8a}"),
        (IID_IUIAutomationElement, "{d22108aa-8ac5-49a5-837b-37bbb3d7591e}"),
        (IID_IUIAutomationCacheRequest, "{b32a92b5-bc25-4078-9c08-d7ee95c48e03}"),
        (IID_IUIAutomationCondition, "{352ffba8-0973-437c-a61f-f64cafd81df9}"),
        (IID_IUIAutomationElementArray, "{14314595-b4bc-4055-95f2-58f2e42c9855}"),
        (IID_IUIAutomationScrollItemPattern, "{b488300f-d015-4f19-9c29-bb595e3645ef}"),
        (IID_IUIAutomationInvokePattern, "{fb377fbe-8ea6-46d5-9c73-6499642d3059}"),
        (IID_IUIAutomationValuePattern, "{a94cd8b1-0844-4cd6-9d2d-640537ab39e9}"),
        (IID_IUIAutomationTogglePattern, "{94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70}"),
        (IID_IUIAutomationSelectionItemPattern, "{a8efa66a-0fda-421a-9194-38021f3578ea}"),
        (IID_IUIAutomationTextPattern, "{32eba289-3583-42c9-9c59-3b6d9a1e9b6a}"),
        (IID_IAccessible, "{618736e0-3c3d-11cf-810c-00aa00389b71}"),
    ]
    for guid_obj, text in expected:
        assert guid_obj.to_bytes() == GUID.from_string(text).to_bytes()
        assert len(guid_obj.to_bytes()) == 16


def test_all_zero_based_vtable_slots_and_ids_match_winsdk_idl():
    # IUnknown
    assert VTABLE_UNKNOWN_QUERYINTERFACE == 0
    assert VTABLE_UNKNOWN_ADDREF == 1
    assert VTABLE_UNKNOWN_RELEASE == 2

    # IUIAutomation & IUIAutomation2
    assert VTABLE_UIA_ELEMENT_FROM_HANDLE == 6
    assert VTABLE_UIA_GET_FOCUSED_ELEMENT == 8
    assert VTABLE_UIA_CREATE_CACHE_REQUEST == 20
    assert VTABLE_UIA_CREATE_TRUE_CONDITION == 21
    assert VTABLE_UIA_CREATE_PROPERTY_CONDITION == 23
    assert VTABLE_UIA_CREATE_AND_CONDITION == 25
    assert VTABLE_UIA2_PUT_CONNECTION_TIMEOUT == 61
    assert VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT == 63

    # IUIAutomationCacheRequest
    assert VTABLE_CACHE_ADD_PROPERTY == 3
    assert VTABLE_CACHE_ADD_PATTERN == 4
    assert VTABLE_CACHE_PUT_TREE_SCOPE == 7

    # IUIAutomationElement (verified against WinSDK UIAutomationClient.idl: Cached == Current + 32)
    assert VTABLE_ELEM_FIND_ALL_BUILD_CACHE == 8
    assert VTABLE_ELEM_GET_CURRENT_PROPERTY_VALUE == 10
    assert VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE == 12
    assert VTABLE_ELEM_GET_CURRENT_PATTERN_AS == 14
    assert VTABLE_ELEM_GET_CURRENT_PATTERN == 16
    assert VTABLE_ELEM_GET_CACHED_PROCESS_ID == VTABLE_ELEM_GET_CURRENT_PROCESS_ID + 32 == 52
    assert VTABLE_ELEM_GET_CACHED_CONTROL_TYPE == VTABLE_ELEM_GET_CURRENT_CONTROL_TYPE + 32 == 53
    assert VTABLE_ELEM_GET_CACHED_NAME == VTABLE_ELEM_GET_CURRENT_NAME + 32 == 55
    assert VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS == 58
    assert VTABLE_ELEM_GET_CACHED_IS_ENABLED == 60
    assert VTABLE_ELEM_GET_CACHED_AUTOMATION_ID == VTABLE_ELEM_GET_CURRENT_AUTOMATION_ID + 32 == 61
    assert VTABLE_ELEM_GET_CACHED_CLASS_NAME == 62
    assert VTABLE_ELEM_GET_CACHED_HELP_TEXT == VTABLE_ELEM_GET_CURRENT_HELP_TEXT + 32 == 63
    assert VTABLE_ELEM_GET_CACHED_IS_PASSWORD == VTABLE_ELEM_GET_CURRENT_IS_PASSWORD + 32 == 67
    assert VTABLE_ELEM_GET_CACHED_NATIVE_WINDOW_HANDLE == VTABLE_ELEM_GET_CURRENT_NATIVE_WINDOW_HANDLE + 32 == 68
    assert VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN == 70
    assert VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE == 75

    # Arrays & Patterns
    assert VTABLE_ELEM_ARRAY_GET_LENGTH == 3
    assert VTABLE_ELEM_ARRAY_GET_ELEMENT == 4
    assert VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW == 3
    assert VTABLE_INVOKE_INVOKE == 3
    assert VTABLE_VALUE_SET_VALUE == 3
    assert VTABLE_VALUE_GET_CURRENT_VALUE == 4
    assert VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY == 5
    assert VTABLE_TOGGLE_TOGGLE == 3
    assert VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE == 4
    assert VTABLE_SELECTION_ITEM_SELECT == 3
    assert VTABLE_TEXT_GET_SELECTION == 5
    assert VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH == 3
    assert VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT == 4
    assert VTABLE_TEXT_RANGE_GET_TEXT == 12

    # IAccessible (IDispatch 0..6, IAccessible 7..27)
    assert VTABLE_ACC_GET_CHILD_COUNT == 8
    assert VTABLE_ACC_GET_NAME == 10
    assert VTABLE_ACC_GET_VALUE == 11
    assert VTABLE_ACC_GET_ROLE == 13
    assert VTABLE_ACC_GET_STATE == 14
    assert VTABLE_ACC_LOCATION == 22

    # UIA Property & Pattern IDs
    assert UIA_BoundingRectanglePropertyId == 30001
    assert UIA_ProcessIdPropertyId == 30002
    assert UIA_ControlTypePropertyId == 30003
    assert UIA_NamePropertyId == 30005
    assert UIA_HasKeyboardFocusPropertyId == 30008
    assert UIA_IsEnabledPropertyId == 30010
    assert UIA_AutomationIdPropertyId == 30011
    assert UIA_HelpTextPropertyId == 30013
    assert UIA_IsPasswordPropertyId == 30019
    assert UIA_IsOffscreenPropertyId == 30022
    assert UIA_ValueValuePropertyId == 30045
    assert UIA_ExpandCollapseStatePropertyId == 30070
    assert UIA_ToggleToggleStatePropertyId == 30086
    assert UIA_IsDialogPropertyId == 30174
    assert UIA_InvokePatternId == 10000
    assert UIA_ValuePatternId == 10002
    assert UIA_SelectionItemPatternId == 10010
    assert UIA_TextPatternId == 10014
    assert UIA_TogglePatternId == 10015
    assert UIA_ScrollItemPatternId == 10017
    assert TreeScope_Element == 1
    assert TreeScope_Subtree == 7
    assert TreeScope_Descendants == 4
    assert COINIT_APARTMENTTHREADED == 2
    assert MSAA_TIMEOUT_S == 1.0
    assert MAX_FIND_VALUE_READS == 64
    assert DWMWA_CLOAKED == 14
    assert OBJID_CLIENT == 0xFFFFFFFC
    assert ES_PASSWORD == 0x20
    assert EM_GETPASSWORDCHAR == 0xD2
    assert STATE_SYSTEM_PROTECTED == 0x20000000


# ===========================================================================
# 2. Mock-COM Vtable Dispatch, Resource Hygiene & MSAA Fallback Tests
# ===========================================================================


def test_mock_com_create_uia8_timeouts_and_fallback_to_uia7():
    timeouts: list[tuple[str, int]] = []
    mock_uia2 = _MockCOMObject(70)
    mock_uia2.set_slot(
        VTABLE_UIA2_PUT_CONNECTION_TIMEOUT,
        lambda _this, ms: timeouts.append(("conn", int(ms))) or 0,
        ctypes.c_int32,
        ctypes.c_uint32,
    )
    mock_uia2.set_slot(
        VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT,
        lambda _this, ms: timeouts.append(("tx", int(ms))) or 0,
        ctypes.c_int32,
        ctypes.c_uint32,
    )

    class _FakeOle32Uia8:
        def __init__(self, fail_uia8: bool = False) -> None:
            self.fail_uia8 = fail_uia8
            self.calls: list[tuple[bytes, bytes]] = []

        def CoCreateInstance(self, pclsid: Any, _unk: Any, _ctx: int, piid: Any, ppv: Any) -> int:
            clsid_b = pclsid._obj.to_bytes()
            iid_b = piid._obj.to_bytes()
            self.calls.append((clsid_b, iid_b))
            if clsid_b == CLSID_CUIAutomation8.to_bytes() and not self.fail_uia8:
                ppv._obj.value = mock_uia2.ptr
                return 0
            if clsid_b == CLSID_CUIAutomation.to_bytes():
                ppv._obj.value = mock_uia2.ptr
                return 0
            return -2147221164  # REGDB_E_CLASSNOTREG

    ole_ok = _FakeOle32Uia8(fail_uia8=False)
    ptr, is_uia2 = _create_uia_instance(ole_ok)
    assert ptr == mock_uia2.ptr and is_uia2 is True
    assert timeouts == [("conn", 1500), ("tx", 1500)]
    assert ole_ok.calls == [(CLSID_CUIAutomation8.to_bytes(), IID_IUIAutomation2.to_bytes())]

    # Fallback to CUIAutomation + IID_IUIAutomation
    ole_fb = _FakeOle32Uia8(fail_uia8=True)
    ptr2, is_uia2_fb = _create_uia_instance(ole_fb)
    assert ptr2 == mock_uia2.ptr and is_uia2_fb is False
    assert ole_fb.calls == [
        (CLSID_CUIAutomation8.to_bytes(), IID_IUIAutomation2.to_bytes()),
        (CLSID_CUIAutomation.to_bytes(), IID_IUIAutomation.to_bytes()),
    ]


def test_mock_com_create_property_condition_passes_variant_by_value():
    seen: list[tuple[int, int, int]] = []
    mock_cond = _MockCOMObject(10)
    mock_uia = _MockCOMObject(70)

    def _create_prop_cond(_this: int, prop_id: int, val: VARIANT, ppcond: Any) -> int:
        seen.append((int(prop_id), int(val.vt), int(val.val.lVal)))
        ppcond[0] = mock_cond.ptr
        return 0

    mock_uia.set_slot(
        VTABLE_UIA_CREATE_PROPERTY_CONDITION,
        _create_prop_cond,
        ctypes.c_int32,
        ctypes.c_int32,
        VARIANT,
        ctypes.POINTER(ctypes.c_void_p),
    )
    cond_ptr = _uia_create_property_condition(mock_uia.ptr, UIA_ControlTypePropertyId, _make_variant_i4(50000))
    assert cond_ptr == mock_cond.ptr
    assert seen == [(UIA_ControlTypePropertyId, VT_I4, 50000)]


def test_mock_com_batched_scan_hygiene_safearray_and_password_never_read():
    oleaut = _MockOleAut32()
    cached_props: list[int] = []
    tree_scopes: list[int] = []
    value_reads: list[str] = []

    def _set0(out: Any, val: Any) -> int:
        out[0] = val
        return 0

    def _make_mock_elem(
        *,
        ct: int,
        name: str,
        aid: str = "",
        is_pwd: bool = False,
        offscreen: bool = False,
        enabled: bool = True,
        focused: bool = False,
        rect: tuple[int, int, int, int] = (100, 100, 300, 140),
        use_safearray_rect: bool = False,
        val_text: str = "",
        is_dialog: bool = False,
        toggle: int | None = None,
    ) -> _MockCOMObject:
        el = _MockCOMObject(86)
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_CONTROL_TYPE,
            lambda _t, out: _set0(out, ct),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN,
            lambda _t, out: _set0(out, 1 if offscreen else 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_IS_PASSWORD,
            lambda _t, out: _set0(out, 1 if is_pwd else 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_IS_ENABLED,
            lambda _t, out: _set0(out, 1 if enabled else 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS,
            lambda _t, out: _set0(out, 1 if focused else 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_NATIVE_WINDOW_HANDLE,
            lambda _t, out: _set0(out, 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_NAME,
            lambda _t, out: _set0(out, oleaut.alloc_bstr(name)),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_AUTOMATION_ID,
            lambda _t, out: _set0(out, oleaut.alloc_bstr(aid)),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_CLASS_NAME,
            lambda _t, out: _set0(out, oleaut.alloc_bstr("Edit")),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_HELP_TEXT,
            lambda _t, out: _set0(out, oleaut.alloc_bstr("")),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )

        def _get_rc(_t: int, prc: Any) -> int:
            if use_safearray_rect:
                return -2147467259  # E_FAIL -> forces fallback to VT_ARRAY|VT_R8
            rc = prc.contents
            rc.left, rc.top, rc.right, rc.bottom = rect
            return 0

        el.set_slot(VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE, _get_rc, ctypes.c_int32, ctypes.POINTER(RECT))

        def _get_cached_prop(_t: int, pid: int, pvar: Any) -> int:
            v = pvar.contents
            if pid == UIA_BoundingRectanglePropertyId and use_safearray_rect:
                l, t, r, b = rect
                v.vt = VT_ARRAY_R8
                v.val.pVal = oleaut.alloc_safearray_r8((float(l), float(t), float(r - l), float(b - t)))
                return 0
            if pid == UIA_IsDialogPropertyId:
                v.vt = VT_BOOL
                v.val.iVal = -1 if is_dialog else 0
                return 0
            if pid == UIA_ToggleToggleStatePropertyId and toggle is not None:
                v.vt = VT_I4
                v.val.lVal = toggle
                return 0
            v.vt = VT_EMPTY
            return 0

        el.set_slot(
            VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE,
            _get_cached_prop,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(VARIANT),
        )

        def _get_current_prop(_t: int, pid: int, pvar: Any) -> int:
            if pid == UIA_ValueValuePropertyId:
                value_reads.append(name)
                v = pvar.contents
                v.vt = VT_BSTR
                v.val.pVal = oleaut.alloc_bstr(val_text)
                return 0
            return -2147467259

        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_PROPERTY_VALUE,
            _get_current_prop,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(VARIANT),
        )
        return el

    # Build 4 elements: 1) normal Edit (using SAFEARRAY rect), 2) password Edit (IsPassword=True), 3) heuristic OTP Edit, 4) Toggle button
    e_search = _make_mock_elem(
        ct=UIA_EditControlTypeId,
        name="Search",
        aid="searchBox",
        rect=(200, 80, 600, 120),
        use_safearray_rect=True,
        val_text="simmy docs",
        focused=True,
    )
    e_pwd = _make_mock_elem(
        ct=UIA_EditControlTypeId,
        name="Account Field",
        is_pwd=True,
        rect=(200, 140, 600, 180),
        val_text="TOP-SECRET-1",
    )
    e_otp = _make_mock_elem(
        ct=UIA_EditControlTypeId,
        name="Enter OTP code",
        is_pwd=False,
        rect=(200, 200, 600, 240),
        val_text="999888",
    )
    e_btn = _make_mock_elem(
        ct=UIA_ButtonControlTypeId,
        name="Sign In",
        rect=(200, 260, 320, 300),
        toggle=ToggleState_On,
    )
    elems = [e_search, e_pwd, e_otp, e_btn]

    mock_arr = _MockCOMObject(10)
    mock_arr.set_slot(
        VTABLE_ELEM_ARRAY_GET_LENGTH,
        lambda _t, out: _set0(out, len(elems)),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    )
    mock_arr.set_slot(
        VTABLE_ELEM_ARRAY_GET_ELEMENT,
        lambda _t, idx, out: _set0(out, elems[idx].ptr),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )

    mock_root = _MockCOMObject(20)
    mock_root.set_slot(
        VTABLE_ELEM_FIND_ALL_BUILD_CACHE,
        lambda _t, scope, _c, _cr, out: _set0(out, mock_arr.ptr),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )

    mock_cr = _MockCOMObject(15)
    mock_cr.set_slot(
        VTABLE_CACHE_ADD_PROPERTY, lambda _t, pid: cached_props.append(int(pid)) or 0, ctypes.c_int32, ctypes.c_int32
    )
    mock_cr.set_slot(
        VTABLE_CACHE_PUT_TREE_SCOPE, lambda _t, sc: tree_scopes.append(int(sc)) or 0, ctypes.c_int32, ctypes.c_int32
    )

    mock_cond = _MockCOMObject(10)

    mock_uia = _MockCOMObject(70)
    mock_uia.set_slot(
        VTABLE_UIA_CREATE_CACHE_REQUEST,
        lambda _t, out: _set0(out, mock_cr.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_CREATE_TRUE_CONDITION,
        lambda _t, out: _set0(out, mock_cond.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_ELEMENT_FROM_HANDLE,
        lambda _t, _hwnd, out: _set0(out, mock_root.ptr),
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_GET_FOCUSED_ELEMENT, lambda _t, out: -2147467259, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
    )

    sess = _ComSession(uia_ptr=mock_uia.ptr, is_uia2=True, ole32=None, oleaut32=oleaut)
    out, sel = _uia_scan_hwnds_in_worker(
        sess,
        [(0x1234, False)],
        frame_w=1280,
        frame_h=720,
        display_rect=(0, 0, 1280, 720),
    )

    assert sel == ""
    assert len(out) == 4
    assert tree_scopes == [TreeScope_Element]
    assert TreeScope_Element == 1
    assert UIA_IsPasswordPropertyId in cached_props
    assert UIA_ValueValuePropertyId not in cached_props  # Never cached blindly for passwords!

    # Password & OTP fields NEVER had UIA_ValueValuePropertyId read over COM!
    assert value_reads == ["Search"]
    by_title = {e["title"]: e for e in out}
    assert by_title["Search"]["value"] == "simmy docs"
    assert by_title["Search"]["x"] == 200 and by_title["Search"]["w"] == 400
    assert by_title["Account Field"]["is_password"] is True
    assert by_title["Account Field"]["value"] == ""
    assert by_title["Account Field"]["masked_value"] == "[PASSWORD]"
    assert by_title["Enter OTP code"]["is_password"] is True
    assert by_title["Enter OTP code"]["value"] == ""
    assert by_title["Sign In"]["toggle_state"] == "on"

    # Zero COM / BSTR / SAFEARRAY leaks!
    assert oleaut.bstr_allocs == oleaut.bstr_frees
    assert oleaut.safearray_access == 1
    assert oleaut.safearray_unaccess == 1
    assert oleaut.safearray_destroys == 1
    assert mock_cr.refcount == 0
    assert mock_cond.refcount == 0
    assert mock_root.refcount == 0
    assert mock_arr.refcount == 0
    assert all(e.refcount == 0 for e in elems)


def test_mock_com_focused_password_never_reads_text_pattern_and_in_window_dialog_marks_popup():
    oleaut = _MockOleAut32()
    text_pat_queries: list[str] = []

    def _set0(out: Any, val: Any) -> int:
        out[0] = val
        return 0

    def _make_focused(
        *,
        name: str,
        is_pwd: bool,
        aid: str = "",
        help_text: str = "",
        ct: int = UIA_EditControlTypeId,
    ) -> _MockCOMObject:
        el = _MockCOMObject(40)
        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_IS_PASSWORD,
            lambda _t, out: _set0(out, 1 if is_pwd else 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_CONTROL_TYPE,
            lambda _t, out: _set0(out, ct),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_NAME,
            lambda _t, out: _set0(out, oleaut.alloc_bstr(name)),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_AUTOMATION_ID,
            lambda _t, out: _set0(out, oleaut.alloc_bstr(aid)),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_HELP_TEXT,
            lambda _t, out: _set0(out, oleaut.alloc_bstr(help_text)),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_NATIVE_WINDOW_HANDLE,
            lambda _t, out: _set0(out, 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )

        txt_range = _MockCOMObject(20)
        txt_range.set_slot(
            VTABLE_TEXT_RANGE_GET_TEXT,
            lambda _t, maxlen, out: _set0(out, oleaut.alloc_bstr("highlighted text"[:maxlen])),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        txt_arr = _MockCOMObject(10)
        txt_arr.set_slot(
            VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH,
            lambda _t, out: _set0(out, 1),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        txt_arr.set_slot(
            VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT,
            lambda _t, _i, out: _set0(out, txt_range.ptr),
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        txt_pat = _MockCOMObject(10)
        txt_pat.set_slot(
            VTABLE_TEXT_GET_SELECTION,
            lambda _t, out: _set0(out, txt_arr.ptr),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el._keep = (txt_range, txt_arr, txt_pat)  # type: ignore[attr-defined]

        def _get_pat(_t: int, pid: int, _riid: Any, out: Any) -> int:
            text_pat_queries.append(name)
            if pid == UIA_TextPatternId:
                txt_pat.refcount = 1
                txt_arr.refcount = 1
                txt_range.refcount = 1
                out[0] = txt_pat.ptr
                return 0
            return -2147467259

        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            _get_pat,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        return el

    mock_cr = _MockCOMObject(15)
    mock_cr.set_slot(VTABLE_CACHE_ADD_PROPERTY, lambda _t, _pid: 0, ctypes.c_int32, ctypes.c_int32)
    mock_cr.set_slot(VTABLE_CACHE_PUT_TREE_SCOPE, lambda _t, _sc: 0, ctypes.c_int32, ctypes.c_int32)
    mock_cond = _MockCOMObject(10)
    mock_arr = _MockCOMObject(10)
    mock_arr.set_slot(
        VTABLE_ELEM_ARRAY_GET_LENGTH, lambda _t, out: _set0(out, 0), ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
    )
    mock_arr.set_slot(
        VTABLE_ELEM_ARRAY_GET_ELEMENT,
        lambda _t, _i, out: _set0(out, 0),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_root = _MockCOMObject(20)
    mock_root.set_slot(
        VTABLE_ELEM_FIND_ALL_BUILD_CACHE,
        lambda _t, _s, _c, _cr, out: _set0(out, mock_arr.ptr),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )

    focused_pwd = _make_focused(name="Master Password", is_pwd=True)
    focused_aid_secret = _make_focused(name="Field 1", is_pwd=False, aid="userpwd")
    focused_help_secret = _make_focused(name="Field 2", is_pwd=False, help_text="Enter your 6-digit OTP code")
    focused_combo_secret = _make_focused(name="API Key", is_pwd=False, ct=UIA_ComboBoxControlTypeId)
    focused_doc = _make_focused(name="Notes Editor", is_pwd=False, aid="notesEditor", help_text="Write notes")
    active_focused = [focused_pwd]

    mock_uia = _MockCOMObject(70)
    mock_uia.set_slot(
        VTABLE_UIA_CREATE_CACHE_REQUEST,
        lambda _t, out: _set0(out, mock_cr.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_CREATE_TRUE_CONDITION,
        lambda _t, out: _set0(out, mock_cond.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_ELEMENT_FROM_HANDLE,
        lambda _t, _h, out: _set0(out, mock_root.ptr),
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_GET_FOCUSED_ELEMENT,
        lambda _t, out: _set0(out, active_focused[0].ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )

    sess = _ComSession(uia_ptr=mock_uia.ptr, is_uia2=True, ole32=None, oleaut32=oleaut)
    for sensitive_focused in (focused_pwd, focused_aid_secret, focused_help_secret, focused_combo_secret):
        active_focused[0] = sensitive_focused
        _, sel_blocked = _uia_scan_hwnds_in_worker(sess, [(0x10, False)], frame_w=1280, frame_h=720, display_rect=None)
        assert sel_blocked == ""
    assert text_pat_queries == []  # TextPattern NEVER queried on any sensitive focused element!

    active_focused[0] = focused_doc
    _, sel_doc = _uia_scan_hwnds_in_worker(sess, [(0x10, False)], frame_w=1280, frame_h=720, display_rect=None)
    assert sel_doc == "highlighted text"
    assert text_pat_queries == ["Notes Editor"]
    assert oleaut.bstr_allocs == oleaut.bstr_frees


def test_mock_com_patterns_scroll_invoke_toggle_select_value_and_text_selection():
    oleaut = _MockOleAut32()
    events: list[str] = []

    def _set0(out: Any, val: Any) -> int:
        out[0] = val
        return 0

    # ScrollItemPattern
    scroll_pat = _MockCOMObject(10)
    scroll_pat.set_slot(VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW, lambda _t: events.append("scroll") or 0, ctypes.c_int32)

    # InvokePattern
    inv_pat = _MockCOMObject(10)
    inv_pat.set_slot(VTABLE_INVOKE_INVOKE, lambda _t: events.append("invoke") or 0, ctypes.c_int32)

    # TogglePattern
    tog_pat = _MockCOMObject(10)
    tog_pat.set_slot(VTABLE_TOGGLE_TOGGLE, lambda _t: events.append("toggle") or 0, ctypes.c_int32)
    tog_pat.set_slot(
        VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE,
        lambda _t, out: _set0(out, ToggleState_On),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    )

    # SelectionItemPattern
    sel_pat = _MockCOMObject(10)
    sel_pat.set_slot(VTABLE_SELECTION_ITEM_SELECT, lambda _t: events.append("select") or 0, ctypes.c_int32)

    # ValuePattern
    val_pat = _MockCOMObject(10)
    set_vals: list[str] = []
    val_pat.set_slot(
        VTABLE_VALUE_SET_VALUE,
        lambda _t, bstr: set_vals.append(ctypes.wstring_at(bstr)) or 0,
        ctypes.c_int32,
        ctypes.c_void_p,
    )
    val_pat.set_slot(
        VTABLE_VALUE_GET_CURRENT_VALUE,
        lambda _t, out: _set0(out, oleaut.alloc_bstr("hello world")),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    val_pat.set_slot(
        VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY,
        lambda _t, out: _set0(out, 0),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    )

    # TextPattern -> TextRangeArray -> TextRange
    txt_range = _MockCOMObject(20)
    txt_range.set_slot(
        VTABLE_TEXT_RANGE_GET_TEXT,
        lambda _t, maxlen, out: _set0(out, oleaut.alloc_bstr("selected snippet"[:maxlen])),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    txt_arr = _MockCOMObject(10)
    txt_arr.set_slot(
        VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH,
        lambda _t, out: _set0(out, 1),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    )
    txt_arr.set_slot(
        VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT,
        lambda _t, _i, out: _set0(out, txt_range.ptr),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    txt_pat = _MockCOMObject(10)
    txt_pat.set_slot(
        VTABLE_TEXT_GET_SELECTION,
        lambda _t, out: _set0(out, txt_arr.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )

    pat_map = {
        UIA_ScrollItemPatternId: (IID_IUIAutomationScrollItemPattern.to_bytes(), scroll_pat),
        UIA_InvokePatternId: (IID_IUIAutomationInvokePattern.to_bytes(), inv_pat),
        UIA_TogglePatternId: (IID_IUIAutomationTogglePattern.to_bytes(), tog_pat),
        UIA_SelectionItemPatternId: (IID_IUIAutomationSelectionItemPattern.to_bytes(), sel_pat),
        UIA_ValuePatternId: (IID_IUIAutomationValuePattern.to_bytes(), val_pat),
        UIA_TextPatternId: (IID_IUIAutomationTextPattern.to_bytes(), txt_pat),
    }

    elem = _MockCOMObject(20)

    def _get_pat_as(_t: int, pid: int, priid: Any, ppout: Any) -> int:
        want_iid, obj = pat_map[int(pid)]
        assert priid.contents.to_bytes() == want_iid
        obj.refcount = 1
        ppout[0] = obj.ptr
        return 0

    elem.set_slot(
        VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
        _get_pat_as,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    )

    assert uia_scroll_into_view(elem.ptr) is True
    assert uia_invoke_element(elem.ptr) is True
    assert uia_toggle_element(elem.ptr) == "on"
    assert uia_select_element(elem.ptr) is True
    assert uia_get_value(elem.ptr, oleaut, is_password=False) == "hello world"
    assert uia_get_value(elem.ptr, oleaut, is_password=True) == ""  # Refuses password!
    assert uia_set_value(elem.ptr, "updated", oleaut) is True
    assert set_vals == ["updated"]
    assert uia_get_selected_text(elem.ptr, oleaut, is_password=False) == "selected snippet"
    assert uia_get_selected_text(elem.ptr, oleaut, is_password=True) == ""  # Refuses password!
    assert events == ["scroll", "invoke", "toggle", "select"]

    assert oleaut.bstr_allocs == oleaut.bstr_frees
    for _, obj in pat_map.values():
        assert obj.refcount == 0
    assert txt_arr.refcount == 0
    assert txt_range.refcount == 0


def test_mock_msaa_query_window_masks_state_system_protected_and_cleans_up():
    oleaut = _MockOleAut32()
    acc_value_called_for: list[int] = []
    acc = _MockCOMObject(30)

    nodes = {
        0: ("Main Pane", 0x0A, 0, (0, 0, 1280, 720), ""),
        1: ("Submit", 0x2B, 0, (100, 200, 120, 36), ""),
        2: ("Secret Box", 0x2A, STATE_SYSTEM_PROTECTED, (100, 100, 240, 32), "DO-NOT-READ"),
        3: ("Username", 0x2A, 0, (100, 50, 240, 32), "alice"),
    }

    def _get_cc(_t: int, out: Any) -> int:
        out[0] = 3
        return 0

    acc.set_slot(VTABLE_ACC_GET_CHILD_COUNT, _get_cc, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32))

    def _get_state(_t: int, vc: VARIANT, pv: Any) -> int:
        v = pv.contents
        v.vt = VT_I4
        v.val.lVal = nodes[int(vc.val.lVal)][2]
        return 0

    def _get_role(_t: int, vc: VARIANT, pv: Any) -> int:
        v = pv.contents
        v.vt = VT_I4
        v.val.lVal = nodes[int(vc.val.lVal)][1]
        return 0

    def _get_name(_t: int, vc: VARIANT, pb: Any) -> int:
        pb[0] = oleaut.alloc_bstr(nodes[int(vc.val.lVal)][0])
        return 0

    def _get_help(_t: int, _vc: VARIANT, pb: Any) -> int:
        pb[0] = 0
        return 0

    def _get_val(_t: int, vc: VARIANT, pb: Any) -> int:
        cid = int(vc.val.lVal)
        acc_value_called_for.append(cid)
        pb[0] = oleaut.alloc_bstr(nodes[cid][4])
        return 0

    def _acc_loc(_t: int, px: Any, py: Any, pw: Any, ph: Any, vc: VARIANT) -> int:
        x, y, w, h = nodes[int(vc.val.lVal)][3]
        px[0], py[0], pw[0], ph[0] = x, y, w, h
        return 0

    acc.set_slot(VTABLE_ACC_GET_STATE, _get_state, ctypes.c_int32, VARIANT, ctypes.POINTER(VARIANT))
    acc.set_slot(VTABLE_ACC_GET_ROLE, _get_role, ctypes.c_int32, VARIANT, ctypes.POINTER(VARIANT))
    acc.set_slot(VTABLE_ACC_GET_NAME, _get_name, ctypes.c_int32, VARIANT, ctypes.POINTER(ctypes.c_void_p))
    acc.set_slot(VTABLE_ACC_GET_HELP, _get_help, ctypes.c_int32, VARIANT, ctypes.POINTER(ctypes.c_void_p))
    acc.set_slot(VTABLE_ACC_GET_VALUE, _get_val, ctypes.c_int32, VARIANT, ctypes.POINTER(ctypes.c_void_p))
    acc.set_slot(
        VTABLE_ACC_LOCATION,
        _acc_loc,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        VARIANT,
    )

    class _FakeOleAcc:
        def AccessibleObjectFromWindow(self, _hwnd: int, obj_id: int, piid: Any, ppv: Any) -> int:
            assert obj_id == OBJID_CLIENT
            assert piid._obj.to_bytes() == IID_IAccessible.to_bytes()
            ppv._obj.value = acc.ptr
            return 0

        def AccessibleChildren(self, _pacc: Any, _start: int, count: int, arr: Any, pobtained: Any) -> int:
            for i in range(min(count, 3)):
                arr[i].vt = VT_I4
                arr[i].val.lVal = i + 1
            pobtained._obj.value = min(count, 3)
            return 0

    res = msaa_query_window(0xCAFE, frame_w=1280, frame_h=720, oleacc=_FakeOleAcc(), oleaut32=oleaut)
    by_title = {e["title"]: e for e in res}
    # Child 2 had STATE_SYSTEM_PROTECTED -> get_accValue NEVER called!
    assert 2 not in acc_value_called_for
    assert 3 in acc_value_called_for
    assert by_title["Secret Box"]["is_password"] is True
    assert by_title["Secret Box"]["value"] == ""
    assert by_title["Secret Box"]["masked_value"] == "[PASSWORD]"
    assert by_title["Username"]["value"] == "alice"
    assert by_title["Submit"]["role"] == "button"
    assert acc.refcount == 0
    assert oleaut.bstr_allocs == oleaut.bstr_frees
    assert oleaut.variant_clears >= 3


def test_extract_rect_from_variant_destroys_safearray_without_double_free():
    oleaut = _MockOleAut32()
    v = VARIANT()
    v.vt = VT_ARRAY_R8
    v.val.pVal = oleaut.alloc_safearray_r8((10.0, 20.0, 300.0, 40.0))

    rect = _extract_rect_from_variant(v, oleaut)
    assert rect == (10.0, 20.0, 300.0, 40.0)
    assert v.vt == VT_EMPTY
    assert oleaut.safearray_destroys == 1
    # Calling VariantClear afterward must NOT double-free!
    oleaut.VariantClear(ctypes.byref(v))
    assert oleaut.safearray_destroys == 1


# ===========================================================================
# 3. 4-Layer Hard Password Masking Security Tests
# ===========================================================================


@pytest.mark.parametrize(
    ("kwargs", "expected"),
    [
        # Layer 1: UIA IsPassword
        ({"is_password": True, "role": "edit", "name": "Field"}, True),
        # Layer 2: Win32 ES_PASSWORD & EM_GETPASSWORDCHAR
        ({"win32_style": ES_PASSWORD, "role": "edit", "name": "Input"}, True),
        ({"password_char": ord("*"), "role": "edit", "name": "Input"}, True),
        # Layer 3: MSAA STATE_SYSTEM_PROTECTED
        ({"msaa_state": STATE_SYSTEM_PROTECTED, "role": "edit", "name": "Input"}, True),
        # Layer 4: Edit / Document regex across name, automation_id, help_text
        ({"control_type": UIA_EditControlTypeId, "name": "Password"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "Confirm Password"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "OTP code"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "Card CVV"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "CVC"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "API key"}, True),
        ({"control_type": UIA_EditControlTypeId, "automation_id": "txtApiKey"}, True),
        ({"control_type": UIA_EditControlTypeId, "automation_id": "user_passcode_input"}, True),
        ({"control_type": UIA_EditControlTypeId, "help_text": "Enter your 6-digit PIN"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "Access token"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "Recovery seed phrase"}, True),
        ({"control_type": UIA_DocumentControlTypeId, "name": "Private key passphrase"}, True),
        ({"control_type": UIA_EditControlTypeId, "name": "Client Secret"}, True),
        # Negative controls (must NOT false-positive)
        ({"control_type": UIA_EditControlTypeId, "name": "Search"}, False),
        ({"control_type": UIA_EditControlTypeId, "name": "Username"}, False),
        ({"control_type": UIA_EditControlTypeId, "name": "Opinion"}, False),
        ({"control_type": UIA_EditControlTypeId, "name": "Pinned notes"}, False),
        ({"control_type": UIA_ButtonControlTypeId, "name": "Forgot Password?"}, False),
    ],
)
def test_is_sensitive_element_four_layers(kwargs: dict[str, Any], expected: bool):
    assert is_sensitive_element(**kwargs) is expected


def test_sanitize_uia_element_always_strips_password_value():
    for raw in (
        {"role": "edit", "title": "Password", "value": "s3cr3t!", "x": 10, "y": 20, "w": 200, "h": 30},
        {"role": "edit", "title": "Box", "is_password": True, "value": "s3cr3t!", "x": 10, "y": 20, "w": 200, "h": 30},
        {
            "role": "edit",
            "title": "Box",
            "win32_style": ES_PASSWORD,
            "value": "s3cr3t!",
            "x": 10,
            "y": 20,
            "w": 200,
            "h": 30,
        },
        {
            "role": "edit",
            "title": "Box",
            "msaa_state": STATE_SYSTEM_PROTECTED,
            "value": "s3cr3t!",
            "x": 10,
            "y": 20,
            "w": 200,
            "h": 30,
        },
        {"role": "edit", "title": "OTP code", "value": "123456", "x": 10, "y": 20, "w": 200, "h": 30},
        {"role": "edit", "id": "api_key_field", "value": "sk-test-xyz", "x": 10, "y": 20, "w": 200, "h": 30},
    ):
        clean = sanitize_uia_element(raw)
        assert clean["is_password"] is True
        assert clean["value"] == ""
        assert clean["masked_value"] == "[PASSWORD]"
        proto = to_protocol_element(clean, n=1)
        assert "value" not in proto
        assert "masked_value" not in proto


# ===========================================================================
# 4. Popup/Dialog Ordering, Cloaking, Sandbox, Coords & <= 150 Cap Tests
# ===========================================================================


def test_popup_window_detection_sandbox_and_cloaked_filtering():
    # Owned dialog/popup of fg_hwnd -> True
    assert (
        is_popup_window_info(hwnd=200, fg_hwnd=100, pid=42, fg_pid=42, owner_hwnd=100, class_name="CustomPopup") is True
    )
    # Win32 menu #32768 same process -> True
    assert is_popup_window_info(hwnd=201, fg_hwnd=100, pid=42, fg_pid=42, owner_hwnd=0, class_name="#32768") is True
    # Chrome popup with WS_POPUP -> True
    assert (
        is_popup_window_info(
            hwnd=202, fg_hwnd=100, pid=42, fg_pid=42, owner_hwnd=0, class_name="Chrome_WidgetWin_1", style=WS_POPUP
        )
        is True
    )
    # Windows Sandbox pid==0 allowed!
    assert is_popup_window_info(hwnd=203, fg_hwnd=100, pid=0, fg_pid=42, owner_hwnd=0, class_name="PopupHost") is True
    # Cloaked ghost window on another virtual desktop -> False
    assert (
        is_popup_window_info(
            hwnd=204, fg_hwnd=100, pid=42, fg_pid=42, owner_hwnd=100, class_name="#32770", is_cloaked=True
        )
        is False
    )
    # Other process unowned popup -> False
    assert is_popup_window_info(hwnd=205, fg_hwnd=100, pid=99, fg_pid=42, owner_hwnd=0, class_name="#32768") is False


def test_screen_rect_to_frame_scaling_and_multimonitor():
    # 1920x1080 -> 1280x720 scaling
    assert screen_rect_to_frame(960, 540, 1152, 600, 1280, 720, (0, 0, 1920, 1080)) == (640, 360, 128, 40)
    # Left monitor at negative X origin (-1920, 0)
    assert screen_rect_to_frame(-960, 0, -480, 108, 1280, 720, (-1920, 0, 1920, 1080)) == (640, 0, 320, 72)
    # Offscreen center dropped when drop_outside=True, kept when drop_outside=False
    assert screen_rect_to_frame(2500, 100, 2700, 140, 1280, 720, (0, 0, 1920, 1080), drop_outside=True) is None
    assert screen_rect_to_frame(2500, 100, 2700, 140, 1280, 720, (0, 0, 1920, 1080), drop_outside=False) is not None
    # Non-finite or zero-area rect rejected
    assert screen_rect_to_frame(float("nan"), 0, 100, 100, 1280, 720) is None
    assert screen_rect_to_frame(100, 100, 100, 120, 1280, 720) is None


def test_rank_and_cap_elements_popup_focused_interactive_and_protocol_cap():
    elements = [
        {"role": "text", "title": "Footer note", "x": 10, "y": 680, "w": 200, "h": 20},
        {"role": "button", "title": "Save", "x": 100, "y": 50, "w": 80, "h": 30},
        {"role": "edit", "title": "Search", "focused": True, "x": 200, "y": 50, "w": 200, "h": 30},
        {"role": "button", "title": "Confirm Delete", "in_popup": True, "x": 500, "y": 350, "w": 120, "h": 32},
        {"role": "menuitem", "title": "Copy", "in_popup": True, "x": 500, "y": 310, "w": 120, "h": 24},
    ]
    ranked = rank_and_cap_elements(elements, max_elements=80)
    titles = [e["title"] for e in ranked]
    assert titles[:2] == ["Copy", "Confirm Delete"]  # Popup controls first (reading order)
    assert titles[2] == "Search"  # Focused control next
    assert titles[3] == "Save"  # Interactive control next
    assert titles[4] == "Footer note"  # Non-interactive last

    # Protocol cap <= 150 NEVER exceeded even when max_elements > 150
    many = [
        {"role": "button", "title": f"Btn {i}", "x": (i * 5) % 1200, "y": (i * 7) % 700, "w": 40, "h": 20}
        for i in range(240)
    ]
    capped = rank_and_cap_elements(many, max_elements=500)
    assert len(capped) == MAX_PROTOCOL_ELEMENTS == 150


# ===========================================================================
# 5. UIAWorker Watchdog, Orphan Cap & Circuit-Breaker Tests
# ===========================================================================


def test_uia_worker_watchdog_orphan_cap_circuit_trip_failfast_and_recovery():
    now = [100.0]
    gate = threading.Event()
    calls: list[str] = []

    def fake_backend(op: str) -> str:
        calls.append(op)
        if op == "hang":
            gate.wait(timeout=3.0)
            return "unblocked"
        return f"ok:{op}"

    worker = UIAWorker(
        timeout_s=0.06,
        circuit_threshold=2,
        cooldown_s=8.0,
        max_orphan_threads=MAX_ORPHAN_THREADS,
        clock=lambda: now[0],
        backend_fn=fake_backend,
    )
    try:
        # Healthy call succeeds and stays closed
        assert worker.submit("ping") == "ok:ping"
        assert worker.state == "closed"
        assert worker.failure_streak == 0

        # 1st timeout: retires hung thread (orphan_count == 1), spawns fresh replacement
        with pytest.raises(UIATimeoutError):
            worker.submit("hang")
        assert worker.failure_streak == 1
        assert worker.state == "closed"
        assert worker.orphan_count == 1

        # 2nd consecutive timeout: hits orphan cap (<=2) and trips circuit OPEN!
        with pytest.raises(UIATimeoutError):
            worker.submit("hang")
        assert worker.failure_streak == 2
        assert worker.state == "open"
        assert worker.is_circuit_open is True
        assert worker.orphan_count <= MAX_ORPHAN_THREADS

        # Fail-fast while open: backend MUST NOT be called and returns in < 50ms
        calls_before = len(calls)
        t0 = time.monotonic()
        with pytest.raises(UIACircuitOpenError):
            worker.submit("ping")
        assert (time.monotonic() - t0) < 0.05
        assert len(calls) == calls_before

        # Release hung threads so orphans exit cleanly (never TerminateThread!)
        gate.set()
        deadline = time.monotonic() + 1.0
        while worker.orphan_count > 0 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert worker.orphan_count == 0

        # Advance fake clock past cooldown -> half-open probe succeeds & closes circuit!
        now[0] += 8.5
        assert worker.state == "half_open"
        assert worker.submit("recover") == "ok:recover"
        assert worker.state == "closed"
        assert worker.failure_streak == 0
    finally:
        gate.set()
        worker.close()


def test_uia_worker_enforces_orphan_cap_even_below_circuit_threshold():
    gate = threading.Event()

    def slow_backend(_op: str) -> str:
        gate.wait(timeout=3.0)
        return "done"

    worker = UIAWorker(
        timeout_s=0.05,
        circuit_threshold=5,  # higher than max_orphan_threads=2
        cooldown_s=5.0,
        max_orphan_threads=2,
        backend_fn=slow_backend,
    )
    try:
        with pytest.raises(UIATimeoutError):
            worker.submit("hang1")
        with pytest.raises(UIATimeoutError):
            worker.submit("hang2")
        assert worker.orphan_count == 2
        # 3rd call must refuse to spawn a 3rd orphan thread!
        with pytest.raises(UIACircuitOpenError):
            worker.submit("hang3")
        assert worker.orphan_count <= 2
    finally:
        gate.set()
        worker.close()


def test_uia_worker_failed_half_open_probe_reopens_circuit():
    now = [10.0]
    mode = ["hang"]
    gate = threading.Event()

    def backend(_op: str) -> str:
        if mode[0] == "hang":
            gate.wait(timeout=2.0)
            return "late"
        if mode[0] == "error":
            raise RuntimeError("transient COM failure")
        return "ok"

    worker = UIAWorker(
        timeout_s=0.04,
        circuit_threshold=1,
        cooldown_s=5.0,
        max_orphan_threads=2,
        clock=lambda: now[0],
        backend_fn=backend,
    )
    try:
        with pytest.raises(UIATimeoutError):
            worker.submit("step1")
        assert worker.state == "open"
        gate.set()
        deadline = time.monotonic() + 1.0
        while worker.orphan_count > 0 and time.monotonic() < deadline:
            time.sleep(0.01)

        # Cooldown expires -> half-open probe raises error -> circuit re-opens!
        now[0] += 6.0
        mode[0] = "error"
        with pytest.raises(RuntimeError, match="transient COM failure"):
            worker.submit("probe1")
        assert worker.state == "open"
        assert worker.stats()["circuit_open_remaining_s"] > 0.0

        # Next cooldown -> probe succeeds -> circuit closes!
        now[0] += 6.0
        mode[0] = "ok"
        assert worker.submit("probe2") == "ok"
        assert worker.state == "closed"
        assert worker.failure_streak == 0
    finally:
        gate.set()
        worker.close()


# ===========================================================================
# 6. Full-Window `find_elements` with `ScrollIntoView` Tests
# ===========================================================================


def test_find_elements_offscreen_chrome_deprioritization_collapsed_and_password_safety():
    scrolled_items: list[dict[str, Any]] = []
    elements = [
        # Browser chrome tab & address bar matching "billing"
        {"role": "tabitem", "title": "Billing Settings - Chrome", "x": 40, "y": 10, "w": 180, "h": 28},
        {
            "role": "edit",
            "title": "Address and search bar",
            "value": "https://app.example.com/billing",
            "x": 120,
            "y": 48,
            "w": 600,
            "h": 28,
        },
        # Page content offscreen match (should outrank browser chrome AND trigger ScrollIntoView!)
        {
            "role": "button",
            "title": "Billing Settings",
            "id": "btnBillingSettings",
            "x": 300,
            "y": 1450,
            "w": 160,
            "h": 36,
            "is_offscreen": True,
        },
        # Collapsed section & expand hint
        {
            "role": "treeitem",
            "title": "Advanced Invoices",
            "x": 50,
            "y": 400,
            "w": 200,
            "h": 24,
            "expand_collapse_state": ExpandCollapseState_Collapsed,
        },
        {"role": "button", "title": "Show more", "x": 300, "y": 650, "w": 100, "h": 30},
        # Password field whose secret value MUST NEVER be matched or returned
        {
            "role": "edit",
            "title": "Password",
            "value": "hunter2-xyz987-secret",
            "x": 300,
            "y": 240,
            "w": 200,
            "h": 30,
        },
    ]

    res = find_elements(
        0x100,
        "Billing Settings",
        scroll_into_view=True,
        elements_override=elements,
        scroll_fn=lambda item: scrolled_items.append(item) or True,
    )
    assert res["matches"][0]["title"] == "Billing Settings"
    assert res["matches"][0]["role"] == "button"
    assert res["offscreen_matches"] >= 1
    assert res["scrolled"] is True
    assert len(scrolled_items) == 1 and scrolled_items[0]["title"] == "Billing Settings"
    assert len(res["collapsed_sections"]) == 1
    assert res["collapsed_sections"][0]["title"] == "Advanced Invoices"
    assert len(res["expand_hints"]) == 1
    assert res["expand_hints"][0]["title"] == "Show more"

    # Security: searching for the secret password value MUST yield 0 matches!
    secret_res = find_elements(0x100, "hunter2-xyz987-secret", scroll_into_view=False, elements_override=elements)
    assert secret_res["matches"] == []

    # Searching by label "Password" returns element with hard-masked value
    pwd_res = find_elements(0x100, "Password", scroll_into_view=False, elements_override=elements)
    assert len(pwd_res["matches"]) == 1
    assert pwd_res["matches"][0]["value"] == ""
    assert pwd_res["matches"][0]["masked_value"] == "[PASSWORD]"


# ===========================================================================
# 7. Window Context Extraction & <= 380-Token Summary Formatter Tests
# ===========================================================================


def test_extract_window_context_browser_url_explorer_path_and_selected_text():
    # Browser URL extraction (skips password fields and non-URL text)
    browser_els = [
        {
            "role": "edit",
            "title": "Address and search bar",
            "value": "https://docs.example.com/guide",
            "x": 120,
            "y": 50,
            "w": 700,
            "h": 28,
        },
        {"role": "edit", "title": "Password", "value": "should-never-appear", "x": 300, "y": 200, "w": 200, "h": 30},
        {"role": "button", "title": "OK", "in_popup": True, "x": 500, "y": 300, "w": 80, "h": 30},
    ]
    ctx = extract_window_context(
        0x111,
        browser_els,
        app_name="chrome",
        title="Guide - Google Chrome",
        selected_text="A" * 350,
    )
    assert ctx["url"] == "https://docs.example.com/guide"
    assert len(ctx["selected_text"]) == 200  # Capped at 200 chars
    assert ctx["popup_count"] == 1
    assert ctx["element_count"] == 3

    # Non-URL search text in address bar must NOT be reported as url
    ctx_search = extract_window_context(
        0x112,
        [
            {
                "role": "edit",
                "title": "Address and search bar",
                "value": "best coffee near me",
                "x": 120,
                "y": 50,
                "w": 700,
                "h": 28,
            }
        ],
        app_name="chrome",
        title="New Tab",
    )
    assert ctx_search["url"] == ""

    # Focused password field suppresses selected_text
    ctx_pwd = extract_window_context(
        0x113,
        [{"role": "edit", "title": "Password", "focused": True, "value": "abc", "x": 100, "y": 100, "w": 200, "h": 30}],
        app_name="chrome",
        title="Sign In",
        selected_text="leaked-password-selection",
    )
    assert ctx_pwd["selected_text"] == ""

    # File Explorer CabinetWClass directory extraction
    exp_els = [
        {"role": "toolbar", "title": "Address: C:\\Projects\\Simmy\\src", "x": 150, "y": 48, "w": 500, "h": 28},
        {"role": "listitem", "title": "win_uia.py", "x": 200, "y": 150, "w": 240, "h": 24},
    ]
    ctx_exp = extract_window_context(
        0x114,
        exp_els,
        app_name="explorer",
        title="src",
        window_class="CabinetWClass",
    )
    assert ctx_exp["explorer_dir"] == "C:\\Projects\\Simmy\\src"


def test_format_uia_summary_popup_first_norm1000_masked_and_token_budget():
    ctx = {
        "app": "chrome",
        "title": "Checkout - Example Store",
        "url": "https://shop.example.com/checkout",
        "explorer_dir": "",
        "selected_text": "Express shipping",
    }
    elements = [
        {"role": "button", "title": "Allow Notifications", "in_popup": True, "x": 640, "y": 180, "w": 128, "h": 36},
        {"role": "edit", "title": "Search", "focused": True, "x": 576, "y": 42, "w": 152, "h": 36},
        {"role": "edit", "title": "Password", "value": "my-secret", "x": 100, "y": 200, "w": 200, "h": 30},
        {"role": "checkbox", "title": "Remember me", "toggle_state": "on", "x": 100, "y": 260, "w": 140, "h": 24},
    ]
    summary = format_uia_summary(ctx, elements, frame_w=1280, frame_h=720)
    lines = summary.splitlines()
    assert lines[0].startswith("Window: chrome — Checkout - Example Store")
    assert "URL: https://shop.example.com/checkout" in lines[0]
    assert 'Sel: "Express shipping"' in lines[0]
    assert lines[1] == "[POPUP]"
    assert '#1 button "Allow Notifications"' in lines[2]
    assert '#2* edit "Search"' in summary
    assert "@509,83" in summary or "@509,84" in summary  # norm1000 center of (576+76=652 -> 509, 42+18=60 -> 83)
    assert "[PASSWORD]" in summary
    assert "my-secret" not in summary
    assert "[on]" in summary

    # Budget test: 120 verbose elements must stay <= MAX_SUMMARY_CHARS (~375 tokens <= 380 tokens)
    flood = [
        {
            "role": "button",
            "title": f"Interactive Action Control Number {i} With Long Descriptive Text",
            "x": (i * 10) % 1200,
            "y": (i * 6) % 700,
            "w": 80,
            "h": 24,
            "in_popup": i < 20,
        }
        for i in range(120)
    ]
    big_summary = format_uia_summary(ctx, flood, frame_w=1280, frame_h=720, max_items=45)
    assert len(big_summary) <= MAX_SUMMARY_CHARS <= 1520
    # At most 15 popup items before main elements
    popup_lines = [ln for ln in big_summary.splitlines() if ln.startswith("#")]
    assert len(popup_lines) <= 45


# ===========================================================================
# 8. End-to-End `query_foreground_ax` / `query_foreground_ax_rich` & CI Guard Tests
# ===========================================================================


def test_query_foreground_ax_non_windows_safe_default(monkeypatch):
    monkeypatch.setattr(win_uia, "IS_WIN", False)
    label, els = query_foreground_ax()
    assert label is None and els == []
    snap = query_foreground_ax_rich()
    assert isinstance(snap, UIASnapshot)
    assert snap.source == "title_only" and snap.elements == []


def test_query_foreground_ax_rich_fallback_uia_msaa_circuit_open(monkeypatch):
    monkeypatch.setattr(win_uia, "IS_WIN", True)
    monkeypatch.setattr(
        win_uia, "_resolve_foreground_window", lambda exclude_pids=None: (0x555, 42, "notepad", "Notes", "Notepad")
    )
    monkeypatch.setattr(win_uia, "_find_owned_popups", lambda fg, pid: [])

    # 1) UIA succeeds -> source == "uia"
    w_ok = UIAWorker(
        backend_fn=lambda _fn, *_a, **_kw: (
            [{"role": "edit", "title": "Editor", "x": 10, "y": 40, "w": 600, "h": 400}],
            "hello",
        )
    )
    try:
        snap = query_foreground_ax_rich(worker=w_ok)
        assert snap.source == "uia"
        assert snap.label == "notepad — Notes"
        assert snap.context["selected_text"] == "hello"
        assert len(snap.elements) == 1
    finally:
        w_ok.close()

    # 2) UIA returns empty -> automatic MSAA fallback -> source == "msaa"
    w_empty = UIAWorker(backend_fn=lambda _fn, *_a, **_kw: ([], ""))
    monkeypatch.setattr(
        win_uia,
        "msaa_query_window",
        lambda hwnd, **_kw: [{"role": "button", "title": "Save", "x": 20, "y": 20, "w": 60, "h": 24}],
    )
    try:
        snap_msaa = query_foreground_ax_rich(worker=w_empty)
        assert snap_msaa.source == "msaa"
        assert snap_msaa.elements[0]["title"] == "Save"
    finally:
        w_empty.close()

    # 3) Circuit open + MSAA empty -> source == "circuit_open"
    gate = threading.Event()
    w_open = UIAWorker(
        timeout_s=0.04,
        circuit_threshold=1,
        cooldown_s=30.0,
        backend_fn=lambda *_a, **_kw: gate.wait(timeout=2.0),
    )
    monkeypatch.setattr(win_uia, "msaa_query_window", lambda hwnd, **_kw: [])
    try:
        snap_open = query_foreground_ax_rich(worker=w_open)
        assert snap_open.source == "circuit_open"
        assert snap_open.label == "notepad — Notes"
        assert snap_open.elements == []
    finally:
        gate.set()
        w_open.close()


def test_ci_guard_no_emit_or_request_attribute_calls_in_win_uia():
    src_path = Path(win_uia.__file__).resolve()
    tree = ast.parse(src_path.read_text(encoding="utf-8"))
    forbidden = [
        (node.lineno, node.func.attr)
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in ("emit", "request")
    ]
    assert forbidden == [], f"Forbidden .emit/.request calls found in win_uia.py: {forbidden}"


# ===========================================================================
# 9. Wave 1 Adversarial Critic Regression Tests (P0-3, P0-4, P1-2, P2-3)
# ===========================================================================


def test_p0_3_combobox_label_placeholder_and_compound_lowercase_secret_masking():
    # 1. Editable ComboBox labeled API Key / Password is hard-masked & unsearchable by value
    assert is_sensitive_element(control_type=UIA_ComboBoxControlTypeId, name="API Key") is True
    assert is_sensitive_element(control_type=UIA_ComboBoxControlTypeId, name="Password") is True
    assert is_sensitive_element(role="combobox", name="Client Secret") is True
    assert is_sensitive_element(control_type=UIA_ComboBoxControlTypeId, name="Country") is False

    combo_clean = sanitize_uia_element(
        {"role": "combobox", "title": "API Key", "value": "sk-live-secret-999", "x": 10, "y": 20, "w": 200, "h": 30}
    )
    assert combo_clean["is_password"] is True
    assert combo_clean["value"] == ""
    assert combo_clean["masked_value"] == "[PASSWORD]"
    combo_search = find_elements(
        0x100,
        "sk-live-secret-999",
        scroll_into_view=False,
        elements_override=[
            {"role": "combobox", "title": "API Key", "value": "sk-live-secret-999", "x": 10, "y": 20, "w": 200, "h": 30}
        ],
    )
    assert combo_search["matches"] == []

    # 2. title="Field 1" must NEVER hide label="Password" or placeholder="Enter API key"
    hidden_label = sanitize_uia_element(
        {
            "role": "edit",
            "title": "Field 1",
            "label": "Password",
            "value": "my-hidden-pw",
            "x": 10,
            "y": 20,
            "w": 200,
            "h": 30,
        }
    )
    assert hidden_label["is_password"] is True
    assert hidden_label["value"] == ""
    assert hidden_label["masked_value"] == "[PASSWORD]"

    hidden_placeholder = sanitize_uia_element(
        {
            "role": "edit",
            "title": "Input 2",
            "placeholder": "Enter your API key",
            "value": "sk-placeholder-leak",
            "x": 10,
            "y": 20,
            "w": 200,
            "h": 30,
        }
    )
    assert hidden_placeholder["is_password"] is True
    assert hidden_placeholder["value"] == ""

    # 3. Lowercase concatenated compound AutomationIds & acronyms
    for secret_id in (
        "userpwd",
        "cardcvv",
        "otpcode",
        "clientsecret",
        "authtoken",
        "apikey",
        "passwd",
        "passcode",
        "totp",
        "2fa",
        "seedphrase",
        "APIKeyInput",
        "CardPIN",
        "cardpin",
        "pincode",
        "accesstoken",
        "privatekey",
        "mfacode",
    ):
        assert is_sensitive_element(control_type=UIA_EditControlTypeId, automation_id=secret_id) is True, secret_id
        clean = sanitize_uia_element(
            {"role": "edit", "title": "Box", "id": secret_id, "value": "top-secret", "x": 0, "y": 0, "w": 50, "h": 20}
        )
        assert clean["is_password"] is True and clean["value"] == "", secret_id

    # Negative controls: must NOT false-positive on benign English words
    for benign in ("Opinion", "Pinned notes", "Spinner", "Footpath", "Secretary", "Shipping", "Username", "Search"):
        assert is_sensitive_element(control_type=UIA_EditControlTypeId, name=benign) is False, benign


def test_p2_3_find_and_scroll_caps_value_reads_and_uses_tree_scope_element():
    oleaut = _MockOleAut32()
    tree_scopes: list[int] = []
    value_reads: list[int] = []

    def _set0(out: Any, val: Any) -> int:
        out[0] = val
        return 0

    def _make_edit(idx: int) -> _MockCOMObject:
        el = _MockCOMObject(86)
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_CONTROL_TYPE,
            lambda _t, out: _set0(out, UIA_EditControlTypeId),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN,
            lambda _t, out: _set0(out, 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_IS_PASSWORD,
            lambda _t, out: _set0(out, 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_IS_ENABLED,
            lambda _t, out: _set0(out, 1),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS,
            lambda _t, out: _set0(out, 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_int32),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_NATIVE_WINDOW_HANDLE,
            lambda _t, out: _set0(out, 0),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_NAME,
            lambda _t, out, i=idx: _set0(out, oleaut.alloc_bstr(f"Field {i}")),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_AUTOMATION_ID,
            lambda _t, out, i=idx: _set0(out, oleaut.alloc_bstr(f"fld_{i}")),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_CLASS_NAME,
            lambda _t, out: _set0(out, oleaut.alloc_bstr("Edit")),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        el.set_slot(
            VTABLE_ELEM_GET_CACHED_HELP_TEXT,
            lambda _t, out: _set0(out, oleaut.alloc_bstr("")),
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )

        def _get_rc(_t: int, prc: Any, i: int = idx) -> int:
            rc = prc.contents
            rc.left, rc.top, rc.right, rc.bottom = 10, i * 10, 110, i * 10 + 8
            return 0

        el.set_slot(VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE, _get_rc, ctypes.c_int32, ctypes.POINTER(RECT))

        def _get_cached_prop(_t: int, _pid: int, pvar: Any) -> int:
            pvar.contents.vt = VT_EMPTY
            return 0

        el.set_slot(
            VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE,
            _get_cached_prop,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(VARIANT),
        )

        def _get_current_prop(_t: int, pid: int, pvar: Any, i: int = idx) -> int:
            if pid == UIA_ValueValuePropertyId:
                value_reads.append(i)
                pvar.contents.vt = VT_BSTR
                pvar.contents.val.pVal = oleaut.alloc_bstr(f"val-{i}")
                return 0
            return -2147467259

        el.set_slot(
            VTABLE_ELEM_GET_CURRENT_PROPERTY_VALUE,
            _get_current_prop,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(VARIANT),
        )
        return el

    elems = [_make_edit(i) for i in range(90)]
    mock_arr = _MockCOMObject(10)
    mock_arr.set_slot(
        VTABLE_ELEM_ARRAY_GET_LENGTH,
        lambda _t, out: _set0(out, len(elems)),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
    )
    mock_arr.set_slot(
        VTABLE_ELEM_ARRAY_GET_ELEMENT,
        lambda _t, i, out: _set0(out, elems[i].ptr),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_root = _MockCOMObject(20)
    mock_root.set_slot(
        VTABLE_ELEM_FIND_ALL_BUILD_CACHE,
        lambda _t, _sc, _c, _cr, out: _set0(out, mock_arr.ptr),
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_cr = _MockCOMObject(15)
    mock_cr.set_slot(VTABLE_CACHE_ADD_PROPERTY, lambda _t, _pid: 0, ctypes.c_int32, ctypes.c_int32)
    mock_cr.set_slot(
        VTABLE_CACHE_PUT_TREE_SCOPE, lambda _t, sc: tree_scopes.append(int(sc)) or 0, ctypes.c_int32, ctypes.c_int32
    )
    mock_cond = _MockCOMObject(10)
    mock_uia = _MockCOMObject(70)
    mock_uia.set_slot(
        VTABLE_UIA_CREATE_CACHE_REQUEST,
        lambda _t, out: _set0(out, mock_cr.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_CREATE_TRUE_CONDITION,
        lambda _t, out: _set0(out, mock_cond.ptr),
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_void_p),
    )
    mock_uia.set_slot(
        VTABLE_UIA_ELEMENT_FROM_HANDLE,
        lambda _t, _h, out: _set0(out, mock_root.ptr),
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )

    sess = _ComSession(uia_ptr=mock_uia.ptr, is_uia2=True, ole32=None, oleaut32=oleaut)
    items, scrolled, _target = _find_and_scroll_in_worker(
        sess,
        0x1234,
        "field 80",
        ["field", "80"],
        scroll_into_view=False,
        frame_w=1280,
        frame_h=720,
        display_rect=None,
    )
    assert len(items) == 90
    assert scrolled is False
    assert tree_scopes == [TreeScope_Element]
    assert len(value_reads) == MAX_FIND_VALUE_READS == 64
    assert oleaut.bstr_allocs == oleaut.bstr_frees
    assert all(e.refcount == 0 for e in elems)


def test_resolve_foreground_hwnd_helper(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(win_uia, "IS_WIN", False)
    assert resolve_foreground_hwnd() == 0

    monkeypatch.setattr(win_uia, "IS_WIN", True)
    monkeypatch.setattr(
        win_uia, "_resolve_foreground_window", lambda exclude_pids=None: (0xCAFE, 99, "chrome", "Tab", "Chrome")
    )
    assert resolve_foreground_hwnd(exclude_pids={123}) == 0xCAFE


def test_p0_4_msaa_query_guarded_sta_com_init_and_watchdog_timeout():
    class _FakeOle32:
        def __init__(self, init_hr: int = 0) -> None:
            self.init_hr = init_hr
            self.init_calls: list[tuple[Any, int, int]] = []
            self.uninit_calls: list[int] = []

        def CoInitializeEx(self, reserved: Any, coinit: int) -> int:
            self.init_calls.append((reserved, int(coinit), threading.get_ident()))
            return self.init_hr

        def CoUninitialize(self) -> None:
            self.uninit_calls.append(threading.get_ident())

    # 1. Normal execution initializes STA (COINIT_APARTMENTTHREADED=2) on a dedicated worker thread & uninits in finally
    caller_tid = threading.get_ident()
    ole_ok = _FakeOle32(init_hr=0)
    worker_tids: list[int] = []

    def _ok_query(hwnd: int, **_kw: Any) -> list[dict[str, Any]]:
        worker_tids.append(threading.get_ident())
        return [{"role": "button", "title": f"OK-{hwnd}", "x": 10, "y": 10, "w": 50, "h": 20}]

    res = _msaa_query_guarded(0x111, timeout_s=1.0, ole32=ole_ok, query_fn=_ok_query)
    assert len(res) == 1 and res[0]["title"] == "OK-273"
    assert len(ole_ok.init_calls) == 1
    assert ole_ok.init_calls[0][0] is None
    assert ole_ok.init_calls[0][1] == COINIT_APARTMENTTHREADED == 2
    assert ole_ok.init_calls[0][2] == worker_tids[0] != caller_tid
    assert ole_ok.uninit_calls == [worker_tids[0]]

    # 2. S_FALSE (1) still calls CoUninitialize; RPC_E_CHANGED_MODE does NOT call CoUninitialize
    ole_sfalse = _FakeOle32(init_hr=1)
    assert _msaa_query_guarded(0x112, timeout_s=1.0, ole32=ole_sfalse, query_fn=_ok_query)
    assert len(ole_sfalse.uninit_calls) == 1

    ole_changed = _FakeOle32(init_hr=-2147417850)  # RPC_E_CHANGED_MODE
    assert _msaa_query_guarded(0x113, timeout_s=1.0, ole32=ole_changed, query_fn=_ok_query)
    assert ole_changed.uninit_calls == []

    # 3. Watchdog timeout returns [] cleanly without hanging caller thread
    hang_gate = threading.Event()
    ole_hang = _FakeOle32(init_hr=0)

    def _hung_query(_hwnd: int, **_kw: Any) -> list[dict[str, Any]]:
        hang_gate.wait(timeout=3.0)
        return [{"role": "button", "title": "TooLate", "x": 0, "y": 0, "w": 10, "h": 10}]

    t0 = time.monotonic()
    try:
        timed_out = _msaa_query_guarded(0x114, timeout_s=0.06, ole32=ole_hang, query_fn=_hung_query)
        elapsed = time.monotonic() - t0
        assert timed_out == []
        assert elapsed < 0.5
    finally:
        hang_gate.set()
        deadline = time.monotonic() + 1.0
        while not ole_hang.uninit_calls and time.monotonic() < deadline:
            time.sleep(0.01)
    assert len(ole_hang.uninit_calls) == 1


def test_p1_2_uia_worker_late_orphan_completion_does_not_close_newly_tripped_circuit():
    now = [100.0]
    gate_a = threading.Event()
    started_a = threading.Event()
    b_result: list[str] = []
    b_errors: list[BaseException] = []

    def backend(op: str) -> str:
        if op == "slow_a":
            started_a.set()
            gate_a.wait(timeout=3.0)
            return "done_a"
        return f"done:{op}"

    worker = UIAWorker(
        timeout_s=0.06,
        circuit_threshold=1,
        cooldown_s=10.0,
        max_orphan_threads=2,
        clock=lambda: now[0],
        backend_fn=backend,
    )
    try:
        # Warm up initial worker thread (generation 0)
        assert worker.submit("warmup") == "done:warmup"
        gen0 = worker.stats()["generation"]

        # Start Caller A (blocks T1) and Caller B (queued behind A on T1 with same generation 0 and longer timeout)
        a_exc: list[BaseException] = []

        def run_a() -> None:
            try:
                worker.submit("slow_a", timeout_s=0.06)
            except BaseException as exc:
                a_exc.append(exc)

        def run_b() -> None:
            try:
                b_result.append(worker.submit("queued_b", timeout_s=1.5))
            except BaseException as exc:
                b_errors.append(exc)

        ta = threading.Thread(target=run_a)
        tb = threading.Thread(target=run_b)
        ta.start()
        assert started_a.wait(timeout=1.0)
        tb.start()
        time.sleep(0.01)  # Ensure B is queued onto T1 behind A before A times out

        # Wait for Caller A to time out -> retires T1, trips circuit OPEN, bumps generation!
        ta.join(timeout=1.0)
        assert len(a_exc) == 1 and isinstance(a_exc[0], UIATimeoutError)
        assert worker.state == "open"
        assert worker.failure_streak == 1
        assert worker.stats()["generation"] > gen0

        # Now unblock retired orphan T1 so Caller B finishes late on T1!
        gate_a.set()
        tb.join(timeout=1.5)
        assert b_errors == []
        assert b_result == ["done:queued_b"]

        # CRITICAL INVARIANT: late completion from retired orphan T1 MUST NOT close the newly opened circuit!
        assert worker.state == "open"
        assert worker.is_circuit_open is True
        assert worker.failure_streak == 1
        with pytest.raises(UIACircuitOpenError):
            worker.submit("should_fail_fast")
    finally:
        gate_a.set()
        worker.close()


def test_p1_2_non_probe_timeout_does_not_clear_half_open_in_flight():
    now = [200.0]
    gate_orphan = threading.Event()
    started_orphan = threading.Event()
    gate_probe = threading.Event()
    started_probe = threading.Event()

    def backend(op: str) -> str:
        if op == "orphan_a":
            started_orphan.set()
            gate_orphan.wait(timeout=3.0)
            return "a"
        if op == "probe":
            started_probe.set()
            gate_probe.wait(timeout=3.0)
            return "probe_ok"
        return op

    worker = UIAWorker(
        timeout_s=0.06,
        circuit_threshold=1,
        cooldown_s=5.0,
        max_orphan_threads=3,
        clock=lambda: now[0],
        backend_fn=backend,
    )
    try:
        assert worker.submit("init") == "init"
        exc_a: list[BaseException] = []
        exc_b: list[BaseException] = []
        probe_out: list[str] = []

        ta = threading.Thread(target=lambda: _capture_exc(exc_a, lambda: worker.submit("orphan_a", timeout_s=0.05)))
        tb = threading.Thread(target=lambda: _capture_exc(exc_b, lambda: worker.submit("orphan_b", timeout_s=0.22)))
        ta.start()
        assert started_orphan.wait(timeout=1.0)
        tb.start()
        time.sleep(0.01)

        # Caller A times out -> circuit opens (cooldown=5s), T1 orphaned, B still waiting on T1
        ta.join(timeout=1.0)
        assert len(exc_a) == 1 and isinstance(exc_a[0], UIATimeoutError)
        assert worker.state == "open"

        # Advance clock past cooldown and start half-open probe on a fresh worker thread
        now[0] += 6.0
        tp = threading.Thread(target=lambda: probe_out.append(worker.submit("probe", timeout_s=1.5)))
        tp.start()
        assert started_probe.wait(timeout=1.0)

        # Now let stale non-probe Caller B time out while the half-open probe is still in flight!
        tb.join(timeout=1.0)
        assert len(exc_b) == 1 and isinstance(exc_b[0], UIATimeoutError)

        # CRITICAL: stale non-probe timeout MUST NOT clear _half_open_in_flight!
        with pytest.raises(UIACircuitOpenError, match="half-open probe already in flight"):
            worker.submit("concurrent_intruder")

        # Finish the probe -> circuit closes cleanly
        gate_probe.set()
        tp.join(timeout=1.0)
        assert probe_out == ["probe_ok"]
        assert worker.state == "closed"
    finally:
        gate_orphan.set()
        gate_probe.set()
        worker.close()


def _capture_exc(bucket: list[BaseException], fn: Any) -> None:
    try:
        fn()
    except BaseException as exc:
        bucket.append(exc)
