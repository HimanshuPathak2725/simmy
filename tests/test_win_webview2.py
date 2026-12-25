"""Cross-platform ABI, COM pinning, mock-COM vtable, policy, and fallback tests for ``simmy.win_webview2``.

Runs 100% offline on Linux/macOS/Windows with 0 skips and zero third-party native deps.
"""

from __future__ import annotations

import ast
import ctypes
import gc
import json
import time
import types
from pathlib import Path
from typing import Any

import pytest

from simmy import win_webview2 as wv2
from simmy.win_webview2 import (
    _GLOBAL_SUSPEND_PINS,
    COREWEBVIEW2_COLOR,
    COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW,
    COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL,
    COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC,
    COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
    DWMWA_USE_HOSTBACKDROPBRUSH,
    E_FAIL,
    E_NOINTERFACE,
    E_POINTER,
    GLASS_WINDOW_EX_STYLE,
    GUID,
    GWL_EXSTYLE,
    HRESULT,
    IID_ICompositor,
    IID_ICompositorDesktopInterop,
    IID_ICoreWebView2,
    IID_ICoreWebView2_3,
    IID_ICoreWebView2_19,
    IID_ICoreWebView2CompositionController,
    IID_ICoreWebView2Controller,
    IID_ICoreWebView2Controller2,
    IID_ICoreWebView2CreateCoreWebView2CompositionControllerCompletedHandler,
    IID_ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler,
    IID_ICoreWebView2Environment,
    IID_ICoreWebView2Environment3,
    IID_ICoreWebView2ProcessFailedEventHandler,
    IID_ICoreWebView2TrySuspendCompletedHandler,
    IID_ICoreWebView2WebMessageReceivedEventHandler,
    IID_IUnknown,
    INT,
    LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR,
    LOAD_LIBRARY_SEARCH_SYSTEM32,
    MA_ACTIVATE,
    MA_NOACTIVATE,
    MONITORINFO,
    POINT,
    RECT,
    RTL_OSVERSIONINFOW,
    S_FALSE,
    S_OK,
    SAFE_LOAD_LIBRARY_FLAGS,
    SW_SHOW,
    SW_SHOWNOACTIVATE,
    SWP_NOACTIVATE,
    SWP_NOZORDER,
    TRANSPARENT_COLOR,
    ULONG,
    VTABLE_COMP_GET_CURSOR,
    VTABLE_COMP_GET_ROOT_VISUAL_TARGET,
    VTABLE_COMP_GET_SYSTEM_CURSOR_ID,
    VTABLE_COMP_PUT_ROOT_VISUAL_TARGET,
    VTABLE_COMP_SEND_MOUSE_INPUT,
    VTABLE_COMP_SEND_POINTER_INPUT,
    VTABLE_COMPOSITOR_CREATE_CONTAINER_VISUAL,
    VTABLE_COMPOSITOR_DESKTOP_INTEROP_CREATE_TARGET,
    VTABLE_CTRL2_GET_DEFAULT_BACKGROUND_COLOR,
    VTABLE_CTRL2_PUT_DEFAULT_BACKGROUND_COLOR,
    VTABLE_CTRL_CLOSE,
    VTABLE_CTRL_GET_BOUNDS,
    VTABLE_CTRL_GET_COREWEBVIEW2,
    VTABLE_CTRL_GET_IS_VISIBLE,
    VTABLE_CTRL_MOVE_FOCUS,
    VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED,
    VTABLE_CTRL_PUT_BOUNDS,
    VTABLE_CTRL_PUT_IS_VISIBLE,
    VTABLE_DCOMP_DEVICE_COMMIT,
    VTABLE_ENV3_CREATE_COMPOSITION_CONTROLLER,
    VTABLE_HANDLER_INVOKE,
    VTABLE_IUNKNOWN_ADDREF,
    VTABLE_IUNKNOWN_QUERYINTERFACE,
    VTABLE_IUNKNOWN_RELEASE,
    VTABLE_MSG_ARGS_GET_WEB_MESSAGE_AS_JSON,
    VTABLE_PROC_FAILED_ARGS_GET_KIND,
    VTABLE_SETTINGS_PUT_ARE_DEFAULT_CONTEXT_MENUS_ENABLED,
    VTABLE_SETTINGS_PUT_ARE_DEV_TOOLS_ENABLED,
    VTABLE_SETTINGS_PUT_IS_SCRIPT_ENABLED,
    VTABLE_SETTINGS_PUT_IS_STATUS_BAR_ENABLED,
    VTABLE_SETTINGS_PUT_IS_WEB_MESSAGE_ENABLED,
    VTABLE_SETTINGS_PUT_IS_ZOOM_CONTROL_ENABLED,
    VTABLE_WV2_3_GET_IS_SUSPENDED,
    VTABLE_WV2_3_RESUME,
    VTABLE_WV2_3_TRY_SUSPEND,
    VTABLE_WV2_19_GET_MEMORY_USAGE_TARGET_LEVEL,
    VTABLE_WV2_19_PUT_MEMORY_USAGE_TARGET_LEVEL,
    VTABLE_WV2_ADD_PROCESS_FAILED,
    VTABLE_WV2_ADD_WEB_MESSAGE_RECEIVED,
    VTABLE_WV2_NAVIGATE,
    VTABLE_WV2_NAVIGATE_TO_STRING,
    VTABLE_WV2_POST_WEB_MESSAGE_AS_JSON,
    VTABLE_WV2_REMOVE_PROCESS_FAILED,
    VTABLE_WV2_REMOVE_WEB_MESSAGE_RECEIVED,
    WDA_EXCLUDEFROMCAPTURE,
    WM_APP_CRASH_FALLBACK,
    WM_APP_DEFERRED_FOCUS,
    WM_APP_DISPATCH_QUEUE,
    WM_APP_REQUEST_FOCUS,
    WM_WINDOWPOSCHANGED,
    WS_EX_NOACTIVATE,
    WS_EX_NOREDIRECTIONBITMAP,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    ComCallbackPinTable,
    CrashLoopGuard,
    DispatcherQueueOptions,
    EventRegistrationToken,
    MoveDebouncer,
    Vector2,
    WebView2GlassHost,
    Win11BackdropCompositor,
    Win32PillFallback,
    _CALLBACK_FACTORY,
    _com_call,
    _com_query_interface_hr,
    apply_capture_exclusion,
    attach_root_visual_and_commit,
    clamp_window_position,
    configure_webview2_settings,
    extract_wheel_delta_u32,
    find_webview2_loader,
    handle_deferred_focus,
    handle_mouse_activate,
    handle_request_focus,
    handle_wm_dpichanged,
    handle_wm_setfocus,
    handle_wm_windowposchanged,
    is_webview2_runtime_installed,
    load_webview2_loader,
    parse_web_message_json,
    point_in_zones,
    resume_webview_from_idle,
    should_activate_on_click,
    supports_host_backdrop_brush,
    suspend_webview_idle,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# ===========================================================================
# Mock COM Infrastructure (real in-memory ctypes vtables on Linux/Windows)
# ===========================================================================


class _MockCOMObject:
    """In-memory COM object with real ctypes vtable for cross-platform ABI tests."""

    def __init__(self, num_slots: int = 128) -> None:
        self._callbacks: list[Any] = []
        self._vtable = (ctypes.c_void_p * num_slots)()
        self._vtable_ptr = ctypes.c_void_p(ctypes.addressof(self._vtable))
        self._qi_map: dict[bytes, _MockCOMObject] = {}
        self.refcount = 1
        self.release_calls = 0

        def _qi(_this: int, riid_ptr: int, ppv_ptr: Any) -> int:
            if not ppv_ptr:
                return E_POINTER
            ppv_ptr[0] = 0
            if not riid_ptr:
                return E_NOINTERFACE
            raw = ctypes.string_at(riid_ptr, 16)
            target = self._qi_map.get(raw)
            if target is None:
                return E_NOINTERFACE
            target.refcount += 1
            ppv_ptr[0] = target.ptr
            return S_OK

        def _addref(_this: int) -> int:
            self.refcount += 1
            return self.refcount

        def _release(_this: int) -> int:
            self.release_calls += 1
            self.refcount = max(0, self.refcount - 1)
            return self.refcount

        self.set_slot(
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            _qi,
            HRESULT,
            (ctypes.c_void_p, ctypes.POINTER(ctypes.c_void_p)),
        )
        self.set_slot(VTABLE_IUNKNOWN_ADDREF, _addref, ULONG, ())
        self.set_slot(VTABLE_IUNKNOWN_RELEASE, _release, ULONG, ())

    @property
    def ptr(self) -> int:
        return ctypes.addressof(self._vtable_ptr)

    def register_qi(self, iid: GUID, target: _MockCOMObject) -> None:
        self._qi_map[iid.to_bytes()] = target

    def set_slot(self, slot: int, fn: Any, restype: Any, argtypes: tuple[Any, ...]) -> None:
        cb = _CALLBACK_FACTORY(restype, ctypes.c_void_p, *argtypes)(fn)
        self._callbacks.append(cb)
        self._vtable[slot] = ctypes.cast(cb, ctypes.c_void_p).value


# ===========================================================================
# 1. ABI Layout, GUIDs, Constants & Official WebView2.h 1.0.4443.33 Vtables
# ===========================================================================


def test_struct_sizes_and_corewebview2_color_argb_layout():
    assert ctypes.sizeof(COREWEBVIEW2_COLOR) == 4
    assert [name for name, _ in COREWEBVIEW2_COLOR._fields_] == ["A", "R", "G", "B"]
    assert COREWEBVIEW2_COLOR.A.offset == 0
    assert COREWEBVIEW2_COLOR.R.offset == 1
    assert COREWEBVIEW2_COLOR.G.offset == 2
    assert COREWEBVIEW2_COLOR.B.offset == 3
    assert bytes(COREWEBVIEW2_COLOR(0x11, 0x22, 0x33, 0x44)) == b"\x11\x22\x33\x44"
    assert bytes(TRANSPARENT_COLOR) == b"\x00\x00\x00\x00"

    assert ctypes.sizeof(RECT) == 16
    assert ctypes.sizeof(POINT) == 8
    assert ctypes.sizeof(EventRegistrationToken) == 8
    assert ctypes.sizeof(Vector2) == 8
    assert ctypes.sizeof(DispatcherQueueOptions) == 12
    assert ctypes.sizeof(RTL_OSVERSIONINFOW) == 276
    assert ctypes.sizeof(MONITORINFO) == 40
    assert ctypes.sizeof(GUID) == 16


def test_webview2_guids_and_verified_vtable_slots_match_winsdk_1_0_4443_33():
    # Exact Microsoft WebView2.h (1.0.4443.33) IIDs
    expected_iids = [
        (IID_ICoreWebView2Environment, "{b96d755e-0319-4e92-a296-23436f46a1fc}"),
        (IID_ICoreWebView2Environment3, "{80a22ae3-be7c-4ce2-afe1-5a50056cdeeb}"),
        (IID_ICoreWebView2Controller, "{4d00c0d1-9434-4eb6-8078-8697a560334f}"),
        (IID_ICoreWebView2Controller2, "{c979903e-d4ca-4228-92eb-47ee3fa96eab}"),
        (IID_ICoreWebView2CompositionController, "{3df9b733-b9ae-4a15-86b4-eb9ee9826469}"),
        (IID_ICoreWebView2, "{76eceacb-0462-4d94-ac83-423a6793775e}"),
        (IID_ICoreWebView2_3, "{a0d6df20-3b92-416d-aa0c-437a9c727857}"),
        (IID_ICoreWebView2_19, "{6921f954-79b0-437f-a997-c85811897c68}"),
        (IID_ICoreWebView2CreateCoreWebView2EnvironmentCompletedHandler, "{4e8a3389-c9d8-4bd2-b6b5-124fee6cc14d}"),
        (
            IID_ICoreWebView2CreateCoreWebView2CompositionControllerCompletedHandler,
            "{02fab84b-1428-4fb7-ad45-1b2e64736184}",
        ),
        (IID_ICoreWebView2WebMessageReceivedEventHandler, "{57213f19-00e6-49fa-8e07-898ea01ecbd2}"),
        (IID_ICoreWebView2ProcessFailedEventHandler, "{79e0aea4-990b-42d9-aa1d-0fcc2e5bc7f1}"),
        (IID_ICoreWebView2TrySuspendCompletedHandler, "{00f206a7-9d17-4605-91f6-4e8e4de192e3}"),
    ]
    for actual, expected_str in expected_iids:
        assert actual.to_bytes() == GUID.from_string(expected_str).to_bytes()

    # Exact 0-based vtable slots verified directly from Microsoft.Web.WebView2 1.0.4443.33 WebView2.h
    assert VTABLE_ENV3_CREATE_COMPOSITION_CONTROLLER == 9

    assert VTABLE_CTRL_GET_IS_VISIBLE == 3
    assert VTABLE_CTRL_PUT_IS_VISIBLE == 4
    assert VTABLE_CTRL_GET_BOUNDS == 5
    assert VTABLE_CTRL_PUT_BOUNDS == 6
    assert VTABLE_CTRL_MOVE_FOCUS == 12
    assert VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED == 23
    assert VTABLE_CTRL_CLOSE == 24
    assert VTABLE_CTRL_GET_COREWEBVIEW2 == 25
    assert VTABLE_CTRL2_GET_DEFAULT_BACKGROUND_COLOR == 26
    assert VTABLE_CTRL2_PUT_DEFAULT_BACKGROUND_COLOR == 27

    assert VTABLE_COMP_GET_ROOT_VISUAL_TARGET == 3
    assert VTABLE_COMP_PUT_ROOT_VISUAL_TARGET == 4
    assert VTABLE_COMP_SEND_MOUSE_INPUT == 5
    assert VTABLE_COMP_SEND_POINTER_INPUT == 6
    assert VTABLE_COMP_GET_CURSOR == 7
    assert VTABLE_COMP_GET_SYSTEM_CURSOR_ID == 8

    assert VTABLE_WV2_NAVIGATE == 5
    assert VTABLE_WV2_NAVIGATE_TO_STRING == 6
    assert VTABLE_WV2_ADD_PROCESS_FAILED == 25
    assert VTABLE_WV2_REMOVE_PROCESS_FAILED == 26
    assert VTABLE_WV2_POST_WEB_MESSAGE_AS_JSON == 32
    assert VTABLE_WV2_ADD_WEB_MESSAGE_RECEIVED == 34
    assert VTABLE_WV2_REMOVE_WEB_MESSAGE_RECEIVED == 35

    assert VTABLE_WV2_3_TRY_SUSPEND == 68
    assert VTABLE_WV2_3_RESUME == 69
    assert VTABLE_WV2_3_GET_IS_SUSPENDED == 70

    assert VTABLE_WV2_19_GET_MEMORY_USAGE_TARGET_LEVEL == 119
    assert VTABLE_WV2_19_PUT_MEMORY_USAGE_TARGET_LEVEL == 120

    assert VTABLE_MSG_ARGS_GET_WEB_MESSAGE_AS_JSON == 4
    assert VTABLE_PROC_FAILED_ARGS_GET_KIND == 3


def test_window_style_and_security_constants():
    assert GLASS_WINDOW_EX_STYLE == (WS_EX_NOACTIVATE | WS_EX_NOREDIRECTIONBITMAP | WS_EX_TOPMOST | WS_EX_TOOLWINDOW)
    assert DWMWA_USE_HOSTBACKDROPBRUSH == 17
    assert SAFE_LOAD_LIBRARY_FLAGS == (LOAD_LIBRARY_SEARCH_DLL_LOAD_DIR | LOAD_LIBRARY_SEARCH_SYSTEM32)
    assert SAFE_LOAD_LIBRARY_FLAGS == 0x00000900
    assert WM_APP_DEFERRED_FOCUS == 0x8000 + 42
    assert supports_host_backdrop_brush(22000) is True
    assert supports_host_backdrop_brush(26100) is True
    assert supports_host_backdrop_brush(19045) is False


# ===========================================================================
# 2. COM Callback Pin Table Refcount & QueryInterface Behavior
# ===========================================================================


def test_com_callback_pin_table_refcount_and_e_nointerface():
    pins = ComCallbackPinTable()
    invoked: list[tuple[int, int]] = []

    def _on_invoke(err_code: int, ok_flag: int) -> int:
        invoked.append((err_code, ok_flag))
        return S_OK

    addr = pins.create_handler(
        (IID_ICoreWebView2TrySuspendCompletedHandler,),
        _on_invoke,
        (HRESULT, INT),
    )
    assert pins.is_pinned(addr)
    assert pins.refcount(addr) == 1
    assert pins.pinned_count == 1

    # QueryInterface with supported IID -> S_OK & increments refcount
    hr, out_ptr = _com_query_interface_hr(addr, IID_ICoreWebView2TrySuspendCompletedHandler)
    assert hr == S_OK
    assert out_ptr == addr
    assert pins.refcount(addr) == 2

    # QueryInterface with IUnknown -> S_OK & increments refcount
    hr_unk, out_unk = _com_query_interface_hr(addr, IID_IUnknown)
    assert hr_unk == S_OK
    assert out_unk == addr
    assert pins.refcount(addr) == 3

    # QueryInterface with unknown IID -> E_NOINTERFACE & zeroes *ppv without bumping refcount
    unknown_iid = GUID.from_string("{11111111-2222-3333-4444-555555555555}")
    out_box = ctypes.c_void_p(0xDEADBEEF)
    hr_bad = int(
        _com_call(
            addr,
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            HRESULT,
            (ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)),
            ctypes.byref(unknown_iid),
            ctypes.byref(out_box),
        )
    )
    assert hr_bad == E_NOINTERFACE
    assert out_box.value is None
    assert pins.refcount(addr) == 3

    # Invoke dispatches through vtable slot 3
    hr_inv = int(_com_call(addr, VTABLE_HANDLER_INVOKE, HRESULT, (HRESULT, INT), S_OK, 1))
    assert hr_inv == S_OK
    assert invoked == [(S_OK, 1)]

    # AddRef / Release lifecycle: unpins ONLY when refcount hits 0
    assert int(_com_call(addr, VTABLE_IUNKNOWN_ADDREF, ULONG, ())) == 4
    assert int(_com_call(addr, VTABLE_IUNKNOWN_RELEASE, ULONG, ())) == 3
    assert pins.is_pinned(addr)
    assert int(_com_call(addr, VTABLE_IUNKNOWN_RELEASE, ULONG, ())) == 2
    assert pins.is_pinned(addr)
    assert int(_com_call(addr, VTABLE_IUNKNOWN_RELEASE, ULONG, ())) == 1
    assert pins.is_pinned(addr)
    assert int(_com_call(addr, VTABLE_IUNKNOWN_RELEASE, ULONG, ())) == 0
    assert not pins.is_pinned(addr)
    assert pins.pinned_count == 0


