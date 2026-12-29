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


def test_version_is_0_3_3():
    assert __version__ == "0.3.3"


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


def test_consolidated_prompt_enforces_english_default_and_stays_under_budget():
    from simmy.live.tools_consolidated import CONSOLIDATED_PROMPT

    assert len(CONSOLIDATED_PROMPT.split()) <= 420
    assert "Default to English" in CONSOLIDATED_PROMPT
    assert "ambient noise" in CONSOLIDATED_PROMPT


def test_live_agent_preserves_full_reply_start_separates_sentences_and_finalizes_user_voice():
    from simmy.live.agent import LiveAgent
    from simmy.live.base import LiveEvent

    emitted: list[tuple[str, dict[str, Any]]] = []

    class FakeSession:
        clock = SimpleNamespace(now=lambda: 10.0)
        ring = SimpleNamespace(newest=lambda: None, changes=0)
        mode = "drive"
        ax_app = "VS Code"
        target_app = ""

        async def emit(self, kind: str, **payload: Any) -> None:
            emitted.append((kind, payload))

        async def emit_media(self, *_args: Any) -> None:
            pass

    class FakeBackend:
        name = "fake"
        max_fps = 1.0
        audio_rate = 16000
        prefers_crops = False

    async def run() -> None:
        agent = LiveAgent(FakeSession(), FakeBackend(), resolver=None, decider=None)

        # 1. User speaks incremental chunks, then Gemini sends finished=True with empty text (common in Bidi API).
        await agent._on_event(LiveEvent("transcript_in", text="Open the ", final=False))
        await agent._on_event(LiveEvent("transcript_in", text="Dataset plan link", final=False))
        await agent._on_event(LiveEvent("transcript_in", text="", final=True))

        user_finals = [p for k, p in emitted if k == "live.transcript" and p["role"] == "user" and p["final"]]
        assert len(user_finals) == 1
        assert user_finals[0]["text"] == "Open the Dataset plan link"
        assert any(t["role"] == "user" and "Dataset plan" in t["text"] for t in agent._conversation_turns)

        # 2. Long assistant reply (> 500 chars) keeps the START of the sentence (never [-400:] tail-sliced!).
        long_reply = "The dataset plan " + ("explains validation and governance cleanly. " * 14)
        assert len(long_reply) > 500
        await agent._on_event(LiveEvent("transcript_out", text=long_reply, final=False))
        await agent._on_event(LiveEvent("turn_complete"))

        agent_finals = [p for k, p in emitted if k == "live.transcript" and p["role"] == "agent" and p["final"]]
        assert agent_finals[-1]["text"].startswith("The dataset plan ")
        assert len(agent_finals[-1]["text"]) > 500

        # 3. Interrupted reply is flushed/cleared so next turn NEVER glues onto it without a space.
        await agent._on_event(LiveEvent("transcript_out", text="I'm focused on the terminal.", final=False))
        await agent._on_event(LiveEvent("interrupted"))
        assert agent.agent_text == ""
        await agent._on_event(LiveEvent("transcript_out", text="Running pytest now.", final=False))
        await agent._on_event(LiveEvent("turn_complete"))
        final_texts = [p["text"] for k, p in emitted if k == "live.transcript" and p["role"] == "agent" and p["final"]]
        assert final_texts[-1] == "Running pytest now."
        assert "terminal.Running" not in final_texts[-1]

    asyncio.run(run())


def test_physical_takeover_debounces_burst_calls(tmp_path: Path):
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    host._on_physical_takeover("mouse_move")
    first_ts = host._last_takeover_at
    assert host.paused is True
    host.paused = False
    # Second call within 1.0s is debounced and does not re-pause/spam _handle_stop.
    host._on_physical_takeover("mouse_move")
    assert host.paused is False
    assert host._last_takeover_at == first_ts


def test_display_tuple_reads_origin_and_width_pt_schema():
    from simmy.win_host import _display_tuple

    # Schema returned by win_native.get_primary_display() on 2560x1600 @ 1.5x laptop
    d = {"id": 1, "width_pt": 2560, "height_pt": 1600, "scale": 1.5, "origin": [1920, 0]}
    assert _display_tuple(d) == (1920, 0, 2560, 1600, 1.5)


