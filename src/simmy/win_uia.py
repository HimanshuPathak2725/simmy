"""Pure-ctypes Windows UI Automation (UIAutomationCore) + MSAA (`oleacc.dll`) module.

Zero third-party dependencies (zero `comtypes`, zero unsigned native binaries —
100% Windows 11 Smart App Control Enforce-mode compatible).

Imports cleanly on Linux/macOS so all COM ABI layout, mock-COM vtable dispatch,
password hard-masking, watchdog/circuit-breaker, full-window search, context
extraction, and summary formatting tests run offline with 0 skips.

Architecture:
1. Verified WinSDK `UIAutomationClient.idl` & `oleacc.h` COM GUIDs, structs
   (`GUID`, `VARIANT`, `RECT`, `POINT`), and 0-based vtable slot indices.
2. Strict COM resource hygiene (`Release`, `SysFreeString`, `VariantClear`,
   `SafeArrayDestroy`, by-value `VARIANT` marshaling).
3. Dedicated MTA worker thread (`UIAWorker`) with 1.5 s watchdog, zero
   `TerminateThread`, bounded orphan-thread cap, and stateless circuit breaker.
4. Defense-in-depth 4-layer password hard-masking (`is_sensitive_element` /
   `sanitize_uia_element`) applied before any element leaves this module;
   `Value` and `TextPattern` are NEVER read from sensitive controls.
5. Popup/dialog-first batched `FindAllBuildCache` snapshots with `DWMWA_CLOAKED`
   ghost filtering and Windows Sandbox (`ProcessId == 0`) compatibility.
6. Automatic MSAA (`oleacc.dll`) fallback when UIA returns empty or circuit opens.
7. Full-window `find_elements` (including offscreen elements) with browser-chrome
   deprioritization, collapsed-section reporting, and `ScrollIntoView`.
8. Window context extraction (`url`, `explorer_dir`, `selected_text`) and compact
   <= 380-token prompt summary formatter (`format_uia_summary`).
"""

from __future__ import annotations

import concurrent.futures
import ctypes
import math
import os
import queue
import re
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

from .win_wic import (
    CLSCTX_INPROC_SERVER,
    COINIT_MULTITHREADED,
    GUID,
    RPC_E_CHANGED_MODE,
    S_FALSE,
    S_OK,
    VARIANT,
)

IS_WIN = sys.platform == "win32"

if IS_WIN:
    from ctypes import wintypes

# ===========================================================================
# 1. Verified WinSDK UIAutomationClient.idl & oleacc.h COM ABI Definitions
# ===========================================================================

# Protocol & reliability defaults
MAX_PROTOCOL_ELEMENTS = 150
DEFAULT_MAX_ELEMENTS = 80
DEFAULT_TIMEOUT_S = 1.5
MSAA_TIMEOUT_S = 1.0
DEFAULT_CIRCUIT_THRESHOLD = 2
DEFAULT_COOLDOWN_S = 8.0
MAX_ORPHAN_THREADS = 2
MAX_FIND_VALUE_READS = 64
UIA_CONNECTION_TIMEOUT_MS = 1500
UIA_TRANSACTION_TIMEOUT_MS = 1500
MAX_SELECTED_TEXT_CHARS = 200
MAX_SUMMARY_CHARS = 1500  # <= 380 tokens (~4 chars/token)
COINIT_APARTMENTTHREADED = 0x2

# COM VARIANT type tags
VT_EMPTY = 0
VT_NULL = 1
VT_I2 = 2
VT_I4 = 3
VT_R4 = 4
VT_R8 = 5
VT_BSTR = 8
VT_DISPATCH = 9
VT_BOOL = 11
VT_VARIANT = 12
VT_UNKNOWN = 13
VT_ARRAY = 0x2000
VT_ARRAY_R8 = VT_ARRAY | VT_R8
VARIANT_TRUE = -1
VARIANT_FALSE = 0

# UIA error codes
UIA_E_TIMEOUT = -2146233083  # 0x80131505

# Win32 window & password-edit constants
GW_OWNER = 4
GWL_STYLE = -16
GWL_EXSTYLE = -20
WS_POPUP = 0x80000000
ES_PASSWORD = 0x0020
EM_GETPASSWORDCHAR = 0x00D2
SMTO_ABORTIFHUNG = 0x0002
DWMWA_CLOAKED = 14
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000

# MSAA (oleacc.dll) constants
OBJID_CLIENT = 0xFFFFFFFC  # (DWORD)(-4)
CHILDID_SELF = 0
STATE_SYSTEM_UNAVAILABLE = 0x00000001
STATE_SYSTEM_SELECTED = 0x00000002
STATE_SYSTEM_FOCUSED = 0x00000004
STATE_SYSTEM_CHECKED = 0x00000010
STATE_SYSTEM_MIXED = 0x00000020
STATE_SYSTEM_INVISIBLE = 0x00008000
STATE_SYSTEM_OFFSCREEN = 0x00010000
STATE_SYSTEM_PROTECTED = 0x20000000


class RECT(ctypes.Structure):
    """16-byte Win32 RECT structure (four 32-bit signed integers on all platforms)."""

    _fields_ = [
        ("left", ctypes.c_int32),
        ("top", ctypes.c_int32),
        ("right", ctypes.c_int32),
        ("bottom", ctypes.c_int32),
    ]


class POINT(ctypes.Structure):
    """8-byte Win32 POINT structure (two 32-bit signed integers on all platforms)."""

    _fields_ = [
        ("x", ctypes.c_int32),
        ("y", ctypes.c_int32),
    ]


# Official Windows SDK UIAutomationClient.idl & oleacc.h GUIDs
CLSID_CUIAutomation8 = GUID.from_string("{e22ad333-b25f-460c-83d0-0581107395c9}")
CLSID_CUIAutomation = GUID.from_string("{ff48dba4-60ef-4201-aa87-54103eef594e}")
IID_IUIAutomation = GUID.from_string("{30cbe57d-d9d0-452a-ab13-7ac5ac4825ee}")
IID_IUIAutomation2 = GUID.from_string("{34723aff-0c9d-49d0-9896-7ab52df8cd8a}")
IID_IUIAutomationElement = GUID.from_string("{d22108aa-8ac5-49a5-837b-37bbb3d7591e}")
IID_IUIAutomationCacheRequest = GUID.from_string("{b32a92b5-bc25-4078-9c08-d7ee95c48e03}")
IID_IUIAutomationCondition = GUID.from_string("{352ffba8-0973-437c-a61f-f64cafd81df9}")
IID_IUIAutomationElementArray = GUID.from_string("{14314595-b4bc-4055-95f2-58f2e42c9855}")
IID_IUIAutomationScrollItemPattern = GUID.from_string("{b488300f-d015-4f19-9c29-bb595e3645ef}")
IID_IUIAutomationInvokePattern = GUID.from_string("{fb377fbe-8ea6-46d5-9c73-6499642d3059}")
IID_IUIAutomationValuePattern = GUID.from_string("{a94cd8b1-0844-4cd6-9d2d-640537ab39e9}")
IID_IUIAutomationTogglePattern = GUID.from_string("{94cf8058-9b8d-4ab9-8bfd-4cd0a33c8c70}")
IID_IUIAutomationSelectionItemPattern = GUID.from_string("{a8efa66a-0fda-421a-9194-38021f3578ea}")
IID_IUIAutomationTextPattern = GUID.from_string("{32eba289-3583-42c9-9c59-3b6d9a1e9b6a}")
IID_IAccessible = GUID.from_string("{618736e0-3c3d-11cf-810c-00aa00389b71}")

# Exact 0-based COM vtable slot indices (verified against Microsoft WinSDK UIAutomationClient.idl)
# IUnknown
VTABLE_UNKNOWN_QUERYINTERFACE = 0
VTABLE_UNKNOWN_ADDREF = 1
VTABLE_UNKNOWN_RELEASE = 2

# IUIAutomation (slots 3..57)
VTABLE_UIA_GET_ROOT_ELEMENT = 5
VTABLE_UIA_ELEMENT_FROM_HANDLE = 6
VTABLE_UIA_ELEMENT_FROM_POINT = 7
VTABLE_UIA_GET_FOCUSED_ELEMENT = 8
VTABLE_UIA_ELEMENT_FROM_HANDLE_BUILD_CACHE = 10
VTABLE_UIA_GET_FOCUSED_ELEMENT_BUILD_CACHE = 12
VTABLE_UIA_CREATE_CACHE_REQUEST = 20
VTABLE_UIA_CREATE_TRUE_CONDITION = 21
VTABLE_UIA_CREATE_FALSE_CONDITION = 22
VTABLE_UIA_CREATE_PROPERTY_CONDITION = 23
VTABLE_UIA_CREATE_AND_CONDITION = 25
VTABLE_UIA_CREATE_OR_CONDITION = 28

# IUIAutomation2 (inherits IUIAutomation ending at slot 57: AutoSetFocus 58/59, ConnectionTimeout 60/61, TransactionTimeout 62/63)
VTABLE_UIA2_GET_AUTO_SET_FOCUS = 58
VTABLE_UIA2_PUT_AUTO_SET_FOCUS = 59
VTABLE_UIA2_GET_CONNECTION_TIMEOUT = 60
VTABLE_UIA2_PUT_CONNECTION_TIMEOUT = 61
VTABLE_UIA2_GET_TRANSACTION_TIMEOUT = 62
VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT = 63

# IUIAutomationCacheRequest
VTABLE_CACHE_ADD_PROPERTY = 3
VTABLE_CACHE_ADD_PATTERN = 4
VTABLE_CACHE_CLONE = 5
VTABLE_CACHE_GET_TREE_SCOPE = 6
VTABLE_CACHE_PUT_TREE_SCOPE = 7
VTABLE_CACHE_PUT_TREE_FILTER = 9
VTABLE_CACHE_PUT_AUTOMATION_ELEMENT_MODE = 11

# IUIAutomationElement
# Verified against WinSDK UIAutomationClient.idl:
# Current* getters occupy slots 20..51 (32 methods); Cached* getters occupy slots 52..83 (Current + 32).
VTABLE_ELEM_SET_FOCUS = 3
VTABLE_ELEM_FIND_FIRST = 5
VTABLE_ELEM_FIND_ALL = 6
VTABLE_ELEM_FIND_FIRST_BUILD_CACHE = 7
VTABLE_ELEM_FIND_ALL_BUILD_CACHE = 8
VTABLE_ELEM_GET_CURRENT_PROPERTY_VALUE = 10
VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE = 12
VTABLE_ELEM_GET_CURRENT_PATTERN_AS = 14
VTABLE_ELEM_GET_CACHED_PATTERN_AS = 15
VTABLE_ELEM_GET_CURRENT_PATTERN = 16
VTABLE_ELEM_GET_CACHED_PATTERN = 17
VTABLE_ELEM_GET_CURRENT_PROCESS_ID = 20
VTABLE_ELEM_GET_CURRENT_CONTROL_TYPE = 21
VTABLE_ELEM_GET_CURRENT_NAME = 23
VTABLE_ELEM_GET_CURRENT_AUTOMATION_ID = 29
VTABLE_ELEM_GET_CURRENT_CLASS_NAME = 30
VTABLE_ELEM_GET_CURRENT_HELP_TEXT = 31
VTABLE_ELEM_GET_CURRENT_IS_PASSWORD = 35
VTABLE_ELEM_GET_CURRENT_NATIVE_WINDOW_HANDLE = 36
VTABLE_ELEM_GET_CACHED_PROCESS_ID = 52
VTABLE_ELEM_GET_CACHED_CONTROL_TYPE = 53
VTABLE_ELEM_GET_CACHED_NAME = 55
VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS = 58
VTABLE_ELEM_GET_CACHED_IS_ENABLED = 60
VTABLE_ELEM_GET_CACHED_AUTOMATION_ID = 61
VTABLE_ELEM_GET_CACHED_CLASS_NAME = 62
VTABLE_ELEM_GET_CACHED_HELP_TEXT = 63
VTABLE_ELEM_GET_CACHED_IS_PASSWORD = 67
VTABLE_ELEM_GET_CACHED_NATIVE_WINDOW_HANDLE = 68
VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN = 70
VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE = 75

# IUIAutomationElementArray
VTABLE_ELEM_ARRAY_GET_LENGTH = 3
VTABLE_ELEM_ARRAY_GET_ELEMENT = 4

# Control Pattern vtables
VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW = 3

VTABLE_INVOKE_INVOKE = 3

VTABLE_VALUE_SET_VALUE = 3
VTABLE_VALUE_GET_CURRENT_VALUE = 4
VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY = 5

VTABLE_TOGGLE_TOGGLE = 3
VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE = 4

VTABLE_SELECTION_ITEM_SELECT = 3

# IUIAutomationTextPattern (3=RangeFromPoint, 4=RangeFromChild, 5=GetSelection)
VTABLE_TEXT_RANGE_FROM_POINT = 3
VTABLE_TEXT_RANGE_FROM_CHILD = 4
VTABLE_TEXT_GET_SELECTION = 5

# IUIAutomationTextRangeArray
VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH = 3
VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT = 4

# IUIAutomationTextRange (3=Clone..11=GetEnclosingElement, 12=GetText)
VTABLE_TEXT_RANGE_GET_TEXT = 12

# IAccessible (inherits IDispatch slots 0..6)
VTABLE_ACC_GET_PARENT = 7
VTABLE_ACC_GET_CHILD_COUNT = 8
VTABLE_ACC_GET_CHILD = 9
VTABLE_ACC_GET_NAME = 10
VTABLE_ACC_GET_VALUE = 11
VTABLE_ACC_GET_DESCRIPTION = 12
VTABLE_ACC_GET_ROLE = 13
VTABLE_ACC_GET_STATE = 14
VTABLE_ACC_GET_HELP = 15
VTABLE_ACC_LOCATION = 22

# UIA Property IDs
UIA_BoundingRectanglePropertyId = 30001
UIA_ProcessIdPropertyId = 30002
UIA_ControlTypePropertyId = 30003
UIA_NamePropertyId = 30005
UIA_HasKeyboardFocusPropertyId = 30008
UIA_IsEnabledPropertyId = 30010
UIA_AutomationIdPropertyId = 30011
UIA_ClassNamePropertyId = 30012
UIA_HelpTextPropertyId = 30013
UIA_IsPasswordPropertyId = 30019
UIA_NativeWindowHandlePropertyId = 30020
UIA_IsOffscreenPropertyId = 30022
UIA_ValueValuePropertyId = 30045
UIA_ExpandCollapseStatePropertyId = 30070
UIA_ToggleToggleStatePropertyId = 30086
UIA_IsDialogPropertyId = 30174

# UIA Pattern IDs
UIA_InvokePatternId = 10000
UIA_ValuePatternId = 10002
UIA_ExpandCollapsePatternId = 10005
UIA_SelectionItemPatternId = 10010
UIA_TextPatternId = 10014
UIA_TogglePatternId = 10015
UIA_ScrollItemPatternId = 10017

# UIA TreeScope & Pattern Enums
TreeScope_Element = 1
TreeScope_Children = 2
TreeScope_Descendants = 4
TreeScope_Subtree = 7

ExpandCollapseState_Collapsed = 0
ExpandCollapseState_Expanded = 1
ExpandCollapseState_PartiallyExpanded = 2
ExpandCollapseState_LeafNode = 3

ToggleState_Off = 0
ToggleState_On = 1
ToggleState_Indeterminate = 2

# UIA ControlType IDs
UIA_ButtonControlTypeId = 50000
UIA_CalendarControlTypeId = 50001
UIA_CheckBoxControlTypeId = 50002
UIA_ComboBoxControlTypeId = 50003
UIA_EditControlTypeId = 50004
UIA_HyperlinkControlTypeId = 50005
UIA_ImageControlTypeId = 50006
UIA_ListItemControlTypeId = 50007
UIA_ListControlTypeId = 50008
UIA_MenuControlTypeId = 50009
UIA_MenuBarControlTypeId = 50010
UIA_MenuItemControlTypeId = 50011
UIA_ProgressBarControlTypeId = 50012
UIA_RadioButtonControlTypeId = 50013
UIA_ScrollBarControlTypeId = 50014
UIA_SliderControlTypeId = 50015
UIA_SpinnerControlTypeId = 50016
UIA_StatusBarControlTypeId = 50017
UIA_TabControlTypeId = 50018
UIA_TabItemControlTypeId = 50019
UIA_TextControlTypeId = 50020
UIA_ToolBarControlTypeId = 50021
UIA_ToolTipControlTypeId = 50022
UIA_TreeControlTypeId = 50023
UIA_TreeItemControlTypeId = 50024
UIA_CustomControlTypeId = 50025
UIA_GroupControlTypeId = 50026
UIA_ThumbControlTypeId = 50027
UIA_DataGridControlTypeId = 50028
UIA_DataItemControlTypeId = 50029
UIA_DocumentControlTypeId = 50030
UIA_SplitButtonControlTypeId = 50031
UIA_WindowControlTypeId = 50032
UIA_PaneControlTypeId = 50033
UIA_HeaderControlTypeId = 50034
UIA_HeaderItemControlTypeId = 50035
UIA_TableControlTypeId = 50036
UIA_TitleBarControlTypeId = 50037
UIA_SeparatorControlTypeId = 50038