def test_com_callback_pin_table_catches_python_exceptions():
    pins = ComCallbackPinTable()

    def _boom(_arg: int) -> int:
        raise RuntimeError("boom inside COM callback")

    addr = pins.create_handler((IID_ICoreWebView2TrySuspendCompletedHandler,), _boom, (INT,))
    hr = int(_com_call(addr, VTABLE_HANDLER_INVOKE, HRESULT, (INT,), 1))
    assert hr == E_FAIL
    # Null ppv -> E_POINTER; unknown release -> 0; clear() empties pin table
    hr_null = int(
        _com_call(
            addr,
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            HRESULT,
            (ctypes.POINTER(GUID), ctypes.c_void_p),
            ctypes.byref(IID_IUnknown),
            None,
        )
    )
    assert hr_null == E_POINTER
    assert pins.release(0xDEAD) == 0
    pins.clear()
    assert pins.pinned_count == 0


def test_load_webview2_loader_raises_on_null_handle(tmp_path: Path):
    dll = tmp_path / "WebView2Loader.dll"
    dll.write_bytes(b"MZ")

    class _FailKernel32:
        def LoadLibraryExW(self, _name: str, _hfile: Any, _flags: int) -> int:
            return 0

    with pytest.raises(OSError, match="LoadLibraryExW failed"):
        load_webview2_loader(dll, kernel32=_FailKernel32())


