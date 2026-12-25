"""Comprehensive cross-platform ABI, OS build gating, ghost-cursor kinematics,
click-ripple, mock-COM DirectComposition, VRAM Trim, device-lost recovery,
frame-diffed GDI fallback, and performance tests for ``simmy.win_dcomp``."""

from __future__ import annotations

import ast
import ctypes
import math
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from simmy import win_dcomp
from simmy.win_dcomp import (
    BITMAPINFO,
    BITMAPINFOHEADER,
    BLENDFUNCTION,
    CURSOR_SPRITE_SIZE,
    D2D1_COLOR_F,
    D2D1_MATRIX_3X2_F,
    D2D1_RECT_F,
    D2DERR_RECREATE_TARGET,
    D3D11_BOX,
    D3D11_CREATE_DEVICE_BGRA_SUPPORT,
    DWMWA_USE_HOSTBACKDROPBRUSH,
    DXGI_ALPHA_MODE_PREMULTIPLIED,
    DXGI_ERROR_DEVICE_REMOVED,
    DXGI_ERROR_DEVICE_RESET,
    DXGI_FORMAT_B8G8R8A8_UNORM,
    LWA_ALPHA,
    MOOD_PALETTES,
    OVERLAY_EX_STYLE_DCOMP,
    OVERLAY_EX_STYLE_GDI,
    OverlayAnnotation,
    POINT,
    RECT,
    RIPPLE_DIRTY_SIZE,
    RTL_OSVERSIONINFOEXW,
    RTL_OSVERSIONINFOW,
    SIZE,
    S_OK,
    VTABLE_DCOMP_DEVICE_COMMIT,
    VTABLE_DCOMP_DEVICE_CREATE_ANIMATION,
    VTABLE_DCOMP_DEVICE_CREATE_SCALE_TRANSFORM,
    VTABLE_DCOMP_DEVICE_CREATE_SURFACE,
    VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HANDLE,
    VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HWND,
    VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND,
    VTABLE_DCOMP_DEVICE_CREATE_TRANSLATE_TRANSFORM,
    VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE,
    VTABLE_DCOMP_DEVICE_CREATE_VISUAL,
    VTABLE_DCOMP_DEVICE_GET_FRAME_STATISTICS,
    VTABLE_DCOMP_DEVICE_WAIT_FOR_COMMIT_COMPLETION,
    VTABLE_DCOMP_SURFACE_BEGIN_DRAW,
    VTABLE_DCOMP_SURFACE_END_DRAW,
    VTABLE_DCOMP_SURFACE_RESUME_DRAW,
    VTABLE_DCOMP_SURFACE_SCROLL,
    VTABLE_DCOMP_SURFACE_SUSPEND_DRAW,
    VTABLE_DCOMP_TARGET_SET_ROOT,
    VTABLE_DCOMP_VIRTUAL_SURFACE_RESIZE,
    VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM,
    VTABLE_DCOMP_VISUAL_ADD_VISUAL,
    VTABLE_DCOMP_VISUAL_REMOVE_ALL_VISUALS,
    VTABLE_DCOMP_VISUAL_REMOVE_VISUAL,
    VTABLE_DCOMP_VISUAL_SET_CONTENT,
    VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT,
    VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT,
    VTABLE_IUNKNOWN_RELEASE,
    WDA_EXCLUDEFROMCAPTURE,
    WS_EX_LAYERED,
    WS_EX_NOACTIVATE,
    WS_EX_NOREDIRECTIONBITMAP,
    WS_EX_TOOLWINDOW,
    WS_EX_TOPMOST,
    WS_EX_TRANSPARENT,
    ClickRippleState,
    DirectCompositionOverlay,
    DirectCompositionTree,
    FrameDiffGDIFallback,
    GhostCursorState,
    IDCompositionDeviceVTable,
    IDCompositionSurfaceVTable,
    IDCompositionTargetVTable,
    IDCompositionVirtualSurfaceVTable,
    IDCompositionVisualVTable,
    IID_ID2D1DeviceContext,
    IID_IDCompositionDesktopDevice,
    IID_IDCompositionDevice,
    IID_IDCompositionSurface,
    IID_IDCompositionTarget,
    IID_IDCompositionVirtualSurface,
    IID_IDCompositionVisual,
    IID_IDXGIDevice,
    IID_IDXGISurface,
    WindowsVersion,
    apply_overlay_window_attributes,
    clamp01,
    compute_bgra_dirty_bbox,
    ease_out_cubic,
    get_windows_build,
    get_windows_version,
    glide_duration_ms,
    is_device_lost_hr,
    render_ghost_cursor_sprite,
    render_mood_cursor_sprite,
    supports_exclude_from_capture,
    supports_host_backdrop_brush,
)
from simmy.win_wic import GUID, RawImage

REPO_ROOT = Path(__file__).resolve().parent.parent
WIN_DCOMP_SRC = REPO_ROOT / "src" / "simmy" / "win_dcomp.py"


# ===========================================================================
# 1. Cross-Platform WinSDK ABI Structs, Constants, COM GUIDs & Vtable Slots
# ===========================================================================


def test_abi_struct_sizes_and_offsets():
    # RTL_OSVERSIONINFOW MUST be 276 bytes and RTL_OSVERSIONINFOEXW MUST be 284 bytes on BOTH Linux and Windows
    assert ctypes.sizeof(RTL_OSVERSIONINFOW) == 276
    assert ctypes.sizeof(RTL_OSVERSIONINFOEXW) == 284
    assert RTL_OSVERSIONINFOEXW is not RTL_OSVERSIONINFOW

    assert RTL_OSVERSIONINFOW.dwOSVersionInfoSize.offset == 0
    assert RTL_OSVERSIONINFOW.dwMajorVersion.offset == 4
    assert RTL_OSVERSIONINFOW.dwMinorVersion.offset == 8
    assert RTL_OSVERSIONINFOW.dwBuildNumber.offset == 12
    assert RTL_OSVERSIONINFOW.dwPlatformId.offset == 16
    assert RTL_OSVERSIONINFOW.szCSDVersion.offset == 20

    assert RTL_OSVERSIONINFOEXW.dwOSVersionInfoSize.offset == 0
    assert RTL_OSVERSIONINFOEXW.dwMajorVersion.offset == 4
    assert RTL_OSVERSIONINFOEXW.dwMinorVersion.offset == 8
    assert RTL_OSVERSIONINFOEXW.dwBuildNumber.offset == 12
    assert RTL_OSVERSIONINFOEXW.dwPlatformId.offset == 16
    assert RTL_OSVERSIONINFOEXW.szCSDVersion.offset == 20
    assert RTL_OSVERSIONINFOEXW.wServicePackMajor.offset == 276
    assert RTL_OSVERSIONINFOEXW.wServicePackMinor.offset == 278
    assert RTL_OSVERSIONINFOEXW.wSuiteMask.offset == 280
    assert RTL_OSVERSIONINFOEXW.wProductType.offset == 282
    assert RTL_OSVERSIONINFOEXW.wReserved.offset == 283

    # Core Win32 & Direct2D fixed-size ABI structures
    assert ctypes.sizeof(RECT) == 16
    assert ctypes.sizeof(POINT) == 8
    assert ctypes.sizeof(SIZE) == 8
    assert ctypes.sizeof(D2D1_RECT_F) == 16
    assert ctypes.sizeof(D2D1_COLOR_F) == 16
    assert ctypes.sizeof(D2D1_MATRIX_3X2_F) == 24
    assert ctypes.sizeof(D3D11_BOX) == 24
    assert ctypes.sizeof(BITMAPINFOHEADER) == 40
    assert ctypes.sizeof(BITMAPINFO) == 44
    assert ctypes.sizeof(BLENDFUNCTION) == 4


