"""Comprehensive cross-platform ABI, geometry, failover, cursor, fence, UIPI,
and mock-Win32 unit tests for ``simmy.win_capture`` and ``simmy.win_native`` wiring."""

from __future__ import annotations

import ast
import ctypes
import sys
import types
from pathlib import Path
from typing import Any

import pytest

from simmy import win_capture, win_native
from simmy.win_capture import (
    BI_RGB,
    BITMAPINFO,
    BITMAPINFOHEADER,
    CAPTUREBLT,
    CURSOR_SHOWING,
    CURSORINFO,
    D3D11_MAPPED_SUBRESOURCE,
    D3D11_TEXTURE2D_DESC,
    DIB_RGB_COLORS,
    DWMWA_CLOAKED,
    DWMWA_EXTENDED_FRAME_BOUNDS,
    DXGI_ERROR_ACCESS_LOST,
    DXGI_ERROR_NOT_FOUND,
    DXGI_ERROR_WAIT_TIMEOUT,
    DXGI_FORMAT_B8G8R8A8_UNORM,
    DXGI_OUTDUPL_FRAME_INFO,
    DXGI_OUTPUT_DESC,
    E_ACCESSDENIED,
    ERROR_ACCESS_DENIED,
    GA_ROOT,
    GUID,
    ICONINFO,
    IID_ID3D11Texture2D,
    IID_IDXGIAdapter,
    IID_IDXGIDevice,
    IID_IDXGIOutput1,
    IID_IDXGIOutputDuplication,
    MONITORINFOEXW,
    MONITORINFOF_PRIMARY,
    POINT,
    PROCESS_QUERY_LIMITED_INFORMATION,
    PW_CLIENTONLY,
    PW_RENDERFULLCONTENT,
    RECT,
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_LOW_RID,
    SECURITY_MANDATORY_MEDIUM_PLUS_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    SECURITY_MANDATORY_SYSTEM_RID,
    SID_AND_ATTRIBUTES,
    SRCCOPY,
    TOKEN_ELEVATION,
    TOKEN_MANDATORY_LABEL,
    TOKEN_QUERY,
    UIPI_BLOCKED_MESSAGE,
    VTABLE_ID3D11DEVICE_CREATETEXTURE2D,
    VTABLE_ID3D11DEVICECONTEXT_COPYRESOURCE,
    VTABLE_ID3D11DEVICECONTEXT_MAP,
    VTABLE_ID3D11DEVICECONTEXT_UNMAP,
    VTABLE_ID3D11TEXTURE2D_GETDESC,
    VTABLE_IDXGIADAPTER_ENUMOUTPUTS,
    VTABLE_IDXGIFACTORY1_ENUMADAPTERS1,
    VTABLE_IDXGIOUTPUT1_DUPLICATEOUTPUT,
    VTABLE_IDXGIOUTPUT_GETDESC,
    VTABLE_IDXGIOUTPUTDUPLICATION_ACQUIRENEXTFRAME,
    VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME,
    VTABLE_IUNKNOWN_ADDREF,
    VTABLE_IUNKNOWN_QUERYINTERFACE,
    VTABLE_IUNKNOWN_RELEASE,
    CaptureBackendError,
    DisplayFrameFence,
    MonitorInfo,
    MultiMonitorCapturer,
    TokenElevation,
    TokenIntegrityLevel,
    TokenUIAccess,
    check_uipi_access,
    composite_cursor,
    compute_dwm_crop,
    dxgi_error_name,
    enum_monitors,
    evaluate_uipi,
    get_cursor_position_and_hotspot,
    get_cursor_tip_position,
    get_extended_frame_bounds,
    hwnd_at_point,
    is_window_cloaked,
    monitor_for_hwnd,
    monitor_for_point,
    monitor_for_rect,
)
from simmy.win_wic import RawImage

REPO_ROOT = Path(__file__).resolve().parent.parent


# ===========================================================================
# 1. Cross-Platform Win32 / x64 ABI & Constants
# ===========================================================================


def test_win32_constants_and_struct_sizes_match_msvc_abi():
    assert DWMWA_EXTENDED_FRAME_BOUNDS == 9
    assert DWMWA_CLOAKED == 14
    assert PW_CLIENTONLY == 1
    assert PW_RENDERFULLCONTENT == 2
    assert SRCCOPY == 0x00CC0020
    assert CAPTUREBLT == 0x40000000
    assert DIB_RGB_COLORS == 0
    assert BI_RGB == 0
    assert CURSOR_SHOWING == 0x00000001
    assert PROCESS_QUERY_LIMITED_INFORMATION == 0x1000
    assert TOKEN_QUERY == 0x0008
    assert TokenElevation == 20
    assert TokenIntegrityLevel == 25
    assert TokenUIAccess == 26
    assert ERROR_ACCESS_DENIED == 5
    assert SECURITY_MANDATORY_LOW_RID == 0x1000
    assert SECURITY_MANDATORY_MEDIUM_RID == 0x2000
    assert SECURITY_MANDATORY_HIGH_RID == 0x3000
    assert SECURITY_MANDATORY_SYSTEM_RID == 0x4000
    assert DXGI_ERROR_ACCESS_LOST == -2005270490
    assert DXGI_ERROR_WAIT_TIMEOUT == -2005270489

    # Fixed-size structs identical on 32-bit and 64-bit Linux & Windows
    assert ctypes.sizeof(RECT) == 16
    assert ctypes.sizeof(POINT) == 8
    assert ctypes.sizeof(MONITORINFOEXW) == 104
    assert ctypes.sizeof(BITMAPINFOHEADER) == 40
    assert ctypes.sizeof(BITMAPINFO) == 44
    assert ctypes.sizeof(TOKEN_ELEVATION) == 4
    assert ctypes.sizeof(GUID) == 16
    assert ctypes.sizeof(DXGI_OUTDUPL_FRAME_INFO) == 48
    assert ctypes.sizeof(D3D11_TEXTURE2D_DESC) == 44

    # Natural x64 MSVC alignment checks (NEVER _pack_ = 1)
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(CURSORINFO) == 24
        assert CURSORINFO.hCursor.offset == 8
        assert CURSORINFO.ptScreenPos.offset == 16

        assert ctypes.sizeof(ICONINFO) == 32
        assert ICONINFO.hbmMask.offset == 16
        assert ICONINFO.hbmColor.offset == 24

        assert ctypes.sizeof(SID_AND_ATTRIBUTES) == 16
        assert SID_AND_ATTRIBUTES.Sid.offset == 0
        assert SID_AND_ATTRIBUTES.Attributes.offset == 8

        assert ctypes.sizeof(TOKEN_MANDATORY_LABEL) == 16
        assert ctypes.sizeof(DXGI_OUTPUT_DESC) == 96
        assert ctypes.sizeof(D3D11_MAPPED_SUBRESOURCE) == 16

    # UTF-16LE szDevice roundtrip on MONITORINFOEXW
    mi = MONITORINFOEXW()
    mi.set_device_name(r"\\.\DISPLAY2")
    assert mi.device_name() == r"\\.\DISPLAY2"

    # DXGI / D3D11 COM GUIDs & vtable slots
    for iid in (IID_IDXGIDevice, IID_IDXGIAdapter, IID_IDXGIOutput1, IID_IDXGIOutputDuplication, IID_ID3D11Texture2D):
        assert len(iid.to_bytes()) == 16
    assert VTABLE_IDXGIOUTPUT1_DUPLICATEOUTPUT == 22
    assert VTABLE_IDXGIOUTPUTDUPLICATION_ACQUIRENEXTFRAME == 8
    assert VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME == 14
    assert VTABLE_ID3D11DEVICECONTEXT_MAP == 14
    assert VTABLE_ID3D11DEVICECONTEXT_UNMAP == 15
    assert VTABLE_ID3D11DEVICECONTEXT_COPYRESOURCE == 47
    assert dxgi_error_name(DXGI_ERROR_ACCESS_LOST) == "DXGI_ERROR_ACCESS_LOST"
    assert dxgi_error_name(DXGI_ERROR_WAIT_TIMEOUT) == "DXGI_ERROR_WAIT_TIMEOUT"
    assert dxgi_error_name(E_ACCESSDENIED) == "E_ACCESSDENIED"