def test_win32_pill_fallback_payload_formats_and_visibility():
    pill = Win32PillFallback(width=300, height=48)
    assert pill.backend_name == "win32_pill"
    assert pill.start() is True
    assert pill.visible is True

    assert pill.post_json('{"type": "state", "state": "thinking"}') is True
    assert pill.state == "thinking"
    assert pill.status_text == "Simmy: thinking"

    assert pill.post_json({"type": "transcript", "text": "Opening Notepad"}) is True
    assert pill.status_text == "Opening Notepad"

    assert pill.post_json("not valid json") is True
    assert pill.status_text == "not valid json"

    pill.hide()
    assert pill.visible is False
    pill.show()
    assert pill.visible is True
    pill.close()
    assert pill.running is False


# ===========================================================================
# 3. Secure Loader Lookup, LoadLibraryExW & Evergreen Registry Detection
# ===========================================================================


def test_find_and_load_webview2_loader_uses_strict_loadlibraryexw_flags(tmp_path: Path):
    install_root = tmp_path / "Simmy"
    dll = install_root / "brain" / "webview2" / "WebView2Loader.dll"
    dll.parent.mkdir(parents=True)
    dll.write_bytes(b"MZ-placeholder")

    # Finds via install_root
    assert find_webview2_loader(install_root=install_root, executable=tmp_path / "other" / "py") == dll

    # Finds via Path(executable).parent.parent / "webview2" / "WebView2Loader.dll"
    fake_py = install_root / "brain" / "python" / "pythonw.exe"
    fake_py.parent.mkdir(parents=True)
    fake_py.write_bytes(b"")
    assert find_webview2_loader(executable=fake_py, repo_root=tmp_path / "empty_repo") == dll

    # Returns None when absent everywhere
    assert (
        find_webview2_loader(
            install_root=tmp_path / "missing",
            executable=tmp_path / "missing" / "py",
            repo_root=tmp_path / "missing",
        )
        is None
    )

    # load_webview2_loader MUST call LoadLibraryExW with 0x00000900 (NEVER LoadLibraryW)
    calls: list[tuple[str, Any, int]] = []

    class _FakeKernel32:
        def LoadLibraryExW(self, lp_name: str, hfile: Any, flags: int) -> int:
            calls.append((lp_name, hfile, flags))
            return 0x7FF01234

    handle = load_webview2_loader(dll, kernel32=_FakeKernel32())
    assert handle == 0x7FF01234
    assert calls == [(str(dll.resolve()), None, SAFE_LOAD_LIBRARY_FLAGS)]

    with pytest.raises(FileNotFoundError):
        load_webview2_loader(tmp_path / "nope.dll", kernel32=_FakeKernel32())


def test_is_webview2_runtime_installed_checks_evergreen_registry_keys():
    class _FakeKey:
        def __init__(self, version: str) -> None:
            self.version = version

        def __enter__(self) -> _FakeKey:
            return self

        def __exit__(self, *args: object) -> None:
            return None

    def _make_winreg(mapping: dict[tuple[int, str], str]) -> Any:
        mod = types.SimpleNamespace(HKEY_LOCAL_MACHINE=1, HKEY_CURRENT_USER=2)

        def open_key(root: int, subkey: str) -> _FakeKey:
            if (root, subkey) not in mapping:
                raise FileNotFoundError(subkey)
            return _FakeKey(mapping[(root, subkey)])

        def query_value_ex(key: _FakeKey, name: str) -> tuple[str, int]:
            assert name == "pv"
            return (key.version, 1)

        mod.OpenKey = open_key
        mod.QueryValueEx = query_value_ex
        return mod

    # Empty registry -> False
    assert is_webview2_runtime_installed(winreg_mod=_make_winreg({})) is False

    # Placeholder "0.0.0.0" -> False
    hkcu_key = (2, r"Software\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}")
    assert is_webview2_runtime_installed(winreg_mod=_make_winreg({hkcu_key: "0.0.0.0"})) is False

    # Valid Evergreen version in HKCU -> True
    assert is_webview2_runtime_installed(winreg_mod=_make_winreg({hkcu_key: "131.0.2903.112"})) is True

    # Valid Evergreen version in HKLM WOW6432Node -> True
    wow_key = (1, r"SOFTWARE\WOW6432Node\Microsoft\EdgeUpdate\Clients\{F3017226-FE2A-4295-8BDF-00C3A9A7E4C5}")
    assert is_webview2_runtime_installed(winreg_mod=_make_winreg({wow_key: "132.0.1000.0"})) is True