def test_winsdk_com_guids_and_constants():
    expected_guids = [
        (IID_IDXGIDevice, "{54ec77fa-1377-44e6-8c32-88fd5f44c84c}"),
        (IID_IDCompositionDevice, "{c37ea93a-e7aa-450d-b16f-9746cb0407f3}"),
        (IID_IDCompositionDesktopDevice, "{5f4633fe-1e08-4cb8-8c75-ce24333f5602}"),
        (IID_IDCompositionTarget, "{eacdd04c-117e-4e17-88f4-d1b12b0e3d89}"),
        (IID_IDCompositionVisual, "{4d93059d-097b-4651-9a60-f0f25116e2f3}"),
        (IID_IDCompositionSurface, "{bb8a4953-2c99-4f5a-96f5-4819027fa3ac}"),
        (IID_IDCompositionVirtualSurface, "{ae471c51-5f53-4a24-8d3e-d0c39c30b3f0}"),
        (IID_ID2D1DeviceContext, "{e8f7fe7a-191c-466d-ad95-975678bda998}"),
        (IID_IDXGISurface, "{cafcb56c-6ac3-4889-bf47-9e23bbd260ec}"),
    ]
    seen_bytes: set[bytes] = set()
    for guid, text in expected_guids:
        assert isinstance(guid, GUID)
        ref = GUID.from_string(text)
        raw = guid.to_bytes()
        assert len(raw) == 16
        assert raw == ref.to_bytes()
        seen_bytes.add(raw)
    assert len(seen_bytes) == len(expected_guids)

    assert D3D11_CREATE_DEVICE_BGRA_SUPPORT == 0x20
    assert DXGI_FORMAT_B8G8R8A8_UNORM == 87
    assert DXGI_ALPHA_MODE_PREMULTIPLIED == 1
    assert DXGI_ERROR_DEVICE_REMOVED == -2005270523
    assert DXGI_ERROR_DEVICE_RESET == -2005270521
    assert D2DERR_RECREATE_TARGET == -2003238900
    assert DWMWA_USE_HOSTBACKDROPBRUSH == 17
    assert WDA_EXCLUDEFROMCAPTURE == 0x11
    assert LWA_ALPHA == 0x2


def test_exact_dcomp_vtable_slots():
    # IDCompositionDevice (verified against WinSDK dcomp.h)
    assert VTABLE_DCOMP_DEVICE_COMMIT == 3
    assert VTABLE_DCOMP_DEVICE_WAIT_FOR_COMMIT_COMPLETION == 4
    assert VTABLE_DCOMP_DEVICE_GET_FRAME_STATISTICS == 5
    assert VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND == 6
    assert VTABLE_DCOMP_DEVICE_CREATE_VISUAL == 7
    assert VTABLE_DCOMP_DEVICE_CREATE_SURFACE == 8
    assert VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE == 9
    assert VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HANDLE == 10
    assert VTABLE_DCOMP_DEVICE_CREATE_SURFACE_FROM_HWND == 11
    assert VTABLE_DCOMP_DEVICE_CREATE_TRANSLATE_TRANSFORM == 12
    assert VTABLE_DCOMP_DEVICE_CREATE_SCALE_TRANSFORM == 13
    assert VTABLE_DCOMP_DEVICE_CREATE_ANIMATION == 25

    assert IDCompositionDeviceVTable.Commit == 3
    assert IDCompositionDeviceVTable.CreateTargetForHwnd == 6
    assert IDCompositionDeviceVTable.CreateVisual == 7
    assert IDCompositionDeviceVTable.CreateVirtualSurface == 9
    assert IDCompositionDeviceVTable.CreateAnimation == 25

    # IDCompositionTarget
    assert VTABLE_DCOMP_TARGET_SET_ROOT == 3
    assert IDCompositionTargetVTable.SetRoot == 3

    # IDCompositionVisual
    assert VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT == 4
    assert VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT == 6
    assert VTABLE_DCOMP_VISUAL_SET_CONTENT == 15
    assert VTABLE_DCOMP_VISUAL_ADD_VISUAL == 16
    assert VTABLE_DCOMP_VISUAL_REMOVE_VISUAL == 17
    assert VTABLE_DCOMP_VISUAL_REMOVE_ALL_VISUALS == 18

    assert IDCompositionVisualVTable.SetOffsetX_Float == 4
    assert IDCompositionVisualVTable.SetOffsetY_Float == 6
    assert IDCompositionVisualVTable.SetContent == 15
    assert IDCompositionVisualVTable.AddVisual == 16

    # IDCompositionSurface (3..7 including Scroll) & IDCompositionVirtualSurface (8..9)
    assert VTABLE_DCOMP_SURFACE_BEGIN_DRAW == 3
    assert VTABLE_DCOMP_SURFACE_END_DRAW == 4
    assert VTABLE_DCOMP_SURFACE_SUSPEND_DRAW == 5
    assert VTABLE_DCOMP_SURFACE_RESUME_DRAW == 6
    assert VTABLE_DCOMP_SURFACE_SCROLL == 7
    assert VTABLE_DCOMP_VIRTUAL_SURFACE_RESIZE == 8
    assert VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM == 9

    assert IDCompositionSurfaceVTable.BeginDraw == 3
    assert IDCompositionSurfaceVTable.EndDraw == 4
    assert IDCompositionSurfaceVTable.Scroll == 7
    assert IDCompositionVirtualSurfaceVTable.Scroll == 7
    assert IDCompositionVirtualSurfaceVTable.Resize == 8
    assert IDCompositionVirtualSurfaceVTable.Trim == 9