def test_dll_configurators_bind_explicit_signatures():
    class DummyFn:
        argtypes: Any = None
        restype: Any = None

    class DummyDll:
        def __getattr__(self, name: str) -> DummyFn:
            fn = DummyFn()
            setattr(self, name, fn)
            return fn

    u = win_capture._configure_user32(DummyDll())
    assert len(u.EnumDisplayMonitors.argtypes) == 4
    assert len(u.GetMonitorInfoW.argtypes) == 2
    assert len(u.PrintWindow.argtypes) == 3
    assert len(u.GetCursorInfo.argtypes) == 1
    assert len(u.GetIconInfo.argtypes) == 2
    assert u.WindowFromPoint.argtypes == [POINT]
    assert len(u.GetAncestor.argtypes) == 2

    g = win_capture._configure_gdi32(DummyDll())
    assert len(g.CreateDIBSection.argtypes) == 6
    assert len(g.BitBlt.argtypes) == 9
    assert len(g.DeleteObject.argtypes) == 1

    d = win_capture._configure_dwmapi(DummyDll())
    assert len(d.DwmGetWindowAttribute.argtypes) == 4

    s = win_capture._configure_shcore(DummyDll())
    assert len(s.GetDpiForMonitor.argtypes) == 4

    k = win_capture._configure_kernel32(DummyDll())
    assert len(k.OpenProcess.argtypes) == 3
    assert len(k.CloseHandle.argtypes) == 1

    a = win_capture._configure_advapi32(DummyDll())
    assert len(a.OpenProcessToken.argtypes) == 3
    assert len(a.GetTokenInformation.argtypes) == 5
    assert len(a.GetSidSubAuthority.argtypes) == 2

    dx = win_capture._configure_dxgi(DummyDll())
    assert len(dx.CreateDXGIFactory1.argtypes) == 2

    d3d = win_capture._configure_d3d11(DummyDll())
    assert len(d3d.D3D11CreateDevice.argtypes) == 10


def test_win_capture_has_no_emit_or_request_calls():
    """CI guardrail: test_protocol_spec.py AST-scans all src/simmy/*.py for .emit/.request."""
    tree = ast.parse((REPO_ROOT / "src" / "simmy" / "win_capture.py").read_text(encoding="utf-8"))
    bad: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in ("emit", "request"):
                bad.append(f"{node.lineno}:{node.func.attr}")
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in ("emit", "request"):
            bad.append(f"def:{node.lineno}:{node.name}")
    assert bad == []


# ===========================================================================
# 2. DWM Shadow Cropping, Extended Frame Bounds & Cloaking
# ===========================================================================


def test_compute_dwm_crop_strips_win11_drop_shadow_and_clamps_safely():
    # Typical Win10/11 7px drop shadow on left, right, bottom (0px top)
    win_rect = (100, 50, 914, 657)
    ext_rect = (107, 50, 907, 650)
    assert compute_dwm_crop(win_rect, ext_rect) == (7, 0, 807, 600)

    # Window positioned on negative-X left-of-primary monitor
    neg_win = (-1007, 100, -193, 707)
    neg_ext = (-1000, 100, -200, 700)
    assert compute_dwm_crop(neg_win, neg_ext) == (7, 0, 807, 600)

    # Extended rect larger than window rect clamps cleanly to (0, 0, win_w, win_h)
    assert compute_dwm_crop((100, 50, 500, 350), (90, 40, 520, 370)) == (0, 0, 400, 300)

    # Disjoint or missing extended rect falls back safely to full window rect
    assert compute_dwm_crop((100, 50, 500, 350), None) == (0, 0, 400, 300)
    assert compute_dwm_crop((100, 50, 500, 350), (900, 900, 1100, 1100)) == (0, 0, 400, 300)

    # Zero-sized window
    assert compute_dwm_crop((10, 10, 10, 10), (10, 10, 10, 10)) == (0, 0, 0, 0)


def test_get_extended_frame_bounds_and_cloaked_mock_win32(monkeypatch: pytest.MonkeyPatch):
    class FakeDwm:
        def __init__(self, *, fail_bounds: bool = False, cloaked: int = 0) -> None:
            self.fail_bounds = fail_bounds
            self.cloaked = cloaked

        def DwmGetWindowAttribute(self, _hwnd: int, attr: int, out_ptr: Any, size: int) -> int:
            if attr == DWMWA_EXTENDED_FRAME_BOUNDS:
                assert size == 16
                if self.fail_bounds:
                    return -2147467259  # E_FAIL
                rc = out_ptr._obj
                rc.left, rc.top, rc.right, rc.bottom = 107, 50, 907, 650
                return 0
            if attr == DWMWA_CLOAKED:
                assert size == 4
                out_ptr._obj.value = self.cloaked
                return 0
            return -1

    class FakeUser32:
        def GetWindowRect(self, _hwnd: int, rc_ptr: Any) -> int:
            rc = rc_ptr._obj
            rc.left, rc.top, rc.right, rc.bottom = 100, 50, 914, 657
            return 1

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32())
    monkeypatch.setattr(win_capture, "_get_dwmapi", lambda: FakeDwm(fail_bounds=False, cloaked=2))
    assert get_extended_frame_bounds(42) == (107, 50, 907, 650)
    assert is_window_cloaked(42) is True

    # DWM failure falls back to GetWindowRect; uncloaked returns False
    monkeypatch.setattr(win_capture, "_get_dwmapi", lambda: FakeDwm(fail_bounds=True, cloaked=0))
    assert get_extended_frame_bounds(42) == (100, 50, 914, 657)
    assert is_window_cloaked(42) is False


# ===========================================================================
# 3. Multi-Monitor Enumeration, Negative Coords & 150% DPI
# ===========================================================================


def _sample_monitors() -> list[MonitorInfo]:
    return [
        MonitorInfo(
            index=0,
            hmonitor=0x1001,
            device=r"\\.\DISPLAY1",
            left=0,
            top=0,
            width=2560,
            height=1440,
            work_rect=(0, 0, 2560, 1400),
            dpi_x=96,
            dpi_y=96,
            scale=1.0,
            is_primary=True,
        ),
        MonitorInfo(
            index=1,
            hmonitor=0x1002,
            device=r"\\.\DISPLAY2",
            left=-1920,
            top=0,
            width=1920,
            height=1080,
            work_rect=(-1920, 0, 0, 1040),
            dpi_x=144,
            dpi_y=144,
            scale=1.5,
            is_primary=False,
        ),
    ]


def test_enum_monitors_sorts_primary_first_and_reads_150_dpi(monkeypatch: pytest.MonkeyPatch):
    records = {
        # Secondary left monitor enumerated FIRST to prove primary-first sorting
        0x2002: {
            "rc": (-1920, 0, 0, 1080),
            "work": (-1920, 0, 0, 1040),
            "flags": 0,
            "device": r"\\.\DISPLAY2",
            "dpi": (144, 144),
        },
        0x2001: {
            "rc": (0, 0, 2560, 1440),
            "work": (0, 0, 2560, 1400),
            "flags": MONITORINFOF_PRIMARY,
            "device": r"\\.\DISPLAY1",
            "dpi": (96, 96),
        },
    }

    class FakeUser32:
        def EnumDisplayMonitors(self, _hdc: Any, _clip: Any, cb: Any, _lparam: int) -> int:
            for hmon in records:
                cb(hmon, 0, None, 0)
            return 1

        def GetMonitorInfoW(self, hmon: int, mi_ptr: Any) -> int:
            mi = mi_ptr._obj
            assert mi.cbSize == 104
            rec = records[hmon]
            mi.rcMonitor.left, mi.rcMonitor.top, mi.rcMonitor.right, mi.rcMonitor.bottom = rec["rc"]
            mi.rcWork.left, mi.rcWork.top, mi.rcWork.right, mi.rcWork.bottom = rec["work"]
            mi.dwFlags = rec["flags"]
            mi.set_device_name(rec["device"])
            return 1

        def MonitorFromWindow(self, hwnd: int, _flags: int) -> int:
            return 0x2002 if hwnd == 99 else 0x2001

    class FakeShcore:
        def GetDpiForMonitor(self, hmon: int, _dpi_type: int, dx_ptr: Any, dy_ptr: Any) -> int:
            dx, dy = records[hmon]["dpi"]
            dx_ptr._obj.value = dx
            dy_ptr._obj.value = dy
            return 0

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32())
    monkeypatch.setattr(win_capture, "_get_shcore", lambda: FakeShcore())

    mons = enum_monitors()
    assert len(mons) == 2
    assert mons[0].index == 0 and mons[0].is_primary is True and mons[0].device == r"\\.\DISPLAY1"
    assert mons[0].scale == 1.0 and mons[0].rect == (0, 0, 2560, 1440)
    assert mons[1].index == 1 and mons[1].is_primary is False and mons[1].device == r"\\.\DISPLAY2"
    assert mons[1].left == -1920 and mons[1].dpi_x == 144 and mons[1].scale == 1.5

    # monitor_for_hwnd resolves secondary monitor by HMONITOR
    assert monitor_for_hwnd(99, mons) == mons[1]
    assert monitor_for_hwnd(10, mons) == mons[0]

    # Safe 96-DPI fallback when shcore is unavailable
    monkeypatch.setattr(win_capture, "_get_shcore", lambda: None)
    mons_fallback = enum_monitors()
    assert all(m.dpi_x == 96 and m.dpi_y == 96 and m.scale == 1.0 for m in mons_fallback)