CONTROL_TYPE_ROLES: dict[int, str] = {
    UIA_ButtonControlTypeId: "button",
    UIA_CalendarControlTypeId: "calendar",
    UIA_CheckBoxControlTypeId: "checkbox",
    UIA_ComboBoxControlTypeId: "combobox",
    UIA_EditControlTypeId: "edit",
    UIA_HyperlinkControlTypeId: "link",
    UIA_ImageControlTypeId: "image",
    UIA_ListItemControlTypeId: "listitem",
    UIA_ListControlTypeId: "list",
    UIA_MenuControlTypeId: "menu",
    UIA_MenuBarControlTypeId: "menubar",
    UIA_MenuItemControlTypeId: "menuitem",
    UIA_ProgressBarControlTypeId: "progressbar",
    UIA_RadioButtonControlTypeId: "radiobutton",
    UIA_ScrollBarControlTypeId: "scrollbar",
    UIA_SliderControlTypeId: "slider",
    UIA_SpinnerControlTypeId: "spinner",
    UIA_StatusBarControlTypeId: "statusbar",
    UIA_TabControlTypeId: "tab",
    UIA_TabItemControlTypeId: "tabitem",
    UIA_TextControlTypeId: "text",
    UIA_ToolBarControlTypeId: "toolbar",
    UIA_ToolTipControlTypeId: "tooltip",
    UIA_TreeControlTypeId: "tree",
    UIA_TreeItemControlTypeId: "treeitem",
    UIA_CustomControlTypeId: "custom",
    UIA_GroupControlTypeId: "group",
    UIA_ThumbControlTypeId: "thumb",
    UIA_DataGridControlTypeId: "datagrid",
    UIA_DataItemControlTypeId: "dataitem",
    UIA_DocumentControlTypeId: "document",
    UIA_SplitButtonControlTypeId: "splitbutton",
    UIA_WindowControlTypeId: "window",
    UIA_PaneControlTypeId: "pane",
    UIA_HeaderControlTypeId: "header",
    UIA_HeaderItemControlTypeId: "headeritem",
    UIA_TableControlTypeId: "table",
    UIA_TitleBarControlTypeId: "titlebar",
    UIA_SeparatorControlTypeId: "separator",
}

INTERACTIVE_CONTROL_TYPES: frozenset[int] = frozenset(
    {
        UIA_ButtonControlTypeId,
        UIA_EditControlTypeId,
        UIA_HyperlinkControlTypeId,
        UIA_TabItemControlTypeId,
        UIA_MenuItemControlTypeId,
        UIA_CheckBoxControlTypeId,
        UIA_RadioButtonControlTypeId,
        UIA_ComboBoxControlTypeId,
        UIA_ListItemControlTypeId,
        UIA_TreeItemControlTypeId,
        UIA_DataItemControlTypeId,
        UIA_SliderControlTypeId,
        UIA_SplitButtonControlTypeId,
    }
)

INTERACTIVE_ROLES: frozenset[str] = frozenset(
    {
        "button",
        "edit",
        "link",
        "hyperlink",
        "tabitem",
        "menuitem",
        "checkbox",
        "radiobutton",
        "combobox",
        "listitem",
        "treeitem",
        "dataitem",
        "slider",
        "splitbutton",
        "textfield",
        "field",
    }
)

MSAA_ROLE_NAMES: dict[int, str] = {
    0x01: "titlebar",
    0x02: "menubar",
    0x03: "scrollbar",
    0x08: "alert",
    0x09: "window",
    0x0A: "pane",
    0x0B: "menu",
    0x0C: "menuitem",
    0x0D: "tooltip",
    0x0F: "document",
    0x10: "pane",
    0x12: "dialog",
    0x14: "group",
    0x16: "toolbar",
    0x17: "statusbar",
    0x18: "table",
    0x1D: "dataitem",
    0x1E: "link",
    0x21: "list",
    0x22: "listitem",
    0x23: "tree",
    0x24: "treeitem",
    0x25: "tabitem",
    0x29: "text",
    0x2A: "edit",
    0x2B: "button",
    0x2C: "checkbox",
    0x2D: "radiobutton",
    0x2E: "combobox",
    0x2F: "combobox",
    0x30: "progressbar",
    0x33: "slider",
    0x34: "spinner",
    0x38: "splitbutton",
    0x39: "button",
    0x3C: "tab",
    0x3E: "splitbutton",
}

POPUP_WINDOW_CLASSES: frozenset[str] = frozenset(
    {
        "#32768",  # Win32 popup menu
        "#32770",  # Win32 standard dialog
        "popuphost",
        "xaml_windowedpopupclass",
        "dropdown",
        "combolbox",
        "mozilladropshadowwindowclass",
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

_TOGGLE_STATE_LABELS: dict[int, str] = {
    ToggleState_Off: "off",
    ToggleState_On: "on",
    ToggleState_Indeterminate: "indeterminate",
}

# ===========================================================================
# 2. COM Vtable Dispatch & Resource Hygiene Helpers
# ===========================================================================

_COM_FUNCTYPE: Any = ctypes.WINFUNCTYPE if IS_WIN else ctypes.CFUNCTYPE  # type: ignore[attr-defined]


def _com_vtable_fn(obj_ptr: int, slot: int, restype: Any, *argtypes: Any) -> Any:
    """Bind COM vtable method at 0-based `slot` for an active COM interface pointer."""
    vtable_ptr = ctypes.cast(ctypes.c_void_p(obj_ptr), ctypes.POINTER(ctypes.c_void_p))[0]
    fn_addr = ctypes.cast(ctypes.c_void_p(vtable_ptr), ctypes.POINTER(ctypes.c_void_p))[slot]
    if not fn_addr:
        raise RuntimeError(f"NULL COM vtable slot {slot}")
    proto = _COM_FUNCTYPE(restype, ctypes.c_void_p, *argtypes)
    return proto(fn_addr)


def _com_release(ptr: int | ctypes.c_void_p | None) -> None:
    """Safely call `IUnknown::Release` (vtable slot 2) on a non-null COM pointer."""
    addr = ptr.value if isinstance(ptr, ctypes.c_void_p) else ptr
    if not addr:
        return
    try:
        fn = _com_vtable_fn(int(addr), VTABLE_UNKNOWN_RELEASE, ctypes.c_uint32)
        fn(ctypes.c_void_p(int(addr)))
    except Exception:
        pass


def _com_query_interface(ptr: int, riid: GUID) -> int:
    """Call `IUnknown::QueryInterface` (vtable slot 0). Returns new pointer or 0."""
    if not ptr:
        return 0
    out = ctypes.c_void_p()
    fn = _com_vtable_fn(
        ptr,
        VTABLE_UNKNOWN_QUERYINTERFACE,
        ctypes.c_int32,
        ctypes.POINTER(GUID),
        ctypes.POINTER(ctypes.c_void_p),
    )
    hr = int(fn(ctypes.c_void_p(ptr), ctypes.byref(riid), ctypes.byref(out)))
    if hr < 0 or not out.value:
        return 0
    return int(out.value)


def _read_bstr(bstr_ptr: int | ctypes.c_void_p | None, oleaut32: Any) -> str:
    """Read a COM `BSTR` (`c_void_p`) to Python `str` without freeing it."""
    addr = bstr_ptr.value if isinstance(bstr_ptr, ctypes.c_void_p) else bstr_ptr
    if not addr:
        return ""
    sys_len = getattr(oleaut32, "SysStringLen", None)
    if sys_len is not None:
        n = int(sys_len(ctypes.c_void_p(int(addr))))
        return ctypes.wstring_at(int(addr), n) if n > 0 else ""
    return ctypes.wstring_at(int(addr))


def _read_and_free_bstr(bstr_ptr: int | ctypes.c_void_p | None, oleaut32: Any) -> str:
    """Read a COM `BSTR` (`c_void_p`) to Python `str` and ALWAYS free via `SysFreeString`."""
    addr = bstr_ptr.value if isinstance(bstr_ptr, ctypes.c_void_p) else bstr_ptr
    if not addr:
        return ""
    try:
        return _read_bstr(int(addr), oleaut32)
    finally:
        try:
            oleaut32.SysFreeString(ctypes.c_void_p(int(addr)))
        except Exception:
            pass


def _variant_clear(var: VARIANT, oleaut32: Any) -> None:
    """Safely clear a COM `VARIANT` via `oleaut32!VariantClear`."""
    try:
        oleaut32.VariantClear(ctypes.byref(var))
    except Exception:
        pass


def _extract_rect_from_variant(var: VARIANT, oleaut32: Any) -> tuple[float, float, float, float] | None:
    """Extract `(left, top, width, height)` from a `VT_ARRAY | VT_R8` VARIANT.

    Detaches the `SAFEARRAY*` from `var` before destroying it via `SafeArrayDestroy`
    in `finally:`, preventing both leaks and double-frees on subsequent `VariantClear`.
    """
    if var.vt != VT_ARRAY_R8 or not var.val.pVal:
        return None
    psa = int(var.val.pVal)
    # Transfer ownership out of VARIANT so caller's VariantClear won't double-free
    var.vt = VT_EMPTY
    var.val.pVal = None
    accessed = False
    try:
        lb = ctypes.c_int32(0)
        ub = ctypes.c_int32(-1)
        if int(oleaut32.SafeArrayGetLBound(ctypes.c_void_p(psa), 1, ctypes.byref(lb))) < 0:
            return None
        if int(oleaut32.SafeArrayGetUBound(ctypes.c_void_p(psa), 1, ctypes.byref(ub))) < 0:
            return None
        if int(ub.value) - int(lb.value) + 1 < 4:
            return None
        pdata = ctypes.c_void_p()
        if int(oleaut32.SafeArrayAccessData(ctypes.c_void_p(psa), ctypes.byref(pdata))) < 0 or not pdata.value:
            return None
        accessed = True
        doubles = ctypes.cast(pdata, ctypes.POINTER(ctypes.c_double))
        vals = (float(doubles[0]), float(doubles[1]), float(doubles[2]), float(doubles[3]))
        if not all(math.isfinite(v) for v in vals):
            return None
        return vals
    finally:
        if accessed:
            try:
                oleaut32.SafeArrayUnaccessData(ctypes.c_void_p(psa))
            except Exception:
                pass
        try:
            oleaut32.SafeArrayDestroy(ctypes.c_void_p(psa))
        except Exception:
            pass


def _make_variant_i4(value: int) -> VARIANT:
    v = VARIANT()
    v.vt = VT_I4
    v.val.lVal = int(value)
    return v


def _make_variant_bool(value: bool) -> VARIANT:
    v = VARIANT()
    v.vt = VT_BOOL
    v.val.iVal = VARIANT_TRUE if value else VARIANT_FALSE
    return v


def _uia_create_property_condition(uia_ptr: int, prop_id: int, value: VARIANT) -> int:
    """Call `IUIAutomation::CreatePropertyCondition` passing `VARIANT` by value."""
    cond_p = ctypes.c_void_p()
    fn = _com_vtable_fn(
        uia_ptr,
        VTABLE_UIA_CREATE_PROPERTY_CONDITION,
        ctypes.c_int32,
        ctypes.c_int32,
        VARIANT,
        ctypes.POINTER(ctypes.c_void_p),
    )
    hr = int(fn(ctypes.c_void_p(uia_ptr), int(prop_id), value, ctypes.byref(cond_p)))
    if hr < 0 or not cond_p.value:
        return 0
    return int(cond_p.value)


# ---------------------------------------------------------------------------
# Lazy Win32 DLL bindings (strictly guarded behind IS_WIN)
# ---------------------------------------------------------------------------


class _WinUIAAPIs:
    """Lazily initialized Win32 COM/UIA/MSAA/User32/DWM DLL bindings."""

    def __init__(self) -> None:
        if not IS_WIN:
            raise RuntimeError("Win32 UIA APIs are only available on Windows")

        win_dll: Any = ctypes.WinDLL  # type: ignore[attr-defined]
        self.ole32 = win_dll("ole32", use_last_error=True)
        self.oleaut32 = win_dll("oleaut32", use_last_error=True)
        self.user32 = win_dll("user32", use_last_error=True)
        self.kernel32 = win_dll("kernel32", use_last_error=True)
        try:
            self.oleacc: Any = win_dll("oleacc", use_last_error=True)
        except OSError:
            self.oleacc = None
        try:
            self.dwmapi: Any = win_dll("dwmapi", use_last_error=True)
        except OSError:
            self.dwmapi = None

        # ole32
        self.ole32.CoInitializeEx.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
        self.ole32.CoInitializeEx.restype = ctypes.c_int32
        self.ole32.CoUninitialize.argtypes = []
        self.ole32.CoUninitialize.restype = None
        self.ole32.CoCreateInstance.argtypes = [
            ctypes.POINTER(GUID),
            ctypes.c_void_p,
            ctypes.c_uint32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        ]
        self.ole32.CoCreateInstance.restype = ctypes.c_int32

        # oleaut32
        self.oleaut32.SysAllocString.argtypes = [ctypes.c_wchar_p]
        self.oleaut32.SysAllocString.restype = ctypes.c_void_p
        self.oleaut32.SysFreeString.argtypes = [ctypes.c_void_p]
        self.oleaut32.SysFreeString.restype = None
        self.oleaut32.SysStringLen.argtypes = [ctypes.c_void_p]
        self.oleaut32.SysStringLen.restype = ctypes.c_uint32
        self.oleaut32.VariantClear.argtypes = [ctypes.POINTER(VARIANT)]
        self.oleaut32.VariantClear.restype = ctypes.c_int32
        self.oleaut32.SafeArrayGetLBound.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_int32)]
        self.oleaut32.SafeArrayGetLBound.restype = ctypes.c_int32
        self.oleaut32.SafeArrayGetUBound.argtypes = [ctypes.c_void_p, ctypes.c_uint32, ctypes.POINTER(ctypes.c_int32)]
        self.oleaut32.SafeArrayGetUBound.restype = ctypes.c_int32
        self.oleaut32.SafeArrayAccessData.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)]
        self.oleaut32.SafeArrayAccessData.restype = ctypes.c_int32
        self.oleaut32.SafeArrayUnaccessData.argtypes = [ctypes.c_void_p]
        self.oleaut32.SafeArrayUnaccessData.restype = ctypes.c_int32
        self.oleaut32.SafeArrayDestroy.argtypes = [ctypes.c_void_p]
        self.oleaut32.SafeArrayDestroy.restype = ctypes.c_int32

        # oleacc
        if self.oleacc is not None:
            self.oleacc.AccessibleObjectFromWindow.argtypes = [
                wintypes.HWND,
                ctypes.c_uint32,
                ctypes.POINTER(GUID),
                ctypes.POINTER(ctypes.c_void_p),
            ]
            self.oleacc.AccessibleObjectFromWindow.restype = ctypes.c_int32
            self.oleacc.AccessibleChildren.argtypes = [
                ctypes.c_void_p,
                ctypes.c_int32,
                ctypes.c_int32,
                ctypes.POINTER(VARIANT),
                ctypes.POINTER(ctypes.c_int32),
            ]
            self.oleacc.AccessibleChildren.restype = ctypes.c_int32

        # user32
        u = self.user32
        self._WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)  # type: ignore[attr-defined]
        u.GetForegroundWindow.argtypes = []
        u.GetForegroundWindow.restype = wintypes.HWND
        u.IsWindowVisible.argtypes = [wintypes.HWND]
        u.IsWindowVisible.restype = wintypes.BOOL
        u.IsIconic.argtypes = [wintypes.HWND]
        u.IsIconic.restype = wintypes.BOOL
        u.GetWindow.argtypes = [wintypes.HWND, ctypes.c_uint32]
        u.GetWindow.restype = wintypes.HWND
        u.GetWindowTextLengthW.argtypes = [wintypes.HWND]
        u.GetWindowTextLengthW.restype = ctypes.c_int
        u.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetWindowTextW.restype = ctypes.c_int
        u.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
        u.GetClassNameW.restype = ctypes.c_int
        u.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(RECT)]
        u.GetWindowRect.restype = wintypes.BOOL
        u.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        u.GetWindowThreadProcessId.restype = wintypes.DWORD
        u.EnumWindows.argtypes = [self._WNDENUMPROC, wintypes.LPARAM]
        u.EnumWindows.restype = wintypes.BOOL
        u.EnumChildWindows.argtypes = [wintypes.HWND, self._WNDENUMPROC, wintypes.LPARAM]
        u.EnumChildWindows.restype = wintypes.BOOL
        self.GetWindowLongPtrW = getattr(u, "GetWindowLongPtrW", u.GetWindowLongW)
        self.GetWindowLongPtrW.argtypes = [wintypes.HWND, ctypes.c_int]
        self.GetWindowLongPtrW.restype = ctypes.c_ssize_t
        u.SendMessageTimeoutW.argtypes = [
            wintypes.HWND,
            wintypes.UINT,
            wintypes.WPARAM,
            wintypes.LPARAM,
            wintypes.UINT,
            wintypes.UINT,
            ctypes.POINTER(ctypes.c_size_t),
        ]
        u.SendMessageTimeoutW.restype = ctypes.c_ssize_t

        # kernel32
        k = self.kernel32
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

        # dwmapi
        if self.dwmapi is not None:
            self.dwmapi.DwmGetWindowAttribute.argtypes = [
                wintypes.HWND,
                wintypes.DWORD,
                ctypes.c_void_p,
                wintypes.DWORD,
            ]
            self.dwmapi.DwmGetWindowAttribute.restype = ctypes.c_int32