def test_dll_configurators_bind_explicit_signatures():
    class DummyFn:
        argtypes: Any = None
        restype: Any = None

    class DummyDll:
        def __getattr__(self, name: str) -> DummyFn:
            fn = DummyFn()
            setattr(self, name, fn)
            return fn

    ntdll = win_dcomp._configure_ntdll(DummyDll())
    assert len(ntdll.RtlGetVersion.argtypes) == 1
    assert ntdll.RtlGetVersion.restype is ctypes.c_int32

    k = win_dcomp._configure_kernel32(DummyDll())
    assert k.GetModuleHandleW.argtypes == [ctypes.c_wchar_p]
    assert k.GetModuleHandleW.restype is ctypes.c_void_p

    u = win_dcomp._configure_user32(DummyDll())
    assert u.RegisterClassW.argtypes == [ctypes.c_void_p]
    assert u.RegisterClassW.restype is ctypes.c_uint16
    assert u.UnregisterClassW.argtypes == [ctypes.c_wchar_p, ctypes.c_void_p]
    assert u.UnregisterClassW.restype is ctypes.c_int
    assert len(u.CreateWindowExW.argtypes) == 12
    assert u.CreateWindowExW.restype is ctypes.c_void_p
    assert u.DefWindowProcW.argtypes == [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t]
    assert u.DefWindowProcW.restype is ctypes.c_ssize_t
    assert u.DestroyWindow.argtypes == [ctypes.c_void_p]
    assert u.PostMessageW.argtypes == [ctypes.c_void_p, ctypes.c_uint32, ctypes.c_size_t, ctypes.c_ssize_t]
    assert u.PostMessageW.restype is ctypes.c_int
    assert u.PostQuitMessage.argtypes == [ctypes.c_int]
    assert u.PostQuitMessage.restype is None
    assert len(u.PeekMessageW.argtypes) == 5
    assert u.TranslateMessage.argtypes == [ctypes.c_void_p]
    assert u.DispatchMessageW.argtypes == [ctypes.c_void_p]
    assert u.DispatchMessageW.restype is ctypes.c_ssize_t
    assert u.ShowWindow.argtypes == [ctypes.c_void_p, ctypes.c_int]
    assert len(u.SetWindowPos.argtypes) == 7
    assert len(u.SetLayeredWindowAttributes.argtypes) == 4
    assert len(u.SetWindowDisplayAffinity.argtypes) == 2
    assert len(u.UpdateLayeredWindow.argtypes) == 9
    assert u.GetSystemMetrics.argtypes == [ctypes.c_int]
    assert u.GetDC.restype is ctypes.c_void_p
    assert u.ReleaseDC.argtypes == [ctypes.c_void_p, ctypes.c_void_p]

    g = win_dcomp._configure_gdi32(DummyDll())
    assert g.CreateCompatibleDC.argtypes == [ctypes.c_void_p]
    assert g.CreateCompatibleDC.restype is ctypes.c_void_p
    assert len(g.CreateDIBSection.argtypes) == 6
    assert g.CreateDIBSection.restype is ctypes.c_void_p
    assert g.SelectObject.argtypes == [ctypes.c_void_p, ctypes.c_void_p]
    assert g.SelectObject.restype is ctypes.c_void_p
    assert g.DeleteObject.argtypes == [ctypes.c_void_p]
    assert g.DeleteDC.argtypes == [ctypes.c_void_p]

    d3d = win_dcomp._configure_d3d11(DummyDll())
    assert len(d3d.D3D11CreateDevice.argtypes) == 10

    dc = win_dcomp._configure_dcomp(DummyDll())
    assert len(dc.DCompositionCreateDevice.argtypes) == 3

    # Verify zero bare _load_win_dll(name) calls without explicit configurator
    source = WIN_DCOMP_SRC.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_load_win_dll":
            assert len(node.args) >= 2 or any(k.arg == "configurator" for k in node.keywords), (
                f"Bare _load_win_dll without configurator at line {node.lineno}"
            )


# ===========================================================================
# 2. OS Build Detection via ntdll!RtlGetVersion & Window Flag Gating
# ===========================================================================


def test_rtl_get_version_mock_and_non_windows():
    seen_sizes: list[int] = []

    class FakeNtdll:
        def RtlGetVersion(self, ptr: Any) -> int:
            info = ptr._obj
            seen_sizes.append(int(info.dwOSVersionInfoSize))
            info.dwMajorVersion = 10
            info.dwMinorVersion = 0
            info.dwBuildNumber = 22631
            return 0

    ver = get_windows_version(ntdll=FakeNtdll())
    assert seen_sizes == [276]
    assert ver == WindowsVersion(10, 0, 22631)
    assert get_windows_build(ntdll=FakeNtdll()) == 22631

    class FailingNtdll:
        def RtlGetVersion(self, ptr: Any) -> int:
            return -1073741811  # STATUS_INVALID_PARAMETER

    assert get_windows_version(ntdll=FailingNtdll()) == WindowsVersion(0, 0, 0)

    # On non-Windows default call returns (0, 0, 0) cleanly with zero DLL loads
    if not win_dcomp.IS_WIN:
        assert get_windows_version() == WindowsVersion(0, 0, 0)
        assert get_windows_build() == 0


def test_os_build_gates_and_capture_exclusion():
    # Win10 1909 (build 18363): WDA_EXCLUDEFROMCAPTURE MUST NOT be called!
    assert supports_exclude_from_capture(18363) is False
    assert supports_host_backdrop_brush(18363) is False

    # Win10 2004 (build 19041): WDA_EXCLUDEFROMCAPTURE supported; Win11 backdrop NOT yet
    assert supports_exclude_from_capture(19041) is True
    assert supports_host_backdrop_brush(19041) is False

    # Win11 21H2+ (build 22000): both supported
    assert supports_exclude_from_capture(22000) is True
    assert supports_host_backdrop_brush(22000) is True

    class MockUser32:
        def __init__(self) -> None:
            self.layered_calls: list[tuple[int, int, int, int]] = []
            self.affinity_calls: list[tuple[int, int]] = []

        def SetLayeredWindowAttributes(self, hwnd: int, key: int, alpha: int, flags: int) -> int:
            self.layered_calls.append((hwnd, key, alpha, flags))
            return 1

        def SetWindowDisplayAffinity(self, hwnd: int, affinity: int) -> int:
            self.affinity_calls.append((hwnd, affinity))
            return 1

    # Build 18363 -> SetLayeredWindowAttributes called, SetWindowDisplayAffinity NEVER called
    u_old = MockUser32()
    res_old = apply_overlay_window_attributes(0x1001, build=18363, exclude_capture=True, user32=u_old)
    assert res_old == {"layered": True, "capture_excluded": False}
    assert u_old.layered_calls == [(0x1001, 0, 255, LWA_ALPHA)]
    assert u_old.affinity_calls == []

    # Build 19041 -> both called with exact LWA_ALPHA=0x2 and WDA_EXCLUDEFROMCAPTURE=0x11
    u_2004 = MockUser32()
    res_2004 = apply_overlay_window_attributes(0x1002, build=19041, exclude_capture=True, user32=u_2004)
    assert res_2004 == {"layered": True, "capture_excluded": True}
    assert u_2004.layered_calls == [(0x1002, 0, 255, LWA_ALPHA)]
    assert u_2004.affinity_calls == [(0x1002, WDA_EXCLUDEFROMCAPTURE)]

    # Explicitly disabling capture exclusion skips SetWindowDisplayAffinity even on Win11
    u_opt_out = MockUser32()
    res_opt = apply_overlay_window_attributes(0x1003, build=22631, exclude_capture=False, user32=u_opt_out)
    assert res_opt == {"layered": True, "capture_excluded": False}
    assert u_opt_out.affinity_calls == []


def test_overlay_extended_window_style_flags():
    expected_dcomp = (
        WS_EX_NOREDIRECTIONBITMAP
        | WS_EX_LAYERED
        | WS_EX_TRANSPARENT
        | WS_EX_NOACTIVATE
        | WS_EX_TOPMOST
        | WS_EX_TOOLWINDOW
    )
    expected_gdi = WS_EX_LAYERED | WS_EX_TRANSPARENT | WS_EX_NOACTIVATE | WS_EX_TOPMOST | WS_EX_TOOLWINDOW

    assert OVERLAY_EX_STYLE_DCOMP == expected_dcomp
    assert OVERLAY_EX_STYLE_GDI == expected_gdi
    assert (OVERLAY_EX_STYLE_DCOMP & WS_EX_NOREDIRECTIONBITMAP) == WS_EX_NOREDIRECTIONBITMAP
    assert (OVERLAY_EX_STYLE_GDI & WS_EX_NOREDIRECTIONBITMAP) == 0
    assert (OVERLAY_EX_STYLE_DCOMP ^ OVERLAY_EX_STYLE_GDI) == WS_EX_NOREDIRECTIONBITMAP


# ===========================================================================
# 3. 144 FPS Ghost Cursor Kinematics, Click Ripples & 24x24 Sprite
# ===========================================================================