def test_monitor_for_point_and_rect_negative_coords_and_overlap():
    mons = _sample_monitors()
    primary, left_150 = mons[0], mons[1]

    # Point on left-of-primary negative-X monitor (150% DPI)
    assert monitor_for_point(mons, -960, 540) == left_150
    assert monitor_for_point(mons, -1, 0) == left_150
    # Point on primary monitor
    assert monitor_for_point(mons, 0, 0) == primary
    assert monitor_for_point(mons, 1280, 720) == primary
    # Point in dead zone below left monitor -> nearest monitor is left_150
    assert monitor_for_point(mons, -500, 1200) == left_150
    assert monitor_for_point([], 0, 0) is None

    # Straddling rect: 700px wide on left monitor vs 300px wide on primary -> left wins
    assert monitor_for_rect(mons, (-700, 100, 300, 600)) == left_150
    # Straddling rect: 200px wide on left monitor vs 800px wide on primary -> primary wins
    assert monitor_for_rect(mons, (-200, 100, 800, 600)) == primary
    # Off-screen rect falls back to nearest monitor
    assert monitor_for_rect(mons, (-2500, 100, -2000, 400)) == left_150
    assert monitor_for_rect([], (0, 0, 100, 100)) is None


# ===========================================================================
# 4. Dual-GPU Capture Failover Ladder & GDI Handle Hygiene
# ===========================================================================


def test_failover_ladder_blank_print_window_dxgi_access_lost_gdi_to_mss():
    mons = _sample_monitors()
    blank_win = RawImage.new("RGB", (64, 48), (0, 0, 0))
    mss_img = RawImage.new("RGB", (128, 96), (30, 144, 255))

    def fake_pw(_hwnd: int) -> RawImage:
        return blank_win

    def fake_dxgi(_mon: MonitorInfo | None) -> RawImage:
        raise CaptureBackendError("dxgi", dxgi_error_name(DXGI_ERROR_ACCESS_LOST), hresult=DXGI_ERROR_ACCESS_LOST)

    def fake_gdi(_mon: MonitorInfo | None) -> RawImage:
        raise CaptureBackendError("gdi_bitblt", "BitBlt_failed:5")

    def fake_mss(_mon: MonitorInfo | None) -> tuple[RawImage, tuple[int, int, int, int]]:
        return (mss_img, (0, 0, 128, 96))

    cap = MultiMonitorCapturer(
        dxgi_backend=fake_dxgi,
        gdi_backend=fake_gdi,
        mss_backend=fake_mss,
        print_window_backend=fake_pw,
        monitors_provider=lambda: mons,
    )
    res = cap.capture_window(12345)
    assert res is not None
    assert res.backend == "mss"
    assert cap.last_backend == "mss"
    assert res.image.size == (128, 96)
    assert "print_window:blank" in cap.failover_events
    assert "dxgi:DXGI_ERROR_ACCESS_LOST" in cap.failover_events
    assert "gdi_bitblt:BitBlt_failed:5" in cap.failover_events


def test_failover_cloaked_window_dxgi_access_lost_to_gdi_bitblt(monkeypatch: pytest.MonkeyPatch):
    mons = _sample_monitors()
    gdi_img = RawImage.new("RGB", (200, 120), (10, 200, 40))

    monkeypatch.setattr(win_capture, "_get_user32", lambda: None)
    monkeypatch.setattr(win_capture, "is_window_cloaked", lambda _hwnd: True)

    def fake_dxgi(_mon: MonitorInfo | None) -> RawImage:
        raise CaptureBackendError("dxgi", dxgi_error_name(DXGI_ERROR_ACCESS_LOST), hresult=DXGI_ERROR_ACCESS_LOST)

    def fake_gdi(_mon: MonitorInfo | None) -> tuple[RawImage, tuple[int, int, int, int]]:
        return (gdi_img, (0, 0, 200, 120))

    cap = MultiMonitorCapturer(
        dxgi_backend=fake_dxgi,
        gdi_backend=fake_gdi,
        monitors_provider=lambda: mons,
    )
    res = cap.capture_window(777)
    assert res is not None
    assert res.backend == "gdi_bitblt"
    assert cap.last_backend == "gdi_bitblt"
    assert cap.failover_events == ["print_window:cloaked", "dxgi:DXGI_ERROR_ACCESS_LOST"]

    # With fallback_to_monitor=False, cloaked window returns None cleanly
    assert cap.capture_window(777, fallback_to_monitor=False) is None


def test_mock_win32_print_window_crops_dwm_shadow_and_frees_all_gdi_handles(monkeypatch: pytest.MonkeyPatch):
    # Window is 24x18 with 2px invisible shadow on left/right/bottom -> visible 20x16
    win_w, win_h = 24, 18
    buf = ctypes.create_string_buffer(win_w * win_h * 4)
    # Paint entire window bright blue in BGRA (B=255, G=0, R=0, A=255),
    # and paint the visible interior (x in 2..21, y in 0..15) bright green (B=0, G=255, R=0, A=255).
    raw = bytearray(win_w * win_h * 4)
    for y in range(win_h):
        for x in range(win_w):
            off = (y * win_w + x) * 4
            if 2 <= x < 22 and 0 <= y < 16:
                raw[off : off + 4] = bytes((0, 255, 0, 255))
            else:
                raw[off : off + 4] = bytes((255, 0, 0, 255))
    ctypes.memmove(buf, bytes(raw), len(raw))

    events: list[tuple[str, Any]] = []

    class FakeUser32:
        def IsWindow(self, _hwnd: int) -> int:
            return 1

        def IsWindowVisible(self, _hwnd: int) -> int:
            return 1

        def IsIconic(self, _hwnd: int) -> int:
            return 0

        def GetWindowRect(self, _hwnd: int, rc_ptr: Any) -> int:
            rc = rc_ptr._obj
            rc.left, rc.top, rc.right, rc.bottom = 100, 50, 124, 68
            return 1

        def MonitorFromWindow(self, _hwnd: int, _flags: int) -> int:
            return 0x1001

        def GetWindowDC(self, hwnd: int) -> int:
            events.append(("GetWindowDC", hwnd))
            return 0xDC01

        def ReleaseDC(self, hwnd: int, hdc: int) -> int:
            events.append(("ReleaseDC", (hwnd, hdc)))
            return 1

        def PrintWindow(self, hwnd: int, hdc: int, flags: int) -> int:
            assert flags == PW_RENDERFULLCONTENT
            events.append(("PrintWindow", (hwnd, hdc, flags)))
            return 1

    class FakeGdi32:
        def CreateCompatibleDC(self, hdc: int) -> int:
            events.append(("CreateCompatibleDC", hdc))
            return 0xDC02

        def CreateDIBSection(self, _dc: int, bmi_ptr: Any, usage: int, bits_ptr: Any, _sec: Any, _off: int) -> int:
            hdr = bmi_ptr._obj.bmiHeader
            assert hdr.biWidth == win_w
            assert hdr.biHeight == -win_h  # top-down DIB!
            assert hdr.biBitCount == 32
            assert usage == DIB_RGB_COLORS
            bits_ptr._obj.value = ctypes.addressof(buf)
            events.append(("CreateDIBSection", 0xB001))
            return 0xB001

        def SelectObject(self, dc: int, obj: int) -> int:
            events.append(("SelectObject", (dc, obj)))
            return 0x01D1 if obj == 0xB001 else 0xB001

        def GdiFlush(self) -> int:
            return 1

        def DeleteObject(self, obj: int) -> int:
            events.append(("DeleteObject", obj))
            return 1

        def DeleteDC(self, dc: int) -> int:
            events.append(("DeleteDC", dc))
            return 1

    class FakeDwm:
        def DwmGetWindowAttribute(self, _hwnd: int, attr: int, out_ptr: Any, _sz: int) -> int:
            if attr == DWMWA_CLOAKED:
                out_ptr._obj.value = 0
                return 0
            if attr == DWMWA_EXTENDED_FRAME_BOUNDS:
                rc = out_ptr._obj
                rc.left, rc.top, rc.right, rc.bottom = 102, 50, 122, 66
                return 0
            return -1

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32())
    monkeypatch.setattr(win_capture, "_get_gdi32", lambda: FakeGdi32())
    monkeypatch.setattr(win_capture, "_get_dwmapi", lambda: FakeDwm())

    cap = MultiMonitorCapturer(monitors_provider=_sample_monitors)
    res = cap.capture_window(555)
    assert res is not None
    assert res.backend == "print_window"
    assert cap.last_backend == "print_window"
    assert res.image.size == (20, 16)
    assert res.rect == (102, 50, 20, 16)
    # Shadow pixels (blue) were stripped; every pixel in cropped frame is green!
    assert res.image.getpixel((0, 0)) == (0, 255, 0)
    assert res.image.getpixel((19, 15)) == (0, 255, 0)

    # Strict GDI handle cleanup order: SelectObject(old) -> DeleteObject(hbm) -> DeleteDC(mem) -> ReleaseDC(wdc)
    cleanup = [
        e
        for e in events
        if e[0] in ("DeleteObject", "DeleteDC", "ReleaseDC") or e == ("SelectObject", (0xDC02, 0x01D1))
    ]
    assert cleanup == [
        ("SelectObject", (0xDC02, 0x01D1)),
        ("DeleteObject", 0xB001),
        ("DeleteDC", 0xDC02),
        ("ReleaseDC", (555, 0xDC01)),
    ]


