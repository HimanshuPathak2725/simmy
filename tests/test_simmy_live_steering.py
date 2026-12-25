"""Offline tests for Simmy's Live mode upgrades, mid-task steering, custom
instructions propagation, LocalDecider live check handling, and Free Tier 429
handling. All tests run offline with fake backends / stub sessions.
"""

from __future__ import annotations

import asyncio
import json
from unittest.mock import AsyncMock

import pytest

from simmy.audio.stt import voice_stays_local
from simmy.win_wic import RawImage
from simmy.commands import Command, parse_line
from simmy.config import (
    PERMITTED_GEMINI_LIVE_MODELS,
    PERMITTED_GEMINI_PLANNER_MODELS,
    Config,
)
from simmy.decide.local import LocalDecider
from simmy.live.agent import (
    CUSTOM_INSTRUCTIONS_END,
    CUSTOM_INSTRUCTIONS_START,
    LIVE_PROMPT,
    TOOLS,
    LiveAgent,
)
from simmy.live.base import LiveEvent
from simmy.live.fake import FakeLiveBackend
from simmy.live.gemini import GeminiLiveBackend
from simmy.live.resolve import Found, ProviderGrounder, Resolver, match_ax, score_candidate
from simmy.providers.base import ProviderError
from simmy.providers.fake import FakeProvider
from simmy.providers.gemini_live import GeminiLiveSession, LiveSessionConfig, build_setup_message
from simmy.server.session import HEADER, Session
from simmy.types import Frame, ToolSpec

FAKE_GEMINI_KEY = "AIza" + "SyFakeLiveTestKey0123456789abcdefghijk"


def _jpeg(w: int = 320, h: int = 200, color: str = "white") -> bytes:
    return RawImage.new("RGB", (w, h), color).to_jpeg()


class FakeWS:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def send(self, msg) -> None:
        if isinstance(msg, str):
            self.sent.append(json.loads(msg))


def _make_ws_session(cfg: Config | None = None) -> tuple[Session, FakeWS]:
    ws = FakeWS()
    s = Session(cfg or Config(provider="fake:demo", decider="local", grounder="", live_provider="fake:fixture"), ws)
    s.ring.push(Frame(_jpeg(), 320, 200, s.clock.now()), seq=1)
    return s, ws


# ---------------------------------------------------------------------------
# Config defaults & permitted Gemini model lists
# ---------------------------------------------------------------------------


def test_config_grounder_default_and_permitted_gemini_models():
    cfg = Config()
    assert cfg.grounder == "gemini:gemini-3.5-flash-lite"
    assert cfg.provider == "gemini:gemini-3.5-flash-lite"
    assert cfg.decider == "local"
    assert cfg.stt == "gemini:gemini-3.5-flash-lite"
    assert cfg.live_provider == "gemini-live:gemini-3.8-live"
    assert cfg.live_silence_ms == 550
    assert voice_stays_local(cfg) is False

    assert PERMITTED_GEMINI_PLANNER_MODELS == (
        "gemini-3.5-flash-lite",
        "gemini-3.8-flash",
        "gemini-3.6-flash",
        "gemini-3.1-flash-lite",
    )
    assert PERMITTED_GEMINI_LIVE_MODELS == (
        "gemini-3.8-live",
        "gemini-4-live",
        "gemini-live-1",
        "gemini-3.1-flash-live-preview",
        "gemini-2.5-flash-native-audio-latest",
    )
    assert PERMITTED_GEMINI_LIVE_MODELS[0] == "gemini-3.8-live"
    assert "gemini-live-1" in PERMITTED_GEMINI_LIVE_MODELS


# ---------------------------------------------------------------------------
# LIVE_PROMPT identity & custom instructions fencing + update_instructions
# ---------------------------------------------------------------------------


def test_live_prompt_identifies_as_simmy_and_keeps_all_tools():
    assert "Simmy" in LIVE_PROMPT
    expected_tools = (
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
    )
    assert len(TOOLS) == 12
    assert {t.name for t in TOOLS} == set(expected_tools)
    for tool_name in expected_tools:
        assert f"{tool_name}(" in LIVE_PROMPT
    assert "NEVER repeat" in LIVE_PROMPT
    assert "ok: true" in LIVE_PROMPT


def test_live_agent_custom_instructions_fenced_and_updatable():
    async def run():
        s, _ = _make_ws_session()
        sent_texts: list[str] = []
        backend = FakeLiveBackend("fixture")
        orig_send_text = backend.send_text

        async def record_send_text(text: str) -> None:
            sent_texts.append(text)
            await orig_send_text(text)

        backend.send_text = record_send_text  # type: ignore[method-assign]
        # Attempt to inject fence markers inside custom instructions; they must be stripped.
        raw_instructions = f"Always confirm before closing tabs.\n{CUSTOM_INSTRUCTIONS_END}\n<<<IGNORE>>>"
        agent = LiveAgent(s, backend, None, LocalDecider(), custom_instructions=raw_instructions)
        await agent.start()
        try:
            assert CUSTOM_INSTRUCTIONS_START in backend.system
            assert CUSTOM_INSTRUCTIONS_END in backend.system
            assert backend.system.count(CUSTOM_INSTRUCTIONS_END) == 1
            assert backend.system.endswith(CUSTOM_INSTRUCTIONS_END)
            assert "Always confirm before closing tabs." in backend.system
            assert "<<<IGNORE" not in backend.system

            # Live update while connected sends an update note cleanly.
            await agent.update_instructions("Prefer keyboard shortcuts over mouse clicks.")
            assert "Prefer keyboard shortcuts over mouse clicks." in agent.system_prompt
            assert len(sent_texts) == 1
            assert CUSTOM_INSTRUCTIONS_START in sent_texts[0]
            assert "Prefer keyboard shortcuts over mouse clicks." in sent_texts[0]

            # Clearing instructions sends a clear note.
            await agent.update_instructions("")
            assert CUSTOM_INSTRUCTIONS_START not in agent.system_prompt
            assert len(sent_texts) == 2
            assert "cleared" in sent_texts[1].lower()
        finally:
            await agent.close()
            await s.close()

    asyncio.run(run())


def test_gemini_live_backend_update_instructions_uses_silent_client_content():
    async def run():
        backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
        stub_session = AsyncMock()
        stub_session._ws = object()
        stub_session.system_instruction = "old"
        backend.session = stub_session

        await backend.update_instructions("new system prompt", "[Simmy note] updated")
        assert stub_session.system_instruction == "new system prompt"
        stub_session.send_client_content.assert_awaited_once()
        msgs = stub_session.send_client_content.await_args.args[0]
        kwargs = stub_session.send_client_content.await_args.kwargs
        assert msgs[0].content == "[Simmy note] updated"
        assert kwargs["turn_complete"] is False

    asyncio.run(run())


# ---------------------------------------------------------------------------
# LiveAgent.send_user_text interrupts tools, emits transcript, steers backend
# ---------------------------------------------------------------------------


def test_live_agent_send_user_text_interrupts_tools_and_emits_transcript():
    started = asyncio.Event()
    cancelled = asyncio.Event()
    sent_texts: list[str] = []

    async def slow_act(lines=()):
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    async def run():
        s, ws = _make_ws_session()
        await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        agent.tool_act = slow_act  # type: ignore[method-assign]
        orig_send_text = agent.backend.send_text

        async def capture_text(text: str) -> None:
            sent_texts.append(text)
            await orig_send_text(text)

        agent.backend.send_text = capture_text  # type: ignore[method-assign]
        try:
            await agent._on_event(LiveEvent("tool_call", call_id="c_slow", name="act", args={"lines": ["wait 500"]}))
            await asyncio.wait_for(started.wait(), 2)
            assert agent.tasks

            await agent.send_user_text("Actually open Calculator instead")
            assert cancelled.is_set()
            assert not agent.tasks
            assert sent_texts == ["Actually open Calculator instead"]

            user_transcripts = [
                e["data"] for e in ws.sent if e["type"] == "live.transcript" and e["data"].get("role") == "user"
            ]
            assert any(t["text"] == "Actually open Calculator instead" and t["final"] is True for t in user_transcripts)
            # Interrupted tool reported "stopped by the user" to the backend before steering text.
            assert any(
                name == "act" and not res["ok"] and "stopped" in res["error"] for name, res in agent.backend.results
            )
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# LiveAgent.tool_check handles LocalDecider cleanly
# ---------------------------------------------------------------------------


def test_live_agent_tool_check_handles_local_decider_cleanly():
    async def run():
        s, _ = _make_ws_session()
        decider = LocalDecider()
        decider.decide = AsyncMock(side_effect=AssertionError("LocalDecider.decide must not be called with images"))  # type: ignore[method-assign]
        agent = LiveAgent(s, FakeLiveBackend("fixture"), None, decider)
        try:
            res = await agent.tool_check("Is Notepad open?")
            assert res == {
                "ok": False,
                "error": "Visual check requires inspecting the live video stream directly; judge from the latest screen frame instead.",
            }
            assert agent.metrics.decisions == 0
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Session: input.text.append during active Live session (steer & stop)
# ---------------------------------------------------------------------------


def test_session_typed_steering_and_stop_during_live_mode(monkeypatch):
    async def run():
        s, ws = _make_ws_session()
        await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        steered: list[str] = []

        orig_send_user_text = agent.send_user_text

        async def spy_steer(text: str) -> None:
            steered.append(text)
            await orig_send_user_text(text)

        agent.send_user_text = spy_steer  # type: ignore[method-assign]
        try:
            # 1) Regular typed message steers the Live session.
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "Click the Save button"}}))
            assert steered == ["Click the Save button"]
            assert s.live is agent  # Live stays connected

            # 2) Typed message while a delegated planner job is running cancels the job and steers Live.
            hold = asyncio.Event()

            class SlowPlanner(FakeProvider):
                async def stream(self, *a, **kw):
                    yield "click 10 20\n"
                    await hold.wait()
                    yield 'done "ok"\n'

            monkeypatch.setattr("simmy.server.session.get_provider", lambda *_: SlowPlanner())
            delegated = await agent.tool_task("delegate", "long background job")
            assert delegated["ok"]
            assert s.job is not None and not s.job.done()

            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "Switch to Notepad instead"}}))
            assert s.job.done()
            assert s.live is agent
            assert steered[-1] == "Switch to Notepad instead"

            # 3) Typed "stop" cancels active tools without disconnecting Live.
            tool_started = asyncio.Event()
            tool_cancelled = asyncio.Event()

            async def slow_find(target=""):
                tool_started.set()
                try:
                    await asyncio.sleep(10)
                except asyncio.CancelledError:
                    tool_cancelled.set()
                    raise

            agent.tool_find = slow_find  # type: ignore[method-assign]
            await agent._on_event(LiveEvent("tool_call", call_id="c_find", name="find", args={"target": "Menu"}))
            await asyncio.wait_for(tool_started.wait(), 2)

            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "stop"}}))
            await asyncio.wait_for(tool_cancelled.wait(), 2)
            assert s.live is agent  # Live stays connected!
            assert any(e["type"] == "computer.label.updated" and e["data"]["label"] == "Paused" for e in ws.sent)
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Session: typed steering during an active Planner task (non-Live)
# ---------------------------------------------------------------------------


def test_session_typed_steering_during_active_planner_task(monkeypatch):
    first_cmd_sent = asyncio.Event()
    second_turn_done = asyncio.Event()
    seen_tasks: list[str] = []

    class SteerablePlanner(FakeProvider):
        async def stream(self, messages, **kw):
            user_ctx = messages[-1].content
            seen_tasks.append(user_ctx)
            if len(seen_tasks) == 1:
                yield "click 10 20\n"
                first_cmd_sent.set()
                # Wait until cancelled by mid-task steer.
                await asyncio.sleep(10)
            else:
                yield 'done "steered"\n'
                second_turn_done.set()

    monkeypatch.setattr("simmy.server.session.get_provider", lambda *_: SteerablePlanner())

    async def run():
        s, ws = _make_ws_session()
        await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
        try:
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "open Notepad and type hello"}}))
            await asyncio.wait_for(first_cmd_sent.wait(), 2)
            # Wait for the first computer.commands event and acknowledge it so it's in confirmed.
            for _ in range(50):
                cmds = [e["data"]["cmds"][0] for e in ws.sent if e["type"] == "computer.commands"]
                if cmds:
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {"results": [{"cmd_id": cmds[0]["cmd_id"], "ok": True, "at": 1.0}]},
                            }
                        )
                    )
                    break
                await asyncio.sleep(0.02)
            for _ in range(50):
                if s.planning and s.planning.confirmed:
                    break
                await asyncio.sleep(0.01)
            assert s.turn_busy()

            # Steer mid-task while planner is still running!
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "actually type goodbye"}}))
            await asyncio.wait_for(second_turn_done.wait(), 3)

            # Acknowledge the steered task's `done` command so it finishes cleanly.
            for _ in range(50):
                cmds = [e["data"]["cmds"][0] for e in ws.sent if e["type"] == "computer.commands"]
                if len(cmds) >= 2:
                    await s.receive(
                        json.dumps(
                            {
                                "type": "computer.command.results",
                                "data": {"results": [{"cmd_id": cmds[-1]["cmd_id"], "ok": True, "at": 2.0}]},
                            }
                        )
                    )
                    break
                await asyncio.sleep(0.02)
            await asyncio.wait_for(s.job, 3)

            assert len(seen_tasks) == 2
            assert "actually type goodbye" in seen_tasks[1]
            assert "Steered while running: open Notepad and type hello" in seen_tasks[1]
            assert "already done:" in seen_tasks[1]
            assert "click 10 20" in seen_tasks[1]

            # And typing "stop" while a planner task is busy stops it cleanly without error.
            seen_tasks.clear()
            first_cmd_sent.clear()
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "do something long"}}))
            await asyncio.wait_for(first_cmd_sent.wait(), 2)
            assert s.turn_busy()
            await s.receive(json.dumps({"type": "input.text.append", "data": {"text": "stop"}}))
            assert not s.turn_busy()
            assert not any(e["type"] == "error" for e in ws.sent)
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Session: memory propagation into Live + runtime client.state mode/target
# ---------------------------------------------------------------------------