_WIN_UIA_APIS: _WinUIAAPIs | None = None
_WIN_UIA_APIS_LOCK = threading.Lock()


def _apis() -> _WinUIAAPIs:
    global _WIN_UIA_APIS
    if _WIN_UIA_APIS is None:
        with _WIN_UIA_APIS_LOCK:
            if _WIN_UIA_APIS is None:
                _WIN_UIA_APIS = _WinUIAAPIs()
    return _WIN_UIA_APIS


# ===========================================================================
# 3. Defense-in-Depth 4-Layer Password Hard-Masking
# ===========================================================================

_ACRONYM_SPLIT_RE = re.compile(r"([A-Z]+)([A-Z][a-z])")
_CAMEL_SPLIT_RE = re.compile(r"([a-z0-9])([A-Z])")
_SEP_RE = re.compile(r"[_\-./:\\]+")
SENSITIVE_FIELD_RE = re.compile(
    r"(?i)(?:"
    r"password|passwd|passcode|passphrase|pwd"
    r"|cvv2?|cvc2?"
    r"|totp|2fa"
    r"|apikey"
    r"|seed\s*phrase"
    r"|security\s*code"
    r"|recovery\s*(?:phrase|key|code)"
    r"|mnemonic"
    r"|\bpin\b"
    r"|pin(?:code|num|number|pad|input|field|box|entry|val|value)"
    r"|(?:txt|inp|input|fld|field|box|user|card|atm|bank|login|auth|unlock|security|device|account|pass|wallet|sim|mfa|2fa|enter|confirm|new|old|current)pin(?![a-z])"
    r"|\botp\d*\b"
    r"|otp(?:code|pin|token|key|pass|pwd|input|field|box|num|val|value|auth|verify)"
    r"|(?:txt|inp|input|fld|field|box|user|auth|login|sms|email|mail|mfa|2fa|verify|enter|my)otp\d*"
    r"|\bmfa\b"
    r"|mfa(?:code|token|pin|otp|key|secret|input|field|box)"
    r"|(?:txt|inp|input|fld|field|box|user|auth|login|verify|enter)mfa(?![a-z])"
    r"|\bsecrets?\b"
    r"|secret(?!ary|ari)(?:key|token|code|pass|pwd|phrase|val|value|id|input|field|box|answer|question)"
    r"|(?:client|api|app|auth|shared|master|jwt|hmac|webhook|signing|consumer|oauth|aws|gcp|azure|stripe|github|private|my|user|txt|inp|input|fld|field|box)secret(?![a-z])"
    r"|\btokens?\b"
    r"|token(?:id|key|val|value|str|string|input|field|box|code|secret|auth)"
    r"|(?:auth|access|bearer|refresh|api|id|session|csrf|xsrf|jwt|oauth|mfa|otp|2fa|totp|pat|personal|security|secret|private|login|user|client|app|github|gitlab|slack|discord|openai|gemini|stripe|bot|txt|inp|input|fld|field|box)token(?![a-z])"
    r"|(?:api|private|secret|access|auth|master|recovery|signing|encrypt(?:ion)?|decrypt(?:ion)?|ssh|gpg|pgp|wallet|seed|pass|session|client|bearer|token)\s*key(?![a-z])"
    r"|\bseed\b"
    r")"
)

_SENSITIVE_TEXT_ROLES: frozenset[str] = frozenset(
    {"edit", "document", "combobox", "textfield", "text_field", "field", "textarea"}
)
_SENSITIVE_CONTROL_TYPES: frozenset[int] = frozenset(
    {UIA_EditControlTypeId, UIA_DocumentControlTypeId, UIA_ComboBoxControlTypeId}
)


def _normalize_for_sensitive_match(text: str) -> str:
    if not text:
        return ""
    s = _ACRONYM_SPLIT_RE.sub(r"\1 \2", text)
    s = _CAMEL_SPLIT_RE.sub(r"\1 \2", s)
    return _SEP_RE.sub(" ", s)


def _hwnd_is_password_edit(hwnd: int) -> bool:
    """Check Win32 `ES_PASSWORD` style and `EM_GETPASSWORDCHAR` without blocking."""
    if not IS_WIN or not hwnd:
        return False
    try:
        api = _apis()
        style = int(api.GetWindowLongPtrW(hwnd, GWL_STYLE))
        if style & ES_PASSWORD:
            return True
        res = ctypes.c_size_t(0)
        ok = api.user32.SendMessageTimeoutW(
            hwnd,
            EM_GETPASSWORDCHAR,
            0,
            0,
            SMTO_ABORTIFHUNG,
            100,
            ctypes.byref(res),
        )
        if ok and res.value != 0:
            return True
    except Exception:
        return False
    return False


def is_sensitive_element(
    *,
    is_password: bool = False,
    control_type: int | None = None,
    role: str = "",
    name: str = "",
    label: str = "",
    placeholder: str = "",
    automation_id: str = "",
    help_text: str = "",
    hwnd: int = 0,
    win32_style: int = 0,
    password_char: int = 0,
    msaa_state: int = 0,
) -> bool:
    """Defense-in-depth 4-layer password/secret element detector.

    Returns True whenever ANY of the following holds:
    1. UIA `IsPassword (30019)` is True.
    2. Win32 `ES_PASSWORD (0x20)` style or `EM_GETPASSWORDCHAR (0xD2) != 0`.
    3. MSAA `STATE_SYSTEM_PROTECTED (0x20000000)` bit is set.
    4. Edit (`50004`), Document (`50030`), or ComboBox (`50003`) control whose
       `name`, `label`, `placeholder`, `automation_id`, or `help_text` matches
       password/passcode/pin/otp/cvv/cvc/secret/api_key/token/seed/passphrase
       patterns (including camelCase and lowercase compound tokens).
    """
    if is_password:
        return True
    if (int(win32_style) & ES_PASSWORD) != 0 or int(password_char) != 0:
        return True
    if (int(msaa_state) & STATE_SYSTEM_PROTECTED) != 0:
        return True
    if hwnd and IS_WIN and _hwnd_is_password_edit(int(hwnd)):
        return True

    role_low = (role or "").strip().lower()
    is_text_input = (control_type in _SENSITIVE_CONTROL_TYPES) or (role_low in _SENSITIVE_TEXT_ROLES)
    if is_text_input:
        for field in (name, label, placeholder, automation_id, help_text):
            if field and SENSITIVE_FIELD_RE.search(_normalize_for_sensitive_match(str(field))):
                return True
    return False


def _clean_text(text: Any, max_len: int = 200) -> str:
    if not isinstance(text, str):
        return ""
    cleaned = " ".join("".join(ch if ch.isprintable() else " " for ch in text).split())
    return cleaned[:max_len]


def _normalize_toggle_state(raw: Any) -> str | None:
    if isinstance(raw, str):
        s = raw.strip().lower()
        return s if s in ("off", "on", "indeterminate") else None
    if isinstance(raw, int) and not isinstance(raw, bool):
        return _TOGGLE_STATE_LABELS.get(raw)
    return None


def sanitize_uia_element(
    elem: dict[str, Any],
    *,
    win32_style: int = 0,
    password_char: int = 0,
    msaa_state: int = 0,
) -> dict[str, Any]:
    """Sanitize and hard-mask any UIA/MSAA element dict BEFORE it leaves `win_uia.py`."""
    raw_ct = elem.get("control_type")
    ct = int(raw_ct) if isinstance(raw_ct, int) and not isinstance(raw_ct, bool) else None
    role = _clean_text(str(elem.get("role") or CONTROL_TYPE_ROLES.get(ct or -1, "element")), 64).lower() or "element"
    raw_title = _clean_text(elem.get("title") or "", 200)
    raw_name = _clean_text(elem.get("name") or "", 200)
    title = raw_title or raw_name
    label = _clean_text(elem.get("label") or title, 200)
    placeholder = _clean_text(elem.get("placeholder") or "", 200)
    raw_id = _clean_text(elem.get("id") or "", 120)
    raw_aid = _clean_text(elem.get("automation_id") or "", 120)
    auto_id = raw_id or raw_aid
    help_text = _clean_text(elem.get("help_text") or "", 200)
    hwnd_val = int(elem.get("hwnd") or 0)

    eff_style = int(win32_style or elem.get("win32_style") or 0)
    eff_pchar = int(password_char or elem.get("password_char") or 0)
    eff_msaa = int(msaa_state or elem.get("msaa_state") or 0)

    combined_name = " ".join(part for part in (raw_title, raw_name, label, placeholder) if part)
    combined_aid = " ".join(part for part in (raw_id, raw_aid) if part)

    sensitive = is_sensitive_element(
        is_password=bool(elem.get("is_password", False)),
        control_type=ct,
        role=role,
        name=combined_name,
        label=label,
        placeholder=placeholder,
        automation_id=combined_aid,
        help_text=help_text,
        hwnd=hwnd_val,
        win32_style=eff_style,
        password_char=eff_pchar,
        msaa_state=eff_msaa,
    )

    out: dict[str, Any] = {
        "role": role,
        "title": title,
        "label": label,
        "value": "" if sensitive else _clean_text(elem.get("value") or "", 200),
        "id": auto_id,
        "x": int(elem.get("x", 0)),
        "y": int(elem.get("y", 0)),
        "w": max(0, int(elem.get("w", 0))),
        "h": max(0, int(elem.get("h", 0))),
        "enabled": bool(elem.get("enabled", True)),
        "focused": bool(elem.get("focused", False)),
        "is_password": sensitive,
        "in_popup": bool(elem.get("in_popup", False)),
        "toggle_state": _normalize_toggle_state(elem.get("toggle_state")),
    }
    if sensitive:
        out["masked_value"] = "[PASSWORD]"
    if elem.get("is_offscreen"):
        out["is_offscreen"] = True
    if "expand_collapse_state" in elem and elem["expand_collapse_state"] is not None:
        out["expand_collapse_state"] = int(elem["expand_collapse_state"])
    if elem.get("in_browser_chrome"):
        out["in_browser_chrome"] = True
    return out


def to_protocol_element(elem: dict[str, Any], *, n: int | None = None) -> dict[str, Any]:
    """Project a sanitized UIA element dict onto strict `AXElement` wire schema fields."""
    safe = sanitize_uia_element(elem)
    out: dict[str, Any] = {
        "role": safe["role"],
        "x": safe["x"],
        "y": safe["y"],
        "w": safe["w"],
        "h": safe["h"],
    }
    if n is not None and n >= 1:
        out["n"] = int(n)
    if safe["title"]:
        out["title"] = safe["title"]
    if safe["label"] and safe["label"] != safe["title"]:
        out["label"] = safe["label"]
    if safe["id"]:
        out["id"] = safe["id"]
    if safe["value"] and not safe["is_password"]:
        out["value"] = safe["value"]
    if safe["enabled"] is False:
        out["enabled"] = False
    return out


# ===========================================================================
# 4. Dedicated MTA Worker + 1.5s Watchdog + Stateless Circuit Breaker
# ===========================================================================


class UIATimeoutError(TimeoutError):
    """Raised when a UIA COM call exceeds the watchdog timeout."""


class UIACircuitOpenError(RuntimeError):
    """Raised when the UIA circuit breaker is open or orphan thread cap is reached."""


@dataclass
class _ComSession:
    uia_ptr: int
    is_uia2: bool
    ole32: Any
    oleaut32: Any


class _WorkItem:
    __slots__ = ("fn", "args", "kwargs", "future")

    def __init__(
        self,
        fn: Any,
        args: tuple[Any, ...],
        kwargs: dict[str, Any],
        future: concurrent.futures.Future[Any],
    ) -> None:
        self.fn = fn
        self.args = args
        self.kwargs = kwargs
        self.future = future


def _create_uia_instance(ole32: Any) -> tuple[int, bool]:
    """Create `CUIAutomation8` (`IUIAutomation2`) with 1500ms timeouts, fallback `CUIAutomation`."""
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
        try:
            put_conn = _com_vtable_fn(uia2, VTABLE_UIA2_PUT_CONNECTION_TIMEOUT, ctypes.c_int32, ctypes.c_uint32)
            put_conn(ctypes.c_void_p(uia2), UIA_CONNECTION_TIMEOUT_MS)
            put_tx = _com_vtable_fn(uia2, VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT, ctypes.c_int32, ctypes.c_uint32)
            put_tx(ctypes.c_void_p(uia2), UIA_TRANSACTION_TIMEOUT_MS)
        except Exception:
            pass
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