@pytest.mark.parametrize("bitblt_ok", [True, False])
def test_mock_win32_gdi_bitblt_frees_handles_on_success_and_failure(
    monkeypatch: pytest.MonkeyPatch,
    bitblt_ok: bool,
):
    w, h = 8, 6
    buf = ctypes.create_string_buffer(bytes((10, 20, 200, 255)) * (w * h), w * h * 4)
    mon = MonitorInfo(0, 1, r"\\.\DISPLAY1", -1920, 0, w, h, (-1920, 0, -1912, 6), 144, 144, 1.5, False)
    cleaned: list[str] = []

    class FakeUser32:
        def GetDC(self, hwnd: Any) -> int:
            assert hwnd is None
            return 0xAA01

        def ReleaseDC(self, hwnd: Any, hdc: int) -> int:
            assert hwnd is None and hdc == 0xAA01
            cleaned.append("ReleaseDC")
            return 1

    class FakeGdi32:
        def CreateCompatibleDC(self, _dc: int) -> int:
            return 0xAA02

        def CreateDIBSection(self, _dc: int, bmi_ptr: Any, _u: int, bits_ptr: Any, _s: Any, _o: int) -> int:
            assert bmi_ptr._obj.bmiHeader.biHeight == -h
            bits_ptr._obj.value = ctypes.addressof(buf)
            return 0xBB01

        def SelectObject(self, _dc: int, obj: int) -> int:
            if obj == 0x01D0:
                cleaned.append("SelectOld")
            return 0x01D0

        def BitBlt(self, _dst: int, _dx: int, _dy: int, bw: int, bh: int, _src: int, sx: int, sy: int, rop: int) -> int:
            assert (bw, bh, sx, sy) == (w, h, -1920, 0)
            assert rop == (SRCCOPY | CAPTUREBLT)
            return 1 if bitblt_ok else 0

        def GdiFlush(self) -> int:
            return 1

        def DeleteObject(self, obj: int) -> int:
            assert obj == 0xBB01
            cleaned.append("DeleteObject")
            return 1

        def DeleteDC(self, dc: int) -> int:
            assert dc == 0xAA02
            cleaned.append("DeleteDC")
            return 1

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32())
    monkeypatch.setattr(win_capture, "_get_gdi32", lambda: FakeGdi32())

    if bitblt_ok:
        img = win_capture._gdi_bitblt_monitor(mon)
        assert img.size == (w, h)
        assert img.getpixel((0, 0)) == (200, 20, 10)  # BGRA -> RGB
    else:
        with pytest.raises(CaptureBackendError, match="BitBlt_failed"):
            win_capture._gdi_bitblt_monitor(mon)
    assert cleaned == ["SelectOld", "DeleteObject", "DeleteDC", "ReleaseDC"]


def test_blank_frame_detection_and_unplugged_monitor_fallback():
    assert win_capture._is_blank_frame(RawImage.new("RGB", (4, 4), (0, 0, 0))) is True
    assert win_capture._is_blank_frame(RawImage.new("RGBA", (4, 4), (0, 0, 0, 255))) is True
    assert win_capture._is_blank_frame(RawImage.new("RGB", (4, 4), (0, 1, 0))) is False

    mons = _sample_monitors()
    cap = MultiMonitorCapturer(
        dxgi_backend=lambda m: (RawImage.new("RGB", (16, 16), (255, 255, 255)), m.rect if m else (0, 0, 16, 16)),
        monitors_provider=lambda: mons,
    )
    # Out-of-range monitor index safely falls back to primary monitor (index 0)
    res = cap.capture_monitor(monitor_index=9)
    assert res.monitor_index == 0
    assert res.rect == mons[0].rect
    assert res.backend == "dxgi"


# ===========================================================================
# 5. Software Cursor Position & Compositing
# ===========================================================================


def test_get_cursor_position_and_hotspot_always_deletes_icon_bitmaps(monkeypatch: pytest.MonkeyPatch):
    deleted: list[int] = []

    class FakeUser32:
        def __init__(self, *, showing: bool = True) -> None:
            self.showing = showing

        def GetCursorInfo(self, ci_ptr: Any) -> int:
            ci = ci_ptr._obj
            assert ci.cbSize == ctypes.sizeof(CURSORINFO)
            ci.flags = CURSOR_SHOWING if self.showing else 0
            ci.hCursor = 0xC001
            ci.ptScreenPos.x = 500
            ci.ptScreenPos.y = 300
            return 1

        def GetIconInfo(self, hcur: int, ii_ptr: Any) -> int:
            assert hcur == 0xC001
            ii = ii_ptr._obj
            ii.fIcon = 0
            ii.xHotspot = 4
            ii.yHotspot = 6
            ii.hbmMask = 0xF001
            ii.hbmColor = 0xF002
            return 1

    class FakeGdi32:
        def DeleteObject(self, obj: int) -> int:
            deleted.append(obj)
            return 1

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32(showing=True))
    monkeypatch.setattr(win_capture, "_get_gdi32", lambda: FakeGdi32())
    assert get_cursor_position_and_hotspot() == (496, 294, True)
    assert deleted == [0xF001, 0xF002]

    # Hidden cursor returns visible=False without calling GetIconInfo
    deleted.clear()
    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32(showing=False))
    assert get_cursor_position_and_hotspot() == (500, 300, False)
    assert deleted == []