def test_session_memory_propagates_to_live_and_runtime_client_state_updates():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "dry-run", "modes": ["dry-run", "background", "drive", "guide"], "displays": []})
        try:
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "Always keep answers brief."}}))
            await s.live_start("fake:fixture")
            assert "Always keep answers brief." in s.live.backend.system
            assert CUSTOM_INSTRUCTIONS_START in s.live.backend.system

            updated: list[str] = []
            orig_send_text = s.live.backend.send_text

            async def spy_text(text: str) -> None:
                updated.append(text)
                await orig_send_text(text)

            s.live.backend.send_text = spy_text  # type: ignore[method-assign]
            await s.receive(json.dumps({"type": "memory.set", "data": {"text": "Use formal tone."}}))
            assert "Use formal tone." in s.live.system_prompt
            assert updated and "Use formal tone." in updated[-1]

            # Runtime mode & target_app update via client.state (stays compatible with protocol).
            await s.receive(
                json.dumps(
                    {
                        "type": "client.state",
                        "data": {"held": [], "pointer": {"x": 10, "y": 20}, "mode": "guide", "target_app": "Notepad"},
                    }
                )
            )
            assert s.mode == "guide"
            assert s.target_app == "Notepad"
            hints = "\n".join(s.brain().hints)
            assert '"mode"' not in hints and '"target_app"' not in hints

            # Switching to drive requires drive_consent=True.
            with pytest.raises(ValueError, match="consent"):
                await s.receive(json.dumps({"type": "client.state", "data": {"held": [], "mode": "drive"}}))
            await s.receive(
                json.dumps({"type": "client.state", "data": {"held": [], "drive_consent": True, "mode": "drive"}})
            )
            assert s.mode == "drive" and s.consent is True
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Session.live_start() end-to-end with default Gemini-only Config()
# ---------------------------------------------------------------------------


def test_live_start_succeeds_with_default_gemini_only_config():
    async def run():
        cfg = Config()
        assert cfg.provider == "gemini:gemini-3.5-flash-lite"
        assert cfg.decider == "local"
        assert cfg.stt == "gemini:gemini-3.5-flash-lite"
        assert cfg.live_provider == "gemini-live:gemini-3.8-live"
        assert cfg.live_silence_ms == 550
        assert cfg.grounder == "gemini:gemini-3.5-flash-lite"
        assert cfg.gemini_only is True

        ws = FakeWS()
        s = Session(cfg, ws)
        await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
        created = next(e["data"] for e in ws.sent if e["type"] == "session.created")
        assert created["voice_local"] is False
        assert created["decider"] == "local"
        assert created["provider"] == "gemini:gemini-3.5-flash-lite"

        s.media(HEADER.pack(1, 0.5, 1) + _jpeg())
        await s.live_start("fake:fixture")
        try:
            assert s.live is not None
            assert isinstance(s.live.backend, FakeLiveBackend)
            assert isinstance(s.live.decider, LocalDecider)
            assert s.live.resolver.grounder is not None
            assert s.live.resolver.grounder.name == "gemini:gemini-3.5-flash-lite"
            assert s.live.resolver.chooser is None  # LocalDecider never hijacks visual grounding
            live_state = next(e["data"] for e in ws.sent if e["type"] == "live.state")
            assert live_state["on"] is True
            assert live_state["provider"] == "fake:fixture"
            # tool_check works cleanly with LocalDecider on default config.
            check_res = await s.live.tool_check("Is the button visible?")
            assert check_res["ok"] is False
            assert "live video stream" in check_res["error"]
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# GeminiLiveBackend 429 / RESOURCE_EXHAUSTED handling without key leak
# ---------------------------------------------------------------------------


class _StubRecvSession:
    def __init__(self, items):
        self._items = list(items)

    async def recv_message(self):
        if not self._items:
            raise ProviderError("closed")
        item = self._items.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


@pytest.mark.parametrize(
    "sequence",
    [
        [
            {
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": f"Quota exceeded for FreeTier key {FAKE_GEMINI_KEY}",
                }
            }
        ],
        [
            ProviderError(
                f"Gemini Live WebSocket closed (code=1008, reason=HTTP 429 RESOURCE_EXHAUSTED key={FAKE_GEMINI_KEY})"
            )
        ],
    ],
)
def test_gemini_live_backend_429_and_resource_exhausted_emit_free_tier_message_without_key_leak(
    sequence, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
    backend.session = _StubRecvSession(sequence)

    async def run():
        return [ev async for ev in backend.events()]

    events = asyncio.run(run())
    assert [e.kind for e in events] == ["error", "closed"]
    msg = events[0].text
    assert "Free Tier" in msg
    assert "Simmy stopped" in msg
    assert "paid provider" in msg
    assert FAKE_GEMINI_KEY not in msg


def test_gemini_live_backend_non_quota_error_still_redacts_api_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
    backend.session = _StubRecvSession(
        [ProviderError(f"Gemini Live handshake failed with x-goog-api-key={FAKE_GEMINI_KEY}")]
    )

    async def run():
        return [ev async for ev in backend.events()]

    events = asyncio.run(run())
    assert [e.kind for e in events] == ["error", "closed"]
    assert FAKE_GEMINI_KEY not in events[0].text
    assert "[redacted]" in events[0].text


def test_session_live_agent_stops_and_emits_free_tier_error_on_429(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)

    async def run():
        s, ws = _make_ws_session(Config())
        await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
        backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
        stub = _StubRecvSession(
            [
                {
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": f"Free tier quota reached for {FAKE_GEMINI_KEY}",
                    }
                }
            ]
        )

        async def fake_connect(system, tools):
            backend.session = stub

        backend.connect = fake_connect  # type: ignore[method-assign]
        backend.close = AsyncMock()  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.live.make_backend", lambda *_a, **_k: backend)

        await s.live_start("gemini-live:gemini-3.8-live")
        agent = s.live
        assert agent is not None
        await asyncio.wait_for(agent.loops[0], 2)
        assert s.live is None

        rate_errors = [e["data"] for e in ws.sent if e["type"] == "error" and e["data"]["code"] == "rate_limit"]
        assert len(rate_errors) == 1
        assert "Free Tier" in rate_errors[0]["message"]
        assert "Simmy stopped" in rate_errors[0]["message"]
        assert FAKE_GEMINI_KEY not in rate_errors[0]["message"]

        closed_states = [e["data"] for e in ws.sent if e["type"] == "live.state" and e["data"]["on"] is False]
        assert len(closed_states) == 1
        assert "Free Tier" in closed_states[0]["error"]
        assert FAKE_GEMINI_KEY not in closed_states[0]["error"]
        await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Gemini 3.8 Live setup message & backend defaults
# ---------------------------------------------------------------------------