class UIAWorker:
    """Dedicated COM MTA daemon worker with hard watchdog timeout & circuit breaker.

    Guarantees:
    - Single MTA daemon thread (`CoInitializeEx(None, COINIT_MULTITHREADED)`).
    - NEVER calls `TerminateThread`.
    - On watchdog timeout: retires the wedged thread (bounded by `MAX_ORPHAN_THREADS`),
      increments failure streak, spawns a replacement when under the orphan cap,
      and trips the circuit breaker after `circuit_threshold` consecutive timeouts.
    - While open, fails fast without touching UIA until `cooldown_s` elapses,
      then allows a single half-open probe that resets and closes the circuit on success.
    """

    def __init__(
        self,
        *,
        timeout_s: float = DEFAULT_TIMEOUT_S,
        circuit_threshold: int = DEFAULT_CIRCUIT_THRESHOLD,
        cooldown_s: float = DEFAULT_COOLDOWN_S,
        max_orphan_threads: int = MAX_ORPHAN_THREADS,
        clock: Callable[[], float] = time.monotonic,
        backend_fn: Callable[..., Any] | None = None,
    ) -> None:
        self.timeout_s = max(0.01, float(timeout_s))
        self.circuit_threshold = max(1, int(circuit_threshold))
        self.cooldown_s = max(0.01, float(cooldown_s))
        self.max_orphan_threads = max(1, int(max_orphan_threads))
        self._clock = clock
        self._backend_fn = backend_fn

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._queue: queue.Queue[_WorkItem | None] | None = None
        self._orphans: list[threading.Thread] = []
        self._failure_streak = 0
        self._circuit_open_until = 0.0
        self._half_open_in_flight = False
        self._generation: int = 0
        self._thread_seq = 0
        self._closed = False

    def _reap_orphans_locked(self) -> None:
        self._orphans = [t for t in self._orphans if t.is_alive()]

    def _spawn_worker_locked(self) -> tuple[threading.Thread, queue.Queue[_WorkItem | None]]:
        self._reap_orphans_locked()
        if len(self._orphans) >= self.max_orphan_threads:
            raise UIACircuitOpenError(f"UIA orphan thread cap reached ({len(self._orphans)}/{self.max_orphan_threads})")
        q: queue.Queue[_WorkItem | None] = queue.Queue()
        self._thread_seq += 1
        t = threading.Thread(
            target=self._worker_loop,
            args=(q,),
            name=f"simmy-uia-mta-{self._thread_seq}",
            daemon=True,
        )
        t.start()
        self._thread = t
        self._queue = q
        return t, q

    def _worker_loop(self, q: queue.Queue[_WorkItem | None]) -> None:
        com_session: _ComSession | None = None
        should_uninit = False
        ole32: Any = None

        if self._backend_fn is None and IS_WIN:
            try:
                api = _apis()
                ole32 = api.ole32
                hr_init = int(ole32.CoInitializeEx(None, COINIT_MULTITHREADED))
                should_uninit = hr_init in (S_OK, S_FALSE)
                if hr_init >= 0 or (hr_init & 0xFFFFFFFF) == (RPC_E_CHANGED_MODE & 0xFFFFFFFF):
                    uia_ptr, is_uia2 = _create_uia_instance(ole32)
                    if uia_ptr:
                        com_session = _ComSession(
                            uia_ptr=uia_ptr,
                            is_uia2=is_uia2,
                            ole32=ole32,
                            oleaut32=api.oleaut32,
                        )
            except Exception:
                com_session = None

        try:
            while True:
                item = q.get()
                if item is None:
                    break
                if item.future.cancelled():
                    continue
                if not item.future.set_running_or_notify_cancel():
                    continue
                try:
                    if self._backend_fn is not None:
                        result = self._backend_fn(item.fn, *item.args, **item.kwargs)
                    else:
                        result = item.fn(com_session, *item.args, **item.kwargs)
                except BaseException as exc:
                    if not item.future.done():
                        item.future.set_exception(exc)
                else:
                    if not item.future.done():
                        item.future.set_result(result)
        finally:
            if com_session is not None:
                _com_release(com_session.uia_ptr)
            if should_uninit and ole32 is not None:
                try:
                    ole32.CoUninitialize()
                except Exception:
                    pass

    @property
    def orphan_count(self) -> int:
        with self._lock:
            self._reap_orphans_locked()
            return len(self._orphans)

    @property
    def failure_streak(self) -> int:
        with self._lock:
            return self._failure_streak

    @property
    def state(self) -> str:
        with self._lock:
            if self._circuit_open_until <= 0.0:
                return "closed"
            if self._clock() < self._circuit_open_until:
                return "open"
            return "half_open"

    @property
    def is_circuit_open(self) -> bool:
        return self.state == "open"

    def stats(self) -> dict[str, Any]:
        with self._lock:
            self._reap_orphans_locked()
            now = self._clock()
            rem = max(0.0, self._circuit_open_until - now) if self._circuit_open_until > 0.0 else 0.0
            st = "closed" if self._circuit_open_until <= 0.0 else ("open" if rem > 0.0 else "half_open")
            return {
                "state": st,
                "failure_streak": self._failure_streak,
                "orphan_count": len(self._orphans),
                "max_orphan_threads": self.max_orphan_threads,
                "circuit_open_remaining_s": round(rem, 3),
                "generation": self._generation,
                "active_thread": self._thread.name if (self._thread and self._thread.is_alive()) else None,
            }

    def submit(self, fn: Any, *args: Any, timeout_s: float | None = None, **kwargs: Any) -> Any:
        """Execute `fn` on the MTA worker thread with watchdog timeout & circuit breaker."""
        eff_timeout = self.timeout_s if timeout_s is None else max(0.005, float(timeout_s))
        is_probe = False

        with self._lock:
            if self._closed:
                raise RuntimeError("UIAWorker is closed")
            self._reap_orphans_locked()
            now = self._clock()
            if self._circuit_open_until > 0.0:
                if now < self._circuit_open_until:
                    raise UIACircuitOpenError("UIA circuit breaker is open")
                if self._half_open_in_flight:
                    raise UIACircuitOpenError("UIA half-open probe already in flight")
                self._half_open_in_flight = True
                is_probe = True

            try:
                if self._thread is None or not self._thread.is_alive() or self._queue is None:
                    worker_thread, worker_q = self._spawn_worker_locked()
                else:
                    worker_thread, worker_q = self._thread, self._queue
            except UIACircuitOpenError:
                if is_probe:
                    self._half_open_in_flight = False
                raise
            call_generation = self._generation

        fut: concurrent.futures.Future[Any] = concurrent.futures.Future()
        worker_q.put(_WorkItem(fn, args, kwargs, fut))

        try:
            result = fut.result(timeout=eff_timeout)
        except concurrent.futures.TimeoutError:
            fut.cancel()
            with self._lock:
                if is_probe:
                    self._half_open_in_flight = False
                # Retire the hung thread cleanly without TerminateThread
                retired = False
                if self._thread is worker_thread:
                    self._thread = None
                    self._queue = None
                    retired = True
                try:
                    worker_q.put_nowait(None)
                except Exception:
                    pass
                if worker_thread.is_alive() and worker_thread not in self._orphans:
                    self._orphans.append(worker_thread)
                self._reap_orphans_locked()

                tripped = False
                if call_generation == self._generation:
                    self._failure_streak += 1
                    if is_probe or self._failure_streak >= self.circuit_threshold:
                        self._circuit_open_until = self._clock() + self.cooldown_s
                        tripped = True
                    elif not self._closed and len(self._orphans) < self.max_orphan_threads:
                        # Spawn a fresh replacement MTA worker immediately when under orphan cap
                        self._spawn_worker_locked()
                if retired or tripped:
                    self._generation += 1
            raise UIATimeoutError(f"UIA call timed out after {eff_timeout:.3f}s") from None
        except BaseException:
            with self._lock:
                if is_probe:
                    self._half_open_in_flight = False
                    if call_generation == self._generation:
                        self._failure_streak += 1
                        self._circuit_open_until = self._clock() + self.cooldown_s
                        self._generation += 1
            raise
        else:
            with self._lock:
                if call_generation == self._generation:
                    self._failure_streak = 0
                    self._circuit_open_until = 0.0
                    self._half_open_in_flight = False
            return result

    def reset(self) -> None:
        """Reset circuit breaker state without terminating running threads."""
        with self._lock:
            self._failure_streak = 0
            self._circuit_open_until = 0.0
            self._half_open_in_flight = False
            self._generation += 1
            self._reap_orphans_locked()

    def close(self) -> None:
        """Signal the active worker thread to exit cleanly."""
        with self._lock:
            self._closed = True
            self._generation += 1
            q = self._queue
            t = self._thread
            self._queue = None
            self._thread = None
        if q is not None:
            try:
                q.put_nowait(None)
            except Exception:
                pass
        if t is not None and t.is_alive() and t is not threading.current_thread():
            t.join(timeout=1.0)


_DEFAULT_WORKER: UIAWorker | None = None
_DEFAULT_WORKER_LOCK = threading.Lock()


def get_uia_worker() -> UIAWorker:
    """Return the process-wide singleton MTA `UIAWorker`."""
    global _DEFAULT_WORKER
    if _DEFAULT_WORKER is None:
        with _DEFAULT_WORKER_LOCK:
            if _DEFAULT_WORKER is None:
                _DEFAULT_WORKER = UIAWorker()
    return _DEFAULT_WORKER


# ===========================================================================
# 5. UIA Control Pattern Helpers (Strict COM Hygiene + Password Refusal)
# ===========================================================================