def test_composite_cursor_draws_sprite_and_noop_out_of_bounds():
    base = RawImage.new("RGB", (64, 64), (40, 80, 120))
    # Map screen coord (-1880, 40) on left monitor (-1920, 0) at 0.5x scale -> pixel (20, 20)
    baked = composite_cursor(base, -1880, 40, origin_x=-1920, origin_y=0, scale_x=0.5, scale_y=0.5)

    # Tip at (20, 20) is crisp black outline; interior at (21, 22) is crisp white fill
    assert baked.getpixel((20, 20)) == (0, 0, 0)
    assert baked.getpixel((21, 22)) == (255, 255, 255)
    # Untouched background pixel & original image was never mutated
    assert baked.getpixel((0, 0)) == (40, 80, 120)
    assert base.getpixel((20, 20)) == (40, 80, 120)

    # Completely out of bounds -> unmodified copy
    oob = composite_cursor(base, 5000, 5000)
    assert oob.data == base.data
    oob_neg = composite_cursor(base, -100, -100)
    assert oob_neg.data == base.data

    # Works cleanly for RGBA and L modes too
    rgba = RawImage.new("RGBA", (32, 32), (10, 20, 30, 255))
    baked_rgba = composite_cursor(rgba, 5, 5)
    assert baked_rgba.getpixel((5, 5)) == (0, 0, 0, 255)
    assert baked_rgba.getpixel((6, 7)) == (255, 255, 255, 255)


# ===========================================================================
# 6. DisplayFrameFence Staleness & Freshness Guard
# ===========================================================================


def test_display_frame_fence_staleness_checks():
    fence = DisplayFrameFence()
    assert fence.latest() is None
    stale, reason = fence.is_stale(now=10.0)
    assert stale is True and reason == "no_frame"

    stamp = fence.record(
        (0, 0, 1920, 1080),
        hwnd=4001,
        title="Notepad",
        jpeg_bytes=b"\xff\xd8mock-jpeg\xff\xd9",
        backend="dxgi",
        now=100.0,
    )
    assert stamp.seq == 1
    assert stamp.backend == "dxgi"
    assert len(stamp.pixel_hash) == 16
    assert fence.latest() == stamp

    # Fresh pass
    assert fence.is_stale(max_age_s=2.0, current_hwnd=4001, current_rect=(0, 0, 1920, 1080), now=101.5) == (
        False,
        "fresh",
    )

    # Expired age
    stale, reason = fence.is_stale(max_age_s=2.0, current_hwnd=4001, current_rect=(0, 0, 1920, 1080), now=102.5)
    assert stale is True and reason.startswith("expired:")

    # HWND changed
    stale, reason = fence.is_stale(max_age_s=2.0, current_hwnd=9999, current_rect=(0, 0, 1920, 1080), now=100.5)
    assert stale is True and "hwnd_changed:4001->9999" in reason

    # Monitor rect changed
    stale, reason = fence.is_stale(max_age_s=2.0, current_hwnd=4001, current_rect=(-1920, 0, 1920, 1080), now=100.5)
    assert stale is True and "rect_changed:" in reason

    # Reset clears latest while next record advances monotonic seq
    fence.reset()
    assert fence.is_stale(now=100.5) == (True, "no_frame")
    stamp2 = fence.record((0, 0, 1920, 1080), now=101.0)
    assert stamp2.seq == 2


# ===========================================================================
# 7. UIPI Integrity-Level Pre-Check (Policy + Mock Win32 Token Queries)
# ===========================================================================


def test_evaluate_uipi_policy_matrix():
    # Medium -> High: blocked
    st = evaluate_uipi(SECURITY_MANDATORY_MEDIUM_RID, SECURITY_MANDATORY_HIGH_RID, target_elevated=True)
    assert st.blocked is True
    assert st.target_elevated is True
    assert st.reason == UIPI_BLOCKED_MESSAGE

    # Medium -> Medium: allowed
    st = evaluate_uipi(SECURITY_MANDATORY_MEDIUM_RID, SECURITY_MANDATORY_MEDIUM_RID)
    assert st.blocked is False
    assert st.target_elevated is False
    assert st.reason == ""

    # ERROR_ACCESS_DENIED: blocked
    st = evaluate_uipi(SECURITY_MANDATORY_MEDIUM_RID, SECURITY_MANDATORY_MEDIUM_RID, access_denied=True)
    assert st.blocked is True
    assert st.target_elevated is True
    assert "Administrator / UIPI" in st.reason

    # uiAccess=True target vs uiAccess=False self at Medium: blocked
    st = evaluate_uipi(
        SECURITY_MANDATORY_MEDIUM_RID,
        SECURITY_MANDATORY_MEDIUM_RID,
        self_ui_access=False,
        target_ui_access=True,
    )
    assert st.blocked is True
    assert st.target_ui_access is True
    assert st.reason == UIPI_BLOCKED_MESSAGE

    # High -> High: allowed
    st = evaluate_uipi(SECURITY_MANDATORY_HIGH_RID, SECURITY_MANDATORY_HIGH_RID, target_elevated=True)
    assert st.blocked is False
    assert st.target_elevated is True
    assert st.reason == ""

    # Medium uiAccess=True -> Medium uiAccess=True: allowed
    st = evaluate_uipi(
        SECURITY_MANDATORY_MEDIUM_RID,
        SECURITY_MANDATORY_MEDIUM_RID,
        self_ui_access=True,
        target_ui_access=True,
    )
    assert st.blocked is False


def test_check_uipi_access_mock_win32_tokens_and_handle_cleanup(monkeypatch: pytest.MonkeyPatch):
    # Pre-allocated fake SID sub-authority storage per token handle
    class FakeSecurityWorld:
        def __init__(self, self_cfg: dict[str, Any], target_cfg: dict[str, Any]) -> None:
            self.self_cfg = self_cfg
            self.target_cfg = target_cfg
            self.last_error = 0
            self.closed_handles: list[int] = []
            self.opened_handles: list[int] = []
            # Keep ctypes backing buffers alive for SID pointers
            self._sub_count = ctypes.c_ubyte(1)
            self._rids: dict[int, ctypes.c_uint32] = {
                0x5101: ctypes.c_uint32(self_cfg["rid"]),
                0x5102: ctypes.c_uint32(target_cfg["rid"]),
            }

        def make_user32(self) -> Any:
            class U:
                def GetWindowThreadProcessId(_self, _hwnd: int, pid_ptr: Any) -> int:
                    pid_ptr._obj.value = 424242
                    return 1

            return U()

        def make_kernel32(self) -> Any:
            world = self

            class K:
                def GetCurrentProcess(_self) -> int:
                    return 0xFFFFFFFF  # pseudo-handle — MUST NOT be closed!

                def OpenProcess(_self, access: int, inherit: int, pid: int) -> int:
                    assert access == PROCESS_QUERY_LIMITED_INFORMATION
                    assert inherit == 0
                    assert pid == 424242
                    if world.target_cfg.get("open_denied"):
                        world.last_error = ERROR_ACCESS_DENIED
                        return 0
                    world.opened_handles.append(0x7002)
                    return 0x7002

                def CloseHandle(_self, h: int) -> int:
                    world.closed_handles.append(h)
                    return 1

            return K()

        def make_advapi32(self) -> Any:
            world = self

            class A:
                def OpenProcessToken(_self, hproc: int, access: int, out_ptr: Any) -> int:
                    assert access == TOKEN_QUERY
                    if hproc == 0xFFFFFFFF:
                        world.opened_handles.append(0x8001)
                        out_ptr._obj.value = 0x8001
                        return 1
                    if world.target_cfg.get("token_denied"):
                        world.last_error = ERROR_ACCESS_DENIED
                        return 0
                    world.opened_handles.append(0x8002)
                    out_ptr._obj.value = 0x8002
                    return 1

                def GetTokenInformation(_self, htok: int, info_cls: int, buf: Any, buf_len: int, ret_ptr: Any) -> int:
                    cfg = world.self_cfg if htok == 0x8001 else world.target_cfg
                    sid_id = 0x5101 if htok == 0x8001 else 0x5102
                    if info_cls == TokenIntegrityLevel:
                        need = ctypes.sizeof(TOKEN_MANDATORY_LABEL)
                        ret_ptr._obj.value = need
                        if buf is None or buf_len < need:
                            return 0
                        lbl = TOKEN_MANDATORY_LABEL()
                        lbl.Label.Sid = sid_id
                        lbl.Label.Attributes = 0x20
                        ctypes.memmove(buf, ctypes.byref(lbl), need)
                        return 1
                    if info_cls == TokenUIAccess:
                        buf._obj.value = 1 if cfg.get("ui_access") else 0
                        ret_ptr._obj.value = 4
                        return 1
                    if info_cls == TokenElevation:
                        buf._obj.TokenIsElevated = 1 if cfg.get("elevated") else 0
                        ret_ptr._obj.value = 4
                        return 1
                    return 0

                def GetSidSubAuthorityCount(_self, _sid_ptr: int) -> Any:
                    return ctypes.pointer(world._sub_count)

                def GetSidSubAuthority(_self, sid_ptr: int, idx: int) -> Any:
                    assert idx == 0
                    return ctypes.pointer(world._rids[sid_ptr])

            return A()

    cases = [
        (
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": False, "elevated": False},
            {"rid": SECURITY_MANDATORY_HIGH_RID, "ui_access": False, "elevated": True},
            True,
            True,
        ),
        (
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": False, "elevated": False},
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": False, "elevated": False},
            False,
            False,
        ),
        (
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": False, "elevated": False},
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "open_denied": True},
            True,
            True,
        ),
        (
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": False, "elevated": False},
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "token_denied": True},
            True,
            True,
        ),
        (
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": False, "elevated": False},
            {"rid": SECURITY_MANDATORY_MEDIUM_RID, "ui_access": True, "elevated": False},
            True,
            False,
        ),
        (
            {"rid": SECURITY_MANDATORY_HIGH_RID, "ui_access": False, "elevated": True},
            {"rid": SECURITY_MANDATORY_HIGH_RID, "ui_access": False, "elevated": True},
            False,
            True,
        ),
    ]

    for self_cfg, target_cfg, expect_blocked, expect_elevated in cases:
        world = FakeSecurityWorld(self_cfg, target_cfg)
        monkeypatch.setattr(win_capture, "_get_user32", world.make_user32)
        monkeypatch.setattr(win_capture, "_get_kernel32", world.make_kernel32)
        monkeypatch.setattr(win_capture, "_get_advapi32", world.make_advapi32)
        monkeypatch.setattr(win_capture, "_get_last_error", lambda w=world: w.last_error)

        status = check_uipi_access(1234)
        assert status.blocked is expect_blocked
        assert status.target_elevated is expect_elevated
        # Every real opened handle was closed; GetCurrentProcess pseudo-handle was NEVER closed
        assert sorted(world.closed_handles) == sorted(world.opened_handles)
        assert 0xFFFFFFFF not in world.closed_handles