def test_ease_out_cubic_and_glide_duration():
    assert clamp01(-2.0) == 0.0
    assert clamp01(0.4) == 0.4
    assert clamp01(5.0) == 1.0
    assert clamp01(float("nan")) == 0.0

    assert ease_out_cubic(0.0) == 0.0
    assert ease_out_cubic(1.0) == 1.0
    assert math.isclose(ease_out_cubic(0.5), 0.875, rel_tol=1e-9)
    assert ease_out_cubic(-1.0) == 0.0
    assert ease_out_cubic(2.0) == 1.0

    # Strictly monotonic & decelerating
    samples = [ease_out_cubic(i / 20.0) for i in range(21)]
    assert all(samples[i] < samples[i + 1] for i in range(20))
    assert (samples[5] - samples[0]) > (samples[20] - samples[15])

    # Glide duration clamping [110..260 ms]
    assert glide_duration_ms(0.0) == 110.0
    assert glide_duration_ms(50.0) == 110.0
    assert math.isclose(glide_duration_ms(500.0), 180.0, rel_tol=1e-9)
    assert glide_duration_ms(1000.0) == 260.0
    assert glide_duration_ms(4000.0) == 260.0
    assert glide_duration_ms(-10.0) == 110.0


def test_ghost_cursor_state_kinematics_and_retarget():
    cur = GhostCursorState(x=100.0, y=100.0)
    cur.move_to(600.0, 100.0, now=10.0, label="Clicking Save")
    assert cur.visible is True
    assert cur.label == "Clicking Save"
    # dist = 500 px -> duration = 180 ms
    assert math.isclose(cur.duration_s, 0.180, rel_tol=1e-6)

    # At start
    x0, y0, moving0 = cur.sample(10.0)
    assert (x0, y0, moving0) == (100.0, 100.0, True)

    # At midpoint (t = 90 ms -> u = 0.5 -> ease = 0.875 -> x = 100 + 500*0.875 = 537.5)
    xm, ym, moving_m = cur.sample(10.090)
    assert math.isclose(xm, 537.5, rel_tol=1e-6)
    assert math.isclose(ym, 100.0, rel_tol=1e-6)
    assert moving_m is True

    # Mid-glide retarget smoothly continues from current position (537.5, 100.0)
    cur.move_to(537.5, 400.0, now=10.090)
    assert math.isclose(cur.start_x, 537.5, rel_tol=1e-6)
    assert math.isclose(cur.start_y, 100.0, rel_tol=1e-6)

    # Completion
    xf, yf, moving_f = cur.sample(11.0)
    assert math.isclose(xf, 537.5, rel_tol=1e-6)
    assert math.isclose(yf, 400.0, rel_tol=1e-6)
    assert moving_f is False


def test_click_ripple_kinematics_dirty_rect_and_render():
    ripple = ClickRippleState(x=320.0, y=240.0, start_t=0.0)
    rect = ripple.dirty_rect()
    assert rect == (284, 204, 356, 276)
    assert (rect[2] - rect[0], rect[3] - rect[1]) == (RIPPLE_DIRTY_SIZE, RIPPLE_DIRTY_SIZE) == (72, 72)

    r0, a0, active0 = ripple.sample(0.0)
    assert math.isclose(r0, 8.0, rel_tol=1e-9)
    assert a0 == 220
    assert active0 is True

    # Halfway (110 ms): u = 0.5 exactly -> ease_out_cubic(0.5) = 0.875 -> r = 29.0, alpha = round(220 * 0.125) = 28
    rm, am, active_m = ripple.sample(0.110)
    assert math.isclose(rm, 29.0, rel_tol=1e-9)
    assert am == 28
    assert active_m is True

    # After 220 ms: finished
    rf, af, active_f = ripple.sample(0.220)
    assert math.isclose(rf, 32.0, rel_tol=1e-9)
    assert af == 0
    assert active_f is False

    # Render frames into tight 72x72 RGBA image
    active_img = ripple.render_frame(0.040)
    assert active_img.size == (72, 72)
    assert active_img.mode == "RGBA"
    assert any(b != 0 for b in active_img.tobytes())

    done_img = ripple.render_frame(0.300)
    assert done_img.size == (72, 72)
    assert all(b == 0 for b in done_img.tobytes())


def test_render_ghost_cursor_sprite():
    sprite = render_ghost_cursor_sprite(CURSOR_SPRITE_SIZE)
    assert isinstance(sprite, RawImage)
    assert sprite.size == (24, 24)
    assert sprite.mode == "RGBA"

    # Rounded corners stay transparent
    for corner in ((0, 0), (23, 0), (0, 23), (23, 23)):
        px = sprite.getpixel(corner)
        assert isinstance(px, tuple) and px[3] == 0

    # Center has matte obsidian fill and sprite contains pure-white eyes
    center = sprite.getpixel((12, 12))
    assert isinstance(center, tuple) and center[3] >= 200 and center[0] <= 32

    white_pixels = 0
    for y in range(24):
        for x in range(24):
            p = sprite.getpixel((x, y))
            assert isinstance(p, tuple)
            if p[0] >= 240 and p[1] >= 240 and p[2] >= 240 and p[3] >= 240:
                white_pixels += 1
    assert white_pixels >= 12

    bgra = sprite.to_premultiplied_bgra()
    assert len(bgra) == 24 * 24 * 4


def test_mood_palettes_and_render_mood_cursor_sprite_all_moods_and_morph():
    expected_moods = ("idle", "listening", "thinking", "working", "happy", "approval", "paused", "error")
    assert set(MOOD_PALETTES.keys()) == set(expected_moods)
    # Every mood has a distinct accent color
    accents = [MOOD_PALETTES[m]["accent"] for m in expected_moods]
    assert len(set(accents)) == len(expected_moods)

    # All 8 moods render distinct 32x32 RGBA sprites with transparent corners
    rendered_by_mood: dict[str, bytes] = {}
    for mood in expected_moods:
        img = render_mood_cursor_sprite(mood=mood, morph=0.0, size=32)
        assert isinstance(img, RawImage)
        assert img.size == (32, 32)
        assert img.mode == "RGBA"
        for corner in ((0, 0), (31, 0), (0, 31), (31, 31)):
            px = img.getpixel(corner)
            assert isinstance(px, tuple) and px[3] == 0
        raw = img.tobytes()
        assert any(b != 0 for b in raw)
        assert len(img.to_premultiplied_bgra()) == 32 * 32 * 4
        rendered_by_mood[mood] = raw
    assert len(set(rendered_by_mood.values())) == len(expected_moods)

    # Geometric morph verification: morph=0.0 (Dot), morph=0.5 (Transition), morph=1.0 (Cursor)
    dot = render_mood_cursor_sprite("working", morph=0.0, size=32)
    mid = render_mood_cursor_sprite("working", morph=0.5, size=32)
    cur = render_mood_cursor_sprite("working", morph=1.0, size=32)

    assert dot.tobytes() != mid.tobytes()
    assert mid.tobytes() != cur.tobytes()
    assert dot.tobytes() != cur.tobytes()

    # Dot (morph=0.0): luminous orb centered at (16, 16); top-left cursor apex (6, 4) is transparent
    dot_center = dot.getpixel((16, 16))
    assert isinstance(dot_center, tuple) and dot_center[3] >= 220
    dot_tip = dot.getpixel((6, 4))
    assert isinstance(dot_tip, tuple) and dot_tip[3] == 0

    # Cursor (morph=1.0): directional pointer covers tip interior (7, 6) & mood core (13, 15);
    # bottom-right corner outside pointer notch (25, 25) is transparent
    cur_tip_body = cur.getpixel((7, 6))
    assert isinstance(cur_tip_body, tuple) and cur_tip_body[3] >= 180
    cur_core = cur.getpixel((13, 15))
    assert isinstance(cur_core, tuple) and cur_core[3] >= 220 and max(cur_core[:3]) >= 200
    cur_outside = cur.getpixel((25, 25))
    assert isinstance(cur_outside, tuple) and cur_outside[3] == 0

    # Clamping & unknown mood fallback
    assert (
        render_mood_cursor_sprite("working", morph=-2.0, size=24).tobytes()
        == render_mood_cursor_sprite("working", morph=0.0, size=24).tobytes()
    )
    assert (
        render_mood_cursor_sprite("working", morph=3.5, size=24).tobytes()
        == render_mood_cursor_sprite("working", morph=1.0, size=24).tobytes()
    )
    assert (
        render_mood_cursor_sprite("unknown_state", morph=0.0, size=24).tobytes()
        == render_mood_cursor_sprite("idle", morph=0.0, size=24).tobytes()
    )

    # Backwards-compatible delegation from render_ghost_cursor_sprite with optional mood/morph
    delegated = render_ghost_cursor_sprite(24, mood="happy", morph=0.0)
    assert delegated.tobytes() == render_mood_cursor_sprite("happy", morph=0.0, size=24).tobytes()