def uia_scroll_into_view(elem_ptr: int) -> bool:
    """Invoke `IUIAutomationScrollItemPattern::ScrollIntoView` (pattern 10017, slot 3)."""
    if not elem_ptr:
        return False
    pat_p = ctypes.c_void_p()
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_ScrollItemPatternId,
                ctypes.byref(IID_IUIAutomationScrollItemPattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return False
        scroll_fn = _com_vtable_fn(int(pat_p.value), VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW, ctypes.c_int32)
        return int(scroll_fn(ctypes.c_void_p(int(pat_p.value)))) >= 0
    except Exception:
        return False
    finally:
        _com_release(pat_p)


def uia_invoke_element(elem_ptr: int) -> bool:
    """Invoke `IUIAutomationInvokePattern::Invoke` (pattern 10000, slot 3)."""
    if not elem_ptr:
        return False
    pat_p = ctypes.c_void_p()
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_InvokePatternId,
                ctypes.byref(IID_IUIAutomationInvokePattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return False
        invoke_fn = _com_vtable_fn(int(pat_p.value), VTABLE_INVOKE_INVOKE, ctypes.c_int32)
        return int(invoke_fn(ctypes.c_void_p(int(pat_p.value)))) >= 0
    except Exception:
        return False
    finally:
        _com_release(pat_p)


def uia_toggle_element(elem_ptr: int) -> str | None:
    """Invoke `IUIAutomationTogglePattern::Toggle` (slot 3) and read updated toggle state."""
    if not elem_ptr:
        return None
    pat_p = ctypes.c_void_p()
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_TogglePatternId,
                ctypes.byref(IID_IUIAutomationTogglePattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return None
        pat = int(pat_p.value)
        toggle_fn = _com_vtable_fn(pat, VTABLE_TOGGLE_TOGGLE, ctypes.c_int32)
        if int(toggle_fn(ctypes.c_void_p(pat))) < 0:
            return None
        state = ctypes.c_int32(-1)
        get_state = _com_vtable_fn(
            pat, VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
        )
        if int(get_state(ctypes.c_void_p(pat), ctypes.byref(state))) >= 0:
            return _TOGGLE_STATE_LABELS.get(int(state.value))
        return None
    except Exception:
        return None
    finally:
        _com_release(pat_p)


def uia_select_element(elem_ptr: int) -> bool:
    """Invoke `IUIAutomationSelectionItemPattern::Select` (pattern 10010, slot 3)."""
    if not elem_ptr:
        return False
    pat_p = ctypes.c_void_p()
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_SelectionItemPatternId,
                ctypes.byref(IID_IUIAutomationSelectionItemPattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return False
        select_fn = _com_vtable_fn(int(pat_p.value), VTABLE_SELECTION_ITEM_SELECT, ctypes.c_int32)
        return int(select_fn(ctypes.c_void_p(int(pat_p.value)))) >= 0
    except Exception:
        return False
    finally:
        _com_release(pat_p)


def uia_get_value(elem_ptr: int, oleaut32: Any, *, is_password: bool = False) -> str:
    """Read `IUIAutomationValuePattern::get_CurrentValue` (NEVER called on password elements)."""
    if not elem_ptr or is_password:
        return ""
    pat_p = ctypes.c_void_p()
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_ValuePatternId,
                ctypes.byref(IID_IUIAutomationValuePattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return ""
        bstr = ctypes.c_void_p()
        get_val = _com_vtable_fn(
            int(pat_p.value), VTABLE_VALUE_GET_CURRENT_VALUE, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(get_val(ctypes.c_void_p(int(pat_p.value)), ctypes.byref(bstr))) < 0:
            return ""
        return _read_and_free_bstr(bstr, oleaut32)
    except Exception:
        return ""
    finally:
        _com_release(pat_p)


def uia_set_value(elem_ptr: int, text: str, oleaut32: Any) -> bool:
    """Set `IUIAutomationValuePattern::SetValue` (skipping read-only controls)."""
    if not elem_ptr:
        return False
    pat_p = ctypes.c_void_p()
    bstr_in = None
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_ValuePatternId,
                ctypes.byref(IID_IUIAutomationValuePattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return False
        pat = int(pat_p.value)
        is_ro = ctypes.c_int32(0)
        get_ro = _com_vtable_fn(
            pat, VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
        )
        if int(get_ro(ctypes.c_void_p(pat), ctypes.byref(is_ro))) >= 0 and is_ro.value:
            return False
        bstr_in = oleaut32.SysAllocString(str(text))
        if not bstr_in:
            return False
        set_fn = _com_vtable_fn(pat, VTABLE_VALUE_SET_VALUE, ctypes.c_int32, ctypes.c_void_p)
        return int(set_fn(ctypes.c_void_p(pat), ctypes.c_void_p(int(bstr_in)))) >= 0
    except Exception:
        return False
    finally:
        if bstr_in:
            try:
                oleaut32.SysFreeString(ctypes.c_void_p(int(bstr_in)))
            except Exception:
                pass
        _com_release(pat_p)


def uia_get_selected_text(
    elem_ptr: int,
    oleaut32: Any,
    *,
    max_len: int = MAX_SELECTED_TEXT_CHARS,
    is_password: bool = False,
) -> str:
    """Read selected text via `IUIAutomationTextPattern::GetSelection` (capped at `max_len`).

    NEVER reads from elements flagged as password.
    """
    if not elem_ptr or is_password:
        return ""
    pat_p = ctypes.c_void_p()
    arr_p = ctypes.c_void_p()
    rng_p = ctypes.c_void_p()
    try:
        get_pat = _com_vtable_fn(
            elem_ptr,
            VTABLE_ELEM_GET_CURRENT_PATTERN_AS,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        hr = int(
            get_pat(
                ctypes.c_void_p(elem_ptr),
                UIA_TextPatternId,
                ctypes.byref(IID_IUIAutomationTextPattern),
                ctypes.byref(pat_p),
            )
        )
        if hr < 0 or not pat_p.value:
            return ""
        get_sel = _com_vtable_fn(
            int(pat_p.value), VTABLE_TEXT_GET_SELECTION, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(get_sel(ctypes.c_void_p(int(pat_p.value)), ctypes.byref(arr_p))) < 0 or not arr_p.value:
            return ""
        arr = int(arr_p.value)
        count = ctypes.c_int32(0)
        get_len = _com_vtable_fn(
            arr, VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
        )
        if int(get_len(ctypes.c_void_p(arr), ctypes.byref(count))) < 0 or count.value <= 0:
            return ""
        get_el = _com_vtable_fn(
            arr,
            VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if int(get_el(ctypes.c_void_p(arr), 0, ctypes.byref(rng_p))) < 0 or not rng_p.value:
            return ""
        bstr = ctypes.c_void_p()
        get_txt = _com_vtable_fn(
            int(rng_p.value),
            VTABLE_TEXT_RANGE_GET_TEXT,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.POINTER(ctypes.c_void_p),
        )
        cap = max(1, int(max_len))
        if int(get_txt(ctypes.c_void_p(int(rng_p.value)), cap, ctypes.byref(bstr))) < 0:
            return ""
        return _clean_text(_read_and_free_bstr(bstr, oleaut32), cap)
    except Exception:
        return ""
    finally:
        _com_release(rng_p)
        _com_release(arr_p)
        _com_release(pat_p)


# ===========================================================================
# 6. Coordinate Mapping, Popup/Dialog Ordering, and Element Ranking
# ===========================================================================


def screen_rect_to_frame(
    left: float,
    top: float,
    right: float,
    bottom: float,
    frame_w: int,
    frame_h: int,
    display_rect: tuple[int, int, int, int] | None = None,
    *,
    drop_outside: bool = True,
) -> tuple[int, int, int, int] | None:
    """Map physical screen `(left, top, right, bottom)` to frame pixel `(x, y, w, h)`."""
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    if display_rect is not None:
        d_left, d_top, phys_w, phys_h = display_rect
    else:
        d_left, d_top, phys_w, phys_h = (0, 0, fw, fh)
    pw = max(1, int(phys_w))
    ph = max(1, int(phys_h))

    if right <= left or bottom <= top:
        return None
    if not (math.isfinite(left) and math.isfinite(top) and math.isfinite(right) and math.isfinite(bottom)):
        return None

    sx = fw / float(pw)
    sy = fh / float(ph)
    fx0 = round((left - d_left) * sx)
    fy0 = round((top - d_top) * sy)
    fx1 = round((right - d_left) * sx)
    fy1 = round((bottom - d_top) * sy)

    if not drop_outside:
        return (int(fx0), int(fy0), max(1, int(fx1 - fx0)), max(1, int(fy1 - fy0)))

    cx = (fx0 + fx1) // 2
    cy = (fy0 + fy1) // 2
    if not (0 <= cx < fw and 0 <= cy < fh):
        return None

    x0 = max(0, min(fw - 1, fx0))
    y0 = max(0, min(fh - 1, fy0))
    x1 = max(x0 + 1, min(fw, fx1))
    y1 = max(y0 + 1, min(fh, fy1))
    w = x1 - x0
    h = y1 - y0
    if w <= 0 or h <= 0:
        return None
    return (int(x0), int(y0), int(w), int(h))


def is_popup_window_info(
    *,
    hwnd: int,
    fg_hwnd: int,
    pid: int,
    fg_pid: int,
    owner_hwnd: int,
    class_name: str,
    style: int = 0,
    is_visible: bool = True,
    is_cloaked: bool = False,
    is_dialog: bool = False,
) -> bool:
    """Determine whether a candidate top-level window is an active popup/dialog of `fg_hwnd`.

    Supports Windows Sandbox (`pid == 0`) and filters out `DWMWA_CLOAKED` ghosts.
    """
    if not hwnd or hwnd == fg_hwnd or not is_visible or is_cloaked:
        return False
    cls_low = (class_name or "").strip().lower()
    if cls_low in IGNORED_SHELL_CLASSES:
        return False
    same_proc = (pid == fg_pid) or (pid == 0) or (fg_pid == 0)
    if owner_hwnd == fg_hwnd:
        return True
    if is_dialog and same_proc:
        return True
    if cls_low in POPUP_WINDOW_CLASSES and same_proc:
        return True
    if cls_low == "chrome_widgetwin_1" and same_proc and (style & WS_POPUP):
        return True
    return False


def rank_and_cap_elements(
    elements: list[dict[str, Any]],
    *,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
) -> list[dict[str, Any]]:
    """Sanitize, deduplicate, sort (popup -> focused -> interactive -> other), and cap <= 150."""
    cap = max(1, min(int(max_elements), MAX_PROTOCOL_ELEMENTS))
    deduped: list[dict[str, Any]] = []
    seen: set[tuple[str, str, int, int, int, int, bool]] = set()
    for raw in elements:
        el = sanitize_uia_element(raw)
        if el["w"] <= 0 or el["h"] <= 0:
            continue
        key = (el["role"], el["title"], el["x"], el["y"], el["w"], el["h"], el["in_popup"])
        if key in seen:
            continue
        seen.add(key)
        deduped.append(el)

    def _sort_key(el: dict[str, Any]) -> tuple[int, int, int, int, int, int]:
        is_interactive = el["role"] in INTERACTIVE_ROLES
        has_label = bool(el["title"] or el["label"] or el["value"] or el["id"])
        if el["in_popup"]:
            tier = 0
            sub = 0 if el["focused"] else (1 if is_interactive else 2)
        elif el["focused"]:
            tier = 1
            sub = 0
        elif is_interactive:
            tier = 2
            sub = 0 if (el["enabled"] and has_label) else (1 if has_label else 2)
        else:
            tier = 3
            sub = 0 if has_label else 1
        return (tier, sub, 0 if el["enabled"] else 1, el["y"], el["x"], el["w"] * el["h"])

    deduped.sort(key=_sort_key)
    return deduped[:cap]


# ===========================================================================
# 7. Win32 Window Discovery & Batched UIA / MSAA Native Collection
# ===========================================================================


def is_window_cloaked(hwnd: int) -> bool:
    """Return True if `hwnd` is cloaked by DWM (`DWMWA_CLOAKED != 0`, e.g. other virtual desktop)."""
    if not IS_WIN or not hwnd:
        return False
    try:
        dwm = _apis().dwmapi
        if dwm is None:
            return False
        cloaked = ctypes.c_uint32(0)
        hr = int(dwm.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked)))
        return hr == 0 and cloaked.value != 0
    except Exception:
        return False


def _win_text(hwnd: int) -> str:
    if not IS_WIN or not hwnd:
        return ""
    u = _apis().user32
    length = int(u.GetWindowTextLengthW(hwnd))
    if length <= 0:
        return ""
    buf = ctypes.create_unicode_buffer(length + 1)
    u.GetWindowTextW(hwnd, buf, length + 1)
    return buf.value


def _win_class(hwnd: int) -> str:
    if not IS_WIN or not hwnd:
        return ""
    buf = ctypes.create_unicode_buffer(256)
    n = int(_apis().user32.GetClassNameW(hwnd, buf, len(buf)))
    return buf.value[: max(0, n)]


def _pid_exe_stem(pid: int) -> str:
    if not IS_WIN or pid <= 0:
        return ""
    k = _apis().kernel32
    handle = k.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(32768)
        buf = ctypes.create_unicode_buffer(size.value)
        if k.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            base = buf.value.replace("/", "\\").rsplit("\\", 1)[-1].lower()
            return base[:-4] if base.endswith(".exe") else base
        return ""
    finally:
        k.CloseHandle(handle)


def _effective_owner_pid(hwnd: int, cls: str, pid: int, stem: str) -> int:
    if not IS_WIN or cls != "ApplicationFrameWindow" or stem != "applicationframehost":
        return pid
    api = _apis()
    found = pid

    def _cb(child_hwnd: int, _lp: int) -> bool:
        nonlocal found
        if _win_class(child_hwnd) == "Windows.UI.Core.CoreWindow":
            cpid = wintypes.DWORD(0)
            api.user32.GetWindowThreadProcessId(child_hwnd, ctypes.byref(cpid))
            if cpid.value and int(cpid.value) != pid:
                found = int(cpid.value)
                return False
        return True

    cb = api._WNDENUMPROC(_cb)
    api.user32.EnumChildWindows(hwnd, cb, 0)
    return found


def _resolve_foreground_window(exclude_pids: set[int] | None = None) -> tuple[int, int, str, str, str]:
    """Return `(hwnd, pid, exe_stem, title, class_name)` for the active user window."""
    if not IS_WIN:
        return (0, 0, "", "", "")
    api = _apis()
    u = api.user32
    excl = set(exclude_pids or ()) | {os.getpid()}

    def _inspect(hwnd: int) -> tuple[int, int, str, str, str] | None:
        if not hwnd or not u.IsWindowVisible(hwnd) or is_window_cloaked(hwnd):
            return None
        cls = _win_class(hwnd)
        if cls.lower() in IGNORED_SHELL_CLASSES:
            return None
        pid_dw = wintypes.DWORD(0)
        u.GetWindowThreadProcessId(hwnd, ctypes.byref(pid_dw))
        raw_pid = int(pid_dw.value)
        raw_stem = _pid_exe_stem(raw_pid) if raw_pid > 0 else ""
        eff_pid = _effective_owner_pid(hwnd, cls, raw_pid, raw_stem)
        stem = _pid_exe_stem(eff_pid) if eff_pid != raw_pid else raw_stem
        # Allow pid == 0 for Windows Sandbox compatibility
        if eff_pid > 0 and eff_pid in excl:
            return None
        if stem in IGNORED_WINDOW_PROCS:
            return None
        if stem == "explorer" and cls.lower() not in EXPLORER_FOLDER_CLASSES:
            return None
        title = _clean_text(_win_text(hwnd), 240)
        if not (stem or title):
            return None
        return (int(hwnd), eff_pid, stem, title, cls)

    fg = int(u.GetForegroundWindow() or 0)
    info = _inspect(fg)
    if info is not None:
        return info

    # Fallback: topmost visible non-cloaked eligible window in Z-order
    found: list[tuple[int, int, str, str, str]] = []

    def _enum_cb(hwnd: int, _lp: int) -> bool:
        if u.IsIconic(hwnd):
            return True
        rc = RECT()
        if not u.GetWindowRect(hwnd, ctypes.byref(rc)) or (rc.right - rc.left) <= 1 or (rc.bottom - rc.top) <= 1:
            return True
        cand = _inspect(int(hwnd))
        if cand is not None:
            found.append(cand)
            return False
        return True

    cb = api._WNDENUMPROC(_enum_cb)
    u.EnumWindows(cb, 0)
    return found[0] if found else (0, 0, "", "", "")


def resolve_foreground_hwnd(exclude_pids: set[int] | None = None) -> int:
    """Resolve the active user foreground window HWND on Windows (returns 0 on non-Windows)."""
    if not IS_WIN:
        return 0
    try:
        hwnd, _pid, _stem, _title, _cls = _resolve_foreground_window(exclude_pids=exclude_pids)
        return int(hwnd or 0)
    except Exception:
        return 0


def _find_owned_popups(fg_hwnd: int, fg_pid: int) -> list[int]:
    """Enumerate visible, non-cloaked same-process popups/dialogs/menus owned by `fg_hwnd`."""
    if not IS_WIN or not fg_hwnd:
        return []
    api = _apis()
    u = api.user32
    popups: list[int] = []

    def _cb(hwnd: int, _lp: int) -> bool:
        h = int(hwnd)
        if h == fg_hwnd or not u.IsWindowVisible(h):
            return True
        if is_window_cloaked(h):
            return True
        cls = _win_class(h)
        owner = int(u.GetWindow(h, GW_OWNER) or 0)
        pid_dw = wintypes.DWORD(0)
        u.GetWindowThreadProcessId(h, ctypes.byref(pid_dw))
        pid = int(pid_dw.value)
        style = int(api.GetWindowLongPtrW(h, GWL_STYLE))
        if is_popup_window_info(
            hwnd=h,
            fg_hwnd=fg_hwnd,
            pid=pid,
            fg_pid=fg_pid,
            owner_hwnd=owner,
            class_name=cls,
            style=style,
            is_visible=True,
            is_cloaked=False,
        ):
            popups.append(h)
        return len(popups) < 8

    cb = api._WNDENUMPROC(_cb)
    u.EnumWindows(cb, 0)
    return popups


def _read_cached_prop_variant(elem_ptr: int, prop_id: int) -> tuple[bool, VARIANT]:
    var = VARIANT()
    get_prop = _com_vtable_fn(
        elem_ptr,
        VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(VARIANT),
    )
    hr = int(get_prop(ctypes.c_void_p(elem_ptr), int(prop_id), ctypes.byref(var)))
    return (hr >= 0, var)


def _read_current_prop_variant(elem_ptr: int, prop_id: int) -> tuple[bool, VARIANT]:
    var = VARIANT()
    get_prop = _com_vtable_fn(
        elem_ptr,
        VTABLE_ELEM_GET_CURRENT_PROPERTY_VALUE,
        ctypes.c_int32,
        ctypes.c_int32,
        ctypes.POINTER(VARIANT),
    )
    hr = int(get_prop(ctypes.c_void_p(elem_ptr), int(prop_id), ctypes.byref(var)))
    return (hr >= 0, var)


def _read_cached_element_dict(
    elem_ptr: int,
    oleaut32: Any,
    *,
    in_popup: bool,
    frame_w: int,
    frame_h: int,
    display_rect: tuple[int, int, int, int] | None,
    include_offscreen: bool = False,
    allow_value_read: bool = True,
) -> dict[str, Any] | None:
    """Read cached properties from an `IUIAutomationElement*` with strict COM & password hygiene."""
    # 1. ControlType, ProcessId, IsPassword, IsOffscreen, IsEnabled, HasKeyboardFocus
    ct_val = ctypes.c_int32(0)
    get_ct = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_CONTROL_TYPE, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
    )
    get_ct(ctypes.c_void_p(elem_ptr), ctypes.byref(ct_val))
    ct = int(ct_val.value)

    off_val = ctypes.c_int32(0)
    get_off = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
    )
    get_off(ctypes.c_void_p(elem_ptr), ctypes.byref(off_val))
    is_offscreen = bool(off_val.value)
    if is_offscreen and not include_offscreen:
        return None

    pwd_val = ctypes.c_int32(0)
    get_pwd = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_IS_PASSWORD, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
    )
    get_pwd(ctypes.c_void_p(elem_ptr), ctypes.byref(pwd_val))
    is_pwd_flag = bool(pwd_val.value)

    en_val = ctypes.c_int32(1)
    get_en = _com_vtable_fn(elem_ptr, VTABLE_ELEM_GET_CACHED_IS_ENABLED, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32))
    get_en(ctypes.c_void_p(elem_ptr), ctypes.byref(en_val))
    enabled = bool(en_val.value)

    foc_val = ctypes.c_int32(0)
    get_foc = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
    )
    get_foc(ctypes.c_void_p(elem_ptr), ctypes.byref(foc_val))
    focused = bool(foc_val.value)

    hwnd_val = ctypes.c_void_p(0)
    get_hwnd = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_NATIVE_WINDOW_HANDLE, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
    )
    get_hwnd(ctypes.c_void_p(elem_ptr), ctypes.byref(hwnd_val))
    native_hwnd = int(hwnd_val.value or 0)

    # 2. Strings (BSTRs freed immediately via SysFreeString)
    bstr_name = ctypes.c_void_p()
    get_name = _com_vtable_fn(elem_ptr, VTABLE_ELEM_GET_CACHED_NAME, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p))
    get_name(ctypes.c_void_p(elem_ptr), ctypes.byref(bstr_name))
    name = _read_and_free_bstr(bstr_name, oleaut32)

    bstr_aid = ctypes.c_void_p()
    get_aid = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_AUTOMATION_ID, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
    )
    get_aid(ctypes.c_void_p(elem_ptr), ctypes.byref(bstr_aid))
    auto_id = _read_and_free_bstr(bstr_aid, oleaut32)

    bstr_cls = ctypes.c_void_p()
    get_cls = _com_vtable_fn(
        elem_ptr, VTABLE_ELEM_GET_CACHED_CLASS_NAME, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
    )
    get_cls(ctypes.c_void_p(elem_ptr), ctypes.byref(bstr_cls))
    cls_name = _read_and_free_bstr(bstr_cls, oleaut32)

    # Avoid CachedHelpText on SysListView32 (known WinSDK instability)
    help_text = ""
    if cls_name.lower() != "syslistview32":
        bstr_help = ctypes.c_void_p()
        get_help = _com_vtable_fn(
            elem_ptr, VTABLE_ELEM_GET_CACHED_HELP_TEXT, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(get_help(ctypes.c_void_p(elem_ptr), ctypes.byref(bstr_help))) >= 0:
            help_text = _read_and_free_bstr(bstr_help, oleaut32)

    # 3. BoundingRectangle (prefer GetCachedBoundingRectangle slot 75, fallback VT_ARRAY|VT_R8 property 30001)
    rc = RECT()
    get_rc = _com_vtable_fn(elem_ptr, VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE, ctypes.c_int32, ctypes.POINTER(RECT))
    hr_rc = int(get_rc(ctypes.c_void_p(elem_ptr), ctypes.byref(rc)))
    if hr_rc >= 0 and rc.right > rc.left and rc.bottom > rc.top:
        b_left, b_top, b_right, b_bottom = float(rc.left), float(rc.top), float(rc.right), float(rc.bottom)
    else:
        ok_r, var_r = _read_cached_prop_variant(elem_ptr, UIA_BoundingRectanglePropertyId)
        try:
            extracted = _extract_rect_from_variant(var_r, oleaut32) if ok_r else None
        finally:
            _variant_clear(var_r, oleaut32)
        if extracted is None:
            if not include_offscreen:
                return None
            b_left = b_top = b_right = b_bottom = 0.0
        else:
            b_left, b_top, bw, bh = extracted
            b_right, b_bottom = b_left + bw, b_top + bh

    mapped = screen_rect_to_frame(
        b_left,
        b_top,
        b_right,
        b_bottom,
        frame_w,
        frame_h,
        display_rect,
        drop_outside=not include_offscreen,
    )
    if mapped is None:
        if not include_offscreen:
            return None
        fx = fy = fw_i = fh_i = 0
    else:
        fx, fy, fw_i, fh_i = mapped

    # 4. Cached IsDialog, ToggleState, ExpandCollapseState
    elem_in_popup = in_popup
    ok_dlg, var_dlg = _read_cached_prop_variant(elem_ptr, UIA_IsDialogPropertyId)
    try:
        if ok_dlg and var_dlg.vt == VT_BOOL and var_dlg.val.iVal != 0:
            elem_in_popup = True
    finally:
        _variant_clear(var_dlg, oleaut32)

    toggle_state: str | None = None
    ok_tog, var_tog = _read_cached_prop_variant(elem_ptr, UIA_ToggleToggleStatePropertyId)
    try:
        if ok_tog and var_tog.vt == VT_I4:
            toggle_state = _TOGGLE_STATE_LABELS.get(int(var_tog.val.lVal))
    finally:
        _variant_clear(var_tog, oleaut32)

    expand_state: int | None = None
    ok_exp, var_exp = _read_cached_prop_variant(elem_ptr, UIA_ExpandCollapseStatePropertyId)
    try:
        if ok_exp and var_exp.vt == VT_I4:
            expand_state = int(var_exp.val.lVal)
    finally:
        _variant_clear(var_exp, oleaut32)

    # 5. Defense-in-depth sensitivity check BEFORE reading Value!
    role = CONTROL_TYPE_ROLES.get(ct, "element")
    sensitive = is_sensitive_element(
        is_password=is_pwd_flag,
        control_type=ct,
        role=role,
        name=name,
        automation_id=auto_id,
        help_text=help_text,
        hwnd=native_hwnd,
    )

    value = ""
    if not sensitive and allow_value_read and ct in (UIA_EditControlTypeId, UIA_ComboBoxControlTypeId):
        ok_v, var_v = _read_current_prop_variant(elem_ptr, UIA_ValueValuePropertyId)
        try:
            if ok_v and var_v.vt == VT_BSTR and var_v.val.pVal:
                value = ctypes.wstring_at(int(var_v.val.pVal))
        finally:
            _variant_clear(var_v, oleaut32)

    return sanitize_uia_element(
        {
            "control_type": ct,
            "role": role,
            "title": name,
            "label": name,
            "value": value,
            "id": auto_id,
            "help_text": help_text,
            "hwnd": native_hwnd,
            "x": fx,
            "y": fy,
            "w": fw_i,
            "h": fh_i,
            "enabled": enabled,
            "focused": focused,
            "is_password": sensitive,
            "in_popup": elem_in_popup,
            "toggle_state": toggle_state,
            "is_offscreen": is_offscreen,
            "expand_collapse_state": expand_state,
        }
    )


def _build_cache_request(uia_ptr: int) -> int:
    """Create and populate an `IUIAutomationCacheRequest` with `TreeScope_Element` (no ValueValue)."""
    cr_p = ctypes.c_void_p()
    create_cr = _com_vtable_fn(
        uia_ptr, VTABLE_UIA_CREATE_CACHE_REQUEST, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
    )
    if int(create_cr(ctypes.c_void_p(uia_ptr), ctypes.byref(cr_p))) < 0 or not cr_p.value:
        return 0
    cr = int(cr_p.value)
    add_prop = _com_vtable_fn(cr, VTABLE_CACHE_ADD_PROPERTY, ctypes.c_int32, ctypes.c_int32)
    for prop_id in (
        UIA_BoundingRectanglePropertyId,
        UIA_ProcessIdPropertyId,
        UIA_ControlTypePropertyId,
        UIA_NamePropertyId,
        UIA_HasKeyboardFocusPropertyId,
        UIA_IsEnabledPropertyId,
        UIA_AutomationIdPropertyId,
        UIA_ClassNamePropertyId,
        UIA_HelpTextPropertyId,
        UIA_IsPasswordPropertyId,
        UIA_NativeWindowHandlePropertyId,
        UIA_IsOffscreenPropertyId,
        UIA_ExpandCollapseStatePropertyId,
        UIA_ToggleToggleStatePropertyId,
        UIA_IsDialogPropertyId,
    ):
        add_prop(ctypes.c_void_p(cr), prop_id)
    put_scope = _com_vtable_fn(cr, VTABLE_CACHE_PUT_TREE_SCOPE, ctypes.c_int32, ctypes.c_int32)
    # CRITICAL: TreeScope_Element (1) caches properties on each matched node only;
    # TreeScope_Subtree causes O(N^2) subtree caching inside FindAllBuildCache(TreeScope_Descendants).
    put_scope(ctypes.c_void_p(cr), TreeScope_Element)
    return cr


def _uia_scan_hwnds_in_worker(
    session: _ComSession | None,
    hwnd_specs: list[tuple[int, bool]],
    *,
    frame_w: int,
    frame_h: int,
    display_rect: tuple[int, int, int, int] | None,
    include_offscreen: bool = False,
    max_raw: int = 350,
    read_selected_text: bool = True,
) -> tuple[list[dict[str, Any]], str]:
    """Run batched `FindAllBuildCache` across `(hwnd, in_popup)` pairs on the MTA worker."""
    if session is None or not session.uia_ptr:
        return ([], "")

    uia = session.uia_ptr
    oleaut32 = session.oleaut32
    cr = 0
    cond = 0
    results: list[dict[str, Any]] = []
    selected_text = ""

    try:
        cr = _build_cache_request(uia)
        if not cr:
            return ([], "")

        cond_p = ctypes.c_void_p()
        create_true = _com_vtable_fn(
            uia, VTABLE_UIA_CREATE_TRUE_CONDITION, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(create_true(ctypes.c_void_p(uia), ctypes.byref(cond_p))) < 0 or not cond_p.value:
            return ([], "")
        cond = int(cond_p.value)

        elem_from_hwnd = _com_vtable_fn(
            uia, VTABLE_UIA_ELEMENT_FROM_HANDLE, ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )

        value_reads = 0
        for hwnd, in_popup in hwnd_specs:
            if not hwnd or len(results) >= max_raw:
                continue
            root_p = ctypes.c_void_p()
            arr_p = ctypes.c_void_p()
            try:
                hr_root = int(elem_from_hwnd(ctypes.c_void_p(uia), ctypes.c_void_p(hwnd), ctypes.byref(root_p)))
                if hr_root < 0 or not root_p.value:
                    continue
                root = int(root_p.value)
                find_all = _com_vtable_fn(
                    root,
                    VTABLE_ELEM_FIND_ALL_BUILD_CACHE,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.c_void_p,
                    ctypes.c_void_p,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                hr_find = int(
                    find_all(
                        ctypes.c_void_p(root),
                        TreeScope_Descendants,
                        ctypes.c_void_p(cond),
                        ctypes.c_void_p(cr),
                        ctypes.byref(arr_p),
                    )
                )
                if hr_find < 0 or not arr_p.value:
                    continue
                arr = int(arr_p.value)
                length = ctypes.c_int32(0)
                get_len = _com_vtable_fn(
                    arr, VTABLE_ELEM_ARRAY_GET_LENGTH, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
                )
                if int(get_len(ctypes.c_void_p(arr), ctypes.byref(length))) < 0 or length.value <= 0:
                    continue
                get_el = _com_vtable_fn(
                    arr,
                    VTABLE_ELEM_ARRAY_GET_ELEMENT,
                    ctypes.c_int32,
                    ctypes.c_int32,
                    ctypes.POINTER(ctypes.c_void_p),
                )
                # Scan past browser/Electron chrome wrappers (up to 3,500 raw nodes) and cap on accepted elements.
                raw_limit = min(int(length.value), max(max_raw, 3500))
                dialog_rects: list[tuple[int, int, int, int]] = []
                for idx in range(raw_limit):
                    if len(results) >= max_raw:
                        break
                    el_p = ctypes.c_void_p()
                    try:
                        if int(get_el(ctypes.c_void_p(arr), idx, ctypes.byref(el_p))) < 0 or not el_p.value:
                            continue
                        allow_val = value_reads < 24
                        item = _read_cached_element_dict(
                            int(el_p.value),
                            oleaut32,
                            in_popup=in_popup,
                            frame_w=frame_w,
                            frame_h=frame_h,
                            display_rect=display_rect,
                            include_offscreen=include_offscreen,
                            allow_value_read=allow_val,
                        )
                        if item is not None:
                            if not item.get("is_password") and item["role"] in ("edit", "combobox"):
                                value_reads += 1
                            if item.get("in_popup") and not in_popup and item["w"] > 0 and item["h"] > 0:
                                dialog_rects.append(
                                    (item["x"], item["y"], item["x"] + item["w"], item["y"] + item["h"])
                                )
                            elif not item.get("in_popup") and dialog_rects and item["w"] > 0 and item["h"] > 0:
                                cx = item["x"] + item["w"] // 2
                                cy = item["y"] + item["h"] // 2
                                if any(dx0 <= cx <= dx1 and dy0 <= cy <= dy1 for dx0, dy0, dx1, dy1 in dialog_rects):
                                    item["in_popup"] = True
                            results.append(item)
                    finally:
                        _com_release(el_p)
            finally:
                _com_release(arr_p)
                _com_release(root_p)

        # Read selected text from focused element (strictly skipping sensitive/password controls!)
        if read_selected_text:
            foc_p = ctypes.c_void_p()
            try:
                get_foc = _com_vtable_fn(
                    uia, VTABLE_UIA_GET_FOCUSED_ELEMENT, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
                )
                if int(get_foc(ctypes.c_void_p(uia), ctypes.byref(foc_p))) >= 0 and foc_p.value:
                    fp = int(foc_p.value)
                    pwd_c = ctypes.c_int32(0)
                    get_cpwd = _com_vtable_fn(
                        fp, VTABLE_ELEM_GET_CURRENT_IS_PASSWORD, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
                    )
                    get_cpwd(ctypes.c_void_p(fp), ctypes.byref(pwd_c))

                    ct_c = ctypes.c_int32(0)
                    get_cct = _com_vtable_fn(
                        fp, VTABLE_ELEM_GET_CURRENT_CONTROL_TYPE, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32)
                    )
                    get_cct(ctypes.c_void_p(fp), ctypes.byref(ct_c))

                    b_nm = ctypes.c_void_p()
                    b_aid = ctypes.c_void_p()
                    b_help = ctypes.c_void_p()
                    foc_name = ""
                    foc_aid = ""
                    foc_help = ""
                    try:
                        get_cnm = _com_vtable_fn(
                            fp, VTABLE_ELEM_GET_CURRENT_NAME, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
                        )
                        hr_nm = int(get_cnm(ctypes.c_void_p(fp), ctypes.byref(b_nm)))

                        get_caid = _com_vtable_fn(
                            fp, VTABLE_ELEM_GET_CURRENT_AUTOMATION_ID, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
                        )
                        hr_aid = int(get_caid(ctypes.c_void_p(fp), ctypes.byref(b_aid)))

                        get_chelp = _com_vtable_fn(
                            fp, VTABLE_ELEM_GET_CURRENT_HELP_TEXT, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
                        )
                        hr_help = int(get_chelp(ctypes.c_void_p(fp), ctypes.byref(b_help)))

                        foc_name = _read_bstr(b_nm, oleaut32) if hr_nm >= 0 else ""
                        foc_aid = _read_bstr(b_aid, oleaut32) if hr_aid >= 0 else ""
                        foc_help = _read_bstr(b_help, oleaut32) if hr_help >= 0 else ""
                    finally:
                        for b_ptr in (b_nm, b_aid, b_help):
                            if b_ptr.value:
                                try:
                                    oleaut32.SysFreeString(b_ptr)
                                except Exception:
                                    pass

                    h_c = ctypes.c_void_p(0)
                    get_ch = _com_vtable_fn(
                        fp,
                        VTABLE_ELEM_GET_CURRENT_NATIVE_WINDOW_HANDLE,
                        ctypes.c_int32,
                        ctypes.POINTER(ctypes.c_void_p),
                    )
                    get_ch(ctypes.c_void_p(fp), ctypes.byref(h_c))

                    if not is_sensitive_element(
                        is_password=bool(pwd_c.value),
                        control_type=int(ct_c.value),
                        role=CONTROL_TYPE_ROLES.get(int(ct_c.value), ""),
                        name=foc_name,
                        automation_id=foc_aid,
                        help_text=foc_help,
                        hwnd=int(h_c.value or 0),
                    ):
                        selected_text = uia_get_selected_text(
                            fp, oleaut32, max_len=MAX_SELECTED_TEXT_CHARS, is_password=False
                        )
            except Exception:
                selected_text = ""
            finally:
                _com_release(foc_p)

        return (results, selected_text)
    finally:
        _com_release(cond)
        _com_release(cr)


# ===========================================================================
# 8. MSAA (`oleacc.dll`) Fallback
# ===========================================================================


def _read_msaa_node(
    acc_ptr: int,
    child_id: int,
    oleaut32: Any,
    *,
    hwnd: int,
    in_popup: bool,
    frame_w: int,
    frame_h: int,
    display_rect: tuple[int, int, int, int] | None,
) -> dict[str, Any] | None:
    """Read a single MSAA `IAccessible` node with `STATE_SYSTEM_PROTECTED` hard-masking."""
    var_child = _make_variant_i4(child_id)

    # State first (skip invisible/offscreen; check STATE_SYSTEM_PROTECTED before reading Value!)
    v_state = VARIANT()
    state_flags = 0
    try:
        get_state = _com_vtable_fn(acc_ptr, VTABLE_ACC_GET_STATE, ctypes.c_int32, VARIANT, ctypes.POINTER(VARIANT))
        if int(get_state(ctypes.c_void_p(acc_ptr), var_child, ctypes.byref(v_state))) >= 0 and v_state.vt == VT_I4:
            state_flags = int(v_state.val.lVal)
    finally:
        _variant_clear(v_state, oleaut32)

    if state_flags & (STATE_SYSTEM_INVISIBLE | STATE_SYSTEM_OFFSCREEN):
        return None

    # Role
    v_role = VARIANT()
    role_id = 0
    try:
        get_role = _com_vtable_fn(acc_ptr, VTABLE_ACC_GET_ROLE, ctypes.c_int32, VARIANT, ctypes.POINTER(VARIANT))
        if int(get_role(ctypes.c_void_p(acc_ptr), var_child, ctypes.byref(v_role))) >= 0 and v_role.vt == VT_I4:
            role_id = int(v_role.val.lVal)
    finally:
        _variant_clear(v_role, oleaut32)
    role = MSAA_ROLE_NAMES.get(role_id, "element")

    # Name & Help
    b_name = ctypes.c_void_p()
    get_name = _com_vtable_fn(acc_ptr, VTABLE_ACC_GET_NAME, ctypes.c_int32, VARIANT, ctypes.POINTER(ctypes.c_void_p))
    get_name(ctypes.c_void_p(acc_ptr), var_child, ctypes.byref(b_name))
    name = _read_and_free_bstr(b_name, oleaut32)

    b_help = ctypes.c_void_p()
    get_help = _com_vtable_fn(acc_ptr, VTABLE_ACC_GET_HELP, ctypes.c_int32, VARIANT, ctypes.POINTER(ctypes.c_void_p))
    get_help(ctypes.c_void_p(acc_ptr), var_child, ctypes.byref(b_help))
    help_text = _read_and_free_bstr(b_help, oleaut32)

    # Location
    lx = ctypes.c_int32(0)
    ly = ctypes.c_int32(0)
    lw = ctypes.c_int32(0)
    lh = ctypes.c_int32(0)
    acc_loc = _com_vtable_fn(
        acc_ptr,
        VTABLE_ACC_LOCATION,
        ctypes.c_int32,
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        ctypes.POINTER(ctypes.c_int32),
        VARIANT,
    )
    if (
        int(
            acc_loc(
                ctypes.c_void_p(acc_ptr),
                ctypes.byref(lx),
                ctypes.byref(ly),
                ctypes.byref(lw),
                ctypes.byref(lh),
                var_child,
            )
        )
        < 0
    ):
        return None
    mapped = screen_rect_to_frame(
        float(lx.value),
        float(ly.value),
        float(lx.value + lw.value),
        float(ly.value + lh.value),
        frame_w,
        frame_h,
        display_rect,
        drop_outside=True,
    )
    if mapped is None:
        return None
    fx, fy, fw_i, fh_i = mapped

    # Password check BEFORE calling get_accValue!
    sensitive = is_sensitive_element(
        is_password=False,
        role=role,
        name=name,
        help_text=help_text,
        hwnd=hwnd if child_id == CHILDID_SELF else 0,
        msaa_state=state_flags,
    )

    value = ""
    if not sensitive and role in ("edit", "combobox", "link", "slider"):
        b_val = ctypes.c_void_p()
        get_val = _com_vtable_fn(
            acc_ptr, VTABLE_ACC_GET_VALUE, ctypes.c_int32, VARIANT, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(get_val(ctypes.c_void_p(acc_ptr), var_child, ctypes.byref(b_val))) >= 0:
            value = _read_and_free_bstr(b_val, oleaut32)

    toggle_state: str | None = None
    if role in ("checkbox", "radiobutton"):
        if state_flags & STATE_SYSTEM_MIXED:
            toggle_state = "indeterminate"
        elif state_flags & STATE_SYSTEM_CHECKED:
            toggle_state = "on"
        else:
            toggle_state = "off"

    return sanitize_uia_element(
        {
            "role": role,
            "title": name,
            "label": name,
            "value": value,
            "id": "",
            "help_text": help_text,
            "x": fx,
            "y": fy,
            "w": fw_i,
            "h": fh_i,
            "enabled": not bool(state_flags & STATE_SYSTEM_UNAVAILABLE),
            "focused": bool(state_flags & STATE_SYSTEM_FOCUSED),
            "is_password": sensitive,
            "in_popup": in_popup or (role == "dialog"),
            "toggle_state": toggle_state,
            "msaa_state": state_flags,
        }
    )


def msaa_query_window(
    hwnd: int,
    *,
    frame_w: int = 1280,
    frame_h: int = 720,
    display_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
    in_popup: bool = False,
    max_depth: int = 4,
    max_nodes: int = 250,
    oleacc: Any = None,
    oleaut32: Any = None,
) -> list[dict[str, Any]]:
    """Query a window's accessible elements via MSAA (`oleacc.dll`) with strict cleanup.

    Automatically masks `STATE_SYSTEM_PROTECTED` and sensitive fields, and frees
    all `BSTR`, `VARIANT`, and `IAccessible` pointers in `finally:`.
    """
    if not hwnd:
        return []
    if oleacc is None or oleaut32 is None:
        if not IS_WIN:
            return []
        api = _apis()
        oleacc = oleacc or api.oleacc
        oleaut32 = oleaut32 or api.oleaut32
    if oleacc is None or oleaut32 is None:
        return []

    root_p = ctypes.c_void_p()
    hr = int(
        oleacc.AccessibleObjectFromWindow(
            hwnd,
            OBJID_CLIENT,
            ctypes.byref(IID_IAccessible),
            ctypes.byref(root_p),
        )
    )
    if hr < 0 or not root_p.value:
        return []

    collected: list[dict[str, Any]] = []
    visited_nodes = 0

    def _walk(acc_ptr: int, depth: int) -> None:
        nonlocal visited_nodes
        if visited_nodes >= max_nodes or depth > max_depth:
            return
        visited_nodes += 1
        node = _read_msaa_node(
            acc_ptr,
            CHILDID_SELF,
            oleaut32,
            hwnd=hwnd,
            in_popup=in_popup,
            frame_w=frame_w,
            frame_h=frame_h,
            display_rect=display_rect,
        )
        if node is not None and (node["role"] in INTERACTIVE_ROLES or node["title"]):
            collected.append(node)

        if depth >= max_depth or visited_nodes >= max_nodes:
            return

        count = ctypes.c_int32(0)
        get_cc = _com_vtable_fn(acc_ptr, VTABLE_ACC_GET_CHILD_COUNT, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32))
        if int(get_cc(ctypes.c_void_p(acc_ptr), ctypes.byref(count))) < 0 or count.value <= 0:
            return
        n_fetch = min(int(count.value), max(1, max_nodes - visited_nodes), 64)
        children_arr = (VARIANT * n_fetch)()
        obtained = ctypes.c_int32(0)
        try:
            hr_c = int(
                oleacc.AccessibleChildren(
                    ctypes.c_void_p(acc_ptr),
                    0,
                    n_fetch,
                    children_arr,
                    ctypes.byref(obtained),
                )
            )
            if hr_c < 0:
                return
            for i in range(min(int(obtained.value), n_fetch)):
                if visited_nodes >= max_nodes:
                    break
                cv = children_arr[i]
                if cv.vt == VT_I4:
                    visited_nodes += 1
                    child_node = _read_msaa_node(
                        acc_ptr,
                        int(cv.val.lVal),
                        oleaut32,
                        hwnd=hwnd,
                        in_popup=in_popup,
                        frame_w=frame_w,
                        frame_h=frame_h,
                        display_rect=display_rect,
                    )
                    if child_node is not None:
                        collected.append(child_node)
                elif cv.vt in (VT_DISPATCH, VT_UNKNOWN) and cv.val.pVal:
                    child_acc = _com_query_interface(int(cv.val.pVal), IID_IAccessible)
                    if child_acc:
                        try:
                            _walk(child_acc, depth + 1)
                        finally:
                            _com_release(child_acc)
        finally:
            for i in range(n_fetch):
                _variant_clear(children_arr[i], oleaut32)

    try:
        _walk(int(root_p.value), 0)
    finally:
        _com_release(root_p)

    return rank_and_cap_elements(collected, max_elements=max_elements)


_MSAA_ORPHANS_LOCK = threading.Lock()
_MSAA_ORPHANS: list[threading.Thread] = []


def _msaa_query_guarded(
    hwnd: int,
    *,
    frame_w: int = 1280,
    frame_h: int = 720,
    display_rect: tuple[int, int, int, int] | None = None,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
    in_popup: bool = False,
    max_depth: int = 4,
    max_nodes: int = 250,
    timeout_s: float = MSAA_TIMEOUT_S,
    oleacc: Any = None,
    oleaut32: Any = None,
    ole32: Any = None,
    query_fn: Callable[..., list[dict[str, Any]]] | None = None,
) -> list[dict[str, Any]]:
    """Run `msaa_query_window` on a COM STA-initialized worker thread with a hard watchdog.

    Initializes COM on the dedicated worker thread via
    `ole32!CoInitializeEx(None, COINIT_APARTMENTTHREADED=2)` and balances it
    with `CoUninitialize()` in `finally:` when `hr in (S_OK, S_FALSE)`.
    Returns `[]` cleanly on timeout (default `1.0s`), COM init failure, or
    orphan-thread cap exhaustion without ever blocking the caller thread.
    """
    if not hwnd:
        return []

    eff_timeout = max(0.01, float(timeout_s))
    with _MSAA_ORPHANS_LOCK:
        _MSAA_ORPHANS[:] = [t for t in _MSAA_ORPHANS if t.is_alive()]
        if len(_MSAA_ORPHANS) >= MAX_ORPHAN_THREADS:
            return []

    eff_ole32 = ole32
    if eff_ole32 is None and IS_WIN:
        try:
            eff_ole32 = _apis().ole32
        except Exception:
            eff_ole32 = None

    fn = query_fn if query_fn is not None else msaa_query_window
    fut: concurrent.futures.Future[list[dict[str, Any]]] = concurrent.futures.Future()

    def _run() -> None:
        should_uninit = False
        result: list[dict[str, Any]] = []
        try:
            if eff_ole32 is not None:
                hr_init = int(eff_ole32.CoInitializeEx(None, COINIT_APARTMENTTHREADED))
                should_uninit = hr_init in (S_OK, S_FALSE)
                if hr_init < 0 and (hr_init & 0xFFFFFFFF) != (RPC_E_CHANGED_MODE & 0xFFFFFFFF):
                    return
            result = fn(
                hwnd,
                frame_w=frame_w,
                frame_h=frame_h,
                display_rect=display_rect,
                max_elements=max_elements,
                in_popup=in_popup,
                max_depth=max_depth,
                max_nodes=max_nodes,
                oleacc=oleacc,
                oleaut32=oleaut32,
            )
        except Exception:
            result = []
        finally:
            if should_uninit and eff_ole32 is not None:
                try:
                    eff_ole32.CoUninitialize()
                except Exception:
                    pass
            if not fut.done():
                fut.set_result(result)

    t = threading.Thread(target=_run, name="simmy-msaa-sta", daemon=True)
    t.start()
    try:
        return fut.result(timeout=eff_timeout)
    except concurrent.futures.TimeoutError:
        fut.cancel()
        if t.is_alive():
            with _MSAA_ORPHANS_LOCK:
                _MSAA_ORPHANS[:] = [ot for ot in _MSAA_ORPHANS if ot.is_alive()]
                if t not in _MSAA_ORPHANS:
                    _MSAA_ORPHANS.append(t)
        return []


# ===========================================================================
# 9. Full-Window `find_elements` with `ScrollIntoView`
# ===========================================================================

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_EXPAND_HINT_RE = re.compile(
    r"(?i)\b(?:show\s+more|load\s+more|load\s+all|see\s+more|view\s+more|view\s+all|"
    r"expand\s+all|more\s+options|more\s+results|see\s+all|show\s+all)\b"
)
_BROWSER_CHROME_ROLES: frozenset[str] = frozenset({"tabitem", "tab", "toolbar", "titlebar", "menubar"})
_BROWSER_CHROME_HINT_RE = re.compile(
    r"(?i)(?:address\s+and\s+search\s+bar|address\s+bar|omnibox|urlbar|search\s+or\s+enter\s+address|"
    r"\bnew\s+tab\b|\bclose\s+tab\b|\btab\s+search\b|\breload\b|\bbookmarks?\b|\bextensions?\b)"
)


def _is_browser_chrome_element(el: dict[str, Any]) -> bool:
    if el.get("in_browser_chrome"):
        return True
    role = str(el.get("role") or "").lower()
    if role in _BROWSER_CHROME_ROLES:
        return True
    combined = f"{el.get('title', '')} {el.get('label', '')} {el.get('id', '')}"
    if _BROWSER_CHROME_HINT_RE.search(combined):
        return True
    return False


def _score_element_match(el: dict[str, Any], query_low: str, q_tokens: list[str]) -> float:
    """Score how well a sanitized element matches `query_low`/`q_tokens` (0.0 = no match)."""
    name = (el.get("title") or el.get("label") or "").lower()
    auto_id = (el.get("id") or "").lower()
    # Security invariant: NEVER search password values!
    value = "" if el.get("is_password") else (el.get("value") or "").lower()

    haystack = f"{name} {value} {auto_id}".strip()
    if not haystack:
        return 0.0

    score = 0.0
    if name == query_low:
        score += 100.0
    elif query_low in name:
        score += 65.0
    elif value and query_low in value:
        score += 42.0
    elif auto_id and query_low in auto_id:
        score += 38.0

    if q_tokens:
        el_tokens = set(_TOKEN_RE.findall(haystack))
        name_tokens = set(_TOKEN_RE.findall(name))
        matched = sum(1 for t in q_tokens if t in el_tokens or any(t in et for et in el_tokens))
        if matched == 0 and score == 0.0:
            return 0.0
        ratio = matched / float(len(q_tokens))
        score += 40.0 * ratio
        if matched == len(q_tokens):
            score += 25.0
        name_matched = sum(1 for t in q_tokens if t in name_tokens)
        score += 15.0 * (name_matched / float(len(q_tokens)))
    elif score == 0.0:
        return 0.0

    if el.get("role") in INTERACTIVE_ROLES:
        score += 8.0
    if not el.get("is_offscreen"):
        score += 4.0
    if _is_browser_chrome_element(el):
        score -= 55.0

    return max(0.1, score)


def _find_and_scroll_in_worker(
    session: _ComSession | None,
    hwnd: int,
    query_low: str,
    q_tokens: list[str],
    *,
    scroll_into_view: bool,
    frame_w: int,
    frame_h: int,
    display_rect: tuple[int, int, int, int] | None,
    max_raw: int = 500,
    max_value_reads: int = MAX_FIND_VALUE_READS,
) -> tuple[list[dict[str, Any]], bool, dict[str, Any] | None]:
    """Full-window UIA scan (including offscreen) + optional live `ScrollIntoView` on top match."""
    if session is None or not session.uia_ptr or not hwnd:
        return ([], False, None)

    uia = session.uia_ptr
    oleaut32 = session.oleaut32
    cr = 0
    cond = 0
    root_p = ctypes.c_void_p()
    arr_p = ctypes.c_void_p()
    live_ptrs: list[int] = []
    items: list[tuple[dict[str, Any], int]] = []

    try:
        cr = _build_cache_request(uia)
        if not cr:
            return ([], False, None)
        cond_p = ctypes.c_void_p()
        create_true = _com_vtable_fn(
            uia, VTABLE_UIA_CREATE_TRUE_CONDITION, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )
        if int(create_true(ctypes.c_void_p(uia), ctypes.byref(cond_p))) < 0 or not cond_p.value:
            return ([], False, None)
        cond = int(cond_p.value)

        elem_from_hwnd = _com_vtable_fn(
            uia, VTABLE_UIA_ELEMENT_FROM_HANDLE, ctypes.c_int32, ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)
        )
        if (
            int(elem_from_hwnd(ctypes.c_void_p(uia), ctypes.c_void_p(hwnd), ctypes.byref(root_p))) < 0
            or not root_p.value
        ):
            return ([], False, None)
        root = int(root_p.value)

        find_all = _com_vtable_fn(
            root,
            VTABLE_ELEM_FIND_ALL_BUILD_CACHE,
            ctypes.c_int32,
            ctypes.c_int32,
            ctypes.c_void_p,
            ctypes.c_void_p,
            ctypes.POINTER(ctypes.c_void_p),
        )
        if (
            int(
                find_all(
                    ctypes.c_void_p(root),
                    TreeScope_Descendants,
                    ctypes.c_void_p(cond),
                    ctypes.c_void_p(cr),
                    ctypes.byref(arr_p),
                )
            )
            < 0
            or not arr_p.value
        ):
            return ([], False, None)

        arr = int(arr_p.value)
        length = ctypes.c_int32(0)
        get_len = _com_vtable_fn(arr, VTABLE_ELEM_ARRAY_GET_LENGTH, ctypes.c_int32, ctypes.POINTER(ctypes.c_int32))
        if int(get_len(ctypes.c_void_p(arr), ctypes.byref(length))) < 0:
            return ([], False, None)
        get_el = _com_vtable_fn(
            arr, VTABLE_ELEM_ARRAY_GET_ELEMENT, ctypes.c_int32, ctypes.c_int32, ctypes.POINTER(ctypes.c_void_p)
        )

        value_reads = 0
        val_cap = max(0, int(max_value_reads))
        # Scan up to 4,000 raw nodes so Chrome webpage links and VS Code editor/tree items are reached.
        n_items = min(int(length.value), max(max_raw, 4000))
        for idx in range(n_items):
            if len(items) >= max_raw:
                break
            el_p = ctypes.c_void_p()
            if int(get_el(ctypes.c_void_p(arr), idx, ctypes.byref(el_p))) < 0 or not el_p.value:
                continue
            ptr_val = int(el_p.value)
            live_ptrs.append(ptr_val)
            allow_val = value_reads < val_cap
            el_dict = _read_cached_element_dict(
                ptr_val,
                oleaut32,
                in_popup=False,
                frame_w=frame_w,
                frame_h=frame_h,
                display_rect=display_rect,
                include_offscreen=True,
                allow_value_read=allow_val,
            )
            if el_dict is not None:
                if allow_val and not el_dict.get("is_password") and el_dict["role"] in ("edit", "combobox"):
                    value_reads += 1
                items.append((el_dict, ptr_val))

        scrolled = False
        scrolled_target: dict[str, Any] | None = None
        if scroll_into_view and query_low:
            best_score = 0.0
            best_pair: tuple[dict[str, Any], int] | None = None
            for el_dict, ptr_val in items:
                sc = _score_element_match(el_dict, query_low, q_tokens)
                if sc > best_score:
                    best_score = sc
                    best_pair = (el_dict, ptr_val)
            if best_pair is not None and best_pair[0].get("is_offscreen"):
                if uia_scroll_into_view(best_pair[1]):
                    scrolled = True
                    scrolled_target = best_pair[0]

        return ([d for d, _ in items], scrolled, scrolled_target)
    finally:
        for p in live_ptrs:
            _com_release(p)
        _com_release(arr_p)
        _com_release(root_p)
        _com_release(cond)
        _com_release(cr)


def find_elements(
    hwnd: int,
    text: str,
    *,
    scroll_into_view: bool = True,
    limit: int = 12,
    elements_override: list[dict[str, Any]] | None = None,
    scroll_fn: Callable[[dict[str, Any]], bool] | None = None,
    frame_w: int = 1280,
    frame_h: int = 720,
    display_rect: tuple[int, int, int, int] | None = None,
    worker: UIAWorker | None = None,
) -> dict[str, Any]:
    """Search ALL elements in `hwnd` (including `IsOffscreen == True`) by word overlap.

    - Prioritizes page content over browser chrome (tabs/address bar/toolbar).
    - Never searches or exposes password values.
    - Reports collapsed sections (`ExpandCollapseState == 0`) and `"Show more"` / `"Load all"` hints.
    - Invokes `ScrollIntoView` (pattern 10017) on the top offscreen match when enabled.
    """
    query = _clean_text(text, 200)
    query_low = query.lower()
    q_tokens = _TOKEN_RE.findall(query_low)
    cap = max(1, min(int(limit), MAX_PROTOCOL_ELEMENTS))

    scrolled = False
    scrolled_target: dict[str, Any] | None = None

    if elements_override is not None:
        all_elements = [sanitize_uia_element(e) for e in elements_override]
    elif IS_WIN and hwnd:
        w = worker or get_uia_worker()
        try:
            all_elements, scrolled, scrolled_target = w.submit(
                _find_and_scroll_in_worker,
                hwnd,
                query_low,
                q_tokens,
                scroll_into_view=scroll_into_view,
                frame_w=frame_w,
                frame_h=frame_h,
                display_rect=display_rect,
            )
        except (UIATimeoutError, UIACircuitOpenError, Exception):
            all_elements = []
    else:
        all_elements = []

    scored: list[tuple[float, int, dict[str, Any]]] = []
    collapsed_sections: list[dict[str, Any]] = []
    expand_hints: list[dict[str, Any]] = []

    for idx, el in enumerate(all_elements):
        if el.get("expand_collapse_state") == ExpandCollapseState_Collapsed:
            collapsed_sections.append(
                {
                    "role": el["role"],
                    "title": el["title"],
                    "id": el["id"],
                    "x": el["x"],
                    "y": el["y"],
                    "w": el["w"],
                    "h": el["h"],
                }
            )
        if el["title"] and _EXPAND_HINT_RE.search(el["title"]):
            expand_hints.append(
                {
                    "role": el["role"],
                    "title": el["title"],
                    "x": el["x"],
                    "y": el["y"],
                    "w": el["w"],
                    "h": el["h"],
                    "is_offscreen": bool(el.get("is_offscreen", False)),
                }
            )
        if query_low:
            sc = _score_element_match(el, query_low, q_tokens)
            if sc > 0.0:
                scored.append((sc, -idx, el))

    scored.sort(key=lambda item: (item[0], item[1]), reverse=True)
    matches = [item[2] for item in scored]

    if scroll_into_view and not scrolled and matches and matches[0].get("is_offscreen"):
        if scroll_fn is not None:
            try:
                if scroll_fn(matches[0]):
                    scrolled = True
                    scrolled_target = matches[0]
            except Exception:
                scrolled = False

    return {
        "query": query,
        "hwnd": int(hwnd),
        "matches": matches[:cap],
        "total_matches": len(matches),
        "offscreen_matches": sum(1 for m in matches if m.get("is_offscreen")),
        "scrolled": scrolled,
        "scrolled_target": scrolled_target,
        "collapsed_sections": collapsed_sections[:12],
        "expand_hints": expand_hints[:8],
    }


# ===========================================================================
# 10. Window Context Extraction & Compact <= 380-Token Prompt Formatter
# ===========================================================================

_ADDRESS_BAR_HINT_RE = re.compile(
    r"(?i)(?:address\s+and\s+search\s+bar|address\s+bar|search\s+or\s+enter\s+(?:web\s+)?address|"
    r"search\s+with\s+.*\s+or\s+enter\s+address|omnibox|urlbar|location\s*bar|web\s+address)"
)
_URL_SCHEME_RE = re.compile(r"^(?:https?://|about:|chrome://|edge://|brave://|file://|localhost(?::\d+)?(?:/|$))", re.I)
_DOMAIN_LIKE_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z]{2,})+(?::\d+)?(?:/[^\s]*)?$", re.I)
_WIN_PATH_RE = re.compile(r"^(?:[A-Za-z]:\\|\\\\[^\\\s]+\\)")