# ===========================================================================
# 8. win_native.py Wiring (WinScreenCapture, query_foreground_ax, check_target_uipi)
# ===========================================================================


def test_win_native_screen_capture_fence_backend_and_cursor_baking(monkeypatch: pytest.MonkeyPatch):
    cap = win_native.WinScreenCapture(monitor_index=1, bake_cursor=True)
    assert isinstance(cap.capturer, MultiMonitorCapturer)
    assert isinstance(cap.fence, DisplayFrameFence)

    frame_img = RawImage.new("RGB", (64, 48), (50, 100, 150))
    cap.capturer = MultiMonitorCapturer(
        gdi_backend=lambda _m: (frame_img, (-1920, 0, 64, 48)),
        monitors_provider=_sample_monitors,
    )
    monkeypatch.setattr(win_capture, "get_cursor_tip_position", lambda: (-1900, 15, True))

    jpeg, out_w, out_h, rect = cap.grab(max_width=1280, quality=85)
    assert jpeg.startswith(b"\xff\xd8")
    assert (out_w, out_h) == (64, 48)
    assert rect == (-1920, 0, 64, 48)
    assert cap.last_backend == "gdi_bitblt"

    stamp = cap.fence.latest()
    assert stamp is not None
    assert stamp.seq == 1
    assert stamp.rect == (-1920, 0, 64, 48)
    assert stamp.backend == "gdi_bitblt"
    assert len(stamp.pixel_hash) == 16

    # Decoded JPEG contains dark pointer pixels near (20, 15) vs original blue background
    decoded = RawImage.from_bytes(jpeg)
    tip_r, tip_g, tip_b = decoded.getpixel((20, 15))
    assert (tip_r + tip_g + tip_b) < 120


def test_win_native_query_foreground_ax_delegates_to_win_uia_with_safe_fallback(monkeypatch: pytest.MonkeyPatch):
    calls: list[dict[str, Any]] = []
    fake_uia = types.ModuleType("simmy.win_uia")

    def fake_query_foreground_ax(
        frame_w: int = 1280,
        frame_h: int = 720,
        display_rect: tuple[int, int, int, int] | None = None,
        exclude_pids: set[int] | None = None,
    ) -> tuple[str | None, list[dict[str, Any]]]:
        calls.append(
            {
                "frame_w": frame_w,
                "frame_h": frame_h,
                "display_rect": display_rect,
                "exclude_pids": exclude_pids,
            }
        )
        return ("notepad — Untitled", [{"role": "button", "name": "Save", "x": 10, "y": 20, "w": 60, "h": 24}])

    fake_uia.query_foreground_ax = fake_query_foreground_ax  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "simmy.win_uia", fake_uia)

    label, elems = win_native.query_foreground_ax(
        frame_w=1024,
        frame_h=768,
        display_rect=(0, 0, 1920, 1080),
        exclude_pids={999},
    )
    assert label == "notepad — Untitled"
    assert len(elems) == 1 and elems[0]["name"] == "Save"
    assert calls == [
        {
            "frame_w": 1024,
            "frame_h": 768,
            "display_rect": (0, 0, 1920, 1080),
            "exclude_pids": {999},
        }
    ]

    # Unexpected exception in win_uia falls back cleanly without crashing
    def boom(**_kwargs: Any) -> Any:
        raise RuntimeError("UIA COM crash")

    fake_uia.query_foreground_ax = boom  # type: ignore[attr-defined]
    fb_label, fb_elems = win_native.query_foreground_ax()
    assert fb_elems == []
    assert fb_label is None or isinstance(fb_label, str)

    # check_target_uipi delegates cleanly to win_capture.check_uipi_access
    st = win_native.check_target_uipi(0)
    assert st.blocked is False


# ===========================================================================
# 9. Wave 1 Adversarial Critic Regression Tests (P0-5, P1-4, P1-6, P2-1)
# ===========================================================================


class _MockCOMObject:
    """In-memory COM vtable helper for cross-platform DXGI/D3D11 tests."""

    def __init__(self, num_slots: int = 52) -> None:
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
            VTABLE_IUNKNOWN_QUERYINTERFACE, _qi, ctypes.c_int32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
        )
        self.set_slot(VTABLE_IUNKNOWN_ADDREF, _addref, ctypes.c_uint32)
        self.set_slot(VTABLE_IUNKNOWN_RELEASE, _release, ctypes.c_uint32)

    @property
    def ptr(self) -> int:
        return ctypes.addressof(self._vtable_ptr)

    def set_slot(self, slot: int, fn: Any, restype: Any, *argtypes: Any) -> None:
        cb = win_capture._CALLBACK_FACTORY(restype, ctypes.c_void_p, *argtypes)(fn)
        self._callbacks.append(cb)
        self._vtable[slot] = ctypes.cast(cb, ctypes.c_void_p)