def test_resolve_matches_windows_uia_edit_tabitem_treeitem_roles():
    from simmy.live.resolve import match_ax

    cands = [
        {"role": "edit", "title": "Search", "x": 100, "y": 40, "w": 300, "h": 28},
        {"role": "tabitem", "title": "Settings", "x": 10, "y": 5, "w": 90, "h": 28},
        {"role": "treeitem", "title": "train.html", "x": 20, "y": 200, "w": 160, "h": 22},
    ]
    hit_edit = match_ax("Search box", cands)
    assert hit_edit is not None and hit_edit[0]["role"] == "edit" and hit_edit[1] >= 0.9
    hit_tab = match_ax("Settings tab", cands)
    assert hit_tab is not None and hit_tab[0]["role"] == "tabitem" and hit_tab[1] >= 0.9
    hit_tree = match_ax("train.html", cands)
    assert hit_tree is not None and hit_tree[0]["role"] == "treeitem" and hit_tree[1] >= 0.9


def test_takeover_hook_resets_jitter_on_simmy_injected_cursor_jump():
    from simmy.win_audio import OUR_TAG, WM_MOUSEMOVE, PhysicalTakeoverHook

    fired: list[str] = []
    hook = PhysicalTakeoverHook(on_takeover=fired.append, install_win32_hooks=False)
    hook.activate()
    # 1-px mouse sensor tick at (100, 100)
    assert hook.process_mouse_event(WM_MOUSEMOVE, 100, 100, 0, 0, 100.0) is None
    # Simmy jumps cursor via tagged SendInput to (800, 500) -> resets jitter anchor
    assert hook.process_mouse_event(WM_MOUSEMOVE, 800, 500, 0, OUR_TAG, 140.0) is None
    # Another 1-px sensor tick at (801, 500) 90ms later must NOT compute 701px displacement!
    assert hook.process_mouse_event(WM_MOUSEMOVE, 801, 500, 0, 0, 190.0) is None
    assert fired == []


def test_join_transcript_preserves_decimals_urls_and_times():
    from simmy.live.agent import LiveAgent

    assert LiveAgent._join_transcript_chunk("3.", "14") == "3.14"
    assert LiveAgent._join_transcript_chunk("google.", "com") == "google.com"
    assert LiveAgent._join_transcript_chunk("10:", "30") == "10:30"
    assert LiveAgent._join_transcript_chunk("Done.", "Next step.") == "Done. Next step."


def test_gemini_live_events_yield_usage_before_turn_complete_and_interrupted_before_transcript_in():
    from simmy.live.gemini import GeminiLiveBackend

    class FakeSession:
        last_error = ""

        def __init__(self) -> None:
            self._msgs = [
                {
                    "usageMetadata": {"promptTokenCount": 46000, "responseTokenCount": 12},
                    "serverContent": {
                        "interrupted": True,
                        "inputTranscription": {"text": "stop now", "finished": True},
                        "turnComplete": True,
                    },
                },
            ]

        async def recv_message(self):
            if self._msgs:
                return self._msgs.pop(0)
            from simmy.providers.gemini_live import ProviderError

            raise ProviderError("closed")

    backend = GeminiLiveBackend("gemini-3.8-live", api_key="test-key")
    backend.session = FakeSession()  # type: ignore[assignment]

    async def run():
        return [ev.kind for ev in [e async for e in backend.events()]]

    kinds = asyncio.run(run())
    assert kinds.index("usage") < kinds.index("turn_complete")
    assert kinds.index("interrupted") < kinds.index("transcript_in")


def test_apply_window_theme_uses_ui_host_set_theme_not_legacy_edge_style(tmp_path: Path):
    themed: list[bool] = []

    class FakeUIHost:
        def set_theme(self, dark: bool) -> None:
            themed.append(dark)

    class GuardNative:
        def style_glass_window(self, *_a, **_kw):
            raise AssertionError("Legacy Edge style_glass_window must never run on native WebView2GlassHost")

    host = SimmyHost(settings={**DEFAULT_SETTINGS, "theme": "light"}, settings_file=tmp_path / "settings.json")
    host.ui_host = FakeUIHost()
    host.ui_hwnd = 999
    host.native = GuardNative()
    host._apply_window_theme()
    assert themed == [False]


def test_build_unicode_send_inputs_maps_newline_and_tab_to_vks():
    from simmy.win_cua import build_unicode_send_inputs

    inputs = build_unicode_send_inputs("hi\n\t")
    vks = [inp.ki.wVk for inp in inputs]
    assert 0x0D in vks  # VK_RETURN for terminal Enter
    assert 0x09 in vks  # VK_TAB