def test_overlay_set_mood_defaults_and_dcomp_cursor_upload():
    handles = _make_mock_handles()
    cursor_draws: list[int] = []

    def com_hook(ptr: int, slot: int, *_args: Any) -> int:
        if ptr == handles["cursor_surface"] and slot == VTABLE_DCOMP_SURFACE_BEGIN_DRAW:
            cursor_draws.append(ptr)
        return S_OK

    overlay = DirectCompositionOverlay(
        build=22631,
        hwnd_factory=lambda _style, _vrect: 0x901,
        hwnd_destroyer=lambda _hwnd: None,
        tree_factory=lambda _h, _w, _hh: DirectCompositionTree(**handles, com_call=com_hook),
        virtual_rect=(0, 0, 128, 128),
    )
    assert overlay.start() == "dcomp"
    initial_draws = len(cursor_draws)
    assert initial_draws == 1

    # Default morph is 0.0 for calm/ambient moods and 1.0 for working
    for calm_mood in ("idle", "listening", "thinking", "happy", "paused", "approval", "error"):
        sp = overlay.set_mood(calm_mood)
        assert overlay.mood == calm_mood
        assert overlay.morph == 0.0
        assert overlay.cursor_sprite is sp
        assert sp.size == (CURSOR_SPRITE_SIZE, CURSOR_SPRITE_SIZE)

    sp_work = overlay.set_mood("working")
    assert overlay.mood == "working"
    assert overlay.morph == 1.0
    assert sp_work.tobytes() == render_mood_cursor_sprite("working", morph=1.0, size=CURSOR_SPRITE_SIZE).tobytes()

    # Explicit intermediate morph factor
    sp_mid = overlay.set_mood("thinking", morph=0.5)
    assert overlay.mood == "thinking"
    assert math.isclose(overlay.morph, 0.5, rel_tol=1e-9)
    assert sp_mid.tobytes() == render_mood_cursor_sprite("thinking", morph=0.5, size=CURSOR_SPRITE_SIZE).tobytes()

    # Each set_mood uploaded the updated sprite to DirectComposition cursor_surface
    assert len(cursor_draws) == initial_draws + 9
    overlay.close()


# ===========================================================================
# 4. Mock-COM DirectCompositionTree, Trim & Device-Lost Reverse Release
# ===========================================================================


def _make_mock_handles() -> dict[str, int]:
    return {
        "d3d_device": 1001,
        "d3d_context": 1002,
        "d2d_device": 1003,
        "device": 1004,
        "target": 1005,
        "root_visual": 1006,
        "cursor_visual": 1007,
        "cursor_surface": 1008,
        "annotation_visual": 1009,
        "virtual_surface": 1010,
    }


def test_mock_com_tree_initialize_offset_and_trim():
    calls: list[tuple[int, int, tuple[Any, ...]]] = []
    next_ptr = [2000]

    def alloc_ptr() -> int:
        next_ptr[0] += 1
        return next_ptr[0]

    def mock_com(ptr: int, slot: int, *args: Any) -> int:
        calls.append((ptr, slot, args))
        if ptr == 104:  # IDCompositionDevice methods only
            if slot == VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND:
                args[2]._obj.value = alloc_ptr()
            elif slot == VTABLE_DCOMP_DEVICE_CREATE_VISUAL:
                args[0]._obj.value = alloc_ptr()
            elif slot in (VTABLE_DCOMP_DEVICE_CREATE_SURFACE, VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE):
                args[4]._obj.value = alloc_ptr()
        return S_OK

    tree = DirectCompositionTree(
        d3d_device=101,
        d3d_context=102,
        d2d_device=103,
        device=104,
        com_call=mock_com,
    )
    assert tree.initialize(0xABCD, 1920, 1080) is True
    assert tree.target > 0
    assert tree.root_visual > 0
    assert tree.annotation_visual > 0
    assert tree.virtual_surface > 0
    assert tree.cursor_visual > 0
    assert tree.cursor_surface > 0

    init_slots = [c[1] for c in calls]
    assert VTABLE_DCOMP_DEVICE_CREATE_TARGET_FOR_HWND in init_slots
    assert VTABLE_DCOMP_TARGET_SET_ROOT in init_slots
    assert VTABLE_DCOMP_DEVICE_CREATE_VIRTUAL_SURFACE in init_slots
    assert VTABLE_DCOMP_DEVICE_CREATE_SURFACE in init_slots
    assert VTABLE_DCOMP_VISUAL_SET_CONTENT in init_slots
    assert VTABLE_DCOMP_VISUAL_ADD_VISUAL in init_slots
    assert VTABLE_DCOMP_DEVICE_COMMIT in init_slots

    # set_cursor_offset invokes ONLY SetOffsetX_Float(4), SetOffsetY_Float(6), Commit(3)
    calls.clear()
    assert tree.set_cursor_offset(420.5, 199.25) is True
    assert [(c[0], c[1]) for c in calls] == [
        (tree.cursor_visual, VTABLE_DCOMP_VISUAL_SET_OFFSET_X_FLOAT),
        (tree.cursor_visual, VTABLE_DCOMP_VISUAL_SET_OFFSET_Y_FLOAT),
        (tree.device, VTABLE_DCOMP_DEVICE_COMMIT),
    ]
    assert calls[0][2] == (420.5,)
    assert calls[1][2] == (199.25,)

    # trim_annotations([]) calls Trim(None, 0) + Commit()
    calls.clear()
    assert tree.trim_annotations([]) is True
    assert calls[0][0] == tree.virtual_surface
    assert calls[0][1] == VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM
    assert calls[0][2] == (None, 0)
    assert calls[1] == (tree.device, VTABLE_DCOMP_DEVICE_COMMIT, ())
    assert tree.trim_count == 1
    assert tree.last_trim_rect_count == 0

    # trim_annotations with active rects passes exact RECT array + count
    calls.clear()
    assert tree.trim_annotations([(10, 20, 110, 120), (300, 400, 500, 600)]) is True
    rect_arr, rect_cnt = calls[0][2]
    assert rect_cnt == 2
    assert (rect_arr[0].left, rect_arr[0].top, rect_arr[0].right, rect_arr[0].bottom) == (10, 20, 110, 120)
    assert (rect_arr[1].left, rect_arr[1].top, rect_arr[1].right, rect_arr[1].bottom) == (300, 400, 500, 600)