def _looks_like_url(raw: str) -> bool:
    s = (raw or "").strip()
    if not s or len(s) > 2000 or any(ch.isspace() for ch in s):
        return False
    return bool(_URL_SCHEME_RE.match(s) or _DOMAIN_LIKE_RE.match(s))


def extract_window_context(
    hwnd: int,
    elements: list[dict[str, Any]],
    *,
    app_name: str = "",
    title: str = "",
    selected_text: str | None = None,
    window_class: str = "",
) -> dict[str, Any]:
    """Extract compact high-signal context (`url`, `explorer_dir`, `selected_text`, counts)."""
    safe_elements = [sanitize_uia_element(e) for e in elements]
    app = _clean_text(app_name, 80)
    win_title = _clean_text(title, 200)
    cls_low = (window_class or "").strip().lower()
    is_browser = app.lower() in BROWSER_STEMS
    is_explorer = (cls_low in EXPLORER_FOLDER_CLASSES) or (app.lower() in ("explorer", "file explorer"))

    url = ""
    explorer_dir = ""
    focused_is_password = False

    for el in safe_elements:
        if el.get("focused") and el.get("is_password"):
            focused_is_password = True

        # Browser address bar URL extraction (strictly skip passwords & non-URLs)
        if not url and not el.get("is_password") and el["role"] in ("edit", "combobox"):
            hint_str = f"{el['title']} {el['label']} {el['id']}"
            val = el.get("value", "").strip()
            if val and _looks_like_url(val):
                if _ADDRESS_BAR_HINT_RE.search(hint_str) or (is_browser and el["y"] < 140):
                    url = val[:300]

        # File Explorer address toolbar path extraction
        if not explorer_dir and not el.get("is_password"):
            for candidate in (el.get("title", ""), el.get("value", "")):
                if not candidate:
                    continue
                if candidate.lower().startswith("address:"):
                    path_part = candidate.split(":", 1)[1].strip()
                    if path_part:
                        explorer_dir = path_part[:260]
                        break
                if is_explorer and el["role"] in ("toolbar", "edit") and _WIN_PATH_RE.match(candidate.strip()):
                    explorer_dir = candidate.strip()[:260]
                    break

    sel = ""
    if not focused_is_password and isinstance(selected_text, str):
        sel = _clean_text(selected_text, MAX_SELECTED_TEXT_CHARS)

    popup_count = sum(1 for e in safe_elements if e.get("in_popup"))
    return {
        "hwnd": int(hwnd),
        "app": app,
        "title": win_title,
        "url": url,
        "explorer_dir": explorer_dir,
        "selected_text": sel,
        "popup_count": popup_count,
        "element_count": len(safe_elements),
    }