def _run_mock_dxgi_grab(
    monkeypatch: pytest.MonkeyPatch,
    frame_sequence: list[tuple[int, int, int, int]],
    *,
    pixel_bgra: bytes = bytes((20, 180, 40, 255)),
) -> tuple[Any, dict[str, Any]]:
    """Run ``_dxgi_grab_monitor`` against an in-memory COM mock returning ``frame_sequence``.

    Each item in ``frame_sequence`` is ``(hr, last_present_time, accumulated_frames, protected_masked)``.
    """
    w, h = 4, 4
    mon = MonitorInfo(0, 0x1001, r"\\.\DISPLAY1", 0, 0, w, h, (0, 0, w, h), 96, 96, 1.0, True)
    buf = ctypes.create_string_buffer(pixel_bgra * (w * h), w * h * 4)

    stats: dict[str, Any] = {"acquire_calls": 0, "release_frame_calls": 0, "desktop_res_objs": []}

    gpu_tex = _MockCOMObject(16)
    staging_tex = _MockCOMObject(16)

    def _get_tex_desc(_this: int, pdesc: Any) -> None:
        d = pdesc.contents
        d.Width = w
        d.Height = h
        d.Format = DXGI_FORMAT_B8G8R8A8_UNORM

    gpu_tex.set_slot(VTABLE_ID3D11TEXTURE2D_GETDESC, _get_tex_desc, None, ctypes.POINTER(D3D11_TEXTURE2D_DESC))

    d3d_device = _MockCOMObject(16)

    def _create_tex(_this: int, _pdesc: Any, _pinit: Any, pptex: Any) -> int:
        pptex[0] = staging_tex.ptr
        return 0

    d3d_device.set_slot(
        VTABLE_ID3D11DEVICE_CREATETEXTURE2D,
        _create_tex,
        ctypes.c_int32,
        ctypes.POINTER(D3D11_TEXTURE2D_DESC),
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )

    d3d_ctx = _MockCOMObject(52)
    d3d_ctx.set_slot(
        VTABLE_ID3D11DEVICECONTEXT_COPYRESOURCE, lambda _t, _dst, _src: None, None, ctypes.c_void_p, ctypes.c_void_p
    )

    def _map(_this: int, _res: Any, _sub: int, _mtype: int, _flags: int, pmapped: Any) -> int:
        m = pmapped.contents
        m.pData = ctypes.addressof(buf)
        m.RowPitch = w * 4
        m.DepthPitch = w * h * 4
        return 0

    d3d_ctx.set_slot(
        VTABLE_ID3D11DEVICECONTEXT_MAP,
        _map,
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.c_uint32,
        ctypes.POINTER(D3D11_MAPPED_SUBRESOURCE),
    )
    d3d_ctx.set_slot(VTABLE_ID3D11DEVICECONTEXT_UNMAP, lambda _t, _r, _s: None, None, ctypes.c_void_p, ctypes.c_uint32)

    duplication = _MockCOMObject(20)

    def _acquire(_this: int, _timeout: int, pinfo: Any, ppres: Any) -> int:
        idx = min(stats["acquire_calls"], len(frame_sequence) - 1)
        stats["acquire_calls"] += 1
        hr, lpt, acc, prot = frame_sequence[idx]
        if hr != 0:
            ppres[0] = 0
            return hr
        info = pinfo.contents
        info.LastPresentTime = lpt
        info.AccumulatedFrames = acc
        info.ProtectedContentMaskedOut = prot
        res_obj = _MockCOMObject(10)

        def _res_qi(_t: int, priid: Any, ppv: Any) -> int:
            if priid.contents.to_bytes() == IID_ID3D11Texture2D.to_bytes():
                ppv[0] = gpu_tex.ptr
                return 0
            return -2147467262

        res_obj.set_slot(
            VTABLE_IUNKNOWN_QUERYINTERFACE,
            _res_qi,
            ctypes.c_int32,
            ctypes.POINTER(GUID),
            ctypes.POINTER(ctypes.c_void_p),
        )
        stats["desktop_res_objs"].append(res_obj)
        ppres[0] = res_obj.ptr
        return 0

    def _release_frame(_this: int) -> int:
        stats["release_frame_calls"] += 1
        return 0

    duplication.set_slot(
        VTABLE_IDXGIOUTPUTDUPLICATION_ACQUIRENEXTFRAME,
        _acquire,
        ctypes.c_int32,
        ctypes.c_uint32,
        ctypes.POINTER(DXGI_OUTDUPL_FRAME_INFO),
        ctypes.POINTER(ctypes.c_void_p),
    )
    duplication.set_slot(VTABLE_IDXGIOUTPUTDUPLICATION_RELEASEFRAME, _release_frame, ctypes.c_int32)

    output1 = _MockCOMObject(26)
    output1.set_slot(
        VTABLE_IDXGIOUTPUT1_DUPLICATEOUTPUT,
        lambda _t, _dev, ppdup: _set_ptr(ppdup, duplication.ptr),
        ctypes.c_int32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_void_p),
    )

    output = _MockCOMObject(16)

    def _out_qi(_t: int, priid: Any, ppv: Any) -> int:
        if priid.contents.to_bytes() == IID_IDXGIOutput1.to_bytes():
            ppv[0] = output1.ptr
            return 0
        return -2147467262

    output.set_slot(
        VTABLE_IUNKNOWN_QUERYINTERFACE, _out_qi, ctypes.c_int32, ctypes.POINTER(GUID), ctypes.POINTER(ctypes.c_void_p)
    )

    def _get_out_desc(_t: int, pdesc: Any) -> int:
        d = pdesc.contents
        d.AttachedToDesktop = 1
        d.Monitor = mon.hmonitor
        d.DesktopCoordinates.left = 0
        d.DesktopCoordinates.top = 0
        d.DesktopCoordinates.right = w
        d.DesktopCoordinates.bottom = h
        return 0

    output.set_slot(VTABLE_IDXGIOUTPUT_GETDESC, _get_out_desc, ctypes.c_int32, ctypes.POINTER(DXGI_OUTPUT_DESC))

    adapter = _MockCOMObject(16)

    def _enum_outputs(_t: int, idx: int, ppout: Any) -> int:
        if idx == 0:
            ppout[0] = output.ptr
            return 0
        return DXGI_ERROR_NOT_FOUND

    adapter.set_slot(
        VTABLE_IDXGIADAPTER_ENUMOUTPUTS,
        _enum_outputs,
        ctypes.c_int32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    )

    factory = _MockCOMObject(16)

    def _enum_adapters1(_t: int, idx: int, ppad: Any) -> int:
        if idx == 0:
            ppad[0] = adapter.ptr
            return 0
        return DXGI_ERROR_NOT_FOUND

    factory.set_slot(
        VTABLE_IDXGIFACTORY1_ENUMADAPTERS1,
        _enum_adapters1,
        ctypes.c_int32,
        ctypes.c_uint32,
        ctypes.POINTER(ctypes.c_void_p),
    )

    class FakeDxgi:
        def CreateDXGIFactory1(self, _riid: Any, ppf: Any) -> int:
            ppf._obj.value = factory.ptr
            return 0

    class FakeD3d11:
        def D3D11CreateDevice(
            self,
            _adapter: Any,
            _drv: int,
            _sw: Any,
            _flags: int,
            _fl: Any,
            _nfl: int,
            _sdk: int,
            ppdev: Any,
            _pfl: Any,
            ppctx: Any,
        ) -> int:
            ppdev._obj.value = d3d_device.ptr
            ppctx._obj.value = d3d_ctx.ptr
            return 0

    monkeypatch.setattr(win_capture, "_get_dxgi", lambda: FakeDxgi())
    monkeypatch.setattr(win_capture, "_get_d3d11", lambda: FakeD3d11())

    stats["com_objs"] = [factory, adapter, output, output1, d3d_device, d3d_ctx, duplication]
    return win_capture._dxgi_grab_monitor(mon, timeout_ms=60), stats


def _set_ptr(pp: Any, addr: int) -> int:
    pp[0] = addr
    return 0