def test_device_lost_hr_and_strict_reverse_release_order():
    # Signed & unsigned device-lost HRESULT detection
    assert is_device_lost_hr(DXGI_ERROR_DEVICE_REMOVED) is True
    assert is_device_lost_hr(0x887A0005) is True
    assert is_device_lost_hr(DXGI_ERROR_DEVICE_RESET) is True
    assert is_device_lost_hr(0x887A0007) is True
    assert is_device_lost_hr(D2DERR_RECREATE_TARGET) is True
    assert is_device_lost_hr(0x8899000C) is True
    assert is_device_lost_hr(S_OK) is False
    assert is_device_lost_hr(-2147467259) is False

    handles = _make_mock_handles()
    ptr_to_name = {v: k for k, v in handles.items()}
    released_order: list[str] = []

    def failing_commit_com(ptr: int, slot: int, *args: Any) -> int:
        if slot == VTABLE_IUNKNOWN_RELEASE:
            released_order.append(ptr_to_name[ptr])
            return 0
        if slot == VTABLE_DCOMP_DEVICE_COMMIT:
            return DXGI_ERROR_DEVICE_REMOVED
        return S_OK

    tree = DirectCompositionTree(**handles, com_call=failing_commit_com)
    assert tree.set_cursor_offset(10.0, 20.0) is False
    assert tree.device_lost is True
    assert tree.last_hr == DXGI_ERROR_DEVICE_REMOVED

    # Strict reverse dependency release order verified!
    expected_order = [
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
    ]
    assert released_order == expected_order

    # Every pointer is zeroed; calling release_all() again is an idempotent no-op
    for attr in expected_order:
        assert getattr(tree, attr) == 0
    assert tree.release_all() == []
    assert released_order == expected_order


def test_tree_call_void_restype_none_returns_zero_without_type_error(monkeypatch: pytest.MonkeyPatch):
    # Native vtable path with restype=None (e.g., ID3D11DeviceContext::UpdateSubresource)
    seen: list[tuple[int, int]] = []

    def _void_fn(this_ptr: Any, val: int) -> None:
        seen.append((int(this_ptr.value if hasattr(this_ptr, "value") else this_ptr), int(val)))
        return None

    monkeypatch.setattr(win_dcomp, "_com_vtable_fn", lambda _ptr, _slot, _restype, *_argtypes: _void_fn)
    tree = DirectCompositionTree(d3d_context=0xBEEF)
    res = tree._call(0xBEEF, win_dcomp.VTABLE_D3D11_CONTEXT_UPDATE_SUBRESOURCE, None, (ctypes.c_uint32,), 42)
    assert res == 0
    assert seen == [(0xBEEF, 42)]

    # Injectable com_call returning None with restype=None also returns 0 cleanly
    tree_mock = DirectCompositionTree(d3d_context=0xCAFE, com_call=lambda *_a: None)  # type: ignore[arg-type,return-value]
    assert tree_mock._call(0xCAFE, win_dcomp.VTABLE_D3D11_CONTEXT_UPDATE_SUBRESOURCE, None, ()) == 0


def test_overlay_threaded_add_annotation_and_clear_sync_on_owner_thread():
    now = [10.0]
    com_events: list[tuple[int, int, int]] = []  # (thread_id, ptr, slot)
    handles = _make_mock_handles()

    def com_hook(ptr: int, slot: int, *_args: Any) -> int:
        com_events.append((threading.get_ident(), ptr, slot))
        return S_OK

    overlay = DirectCompositionOverlay(
        build=22631,
        clock=lambda: now[0],
        hwnd_factory=lambda _style, _vrect: 0x777,
        hwnd_destroyer=lambda _hwnd: None,
        tree_factory=lambda _h, _w, _hh: DirectCompositionTree(**handles, com_call=com_hook),
        virtual_rect=(0, 0, 128, 128),
    )
    assert overlay.start() == "dcomp"
    com_events.clear()

    # Simulate an active Win32 owner thread
    owner_tid: list[int] = []
    step_req = threading.Event()
    step_done = threading.Event()
    stop_owner = threading.Event()

    def _owner_worker() -> None:
        owner_tid.append(threading.get_ident())
        while not stop_owner.is_set():
            if step_req.wait(timeout=0.05):
                step_req.clear()
                overlay.step(now[0])
                step_done.set()

    worker = threading.Thread(target=_owner_worker, daemon=True)
    worker.start()
    while not owner_tid:
        time.sleep(0.002)
    overlay._thread = worker

    caller_tid = threading.get_ident()
    assert owner_tid[0] != caller_tid

    try:
        # 1. add_annotation from caller thread MUST NOT call DComp cross-thread; sets dirty flag
        overlay.add_annotation("circle", (10, 10, 60, 60), text="Hi", color="teal", ttl_ms=5000)
        assert overlay._annotations_dirty is True
        assert com_events == []

        # Owner thread processes step() -> Trim + BeginDraw/EndDraw happen strictly on owner thread
        step_done.clear()
        step_req.set()
        assert step_done.wait(timeout=2.0)
        assert overlay._annotations_dirty is False
        assert any(slot == VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM for _, _, slot in com_events)
        assert any(slot == VTABLE_DCOMP_SURFACE_BEGIN_DRAW for _, _, slot in com_events)
        assert all(tid == owner_tid[0] for tid, _, _ in com_events)

        # 2. clear() from caller thread MUST NOT call Trim cross-thread; sets pending_trim_clear
        com_events.clear()
        overlay.clear()
        assert overlay._annotations_dirty is True
        assert overlay._pending_trim_clear is True
        assert com_events == []

        # Owner thread processes step() -> Trim(None, 0) executes strictly on owner thread
        step_done.clear()
        step_req.set()
        assert step_done.wait(timeout=2.0)
        assert overlay._pending_trim_clear is False
        assert overlay._annotations_dirty is False
        trim_events = [(tid, slot) for tid, _, slot in com_events if slot == VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM]
        assert len(trim_events) == 1
        assert trim_events[0][0] == owner_tid[0]
        assert all(tid == owner_tid[0] for tid, _, _ in com_events)
    finally:
        stop_owner.set()
        overlay._thread = None
        worker.join(timeout=2.0)
        overlay.close()


def test_named_colors_and_annotation_shapes_circle_arrow_line():
    # All 10 required named colors parse distinctly and case-insensitively
    required_names = ("white", "black", "red", "green", "blue", "teal", "amber", "yellow", "cyan", "gray")
    parsed = {name: win_dcomp._parse_hex_rgba(name) for name in required_names}
    assert len(set(parsed.values())) == len(required_names)
    assert win_dcomp._parse_hex_rgba("TEAL") == parsed["teal"]
    assert win_dcomp._parse_hex_rgba("Amber") == parsed["amber"]
    assert win_dcomp._parse_hex_rgba("#FF0000") == (255, 0, 0, 240)
    assert win_dcomp._parse_hex_rgba("#00FF0080") == (0, 255, 0, 128)

    overlay = DirectCompositionOverlay()

    # Circle keeps corners transparent and draws ring pixels in requested named color
    circle_img = overlay._render_annotation_image(
        OverlayAnnotation(kind="circle", rect=(0, 0, 48, 48), color="teal"), 48, 48
    )
    assert circle_img.getpixel((0, 0)) == (0, 0, 0, 0)
    assert circle_img.getpixel((47, 47)) == (0, 0, 0, 0)
    teal_rgb = parsed["teal"][:3]
    circle_ring_hits = sum(
        1
        for y in range(48)
        for x in range(48)
        if isinstance((p := circle_img.getpixel((x, y))), tuple) and p[:3] == teal_rgb and p[3] >= 200
    )
    assert circle_ring_hits >= 40

    # Line vs Arrow: arrow draws extra arrowhead wings near tip (45, 45)
    line_img = overlay._render_annotation_image(
        OverlayAnnotation(kind="line", rect=(0, 0, 48, 48), color="amber"), 48, 48
    )
    arrow_img = overlay._render_annotation_image(
        OverlayAnnotation(kind="arrow", rect=(0, 0, 48, 48), color="amber"), 48, 48
    )
    line_nonzero = sum(1 for i in range(3, len(line_img.tobytes()), 4) if line_img.tobytes()[i] > 0)
    arrow_nonzero = sum(1 for i in range(3, len(arrow_img.tobytes()), 4) if arrow_img.tobytes()[i] > 0)
    assert line_nonzero >= 40
    assert arrow_nonzero > line_nonzero  # arrowhead wings add visible pixels beyond plain line
    assert arrow_img.tobytes() != line_img.tobytes()


