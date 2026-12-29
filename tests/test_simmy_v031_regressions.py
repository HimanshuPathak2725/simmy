"""Regression tests for Simmy v0.3.1 fixes ported onto the standalone v0.3 architecture:

1. File Manager aliases & prefer_focus_existing for Windows 11 tabbed Explorer.
2. Scroll direction & pixel-to-wheel detent scaling in WinNativeController._do_scroll.
3. Logged-in browser action confirmation context propagation (task + target_label) and
   foreground focus restoration on approval.
4. WebView2 Composition unfocused entry-animation visibility & GaussianBlur Acrylic cleanup.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from simmy import __version__, win_native
from simmy.decide.local import risky
from simmy.server import UI_HTML_PATH
from simmy.server.dispatch import WireGate
from simmy.win_host import DEFAULT_SETTINGS, SimmyHost
from simmy.win_webview2 import CLSID_D2D1GaussianBlur, Win11BackdropCompositor


def test_version_is_0_3_2():
    assert __version__ == "0.3.2"


def test_file_manager_aliases_resolve_and_prefer_focus_existing():
    for alias in ("file manager", "files", "this pc", "my computer", "file explorer", "explorer"):
        spec = win_native.resolve_app(alias)
        assert spec.is_explorer, f"alias {alias!r} did not resolve to explorer AppSpec"
        assert spec.prefer_focus_existing is True, f"alias {alias!r} must prefer focusing existing window"


def test_scroll_pixels_to_wheel_delta_directions_and_bounds():
    # Positive dy = scroll DOWN -> negative Win32 MOUSEEVENTF_WHEEL
    assert win_native.scroll_pixels_to_wheel_delta(360, vertical=True) == -360
    assert win_native.scroll_pixels_to_wheel_delta(400, vertical=True) == -360
    # Negative dy = scroll UP -> positive Win32 MOUSEEVENTF_WHEEL
    assert win_native.scroll_pixels_to_wheel_delta(-240, vertical=True) == 240
    # Minimum 1 detent for small non-zero scrolls so Win32 Explorer always moves
    assert win_native.scroll_pixels_to_wheel_delta(15, vertical=True) == -120
    assert win_native.scroll_pixels_to_wheel_delta(-15, vertical=True) == 120
    # Horizontal: positive dx = RIGHT -> positive MOUSEEVENTF_HWHEEL
    assert win_native.scroll_pixels_to_wheel_delta(240, vertical=False) == 240
    assert win_native.scroll_pixels_to_wheel_delta(-240, vertical=False) == -240
    # Zero / clamping
    assert win_native.scroll_pixels_to_wheel_delta(0, vertical=True) == 0
    assert abs(win_native.scroll_pixels_to_wheel_delta(999_999, vertical=True)) <= win_native.MAX_WHEEL_DELTA


def test_win_native_do_scroll_sends_scaled_negative_wheel_for_down():
    ctrl = win_native.WinInputDriver()
    sent: list[list[Any]] = []
    moved: list[tuple[float, float]] = []
    ctrl._move_screen = lambda sx, sy: moved.append((sx, sy))  # type: ignore[method-assign]
    ctrl._send = lambda inputs: sent.append(inputs)  # type: ignore[method-assign]
    ctrl._make_mouse = lambda flags, dx=0, dy=0, data=0: (flags, data)  # type: ignore[method-assign]

    ctrl._do_scroll(500.0, 400.0, dx=0, dy=400, factor=0.0)
    assert moved == [(500.0, 400.0)]
    assert sent == [[(win_native.MOUSEEVENTF_WHEEL, -360)]]

    sent.clear()
    ctrl._do_scroll(500.0, 400.0, dx=0, dy=-240, factor=0.0)
    assert sent == [[(win_native.MOUSEEVENTF_WHEEL, 240)]]


def test_local_decider_flags_logout_and_revoke_actions():
    assert risky("Click Send button in Gmail")
    assert risky("Sign out of account")
    assert risky("Log out")
    assert risky("Revoke API token")


def test_wire_gate_ask_includes_target_label_and_active_browser():
    asked: list[dict[str, Any]] = []

    class FakeSession:
        cfg = SimpleNamespace(risk_threshold=0.5, risk_timeout_s=5.0, risk_check="mutating")
        mode = "drive"
        confirmations = True
        confirm_every_action = False
        platform = "windows"
        held: set[str] = set()
        cmd_id = 7
        ax_app = "Gmail - Google Chrome"
        _active_raw_brain = SimpleNamespace(_raw_target_label="Send")

        async def label(self, _text: str) -> None:
            pass

        async def request(self, key: str, kind: str, timeout: int, **payload: Any) -> bool:
            asked.append(payload)
            return True

    gate = WireGate(FakeSession(), decider=None)
    cmd = SimpleNamespace(verb="click", args={"x": 100, "y": 200, "button": "left"}, raw="click 100 200")
    approved = asyncio.run(gate.ask(cmd, verdict=None))
    assert approved is True
    assert len(asked) == 1
    summary = asked[0]["summary"]
    assert "Send" in summary
    assert "Gmail - Google Chrome" in summary


def test_confirm_request_restores_foreground_focus_on_approval(tmp_path: Path):
    restored: list[int] = []
    sent_brain: list[tuple[str, dict[str, Any]]] = []

    class FakeNative:
        def restore_foreground(self, hwnd: int) -> bool:
            restored.append(hwnd)
            return True

    async def run() -> None:
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        host.native = FakeNative()
        host.ui_hwnd = 100
        host.prev_foreground_hwnd = 9001
        host.brain_ws = object()
        host._show_ui_window = lambda: None  # type: ignore[method-assign]
        host._get_target_foreground_hwnd = lambda: 9001  # type: ignore[method-assign]

        async def fake_fp():
            from simmy.brain.guards import ScreenFingerprint

            return ScreenFingerprint(
                hwnd=9001,
                pid=42,
                title="Gmail - Chrome",
                rect=(0, 0, 1280, 800),
                control_type="Button",
                automation_id="send-btn",
                name="Send",
                crop_hash="abc123",
            )

        async def fake_broadcast(payload: dict[str, Any]) -> None:
            if payload.get("type") == "confirm":
                cid = payload["confirm_id"]
                asyncio.get_running_loop().call_soon(
                    lambda: (
                        host.pending_confirms[cid].set_result(True)
                        if cid in host.pending_confirms and not host.pending_confirms[cid].done()
                        else None
                    )
                )

        async def fake_send_brain(kind: str, **kwargs: Any) -> None:
            sent_brain.append((kind, kwargs))

        host._capture_approval_fingerprint = fake_fp  # type: ignore[method-assign]
        host.broadcast_ui = fake_broadcast  # type: ignore[method-assign]
        host._send_brain = fake_send_brain  # type: ignore[method-assign]

        await host._handle_confirm_request({"confirm_id": "c-send", "summary": "Click Send", "countdown_s": 5})

    asyncio.run(run())
    assert restored == [9001]
    assert sent_brain == [("confirm.reply", {"confirm_id": "c-send", "approved": True})]


def test_simmy_glass_html_has_no_opacity_zero_entry_animation_stalls():
    html = UI_HTML_PATH.read_text(encoding="utf-8")
    assert re.search(r"from\s*\{\s*opacity\s*:\s*0(?:\.0+)?\s*[;}]", html) is None
    assert 'id="sendBtn"' in html
    assert 'id="moreMenuBtn"' in html
    assert "orb-core" in html and "orb-sky" in html and "orb-spec" in html
    assert "innerHTML" not in html
    assert "localStorage" not in html


def test_default_window_pos_centers_pill_and_parks_orb_bottom_right(tmp_path: Path):
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json", initial_panel="compact")
    host._display = (0, 0, 1920, 1080, 1.25)
    px, py = host._default_window_pos(750, 72, dpi_scale=1.25)
    assert px == (1920 - 750) // 2
    assert 100 <= py <= 220

    host.panel = "dot"
    ox, oy = host._default_window_pos(70, 70, dpi_scale=1.25)
    assert ox > 1700 and oy > 850


def test_win11_backdrop_compositor_exposes_gaussian_blur_fields_and_cleans_up():
    assert CLSID_D2D1GaussianBlur.Data1 == 0x1FEB6D69
    comp = Win11BackdropCompositor(hwnd=0, width=600, height=60)
    assert comp.gaussian_blur_active is False
    comp.resize(56, 56, corner_radius=28.0, show_backdrop=False)
    comp.close()
    assert comp.gaussian_blur_active is False
    assert comp._blur_keepalive == []