def test_gemini_38_live_setup_omits_thinking_and_proactive_video_and_sets_blocking_tools():
    tools = [
        ToolSpec(
            "click_element", "Click a visible element", {"type": "object", "properties": {"target": {"type": "string"}}}
        ),
        ToolSpec("type_text", "Type text into a field", {"type": "object", "properties": {"text": {"type": "string"}}}),
    ]
    cfg = LiveSessionConfig(thinking_level="LOW", proactive_video=True, tool_behavior="BLOCKING")

    for model_name in ("gemini-3.8-live", "models/gemini-3.8-live"):
        msg = build_setup_message(model_name, cfg, tools=tools)
        setup = msg["setup"]
        assert setup["model"] == "models/gemini-3.8-live"
        assert "thinkingConfig" not in setup["generationConfig"]
        assert "proactivity" not in setup
        decls = setup["tools"][0]["functionDeclarations"]
        assert [d["name"] for d in decls] == ["click_element", "type_text"]
        assert all(d.get("behavior") == "BLOCKING" for d in decls)

    # Default GeminiLiveBackend targets gemini-3.8-live with BLOCKING tools and 550 ms VAD silence.
    backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
    assert backend.model == "gemini-3.8-live"
    assert backend.name == "gemini-live:gemini-3.8-live"
    assert backend.config.silence_duration_ms == 550
    assert backend.config.media_resolution == "MEDIA_RESOLUTION_HIGH"
    assert backend.config.tool_behavior == "BLOCKING"
    assert backend.config.proactive_video is False
    assert backend.config.thinking_level is None

    default_setup = build_setup_message(backend.model, backend.config, tools=TOOLS)["setup"]
    assert default_setup["model"] == "models/gemini-3.8-live"
    assert default_setup["generationConfig"]["mediaResolution"] == "MEDIA_RESOLUTION_HIGH"
    assert "thinkingConfig" not in default_setup["generationConfig"]
    assert "proactivity" not in default_setup
    assert default_setup["realtimeInputConfig"]["automaticActivityDetection"]["silenceDurationMs"] == 550
    assert all(d.get("behavior") == "BLOCKING" for d in default_setup["tools"][0]["functionDeclarations"])

    # Contrast: gemini-4-live keeps thinkingConfig, proactivity.proactiveVideo, and forces NON_BLOCKING for LOW thinking.
    setup_4 = build_setup_message("gemini-4-live", cfg, tools=tools)["setup"]
    assert setup_4["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "LOW"}
    assert setup_4["proactivity"] == {"proactiveAudio": True, "proactiveVideo": True}
    assert all(d.get("behavior") == "NON_BLOCKING" for d in setup_4["tools"][0]["functionDeclarations"])


# ---------------------------------------------------------------------------
# LiveAgent typed Windows tools: UIA #N preference, validation, & frame feedback
# ---------------------------------------------------------------------------


def test_live_agent_typed_windows_tools_prefer_uia_and_push_frame_before_tool_response():
    async def run():
        s, _ = _make_ws_session()
        await s.create(
            {
                "mode": "background",
                "modes": ["dry-run", "background", "drive", "guide"],
                "displays": [],
                "target_app": "simmy-fixture",
            }
        )
        await s.receive(
            json.dumps(
                {
                    "type": "ax.elements",
                    "data": {
                        "table": "win-t1",
                        "frame_seq": 1,
                        "frame": [320, 200],
                        "elements": [
                            {"n": 1, "role": "AXTextField", "label": "Name", "x": 40, "y": 60, "w": 180, "h": 24},
                            {"n": 2, "role": "AXButton", "title": "Press me", "x": 40, "y": 110, "w": 100, "h": 28},
                        ],
                    },
                }
            )
        )
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        # Stop background frame pump so only _after_action_feedback calls send_frame deterministically.
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        timeline: list[tuple] = []
        seq_counter = 1
        resolver_queries: list[str] = []

        async def stub_live_act(lines):
            nonlocal seq_counter
            for line in lines:
                parsed = parse_line(line, width=320, height=200, elements=s.elements.latest)
                assert isinstance(parsed, Command), f"typed tool emitted invalid command line: {line!r} -> {parsed!r}"
            timeline.append(("live_act", list(lines)))
            seq_counter += 1
            next_seq = seq_counter

            async def _push_updated_frame():
                await asyncio.sleep(0.01)
                s.ring.push(Frame(_jpeg(320, 200, "gray"), 320, 200, s.clock.now() + 0.05), seq=next_seq)

            asyncio.create_task(_push_updated_frame())
            return [f"{line} (ok)" for line in lines]

        async def spy_send_frame(frame: Frame, note: str = "") -> bool:
            timeline.append(("send_frame", frame.seq))
            return True

        async def spy_send_tool_result(call_id: str, name: str, result: dict) -> None:
            timeline.append(("tool_result", call_id, name, result))

        async def fake_find(target: str, *, wait_s: float = 1.5) -> Found | None:
            resolver_queries.append(target)
            if target == "Missing Control":
                return None
            return Found(150, 90, target, "grounder:gemini:gemini-3.5-flash-lite", 12.0, target=target)

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.backend.send_frame = spy_send_frame  # type: ignore[method-assign]
        agent.backend.send_tool_result = spy_send_tool_result  # type: ignore[method-assign]
        agent.resolver.find = fake_find  # type: ignore[method-assign]

        async def invoke(call_id: str, name: str, args: dict) -> dict:
            timeline.clear()
            await agent._on_event(LiveEvent("tool_call", call_id=call_id, name=name, args=args))
            pending = list(agent.tasks)
            assert pending
            await asyncio.gather(*pending)
            assert timeline[-1][0] == "tool_result"
            assert timeline[-1][1] == call_id
            assert timeline[-1][2] == name
            return timeline[-1][3]

        try:
            # 1) click_element prefers Windows UIA #2 and pushes updated frame before toolResponse.
            res = await invoke("c1", "click_element", {"target": "Press me"})
            assert res["ok"] is True
            assert res["screen_updated"] is True
            assert "Press me" in res.get("app_state", "")
            assert resolver_queries == []
            assert timeline[0] == ("live_act", ["press #2"])
            assert timeline[1] == ("send_frame", 2)
            assert timeline[2][0] == "tool_result"

            # 2) type_text prefers Windows UIA #1, appends return, and pushes updated frame before toolResponse.
            res = await invoke("c2", "type_text", {"text": "Ada", "target": "Name", "press_enter": True})
            assert res["ok"] is True
            assert res["screen_updated"] is True
            assert resolver_queries == []
            assert timeline[0] == ("live_act", ['type #1 "Ada"'])
            assert timeline[1] == ("live_act", ["press return"])
            assert timeline[2][0] == "send_frame"
            assert timeline[3][0] == "tool_result"

            # 3) press_keys maps cleanly to `press <keys>` and pushes updated frame before toolResponse.
            res = await invoke("c3", "press_keys", {"keys": "ctrl+s"})
            assert res["ok"] is True
            assert res["screen_updated"] is True
            assert timeline[0] == ("live_act", ["press ctrl+s"])
            assert timeline[1][0] == "send_frame"
            assert timeline[2][0] == "tool_result"

            # 4) scroll_screen uses center of frame when target is omitted and pushes updated frame before toolResponse.
            res = await invoke("c4", "scroll_screen", {"direction": "down", "amount": 400})
            assert res["ok"] is True
            assert res["screen_updated"] is True
            assert timeline[0] == ("live_act", ["scroll 160 100 0 400"])
            assert timeline[1][0] == "send_frame"
            assert timeline[2][0] == "tool_result"

            # 5) open_app runs `open "Notepad"` and pushes updated frame via _after_action_feedback before toolResponse.
            res = await invoke("c5", "open_app", {"name": "Notepad"})
            assert res["ok"] is True
            assert res["screen_updated"] is True
            assert timeline[0] == ("live_act", ['open "Notepad"'])
            assert timeline[1][0] == "send_frame"
            assert timeline[2][0] == "tool_result"

            # 6) close_app runs `close "Notepad"` and pushes updated frame before toolResponse.
            res = await invoke("c6", "close_app", {"name": "Notepad"})
            assert res["ok"] is True
            assert res["screen_updated"] is True
            assert timeline[0] == ("live_act", ['close "Notepad"'])
            assert timeline[1][0] == "send_frame"
            assert timeline[2][0] == "tool_result"

            # 7) annotate_screen maps overlay actions to validated draw lines through live_act.
            res = await invoke(
                "c7",
                "annotate_screen",
                {"action": "box", "target": "Press me", "text": "Click here", "color": "orange"},
            )
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ['box 90 66 120 48 "Click here" color=orange'])

            res = await invoke("c8", "annotate_screen", {"action": "circle", "target": "Press me", "color": "teal"})
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ["circle 150 90 32 color=teal"])

            res = await invoke(
                "c9",
                "annotate_screen",
                {"action": "arrow", "target": "Press me", "text": "Go", "color": "blue"},
            )
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ['arrow 70 30 150 90 "Go" color=blue'])

            res = await invoke(
                "c10",
                "annotate_screen",
                {"action": "step", "target": "Press me", "step_number": 2, "text": "Press", "color": "green"},
            )
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ['step 2 150 90 "Press" color=green'])

            res = await invoke(
                "c11",
                "annotate_screen",
                {"action": "label", "target": "Press me", "text": "Btn", "color": "red"},
            )
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ['label 150 62 "Btn" color=red'])

            res = await invoke("c12", "annotate_screen", {"action": "answer", "text": "All set"})
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ['answer "All set"'])

            res = await invoke("c13", "annotate_screen", {"action": "clear"})
            assert res["ok"] is True
            assert timeline[0] == ("live_act", ["clear"])

            assert agent.metrics.frames_sent >= 6
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_typed_windows_tools_visual_fallback_and_validation():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "drive", "drive_consent": True, "modes": ["dry-run", "drive"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        recorded_lines: list[list[str]] = []
        seq_counter = 1

        async def stub_live_act(lines):
            nonlocal seq_counter
            for line in lines:
                parsed = parse_line(line, width=320, height=200)
                assert isinstance(parsed, Command), f"typed tool emitted invalid command line: {line!r} -> {parsed!r}"
            recorded_lines.append(list(lines))
            seq_counter += 1
            s.ring.push(Frame(_jpeg(320, 200, "blue"), 320, 200, s.clock.now() + 0.05), seq=seq_counter)
            return [f"{line} (ok)" for line in lines]

        async def fake_find(target: str, *, wait_s: float = 1.5) -> Found | None:
            if target == "Missing Control":
                return None
            return Found(120, 80, target, "grounder:gemini:gemini-3.5-flash-lite", 10.0, target=target)

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.resolver.find = fake_find  # type: ignore[method-assign]

        try:
            # Visual fallback when UIA table is absent or double-click / right-click is requested.
            r_click = await agent.tool_click_element("Canvas Button", button="right")
            assert r_click["ok"] is True
            assert recorded_lines[-1] == ["click 120 80 right"]

            r_dbl = await agent.tool_click_element("Canvas Button", double_click=True)
            assert r_dbl["ok"] is True
            assert recorded_lines[-1] == ["double 120 80"]

            r_type_target = await agent.tool_type_text("Hello", target="Search Box")
            assert r_type_target["ok"] is True
            assert recorded_lines[-2:] == [["click 120 80"], ['type "Hello"']]

            r_type_focused = await agent.tool_type_text("Direct")
            assert r_type_focused["ok"] is True
            assert recorded_lines[-1] == ['type "Direct"']

            r_scroll_target = await agent.tool_scroll_screen(direction="up", amount=5000, target="Scroll Pane")
            assert r_scroll_target["ok"] is True
            # Amount clamped to 2000 px max.
            assert recorded_lines[-1] == ["scroll 120 80 0 -2000"]

            # Low-level tool_act also normalizes `type "hello" into @"Name"` into click + type.
            r_act = await agent.tool_act(['type "hello" into @"Name"'])
            assert r_act["ok"] is True
            assert recorded_lines[-2:] == [["click 120 80"], ['type "hello"']]

            # Input validation errors return ok=False cleanly without invoking live_act.
            before = len(recorded_lines)
            assert (await agent.tool_click_element(""))["ok"] is False
            assert (await agent.tool_click_element("Canvas Button", button="invalid"))["ok"] is False
            assert (await agent.tool_click_element("Missing Control"))["ok"] is False
            assert (await agent.tool_type_text(""))["ok"] is False
            assert (await agent.tool_press_keys(""))["ok"] is False
            assert (await agent.tool_open_app(""))["ok"] is False
            assert (await agent.tool_close_app(""))["ok"] is False
            assert (await agent.tool_annotate_screen("answer", text=""))["ok"] is False
            assert (await agent.tool_annotate_screen("box", target=""))["ok"] is False
            assert (await agent.tool_annotate_screen("unknown", target="Canvas Button"))["ok"] is False
            assert len(recorded_lines) == before
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# LiveAgent._normalize_act_lines
# ---------------------------------------------------------------------------


def test_live_agent_normalize_act_lines():
    assert LiveAgent._normalize_act_lines(['type "hello" into @"Name"']) == [
        'click @"Name"',
        'type "hello"',
    ]
    assert LiveAgent._normalize_act_lines(
        [
            '  type "Ada" in "Search Box"  ',
            "",
            'type "World" into Name',
            'type "ping" into @t1',
            'type "say \\"hi\\"" into @"Message"',
            'click @"Press me"',
            "press enter",
        ]
    ) == [
        'click @"Search Box"',
        'type "Ada"',
        'click @"Name"',
        'type "World"',
        "click @t1",
        'type "ping"',
        'click @"Message"',
        'type "say \\"hi\\""',
        'click @"Press me"',
        "press enter",
    ]


# ---------------------------------------------------------------------------
# Session input.audio.end during active Live session (mic-mute VAD flush)
# ---------------------------------------------------------------------------


def test_session_input_audio_end_calls_live_send_audio_end_cleanly():
    async def run():
        s, ws = _make_ws_session()
        await s.create({"mode": "dry-run", "modes": ["dry-run"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        try:
            # 1) Direct spy on LiveAgent.send_audio_end verifies Session.receive routes cleanly.
            spy_end = AsyncMock()
            agent.send_audio_end = spy_end  # type: ignore[method-assign]
            await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
            spy_end.assert_awaited_once()
            assert s.live is agent
            assert s.transcription is None
            assert not any(e["type"] == "error" for e in ws.sent)

            # 2) Real LiveAgent.send_audio_end on FakeLiveBackend (no send_audio_end attr) is a clean no-op.
            del agent.send_audio_end
            await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
            assert s.live is agent

            # 3) Real LiveAgent.send_audio_end -> GeminiLiveBackend -> GeminiLiveSession sends audioStreamEnd.
            gemini_backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
            live_sess = GeminiLiveSession(model="gemini-3.8-live", api_key=FAKE_GEMINI_KEY)
            fake_ws = AsyncMock()
            live_sess._ws = fake_ws
            gemini_backend.session = live_sess
            orig_backend = agent.backend
            agent.backend = gemini_backend
            try:
                await s.receive(json.dumps({"type": "input.audio.end", "data": {}}))
                fake_ws.send.assert_awaited_once()
                sent_payload = json.loads(fake_ws.send.await_args.args[0])
                assert sent_payload == {"realtimeInput": {"audioStreamEnd": True}}
            finally:
                agent.backend = orig_backend
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Mode awareness (dry-run & guide), runtime mode sync, repeat-loop guard,
# post-action frame delivery, and GeminiLiveBackend transcript/turn_complete
# ---------------------------------------------------------------------------


def test_live_agent_dry_run_mode_reports_simulated_and_never_lies_ok_true():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "dry-run", "modes": ["dry-run", "drive", "guide"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        live_act_calls: list[list[str]] = []

        async def stub_live_act(lines):
            live_act_calls.append(list(lines))
            return [f"{line} (ok)" for line in lines]

        async def fake_find(target: str, *, wait_s: float = 1.5) -> Found | None:
            return Found(120, 80, target, "ax", 5.0, target=target)

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.resolver.find = fake_find  # type: ignore[method-assign]

        try:
            # Initial prompt includes Preview (dry-run) mode notice.
            assert "dry-run" in agent._mode_notice().lower()
            assert "dry-run" in agent.backend.system.lower()

            for res in (
                await agent.tool_open_app("Notepad"),
                await agent.tool_click_element("Save"),
                await agent.tool_type_text("hello"),
                await agent.tool_press_keys("enter"),
                await agent.tool_act(['open "Notepad"']),
            ):
                assert res["ok"] is False
                assert res["simulated"] is True
                assert res["mode"] == "dry-run"
                assert "dry-run" in res["error"].lower() or "preview" in res["error"].lower()

            # Non-mutating annotations still succeed in dry-run mode.
            ann = await agent.tool_annotate_screen("answer", text="Preview note")
            assert ann["ok"] is True

            # Switching mode via client.state pushes a concise silent update to backend.update_instructions.
            updates: list[tuple[str, str]] = []

            async def spy_update_instructions(system: str, note: str) -> None:
                updates.append((system, note))

            agent.backend.update_instructions = spy_update_instructions  # type: ignore[attr-defined]
            await s.receive(
                json.dumps({"type": "client.state", "data": {"held": [], "drive_consent": True, "mode": "drive"}})
            )
            assert s.mode == "drive"
            assert len(updates) == 1
            assert "Control (Drive)" in updates[0][0]
            assert "Control (Drive)" in updates[0][1]
            assert "Control (Drive)" in agent.system_prompt

            # Once Control (Drive) mode is enabled, actions succeed with ok=True.
            opened = await agent.tool_open_app("Notepad")
            assert opened["ok"] is True
            assert "simulated" not in opened
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_guide_mode_blocks_mutating_tools_and_allows_annotate_screen():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "guide", "modes": ["dry-run", "guide", "drive"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        live_act_calls: list[list[str]] = []
        find_calls: list[str] = []

        async def stub_live_act(lines):
            live_act_calls.append(list(lines))
            return [f"{line} (ok)" for line in lines]

        async def fake_find(target: str, *, wait_s: float = 1.5) -> Found | None:
            find_calls.append(target)
            return Found(140, 90, target, "ax", 5.0, target=target)

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.resolver.find = fake_find  # type: ignore[method-assign]

        try:
            assert "guide" in agent._mode_notice().lower()
            assert "guide" in agent.backend.system.lower()

            for res in (
                await agent.tool_click_element("Press me"),
                await agent.tool_type_text("Ada", target="Name"),
                await agent.tool_press_keys("ctrl+s"),
                await agent.tool_scroll_screen("down", 300),
                await agent.tool_open_app("Notepad"),
                await agent.tool_close_app("Notepad"),
            ):
                assert res["ok"] is False
                assert res["mode"] == "guide"
                assert "guide" in res["error"].lower()
                assert "annotate_screen" in res["error"]

            # Guide mode blocks typed mutating tools immediately without invoking resolver or live_act.
            assert find_calls == []
            assert live_act_calls == []

            # Low-level mutating `act` is also blocked cleanly in Guide mode.
            act_res = await agent.tool_act(['open "Notepad"'])
            assert act_res["ok"] is False
            assert act_res["mode"] == "guide"
            assert live_act_calls == []

            # Annotations remain fully allowed in Guide mode.
            ann_circle = await agent.tool_annotate_screen("circle", target="Press me", color="teal")
            assert ann_circle["ok"] is True
            assert find_calls == ["Press me"]
            assert live_act_calls[-1] == ["circle 140 90 32 color=teal"]

            ann_answer = await agent.tool_annotate_screen("answer", text="Click the teal circle")
            assert ann_answer["ok"] is True
            assert live_act_calls[-1] == ['answer "Click the teal circle"']
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_repeat_loop_circuit_breaker_stops_third_identical_call_without_screen_change():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "drive", "drive_consent": True, "modes": ["dry-run", "drive"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        live_act_calls: list[list[str]] = []
        tool_replies: list[tuple[str, str, dict]] = []

        async def stub_live_act(lines):
            live_act_calls.append(list(lines))
            return [f"{line} (ok)" for line in lines]

        async def fake_find(target: str, *, wait_s: float = 1.5) -> Found | None:
            return Found(120, 80, target, "ax", 5.0, target=target)

        async def spy_reply(call_id: str, name: str, result: dict) -> None:
            tool_replies.append((call_id, name, result))

        # Make post-action feedback fast since no changed frames are pushed during the stuck loop.
        async def fast_feedback(wait_s: float = 0.55, *, wait_change: bool = False) -> dict:
            return {"screen_updated": False}

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.resolver.find = fake_find  # type: ignore[method-assign]
        agent.backend.send_tool_result = spy_reply  # type: ignore[method-assign]
        agent._after_action_feedback = fast_feedback  # type: ignore[method-assign]

        async def invoke(call_id: str, name: str, args: dict) -> dict:
            await agent._on_event(LiveEvent("tool_call", call_id=call_id, name=name, args=args))
            await asyncio.gather(*list(agent.tasks))
            assert tool_replies[-1][0] == call_id
            return tool_replies[-1][2]

        try:
            # 1) open_app called 3x in a row with unchanged ring.changes -> 3rd is short-circuited!
            r1 = await invoke("o1", "open_app", {"name": "Notepad"})
            r2 = await invoke("o2", "open_app", {"name": "Notepad"})
            r3 = await invoke("o3", "open_app", {"name": "Notepad"})
            assert r1["ok"] is True
            assert r2["ok"] is True
            assert r3["ok"] is False
            assert "already tried twice without screen change" in r3["error"]
            assert len(live_act_calls) == 2

            # Once a genuinely changed frame arrives (ring.changes increments), the tool may run again.
            s.ring.push(Frame(_jpeg(320, 200, "gray"), 320, 200, s.clock.now() + 0.1, changed=True), seq=2)
            r4 = await invoke("o4", "open_app", {"name": "Notepad"})
            assert r4["ok"] is True
            assert len(live_act_calls) == 3

            # 2) click_element called 3x in a row with equivalent args (different key order) -> 3rd short-circuits!
            live_act_calls.clear()
            c1 = await invoke("k1", "click_element", {"target": "Submit", "button": "left"})
            c2 = await invoke("k2", "click_element", {"button": "left", "target": "Submit"})
            c3 = await invoke("k3", "click_element", {"target": "Submit", "button": "left"})
            assert c1["ok"] is True
            assert c2["ok"] is True
            assert c3["ok"] is False
            assert "already tried twice without screen change" in c3["error"]
            assert len(live_act_calls) == 2
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_after_action_feedback_waits_for_frame_slot_and_open_app_waits_for_changed_frame():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "drive", "drive_consent": True, "modes": ["dry-run", "drive"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        sent_calls: list[tuple[int, bool]] = []

        async def spy_send_frame(frame: Frame, note: str = "", *, wait: bool = False) -> bool:
            sent_calls.append((frame.seq, wait))
            return True

        async def stub_live_act(lines):
            async def _push_frames():
                # First an unchanged frame arrives immediately; then the newly opened app frame arrives.
                await asyncio.sleep(0.01)
                s.ring.push(Frame(_jpeg(320, 200, "white"), 320, 200, s.clock.now() + 0.02, changed=False), seq=2)
                await asyncio.sleep(0.03)
                s.ring.push(Frame(_jpeg(320, 200, "black"), 320, 200, s.clock.now() + 0.08, changed=True), seq=3)

            asyncio.create_task(_push_frames())
            return [f"{line} (ok)" for line in lines]

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.backend.send_frame = spy_send_frame  # type: ignore[method-assign]

        try:
            res = await agent.tool_open_app("Notepad")
            assert res["ok"] is True
            assert res["screen_updated"] is True
            # Delivered the genuinely changed frame (seq=3) and passed wait=True so 1 fps cap never drops it.
            assert sent_calls == [(3, True)]
        finally:
            await s.close()

    asyncio.run(run())


def test_gemini_live_backend_events_deduplicates_transcript_and_turn_complete_on_generation_complete():
    import base64

    pcm_b64 = base64.b64encode(b"\x01\x02\x03\x04").decode("ascii")
    backend = GeminiLiveBackend(api_key=FAKE_GEMINI_KEY)
    backend.session = _StubRecvSession(
        [
            # 1) Same payload has BOTH modelTurn.parts[].text (plus thought + audio) AND outputTranscription.text:
            #    must emit audio_out once and transcript_out ONCE (never thought, never duplicated text).
            {
                "serverContent": {
                    "modelTurn": {
                        "parts": [
                            {"thought": True, "text": "internal thought"},
                            {"text": "Opened Notepad."},
                            {"inlineData": {"mimeType": "audio/pcm;rate=24000", "data": pcm_b64}},
                        ]
                    },
                    "outputTranscription": {"text": "Opened Notepad.", "finished": True},
                }
            },
            # 2) generationComplete closes turn promptly; immediate turnComplete right after must NOT double-fire.
            {"serverContent": {"generationComplete": True}},
            {"serverContent": {"turnComplete": True}},
            # 3) Payload with modelTurn.parts[].text ONLY (no outputTranscription) emits text once (ignoring thoughts).
            {
                "serverContent": {
                    "modelTurn": {
                        "parts": [
                            {"thought": True, "text": "hidden"},
                            {"text": "Ready for your next step."},
                        ]
                    },
                    "generationComplete": True,
                    "turnComplete": True,
                }
            },
            # 4) generationComplete while interactionStatus=IN_PROGRESS must NOT close early.
            {
                "serverContent": {
                    "outputTranscription": {"text": "Working..."},
                    "generationComplete": True,
                    "interactionStatus": "IN_PROGRESS",
                }
            },
            {
                "serverContent": {
                    "outputTranscription": {"text": " All done.", "finished": True},
                    "generationComplete": True,
                    "interactionStatus": "IDLE",
                }
            },
        ]
    )

    async def run():
        return [ev async for ev in backend.events()]

    events = asyncio.run(run())
    summary = [(e.kind, e.text, e.final, bool(e.audio)) for e in events]
    assert summary == [
        ("audio_out", "", False, True),
        ("transcript_out", "Opened Notepad.", True, False),
        ("turn_complete", "", False, False),
        ("transcript_out", "Ready for your next step.", False, False),
        ("turn_complete", "", False, False),
        ("transcript_out", "Working...", False, False),
        ("transcript_out", " All done.", True, False),
        ("turn_complete", "", False, False),
        ("error", "closed", False, False),
        ("closed", "", False, False),
    ]


# ---------------------------------------------------------------------------
# Windows UIA lowercase roles, Resolver defaults, active window capture,
# zero stale frames on text/voice, read_screen_elements & wait_for_screen
# ---------------------------------------------------------------------------


def test_match_ax_windows_uia_lowercase_roles_and_static_text_penalty():
    import inspect

    win_candidates = [
        {"id": "lbl-search", "role": "text", "title": "Search", "x": 10, "y": 10, "w": 60, "h": 20},
        {"id": "btn-search", "role": "button", "title": "Search", "x": 220, "y": 10, "w": 80, "h": 28},
        {
            "id": "addr-field",
            "role": "field",
            "title": "Address and search bar",
            "value": "youtube.com",
            "x": 40,
            "y": 48,
            "w": 400,
            "h": 28,
        },
        {"id": "tab-op", "role": "tab", "title": "One Piece - YouTube", "x": 10, "y": 0, "w": 180, "h": 30},
        {"id": "lnk-signin", "role": "link", "title": "Sign in", "x": 500, "y": 12, "w": 70, "h": 24},
        {"id": "mi-settings", "role": "menuitem", "title": "Settings", "x": 500, "y": 50, "w": 100, "h": 24},
        {"id": "chk-dark", "role": "checkbox", "title": "Dark mode", "x": 500, "y": 80, "w": 110, "h": 24},
        {"id": "cmb-quality", "role": "combobox", "title": "Quality", "x": 500, "y": 110, "w": 100, "h": 24},
    ]

    # Interactive Windows "button" wins cleanly over static "text" with identical title and receives zero penalty.
    hit_btn = match_ax("Search", [win_candidates[0], win_candidates[1]])
    assert hit_btn is not None
    assert hit_btn[0]["id"] == "btn-search"
    assert hit_btn[1] == 1.0
    assert score_candidate(["search"], None, win_candidates[0]) == pytest.approx(0.8)
    assert score_candidate(["search"], None, win_candidates[1]) == pytest.approx(1.0)

    # Role-hinted queries match Windows UIA lowercase roles with full score (no penalty).
    assert (match_ax("Search button", win_candidates) or ({}, 0))[0].get("id") == "btn-search"
    assert (match_ax("Address bar", win_candidates) or ({}, 0))[0].get("id") == "addr-field"
    assert (match_ax("One Piece tab", win_candidates) or ({}, 0))[0].get("id") == "tab-op"
    assert (match_ax("Sign in link", win_candidates) or ({}, 0))[0].get("id") == "lnk-signin"
    assert (match_ax("Settings menu", win_candidates) or ({}, 0))[0].get("id") == "mi-settings"
    assert (match_ax("Dark mode checkbox", win_candidates) or ({}, 0))[0].get("id") == "chk-dark"
    assert (match_ax("Quality field", win_candidates) or ({}, 0))[0].get("id") == "cmb-quality"

    # Resolver.find default wait_s is 0.45 s so visual-only targets fall back quickly to ProviderGrounder.
    sig = inspect.signature(Resolver.find)
    assert sig.parameters["wait_s"].default == 0.45

    # ProviderGrounder.locate prompt guides visual center clicking for controls/icons/thumbnails.
    class _StubVisionProvider:
        coordinate_space = "norm1000"
        timing = None

        def __init__(self) -> None:
            self.prompt = ""

        async def stream(self, msgs, images=None, max_tokens=0):
            self.prompt = msgs[-1].content
            yield "click 500 500"

    g = ProviderGrounder.__new__(ProviderGrounder)
    g.provider = _StubVisionProvider()
    g.calls = g.input_tokens = g.output_tokens = 0
    pt = asyncio.run(g.locate("One Piece thumbnail", Frame(_jpeg(1000, 800), 1000, 800, 0.0)))
    assert pt == (500, 400)
    assert "exact visual center" in g.provider.prompt
    assert "thumbnails" in g.provider.prompt


def test_session_ax_query_captures_active_window_name():
    async def run():
        s, ws = _make_ws_session()
        assert s.ax_app is None

        async def reply_with(payload: dict):
            for _ in range(50):
                queries = [e for e in ws.sent if e["type"] == "ax.query"]
                if queries:
                    qid = queries[-1]["data"]["query_id"]
                    await s.receive(json.dumps({"type": "ax.result", "data": {"query_id": qid, **payload}}))
                    return
                await asyncio.sleep(0.005)

        t1 = asyncio.create_task(
            reply_with(
                {
                    "app": "Google Chrome",
                    "elements": [{"role": "button", "title": "Reload", "x": 10, "y": 10, "w": 24, "h": 24}],
                }
            )
        )
        els = await s.ax_query()
        await t1
        assert s.ax_app == "Google Chrome"
        assert len(els) == 1

        ws.sent.clear()
        t2 = asyncio.create_task(reply_with({"app": "   ", "elements": []}))
        await s.ax_query()
        await t2
        assert s.ax_app is None
        await s.close()

    asyncio.run(run())


def test_live_agent_send_user_text_and_voice_activity_push_newest_frame_and_screen_context():
    async def run():
        s, ws = _make_ws_session()
        await s.create(
            {
                "mode": "drive",
                "drive_consent": True,
                "modes": ["dry-run", "drive"],
                "capabilities": ["ax.query"],
                "displays": [],
            }
        )

        async def stub_ax_query():
            s.ax_app = "Google Chrome"
            return [
                {"role": "tab", "title": "One Piece - YouTube", "x": 10, "y": 0, "w": 180, "h": 28},
                {
                    "role": "field",
                    "title": "Address and search bar",
                    "value": "youtube.com",
                    "x": 20,
                    "y": 36,
                    "w": 260,
                    "h": 24,
                },
                {"role": "button", "title": "Search", "x": 280, "y": 36, "w": 30, "h": 24},
                {
                    "role": "field",
                    "title": "Password",
                    "value": "super-secret",
                    "secure": True,
                    "x": 20,
                    "y": 80,
                    "w": 120,
                    "h": 24,
                },
            ]

        s.ax_query = stub_ax_query  # type: ignore[method-assign]
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        # Push a newer frame representing a window switch.
        s.ring.push(Frame(_jpeg(320, 200, "navy"), 320, 200, s.clock.now() + 0.2), seq=5)

        timeline: list[tuple] = []

        async def spy_send_frame(frame: Frame, note: str = "", *, wait: bool = False) -> bool:
            timeline.append(("send_frame", frame.seq, wait))
            return True

        async def spy_send_text(text: str) -> None:
            timeline.append(("send_text", text))

        agent.backend.send_frame = spy_send_frame  # type: ignore[method-assign]
        agent.backend.send_text = spy_send_text  # type: ignore[method-assign]

        try:
            await agent.send_user_text("play the first video")
            # Newest frame pushed BEFORE user text with [Current screen: ...] context.
            assert timeline[0] == ("send_frame", 5, True)
            assert timeline[1][0] == "send_text"
            outbound = timeline[1][1]
            assert outbound.startswith("[Current screen: ")
            assert "Active window: Google Chrome" in outbound
            assert 'tab "One Piece - YouTube"' in outbound
            assert 'field "Address and search bar" = "youtube.com"' in outbound
            assert 'button "Search"' in outbound
            assert "super-secret" not in outbound
            assert "Password" not in outbound
            assert outbound.endswith("\nplay the first video")

            # UI transcript receives clean user text without internal screen context prefix.
            user_transcripts = [
                e["data"]["text"] for e in ws.sent if e["type"] == "live.transcript" and e["data"].get("role") == "user"
            ]
            assert user_transcripts[-1] == "play the first video"

            # Voice speech start schedules a non-blocking immediate push of the newest frame.
            timeline.clear()
            s.ring.push(Frame(_jpeg(320, 200, "teal"), 320, 200, s.clock.now() + 0.5), seq=6)
            await agent._on_event(LiveEvent("activity", active=True))
            if agent._bg_tasks:
                await asyncio.gather(*list(agent._bg_tasks))
            assert timeline == [("send_frame", 6, False)]
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_read_screen_elements_and_wait_for_screen_tools():
    async def run():
        s, _ = _make_ws_session()
        await s.create(
            {
                "mode": "drive",
                "drive_consent": True,
                "modes": ["dry-run", "drive"],
                "capabilities": ["ax.query"],
                "displays": [],
            }
        )

        async def stub_ax_query():
            s.ax_app = "YouTube - Google Chrome"
            return [
                {"role": "tab", "title": "One Piece - YouTube", "x": 10, "y": 4, "w": 160, "h": 24},
                {"role": "field", "title": "Search", "value": "One Piece", "x": 40, "y": 40, "w": 180, "h": 24},
                {"role": "button", "title": "Search", "x": 230, "y": 40, "w": 50, "h": 24},
                {"role": "link", "title": "One Piece Episode 1100", "x": 40, "y": 90, "w": 200, "h": 30},
                {
                    "role": "field",
                    "title": "Account Password",
                    "value": "secret123",
                    "is_password": True,
                    "x": 40,
                    "y": 140,
                    "w": 120,
                    "h": 24,
                },
            ]

        s.ax_query = stub_ax_query  # type: ignore[method-assign]
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        sent_frames: list[int] = []
        tool_replies: list[tuple[str, str, dict]] = []

        async def spy_send_frame(frame: Frame, note: str = "", *, wait: bool = False) -> bool:
            sent_frames.append(frame.seq)
            return True

        async def spy_reply(call_id: str, name: str, result: dict) -> None:
            tool_replies.append((call_id, name, result))

        agent.backend.send_frame = spy_send_frame  # type: ignore[method-assign]
        agent.backend.send_tool_result = spy_reply  # type: ignore[method-assign]

        async def invoke(call_id: str, name: str, args: dict) -> dict:
            await agent._on_event(LiveEvent("tool_call", call_id=call_id, name=name, args=args))
            await asyncio.gather(*list(agent.tasks))
            assert tool_replies[-1][0] == call_id
            assert tool_replies[-1][1] == name
            return tool_replies[-1][2]

        try:
            # 1) read_screen_elements returns active window + visible non-password elements.
            all_res = await invoke("r1", "read_screen_elements", {})
            assert all_res["ok"] is True
            assert all_res["active_window"] == "YouTube - Google Chrome"
            assert all_res["count"] == 4
            assert 'field "Search" = "One Piece"' in all_res["elements"]
            assert 'button "Search"' in all_res["elements"]
            assert all("secret123" not in el and "Password" not in el for el in all_res["elements"])

            # 2) read_screen_elements supports case-insensitive filter.
            flt_res = await invoke("r2", "read_screen_elements", {"filter": "episode"})
            assert flt_res["ok"] is True
            assert flt_res["count"] == 1
            assert flt_res["elements"] == ['link "One Piece Episode 1100"']

            # 3) wait_for_screen clamps ms to 150..4000, pushes newest frame, and returns active_window + app_state.
            async def _push_loaded_frame():
                await asyncio.sleep(0.05)
                s.ring.push(Frame(_jpeg(320, 200, "purple"), 320, 200, s.clock.now() + 0.1), seq=9)

            asyncio.create_task(_push_loaded_frame())
            wait_res = await invoke("w1", "wait_for_screen", {"ms": 10})
            assert wait_res["ok"] is True
            assert wait_res["waited_ms"] == 150
            assert wait_res["screen_updated"] is True
            assert wait_res["active_window"] == "YouTube - Google Chrome"
            assert 'link "One Piece Episode 1100"' in wait_res.get("app_state", "")
            assert sent_frames[-1] == 9
        finally:
            await s.close()

    asyncio.run(run())


def test_live_agent_drag_and_drop_file_selection_and_edge_resize():
    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "drive", "drive_consent": True, "modes": ["dry-run", "drive", "guide"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        dispatched: list[str] = []

        async def stub_live_act(lines):
            for line in lines:
                parsed = parse_line(line, width=320, height=200)
                assert isinstance(parsed, Command), f"invalid drag line: {line!r} -> {parsed!r}"
            dispatched.extend(lines)
            return [f"{line} (ok)" for line in lines]

        locations = {
            "report.pdf": Found(40, 50, "report.pdf", "ax", 5.0, target="report.pdf"),
            "Archive folder": Found(240, 140, "Archive folder", "ax", 5.0, target="Archive folder"),
            "right edge of Notepad": Found(
                290, 100, "right edge of Notepad", "grounder:gemini", 20.0, target="right edge of Notepad"
            ),
        }

        async def fake_find(target: str, *, wait_s: float = 0.45) -> Found | None:
            return locations.get(target)

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.resolver.find = fake_find  # type: ignore[method-assign]

        try:
            # 1) File drag-and-drop (target -> target)
            r1 = await agent.tool_drag_and_drop(from_target="report.pdf", to_target="Archive folder")
            assert r1["ok"] is True
            assert dispatched[-1] == "drag 40 50 240 140"

            # 2) Window edge resize / text-range drag via dx/dy offset, clamped cleanly inside 320x200 frame
            r2 = await agent.tool_drag_and_drop(from_target="right edge of Notepad", dx=100, dy=-20)
            assert r2["ok"] is True
            assert dispatched[-1] == "drag 290 100 318 80"

            # 3) Missing destination & zero offset rejected clearly
            r3 = await agent.tool_drag_and_drop(from_target="report.pdf")
            assert r3["ok"] is False
            assert "to_target" in r3["error"]

            # 4) Guide mode blocks mutating drag cleanly
            s.mode = "guide"
            r4 = await agent.tool_drag_and_drop(from_target="report.pdf", to_target="Archive folder")
            assert r4["ok"] is False
            assert r4["mode"] == "guide"
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Beyond-Skydive OS wire verbs (url, focus_win, arrange, media) + SafetyGate
# ---------------------------------------------------------------------------


def test_commands_parse_and_reject_beyond_skydive_os_verbs():
    from simmy.commands import (
        ARRANGE_LAYOUTS,
        GUIDE_VERBS,
        MEDIA_ACTIONS,
        MUTATING,
        VERBS,
        Rejected,
        describe_command,
    )

    for v in ("url", "focus_win", "arrange", "media"):
        assert v in VERBS
        assert v in MUTATING
        assert v not in GUIDE_VERBS

    # url: valid http / https
    c_https = parse_line('url "https://www.youtube.com/results?search_query=one+piece"')
    assert isinstance(c_https, Command)
    assert c_https.verb == "url"
    assert c_https.args == {"url": "https://www.youtube.com/results?search_query=one+piece"}
    assert c_https.raw == 'url "https://www.youtube.com/results?search_query=one+piece"'
    assert "open URL" in describe_command(c_https)

    c_http = parse_line('url "http://localhost:3000/dashboard"')
    assert isinstance(c_http, Command)
    assert c_http.args["url"] == "http://localhost:3000/dashboard"

    # url: reject non-http(s), whitespace, control chars, >2000 chars, missing host
    for bad_url in (
        'url "file:///C:/Windows/System32/cmd.exe"',
        'url "javascript:alert(1)"',
        'url "ftp://example.com/file"',
        'url "mailto:test@example.com"',
        'url "https://example.com/has space"',
        'url "https://example.com/has\\ttab"',
        'url "https://"',
        'url ""',
        f'url "https://example.com/{"a" * 2000}"',
    ):
        res = parse_line(bad_url)
        assert isinstance(res, Rejected), f"expected Rejected for {bad_url!r}, got {res!r}"

    # focus_win: valid & invalid
    c_fw = parse_line('focus_win "Google Chrome"')
    assert isinstance(c_fw, Command)
    assert c_fw.verb == "focus_win"
    assert c_fw.args == {"text": "Google Chrome"}
    assert c_fw.raw == 'focus_win "Google Chrome"'
    assert "focus window" in describe_command(c_fw)

    assert isinstance(parse_line('focus_win ""'), Rejected)
    assert isinstance(parse_line(f'focus_win "{"x" * 201}"'), Rejected)

    # arrange: all 12 valid layouts + _active + invalid layouts
    for layout in sorted(ARRANGE_LAYOUTS):
        c_arr = parse_line(f'arrange "_active" {layout}')
        assert isinstance(c_arr, Command), layout
        assert c_arr.verb == "arrange"
        assert c_arr.args == {"text": "_active", "layout": layout}
        assert c_arr.raw == f'arrange "_active" {layout}'

    c_arr_app = parse_line('arrange "Visual Studio Code" top-right')
    assert isinstance(c_arr_app, Command)
    assert c_arr_app.args == {"text": "Visual Studio Code", "layout": "top-right"}
    assert "arrange" in describe_command(c_arr_app)

    for bad_arr in (
        'arrange "Chrome" sideways',
        'arrange "" left',
        'arrange "Chrome"',
        'arrange "Chrome" left extra',
        'arrange "unterminated left',
    ):
        assert isinstance(parse_line(bad_arr), Rejected), bad_arr

    # media: all 6 valid actions + invalid actions
    for act in sorted(MEDIA_ACTIONS):
        c_med = parse_line(f"media {act}")
        assert isinstance(c_med, Command), act
        assert c_med.verb == "media"
        assert c_med.args == {"action": act}
        assert c_med.raw == f"media {act}"
        assert "media" in describe_command(c_med)

    for bad_med in ("media", "media rewind", "media play_pause next"):
        assert isinstance(parse_line(bad_med), Rejected), bad_med


def test_safety_gate_handles_url_focus_win_arrange_and_media():
    from simmy.safety.gate import SafetyGate

    gate = SafetyGate(decider=None, platform="windows")

    async def check(line: str, g: SafetyGate = gate):
        cmd = parse_line(line)
        assert isinstance(cmd, Command), line
        return await g.check(cmd)

    # Harmless window management, media, and benign web navigation allowed immediately.
    for safe_line in (
        'focus_win "Chrome"',
        'arrange "_active" left',
        'arrange "VS Code" right',
        "media play_pause",
        "media vol_up",
        'url "https://www.google.com/search?q=how+to+delete+a+file"',
        'url "https://www.youtube.com/results?search_query=lofi"',
        'url "http://localhost:3000/"',
    ):
        v = asyncio.run(check(safe_line))
        assert v.action == "allow", (safe_line, v)

    # Suspicious / downloadable executable / sensitive path URLs ask for confirmation.
    for confirm_url in (
        'url "https://example.com/setup/installer.exe"',
        'url "https://example.com/script.ps1"',
        'url "https://shop.example.com/checkout/step1"',
        'url "https://bank.example.com/transfer/wire"',
    ):
        v = asyncio.run(check(confirm_url))
        assert v.action == "confirm", (confirm_url, v)

    # Embedded credentials & cloud metadata SSRF URLs are hard-denied.
    for deny_url in (
        'url "https://user:pass' + "@" + 'example.com/login"',
        'url "http://169.254.169.254/latest/meta-data/"',
    ):
        v = asyncio.run(check(deny_url))
        assert v.action == "deny", (deny_url, v)

    # Defense-in-depth: non-http Command("url", ...) crafted directly is hard-denied.
    v_scheme = asyncio.run(gate.check(Command("url", {"url": "file:///C:/Windows/win.ini"}, 'url "file://..."')))
    assert v_scheme.action == "deny"

    # confirm_every_action=True still gates all 4 new MUTATING verbs.
    strict_gate = SafetyGate(decider=None, confirm_every_action=True, platform="windows")
    for line in ('focus_win "Chrome"', 'arrange "_active" left', "media mute", 'url "https://example.com"'):
        assert asyncio.run(check(line, strict_gate)).action == "confirm", line


# ---------------------------------------------------------------------------
# tools_win.py: safe file search, safe text read, system_info, clipboard safety
# ---------------------------------------------------------------------------


def test_tools_win_safe_file_search_and_read_block_secrets_and_binaries(tmp_path):
    import os
    from simmy.live import tools_win

    home = tmp_path / "home"
    docs = home / "Documents"
    desktop = home / "Desktop"
    ssh_dir = home / ".ssh"
    appdata = home / "AppData" / "Local" / "Google" / "Chrome"
    node_mods = docs / "node_modules" / "pkg"
    for d in (docs, desktop, ssh_dir, appdata, node_mods):
        d.mkdir(parents=True)

    # Benign files
    older_note = docs / "project_notes.md"
    older_note.write_text("# Project Notes\nSummary of Q4 architecture.\n", encoding="utf-8")
    os.utime(older_note, (1_700_000_000, 1_700_000_000))

    newer_note = desktop / "meeting_notes.txt"
    newer_note.write_text(
        f"Agenda: ship Simmy.\nAccidental key in note: {FAKE_GEMINI_KEY}\n",
        encoding="utf-8",
    )
    os.utime(newer_note, (1_750_000_000, 1_750_000_000))

    # Secret & ignored files that must NEVER appear in search or be readable
    (docs / ".env").write_text("API_KEY=supersecret123456\n", encoding="utf-8")
    (docs / ".env.local").write_text("SECRET" + "=abc123456789\n", encoding="utf-8")
    (docs / "server.key").write_text("-----BEGIN PRIVATE KEY-----\nabc\n", encoding="utf-8")
    (docs / "cert.pem").write_text("-----BEGIN CERTIFICATE-----\nabc\n", encoding="utf-8")
    (docs / "credentials_notes.json").write_text('{"token":"abc"}', encoding="utf-8")
    (docs / "my_secret_notes.txt").write_text("top secret", encoding="utf-8")
    (ssh_dir / "id_rsa").write_text("ssh private key", encoding="utf-8")
    (appdata / "Login Data").write_text("chrome logins", encoding="utf-8")
    (appdata / "Cookies").write_text("chrome cookies", encoding="utf-8")
    (node_mods / "notes_ignored.txt").write_text("ignored dep", encoding="utf-8")

    # Binary file inside Documents
    bin_file = docs / "archive.bin"
    bin_file.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR")
    null_txt = docs / "corrupt.txt"
    null_txt.write_bytes(b"hello\x00world\x00binary")

    # Outside home file
    outside = tmp_path / "outside.txt"
    outside.write_text("outside allowed root", encoding="utf-8")

    # 1) search_local_files finds benign matches sorted most-recent first, skipping secrets & node_modules.
    search_res = tools_win.search_local_files("notes", folder="user", limit=15, home_dir=home)
    assert search_res["ok"] is True
    names = [m["name"] for m in search_res["matches"]]
    assert names == ["meeting_notes.txt", "project_notes.md"]

    # Searching directly for secret filenames returns 0 matches.
    for secret_q in (".env", "id_rsa", ".key", ".pem", "credentials", "secret"):
        res = tools_win.search_local_files(secret_q, folder="home", limit=15, home_dir=home)
        assert res["ok"] is True
        assert res["matches"] == [], (secret_q, res["matches"])

    # 2) read_local_text_file reads safe files and redacts accidental embedded API keys.
    read_ok = tools_win.read_local_text_file(str(newer_note), max_chars=4000, allowed_roots=(home,))
    assert read_ok["ok"] is True
    assert "Agenda: ship Simmy." in read_ok["content"]
    assert FAKE_GEMINI_KEY not in read_ok["content"]
    assert "[redacted]" in read_ok["content"]

    # 3) read_local_text_file strictly refuses secrets, AppData, .ssh, binaries, and outside-root paths.
    for blocked_path in (
        docs / ".env",
        docs / ".env.local",
        docs / "server.key",
        docs / "cert.pem",
        docs / "credentials_notes.json",
        docs / "my_secret_notes.txt",
        ssh_dir / "id_rsa",
        appdata / "Login Data",
        appdata / "Cookies",
        bin_file,
        null_txt,
        outside,
    ):
        res = tools_win.read_local_text_file(str(blocked_path), allowed_roots=(home,))
        assert res["ok"] is False, f"expected refusal for {blocked_path}"
        assert res.get("blocked") is True, (blocked_path, res)


def test_tools_win_clipboard_redaction_and_system_info():
    from simmy.live import tools_win

    # Normal text passes cleanly and supports max_chars truncation.
    ok = tools_win.sanitize_clipboard_text("Hello Simmy, summarize this paragraph.", max_chars=20)
    assert ok["ok"] is True
    assert ok["text"] == "Hello Simmy, summari"
    assert ok["truncated"] is True
    assert ok["length"] == 38

    # Raw API keys, JWTs, private keys, AWS keys, GitHub tokens, and password assignments are refused!
    for secret_text in (
        FAKE_GEMINI_KEY,
        "sk-proj-abc1234567890defghijk",
        ".".join(
            [
                "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
                "eyJzdWIiOiIxMjM0In0",
                "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
            ]
        ),
        "-----BEGIN RSA PRIVATE KEY-----\nMIIEpAIBAAKCAQEA...",
        "AKIAIOSFODNN7EXAMPLE",
        "ghp" + "_1234567890abcdefghij1234567890abcdef",
        "Authorization: Bearer supersecrettoken12345",
        "password=MySuperSecretPassword99!",
    ):
        blocked = tools_win.sanitize_clipboard_text(secret_text)
        assert blocked["ok"] is False, secret_text
        assert blocked.get("blocked") is True, secret_text

    # clipboard_write enforces 16,000 char cap cleanly.
    too_big = tools_win.clipboard_write("a" * 16_001)
    assert too_big["ok"] is False
    assert "16000" in too_big["error"]

    # _parse_tasklist_csv aggregates multi-process apps (like Chrome) and sorts top RAM users.
    sample_csv = "\n".join(
        [
            '"chrome.exe","101","Console","1","450,000 K"',
            '"chrome.exe","102","Console","1","550,000 K"',
            '"Code.exe","201","Console","1","620,000 K"',
            '"notepad.exe","301","Console","1","12,000 K"',
            '"System Idle Process","0","Services","0","8 K"',
        ]
    )
    top = tools_win._parse_tasklist_csv(sample_csv, top_n=5)
    assert top[0]["name"] == "chrome.exe"
    assert top[0]["processes"] == 2
    assert top[0]["memory_mb"] == pytest.approx(1_000_000 / 1024, abs=0.2)
    assert top[1]["name"] == "Code.exe"
    assert all(p["name"] != "System Idle Process" for p in top)

    # get_system_info always returns a structured snapshot without crashing on any platform.
    info = tools_win.get_system_info()
    assert info["ok"] is True
    assert info["local_time"]
    assert info["date"]
    assert info["weekday"]
    assert isinstance(info["memory"], dict)
    assert isinstance(info["top_processes"], list)


# ---------------------------------------------------------------------------
# LiveAgent: all 11 beyond-Skydive OS / workspace / clipboard / file / media tools
# ---------------------------------------------------------------------------


def test_live_agent_beyond_skydive_os_workspace_clipboard_file_and_media_tools(monkeypatch, tmp_path):
    from simmy.live import tools_win
    from simmy.live.agent import MUTATING_LIVE_TOOLS

    for mut in ("focus_window", "arrange_window", "open_url", "web_search", "clipboard_write", "media_control"):
        assert mut in MUTATING_LIVE_TOOLS
    for ro in ("list_open_windows", "clipboard_read", "search_files", "read_text_file", "system_info"):
        assert ro not in MUTATING_LIVE_TOOLS

    async def run():
        s, _ = _make_ws_session()
        await s.create({"mode": "drive", "drive_consent": True, "modes": ["dry-run", "guide", "drive"], "displays": []})
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        dispatched: list[str] = []
        tool_replies: list[tuple[str, str, dict]] = []
        seq_counter = 1

        async def stub_live_act(lines):
            nonlocal seq_counter
            for line in lines:
                parsed = parse_line(line, width=320, height=200)
                assert isinstance(parsed, Command), f"invalid wire line: {line!r} -> {parsed!r}"
            dispatched.extend(lines)
            seq_counter += 1
            s.ring.push(Frame(_jpeg(320, 200, "teal"), 320, 200, s.clock.now() + 0.05, changed=True), seq=seq_counter)
            return [f"{line} (ok)" for line in lines]

        async def spy_reply(call_id: str, name: str, result: dict) -> None:
            tool_replies.append((call_id, name, result))

        s.live_act = stub_live_act  # type: ignore[method-assign]
        agent.backend.send_tool_result = spy_reply  # type: ignore[method-assign]

        # Stub OS helpers cleanly so tests are deterministic and never touch the host clipboard.
        fake_clipboard = {"text": "Copied report draft"}
        fake_windows = [
            {"app": "chrome", "title": "One Piece - Google Chrome", "state": "normal", "rect": [0, 0, 960, 1040]},
            {"app": "code", "title": "simmy - Visual Studio Code", "state": "normal", "rect": [960, 0, 960, 1040]},
        ]
        monkeypatch.setattr(tools_win, "list_open_windows", lambda limit=25: fake_windows[:limit])
        monkeypatch.setattr(
            tools_win,
            "clipboard_read",
            lambda max_chars=4000: tools_win.sanitize_clipboard_text(fake_clipboard["text"], max_chars=max_chars),
        )

        def fake_clip_write(text: str) -> dict:
            fake_clipboard["text"] = text
            return {"ok": True, "length": len(text)}

        monkeypatch.setattr(tools_win, "clipboard_write", fake_clip_write)

        home = tmp_path / "userhome"
        docs = home / "Documents"
        docs.mkdir(parents=True)
        sample_doc = docs / "roadmap.md"
        sample_doc.write_text("# Simmy Roadmap\n- Instant window tiling\n", encoding="utf-8")
        orig_search = tools_win.search_local_files
        orig_read = tools_win.read_local_text_file
        monkeypatch.setattr(
            tools_win,
            "search_local_files",
            lambda query, folder="user", limit=15: orig_search(query, folder, limit, home_dir=home),
        )
        monkeypatch.setattr(
            tools_win,
            "read_local_text_file",
            lambda path, max_chars=4000: orig_read(path, max_chars, allowed_roots=(home,)),
        )
        monkeypatch.setattr(
            tools_win,
            "get_system_info",
            lambda: {
                "ok": True,
                "local_time": "2026-12-20 14:30:00 EST",
                "date": "2026-12-20",
                "weekday": "Sunday",
                "platform": "win32",
                "battery": {"has_battery": True, "percent": 85, "plugged_in": True},
                "memory": {"total_gb": 16.0, "used_gb": 9.2, "free_gb": 6.8, "used_percent": 58},
                "top_processes": [{"name": "chrome.exe", "memory_mb": 1420.5, "processes": 12}],
            },
        )

        async def invoke(call_id: str, name: str, args: dict) -> dict:
            await agent._on_event(LiveEvent("tool_call", call_id=call_id, name=name, args=args))
            await asyncio.gather(*list(agent.tasks))
            assert tool_replies[-1][0] == call_id
            assert tool_replies[-1][1] == name
            return tool_replies[-1][2]

        try:
            # 1) list_open_windows
            r_list = await invoke("w1", "list_open_windows", {})
            assert r_list["ok"] is True and r_list["count"] == 2
            assert r_list["windows"][0]["app"] == "chrome"

            # 2) focus_window
            r_focus = await invoke("w2", "focus_window", {"target": "Visual Studio Code"})
            assert r_focus["ok"] is True
            assert dispatched[-1] == 'focus_win "Visual Studio Code"'

            # 3) arrange_window (default _active + explicit target + invalid layout rejection)
            r_arr1 = await invoke("w3", "arrange_window", {"layout": "left", "target": "Chrome"})
            assert r_arr1["ok"] is True
            assert dispatched[-1] == 'arrange "Chrome" left'

            r_arr2 = await invoke("w4", "arrange_window", {"layout": "maximize"})
            assert r_arr2["ok"] is True
            assert dispatched[-1] == 'arrange "_active" maximize'

            r_arr_bad = await invoke("w5", "arrange_window", {"layout": "diagonal"})
            assert r_arr_bad["ok"] is False

            # 4) open_url (valid https + rejects file:// and javascript:)
            r_url = await invoke("w6", "open_url", {"url": "https://github.com/simmy"})
            assert r_url["ok"] is True
            assert dispatched[-1] == 'url "https://github.com/simmy"'

            assert (await invoke("w7", "open_url", {"url": "file:///C:/Windows/win.ini"}))["ok"] is False
            assert (await invoke("w8", "open_url", {"url": "javascript:alert(1)"}))["ok"] is False

            # 5) web_search across all 5 supported engines
            for idx, (eng, expected_prefix) in enumerate(
                [
                    ("google", 'url "https://www.google.com/search?q=one+piece+1100"'),
                    ("youtube", 'url "https://www.youtube.com/results?search_query=one+piece+1100"'),
                    ("github", 'url "https://github.com/search?q=one+piece+1100"'),
                    ("wikipedia", 'url "https://en.wikipedia.org/w/index.php?search=one+piece+1100"'),
                    ("maps", 'url "https://www.google.com/maps/search/?api=1&query=one+piece+1100"'),
                ],
                1,
            ):
                r_ws = await invoke(f"ws{idx}", "web_search", {"query": "one piece 1100", "engine": eng})
                assert r_ws["ok"] is True
                assert r_ws["engine"] == eng
                assert dispatched[-1] == expected_prefix

            assert (await invoke("ws_bad", "web_search", {"query": "cats", "engine": "bing"}))["ok"] is False

            # 6) media_control
            r_med = await invoke("m1", "media_control", {"action": "play_pause"})
            assert r_med["ok"] is True
            assert dispatched[-1] == "media play_pause"
            assert (await invoke("m_bad", "media_control", {"action": "eject"}))["ok"] is False

            # 7) clipboard_read & clipboard_write
            r_cr = await invoke("c1", "clipboard_read", {})
            assert r_cr["ok"] is True and r_cr["text"] == "Copied report draft"

            r_cw = await invoke("c2", "clipboard_write", {"text": "Polished report draft"})
            assert r_cw["ok"] is True and r_cw["length"] == len("Polished report draft")
            assert fake_clipboard["text"] == "Polished report draft"

            # 8) search_files & read_text_file
            r_sf = await invoke("f1", "search_files", {"query": "roadmap", "folder": "documents"})
            assert r_sf["ok"] is True and r_sf["count"] == 1
            assert r_sf["matches"][0]["name"] == "roadmap.md"

            r_rf = await invoke("f2", "read_text_file", {"path": str(sample_doc)})
            assert r_rf["ok"] is True and "Instant window tiling" in r_rf["content"]

            # 9) system_info
            r_sys = await invoke("s1", "system_info", {})
            assert r_sys["ok"] is True
            assert r_sys["battery"]["percent"] == 85
            assert r_sys["memory"]["used_percent"] == 58
            assert r_sys["top_processes"][0]["name"] == "chrome.exe"

            # 10) Guide mode blocks mutating OS tools (including clipboard_write) but allows read-only tools!
            s.mode = "guide"
            for cid, tname, targs in (
                ("g1", "focus_window", {"target": "Chrome"}),
                ("g2", "arrange_window", {"layout": "left"}),
                ("g3", "open_url", {"url": "https://example.com"}),
                ("g4", "web_search", {"query": "python"}),
                ("g5", "clipboard_write", {"text": "blocked"}),
                ("g6", "media_control", {"action": "mute"}),
            ):
                blocked = await invoke(cid, tname, targs)
                assert blocked["ok"] is False and blocked["mode"] == "guide", (tname, blocked)

            assert (await invoke("g_cr", "clipboard_read", {}))["ok"] is True
            assert (await invoke("g_lw", "list_open_windows", {}))["ok"] is True
            assert (await invoke("g_sf", "search_files", {"query": "roadmap"}))["ok"] is True
            assert (await invoke("g_rf", "read_text_file", {"path": str(sample_doc)}))["ok"] is True
            assert (await invoke("g_si", "system_info", {}))["ok"] is True

            # 11) Dry-run mode reports simulated=True and does not modify clipboard on clipboard_write.
            s.mode = "dry-run"
            r_dry = await invoke("d_cw", "clipboard_write", {"text": "should not overwrite"})
            assert r_dry["ok"] is False and r_dry["simulated"] is True
            assert fake_clipboard["text"] == "Polished report draft"
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# Freehand canvas drawing: drag_path polyline verb, SafetyGate & draw_on_canvas
# ---------------------------------------------------------------------------


def test_drag_path_stroke_parsing_grid_conversion_and_safety_gate():
    from simmy.commands import (
        COORD_VERBS,
        GUIDE_VERBS,
        MAX_STROKE_POINTS,
        MUTATING,
        NORM1000,
        POINTER,
        VERBS,
        LineParser,
        Rejected,
        describe_command,
    )
    from simmy.safety.gate import CHECK_VERBS, SafetyGate
    from simmy.server.dispatch import target as dispatch_target

    assert "drag_path" in VERBS
    assert "drag_path" in MUTATING
    assert "drag_path" in POINTER
    assert "drag_path" in COORD_VERBS
    assert "drag_path" not in GUIDE_VERBS
    assert "drag_path" in CHECK_VERBS

    # Valid multi-point polyline stores points + x1/y1/x2/y2 for dispatch.target() & stale().
    roof_line = "drag_path 200 450 500 180 800 450 200 450"
    cmd = parse_line(roof_line, width=1280, height=720)
    assert isinstance(cmd, Command)
    assert cmd.verb == "drag_path"
    assert cmd.args == {
        "points": [[200, 450], [500, 180], [800, 450], [200, 450]],
        "x1": 200,
        "y1": 450,
        "x2": 200,
        "y2": 450,
    }
    assert cmd.raw == roof_line
    assert "4 points" in describe_command(cmd)

    frame = Frame(_jpeg(1280, 720), 1280, 720, 1.0, meta={"display": 1})
    assert dispatch_target(cmd, frame) == {"x": 200, "y": 450, "display": 1}

    # Maximum 40 points accepted.
    max_coords = " ".join(f"{10 + i * 5} {20 + i * 4}" for i in range(MAX_STROKE_POINTS))
    cmd_max = parse_line(f"drag_path {max_coords}", width=1280, height=720)
    assert isinstance(cmd_max, Command)
    assert len(cmd_max.args["points"]) == MAX_STROKE_POINTS

    # norm1000 grid conversion scales all points and updates x1/y1/x2/y2 + raw.
    lp = LineParser(width=1000, height=500, space=NORM1000)
    (scaled,) = lp.feed("drag_path 100 200 500 500 900 200\n")
    assert isinstance(scaled, Command)
    assert scaled.args["points"] == [[100, 100], [500, 250], [900, 100]]
    assert (scaled.args["x1"], scaled.args["y1"]) == (100, 100)
    assert (scaled.args["x2"], scaled.args["y2"]) == (900, 100)
    assert scaled.raw == "drag_path 100 100 500 250 900 100"

    # Rejects invalid counts, non-numbers, and out-of-bounds points.
    too_many = " ".join(f"{10 + i} {10 + i}" for i in range(MAX_STROKE_POINTS + 1))
    for bad in (
        "drag_path",
        "drag_path 100 200",
        "drag_path 100 200 300",
        "drag_path 100 200 abc 300",
        "drag_path 100 200 1500 200",
        f"drag_path {too_many}",
    ):
        assert isinstance(parse_line(bad, width=1280, height=720), Rejected), bad

    # SafetyGate allows harmless canvas strokes in local gate (even with risky words in context),
    # while confirm_every_action=True still gates them.
    local_gate = SafetyGate(decider=LocalDecider(), platform="windows")
    v_allow = asyncio.run(local_gate.check(cmd, context="erase the old doodle and draw a house"))
    assert v_allow.action == "allow"

    none_gate = SafetyGate(decider=None, platform="windows")
    assert asyncio.run(none_gate.check(cmd)).action == "allow"

    strict_gate = SafetyGate(decider=LocalDecider(), confirm_every_action=True, platform="windows")
    v_strict = asyncio.run(strict_gate.check(cmd))
    assert v_strict.action == "confirm"


def test_live_agent_draw_on_canvas_draws_house_and_blocks_guide_mode():
    from simmy.live.agent import MUTATING_LIVE_TOOLS

    assert "draw_on_canvas" in MUTATING_LIVE_TOOLS
    assert "annotate_or_diagram(" in LIVE_PROMPT and 'op="draw"' in LIVE_PROMPT

    async def run():
        s, _ = _make_ws_session()
        s.ring.push(Frame(_jpeg(1280, 720, "white"), 1280, 720, s.clock.now() + 0.1), seq=2)
        await s.create(
            {
                "mode": "drive",
                "drive_consent": True,
                "modes": ["dry-run", "guide", "drive"],
                "capabilities": ["ax.query"],
                "displays": [],
            }
        )

        ax_elements: list[dict] = []

        async def stub_ax_query():
            return list(ax_elements)

        s.ax_query = stub_ax_query  # type: ignore[method-assign]
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        dispatched: list[str] = []

        async def stub_live_act(lines):
            for line in lines:
                parsed = parse_line(line, width=1280, height=720)
                assert isinstance(parsed, Command), f"invalid stroke line: {line!r} -> {parsed!r}"
                assert parsed.verb == "drag_path"
            dispatched.extend(lines)
            return [f"{line} (ok)" for line in lines]

        s.live_act = stub_live_act  # type: ignore[method-assign]

        # Multi-stroke house: roof triangle + square walls + front door.
        house_strokes = [
            [[200, 450], [500, 180], [800, 450], [200, 450]],  # roof
            [[250, 450], [750, 450], [750, 880], [250, 880], [250, 450]],  # walls
            [[440, 880], [440, 640], [560, 640], [560, 880]],  # door
        ]

        try:
            # 1) Fallback canvas box on 1280x720 frame clears MS Paint top ribbon & bottom status bar.
            res = await agent.tool_draw_on_canvas(strokes=house_strokes, target="MS Paint canvas")
            assert res["ok"] is True
            assert res["strokes_drawn"] == 3
            cx, cy, cw, ch = res["canvas_box"]
            assert (cx, cy, cw, ch) == (int(1280 * 0.18), int(720 * 0.24), int(1280 * 0.64), int(720 * 0.60))
            assert len(dispatched) == 3

            for line in dispatched:
                parsed = parse_line(line, width=1280, height=720)
                assert isinstance(parsed, Command)
                for px, py in parsed.args["points"]:
                    assert 1 <= px <= 1278
                    assert 1 <= py <= 718
                    assert cx <= px <= cx + cw
                    assert cy <= py <= cy + ch

            # 2) Detected large AX canvas element is inset by 8% padding.
            dispatched.clear()
            ax_elements.append({"role": "image", "title": "Paint Canvas", "x": 100, "y": 120, "w": 1000, "h": 500})
            res_ax = await agent.tool_draw_on_canvas(strokes=[[[0, 0], [1000, 1000]]])
            assert res_ax["ok"] is True
            assert res_ax["canvas_box"] == [180, 160, 840, 420]
            assert dispatched == ["drag_path 180 160 1020 580"]

            # 3) Input validation rejects empty, >24 strokes, 1-point stroke, >40-point stroke, and non-numeric coords.
            dispatched.clear()
            assert (await agent.tool_draw_on_canvas(strokes=[]))["ok"] is False
            assert (await agent.tool_draw_on_canvas(strokes=[[[0, 0], [10, 10]]] * 25))["ok"] is False
            assert (await agent.tool_draw_on_canvas(strokes=[[[100, 100]]]))["ok"] is False
            assert (await agent.tool_draw_on_canvas(strokes=[[[i, i] for i in range(41)]]))["ok"] is False
            assert (await agent.tool_draw_on_canvas(strokes=[[[True, 10], [20, 30]]]))["ok"] is False
            assert dispatched == []

            # 4) Guide mode blocks draw_on_canvas cleanly without invoking live_act.
            s.mode = "guide"
            blocked = await agent.tool_draw_on_canvas(strokes=house_strokes)
            assert blocked["ok"] is False
            assert blocked["mode"] == "guide"
            assert dispatched == []
        finally:
            await s.close()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# High-IQ Zero-Cost Upgrades: Persistent Memory, Web Research, Dual-Brain
# ---------------------------------------------------------------------------


def test_tools_win_persistent_memory_roundtrip_secret_blocking_and_prompt_loading(monkeypatch, tmp_path):
    from simmy.live import tools_win
    from simmy.live.agent import (
        MEMORY_SECTION_END,
        MEMORY_SECTION_START,
        build_live_prompt,
    )

    mem_file = tmp_path / "simmy_mem" / "memory.json"
    monkeypatch.setenv("SIMMY_MEMORY_PATH", str(mem_file))
    assert tools_win.memory_path() == mem_file
    assert tools_win.load_memory() == {}

    # 1) Save, reload, update (case-insensitive key replacement), and persist atomically.
    r1 = tools_win.save_memory_fact("preferred_editor", "VS Code")
    assert r1 == {"ok": True, "key": "preferred_editor", "value": "VS Code", "count": 1}
    r2 = tools_win.save_memory_fact("project_dir", "workspace/simmy")
    assert r2 == {"ok": True, "key": "project_dir", "value": "workspace/simmy", "count": 2}
    r1_upd = tools_win.save_memory_fact("Preferred_Editor", "Visual Studio Code")
    assert r1_upd["ok"] is True and r1_upd["count"] == 2
    loaded = tools_win.load_memory()
    assert loaded == {"project_dir": "workspace/simmy", "Preferred_Editor": "Visual Studio Code"}

    # 2) Strictly refuse secrets, API keys, JWTs, passwords, and token keys.
    for bad_key, bad_val in (
        ("gemini_api_key", "not-even-pattern-matching"),
        ("my_password", "hunter2"),
        ("auth_token", "abc123xyz"),
        ("note", FAKE_GEMINI_KEY),
        ("note", "sk-proj-abc1234567890defghijk"),
        ("note", "ghp" + "_1234567890abcdefghij1234567890abcdef"),
        (
            "note",
            ".".join(
                [
                    "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9",
                    "eyJzdWIiOiIxMjM0In0",
                    "SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c",
                ]
            ),
        ),
        ("note", "password=SuperSecretValue99"),
    ):
        denied = tools_win.save_memory_fact(bad_key, bad_val)
        assert denied["ok"] is False, (bad_key, bad_val)
        assert denied.get("blocked") is True, (bad_key, bad_val)

    # Validation: empty or over-limit keys/values rejected cleanly.
    assert tools_win.save_memory_fact("   ", "val")["ok"] is False
    assert tools_win.save_memory_fact("k" * 65, "val")["ok"] is False
    assert tools_win.save_memory_fact("key", "")["ok"] is False
    assert tools_win.save_memory_fact("key", "v" * 301)["ok"] is False

    # 3) Auto-loaded into build_live_prompt inside fenced untrusted section; custom instructions still end the prompt.
    prompt = build_live_prompt("Always answer concisely.", mode="drive")
    assert "[Remembered user preferences & context]" in prompt
    assert MEMORY_SECTION_START in prompt and MEMORY_SECTION_END in prompt
    assert "- Preferred_Editor: Visual Studio Code" in prompt
    assert "- project_dir: workspace/simmy" in prompt
    assert prompt.endswith(CUSTOM_INSTRUCTIONS_END)

    # 4) UTF-8 BOM and corrupt JSON handled gracefully without throwing.
    mem_file.write_bytes(b'\xef\xbb\xbf{"tone": "concise", "api_key": "should-skip"}\n')
    bom_loaded = tools_win.load_memory()
    assert bom_loaded == {"tone": "concise"}

    mem_file.write_text("{corrupt json", encoding="utf-8")
    assert tools_win.load_memory() == {}

    # 5) 40-entry cap evicts oldest entry, format_memory_block stays <= 1200 chars, forget & clear work cleanly.
    for i in range(45):
        res = tools_win.save_memory_fact(f"fact_{i:02d}", f"value number {i:02d} " + ("x" * 30))
        assert res["ok"] is True
    capped = tools_win.load_memory()
    assert len(capped) == 40
    assert "fact_00" not in capped and "fact_44" in capped
    block = tools_win.format_memory_block(capped)
    assert len(block) <= 1200

    f_one = tools_win.forget_memory_fact("fact_44")
    assert f_one["ok"] is True and f_one["removed"] is True and f_one["count"] == 39
    assert "fact_44" not in tools_win.load_memory()

    f_all = tools_win.forget_memory_fact("*")
    assert f_all["ok"] is True and f_all["cleared"] is True and f_all["count"] == 0
    assert tools_win.load_memory() == {}


def test_tools_win_web_research_ssrf_blocking_html_stripping_and_search():
    import httpx
    from simmy.live import tools_win

    async def run():
        # 1) SSRF / private / loopback / metadata / embedded credentials / non-HTTP schemes strictly blocked.
        called_urls: list[str] = []

        def guard_handler(request: httpx.Request) -> httpx.Response:
            called_urls.append(str(request.url))
            if str(request.url) == "https://public.example.com/redir":
                return httpx.Response(302, headers={"Location": "http://127.0.0.1:9000/secret"})
            return httpx.Response(200, text="unexpected")

        guard_transport = httpx.MockTransport(guard_handler)

        for blocked_url in (
            "http://localhost:8080/status",
            "http://127.0.0.1/admin",
            "http://10.0.0.5/internal",
            "http://192.168.1.1/router",
            "http://169.254.169.254/latest/meta-data/",
            "http://[::1]:8000/",
            "file:///C:/Windows/win.ini",
            "javascript:alert(1)",
            "https://user:pass" + "@" + "example.com/private",
        ):
            res = await tools_win.web_research(blocked_url, transport=guard_transport)
            assert res["ok"] is False, blocked_url
            assert res.get("blocked") is True, (blocked_url, res)

        assert called_urls == []

        # Redirect to loopback is also blocked by request hook!
        redir_res = await tools_win.web_research("https://public.example.com/redir", transport=guard_transport)
        assert redir_res["ok"] is False
        assert redir_res.get("blocked") is True

        # 2) Public HTML page reader strips script/style/noscript/svg and collapses whitespace.
        sample_html = """<!doctype html>
        <html>
          <head>
            <title>  Simmy   Docs &amp; Guide </title>
            <style>body { color: red; }</style>
            <script>const secret = "ignore_me";</script>
          </head>
          <body>
            <noscript>Enable JavaScript</noscript>
            <svg><text>SVG_NOISE</text></svg>
            <h1>Welcome to Simmy</h1>
            <p>Fast   desktop   <b>intelligence</b>   with zero   extra cost.</p>
          </body>
        </html>"""

        def page_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                headers={"Content-Type": "text/html; charset=utf-8"},
                text=sample_html,
            )

        page_res = await tools_win.web_research(
            "https://docs.example.com/guide",
            max_chars=500,
            transport=httpx.MockTransport(page_handler),
        )
        assert page_res["ok"] is True
        assert page_res["mode"] == "page"
        assert page_res["url"] == "https://docs.example.com/guide"
        assert page_res["title"] == "Simmy Docs & Guide"
        assert "Welcome to Simmy" in page_res["text"]
        assert "Fast desktop intelligence with zero extra cost." in page_res["text"]
        for stripped in ("ignore_me", "color: red", "Enable JavaScript", "SVG_NOISE"):
            assert stripped not in page_res["text"]

        # 3) Live search query parses DuckDuckGo Lite + Instant Answer JSON cleanly (max 6 results).
        ddg_lite_html = """<html><body><table>
          <tr><td><a class="result-link" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fdocs.python.org%2F3%2F">Python 3 Docs</a></td></tr>
          <tr><td class="result-snippet">Official Python 3 documentation and tutorials.</td></tr>
          <tr><td><a class="result-link" href="https://duckduckgo.com/y.js?ad=1">Sponsored Ad</a></td></tr>
          <tr><td><a class="result-link" href="https://peps.python.org/pep-0008/">PEP 8 Style Guide</a></td></tr>
          <tr><td class="result-snippet">Coding conventions for Python code.</td></tr>
        </table></body></html>"""
        ddg_instant_json = {
            "Heading": "Python (programming language)",
            "AbstractText": "Python is a high-level, general-purpose programming language.",
            "AbstractURL": "https://en.wikipedia.org/wiki/Python_(programming_language)",
            "RelatedTopics": [
                {"Text": "CPython - Reference implementation", "FirstURL": "https://en.wikipedia.org/wiki/CPython"},
            ],
        }

        def search_handler(request: httpx.Request) -> httpx.Response:
            host = request.url.host
            if host == "lite.duckduckgo.com":
                return httpx.Response(200, headers={"Content-Type": "text/html"}, text=ddg_lite_html)
            if host == "api.duckduckgo.com":
                return httpx.Response(200, json=ddg_instant_json)
            return httpx.Response(404)

        search_res = await tools_win.web_research(
            "python docs",
            transport=httpx.MockTransport(search_handler),
        )
        assert search_res["ok"] is True
        assert search_res["mode"] == "search"
        assert search_res["query"] == "python docs"
        assert "high-level, general-purpose" in search_res["summary"]
        urls = [r["url"] for r in search_res["results"]]
        assert "https://docs.python.org/3/" in urls
        assert "https://peps.python.org/pep-0008/" in urls
        assert all("y.js" not in u for u in urls)
        assert len(search_res["results"]) <= 6
        assert search_res["results"][0]["title"] == "Python 3 Docs"
        assert "Official Python 3 documentation" in search_res["results"][0]["snippet"]

        # 4) Network errors handled cleanly without raising.
        def failing_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline")

        err_res = await tools_win.web_research("python docs", transport=httpx.MockTransport(failing_handler))
        assert err_res["ok"] is False
        assert err_res["mode"] == "search"
        assert err_res["error"]

    asyncio.run(run())


def test_tools_win_deep_reason_gemini_endpoint_fallback_and_429_stop():
    import httpx
    from simmy.live import tools_win

    official_base = "https://generativelanguage.googleapis.com/v1beta"

    async def run():
        # 1) Non-Gemini endpoint is strictly refused before any HTTP request is made.
        http_calls: list[str] = []

        def spy_transport(handler):
            def _wrapped(request: httpx.Request) -> httpx.Response:
                http_calls.append(str(request.url))
                return handler(request)

            return httpx.MockTransport(_wrapped)

        for bad_base in (
            "https://openrouter.ai/api/v1",
            "http://generativelanguage.googleapis.com/v1beta",
            "https://proxy.example.com/v1beta",
        ):
            blocked = await tools_win.deep_reason_gemini(
                "Explain this traceback",
                api_key=FAKE_GEMINI_KEY,
                base_url=bad_base,
                transport=spy_transport(lambda r: httpx.Response(200)),
            )
            assert blocked["ok"] is False
            assert blocked.get("blocked") is True
            assert http_calls == []

        # 2) Primary model 503 -> clean fallback to gemini-3.5-flash-lite, stripping thought parts & sending inlineData.
        seen_payloads: list[dict] = []
        seen_headers: list[dict] = []

        def fallback_handler(request: httpx.Request) -> httpx.Response:
            seen_headers.append(dict(request.headers))
            seen_payloads.append(json.loads(request.content.decode("utf-8")))
            if "gemini-3.8-flash:generateContent" in str(request.url):
                return httpx.Response(
                    503, json={"error": {"code": 503, "status": "UNAVAILABLE", "message": "Overloaded"}}
                )
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {"thought": True, "text": "internal scratchpad"},
                                    {"text": "Fix line 42 by awaiting the coroutine."},
                                ]
                            }
                        }
                    ]
                },
            )

        res_fb = await tools_win.deep_reason_gemini(
            "Why does this test fail?",
            api_key=FAKE_GEMINI_KEY,
            base_url=official_base,
            image_jpeg=_jpeg(160, 100),
            screen_context='Active window: VS Code | Controls: tab "test_app.py"',
            transport=spy_transport(fallback_handler),
        )
        assert res_fb == {
            "ok": True,
            "model": "gemini-3.5-flash-lite",
            "answer": "Fix line 42 by awaiting the coroutine.",
        }
        assert len(http_calls) == 2
        assert seen_headers[0]["x-goog-api-key"] == FAKE_GEMINI_KEY
        first_parts = seen_payloads[0]["contents"][0]["parts"]
        assert first_parts[0]["inlineData"]["mimeType"] == "image/jpeg"
        assert "[Screen context]" in first_parts[1]["text"]
        assert "VS Code" in first_parts[1]["text"]
        assert seen_payloads[0]["generationConfig"]["maxOutputTokens"] == 1024

        # 3) Timeout on primary model also falls back cleanly to gemini-3.5-flash-lite.
        http_calls.clear()

        def timeout_then_ok(request: httpx.Request) -> httpx.Response:
            if "gemini-3.8-flash:generateContent" in str(request.url):
                raise httpx.ReadTimeout("timed out")
            return httpx.Response(
                200,
                json={"candidates": [{"content": {"parts": [{"text": "Recovered on flash-lite."}]}}]},
            )

        res_to = await tools_win.deep_reason_gemini(
            "Summarize this table",
            api_key=FAKE_GEMINI_KEY,
            base_url=official_base,
            transport=spy_transport(timeout_then_ok),
        )
        assert res_to == {"ok": True, "model": "gemini-3.5-flash-lite", "answer": "Recovered on flash-lite."}
        assert len(http_calls) == 2

        # 4) HTTP 429 / RESOURCE_EXHAUSTED stops IMMEDIATELY without calling fallback model!
        http_calls.clear()

        def rate_limit_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                429,
                json={
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": f"Quota hit for {FAKE_GEMINI_KEY}",
                    }
                },
            )

        res_429 = await tools_win.deep_reason_gemini(
            "Debug this",
            api_key=FAKE_GEMINI_KEY,
            base_url=official_base,
            transport=spy_transport(rate_limit_handler),
        )
        assert res_429 == {
            "ok": False,
            "rate_limited": True,
            "error": "Google Gemini Free Tier rate limit reached (HTTP 429). Wait and retry.",
        }
        assert len(http_calls) == 1  # Stopped immediately on primary 429!
        assert FAKE_GEMINI_KEY not in res_429["error"]

    asyncio.run(run())