# ===========================================================================
# 4. CrashLoopGuard Behavior
# ===========================================================================


def test_crash_loop_guard_rolling_60s_window():
    guard = CrashLoopGuard(max_crashes=2, window_s=60.0)
    assert guard.record_crash(now=100.0) is False
    assert not guard.tripped
    # Second crash > 60s later -> OK (first expired)
    assert guard.record_crash(now=161.0) is False
    assert not guard.tripped
    assert guard.crash_count(now=161.0) == 1
    # Second crash inside 60s window -> TRIPS FALLBACK!
    assert guard.record_crash(now=200.0) is True
    assert guard.tripped
    guard.reset()
    assert not guard.tripped
    assert guard.crash_count(now=200.0) == 0


# ===========================================================================
# 5. Focus Policy, Deferred MoveFocus, WM_DPICHANGED, Clamping & Idle Suspend
# ===========================================================================


def test_mouse_activate_and_focus_zones():
    assert handle_mouse_activate(False) == MA_NOACTIVATE
    assert handle_mouse_activate(True) == MA_ACTIVATE
    zones = [(40, 8, 520, 48)]
    assert point_in_zones(100, 20, zones) is True
    assert point_in_zones(10, 20, zones) is False


def test_wm_setfocus_posts_deferred_focus_and_never_calls_movefocus_synchronously():
    events: list[tuple[str, Any]] = []
    ctrl = _MockCOMObject(num_slots=32)

    def _move_focus(_this: int, reason: int) -> int:
        events.append(("MoveFocus", reason))
        return S_OK

    ctrl.set_slot(VTABLE_CTRL_MOVE_FOCUS, _move_focus, HRESULT, (INT,))

    posted: list[tuple[int, int, int, int]] = []

    def _post_message(hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        posted.append((hwnd, msg, wparam, lparam))
        events.append(("PostMessageW", msg))
        return 1

    # WM_SETFOCUS posts WM_APP_DEFERRED_FOCUS and NEVER invokes MoveFocus synchronously!
    assert handle_wm_setfocus(0x1234, post_message=_post_message) == 0
    assert posted == [(0x1234, WM_APP_DEFERRED_FOCUS, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC, 0)]
    assert events == [("PostMessageW", WM_APP_DEFERRED_FOCUS)]

    # Later on STA message pump, WM_APP_DEFERRED_FOCUS calls MoveFocus(0)
    hr = handle_deferred_focus(ctrl.ptr, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC)
    assert hr == S_OK
    assert events == [
        ("PostMessageW", WM_APP_DEFERRED_FOCUS),
        ("MoveFocus", COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC),
    ]


def test_wm_dpichanged_updates_window_bounds_visuals_and_notifies_parent_pos():
    order: list[tuple[str, Any]] = []
    ctrl = _MockCOMObject(num_slots=32)

    def _put_bounds(_this: int, rc: RECT) -> int:
        order.append(("put_Bounds", (rc.left, rc.top, rc.right, rc.bottom)))
        return S_OK

    def _notify_pos(_this: int) -> int:
        order.append(("NotifyParentWindowPositionChanged", None))
        return S_OK

    ctrl.set_slot(VTABLE_CTRL_PUT_BOUNDS, _put_bounds, HRESULT, (RECT,))
    ctrl.set_slot(VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED, _notify_pos, HRESULT, ())

    def _set_window_pos(hwnd: int, after: int, x: int, y: int, w: int, h: int, flags: int) -> int:
        order.append(("SetWindowPos", (hwnd, after, x, y, w, h, flags)))
        return 1

    suggested = RECT(120, 80, 920, 176)
    size = handle_wm_dpichanged(
        0x5555,
        suggested,
        controller_ptr=ctrl.ptr,
        set_window_pos=_set_window_pos,
        on_resize_visuals=lambda w, h: order.append(("resize_visuals", (w, h))),
    )
    assert size == (800, 96)
    assert order == [
        ("SetWindowPos", (0x5555, 0, 120, 80, 800, 96, SWP_NOZORDER | SWP_NOACTIVATE)),
        ("resize_visuals", (800, 96)),
        ("put_Bounds", (0, 0, 800, 96)),
        ("NotifyParentWindowPositionChanged", None),
    ]


def test_clamp_window_position_and_move_debouncer():
    work = (0, 0, 1920, 1040)
    assert clamp_window_position(-50, -10, 640, 64, work) == (0, 0)
    assert clamp_window_position(2000, 1200, 640, 64, work) == (1280, 976)
    assert clamp_window_position(300, 200, 640, 64, work) == (300, 200)

    moved: list[tuple[int, int]] = []
    deb = MoveDebouncer(lambda x, y: moved.append((x, y)), delay_s=0.03)
    try:
        deb.schedule(100, 100, 640, 64, work)
        deb.schedule(2500, -20, 640, 64, work)
        time.sleep(0.08)
        assert moved == [(1280, 0)]
    finally:
        deb.cancel()


def test_suspend_idle_hides_before_trysuspend_and_sets_low_memory_level():
    calls: list[tuple[str, Any]] = []
    ctrl = _MockCOMObject(num_slots=32)
    wv = _MockCOMObject(num_slots=128)
    wv3 = _MockCOMObject(num_slots=128)
    wv19 = _MockCOMObject(num_slots=128)

    wv.register_qi(IID_ICoreWebView2_3, wv3)
    wv.register_qi(IID_ICoreWebView2_19, wv19)

    def _put_visible(_this: int, vis: int) -> int:
        calls.append(("put_IsVisible", vis))
        return S_OK

    def _try_suspend(_this: int, handler_ptr: int) -> int:
        calls.append(("TrySuspend", bool(handler_ptr)))
        # Simulate COM calling AddRef -> Invoke(S_OK, TRUE) -> Release
        _com_call(handler_ptr, VTABLE_IUNKNOWN_ADDREF, ULONG, ())
        _com_call(handler_ptr, VTABLE_HANDLER_INVOKE, HRESULT, (HRESULT, INT), S_OK, 1)
        _com_call(handler_ptr, VTABLE_IUNKNOWN_RELEASE, ULONG, ())
        return S_OK

    def _resume(_this: int) -> int:
        calls.append(("Resume", None))
        return S_OK

    def _put_mem(_this: int, level: int) -> int:
        calls.append(("put_MemoryUsageTargetLevel", level))
        return S_OK

    ctrl.set_slot(VTABLE_CTRL_PUT_IS_VISIBLE, _put_visible, HRESULT, (INT,))
    wv3.set_slot(VTABLE_WV2_3_TRY_SUSPEND, _try_suspend, HRESULT, (ctypes.c_void_p,))
    wv3.set_slot(VTABLE_WV2_3_RESUME, _resume, HRESULT, ())
    wv19.set_slot(VTABLE_WV2_19_PUT_MEMORY_USAGE_TARGET_LEVEL, _put_mem, HRESULT, (INT,))

    pins = ComCallbackPinTable()
    suspended_flags: list[bool] = []
    res = suspend_webview_idle(ctrl.ptr, wv.ptr, pin_table=pins, on_suspended=suspended_flags.append)

    assert res["hidden"] is True
    assert res["try_suspend_hr"] == S_OK
    assert res["memory_level_supported"] is True
    assert res["memory_level_hr"] == S_OK
    assert suspended_flags == [True]
    assert pins.pinned_count == 0
    # put_IsVisible(0) MUST happen strictly BEFORE TrySuspend!
    assert calls == [
        ("put_IsVisible", 0),
        ("TrySuspend", True),
        ("put_MemoryUsageTargetLevel", COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_LOW),
    ]

    # Resume restores memory level, calls Resume(), and restores visibility
    calls.clear()
    res2 = resume_webview_from_idle(ctrl.ptr, wv.ptr)
    assert res2["resumed"] is True
    assert res2["visible"] is True
    assert calls == [
        ("put_MemoryUsageTargetLevel", COREWEBVIEW2_MEMORY_USAGE_TARGET_LEVEL_NORMAL),
        ("Resume", None),
        ("put_IsVisible", 1),
    ]


def test_suspend_idle_tolerates_e_nointerface_on_icorewebview2_19():
    calls: list[tuple[str, Any]] = []
    ctrl = _MockCOMObject(num_slots=32)
    wv = _MockCOMObject(num_slots=128)
    wv3 = _MockCOMObject(num_slots=128)
    # Intentionally DO NOT register IID_ICoreWebView2_19 -> QueryInterface returns E_NOINTERFACE
    wv.register_qi(IID_ICoreWebView2_3, wv3)

    ctrl.set_slot(VTABLE_CTRL_PUT_IS_VISIBLE, lambda _t, v: calls.append(("put_IsVisible", v)) or S_OK, HRESULT, (INT,))
    wv3.set_slot(
        VTABLE_WV2_3_TRY_SUSPEND,
        lambda _t, h: calls.append(("TrySuspend", bool(h))) or S_OK,
        HRESULT,
        (ctypes.c_void_p,),
    )

    pins = ComCallbackPinTable()
    res = suspend_webview_idle(ctrl.ptr, wv.ptr, pin_table=pins)
    assert res["hidden"] is True
    assert res["try_suspend_hr"] == S_OK
    assert res["memory_level_supported"] is False
    assert res["memory_level_hr"] == E_NOINTERFACE
    assert calls == [("put_IsVisible", 0), ("TrySuspend", True)]
    assert pins.pinned_count == 0


# ===========================================================================
# 6. Automatic Degradation: WebView2GlassHost -> Win32PillFallback
# ===========================================================================


def test_webview2_host_degrades_automatically_when_runtime_or_loader_missing(tmp_path: Path):
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html><body>Simmy</body></html>", encoding="utf-8")

    fallback_reasons: list[str] = []
    host = WebView2GlassHost(
        html,
        on_fallback=fallback_reasons.append,
        runtime_checker=lambda: False,
        loader_finder=lambda: None,
    )
    assert host.start() is True
    assert host.backend_name == "win32_pill"
    assert fallback_reasons == ["webview2_runtime_missing"]
    assert isinstance(host.fallback, Win32PillFallback)

    assert host.post_json({"type": "state", "state": "listening", "action_status": "Listening..."}) is True
    assert host.fallback.state == "listening"
    assert host.fallback.status_text == "Listening..."

    host.resize(420, 60)
    assert (host.fallback.width, host.fallback.height) == (420, 60)
    host.set_position(120, 90)
    assert host.fallback.position == (120, 90)

    susp = host.suspend_idle()
    assert susp["fallback"] is True and susp["hidden"] is True
    assert host.is_suspended is True
    resm = host.resume_from_idle()
    assert resm["fallback"] is True and resm["visible"] is True
    assert host.is_suspended is False

    host.stop()
    assert host.fallback.running is False

    # Missing loader while runtime is present -> degrades with webview2_loader_missing
    reasons2: list[str] = []
    host2 = WebView2GlassHost(
        html,
        on_fallback=reasons2.append,
        runtime_checker=lambda: True,
        loader_finder=lambda: None,
    )
    assert host2.start() is True
    assert host2.backend_name == "win32_pill"
    assert reasons2 == ["webview2_loader_missing"]
    host2.close()


def test_webview2_host_degrades_to_win32_pill_on_double_crash_within_60s(tmp_path: Path):
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html></html>", encoding="utf-8")

    fallback_reasons: list[str] = []
    host = WebView2GlassHost(
        html,
        on_fallback=fallback_reasons.append,
        runtime_checker=lambda: True,
        loader_finder=lambda: tmp_path / "WebView2Loader.dll",
    )

    # Wire mock COM controller & webview to verify clean Close()+Release() on crash-loop trip
    closed_flags: list[bool] = []
    ctrl = _MockCOMObject(num_slots=32)
    ctrl.set_slot(VTABLE_CTRL_CLOSE, lambda _t: closed_flags.append(True) or S_OK, HRESULT, ())
    wv = _MockCOMObject(num_slots=64)

    host._running = True
    host._ctrl_ptr = ctrl.ptr
    host._webview_ptr = wv.ptr
    host.post_json({"type": "state", "state": "acting", "action_status": "Clicking Submit"})

    # 1st crash -> stays on WebView2
    assert host.handle_process_failed(COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED, now=10.0) is False
    assert host.backend_name == "webview2"
    assert fallback_reasons == []
    assert closed_flags == []

    # 2nd crash > 60s later -> still stays on WebView2
    assert host.handle_process_failed(COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED, now=75.0) is False
    assert host.backend_name == "webview2"
    assert fallback_reasons == []

    # 3rd crash within 60s of 2nd -> TRIPS FALLBACK, closes/releases WebView2, replays state!
    assert host.handle_process_failed(COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED, now=90.0) is True
    assert host.backend_name == "win32_pill"
    assert closed_flags == [True]
    assert ctrl.release_calls == 1
    assert wv.release_calls == 1
    assert len(fallback_reasons) == 1
    assert "webview2_crash_loop" in fallback_reasons[0]
    assert host.fallback is not None
    assert host.fallback.status_text == "Clicking Submit"
    host.stop()


# ===========================================================================
# 7. Wave 2 Adversarial Fix Regressions (P0-4, P0-6, P0-9, P1-2..10, P2-2)
# ===========================================================================


def test_parse_web_message_json_unwraps_direct_and_double_encoded_payloads():
    # Direct postMessage(obj) -> TryGetWebMessageAsJson returns JSON object string
    assert parse_web_message_json('{"type": "ui.command", "text": "hello"}') == {
        "type": "ui.command",
        "text": "hello",
    }
    # Legacy postMessage(JSON.stringify(obj)) -> TryGetWebMessageAsJson returns quoted JSON string
    double_encoded = json.dumps(json.dumps({"type": "settings.save", "key": "abc"}))
    assert parse_web_message_json(double_encoded) == {"type": "settings.save", "key": "abc"}

    # Rejects non-dict JSON, malformed JSON, and non-string inputs cleanly
    assert parse_web_message_json("[1, 2, 3]") is None
    assert parse_web_message_json(json.dumps("[1, 2, 3]")) is None
    assert parse_web_message_json('"plain string not json"') is None
    assert parse_web_message_json("42") is None
    assert parse_web_message_json("null") is None
    assert parse_web_message_json("{broken") is None
    assert parse_web_message_json(None) is None  # type: ignore[arg-type]


def test_wm_app_message_ids_are_distinct_and_match_contract():
    assert WM_APP_DEFERRED_FOCUS == 0x8000 + 42
    assert WM_APP_CRASH_FALLBACK == 0x8000 + 43
    assert len({WM_APP_DEFERRED_FOCUS, WM_APP_CRASH_FALLBACK, WM_APP_REQUEST_FOCUS, WM_APP_DISPATCH_QUEUE}) == 4


def test_interactive_focus_default_request_focus_and_show_activate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html></html>", encoding="utf-8")

    # Interactive focus is enabled by default so users can type immediately on click
    host = WebView2GlassHost(html)
    assert host._interactive_focus_enabled is True
    assert should_activate_on_click(True, []) is True
    assert should_activate_on_click(True, [(40, 8, 520, 48)], (100, 20)) is True
    assert should_activate_on_click(True, [(40, 8, 520, 48)], (10, 20)) is False
    assert should_activate_on_click(True, [(40, 8, 520, 48)], None) is False
    assert should_activate_on_click(False, []) is False
    assert should_activate_on_click(False, [(40, 8, 520, 48)], (100, 20)) is False

    # handle_request_focus clears WS_EX_NOACTIVATE, calls SetForegroundWindow + SetFocus,
    # restores WS_EX_NOACTIVATE, and posts deferred WM_APP_DEFERRED_FOCUS -> MoveFocus(0).
    calls: list[tuple[str, Any]] = []
    style_box = {"ex": GLASS_WINDOW_EX_STYLE}

    class _FakeUser32:
        def GetWindowLongW(self, hwnd: int, idx: int) -> int:
            calls.append(("GetWindowLongW", (hwnd, idx)))
            assert idx == GWL_EXSTYLE
            return style_box["ex"]

        def SetWindowLongW(self, hwnd: int, idx: int, val: int) -> int:
            prev = style_box["ex"]
            style_box["ex"] = val
            calls.append(("SetWindowLongW", (hwnd, idx, val)))
            return prev

        def SetForegroundWindow(self, hwnd: int) -> int:
            calls.append(("SetForegroundWindow", (hwnd, bool(style_box["ex"] & WS_EX_NOACTIVATE))))
            return 1

        def SetFocus(self, hwnd: int) -> int:
            calls.append(("SetFocus", (hwnd, bool(style_box["ex"] & WS_EX_NOACTIVATE))))
            return hwnd

        def ShowWindow(self, hwnd: int, cmd: int) -> int:
            calls.append(("ShowWindow", (hwnd, cmd)))
            return 1

        def PostMessageW(self, hwnd: int, msg: int, wp: int, lp: int) -> int:
            calls.append(("PostMessageW", (hwnd, msg, wp, lp)))
            return 1

    fake_u32 = _FakeUser32()
    handle_request_focus(0x2222, user32=fake_u32, post_deferred_focus=True)
    assert style_box["ex"] == GLASS_WINDOW_EX_STYLE
    assert calls == [
        ("GetWindowLongW", (0x2222, GWL_EXSTYLE)),
        ("SetWindowLongW", (0x2222, GWL_EXSTYLE, GLASS_WINDOW_EX_STYLE & ~WS_EX_NOACTIVATE)),
        ("SetForegroundWindow", (0x2222, False)),
        ("SetFocus", (0x2222, False)),
        ("SetWindowLongW", (0x2222, GWL_EXSTYLE, GLASS_WINDOW_EX_STYLE)),
        ("PostMessageW", (0x2222, WM_APP_DEFERRED_FOCUS, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC, 0)),
    ]

    # request_focus() posts WM_APP_REQUEST_FOCUS; show(activate=True) uses SW_SHOW + focus;
    # show(activate=False) uses passive SW_SHOWNOACTIVATE without activating focus.
    monkeypatch.setattr(wv2, "IS_WIN", True)
    monkeypatch.setattr(wv2, "_win_dll", lambda name, **_kw: fake_u32)

    calls.clear()
    host._hwnd = 0x3333
    host.request_focus()
    assert calls == [("PostMessageW", (0x3333, WM_APP_REQUEST_FOCUS, 0, 0))]

    calls.clear()
    host.show(activate=False)
    host._drain_sta_queue()
    assert ("ShowWindow", (0x3333, SW_SHOWNOACTIVATE)) in calls
    assert not any(name == "SetForegroundWindow" for name, _ in calls)

    calls.clear()
    host.show(activate=True)
    host._drain_sta_queue()
    assert ("ShowWindow", (0x3333, SW_SHOW)) in calls
    assert ("SetForegroundWindow", (0x3333, False)) in calls
    assert (
        "PostMessageW",
        (0x3333, WM_APP_DEFERRED_FOCUS, COREWEBVIEW2_MOVE_FOCUS_REASON_PROGRAMMATIC, 0),
    ) in calls

    # Win32PillFallback.request_focus() & show(activate=True/False)
    pill = Win32PillFallback()
    pill.hwnd = 0x4444
    calls.clear()
    pill.request_focus()
    assert calls == [("PostMessageW", (0x4444, WM_APP_REQUEST_FOCUS, 0, 0))]

    calls.clear()
    pill.show(activate=False)
    assert calls == [("ShowWindow", (0x4444, SW_SHOWNOACTIVATE))]

    calls.clear()
    pill.show(activate=True)
    assert calls == [
        ("ShowWindow", (0x4444, SW_SHOW)),
        ("PostMessageW", (0x4444, WM_APP_REQUEST_FOCUS, 0, 0)),
    ]


def test_crash_loop_posts_deferred_wm_app_crash_fallback_without_clearing_pins(tmp_path: Path):
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html></html>", encoding="utf-8")

    fallback_reasons: list[str] = []
    close_calls: list[bool] = []
    host = WebView2GlassHost(
        html,
        on_fallback=fallback_reasons.append,
        on_close=lambda: close_calls.append(True),
        runtime_checker=lambda: True,
        loader_finder=lambda: tmp_path / "WebView2Loader.dll",
    )

    closed_flags: list[bool] = []
    ctrl = _MockCOMObject(num_slots=32)
    ctrl.set_slot(VTABLE_CTRL_CLOSE, lambda _t: closed_flags.append(True) or S_OK, HRESULT, ())
    wv = _MockCOMObject(num_slots=64)

    # Simulate an active ProcessFailed COM handler pinned in host._pins + an active native HWND.
    pf_ptr = host._pins.create_handler(
        (IID_ICoreWebView2ProcessFailedEventHandler,),
        lambda _s, _a: S_OK,
        (ctypes.c_void_p, ctypes.c_void_p),
    )
    host._running = True
    host._hwnd = 0x5678
    host._ctrl_ptr = ctrl.ptr
    host._webview_ptr = wv.ptr
    host.post_json({"type": "state", "state": "acting", "action_status": "Recovering"})

    posted: list[tuple[int, int, int, int]] = []
    # 1st crash: below threshold
    assert (
        host.handle_process_failed(
            COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
            now=10.0,
            post_message=lambda h, m, w, lp: posted.append((h, m, w, lp)),
        )
        is False
    )
    assert posted == []
    assert host._fallback_triggered is False

    # 2nd crash within 60s: trips guard, posts WM_APP_CRASH_FALLBACK, and MUST NOT release objects or clear pins!
    assert (
        host.handle_process_failed(
            COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
            now=20.0,
            post_message=lambda h, m, w, lp: posted.append((h, m, w, lp)),
        )
        is True
    )
    assert host._fallback_triggered is True
    assert posted == [(0x5678, WM_APP_CRASH_FALLBACK, COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED, 0)]
    assert closed_flags == []
    assert ctrl.release_calls == 0
    assert wv.release_calls == 0
    assert host._pins.is_pinned(pf_ptr) is True
    assert host._pins.pinned_count == 1
    assert host.backend_name == "webview2"
    assert fallback_reasons == []

    # Simulate STA WndProc processing WM_APP_CRASH_FALLBACK AFTER _on_process_failed returned S_OK.
    destroyed: list[bool] = []
    fb = host._handle_crash_fallback(
        COREWEBVIEW2_PROCESS_FAILED_KIND_RENDER_PROCESS_EXITED,
        destroy_hwnd=lambda: destroyed.append(True),
    )
    assert isinstance(fb, Win32PillFallback)
    assert closed_flags == [True]
    assert ctrl.release_calls == 1
    assert wv.release_calls == 1
    assert destroyed == [True]
    assert host.backend_name == "win32_pill"
    assert host.fallback is fb
    assert fb.status_text == "Recovering"
    assert len(fallback_reasons) == 1
    assert "webview2_crash_loop" in fallback_reasons[0]
    # Pins MUST STILL remain alive until final STA teardown (never cleared inside _release_webview2_objects)!
    assert host._pins.is_pinned(pf_ptr) is True
    assert host._pins.pinned_count == 1
    # Internal crash-fallback transition MUST NOT invoke on_close!
    assert close_calls == []

    # Final shutdown clears pins cleanly.
    host.stop()
    assert host._pins.pinned_count == 0
    assert close_calls == []


def test_capture_exclusion_gated_on_win10_build_19041(tmp_path: Path):
    affinity_calls: list[tuple[int, int]] = []

    class _FakeUser32:
        def SetWindowDisplayAffinity(self, hwnd: int, flags: int) -> int:
            affinity_calls.append((hwnd, flags))
            return 1

    u32 = _FakeUser32()

    # Build >= 19041 applies WDA_EXCLUDEFROMCAPTURE (0x11)
    assert apply_capture_exclusion(0x1001, exclude_capture=True, build=19041, user32=u32, env={}) is True
    assert apply_capture_exclusion(0x1002, exclude_capture=True, build=22631, user32=u32, env={}) is True
    assert affinity_calls == [(0x1001, WDA_EXCLUDEFROMCAPTURE), (0x1002, WDA_EXCLUDEFROMCAPTURE)]
    assert WDA_EXCLUDEFROMCAPTURE == 0x11

    # Build < 19041 skips SetWindowDisplayAffinity
    affinity_calls.clear()
    assert apply_capture_exclusion(0x1003, exclude_capture=True, build=18363, user32=u32, env={}) is False
    # exclude_capture=False skips
    assert apply_capture_exclusion(0x1004, exclude_capture=False, build=22631, user32=u32, env={}) is False
    # SIMMY_ALLOW_CAPTURE_TEST=1 skips
    assert (
        apply_capture_exclusion(
            0x1005,
            exclude_capture=True,
            build=22631,
            user32=u32,
            env={"SIMMY_ALLOW_CAPTURE_TEST": "1"},
        )
        is False
    )
    assert affinity_calls == []

    # Host & fallback default to exclude_capture=True and propagate override
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html></html>", encoding="utf-8")
    h1 = WebView2GlassHost(html)
    assert h1.exclude_capture is True
    h2 = WebView2GlassHost(html, exclude_capture=False, runtime_checker=lambda: False)
    assert h2.exclude_capture is False
    h2.start()
    assert h2.fallback is not None
    assert h2.fallback.exclude_capture is False
    h2.stop()


def test_extract_wheel_delta_u32_sign_extends_negative_deltas():
    # -120 in high word (0xFF88) with/without low-word MK_* flags -> 0xFFFFFF88 (not +65416)
    assert extract_wheel_delta_u32(0xFF88 << 16) == 0xFFFFFF88
    assert extract_wheel_delta_u32((0xFF88 << 16) | 0x0008) == 0xFFFFFF88
    # +120 in high word -> 120
    assert extract_wheel_delta_u32(120 << 16) == 120
    assert extract_wheel_delta_u32((120 << 16) | 0x0004) == 120
    # Boundaries
    assert extract_wheel_delta_u32(0) == 0
    assert extract_wheel_delta_u32(0x8000 << 16) == 0xFFFF8000
    assert extract_wheel_delta_u32(0x7FFF << 16) == 0x7FFF


def test_win11_backdrop_compositor_partial_failure_cleans_up_and_pairs_rouninitialize(
    monkeypatch: pytest.MonkeyPatch,
):
    dqc = _MockCOMObject(num_slots=16)
    insp = _MockCOMObject(num_slots=32)
    comp = _MockCOMObject(num_slots=32)
    interop = _MockCOMObject(num_slots=16)
    desktop_target = _MockCOMObject(num_slots=16)

    insp.register_qi(IID_ICompositor, comp)
    comp.register_qi(IID_ICompositorDesktopInterop, interop)

    def _create_target(_this: int, _hwnd: int, _topmost: int, out_ppv: Any) -> int:
        out_ppv[0] = desktop_target.ptr
        return S_OK

    # Force failure at step 4 (CreateContainerVisual) AFTER dqc, compositor, and desktop_target exist!
    interop.set_slot(
        VTABLE_COMPOSITOR_DESKTOP_INTEROP_CREATE_TARGET,
        _create_target,
        HRESULT,
        (ctypes.c_void_p, INT, ctypes.POINTER(ctypes.c_void_p)),
    )
    comp.set_slot(
        VTABLE_COMPOSITOR_CREATE_CONTAINER_VISUAL,
        lambda _this, _out: E_FAIL,
        HRESULT,
        (ctypes.POINTER(ctypes.c_void_p),),
    )

    ro_events: list[str] = []

    class _FakeCoreMessaging:
        def CreateDispatcherQueueController(self, _opts: Any, out_ppv: Any) -> int:
            out_ppv._obj.value = dqc.ptr
            return S_OK

    class _FakeCombase:
        def __init__(self, ro_hr: int) -> None:
            self._ro_hr = ro_hr

        def RoInitialize(self, _mode: int) -> int:
            ro_events.append(f"RoInitialize:{self._ro_hr}")
            return self._ro_hr

        def RoUninitialize(self) -> None:
            ro_events.append("RoUninitialize")

        def WindowsCreateString(self, _text: str, _length: int, out_hstr: Any) -> int:
            out_hstr._obj.value = 0x111
            return S_OK

        def WindowsDeleteString(self, _hstr: Any) -> int:
            return S_OK

        def RoActivateInstance(self, _hstr: Any, out_insp: Any) -> int:
            out_insp._obj.value = insp.ptr
            return S_OK

    class _FakeDwm:
        def DwmSetWindowAttribute(self, *_args: Any) -> int:
            return S_OK

    fake_combase = _FakeCombase(S_OK)

    def _fake_win_dll(name: str, **_kw: Any) -> Any:
        if name == "CoreMessaging":
            return _FakeCoreMessaging()
        if name == "combase":
            return fake_combase
        if name == "dwmapi":
            return _FakeDwm()
        raise OSError(name)

    monkeypatch.setattr(wv2, "_win_dll", _fake_win_dll)

    compositor = Win11BackdropCompositor(0x9999, 640, 64)
    assert compositor._init_win11_host_backdrop() == 0
    # Every partially acquired pointer MUST be released and zeroed so DComp fallback never hits ALREADY_COMPOSED!
    assert compositor._dqc_ptr == 0
    assert compositor._compositor_ptr == 0
    assert compositor._desktop_target_ptr == 0
    assert dqc.release_calls == 1
    assert comp.release_calls >= 1
    assert desktop_target.release_calls == 1
    assert ro_events == ["RoInitialize:0", "RoUninitialize"]

    # Also verify S_FALSE (1) pairs RoUninitialize, while failed RoInitialize (E_FAIL) does NOT.
    ro_events.clear()
    fake_combase = _FakeCombase(S_FALSE)
    compositor2 = Win11BackdropCompositor(0x9999, 640, 64)
    assert compositor2._init_win11_host_backdrop() == 0
    assert ro_events == ["RoInitialize:1", "RoUninitialize"]

    ro_events.clear()
    fake_combase = _FakeCombase(E_FAIL)
    compositor3 = Win11BackdropCompositor(0x9999, 640, 64)
    assert compositor3._init_win11_host_backdrop() == 0
    assert ro_events == [f"RoInitialize:{E_FAIL}"]


def test_attach_root_visual_calls_dcomp_commit_after_put_root_visual_target():
    order: list[tuple[str, Any]] = []
    comp_ctrl = _MockCOMObject(num_slots=16)
    dcomp_dev = _MockCOMObject(num_slots=16)

    comp_ctrl.set_slot(
        VTABLE_COMP_PUT_ROOT_VISUAL_TARGET,
        lambda _this, vis: order.append(("put_RootVisualTarget", int(vis or 0))) or S_OK,
        HRESULT,
        (ctypes.c_void_p,),
    )
    dcomp_dev.set_slot(
        VTABLE_DCOMP_DEVICE_COMMIT,
        lambda _this: order.append(("Commit", None)) or S_OK,
        HRESULT,
        (),
    )

    compositor = Win11BackdropCompositor(0x7777, 640, 64)
    compositor._dcomp_device_ptr = dcomp_dev.ptr

    hr = attach_root_visual_and_commit(comp_ctrl.ptr, 0xCAFE, compositor)
    assert hr == S_OK
    assert order == [
        ("put_RootVisualTarget", 0xCAFE),
        ("Commit", None),
    ]
    compositor._dcomp_device_ptr = 0


def test_suspend_webview_idle_default_pin_table_keeps_async_callback_pinned():
    ctrl = _MockCOMObject(num_slots=32)
    wv = _MockCOMObject(num_slots=128)
    wv3 = _MockCOMObject(num_slots=128)
    wv.register_qi(IID_ICoreWebView2_3, wv3)

    ctrl.set_slot(VTABLE_CTRL_PUT_IS_VISIBLE, lambda _t, _v: S_OK, HRESULT, (INT,))
    captured: list[int] = []

    def _try_suspend_async(_this: int, handler_ptr: int) -> int:
        # Simulate WebView2 AddRef'ing the handler and returning asynchronously before invoking it.
        _com_call(handler_ptr, VTABLE_IUNKNOWN_ADDREF, ULONG, ())
        captured.append(int(handler_ptr))
        return S_OK

    wv3.set_slot(VTABLE_WV2_3_TRY_SUSPEND, _try_suspend_async, HRESULT, (ctypes.c_void_p,))

    done: list[bool] = []
    res = suspend_webview_idle(ctrl.ptr, wv.ptr, pin_table=None, on_suspended=done.append)
    assert res["hidden"] is True
    assert res["try_suspend_hr"] == S_OK
    assert len(captured) == 1
    handler_ptr = captured[0]

    # Force GC: callback MUST still be pinned in module-level _GLOBAL_SUSPEND_PINS!
    gc.collect()
    assert _GLOBAL_SUSPEND_PINS.is_pinned(handler_ptr) is True
    assert _GLOBAL_SUSPEND_PINS.refcount(handler_ptr) == 1

    # Now WebView2 completes asynchronously -> Invoke + Release cleanly unpins it.
    assert int(_com_call(handler_ptr, VTABLE_HANDLER_INVOKE, HRESULT, (HRESULT, INT), S_OK, 1)) == S_OK
    assert int(_com_call(handler_ptr, VTABLE_IUNKNOWN_RELEASE, ULONG, ())) == 0
    assert done == [True]
    assert _GLOBAL_SUSPEND_PINS.is_pinned(handler_ptr) is False


def test_wm_windowposchanged_forwards_to_defwindowprocw():
    order: list[tuple[str, Any]] = []
    ctrl = _MockCOMObject(num_slots=32)
    ctrl.set_slot(
        VTABLE_CTRL_NOTIFY_PARENT_WINDOW_POSITION_CHANGED,
        lambda _this: order.append(("NotifyParentWindowPositionChanged", None)) or S_OK,
        HRESULT,
        (),
    )

    def _def_proc(hwnd: int, msg: int, wp: int, lp: int) -> int:
        order.append(("DefWindowProcW", (hwnd, msg, wp, lp)))
        return 77

    ret = handle_wm_windowposchanged(0x1111, 2, 3, controller_ptr=ctrl.ptr, def_window_proc=_def_proc)
    assert ret == 77
    assert order == [
        ("NotifyParentWindowPositionChanged", None),
        ("DefWindowProcW", (0x1111, WM_WINDOWPOSCHANGED, 2, 3)),
    ]

    # Still calls DefWindowProcW when controller_ptr is None
    order.clear()
    ret2 = handle_wm_windowposchanged(0x2222, 0, 0, controller_ptr=None, def_window_proc=_def_proc)
    assert ret2 == 77
    assert order == [("DefWindowProcW", (0x2222, WM_WINDOWPOSCHANGED, 0, 0))]


def test_on_close_fires_only_on_user_initiated_wm_close_not_stop_or_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(wv2, "IS_WIN", False)
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html></html>", encoding="utf-8")

    # 1. WebView2GlassHost user-initiated WM_CLOSE invokes on_close
    closed: list[str] = []
    destroyed: list[str] = []
    host = WebView2GlassHost(html, on_close=lambda: closed.append("glass"))
    host._running = True
    host._handle_wm_close(destroy_hwnd=lambda: destroyed.append("glass"))
    assert destroyed == ["glass"]
    assert closed == ["glass"]

    # 2. WebView2GlassHost explicit stop() suppresses on_close
    closed.clear()
    host2 = WebView2GlassHost(html, on_close=lambda: closed.append("glass2"))
    host2._running = True
    host2.stop()
    host2._handle_wm_close(destroy_hwnd=lambda: destroyed.append("glass2"))
    assert closed == []

    # 3. Win32PillFallback user-initiated WM_CLOSE invokes on_close
    pill_closed: list[str] = []
    pill = Win32PillFallback(on_close=lambda: pill_closed.append("pill"))
    pill.start()
    pill._handle_wm_close(destroy_hwnd=lambda: destroyed.append("pill"))
    assert pill_closed == ["pill"]

    # 4. Win32PillFallback explicit stop() suppresses on_close
    pill_closed.clear()
    pill2 = Win32PillFallback(on_close=lambda: pill_closed.append("pill2"))
    pill2.start()
    pill2.stop()
    pill2._handle_wm_close(destroy_hwnd=lambda: destroyed.append("pill2"))
    assert pill_closed == []


def test_devtools_disabled_by_default_and_initial_window_position(tmp_path: Path):
    settings = _MockCOMObject(num_slots=32)
    recorded: dict[str, int] = {}

    settings.set_slot(
        VTABLE_SETTINGS_PUT_IS_SCRIPT_ENABLED,
        lambda _t, v: recorded.__setitem__("script", v) or S_OK,
        HRESULT,
        (INT,),
    )
    settings.set_slot(
        VTABLE_SETTINGS_PUT_IS_WEB_MESSAGE_ENABLED,
        lambda _t, v: recorded.__setitem__("web_message", v) or S_OK,
        HRESULT,
        (INT,),
    )
    settings.set_slot(
        VTABLE_SETTINGS_PUT_IS_STATUS_BAR_ENABLED,
        lambda _t, v: recorded.__setitem__("status_bar", v) or S_OK,
        HRESULT,
        (INT,),
    )
    settings.set_slot(
        VTABLE_SETTINGS_PUT_ARE_DEV_TOOLS_ENABLED,
        lambda _t, v: recorded.__setitem__("dev_tools", v) or S_OK,
        HRESULT,
        (INT,),
    )
    settings.set_slot(
        VTABLE_SETTINGS_PUT_ARE_DEFAULT_CONTEXT_MENUS_ENABLED,
        lambda _t, v: recorded.__setitem__("context_menus", v) or S_OK,
        HRESULT,
        (INT,),
    )
    settings.set_slot(
        VTABLE_SETTINGS_PUT_IS_ZOOM_CONTROL_ENABLED,
        lambda _t, v: recorded.__setitem__("zoom", v) or S_OK,
        HRESULT,
        (INT,),
    )

    configure_webview2_settings(settings.ptr, env={})
    assert recorded == {
        "script": 1,
        "web_message": 1,
        "status_bar": 0,
        "dev_tools": 0,
        "context_menus": 0,
        "zoom": 0,
    }

    recorded.clear()
    configure_webview2_settings(settings.ptr, env={"SIMMY_DEVTOOLS": "1"})
    assert recorded["dev_tools"] == 1

    # WebView2GlassHost accepts optional x/y so window spawns directly at saved window_pos
    html = tmp_path / "simmy_glass.html"
    html.write_text("<html></html>", encoding="utf-8")
    host = WebView2GlassHost(html, x=320, y=180, runtime_checker=lambda: False)
    assert host.position == (320, 180)
    host.start()
    assert host.fallback is not None
    assert host.fallback.position == (320, 180)
    host.stop()


# ===========================================================================
# 8. CI AST Rules: No `.emit` / `.request` and No Bare `LoadLibraryW`
# ===========================================================================


def test_win_webview2_ast_forbids_emit_request_and_bare_loadlibraryw():
    src_path = REPO_ROOT / "src" / "simmy" / "win_webview2.py"
    source = src_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(src_path))

    forbidden_methods = {"emit", "request"}
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name not in forbidden_methods, f"forbidden method name {node.name!r} at line {node.lineno}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in forbidden_methods, (
                f"forbidden attribute call .{node.func.attr}(...) at line {node.lineno}"
            )
            assert node.func.attr != "LoadLibraryW", f"bare LoadLibraryW forbidden at line {node.lineno}"
        elif isinstance(node, ast.Attribute):
            assert node.attr != "LoadLibraryW", f"bare LoadLibraryW attribute access at line {node.lineno}"
    assert "LoadLibraryExW" in source
    assert isinstance(wv2.__doc__, str)
