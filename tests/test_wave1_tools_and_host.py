"""Wave 1 tests for the 12 consolidated Live tools, reliability guards,
Gemini Live rollover/multimodal turns, InProcessTransport, Dual-Track routing,
approval stability recheck, and UIPI pre-check.

All tests run 100% offline with fake/stub backends and zero network or OS input.
"""

from __future__ import annotations

import asyncio
import json
import socket
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from simmy import win_uia
from simmy.brain.dual_track import TrackAResult
from simmy.brain.guards import ApprovalStabilityGuard
from simmy.commands import Command, parse_line
from simmy.config import Config
from simmy.decide.local import LocalDecider
from simmy.live.agent import LIVE_PROMPT, TOOLS, LiveAgent
from simmy.live.base import LiveEvent, Usage
from simmy.live.fake import FakeLiveBackend
from simmy.live.gemini import GeminiLiveBackend
from simmy.live.resolve import Resolver
from simmy.live.tools_consolidated import (
    CONSOLIDATED_PROMPT,
    CONSOLIDATED_TOOL_NAMES,
    CONSOLIDATED_TOOLS,
)
from simmy.server.session import HEADER, Session
from simmy.types import Frame
from simmy.win_capture import (
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    UIPI_BLOCKED_MESSAGE,
    UIPIStatus,
)
from simmy.win_host import DEFAULT_SETTINGS, SimmyHost
from simmy.win_wic import RawImage

FAKE_GEMINI_KEY = "AIza" + "SyWave1OfflineTestKey0123456789abcdefg"


def _jpeg(w: int = 320, h: int = 200, color: str = "white") -> bytes:
    return RawImage.new("RGB", (w, h), color).to_jpeg()


class _FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict[str, Any]] = []

    async def send(self, msg: str | bytes) -> None:
        if isinstance(msg, str):
            self.sent.append(json.loads(msg))


def _make_session(cfg: Config | None = None) -> tuple[Session, _FakeWS]:
    ws = _FakeWS()
    s = Session(cfg or Config(provider="fake:demo", decider="local", grounder="", live_provider="fake:fixture"), ws)
    s.ring.push(Frame(_jpeg(640, 400, "white"), 640, 400, s.clock.now()), seq=1)
    return s, ws


async def _start_agent_no_loops(
    s: Session,
    *,
    ax_elements: list[dict[str, Any]] | None = None,
    mode: str = "drive",
    tool_timeout_s: float = 15.0,
) -> tuple[LiveAgent, list[str], list[tuple[str, str, dict[str, Any]]]]:
    await s.create(
        {
            "platform": "windows",
            "mode": mode,
            "drive_consent": True,
            "modes": ["dry-run", "guide", "background", "drive"],
            "capabilities": ["ax.query", "draw"],
            "displays": [],
        }
    )

    elements = list(ax_elements or [])

    async def stub_ax_query():
        return list(elements)

    s.ax_query = stub_ax_query  # type: ignore[method-assign]
    backend = FakeLiveBackend("fixture")
    resolver = Resolver(s.ax_query, None, s.ring.newest)
    agent = LiveAgent(s, backend, resolver, LocalDecider(), tool_timeout_s=tool_timeout_s)
    await agent.start()
    for t in agent.loops:
        t.cancel()
    await asyncio.gather(*agent.loops, return_exceptions=True)
    agent.loops.clear()

    dispatched: list[str] = []
    replies: list[tuple[str, str, dict[str, Any]]] = []

    async def stub_live_act(lines: list[str]) -> list[str]:
        for line in lines:
            parsed = parse_line(line, width=640, height=400, elements=s.elements.latest)
            assert isinstance(parsed, Command), f"invalid line {line!r}: {parsed!r}"
        dispatched.extend(lines)
        return [f"{line} (ok)" for line in lines]

    async def spy_reply(call_id: str, name: str, result: dict[str, Any]) -> None:
        replies.append((call_id, name, result))

    s.live_act = stub_live_act  # type: ignore[method-assign]
    agent.backend.send_tool_result = spy_reply  # type: ignore[method-assign]
    return agent, dispatched, replies


# ---------------------------------------------------------------------------
# 1. Consolidated 12-tool schema & compact prompt
# ---------------------------------------------------------------------------


def test_consolidated_tools_exact_twelve_and_compact_prompt():
    expected_names = [
        "act",
        "fill_field",
        "find",
        "open_or_focus_app",
        "arrange_window",
        "clipboard",
        "files_and_docs",
        "web_research",
        "deep_reason",
        "annotate_or_diagram",
        "memory",
        "done",
    ]
    assert len(CONSOLIDATED_TOOLS) == 12
    assert [t.name for t in CONSOLIDATED_TOOLS] == expected_names
    assert CONSOLIDATED_TOOL_NAMES == frozenset(expected_names)
    assert TOOLS is CONSOLIDATED_TOOLS
    assert LIVE_PROMPT is CONSOLIDATED_PROMPT

    # Prompt stays crisp and compact (<= 550 tokens ~ <= 420 words).
    assert len(CONSOLIDATED_PROMPT.split()) <= 420
    for name in expected_names:
        assert f"{name}(" in CONSOLIDATED_PROMPT
    assert "Simmy" in CONSOLIDATED_PROMPT
    assert "NEVER repeat" in CONSOLIDATED_PROMPT
    assert "password" in CONSOLIDATED_PROMPT.lower()
    assert "negation" in CONSOLIDATED_PROMPT.lower()


# ---------------------------------------------------------------------------
# 2. Batched act(steps=[...]), validation, & NegationLock
# ---------------------------------------------------------------------------