def test_p0_5_dxgi_retries_zero_last_present_time_and_fails_over_on_no_present_or_blank(
    monkeypatch: pytest.MonkeyPatch,
):
    # 1. First attempt has LastPresentTime == 0 -> releases frame & retries -> second attempt succeeds!
    img, st = _run_mock_dxgi_grab(
        monkeypatch,
        [
            (0, 0, 0, 0),
            (0, 999_001, 1, 0),
        ],
    )
    assert img.size == (4, 4)
    assert img.getpixel((0, 0)) == (40, 180, 20)
    assert st["acquire_calls"] == 2
    assert st["release_frame_calls"] == 2
    assert all(r.refcount == 0 for r in st["desktop_res_objs"])
    assert all(obj.refcount == 0 for obj in st["com_objs"])

    # 2. All 3 attempts have LastPresentTime == 0 -> raises dxgi_no_present_frame cleanly!
    with pytest.raises(CaptureBackendError, match="dxgi_no_present_frame") as exc_info:
        _run_mock_dxgi_grab(monkeypatch, [(0, 0, 0, 0), (0, 0, 0, 0), (0, 0, 0, 0)])
    assert exc_info.value.reason == "dxgi_no_present_frame"

    # 3. ProtectedContentMaskedOut != 0 -> raises dxgi_no_present_frame immediately!
    with pytest.raises(CaptureBackendError, match="dxgi_no_present_frame"):
        _run_mock_dxgi_grab(monkeypatch, [(0, 12345, 1, 1)])

    # 4. MultiMonitorCapturer fails over to gdi_bitblt when DXGI raises dxgi_no_present_frame OR returns blank frame!
    mons = _sample_monitors()
    gdi_img = RawImage.new("RGB", (32, 24), (10, 120, 240))

    cap_no_present = MultiMonitorCapturer(
        dxgi_backend=lambda _m: (_ for _ in ()).throw(CaptureBackendError("dxgi", "dxgi_no_present_frame")),
        gdi_backend=lambda _m: (gdi_img, (0, 0, 32, 24)),
        monitors_provider=lambda: mons,
    )
    res1 = cap_no_present.capture_monitor(0)
    assert res1.backend == "gdi_bitblt"
    assert cap_no_present.failover_events == ["dxgi:dxgi_no_present_frame"]

    blank_dxgi = RawImage.new("RGB", (32, 24), (0, 0, 0))
    cap_blank = MultiMonitorCapturer(
        dxgi_backend=lambda _m: (blank_dxgi, (0, 0, 32, 24)),
        gdi_backend=lambda _m: (gdi_img, (0, 0, 32, 24)),
        monitors_provider=lambda: mons,
    )
    res2 = cap_blank.capture_monitor(0)
    assert res2.backend == "gdi_bitblt"
    assert cap_blank.last_backend == "gdi_bitblt"
    assert cap_blank.failover_events == ["dxgi:blank_frame"]


def test_p1_4_uipi_self_ui_access_allows_medium_to_high_and_hwnd_at_point(monkeypatch: pytest.MonkeyPatch):
    # Medium (or MediumPlus) with self_ui_access=True targeting High (not access_denied) -> ALLOWED!
    st_med = evaluate_uipi(
        SECURITY_MANDATORY_MEDIUM_RID,
        SECURITY_MANDATORY_HIGH_RID,
        self_ui_access=True,
        target_elevated=True,
        access_denied=False,
    )
    assert st_med.blocked is False
    assert st_med.target_elevated is True
    assert st_med.reason == ""

    st_med_plus = evaluate_uipi(
        SECURITY_MANDATORY_MEDIUM_PLUS_RID,
        SECURITY_MANDATORY_HIGH_RID,
        self_ui_access=True,
        target_ui_access=True,
        target_elevated=True,
        access_denied=False,
    )
    assert st_med_plus.blocked is False

    # Still BLOCKED when targeting SYSTEM, or self < Medium, or access_denied=True!
    st_sys = evaluate_uipi(
        SECURITY_MANDATORY_MEDIUM_RID,
        SECURITY_MANDATORY_SYSTEM_RID,
        self_ui_access=True,
    )
    assert st_sys.blocked is True

    st_low = evaluate_uipi(
        SECURITY_MANDATORY_LOW_RID,
        SECURITY_MANDATORY_HIGH_RID,
        self_ui_access=True,
    )
    assert st_low.blocked is True

    st_denied = evaluate_uipi(
        SECURITY_MANDATORY_MEDIUM_RID,
        SECURITY_MANDATORY_HIGH_RID,
        self_ui_access=True,
        access_denied=True,
    )
    assert st_denied.blocked is True

    # hwnd_at_point returns 0 when user32 unavailable (non-Windows)
    monkeypatch.setattr(win_capture, "_get_user32", lambda: None)
    assert hwnd_at_point(100, 200) == 0

    # hwnd_at_point calls WindowFromPoint(POINT(x, y)) + GetAncestor(hwnd, GA_ROOT=2)
    seen_calls: list[tuple[str, Any]] = []

    class FakeUser32:
        def WindowFromPoint(self, pt: POINT) -> int:
            seen_calls.append(("WindowFromPoint", (int(pt.x), int(pt.y))))
            return 0xC001 if pt.x >= 0 else 0

        def GetAncestor(self, hwnd: int, flags: int) -> int:
            seen_calls.append(("GetAncestor", (hwnd, flags)))
            assert flags == GA_ROOT == 2
            return 0xA001

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32())
    assert hwnd_at_point(320, 240) == 0xA001
    assert seen_calls == [("WindowFromPoint", (320, 240)), ("GetAncestor", (0xC001, 2))]
    assert hwnd_at_point(-50, 10) == 0


def test_p2_1_cursor_tip_lands_dead_on_pointer_even_with_nonzero_hotspot(monkeypatch: pytest.MonkeyPatch):
    # Windows reports cursor tip at (30, 25) with a crosshair/I-beam hotspot (12, 14)
    deleted: list[int] = []

    class FakeUser32:
        def GetCursorInfo(self, ci_ptr: Any) -> int:
            ci = ci_ptr._obj
            ci.flags = CURSOR_SHOWING
            ci.hCursor = 0xC009
            ci.ptScreenPos.x = 30
            ci.ptScreenPos.y = 25
            return 1

        def GetIconInfo(self, _hcur: int, ii_ptr: Any) -> int:
            ii = ii_ptr._obj
            ii.xHotspot = 12
            ii.yHotspot = 14
            ii.hbmMask = 0xE001
            ii.hbmColor = 0xE002
            return 1

    class FakeGdi32:
        def DeleteObject(self, obj: int) -> int:
            deleted.append(obj)
            return 1

    monkeypatch.setattr(win_capture, "_get_user32", lambda: FakeUser32())
    monkeypatch.setattr(win_capture, "_get_gdi32", lambda: FakeGdi32())

    # get_cursor_tip_position returns TRUE pointer tip (30, 25), NOT shifted by hotspot!
    assert get_cursor_tip_position() == (30, 25, True)
    # Backwards-compatible get_cursor_position_and_hotspot returns bitmap origin (18, 11) and frees bitmaps
    assert get_cursor_position_and_hotspot() == (18, 11, True)
    assert deleted == [0xE001, 0xE002]

    # WinScreenCapture.grab(bake_cursor=True) places arrow tip DEAD-ON (30, 25), leaving (18, 11) untouched!
    cap = win_native.WinScreenCapture(monitor_index=0, bake_cursor=True)
    frame_img = RawImage.new("RGB", (64, 64), (40, 120, 200))
    cap.capturer = MultiMonitorCapturer(
        gdi_backend=lambda _m: (frame_img, (0, 0, 64, 64)),
        monitors_provider=_sample_monitors,
    )
    jpeg, _w, _h, _rect = cap.grab(max_width=64, quality=95)
    decoded = RawImage.from_bytes(jpeg)
    # Tip at (30, 25) is black outline (< 80 sum); shifted old position (18, 11) remains bright blue background!
    assert sum(decoded.getpixel((30, 25))) < 90
    old_r, old_g, old_b = decoded.getpixel((18, 11))
    assert old_b > 150 and old_g > 90


def test_p1_6_win_screen_capture_is_frame_stale_delegates_to_fence():
    cap = win_native.WinScreenCapture(monitor_index=0, bake_cursor=False)
    stale, reason = cap.is_frame_stale()
    assert stale is True and reason == "no_frame"

    frame_img = RawImage.new("RGB", (64, 48), (60, 100, 140))
    cap.capturer = MultiMonitorCapturer(
        gdi_backend=lambda _m: (frame_img, (0, 0, 64, 48)),
        monitors_provider=_sample_monitors,
    )
    cap.grab(max_width=64, quality=85)
    stamp = cap.fence.latest()
    assert stamp is not None

    assert cap.is_frame_stale(
        max_age_s=2.0, current_hwnd=stamp.hwnd, current_rect=(0, 0, 64, 48), now=stamp.captured_at + 0.5
    ) == (
        False,
        "fresh",
    )
    stale_age, reason_age = cap.is_frame_stale(max_age_s=2.0, now=stamp.captured_at + 3.0)
    assert stale_age is True and reason_age.startswith("expired:")

    stale_hwnd, reason_hwnd = cap.is_frame_stale(current_hwnd=stamp.hwnd + 1, now=stamp.captured_at + 0.1)
    assert stale_hwnd is True and "hwnd_changed:" in reason_hwnd

    stale_rect, reason_rect = cap.is_frame_stale(current_rect=(10, 10, 64, 48), now=stamp.captured_at + 0.1)
    assert stale_rect is True and "rect_changed:" in reason_rect