# ===========================================================================
# 5. Frame-Diffed GDI Fallback (Tooltip Preservation)
# ===========================================================================


def test_frame_diff_gdi_fallback_skips_identical_frames():
    fb = FrameDiffGDIFallback()
    img1 = RawImage.new("RGBA", (32, 32), (0, 0, 0, 0))
    img1.fill_rect(4, 4, 12, 12, (245, 245, 247, 255))
    bgra1 = img1.to_premultiplied_bgra()

    # First frame presents
    assert fb.should_present(bgra1, width=32, height=32) is True
    assert fb.presented_frames == 1
    assert fb.skipped_identical_frames == 0
    assert fb.last_dirty_bbox == (0, 0, 32, 32)

    # Identical frame MUST be skipped so UpdateLayeredWindow doesn't dismiss tooltips
    assert fb.should_present(bgra1, width=32, height=32) is False
    assert fb.should_present(bgra1, width=32, height=32) is False
    assert fb.presented_frames == 1
    assert fb.skipped_identical_frames == 2
    assert fb.last_dirty_bbox is None

    # Pixel change triggers present and computes tight dirty bbox
    img2 = img1.copy()
    img2.putpixel((20, 25), (255, 0, 0, 255))
    bgra2 = img2.to_premultiplied_bgra()
    assert compute_bgra_dirty_bbox(bgra1, bgra2, 32, 32) == (20, 25, 21, 26)
    assert fb.should_present(bgra2, width=32, height=32) is True
    assert fb.presented_frames == 2
    assert fb.skipped_identical_frames == 2
    assert fb.last_dirty_bbox == (20, 25, 21, 26)

    # Reset clears cached digest so same frame presents again after clear()
    fb.reset()
    assert fb.should_present(bgra2, width=32, height=32) is True
    assert fb.presented_frames == 3


def test_frame_diff_gdi_present_only_calls_update_layered_window_on_change():
    fb = FrameDiffGDIFallback()
    ulw_calls: list[int] = []
    cleanup_ops: list[str] = []
    scratch_buf = (ctypes.c_ubyte * (16 * 16 * 4))()

    class MockUser32:
        def GetDC(self, hwnd: Any) -> int:
            return 11

        def ReleaseDC(self, hwnd: Any, dc: Any) -> int:
            cleanup_ops.append("ReleaseDC")
            return 1

        def UpdateLayeredWindow(self, hwnd: int, *_args: Any) -> int:
            ulw_calls.append(hwnd)
            return 1

    class MockGdi32:
        def CreateCompatibleDC(self, dc: Any) -> int:
            return 22

        def CreateDIBSection(self, _dc: Any, _bi: Any, _usage: int, bits_ptr: Any, *_rest: Any) -> int:
            bits_ptr._obj.value = ctypes.addressof(scratch_buf)
            return 33

        def SelectObject(self, _dc: Any, obj: Any) -> int:
            return 44

        def DeleteObject(self, _obj: Any) -> int:
            cleanup_ops.append("DeleteObject")
            return 1

        def DeleteDC(self, _dc: Any) -> int:
            cleanup_ops.append("DeleteDC")
            return 1

    u, g = MockUser32(), MockGdi32()
    img = RawImage.new("RGBA", (16, 16), (20, 20, 24, 255))

    assert fb.present(0x555, img, user32=u, gdi32=g) is True
    assert fb.present(0x555, img, user32=u, gdi32=g) is False  # identical -> skipped!
    assert len(ulw_calls) == 1
    assert fb.presented_frames == 1
    assert fb.skipped_identical_frames == 1
    assert cleanup_ops == ["DeleteObject", "DeleteDC", "ReleaseDC"]


# ===========================================================================
# 6. High-Level DirectCompositionOverlay Lifecycle & Auto-Degradation
# ===========================================================================


def test_overlay_headless_lifecycle_on_linux():
    now = [100.0]
    with DirectCompositionOverlay(clock=lambda: now[0]) as overlay:
        if not win_dcomp.IS_WIN:
            assert overlay.backend_name == "headless"
        overlay.move_cursor(250, 180, label="Selecting")
        ripple = overlay.click_ripple(250, 180)
        assert ripple.dirty_rect() == (214, 144, 286, 216)

        overlay.add_annotation("box", (10, 20, 110, 120), text="Save", color="#F5F5F7", ttl_ms=1000)
        assert overlay.count() == 1

        # Advance past TTL -> annotation expires
        now[0] += 1.5
        assert overlay.count() == 0

        overlay.add_annotation("box", (50, 50, 150, 150), ttl_ms=5000)
        assert overlay.count() == 1
        overlay.clear()
        assert overlay.count() == 0