def test_batched_act_steps_validation_and_execution():
    ax = [
        {"role": "AXButton", "title": "Next", "x": 100, "y": 100, "w": 80, "h": 30},
        {"role": "AXTextField", "label": "Title", "x": 100, "y": 160, "w": 200, "h": 28},
        {"role": "AXButton", "title": "Submit", "x": 100, "y": 220, "w": 90, "h": 30},
    ]

    async def run():
        s, _ = _make_session()
        agent, dispatched, replies = await _start_agent_no_loops(s, ax_elements=ax)
        try:
            # Empty steps rejected
            empty_res = await agent.tool_act(steps=[])
            assert empty_res["ok"] is False

            # > 6 steps rejected
            too_many = [{"op": "press", "keys": "tab"}] * 7
            over_res = await agent.tool_act(steps=too_many)
            assert over_res["ok"] is False
            assert "at most 6" in over_res["error"]

            # Valid 4-step batch runs in order
            batch = [
                {"op": "click", "target": "Next"},
                {"op": "type", "target": "Title", "text": "Quarterly Plan"},
                {"op": "scroll", "direction": "down", "amount": 200},
                {"op": "wait", "ms": 50},
            ]
            ok_res = await agent.tool_act(steps=batch)
            assert ok_res["ok"] is True
            assert ok_res["steps_done"] == 4
            assert any(line.startswith("click ") for line in dispatched)
            assert any('type "Quarterly Plan"' in line for line in dispatched)
            assert any(line.startswith("scroll ") for line in dispatched)

            # NegationLock blocks clicking Submit inside batched act(steps=[...])
            await agent.send_user_text("fill the form but don't submit")
            dispatched.clear()
            blocked_res = await agent.tool_act(
                steps=[
                    {"op": "click", "target": "Next"},
                    {"op": "click", "target": "Submit"},
                ]
            )
            assert blocked_res["ok"] is False
            assert blocked_res["blocked"] is True
            assert "NegationLock" in blocked_res["reason"]
            assert dispatched == []  # Pre-flight blocked before running any step!
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Atomic fill_field + NegationLock + password refusal
# ---------------------------------------------------------------------------


def test_fill_field_atomic_negation_lock_and_password_refusal():
    ax = [
        {"role": "AXTextField", "label": "Full Name", "x": 80, "y": 80, "w": 220, "h": 28},
        {"role": "AXTextField", "label": "Password", "x": 80, "y": 140, "w": 220, "h": 28},
    ]

    async def run():
        s, _ = _make_session()
        agent, dispatched, replies = await _start_agent_no_loops(s, ax_elements=ax)
        try:
            # User forbids submitting
            await agent.send_user_text("fill the form but don't submit")
            assert "submit" in agent.negation_lock.locked

            # fill_field(..., submit=True) MUST be blocked cleanly
            await agent._on_event(
                LiveEvent(
                    "tool_call",
                    call_id="ff_blocked",
                    name="fill_field",
                    args={"target": "Full Name", "text": "Ada Lovelace", "clear": True, "submit": True},
                )
            )
            await asyncio.gather(*list(agent.tasks))
            assert replies[-1][0] == "ff_blocked"
            assert replies[-1][2]["ok"] is False
            assert replies[-1][2]["blocked"] is True
            assert "NegationLock" in replies[-1][2]["reason"]
            assert dispatched == []

            # fill_field(..., submit=False) succeeds atomically (click + ctrl+a + backspace + type)
            await agent._on_event(
                LiveEvent(
                    "tool_call",
                    call_id="ff_ok",
                    name="fill_field",
                    args={"target": "Full Name", "text": "Ada Lovelace", "clear": True, "submit": False},
                )
            )
            await asyncio.gather(*list(agent.tasks))
            assert replies[-1][2]["ok"] is True
            assert replies[-1][2]["cleared"] is True
            assert replies[-1][2]["submitted"] is False
            assert dispatched[0].startswith("click ")
            assert dispatched[1] == "press ctrl+a"
            assert dispatched[2] == "press backspace"
            assert dispatched[3] == 'type "Ada Lovelace"'
            assert "press return" not in dispatched

            # Password field strictly refused
            pw_res = await agent.tool_fill_field(target="Account Password", text="hunter2")
            assert pw_res["ok"] is False
            assert pw_res["blocked"] is True
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 4. find tool -> win_uia.find_elements + done contradiction check + watchdog
# ---------------------------------------------------------------------------