def _short_quote(text: str, max_len: int) -> str:
    s = _clean_text(text, max_len).replace('"', "'")
    return f'"{s}"'


def format_uia_summary(
    context: dict[str, Any],
    elements: list[dict[str, Any]],
    *,
    frame_w: int = 1280,
    frame_h: int = 720,
    max_items: int = 45,
    max_chars: int = MAX_SUMMARY_CHARS,
) -> str:
    """Format a compact <= 380-token prompt summary with norm1000 centers & `[POPUP]` first."""
    fw = max(1, int(frame_w))
    fh = max(1, int(frame_h))
    budget = max(160, min(int(max_chars), MAX_SUMMARY_CHARS))
    item_cap = max(1, min(int(max_items), MAX_PROTOCOL_ELEMENTS))

    # Line 1: Context Header
    app = _clean_text(context.get("app") or "", 40)
    title = _clean_text(context.get("title") or "", 80)
    header_parts: list[str] = []
    if app and title:
        header_parts.append(f"Window: {app} — {title}")
    elif title or app:
        header_parts.append(f"Window: {title or app}")
    else:
        header_parts.append("Window: unknown")

    if context.get("url"):
        header_parts.append(f"URL: {_clean_text(context['url'], 100)}")
    if context.get("explorer_dir"):
        header_parts.append(f"Dir: {_clean_text(context['explorer_dir'], 100)}")
    if context.get("selected_text"):
        header_parts.append(f"Sel: {_short_quote(context['selected_text'], 60)}")

    lines: list[str] = [" | ".join(header_parts)[:260]]
    used_chars = len(lines[0])

    safe_elements = [sanitize_uia_element(e) for e in elements]
    popup_els = [e for e in safe_elements if e.get("in_popup")][:15]
    main_els = [e for e in safe_elements if not e.get("in_popup")]

    def _fmt_item(idx: int, el: dict[str, Any]) -> str:
        cx = el["x"] + el["w"] // 2
        cy = el["y"] + el["h"] // 2
        nx = max(0, min(1000, round(cx * 1000.0 / fw)))
        ny = max(0, min(1000, round(cy * 1000.0 / fh)))
        star = "*" if el.get("focused") else ""
        parts = [f"#{idx}{star} {el['role']}"]
        lbl = el["title"] or el["label"] or el["id"]
        if lbl:
            parts.append(_short_quote(lbl, 34))
        if el.get("is_password"):
            parts.append("= [PASSWORD]")
        elif el.get("value") and el["value"] != lbl:
            parts.append(f"= {_short_quote(el['value'], 26)}")
        if el.get("toggle_state"):
            parts.append(f"[{el['toggle_state']}]")
        if el.get("enabled") is False:
            parts.append("(disabled)")
        parts.append(f"@{nx},{ny}")
        return " ".join(parts)

    def _append_line(line: str) -> bool:
        nonlocal used_chars
        add_len = len(line) + 1
        if used_chars + add_len > budget:
            return False
        lines.append(line)
        used_chars += add_len
        return True

    idx = 0
    if popup_els:
        if _append_line("[POPUP]"):
            for el in popup_els:
                if idx >= item_cap:
                    break
                idx += 1
                if not _append_line(_fmt_item(idx, el)):
                    return "\n".join(lines)

    for el in main_els:
        if idx >= item_cap:
            break
        idx += 1
        if not _append_line(_fmt_item(idx, el)):
            break

    return "\n".join(lines)