def test_overlay_dcomp_recovery_and_clean_degradation_to_gdi_without_noredirectionbitmap():
    now = [1.0]
    created_hwnds: list[tuple[int, int]] = []  # (hwnd, ex_style)
    destroyed_hwnds: list[int] = []
    next_hwnd = [500]
    tree_build_count = [0]
    fail_commit_on_call = [False]
    recorded_trims: list[tuple[Any, int]] = []
    recorded_releases: list[str] = []
    begin_draw_calls = [0]

    def hwnd_factory(ex_style: int, _vrect: tuple[int, int, int, int]) -> int:
        next_hwnd[0] += 1
        created_hwnds.append((next_hwnd[0], ex_style))
        return next_hwnd[0]

    def hwnd_destroyer(hwnd: int) -> None:
        destroyed_hwnds.append(hwnd)

    class MockUser32:
        def __init__(self) -> None:
            self.affinities: list[tuple[int, int]] = []

        def SetLayeredWindowAttributes(self, _hwnd: int, _k: int, _a: int, _f: int) -> int:
            return 1

        def SetWindowDisplayAffinity(self, hwnd: int, aff: int) -> int:
            self.affinities.append((hwnd, aff))
            return 1

    u_mock = MockUser32()

    def tree_factory(_hwnd: int, _w: int, _h: int) -> DirectCompositionTree:
        tree_build_count[0] += 1
        handles = _make_mock_handles()
        ptr_map = {v: k for k, v in handles.items()}

        def com_hook(ptr: int, slot: int, *args: Any) -> int:
            if slot == VTABLE_IUNKNOWN_RELEASE:
                recorded_releases.append(ptr_map[ptr])
                return 0
            if (
                ptr in (handles["cursor_surface"], handles["virtual_surface"])
                and slot == VTABLE_DCOMP_SURFACE_BEGIN_DRAW
            ):
                begin_draw_calls[0] += 1
                return S_OK
            if ptr == handles["virtual_surface"] and slot == VTABLE_DCOMP_VIRTUAL_SURFACE_TRIM:
                recorded_trims.append((args[0], args[1]))
                return S_OK
            if ptr == handles["device"] and slot == VTABLE_DCOMP_DEVICE_COMMIT and fail_commit_on_call[0]:
                fail_commit_on_call[0] = False
                return DXGI_ERROR_DEVICE_REMOVED
            return S_OK

        return DirectCompositionTree(**handles, com_call=com_hook)

    overlay = DirectCompositionOverlay(
        build=22631,
        max_device_lost_recoveries=1,
        clock=lambda: now[0],
        hwnd_factory=hwnd_factory,
        hwnd_destroyer=hwnd_destroyer,
        tree_factory=tree_factory,
        user32=u_mock,
        virtual_rect=(0, 0, 64, 64),
    )

    # 1. Starts on DirectComposition with WS_EX_NOREDIRECTIONBITMAP
    assert overlay.start() == "dcomp"
    assert len(created_hwnds) == 1
    dcomp_hwnd, dcomp_style = created_hwnds[0]
    assert dcomp_style == OVERLAY_EX_STYLE_DCOMP
    assert (dcomp_style & WS_EX_NOREDIRECTIONBITMAP) == WS_EX_NOREDIRECTIONBITMAP
    assert u_mock.affinities == [(dcomp_hwnd, WDA_EXCLUDEFROMCAPTURE)]

    # 2. Ghost cursor glide uses ZERO surface redraws (no extra BeginDraw!)
    draws_before_glide = begin_draw_calls[0]
    overlay.move_cursor(40.0, 30.0)
    for _step_i in range(1, 10):
        now[0] += 0.02
        overlay.step(now[0])
    assert begin_draw_calls[0] == draws_before_glide

    # 3. clear() triggers Trim(None, 0)
    recorded_trims.clear()
    overlay.clear()
    assert recorded_trims == [(None, 0)]

    # 4. First device loss recovers cleanly on DComp (releases all 10 interfaces in reverse order)
    recorded_releases.clear()
    fail_commit_on_call[0] = True
    now[0] += 0.1
    overlay.move_cursor(10.0, 10.0)
    assert overlay.device_lost_recoveries == 1
    assert overlay.backend_name == "dcomp"
    assert recorded_releases == list(DirectCompositionTree.RELEASE_ORDER)

    # 5. Repeated device loss exceeds max_device_lost_recoveries=1 -> destroys DComp HWND
    #    and recreates a new HWND strictly WITHOUT WS_EX_NOREDIRECTIONBITMAP!
    recorded_releases.clear()
    fail_commit_on_call[0] = True
    now[0] += 0.1
    overlay.move_cursor(20.0, 20.0)
    assert recorded_releases == list(DirectCompositionTree.RELEASE_ORDER)
    assert overlay.backend_name == "gdi_fallback"
    assert dcomp_hwnd in destroyed_hwnds
    assert len(created_hwnds) == 2
    gdi_hwnd, gdi_style = created_hwnds[1]
    assert gdi_hwnd != dcomp_hwnd
    assert gdi_style == OVERLAY_EX_STYLE_GDI
    assert (gdi_style & WS_EX_NOREDIRECTIONBITMAP) == 0

    # 6. Idle steps in GDI fallback skip identical frames cleanly
    now[0] += 1.0
    overlay.step(now[0])
    presented_after_settle = overlay.gdi_fallback.presented_frames
    overlay.step(now[0] + 0.05)
    overlay.step(now[0] + 0.10)
    assert overlay.gdi_fallback.presented_frames == presented_after_settle
    assert overlay.gdi_fallback.skipped_identical_frames >= 2

    overlay.close()
    assert gdi_hwnd in destroyed_hwnds


def test_overlay_missing_dcomp_immediately_recreates_gdi_hwnd():
    created_styles: list[int] = []
    destroyed: list[int] = []
    hid = [10]

    def hwnd_factory(ex_style: int, _vrect: tuple[int, int, int, int]) -> int:
        hid[0] += 1
        created_styles.append(ex_style)
        return hid[0]

    overlay = DirectCompositionOverlay(
        build=18363,  # Also verifies pre-19041 does not fail when affinity is skipped
        hwnd_factory=hwnd_factory,
        hwnd_destroyer=destroyed.append,
        tree_factory=lambda _h, _w, _hh: None,
        virtual_rect=(0, 0, 64, 64),
    )
    assert overlay.start() == "gdi_fallback"
    assert created_styles == [OVERLAY_EX_STYLE_DCOMP, OVERLAY_EX_STYLE_GDI]
    assert destroyed == [11]
    assert (overlay.hwnd_ex_style & WS_EX_NOREDIRECTIONBITMAP) == 0
    overlay.stop()


# ===========================================================================
# 7. Performance & CI Static AST Guards
# ===========================================================================


def test_144fps_kinematics_and_frame_diff_performance():
    handles = _make_mock_handles()
    tree = DirectCompositionTree(**handles, com_call=lambda _p, _s, *_a: S_OK)
    cur = GhostCursorState()
    cur.move_to(1600.0, 900.0, now=0.0)

    t0 = time.perf_counter()
    for i in range(5_000):
        x, y, _ = cur.sample(i * 0.0001)
        assert tree.set_cursor_offset(x, y) is True
    elapsed = time.perf_counter() - t0
    # 5,000 ticks at 144 Hz is ~34.7 seconds of animation; must run in well under 0.5 s
    assert elapsed < 0.5

    # Pre-rendering 24x24 cursor sprite + premultiplied BGRA stays fast
    t1 = time.perf_counter()
    sprite = render_ghost_cursor_sprite(24)
    _ = sprite.to_premultiplied_bgra()
    assert (time.perf_counter() - t1) < 0.25

    # Frame-diff SHA-256 skip on identical 1280x720 BGRA stays fast
    fb = FrameDiffGDIFallback()
    big = bytes(1280 * 720 * 4)
    assert fb.should_present(big) is True
    t2 = time.perf_counter()
    for _ in range(20):
        assert fb.should_present(big) is False
    assert (time.perf_counter() - t2) < 0.5


def test_ast_forbids_emit_request_and_legacy_getversionex():
    source = WIN_DCOMP_SRC.read_text(encoding="utf-8")
    tree = ast.parse(source)

    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            assert node.name not in {"emit", "request"}, f"forbidden method name {node.name!r} at line {node.lineno}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            assert node.func.attr not in {"emit", "request"}, (
                f"forbidden .{node.func.attr}(...) call at line {node.lineno}"
            )

    assert "GetVersionExW" not in source
    assert "GetVersionExA" not in source


def test_dcomp_wndproc_swap_does_not_post_quit_and_shutdown_does():
    """Destroying a temporary DComp HWND during GDI fallback must not post WM_QUIT."""
    from simmy.win_dcomp import WM_DESTROY, _DCOMP_HWND_MAP, _WM_NCDESTROY

    posted_quit: list[int] = []
    def_calls: list[int] = []

    class _FakeU32:
        def PostQuitMessage(self, code: int) -> None:
            posted_quit.append(code)

        def DefWindowProcW(self, _hwnd: int, msg: int, _wp: int, _lp: int) -> int:
            def_calls.append(msg)
            return 0

    ov = DirectCompositionOverlay(force_headless=True)
    _DCOMP_HWND_MAP[4242] = ov
    try:
        # During fallback HWND swap (_stop_evt not set), WM_DESTROY must NOT quit the message loop
        assert ov._handle_win32_wndproc(_FakeU32(), 4242, WM_DESTROY, 0, 0) == 0
        assert posted_quit == []

        # During shutdown (_stop_evt set), WM_DESTROY MUST post WM_QUIT
        ov._stop_evt.set()
        assert ov._handle_win32_wndproc(_FakeU32(), 4242, WM_DESTROY, 0, 0) == 0
        assert posted_quit == [0]

        # WM_NCDESTROY removes the HWND entry cleanly
        ov._handle_win32_wndproc(_FakeU32(), 4242, _WM_NCDESTROY, 0, 0)
        assert 4242 not in _DCOMP_HWND_MAP
        assert _WM_NCDESTROY in def_calls
    finally:
        _DCOMP_HWND_MAP.pop(4242, None)