def test_find_uses_win_uia_and_done_checks_contradictions_and_watchdog(monkeypatch):
    uia_calls: list[tuple[int, str, bool, int, int, int, Any]] = []

    def fake_find_elements(
        hwnd: int,
        text: str,
        *,
        scroll_into_view: bool = True,
        limit: int = 12,
        frame_w: int = 1280,
        frame_h: int = 720,
        display_rect: tuple[int, int, int, int] | None = None,
    ):
        uia_calls.append((hwnd, text, scroll_into_view, limit, frame_w, frame_h, display_rect))
        return {
            "query": text,
            "hwnd": hwnd,
            "matches": [
                {
                    "role": "button",
                    "title": "Export Report",
                    "x": 200,
                    "y": 150,
                    "w": 120,
                    "h": 32,
                    "is_offscreen": True,
                }
            ],
            "scrolled": True,
            "collapsed_sections": [{"role": "treeitem", "title": "Advanced"}],
            "expand_hints": [],
        }

    monkeypatch.setattr(win_uia, "find_elements", fake_find_elements)
    monkeypatch.setattr(win_uia, "resolve_foreground_hwnd", lambda *_a, **_k: 0)

    async def run():
        s, _ = _make_session()
        agent, _, replies = await _start_agent_no_loops(s, tool_timeout_s=0.05)
        try:
            # 1) find calls win_uia.find_elements with frame geometry
            res = await agent.tool_find(text="Export Report", scroll_into_view=True)
            assert res["ok"] is True
            assert res["found"] is True
            assert res["via"] == "uia"
            assert res["scrolled"] is True
            assert res["ref"] == "t1"
            assert uia_calls == [(0, "Export Report", True, 12, 640, 400, None)]

            # 2) done runs check_answer_contradiction
            bad_done = await agent.tool_done(
                summary="Compared two stores.",
                answer="Store A is $120 and Store B is $90. Therefore Store A is cheaper.",
            )
            assert bad_done["ok"] is False
            assert bad_done["contradiction"] is True
            assert "cheaper" in bad_done["reason"].lower()

            good_done = await agent.tool_done(
                summary="Compared two stores.",
                answer="Store A is $120 and Store B is $90. Therefore Store B is cheaper by $30.",
            )
            assert good_done["ok"] is True
            assert good_done["done"] is True
            assert agent._active_turn is False

            # 3) Per-tool watchdog bounds hanging tools cleanly
            async def slow_tool(**_kw):
                await asyncio.sleep(5.0)
                return {"ok": True}

            agent.tool_system_info = slow_tool  # type: ignore[method-assign]
            await agent._on_event(LiveEvent("tool_call", call_id="wd1", name="system_info", args={}))
            await asyncio.gather(*list(agent.tasks))
            assert replies[-1][0] == "wd1"
            assert replies[-1][2]["ok"] is False
            assert replies[-1][2]["status"] == "timeout"
            assert "timed out" in replies[-1][2]["error"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 5. Legacy aliases + consolidated polymorphic tools + zero idle streaming + rollover
# ---------------------------------------------------------------------------


def test_consolidated_tools_legacy_aliases_zero_idle_and_rollover(monkeypatch, tmp_path: Path):
    from simmy.live import tools_win

    monkeypatch.setenv("SIMMY_MEMORY_PATH", str(tmp_path / "mem.json"))
    monkeypatch.setattr(
        tools_win,
        "list_open_windows",
        lambda limit=25: [{"app": "notepad", "title": "notes.txt", "state": "normal", "rect": [0, 0, 500, 400]}],
    )
    monkeypatch.setattr(
        tools_win,
        "clipboard_read",
        lambda max_chars=4000: {"ok": True, "text": "hello world", "empty": False, "length": 11, "truncated": False},
    )

    async def run():
        s, _ = _make_session()
        agent, dispatched, replies = await _start_agent_no_loops(s)
        try:
            # Consolidated tools
            win_list = await agent.tool_open_or_focus_app(action="list")
            assert win_list["ok"] is True and win_list["count"] == 1

            clip = await agent.tool_clipboard(op="read")
            assert clip["ok"] is True and clip["text"] == "hello world"

            saved = await agent.tool_memory(op="remember", key="editor", value="VS Code")
            assert saved["ok"] is True
            listed = await agent.tool_memory(op="list")
            assert listed["facts"]["editor"] == "VS Code"
            forgot = await agent.tool_memory(op="forget", key="editor")
            assert forgot["ok"] is True

            # Legacy aliases still dispatch cleanly through _tool
            await agent._on_event(
                LiveEvent("tool_call", call_id="leg1", name="arrange_window", args={"layout": "left"})
            )
            await agent._on_event(
                LiveEvent("tool_call", call_id="leg2", name="remember_fact", args={"key": "theme", "value": "dark"})
            )
            await asyncio.gather(*list(agent.tasks))
            assert any(cid == "leg1" and r["ok"] for cid, _, r in replies)
            assert any(cid == "leg2" and r["ok"] for cid, _, r in replies)

            # Zero idle streaming: idle agent skips incoming frames
            agent._active_turn = False
            agent._tool_in_flight = 0
            agent.last_voice_t = -1e9
            assert agent._is_actively_engaged() is False

            frames_task = asyncio.create_task(agent._frames())
            try:
                before_sent = agent.metrics.frames_sent
                s.ring.push(Frame(_jpeg(640, 400, "blue"), 640, 400, s.clock.now() + 0.1), seq=2)
                await asyncio.sleep(0.08)
                assert agent.metrics.frames_sent == before_sent
                assert agent.metrics.frames_skipped >= 1

                # Once actively engaged, changed frames stream
                agent._active_turn = True
                s.ring.push(Frame(_jpeg(640, 400, "green"), 640, 400, s.clock.now() + 0.2), seq=3)
                await asyncio.sleep(0.08)
                assert agent.metrics.frames_sent == before_sent + 1
            finally:
                frames_task.cancel()
                await asyncio.gather(frames_task, return_exceptions=True)

            # Proactive ~45k Live rollover at quiescence
            rollover_summaries: list[str] = []

            async def fake_rollover(*, handover_summary: str = "") -> None:
                rollover_summaries.append(handover_summary)

            agent.backend.rollover = fake_rollover  # type: ignore[attr-defined]
            agent._current_goal = "Compare monitor prices"
            await agent._on_event(LiveEvent("usage", usage=Usage(in_text=20_000, in_image=26_000)))
            assert agent.rollover.rollover_armed is True
            await agent._on_event(LiveEvent("turn_complete"))
            assert len(rollover_summaries) == 1
            assert "Compare monitor prices" in rollover_summaries[0]
            assert agent.rollover.rollover_armed is False
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 6. GeminiLiveBackend compression defaults, multimodal turn, and rollover
# ---------------------------------------------------------------------------


def test_gemini_live_backend_v03_compression_multimodal_and_rollover():
    async def run():
        backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
        assert backend.config.compression_trigger_tokens == 36_000
        assert backend.config.compression_target_tokens == 18_000
        assert backend.needs_rollover is False

        stub = AsyncMock()
        stub.should_rollover = lambda: True
        backend.session = stub

        assert backend.needs_rollover is True
        jpg = _jpeg(160, 100, "red")
        await backend.send_multimodal_turn(jpg, "What is on screen?", turn_complete=True)
        stub.send_multimodal_turn.assert_awaited_once_with(jpg, "What is on screen?", turn_complete=True)
        assert backend.frames_sent == 1

        await backend.rollover(handover_summary="Goal: check chart")
        stub.rollover.assert_awaited_once_with(handover_summary="Goal: check chart")

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 7. SimmyHost: InProcessTransport (zero TCP sockets!)
# ---------------------------------------------------------------------------


def test_simmy_host_uses_in_process_transport_with_zero_tcp_sockets(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    def forbid_tcp(*_args, **_kwargs):
        raise AssertionError("Self-loopback TCP socket must NEVER be opened by _brain_client_loop!")

    monkeypatch.setattr(socket, "create_connection", forbid_tcp)

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        assert host._brain_transport_mode == "in_process"
        loop_task = asyncio.create_task(host._brain_client_loop())
        try:
            ready = await host._wait_for_brain(timeout_s=3.0)
            assert ready is True
            assert host.brain_ready is True
            assert host.brain_ws is not None
            assert len(host.hub.sessions) == 1
        finally:
            host.stop_event.set()
            if host.brain_ws is not None:
                await host.brain_ws.close()
            await asyncio.wait_for(loop_task, timeout=3.0)
        assert len(host.hub.sessions) == 0

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 8. SimmyHost: Dual-Track routing (silent Track A vs voice Track B)
# ---------------------------------------------------------------------------


def test_simmy_host_dual_track_typed_stays_silent_and_mic_starts_track_b(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setattr("simmy.win_host.has_gemini_api_key", lambda: True)

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        sent_to_brain: list[tuple[str, dict[str, Any]]] = []
        start_live_calls: list[bool] = []
        speaker_chunks: list[bytes] = []

        class StubSpeaker:
            def play(self, data: bytes) -> None:
                speaker_chunks.append(data)

            def flush(self) -> None:
                pass

        host.speaker = StubSpeaker()
        host.brain_ws = object()
        host.brain_ready = True

        async def fake_send_brain(ev_type: str, /, **data: Any) -> None:
            sent_to_brain.append((ev_type, data))

        async def spy_start_live(*, with_mic: bool) -> None:
            start_live_calls.append(with_mic)
            host.live_on = True
            host.mic_on = with_mic

        host._send_brain = fake_send_brain  # type: ignore[method-assign]
        host._start_live = spy_start_live  # type: ignore[method-assign]

        # 1) Typed prompt with mic_on=False -> Track A (silent, NEVER starts Live!)
        await host._handle_submit_text("fill the invoice but don't submit")
        assert start_live_calls == []
        assert host._last_route is not None
        assert host._last_route.track == "track_a"
        assert host._last_route.speak_reply is False
        assert "submit" in host.negation_lock.locked
        assert any(
            ev == "input.text.append" and "fill the invoice but don't submit" in str(data.get("text", ""))
            for ev, data in sent_to_brain
        )

        # Audio frames are dropped when live_on=False (silent Track A guarantee)
        host._handle_brain_binary(HEADER.pack(3, 0.1, 1) + b"\x01\x02" * 16)
        assert speaker_chunks == []

        # 2) _run_track_a_turn binds frame + UIA + text silently
        seen_exec: dict[str, Any] = {}

        class FakeTrackAExecutor:
            async def run(self, prompt: str, **kwargs: Any) -> TrackAResult:
                seen_exec["prompt"] = prompt
                seen_exec["kwargs"] = kwargs
                return TrackAResult(ok=True, text="Silent reply", tool_calls=[], model="gemini-3.8-flash", speak=False)

        host._last_frame_jpeg = _jpeg(320, 200, "gray")
        res_a = await host._run_track_a_turn("check total", executor=FakeTrackAExecutor())
        assert res_a.ok is True and res_a.speak is False
        assert seen_exec["prompt"] == "check total"
        assert seen_exec["kwargs"]["jpeg_bytes"] == host._last_frame_jpeg
        assert seen_exec["kwargs"]["negation_lock"] is host.negation_lock

        # 3) Toggling mic ON routes to Track B and starts Live with mic=True!
        await host._handle_toggle_mic()
        assert start_live_calls == [True]
        assert host._last_route.track == "track_b"
        assert host._last_route.speak_reply is True

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 9. SimmyHost: Pre/Post-Approval Stability Recheck + UIPI Pre-Check
# ---------------------------------------------------------------------------


def test_simmy_host_approval_stability_drift_cancels_and_uipi_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        sent_to_brain: list[tuple[str, dict[str, Any]]] = []
        ui_logs: list[str] = []

        host.brain_ws = object()
        host.brain_ready = True

        async def fake_send_brain(ev_type: str, /, **data: Any) -> None:
            sent_to_brain.append((ev_type, data))

        async def spy_log(line: str) -> None:
            ui_logs.append(line)

        host._send_brain = fake_send_brain  # type: ignore[method-assign]
        host.emit_log = spy_log  # type: ignore[method-assign]

        # 1) Stability drift between before & after -> approval cancelled!
        fp_before = ApprovalStabilityGuard.capture(
            hwnd=1001,
            pid=55,
            title="Bank Transfer",
            rect=(10, 10, 400, 300),
            jpeg_bytes=_jpeg(160, 100, "white"),
        )
        fp_after_drifted = ApprovalStabilityGuard.capture(
            hwnd=2002,
            pid=88,
            title="Different Window",
            rect=(10, 10, 400, 300),
            jpeg_bytes=_jpeg(160, 100, "black"),
        )
        fps = [fp_before, fp_after_drifted]

        async def _next_fp():
            return fps.pop(0)

        host._capture_approval_fingerprint = _next_fp  # type: ignore[method-assign]

        req_task = asyncio.create_task(
            host._handle_confirm_request({"confirm_id": "c_drift", "summary": "Confirm transfer", "countdown_s": 5})
        )
        await asyncio.sleep(0.02)
        assert "c_drift" in host.pending_confirms
        host.pending_confirms["c_drift"].set_result(True)
        await req_task

        assert ("confirm.reply", {"confirm_id": "c_drift", "approved": False}) in sent_to_brain
        assert "Cancelled: target window or screen changed while waiting for approval." in ui_logs

        # 2) Stable target -> approval succeeds!
        sent_to_brain.clear()

        async def _same_fp():
            return fp_before

        host._capture_approval_fingerprint = _same_fp  # type: ignore[method-assign]
        req_ok = asyncio.create_task(
            host._handle_confirm_request({"confirm_id": "c_ok", "summary": "Confirm save", "countdown_s": 5})
        )
        await asyncio.sleep(0.02)
        host.pending_confirms["c_ok"].set_result(True)
        await req_ok
        assert ("confirm.reply", {"confirm_id": "c_ok", "approved": True}) in sent_to_brain

        # 3) UIPI pre-check blocks mutating input to elevated window without invoking driver!
        driver_called = False

        class FakeDriver:
            def execute_line(self, *_args, **_kwargs):
                nonlocal driver_called
                driver_called = True
                return True, "", ""

        class FakeNative:
            def foreground_hwnd(self) -> int:
                return 0xCAFE

        host.native = FakeNative()
        host.input_driver = FakeDriver()
        monkeypatch.setattr(
            "simmy.win_host.check_uipi_access",
            lambda hwnd: UIPIStatus(
                blocked=True,
                target_elevated=True,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_HIGH_RID,
                target_ui_access=False,
                reason=UIPI_BLOCKED_MESSAGE,
            ),
        )
        ok, err, mut, win_chg, ov = await host._execute_single_command("click 100 100", "drive")
        assert (ok, mut, win_chg, ov) == (False, False, False, False)
        assert err == UIPI_BLOCKED_MESSAGE
        assert driver_called is False
        assert any("UIPI" in line for line in ui_logs)

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 10. Wave 1 Fix Regressions (P0/P1/P2)
# ---------------------------------------------------------------------------


def test_negation_lock_blocks_resolved_ref_click_and_act_lines():
    """P0-1 regression: clicking #7 or @"primary-btn" whose resolved UIA title is 'Submit' is blocked."""
    ax = [
        {"role": "AXButton", "title": "Submit", "id": "primary-btn", "x": 120, "y": 200, "w": 90, "h": 30},
        {"role": "AXButton", "title": "Next", "id": "next-btn", "x": 120, "y": 140, "w": 80, "h": 30},
    ]

    async def run():
        s, _ = _make_session()
        agent, dispatched, _ = await _start_agent_no_loops(s, ax_elements=ax)
        try:
            s.target_app = "CheckoutApp"
            s.elements.receive(
                {
                    "table": "tbl1",
                    "frame_seq": 1,
                    "frame": [640, 400],
                    "elements": [
                        {"n": 7, "role": "button", "title": "Submit", "x": 120, "y": 200, "w": 90, "h": 30},
                        {"n": 8, "role": "button", "title": "Next", "x": 120, "y": 140, "w": 80, "h": 30},
                    ],
                }
            )
            await agent.send_user_text("fill the form but don't submit")

            # 1) Direct click on #7 (opaque numeric ref resolving to "Submit") MUST be blocked!
            r1 = await agent.tool_click_element(target="#7")
            assert r1["ok"] is False
            assert r1["blocked"] is True
            assert "NegationLock" in r1["reason"]
            assert dispatched == []

            # 2) Batched act(steps=[...]) clicking #7 MUST be blocked before step 1!
            r2 = await agent.tool_act(
                steps=[
                    {"op": "click", "target": "#8"},
                    {"op": "click", "target": "#7"},
                ]
            )
            assert r2["ok"] is False
            assert r2["blocked"] is True
            assert dispatched == []

            # 3) act(lines=['click @"primary-btn"']) resolves to AXButton 'Submit' -> blocked!
            r3 = await agent.tool_act(lines=['click @"primary-btn"'])
            assert r3["ok"] is False
            assert r3["blocked"] is True
            assert "NegationLock" in r3["reason"]
            assert dispatched == []

            # 4) act(lines=['press #7']) resolves #7 to button "Submit" -> blocked!
            r4 = await agent.tool_act(lines=["press #7"])
            assert r4["ok"] is False
            assert r4["blocked"] is True
            assert dispatched == []

            # 5) Safe ref #8 ("Next") is NOT blocked.
            r5 = await agent.tool_click_element(target="#8")
            assert r5["ok"] is True
            assert dispatched == ["press #8"]
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_expanded_password_regex_and_annotate_or_diagram_mode_notice():
    """P1-7 & P2-2 regressions: full sensitive target regex (incl. camelCase) and annotate_or_diagram notice."""
    from simmy.live.agent import _looks_like_password_target, mode_notice

    for sensitive in (
        "password",
        "userPassword",
        "account_passwd",
        "loginPwd",
        "passcodeInput",
        "walletPassphrase",
        "enterPin",
        "PIN_CODE",
        "otpCode",
        "2faCode",
        "totpSecret",
        "cardCvv",
        "cvc2",
        "clientSecret",
        "authToken",
        "apiKey",
        "api_key",
        "api-key",
        "API Key",
        "privateKey",
        "private_key",
        "private-key",
        "seedPhrase",
        "walletSeed",
    ):
        assert _looks_like_password_target(sensitive) is True, f"missed sensitive target: {sensitive}"

    for benign in ("Full Name", "Email Address", "Shopping Cart", "Spinner", "Opinion", "Topic", "Search"):
        assert _looks_like_password_target(benign) is False, f"false positive on benign target: {benign}"

    for m in ("dry-run", "guide"):
        notice = mode_notice(m)
        assert "annotate_or_diagram" in notice
        assert "annotate_screen" not in notice


def test_simmy_host_execute_single_command_enforces_negation_lock(tmp_path: Path):
    """P0-2 regression: SessionBrain lines dispatched to _execute_single_command obey NegationLock."""

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        executed: list[str] = []

        class FakeDriver:
            def execute_line(self, line: str, *_args, **_kwargs):
                executed.append(line)
                return True, "", ""

        host.input_driver = FakeDriver()
        host.negation_lock.update_from_turn("fill the form but don't submit", from_user=True)

        ok1, err1, mut1, _, _ = await host._execute_single_command('click @"Submit"', "drive")
        assert (ok1, mut1) == (False, False)
        assert "NegationLock" in err1

        ok2, err2, mut2, _, _ = await host._execute_single_command("press enter", "drive")
        assert (ok2, mut2) == (False, False)
        assert "NegationLock" in err2

        ok3, err3, mut3, _, _ = await host._execute_single_command('type "hello\\n"', "drive")
        assert (ok3, mut3) == (False, False)
        assert "NegationLock" in err3

        assert executed == []

        # Safe non-submitting typing is allowed cleanly.
        ok4, err4, mut4, _, _ = await host._execute_single_command('type "Draft invoice"', "drive")
        assert (ok4, err4, mut4) == (True, "", True)
        assert executed == ['type "Draft invoice"']

    asyncio.run(run())


def test_track_a_splits_app_label_extracts_url_and_executes_tool_calls_silently(tmp_path: Path):
    """P0-2 regression: 'chrome — GitHub' splits cleanly for URL extraction and Track A runs silently."""

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        speaker_chunks: list[bytes] = []
        ui_messages: list[dict[str, Any]] = []
        executed_lines: list[str] = []

        class StubSpeaker:
            def play(self, data: bytes) -> None:
                speaker_chunks.append(data)

            def flush(self) -> None:
                pass

        class StubNative:
            def foreground_hwnd(self) -> int:
                return 0x1234

            def query_foreground_ax(self, _fw, _fh, _rect, _pids):
                return (
                    "chrome — GitHub",
                    [
                        {
                            "role": "edit",
                            "title": "Address and search bar",
                            "value": "https://github.com/simmy/simmy",
                            "x": 100,
                            "y": 40,
                            "w": 600,
                            "h": 28,
                        },
                        {
                            "role": "button",
                            "title": "Issues",
                            "x": 140,
                            "y": 110,
                            "w": 80,
                            "h": 28,
                        },
                    ],
                )

        class StubDriver:
            def execute_line(self, line: str, *_args, **_kwargs):
                executed_lines.append(line)
                return True, "", ""

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            ui_messages.append(payload)

        host.speaker = StubSpeaker()
        host.native = StubNative()
        host.input_driver = StubDriver()
        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        host._last_frame_jpeg = _jpeg(320, 200, "white")

        seen: dict[str, Any] = {}

        class FakeTrackA:
            async def run(self, prompt: str, **kwargs: Any) -> TrackAResult:
                seen["prompt"] = prompt
                seen["uia_summary"] = kwargs.get("uia_summary", "")
                return TrackAResult(
                    ok=True,
                    text="Opened Issues silently.",
                    tool_calls=[{"name": "act", "args": {"steps": [{"op": "click", "target": "Issues"}]}}],
                    model="gemini-3.8-flash",
                    speak=False,
                )

        res = await host._run_track_a_turn("click issues", executor=FakeTrackA())
        assert res.ok is True
        summary = seen["uia_summary"]
        assert "Window: chrome — GitHub" in summary
        assert "chrome — GitHub — chrome — GitHub" not in summary
        assert "URL: https://github.com/simmy/simmy" in summary
        assert executed_lines == ["click 180 124"]
        assert speaker_chunks == []
        assert any(m.get("type") == "transcript" and m.get("text") == "Opened Issues silently." for m in ui_messages)

        # Silent Track A `say` contradiction detection logs a warning without playing audio.
        ui_logs: list[str] = []

        async def spy_log(line: str) -> None:
            ui_logs.append(line)

        host.emit_log = spy_log  # type: ignore[method-assign]
        host.live_on = False
        await host._handle_brain_event(
            {
                "type": "say",
                "data": {"text": "Store A is $120 and Store B is $90. Therefore Store A is cheaper."},
            }
        )
        assert any("Consistency warning" in ln for ln in ui_logs)
        assert speaker_chunks == []

    asyncio.run(run())


def test_brain_client_loop_closes_client_end_when_hub_websocket_raises(tmp_path: Path):
    """P0-8 regression: unhandled Hub.websocket exception closes server_end cleanly (no deadlock!)."""

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        observed_server_ends: list[Any] = []
        calls = 0

        async def crashing_websocket(ws: Any) -> None:
            nonlocal calls
            calls += 1
            observed_server_ends.append(ws)
            host.stop_event.set()
            raise RuntimeError("simulated hub crash")

        host.hub.websocket = crashing_websocket  # type: ignore[method-assign]

        loop_task = asyncio.create_task(host._brain_client_loop())
        await asyncio.wait_for(loop_task, timeout=2.0)
        assert calls == 1
        assert len(observed_server_ends) == 1
        assert observed_server_ends[0].closed is True
        assert host.brain_ws is None
        assert host.brain_ready is False

    asyncio.run(run())


def test_live_to_track_a_transition_does_not_clobber_task_active(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P1-3 regression: live.state(on=False) after live.stop during Track A preserves task_active/thinking."""
    monkeypatch.setattr("simmy.win_host.has_gemini_api_key", lambda: True)

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        sent_to_brain: list[tuple[str, dict[str, Any]]] = []

        async def fake_send_brain(ev_type: str, /, **data: Any) -> None:
            sent_to_brain.append((ev_type, data))

        host.brain_ws = object()
        host.brain_ready = True
        host.live_on = True
        host.mic_on = False
        host._send_brain = fake_send_brain  # type: ignore[method-assign]

        await host._handle_submit_text("summarize the open window")
        assert ("live.stop", {}) in sent_to_brain
        assert host.task_active is True
        assert host.state == "thinking"
        assert host._suppress_live_stop_idle is True

        # Async brain ack `live.state(on=False)` arrives right after live.stop.
        await host._handle_brain_event({"type": "live.state", "data": {"on": False}})
        assert host._suppress_live_stop_idle is False
        assert host.task_active is True
        assert host.state == "thinking"

        # Subsequent genuine live.state(on=False) returns to idle normally.
        await host._handle_brain_event({"type": "live.state", "data": {"on": False}})
        assert host.task_active is False
        assert host.state == "idle"

    asyncio.run(run())


def test_live_agent_rollover_respects_user_speaking_even_when_backend_needs_rollover():
    """P0-6 regression: _maybe_rollover MUST NOT bypass user_speaking=True when backend.needs_rollover=True."""

    async def run():
        s, _ = _make_session()
        agent, _, _ = await _start_agent_no_loops(s)
        try:
            rollovers: list[str] = []

            async def fake_rollover(*, handover_summary: str = "") -> None:
                rollovers.append(handover_summary)

            agent.backend.rollover = fake_rollover  # type: ignore[attr-defined]
            agent.backend.needs_rollover = True  # type: ignore[attr-defined]

            # User is speaking -> rollover MUST arm but NOT fire!
            agent.rollover.set_user_speaking(True)
            did_roll = await agent._maybe_rollover()
            assert did_roll is False
            assert agent.rollover.rollover_armed is True
            assert rollovers == []

            # Once user finishes speaking -> rollover fires cleanly at quiescence!
            agent.rollover.set_user_speaking(False)
            did_roll2 = await agent._maybe_rollover()
            assert did_roll2 is True
            assert len(rollovers) == 1
            assert agent.rollover.rollover_armed is False
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_live_agent_audio_pump_survives_provider_error_during_rollover():
    """P0-6 regression: transient ProviderError during send_audio never kills LiveAgent._audio()."""
    from simmy.providers.base import ProviderError

    async def run():
        s, _ = _make_session()
        agent, _, _ = await _start_agent_no_loops(s)
        delivered: list[bytes] = []
        attempts = 0
        done_second = asyncio.Event()

        async def flaky_send_audio(pcm: bytes, rate: int) -> None:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise ProviderError("reconnecting during rollover")
            delivered.append(pcm)
            done_second.set()

        agent.backend.send_audio = flaky_send_audio  # type: ignore[method-assign]
        audio_task = asyncio.create_task(agent._audio())
        try:
            agent.feed_audio(b"\x00\x00" * 160)
            agent.feed_audio(b"\x01\x02" * 160)
            await asyncio.wait_for(done_second.wait(), timeout=2.0)
            assert attempts == 2
            assert len(delivered) == 1
            assert not audio_task.done()
            assert any("reconnecting during rollover" in err for err in agent.metrics.errors)
        finally:
            agent.closed = True
            agent.audio_q.put_nowait(None)
            await asyncio.wait_for(audio_task, timeout=2.0)
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_live_agent_active_turn_expires_and_clears_and_wires_nudger_and_end_check():
    """P0-7 & P1-6 regressions: _active_turn clears/expires, IdleNudger nudges & aborts, tool_done runs end_check."""

    async def run():
        s, _ = _make_session()
        agent, _, _ = await _start_agent_no_loops(s)
        try:
            # 1) activity(active=False) and interrupted clear _active_turn when no tool is running.
            await agent._on_event(LiveEvent("activity", active=True))
            assert agent._active_turn is True
            if agent._bg_tasks:
                await asyncio.gather(*list(agent._bg_tasks))
            await agent._on_event(LiveEvent("activity", active=False))
            assert agent._active_turn is False

            agent._active_turn = True
            await agent._on_event(LiveEvent("interrupted"))
            assert agent._active_turn is False

            # 2) Stale _active_turn expires automatically after 12.0 s in _frames() instead of infinite streaming.
            agent._active_turn = True
            agent._active_turn_at = s.clock.now() - 15.0
            agent.last_voice_t = -1e9
            agent.last_tool_t = -1e9
            frames_task = asyncio.create_task(agent._frames())
            try:
                before_sent = agent.metrics.frames_sent
                s.ring.push(Frame(_jpeg(640, 400, "purple"), 640, 400, s.clock.now() + 0.1), seq=2)
                await asyncio.sleep(0.08)
                assert agent._active_turn is False
                assert agent.metrics.frames_sent == before_sent
                assert agent.metrics.frames_skipped >= 1
            finally:
                frames_task.cancel()
                await asyncio.gather(frames_task, return_exceptions=True)

            # 3) IdleNudger nudges once on silence, then clears _active_turn on 'abort'.
            nudges_sent: list[str] = []

            async def spy_text(txt: str) -> None:
                nudges_sent.append(txt)

            agent.backend.send_text = spy_text  # type: ignore[method-assign]
            agent._active_turn = True
            agent._vad_only_turn = False
            agent._idle_nudger.reset(now=0.0)
            agent._idle_nudger.last_activity_at = s.clock.now() - 20.0
            await agent._check_active_turn_guards()
            assert len(nudges_sent) == 1
            assert "idle" in nudges_sent[0].lower()
            assert agent._active_turn is True

            # Second expiry triggers abort and clears _active_turn.
            agent._idle_nudger._last_nudge_at = s.clock.now() - 20.0
            await agent._check_active_turn_guards()
            assert agent._active_turn is False

            # 4) tool_done invokes end_check_fn when goal has a verifiable target.
            end_checks: list[str] = []

            async def failing_end_check(prompt: str, jpeg_bytes: bytes | None = None):
                end_checks.append(prompt)
                return {"done": False, "missing": "Score is only 128, not 2048"}

            agent._last_user_goal = "Play 2048 until you reach the 2048 tile"
            agent.end_check_fn = failing_end_check
            fail_done = await agent.tool_done(summary="Finished playing", answer="Done")
            assert fail_done["ok"] is False
            assert fail_done["end_check_failed"] is True
            assert "2048" in fail_done["missing"]
            assert len(end_checks) == 1

            async def passing_end_check(prompt: str, jpeg_bytes: bytes | None = None):
                return {"done": True, "missing": ""}

            agent.end_check_fn = passing_end_check
            pass_done = await agent.tool_done(summary="Reached 2048 tile", answer="Reached 2048")
            assert pass_done["ok"] is True
            assert pass_done["done"] is True
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_live_agent_send_user_text_uses_atomic_send_multimodal_turn():
    """P1-6 regression: send_user_text calls backend.send_multimodal_turn atomically when available."""

    async def run():
        s, _ = _make_session()
        agent, _, _ = await _start_agent_no_loops(s)
        try:
            multimodal_calls: list[tuple[bytes | None, str, bool]] = []
            split_calls: list[str] = []

            async def fake_multimodal(jpeg: bytes | None, text: str, *, turn_complete: bool = True) -> None:
                multimodal_calls.append((jpeg, text, turn_complete))

            async def forbid_send_frame(*_args, **_kwargs) -> bool:
                split_calls.append("frame")
                return True

            async def forbid_send_text(*_args, **_kwargs) -> None:
                split_calls.append("text")

            agent.backend.send_multimodal_turn = fake_multimodal  # type: ignore[attr-defined]
            agent.backend.send_frame = forbid_send_frame  # type: ignore[method-assign]
            agent.backend.send_text = forbid_send_text  # type: ignore[method-assign]

            newest = s.ring.newest()
            assert newest is not None
            await agent.send_user_text("What button is highlighted?")

            assert split_calls == []
            assert len(multimodal_calls) == 1
            sent_jpeg, sent_text, tc = multimodal_calls[0]
            assert sent_jpeg == newest.jpeg
            assert "What button is highlighted?" in sent_text
            assert tc is True
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_smart_uipi_exempts_window_management_and_checks_hwnd_at_point_and_fence(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-4 & P1-6 regressions: smart UIPI exemptions, hwnd_at_point targeting, and DisplayFrameFence refresh."""
    from simmy import win_capture

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        executed: list[str] = []
        uipi_checked: list[int] = []
        grab_calls = 0

        class FakeDriver:
            def execute_line(self, line: str, *_args, **_kwargs):
                executed.append(line)
                return True, "", ""

        class FakeNative:
            def foreground_hwnd(self) -> int:
                return 0xAD11  # elevated admin window in foreground

        class StaleCapture:
            def is_frame_stale(self, *, current_hwnd=None):
                return True, "expired"

            def grab(self):
                nonlocal grab_calls
                grab_calls += 1
                return (_jpeg(640, 400, "silver"), 640, 400, (0, 0, 1920, 1080))

        host.native = FakeNative()
        host.input_driver = FakeDriver()
        host.capture = StaleCapture()
        host._last_frame_size = (640, 400)
        host._last_display_rect = (0, 0, 1920, 1080)

        def fake_check_uipi(hwnd: int) -> UIPIStatus:
            uipi_checked.append(hwnd)
            is_admin = hwnd == 0xAD11
            return UIPIStatus(
                blocked=is_admin,
                target_elevated=is_admin,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_HIGH_RID if is_admin else SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason=UIPI_BLOCKED_MESSAGE if is_admin else "",
            )

        monkeypatch.setattr("simmy.win_host.check_uipi_access", fake_check_uipi)

        # 1) Window-management / switching commands bypass fg_hwnd UIPI even while admin window is foreground!
        for cmd in ('focus_win "Notepad"', 'arrange "Notepad" left', 'close "Notepad"'):
            ok, err, _mut, _win, _ov = await host._execute_single_command(cmd, "drive")
            assert ok is True, f"{cmd} unexpectedly blocked: {err}"
        assert uipi_checked == []

        # 2) Coordinate click uses win_capture.hwnd_at_point(sx, sy) instead of blindly blaming fg_hwnd!
        pt_calls: list[tuple[int, int]] = []

        def fake_hwnd_at_point(sx: int, sy: int) -> int:
            pt_calls.append((sx, sy))
            return 0x2000  # non-elevated window under cursor

        monkeypatch.setattr(win_capture, "hwnd_at_point", fake_hwnd_at_point, raising=False)
        ok_click, err_click, mut_click, _, _ = await host._execute_single_command("click 320 200", "drive")
        assert (ok_click, err_click, mut_click) == (True, "", True)
        assert pt_calls == [(960, 540)]
        assert uipi_checked == [0x2000]
        # DisplayFrameFence staleness triggered a fresh capture!
        assert grab_calls == 1
        assert host._stale_frame_refreshes == 1

    asyncio.run(run())


def test_approval_fingerprint_is_async_nonblocking_and_passes_xywh_and_scale(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P0-9 regression: _capture_approval_fingerprint runs capture.grab in a worker thread with xywh + scale."""
    import threading

    async def run():
        host = SimmyHost(
            port=8765,
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
        )
        main_tid = threading.get_ident()
        grab_tids: list[int] = []
        captured_kwargs: dict[str, Any] = {}

        class ThreadedCapture:
            def grab(self):
                grab_tids.append(threading.get_ident())
                return (_jpeg(960, 540, "white"), 960, 540, (-1920, 0, 1920, 1080))

        class StubNative:
            def foreground_hwnd(self) -> int:
                return 0x5555

            def get_window_rect_phys(self, _hwnd: int) -> tuple[int, int, int, int]:
                return (-1800, 100, 800, 600)

            def get_window_title(self, _hwnd: int) -> str:
                return "Confirm Wire"

            def get_window_pid(self, _hwnd: int) -> int:
                return 4242

        orig_capture = ApprovalStabilityGuard.capture

        def spy_capture(**kwargs: Any):
            captured_kwargs.update(kwargs)
            return orig_capture(
                hwnd=kwargs.get("hwnd", 0),
                pid=kwargs.get("pid", 0),
                title=kwargs.get("title", ""),
                control_type=kwargs.get("control_type", ""),
                automation_id=kwargs.get("automation_id", ""),
                name=kwargs.get("name", ""),
                rect=kwargs.get("rect", (0, 0, 0, 0)),
                jpeg_bytes=kwargs.get("jpeg_bytes"),
            )

        host.capture = ThreadedCapture()
        host.native = StubNative()
        monkeypatch.setattr(ApprovalStabilityGuard, "capture", staticmethod(spy_capture))

        fp = await host._capture_approval_fingerprint()
        assert fp.hwnd == 0x5555
        assert fp.pid == 4242
        assert fp.title == "Confirm Wire"
        assert fp.rect == (-1800, 100, 800, 600)
        assert len(grab_tids) == 1
        assert grab_tids[0] != main_tid
        assert captured_kwargs.get("rect_format") == "xywh"
        assert captured_kwargs.get("display_origin") == (-1920, 0)
        assert captured_kwargs.get("frame_scale") == (0.5, 0.5)

    asyncio.run(run())