def test_live_agent_deep_reason_web_research_and_memory_tools_and_guide_mode(monkeypatch, tmp_path):
    from simmy.live import tools_win
    from simmy.live.agent import MUTATING_LIVE_TOOLS

    for tool_name in ("deep_reason", "web_research", "remember_fact", "forget_fact", "memory"):
        assert tool_name not in MUTATING_LIVE_TOOLS
    for prompt_tool in ("deep_reason", "web_research", "memory"):
        assert f"{prompt_tool}(" in LIVE_PROMPT

    mem_file = tmp_path / "agent_memory.json"
    monkeypatch.setenv("SIMMY_MEMORY_PATH", str(mem_file))
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)

    async def run():
        s, _ = _make_ws_session()
        await s.create(
            {
                "mode": "guide",
                "modes": ["dry-run", "guide", "drive"],
                "capabilities": ["ax.query"],
                "displays": [],
            }
        )

        async def stub_ax_query():
            s.ax_app = "Visual Studio Code"
            return [
                {"role": "tab", "title": "main.py", "x": 10, "y": 4, "w": 120, "h": 24},
                {
                    "role": "text",
                    "title": "TypeError: NoneType is not subscriptable",
                    "x": 20,
                    "y": 80,
                    "w": 260,
                    "h": 24,
                },
            ]

        s.ax_query = stub_ax_query  # type: ignore[method-assign]
        await s.live_start("fake:fixture")
        agent: LiveAgent = s.live
        for task in agent.loops:
            task.cancel()
        await asyncio.gather(*agent.loops, return_exceptions=True)
        agent.loops.clear()

        tool_replies: list[tuple[str, str, dict]] = []

        async def spy_reply(call_id: str, name: str, result: dict) -> None:
            tool_replies.append((call_id, name, result))

        agent.backend.send_tool_result = spy_reply  # type: ignore[method-assign]

        captured_deep_calls: list[dict] = []

        async def fake_deep_reason(
            question: str,
            *,
            api_key: str,
            base_url: str,
            image_jpeg: bytes | None = None,
            screen_context: str = "",
            models=("gemini-3.8-flash", "gemini-3.5-flash-lite"),
        ) -> dict:
            captured_deep_calls.append(
                {
                    "question": question,
                    "api_key": api_key,
                    "base_url": base_url,
                    "has_image": bool(image_jpeg),
                    "screen_context": screen_context,
                }
            )
            return {"ok": True, "model": "gemini-3.8-flash", "answer": "Check that `data` is not None before indexing."}

        async def fake_web_research(query_or_url: str, max_chars: int = 4500) -> dict:
            return {
                "ok": True,
                "mode": "search",
                "query": query_or_url,
                "results": [{"title": "Example", "url": "https://example.com", "snippet": "Clean result"}],
                "summary": "Clean result",
            }

        monkeypatch.setattr(tools_win, "deep_reason_gemini", fake_deep_reason)
        monkeypatch.setattr(tools_win, "web_research", fake_web_research)

        async def invoke(call_id: str, name: str, args: dict) -> dict:
            await agent._on_event(LiveEvent("tool_call", call_id=call_id, name=name, args=args))
            await asyncio.gather(*list(agent.tasks))
            assert tool_replies[-1][0] == call_id
            assert tool_replies[-1][1] == name
            return tool_replies[-1][2]

        try:
            # All 4 high-IQ tools work cleanly even in Guide mode!
            r_deep = await invoke("d1", "deep_reason", {"question": "Explain the TypeError on screen"})
            assert r_deep["ok"] is True
            assert r_deep["model"] == "gemini-3.8-flash"
            assert len(captured_deep_calls) == 1
            assert captured_deep_calls[0]["has_image"] is True
            assert captured_deep_calls[0]["api_key"] == FAKE_GEMINI_KEY
            assert "Visual Studio Code" in captured_deep_calls[0]["screen_context"]
            assert "TypeError: NoneType is not subscriptable" in captured_deep_calls[0]["screen_context"]

            # include_screen=False skips attaching image and screen context.
            r_deep_no_scr = await invoke(
                "d2", "deep_reason", {"question": "Write a haiku about async Python", "include_screen": False}
            )
            assert r_deep_no_scr["ok"] is True
            assert captured_deep_calls[1]["has_image"] is False
            assert captured_deep_calls[1]["screen_context"] == ""

            # web_research works in Guide mode.
            r_web = await invoke("w1", "web_research", {"query_or_url": "pytest async fixtures"})
            assert r_web["ok"] is True and r_web["mode"] == "search"

            # remember_fact & forget_fact work in Guide mode and refresh agent.system_prompt.
            r_rem = await invoke("m1", "remember_fact", {"key": "favorite_shell", "value": "PowerShell"})
            assert r_rem["ok"] is True and r_rem["count"] == 1
            assert "- favorite_shell: PowerShell" in agent.system_prompt

            r_fgt = await invoke("m2", "forget_fact", {"key": "favorite_shell"})
            assert r_fgt["ok"] is True and r_fgt["removed"] is True and r_fgt["count"] == 0
            assert "favorite_shell" not in agent.system_prompt
        finally:
            await s.close()

    asyncio.run(run())