# ===========================================================================
# 11. Public Drop-In Entry Points (`query_foreground_ax` & `query_foreground_ax_rich`)
# ===========================================================================


@dataclass
class UIASnapshot:
    """Rich accessibility snapshot for the active foreground window."""

    label: str | None
    hwnd: int
    elements: list[dict[str, Any]]
    context: dict[str, Any]
    summary: str
    source: str  # "uia" | "msaa" | "title_only" | "circuit_open"


def query_foreground_ax_rich(
    frame_w: int = 1280,
    frame_h: int = 720,
    display_rect: tuple[int, int, int, int] | None = None,
    exclude_pids: set[int] | None = None,
    *,
    max_elements: int = DEFAULT_MAX_ELEMENTS,
    worker: UIAWorker | None = None,
) -> UIASnapshot:
    """Capture rich UIA snapshot (popup-first, watchdog-protected, MSAA fallback)."""
    if not IS_WIN:
        empty_ctx = extract_window_context(0, [], app_name="", title="")
        return UIASnapshot(label=None, hwnd=0, elements=[], context=empty_ctx, summary="", source="title_only")

    hwnd, pid, stem, title, cls = _resolve_foreground_window(exclude_pids=exclude_pids)
    label = (f"{stem} — {title}" if (stem and title) else (title or stem))[:240] if (stem or title) else None
    if not hwnd:
        empty_ctx = extract_window_context(0, [], app_name="", title="")
        return UIASnapshot(label=label, hwnd=0, elements=[], context=empty_ctx, summary="", source="title_only")

    popups = _find_owned_popups(hwnd, pid)
    hwnd_specs: list[tuple[int, bool]] = [(ph, True) for ph in popups] + [(hwnd, False)]

    w = worker or get_uia_worker()
    raw_elements: list[dict[str, Any]] = []
    selected_text = ""
    circuit_open = False
    source = "title_only"

    try:
        raw_elements, selected_text = w.submit(
            _uia_scan_hwnds_in_worker,
            hwnd_specs,
            frame_w=frame_w,
            frame_h=frame_h,
            display_rect=display_rect,
            include_offscreen=False,
        )
        if raw_elements:
            source = "uia"
    except UIACircuitOpenError:
        circuit_open = True
    except (UIATimeoutError, Exception):
        circuit_open = w.is_circuit_open

    # Automatic MSAA (`oleacc.dll`) fallback when UIA returns empty or circuit is open
    if not raw_elements:
        msaa_els: list[dict[str, Any]] = []
        msaa_deadline = time.monotonic() + MSAA_TIMEOUT_S
        for target_hwnd, is_pop in hwnd_specs:
            rem = msaa_deadline - time.monotonic()
            if rem <= 0.0:
                break
            try:
                msaa_els.extend(
                    _msaa_query_guarded(
                        target_hwnd,
                        frame_w=frame_w,
                        frame_h=frame_h,
                        display_rect=display_rect,
                        max_elements=max_elements,
                        in_popup=is_pop,
                        timeout_s=min(MSAA_TIMEOUT_S, rem),
                    )
                )
            except Exception:
                continue
        if msaa_els:
            raw_elements = msaa_els
            source = "msaa"
        elif circuit_open:
            source = "circuit_open"
        else:
            source = "title_only"

    elements = rank_and_cap_elements(raw_elements, max_elements=max_elements)
    context = extract_window_context(
        hwnd,
        elements,
        app_name=stem,
        title=title,
        selected_text=selected_text,
        window_class=cls,
    )
    summary = format_uia_summary(context, elements, frame_w=frame_w, frame_h=frame_h)
    return UIASnapshot(
        label=label,
        hwnd=hwnd,
        elements=elements,
        context=context,
        summary=summary,
        source=source,
    )


def query_foreground_ax(
    frame_w: int = 1280,
    frame_h: int = 720,
    display_rect: tuple[int, int, int, int] | None = None,
    exclude_pids: set[int] | None = None,
) -> tuple[str | None, list[dict[str, Any]]]:
    """Drop-in replacement for `win_native.query_foreground_ax`.

    Returns `("proc — Window Title", elements)`.
    """
    snap = query_foreground_ax_rich(
        frame_w=frame_w,
        frame_h=frame_h,
        display_rect=display_rect,
        exclude_pids=exclude_pids,
    )
    return (snap.label, snap.elements)


__all__ = [
    "CLSID_CUIAutomation",
    "CLSID_CUIAutomation8",
    "COINIT_APARTMENTTHREADED",
    "CONTROL_TYPE_ROLES",
    "DEFAULT_CIRCUIT_THRESHOLD",
    "DEFAULT_COOLDOWN_S",
    "DEFAULT_MAX_ELEMENTS",
    "DEFAULT_TIMEOUT_S",
    "DWMWA_CLOAKED",
    "EM_GETPASSWORDCHAR",
    "ES_PASSWORD",
    "ExpandCollapseState_Collapsed",
    "ExpandCollapseState_Expanded",
    "ExpandCollapseState_LeafNode",
    "ExpandCollapseState_PartiallyExpanded",
    "GUID",
    "IID_IAccessible",
    "IID_IUIAutomation",
    "IID_IUIAutomation2",
    "IID_IUIAutomationCacheRequest",
    "IID_IUIAutomationCondition",
    "IID_IUIAutomationElement",
    "IID_IUIAutomationElementArray",
    "IID_IUIAutomationInvokePattern",
    "IID_IUIAutomationScrollItemPattern",
    "IID_IUIAutomationSelectionItemPattern",
    "IID_IUIAutomationTextPattern",
    "IID_IUIAutomationTogglePattern",
    "IID_IUIAutomationValuePattern",
    "INTERACTIVE_CONTROL_TYPES",
    "INTERACTIVE_ROLES",
    "IS_WIN",
    "MAX_FIND_VALUE_READS",
    "MAX_ORPHAN_THREADS",
    "MAX_PROTOCOL_ELEMENTS",
    "MSAA_TIMEOUT_S",
    "OBJID_CLIENT",
    "POINT",
    "RECT",
    "SENSITIVE_FIELD_RE",
    "STATE_SYSTEM_PROTECTED",
    "ToggleState_Indeterminate",
    "ToggleState_Off",
    "ToggleState_On",
    "TreeScope_Children",
    "TreeScope_Descendants",
    "TreeScope_Element",
    "TreeScope_Subtree",
    "UIACircuitOpenError",
    "UIASnapshot",
    "UIATimeoutError",
    "UIAWorker",
    "UIA_AutomationIdPropertyId",
    "UIA_BoundingRectanglePropertyId",
    "UIA_ButtonControlTypeId",
    "UIA_CheckBoxControlTypeId",
    "UIA_ComboBoxControlTypeId",
    "UIA_ControlTypePropertyId",
    "UIA_DataItemControlTypeId",
    "UIA_DocumentControlTypeId",
    "UIA_EditControlTypeId",
    "UIA_ExpandCollapseStatePropertyId",
    "UIA_HasKeyboardFocusPropertyId",
    "UIA_HelpTextPropertyId",
    "UIA_HyperlinkControlTypeId",
    "UIA_InvokePatternId",
    "UIA_IsDialogPropertyId",
    "UIA_IsEnabledPropertyId",
    "UIA_IsOffscreenPropertyId",
    "UIA_IsPasswordPropertyId",
    "UIA_ListItemControlTypeId",
    "UIA_MenuItemControlTypeId",
    "UIA_NamePropertyId",
    "UIA_ProcessIdPropertyId",
    "UIA_RadioButtonControlTypeId",
    "UIA_ScrollItemPatternId",
    "UIA_SelectionItemPatternId",
    "UIA_SliderControlTypeId",
    "UIA_TabItemControlTypeId",
    "UIA_TextPatternId",
    "UIA_TogglePatternId",
    "UIA_ToggleToggleStatePropertyId",
    "UIA_TreeItemControlTypeId",
    "UIA_ValuePatternId",
    "UIA_ValueValuePropertyId",
    "VARIANT",
    "VTABLE_ACC_GET_CHILD",
    "VTABLE_ACC_GET_CHILD_COUNT",
    "VTABLE_ACC_GET_DESCRIPTION",
    "VTABLE_ACC_GET_HELP",
    "VTABLE_ACC_GET_NAME",
    "VTABLE_ACC_GET_PARENT",
    "VTABLE_ACC_GET_ROLE",
    "VTABLE_ACC_GET_STATE",
    "VTABLE_ACC_GET_VALUE",
    "VTABLE_ACC_LOCATION",
    "VTABLE_CACHE_ADD_PATTERN",
    "VTABLE_CACHE_ADD_PROPERTY",
    "VTABLE_CACHE_PUT_TREE_SCOPE",
    "VTABLE_ELEM_ARRAY_GET_ELEMENT",
    "VTABLE_ELEM_ARRAY_GET_LENGTH",
    "VTABLE_ELEM_FIND_ALL_BUILD_CACHE",
    "VTABLE_ELEM_GET_CACHED_AUTOMATION_ID",
    "VTABLE_ELEM_GET_CACHED_BOUNDING_RECTANGLE",
    "VTABLE_ELEM_GET_CACHED_CONTROL_TYPE",
    "VTABLE_ELEM_GET_CACHED_HAS_KEYBOARD_FOCUS",
    "VTABLE_ELEM_GET_CACHED_HELP_TEXT",
    "VTABLE_ELEM_GET_CACHED_IS_ENABLED",
    "VTABLE_ELEM_GET_CACHED_IS_OFFSCREEN",
    "VTABLE_ELEM_GET_CACHED_IS_PASSWORD",
    "VTABLE_ELEM_GET_CACHED_NAME",
    "VTABLE_ELEM_GET_CACHED_PROCESS_ID",
    "VTABLE_ELEM_GET_CACHED_PROPERTY_VALUE",
    "VTABLE_ELEM_GET_CURRENT_AUTOMATION_ID",
    "VTABLE_ELEM_GET_CURRENT_HELP_TEXT",
    "VTABLE_ELEM_GET_CURRENT_PATTERN",
    "VTABLE_ELEM_GET_CURRENT_PATTERN_AS",
    "VTABLE_INVOKE_INVOKE",
    "VTABLE_SCROLL_ITEM_SCROLL_INTO_VIEW",
    "VTABLE_SELECTION_ITEM_SELECT",
    "VTABLE_TEXT_GET_SELECTION",
    "VTABLE_TEXT_RANGE_ARRAY_GET_ELEMENT",
    "VTABLE_TEXT_RANGE_ARRAY_GET_LENGTH",
    "VTABLE_TEXT_RANGE_GET_TEXT",
    "VTABLE_TOGGLE_GET_CURRENT_TOGGLE_STATE",
    "VTABLE_TOGGLE_TOGGLE",
    "VTABLE_UIA2_PUT_CONNECTION_TIMEOUT",
    "VTABLE_UIA2_PUT_TRANSACTION_TIMEOUT",
    "VTABLE_UIA_CREATE_AND_CONDITION",
    "VTABLE_UIA_CREATE_CACHE_REQUEST",
    "VTABLE_UIA_CREATE_PROPERTY_CONDITION",
    "VTABLE_UIA_CREATE_TRUE_CONDITION",
    "VTABLE_UIA_ELEMENT_FROM_HANDLE",
    "VTABLE_UIA_GET_FOCUSED_ELEMENT",
    "VTABLE_UNKNOWN_ADDREF",
    "VTABLE_UNKNOWN_QUERYINTERFACE",
    "VTABLE_UNKNOWN_RELEASE",
    "VTABLE_VALUE_GET_CURRENT_IS_READ_ONLY",
    "VTABLE_VALUE_GET_CURRENT_VALUE",
    "VTABLE_VALUE_SET_VALUE",
    "extract_window_context",
    "find_elements",
    "format_uia_summary",
    "get_uia_worker",
    "is_popup_window_info",
    "is_sensitive_element",
    "is_window_cloaked",
    "msaa_query_window",
    "query_foreground_ax",
    "query_foreground_ax_rich",
    "rank_and_cap_elements",
    "resolve_foreground_hwnd",
    "sanitize_uia_element",
    "screen_rect_to_frame",
    "to_protocol_element",
    "uia_get_selected_text",
    "uia_get_value",
    "uia_invoke_element",
    "uia_scroll_into_view",
    "uia_select_element",
    "uia_set_value",
    "uia_toggle_element",
]
