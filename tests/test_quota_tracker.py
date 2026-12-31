"""Offline tests for QuotaTracker, Gemini 3/4 thought_signature preservation,
and TrackAExecutor deep_solve + Free Tier cascade failover.

All HTTP traffic is mocked with httpx.MockTransport; zero network calls or
real API keys are used.
"""

from __future__ import annotations

import asyncio
import json
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfoNotFoundError

import httpx
import pytest

from simmy import quota_tracker as qt_mod
from simmy import win_cred
from simmy.brain.dual_track import TrackAExecutor
from simmy.config import Config
from simmy.providers import _http
from simmy.providers.base import Frame, Message, ToolSpec
from simmy.providers.gemini import (
    SKIP_THOUGHT_SIGNATURE_VALIDATOR,
    GeminiProvider,
    build_model_tool_turn,
    build_payload,
    inject_skip_thought_signature_validator,
    preserve_thought_signatures,
)
from simmy.quota_tracker import FREE_TIER_RPD_HINTS, QuotaTracker, pacific_day_key

FAKE_KEY = "AIza" + "T" * 35
FRAME = Frame(b"\xff\xd8\xff\xd9", 640, 480, 0.0)


class _MutableClock:
    def __init__(self, current: datetime) -> None:
        self.current = current

    def __call__(self) -> datetime:
        return self.current


def _sse_response(events: list[dict]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"})


@contextmanager
def _mock_provider_http(monkeypatch: pytest.MonkeyPatch, handler):
    orig = dict(_http._clients)
    _http._clients.clear()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(_http, "client", lambda base_url="": mock_client)
    try:
        yield mock_client
    finally:
        asyncio.run(mock_client.aclose())
        _http._clients.clear()
        _http._clients.update(orig)


# ---------------------------------------------------------------------------
# 1. pacific_day_key & QuotaTracker tests
# ---------------------------------------------------------------------------


def test_pacific_day_key_rollover_across_midnight_pt_and_fallback(monkeypatch: pytest.MonkeyPatch):
    # Winter date (PST = UTC-8): 07:59:59 UTC is 23:59:59 PT on Jan 14;
    # 08:00:00 UTC is 00:00:00 PT on Jan 15.
    before_midnight_utc = datetime(2026, 1, 15, 7, 59, 59, tzinfo=timezone.utc)
    at_midnight_utc = datetime(2026, 1, 15, 8, 0, 0, tzinfo=timezone.utc)
    assert pacific_day_key(before_midnight_utc) == "2026-01-14"
    assert pacific_day_key(at_midnight_utc) == "2026-01-15"

    # Naive datetime is treated as UTC.
    assert pacific_day_key(datetime(2026, 1, 15, 7, 59, 59)) == "2026-01-14"
    assert pacific_day_key(datetime(2026, 1, 15, 8, 0, 0)) == "2026-01-15"

    # Explicit ZoneInfoNotFoundError fallback (minimal Windows Python without tzdata).
    def _missing_tz(_name: str):
        raise ZoneInfoNotFoundError("tzdata absent")

    monkeypatch.setattr(qt_mod, "ZoneInfo", _missing_tz)
    assert pacific_day_key(before_midnight_utc) == "2026-01-14"
    assert pacific_day_key(at_midnight_utc) == "2026-01-15"

    # When ZoneInfo returns PDT (UTC-7), midnight rollover happens at 07:00 UTC.
    pdt_tz = timezone(timedelta(hours=-7), name="PDT")
    monkeypatch.setattr(qt_mod, "ZoneInfo", lambda _name: pdt_tz)
    assert pacific_day_key(datetime(2026, 7, 15, 6, 59, 59, tzinfo=timezone.utc)) == "2026-07-14"
    assert pacific_day_key(datetime(2026, 7, 15, 7, 0, 0, tzinfo=timezone.utc)) == "2026-07-15"


def test_free_tier_rpd_hints_and_default_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    assert FREE_TIER_RPD_HINTS == {
        "gemini-3.5-flash-lite": 500,
        "gemini-3.1-flash-lite": 500,
        "gemini-3.8-flash": 20,
        "gemini-3.8-live": 20,
        "gemini-4-live": 20,
    }

    # Uses win_cred.config_dir() if available, else win_cred.roaming_dir().
    monkeypatch.setattr(win_cred, "roaming_dir", lambda: tmp_path / "roaming")
    t_roaming = QuotaTracker()
    assert t_roaming.path == tmp_path / "roaming" / "quota_usage.json"

    monkeypatch.setattr(win_cred, "config_dir", lambda: tmp_path / "cfg", raising=False)
    t_cfg = QuotaTracker()
    assert t_cfg.path == tmp_path / "cfg" / "quota_usage.json"


def test_quota_tracker_persistence_reload_rate_limited_and_summary(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 18, 0, 0, tzinfo=timezone.utc))
    path = tmp_path / "quota_usage.json"
    tracker = QuotaTracker(path, clock=clock)

    assert tracker.count_for("gemini-3.5-flash-lite") == 0
    assert tracker.record_call("gemini-3.5-flash-lite") == 1
    assert tracker.record_call("gemini:gemini-3.5-flash-lite") == 2
    assert tracker.record_call("models/gemini-3.5-flash-lite", rate_limited=True) == 3
    assert tracker.record_call("gemini-3.8-flash") == 1
    assert tracker.record_call("gemini-3.6-flash", rate_limited=True) == 1

    # Persisted JSON stores only {day, counts, rate_limited} without secrets/prompts.
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert set(raw.keys()) == {"day", "counts", "rate_limited"}
    assert raw["day"] == "2026-01-15"
    assert raw["counts"] == {
        "gemini-3.5-flash-lite": 3,
        "gemini-3.8-flash": 1,
        "gemini-3.6-flash": 1,
    }
    assert raw["rate_limited"] == {
        "gemini-3.5-flash-lite": 1,
        "gemini-3.6-flash": 1,
    }

    # Reload from disk into a fresh QuotaTracker on the same Pacific day.
    reloaded = QuotaTracker(path, clock=clock)
    assert reloaded.count_for("gemini-3.5-flash-lite") == 3
    assert reloaded.rate_limited_for("gemini-3.5-flash-lite") == 1
    assert reloaded.count_for("gemini-3.8-flash") == 1
    assert reloaded.count_for("gemini-3.6-flash") == 1

    summary = reloaded.summary()
    assert summary["day"] == "2026-01-15"
    assert summary["total_used"] == 5
    assert summary["models"]["gemini-3.5-flash-lite"] == {
        "used": 3,
        "limit_hint": 500,
        "rate_limited": 1,
    }
    assert summary["models"]["gemini-3.8-flash"] == {
        "used": 1,
        "limit_hint": 20,
        "rate_limited": 0,
    }
    assert summary["models"]["gemini-3.1-flash-lite"] == {
        "used": 0,
        "limit_hint": 500,
        "rate_limited": 0,
    }
    assert summary["models"]["gemini-3.6-flash"] == {
        "used": 1,
        "limit_hint": None,
        "rate_limited": 1,
    }

    # Corrupted file recovers cleanly without crashing.
    bad_path = tmp_path / "corrupt.json"
    bad_path.write_text("{not-valid-json", encoding="utf-8")
    recovered = QuotaTracker(bad_path, clock=clock)
    assert recovered.summary()["total_used"] == 0


def test_quota_tracker_day_rollover_resets_counts(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 7, 59, 0, tzinfo=timezone.utc))  # 2026-01-14 PT
    path = tmp_path / "quota_usage.json"
    tracker = QuotaTracker(path, clock=clock)

    tracker.record_call("gemini-3.5-flash-lite")
    tracker.record_call("gemini-3.5-flash-lite", rate_limited=True)
    assert tracker.day == "2026-01-14"
    assert tracker.count_for("gemini-3.5-flash-lite") == 2
    assert tracker.rate_limited_for("gemini-3.5-flash-lite") == 1

    # Advance past midnight Pacific (08:00:05 UTC = 00:00:05 PST on 2026-01-15).
    clock.current = datetime(2026, 1, 15, 8, 0, 5, tzinfo=timezone.utc)
    assert tracker.day == "2026-01-15"
    assert tracker.count_for("gemini-3.5-flash-lite") == 0
    assert tracker.rate_limited_for("gemini-3.5-flash-lite") == 0
    s_new = tracker.summary()
    assert s_new["day"] == "2026-01-15"
    assert s_new["total_used"] == 0
    assert s_new["models"]["gemini-3.5-flash-lite"]["rate_limited"] == 0

    # Reloading stale file on the new day also starts clean at 0.
    fresh = QuotaTracker(path, clock=clock)
    assert fresh.count_for("gemini-3.5-flash-lite") == 0
    assert fresh.record_call("gemini-3.5-flash-lite") == 1
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert persisted["day"] == "2026-01-15"
    assert persisted["counts"] == {"gemini-3.5-flash-lite": 1}
    assert persisted["rate_limited"] == {}


def test_quota_tracker_thread_safety(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 16, 0, 0, tzinfo=timezone.utc))
    path = tmp_path / "threaded_quota.json"
    tracker = QuotaTracker(path, clock=clock)
    errors: list[BaseException] = []

    def _worker(worker_id: int) -> None:
        try:
            for i in range(25):
                tracker.record_call("gemini-3.5-flash-lite", rate_limited=(i % 5 == 0))
                if worker_id % 2 == 0 and i == 0:
                    tracker.record_call("gemini-3.8-flash")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(wid,)) for wid in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    assert tracker.count_for("gemini-3.5-flash-lite") == 200
    assert tracker.rate_limited_for("gemini-3.5-flash-lite") == 40
    assert tracker.count_for("gemini-3.8-flash") == 4
    assert tracker.summary()["total_used"] == 204

    # Disk JSON is clean and no temp files linger.
    assert list(tmp_path.glob("*.tmp")) == []
    reloaded = QuotaTracker(path, clock=clock)
    assert reloaded.count_for("gemini-3.5-flash-lite") == 200
    assert reloaded.rate_limited_for("gemini-3.5-flash-lite") == 40
    assert reloaded.count_for("gemini-3.8-flash") == 4


# ---------------------------------------------------------------------------
# 2. GeminiProvider thought_signature preservation & skip validator tests
# ---------------------------------------------------------------------------


def test_preserve_thought_signatures_and_skip_validator_helpers():
    # Base64url characters (-, _) and standard base64 (+, /, =) must survive untouched.
    raw_sig_a = "CiQBj-9_abcXYZ-0123_4567+/=="
    raw_sig_b = "Snake-Case_Thought-Sig_9876543210-_"

    parts = [
        {
            "functionCall": {"name": "click_element", "args": {"target": "Submit"}},
            "thoughtSignature": raw_sig_a,
        },
        {
            "function_call": {"name": "read_text", "args": {"selector": "#price"}},
            "thought_signature": raw_sig_b,
        },
        {
            "functionCall": {"name": "wait", "args": {"ms": 200}},
        },
    ]

    preserved = preserve_thought_signatures(parts)
    assert preserved[0]["thoughtSignature"] == raw_sig_a
    assert preserved[1]["functionCall"] == {"name": "read_text", "args": {"selector": "#price"}}
    assert preserved[1]["thoughtSignature"] == raw_sig_b
    assert "thought_signature" not in preserved[1]
    assert "function_call" not in preserved[1]
    assert "thoughtSignature" not in preserved[2]

    # With skip_missing=True, only missing functionCall parts receive the skip sentinel.
    preserved_skip = preserve_thought_signatures(parts, skip_missing=True)
    assert preserved_skip[0]["thoughtSignature"] == raw_sig_a
    assert preserved_skip[1]["thoughtSignature"] == raw_sig_b
    assert preserved_skip[2]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR

    # Cross-model switch helper: force=False fills missing; force=True replaces all model FC sigs.
    contents = [
        {"role": "user", "parts": [{"text": "Open settings"}]},
        {"role": "assistant", "parts": preserved},
        {"role": "user", "parts": [{"functionResponse": {"name": "click_element", "response": {"ok": True}}}]},
    ]
    filled = inject_skip_thought_signature_validator(contents, force=False)
    assert filled[1]["role"] == "model"
    assert filled[1]["parts"][0]["thoughtSignature"] == raw_sig_a
    assert filled[1]["parts"][2]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert "thoughtSignature" not in filled[2]["parts"][0]

    switched = inject_skip_thought_signature_validator(contents, force=True)
    assert switched[1]["role"] == "model"
    for p in switched[1]["parts"]:
        assert p["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    # Original input is never mutated.
    assert contents[1]["role"] == "assistant"
    assert "thoughtSignature" not in contents[1]["parts"][2]


def test_gemini_provider_stream_preserves_thought_signature_and_replays_tool_turns(monkeypatch: pytest.MonkeyPatch):
    raw_sig = "CiQBj-9_stream-base64url_sig-42=="
    captured_payloads: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_payloads.append(json.loads(req.content))
        if len(captured_payloads) == 1:
            return _sse_response(
                [
                    {
                        "candidates": [
                            {
                                "content": {
                                    "parts": [
                                        {"text": "hidden thought", "thought": True},
                                        {
                                            "functionCall": {"name": "click_element", "args": {"target": "Next"}},
                                            "thoughtSignature": raw_sig,
                                        },
                                    ]
                                }
                            }
                        ]
                    }
                ]
            )
        return _sse_response([{"candidates": [{"content": {"parts": [{"text": "Clicked Next."}]}}]}])

    provider = GeminiProvider(
        "gemini-3.5-flash-lite",
        FAKE_KEY,
        Config().base_url("gemini"),
    )

    async def _run():
        msgs = [Message("system", "Act safely."), Message("user", "Click Next")]
        turn1 = [c async for c in provider.stream(msgs, images=(FRAME,), tools=[ToolSpec("click_element", "Click")])]
        assert turn1 == []
        assert provider.last_thought_signatures == [raw_sig]
        assert provider.last_tool_calls == [
            {
                "name": "click_element",
                "args": {"target": "Next"},
                "thoughtSignature": raw_sig,
            }
        ]
        assert provider.last_model_parts[0]["thoughtSignature"] == raw_sig

        # Replay on same model: raw thoughtSignature survives verbatim.
        replay_turn = provider.replay_tool_turn(switch_model=False)
        assert replay_turn["role"] == "model"
        assert replay_turn["parts"][0]["thoughtSignature"] == raw_sig

        fn_resp_turn = {
            "role": "user",
            "parts": [{"functionResponse": {"name": "click_element", "response": {"ok": True}}}],
        }
        turn2 = [c async for c in provider.stream(msgs, extra_contents=[replay_turn, fn_resp_turn])]
        assert turn2 == ["Clicked Next."]

        # Switching models mid-loop injects skip_thought_signature_validator.
        switch_turn = build_model_tool_turn(
            [{"name": "click_element", "args": {"target": "Next"}, "thoughtSignature": raw_sig}]
        )
        switched_payload = build_payload(
            msgs,
            (),
            max_tokens=200,
            thinking=None,
            extra_contents=inject_skip_thought_signature_validator([switch_turn, fn_resp_turn], force=True),
        )
        return switched_payload

    with _mock_provider_http(monkeypatch, handler):
        switched_payload = asyncio.run(_run())

    # Second HTTP request re-attached the exact base64url thoughtSignature.
    replayed_model_turn = captured_payloads[1]["contents"][1]
    assert replayed_model_turn["role"] == "model"
    assert replayed_model_turn["parts"][0]["thoughtSignature"] == raw_sig
    assert replayed_model_turn["parts"][0]["functionCall"] == {
        "name": "click_element",
        "args": {"target": "Next"},
    }

    # Cross-model switched payload uses skip_thought_signature_validator.
    assert switched_payload["contents"][1]["parts"][0]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR


# ---------------------------------------------------------------------------
# 3. TrackAExecutor deep_solve, 429 cascade failover & QuotaTracker tests
# ---------------------------------------------------------------------------


def test_track_a_executor_deep_solve_routing_and_model_policy():
    seen_paths: list[str] = []
    seen_thinking: list[object] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        body = json.loads(req.content)
        seen_thinking.append(body["generationConfig"].get("thinkingConfig"))
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Solved."}]}}]},
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
            )
            r_fast = await exe.run("Quick question")
            r_deep = await exe.run("Complex multi-step proof", deep_solve=True)
            r_after = await exe.run("Another quick question")

            # Constructor deep_solve=True defaults run() to gemini-3.8-flash, overridable per turn.
            exe_deep = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                deep_solve=True,
            )
            r_ctor_deep = await exe_deep.run("Hard task")
            r_ctor_override = await exe_deep.run("Simple task", deep_solve=False)
            return r_fast, r_deep, r_after, r_ctor_deep, r_ctor_override

    r_fast, r_deep, r_after, r_ctor_deep, r_ctor_override = asyncio.run(_run())

    assert r_fast.ok and r_fast.model == "gemini-3.5-flash-lite"
    assert r_deep.ok and r_deep.model == "gemini-3.8-flash"
    assert r_after.ok and r_after.model == "gemini-3.5-flash-lite"
    assert r_ctor_deep.ok and r_ctor_deep.model == "gemini-3.8-flash"
    assert r_ctor_override.ok and r_ctor_override.model == "gemini-3.5-flash-lite"

    assert seen_paths == [
        "/v1beta/models/gemini-3.5-flash-lite:generateContent",
        "/v1beta/models/gemini-3.8-flash:generateContent",
        "/v1beta/models/gemini-3.5-flash-lite:generateContent",
        "/v1beta/models/gemini-3.8-flash:generateContent",
        "/v1beta/models/gemini-3.5-flash-lite:generateContent",
    ]
    assert seen_thinking == [
        {"thinkingLevel": "minimal"},
        {"thinkingLevel": "low"},
        {"thinkingLevel": "minimal"},
        {"thinkingLevel": "low"},
        {"thinkingLevel": "minimal"},
    ]

    # PERMITTED_GEMINI_PLANNER_MODELS remains strictly enforced even when deep_solve=True.
    with pytest.raises(ValueError, match="PERMITTED_GEMINI_PLANNER_MODELS"):
        TrackAExecutor(api_key=FAKE_KEY, model="gpt-4o", deep_solve=True)


def test_track_a_executor_429_cascade_failover_and_quota_tracker(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 20, 0, 0, tzinfo=timezone.utc))
    tracker = QuotaTracker(tmp_path / "quota.json", clock=clock)
    seen_models: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model_seg = req.url.path.split("/models/")[1].split(":")[0]
        seen_models.append(model_seg)
        if model_seg == "gemini-3.5-flash-lite":
            return httpx.Response(
                429,
                headers={"Retry-After": "15"},
                json={"error": {"status": "RESOURCE_EXHAUSTED", "message": "Free tier limit hit"}},
            )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Recovered on fallback."}]}}]},
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                quota_tracker=tracker,
                enable_cascade=True,
            )
            return await exe.run("Summarize screen")

    res = asyncio.run(_run())

    assert res.ok is True
    assert res.model == "gemini-3.1-flash-lite"
    assert res.text == "Recovered on fallback."
    assert seen_models == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]

    # QuotaTracker recorded both the 429 on primary and the 200 on fallback.
    summary = tracker.summary()
    assert summary["day"] == "2026-01-15"
    assert summary["total_used"] == 2
    assert summary["models"]["gemini-3.5-flash-lite"]["used"] == 1
    assert summary["models"]["gemini-3.5-flash-lite"]["rate_limited"] == 1
    assert summary["models"]["gemini-3.1-flash-lite"]["used"] == 1
    assert summary["models"]["gemini-3.1-flash-lite"]["rate_limited"] == 0


def test_track_a_deep_solve_cascade_adapts_thinking_and_thought_signatures(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 21, 0, 0, tzinfo=timezone.utc))
    tracker = QuotaTracker(tmp_path / "quota_deep.json", clock=clock)
    raw_sig = "CiQBj-9_deep-solve-sig_ABC-_"
    requests_seen: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model_seg = req.url.path.split("/models/")[1].split(":")[0]
        body = json.loads(req.content)
        requests_seen.append((model_seg, body))
        if model_seg == "gemini-3.8-flash":
            return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})
        if model_seg == "gemini-3.5-flash-lite":
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        return httpx.Response(
            200,
            json={
                "candidates": [
                    {
                        "content": {
                            "parts": [
                                {
                                    "functionCall": {"name": "click_element", "args": {"target": "Save"}},
                                    "thoughtSignature": "CiQBj-9_returned-sig_XYZ-_",
                                }
                            ]
                        }
                    }
                ]
            },
        )

    extra_contents = [
        {
            "role": "model",
            "parts": [
                {
                    "functionCall": {"name": "inspect", "args": {"target": "Menu"}},
                    "thoughtSignature": raw_sig,
                }
            ],
        },
        {
            "role": "user",
            "parts": [{"functionResponse": {"name": "inspect", "response": {"items": ["Save"]}}}],
        },
    ]

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                quota_tracker=tracker,
                enable_cascade=True,
            )
            return await exe.run("Save document", deep_solve=True, extra_contents=extra_contents)

    res = asyncio.run(_run())
    assert res.ok is True
    assert res.model == "gemini-3.1-flash-lite"
    assert [m for m, _ in requests_seen] == [
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.1-flash-lite",
    ]

    # Primary request kept exact raw thoughtSignature and thinkingLevel=low.
    assert requests_seen[0][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}
    assert requests_seen[0][1]["contents"][1]["parts"][0]["thoughtSignature"] == raw_sig

    # Cascade fallback requests adapted thinkingLevel=minimal and injected skip validator for model switch.
    assert requests_seen[1][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert requests_seen[1][1]["contents"][1]["parts"][0]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert requests_seen[2][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert requests_seen[2][1]["contents"][1]["parts"][0]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR

    # Returned tool_calls and model_parts preserve raw thoughtSignature verbatim.
    assert res.tool_calls[0]["thoughtSignature"] == "CiQBj-9_returned-sig_XYZ-_"
    assert res.model_parts[0]["thoughtSignature"] == "CiQBj-9_returned-sig_XYZ-_"

    # QuotaTracker recorded 429 on 3.8-flash and 200 on 3.1-flash-lite (503 on 3.5-flash-lite is transient).
    assert tracker.count_for("gemini-3.8-flash") == 1
    assert tracker.rate_limited_for("gemini-3.8-flash") == 1
    assert tracker.count_for("gemini-3.5-flash-lite") == 0
    assert tracker.count_for("gemini-3.1-flash-lite") == 1
    assert tracker.rate_limited_for("gemini-3.1-flash-lite") == 0


def test_track_a_executor_round_trips_thought_signature_across_turns():
    raw_sig = "CiQBj-9_roundtrip_base64url-sig_01=="
    seen_bodies: list[dict] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_bodies.append(json.loads(req.content))
        if len(seen_bodies) == 1:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "functionCall": {"name": "click_element", "args": {"target": "OK"}},
                                        "thoughtSignature": raw_sig,
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"candidates": [{"content": {"parts": [{"text": "Done."}]}}]})

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(api_key=FAKE_KEY, model="gemini-3.5-flash-lite", http_client=client)
            r1 = await exe.run("Click OK")
            assert r1.ok is True
            assert r1.tool_calls == [{"name": "click_element", "args": {"target": "OK"}, "thoughtSignature": raw_sig}]
            assert r1.model_parts[0]["thoughtSignature"] == raw_sig

            r2 = await exe.run(
                "Click OK",
                extra_contents=[
                    {"role": "model", "parts": r1.model_parts},
                    {
                        "role": "user",
                        "parts": [{"functionResponse": {"name": "click_element", "response": {"ok": True}}}],
                    },
                ],
            )
            return r2

    r2 = asyncio.run(_run())
    assert r2.ok is True
    assert r2.text == "Done."
    assert seen_bodies[1]["contents"][1]["parts"][0]["thoughtSignature"] == raw_sig


def test_track_a_cascade_exhausted_and_disabled_by_default_for_injected_client(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 22, 0, 0, tzinfo=timezone.utc))
    tracker = QuotaTracker(tmp_path / "quota_exhausted.json", clock=clock)
    seen_all_429: list[str] = []

    def handler_all_429(req: httpx.Request) -> httpx.Response:
        seen_all_429.append(req.url.path.split("/models/")[1].split(":")[0])
        return httpx.Response(
            429,
            headers={"Retry-After": "30"},
            json={"error": {"status": "RESOURCE_EXHAUSTED", "message": f"Exhausted for {FAKE_KEY}"}},
        )

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler_all_429)) as client:
            exe_cascade = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                quota_tracker=tracker,
                enable_cascade=True,
            )
            r_all = await exe_cascade.run("Try cascade")

            seen_no_cascade: list[str] = []

            def handler_single(req: httpx.Request) -> httpx.Response:
                seen_no_cascade.append(req.url.path.split("/models/")[1].split(":")[0])
                return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})

            async with httpx.AsyncClient(transport=httpx.MockTransport(handler_single)) as client_single:
                exe_default = TrackAExecutor(
                    api_key=FAKE_KEY,
                    model="gemini-3.5-flash-lite",
                    http_client=client_single,
                )
                r_single = await exe_default.run("No cascade")
            return r_all, r_single, seen_no_cascade

    r_all, r_single, seen_no_cascade = asyncio.run(_run())

    assert r_all.ok is False
    assert "rate_limited" in r_all.error
    assert FAKE_KEY not in r_all.error
    assert seen_all_429 == ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]
    assert tracker.count_for("gemini-3.5-flash-lite") == 1
    assert tracker.rate_limited_for("gemini-3.5-flash-lite") == 1
    assert tracker.count_for("gemini-3.1-flash-lite") == 1
    assert tracker.rate_limited_for("gemini-3.1-flash-lite") == 1

    # Default behavior with injected http_client does not cascade unless enable_cascade=True.
    assert r_single.ok is False
    assert seen_no_cascade == ["gemini-3.5-flash-lite"]


# ---------------------------------------------------------------------------
# 4. QA remediation regressions (M1, M2, M3, N7)
# ---------------------------------------------------------------------------


def test_preserve_thought_signatures_removes_duplicate_function_call_key():
    raw_sig = "CiQBj-9_dedupe-sig_ABC-_"
    parts = [
        {
            "functionCall": {"name": "click_element", "args": {"target": "Confirm"}},
            "function_call": {"name": "click_element", "args": {"target": "Stale"}},
            "thoughtSignature": raw_sig,
            "thought_signature": "stale-snake-sig",
        },
        {
            "functionCall": None,
            "function_call": {"name": "read_text", "args": {"selector": "#total"}},
            "thought_signature": raw_sig,
        },
    ]

    preserved = preserve_thought_signatures(parts)
    assert preserved[0] == {
        "functionCall": {"name": "click_element", "args": {"target": "Confirm"}},
        "thoughtSignature": raw_sig,
    }
    assert "function_call" not in preserved[0]
    assert "thought_signature" not in preserved[0]

    assert preserved[1] == {
        "functionCall": {"name": "read_text", "args": {"selector": "#total"}},
        "thoughtSignature": raw_sig,
    }
    assert "function_call" not in preserved[1]
    assert "thought_signature" not in preserved[1]

    # Original inputs remain unmutated.
    assert "function_call" in parts[0]
    assert "thought_signature" in parts[0]


def test_inject_skip_thought_signature_validator_force_strips_non_fc_signatures_and_adapts_fallback():
    contents = [
        {"role": "user", "parts": [{"text": "Open settings"}]},
        {
            "role": "model",
            "parts": [
                {"text": "hidden reasoning", "thought": True, "thoughtSignature": "CiQBj-9_foreign-thought-sig"},
                {"text": "Working on it", "thought_signature": "CiQBj-9_foreign-text-sig"},
                {
                    "functionCall": {"name": "click_element", "args": {"target": "Next"}},
                    "thoughtSignature": "CiQBj-9_foreign-fc-sig",
                },
                {"function_call": {"name": "wait", "args": {"ms": 100}}},
            ],
        },
        {"role": "user", "parts": [{"functionResponse": {"name": "click_element", "response": {"ok": True}}}]},
    ]

    same_model = inject_skip_thought_signature_validator(contents, force=False)
    same_parts = same_model[1]["parts"]
    assert same_parts[0]["thoughtSignature"] == "CiQBj-9_foreign-thought-sig"
    assert same_parts[1]["thoughtSignature"] == "CiQBj-9_foreign-text-sig"
    assert "thought_signature" not in same_parts[1]
    assert same_parts[2]["thoughtSignature"] == "CiQBj-9_foreign-fc-sig"
    assert same_parts[3]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert "function_call" not in same_parts[3]

    switched = inject_skip_thought_signature_validator(contents, force=True)
    switched_parts = switched[1]["parts"]
    assert switched_parts[0] == {"text": "hidden reasoning", "thought": True}
    assert "thoughtSignature" not in switched_parts[0]
    assert "thought_signature" not in switched_parts[0]
    assert switched_parts[1] == {"text": "Working on it"}
    assert "thoughtSignature" not in switched_parts[1]
    assert "thought_signature" not in switched_parts[1]
    assert switched_parts[2]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert switched_parts[3]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert "function_call" not in switched_parts[3]

    # _adapt_payload_for_fallback also triggers when contents have non-FC thoughtSignature and zero functionCalls.
    text_only_payload = {
        "contents": [
            {"role": "user", "parts": [{"text": "Summarize"}]},
            {
                "role": "model",
                "parts": [
                    {"text": "plan", "thought": True, "thoughtSignature": "CiQBj-9_only-thought-sig"},
                    {"text": "Answer", "thought_signature": "CiQBj-9_only-text-sig"},
                ],
            },
            {"role": "user", "parts": [{"text": "Continue"}]},
        ],
        "generationConfig": {"maxOutputTokens": 400, "thinkingConfig": {"thinkingLevel": "low"}},
    }
    adapted = TrackAExecutor._adapt_payload_for_fallback(text_only_payload, "gemini-3.5-flash-lite")
    assert adapted["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert adapted["contents"][1]["parts"] == [
        {"text": "plan", "thought": True},
        {"text": "Answer"},
    ]
    # Original payload is untouched.
    assert text_only_payload["contents"][1]["parts"][0]["thoughtSignature"] == "CiQBj-9_only-thought-sig"


def test_track_a_concurrent_runs_no_model_crosstalk_and_nonblocking_quota(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 23, 0, 0, tzinfo=timezone.utc))
    recorded_threads: list[int] = []

    class _TrackingQuota(QuotaTracker):
        def record_call(self, model: str, *, rate_limited: bool = False) -> int:
            recorded_threads.append(threading.get_ident())
            return super().record_call(model, rate_limited=rate_limited)

    tracker = _TrackingQuota(tmp_path / "concurrent_quota.json", clock=clock)

    async def _run():
        loop_thread_id = threading.get_ident()
        a_started = asyncio.Event()
        b_fell_back = asyncio.Event()

        async def handler(req: httpx.Request) -> httpx.Response:
            model_seg = req.url.path.split("/models/")[1].split(":")[0]
            if model_seg == "gemini-3.8-flash":
                a_started.set()
                await b_fell_back.wait()
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": "Deep answer"}]}}]},
                )
            if model_seg == "gemini-3.5-flash-lite":
                await a_started.wait()
                return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})
            if model_seg == "gemini-3.1-flash-lite":
                b_fell_back.set()
                await asyncio.sleep(0)
                return httpx.Response(
                    200,
                    json={"candidates": [{"content": {"parts": [{"text": "Fallback answer"}]}}]},
                )
            return httpx.Response(500, json={"error": {"status": "UNEXPECTED"}})

        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                quota_tracker=tracker,
                enable_cascade=True,
            )
            assert not hasattr(exe, "_last_used_model")
            res_a, res_b = await asyncio.gather(
                exe.run("Solve hard task", deep_solve=True),
                exe.run("Quick task", deep_solve=False),
            )

            # Backwards-compatible _post_generate_content returns a 2-tuple (resp, err).
            compat_payload = exe.build_payload("Compat check", model="gemini-3.8-flash")
            compat_resp, compat_err = await exe._post_generate_content(
                compat_payload,
                model="gemini-3.8-flash",
                enable_cascade=False,
            )
            return loop_thread_id, res_a, res_b, compat_resp, compat_err

    loop_tid, res_a, res_b, compat_resp, compat_err = asyncio.run(_run())

    assert res_a.ok is True
    assert res_a.model == "gemini-3.8-flash"
    assert res_a.text == "Deep answer"

    assert res_b.ok is True
    assert res_b.model == "gemini-3.1-flash-lite"
    assert res_b.text == "Fallback answer"

    assert compat_resp is not None and compat_resp.status_code == 200
    assert compat_err == ""

    # Quota writes were offloaded off the asyncio event loop thread via asyncio.to_thread.
    assert len(recorded_threads) == 4
    assert all(tid != loop_tid for tid in recorded_threads)
    assert tracker.count_for("gemini-3.8-flash") == 2
    assert tracker.count_for("gemini-3.5-flash-lite") == 1
    assert tracker.rate_limited_for("gemini-3.5-flash-lite") == 1
    assert tracker.count_for("gemini-3.1-flash-lite") == 1


def test_track_a_fallback_http_error_reports_accurate_used_model():
    seen_models: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model_seg = req.url.path.split("/models/")[1].split(":")[0]
        seen_models.append(model_seg)
        if model_seg == "gemini-3.8-flash":
            return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})
        if model_seg == "gemini-3.5-flash-lite":
            return httpx.Response(503, json={"error": {"status": "UNAVAILABLE"}})
        raise httpx.ConnectError("fallback socket reset", request=req)

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                enable_cascade=True,
            )
            return await exe.run("Check transport failure", deep_solve=True)

    res = asyncio.run(_run())
    assert res.ok is False
    assert res.model == "gemini-3.1-flash-lite"
    assert "HTTP transport error" in res.error
    assert seen_models == ["gemini-3.8-flash", "gemini-3.5-flash-lite", "gemini-3.1-flash-lite"]


def test_track_a_contradiction_retry_after_failover_injects_skip_validator(tmp_path: Path):
    clock = _MutableClock(datetime(2026, 1, 15, 23, 30, 0, tzinfo=timezone.utc))
    tracker = QuotaTracker(tmp_path / "quota_contradiction_failover.json", clock=clock)
    raw_thought_sig = "CiQBj-9_38-flash-thought-sig_01=="
    raw_fc_sig = "CiQBj-9_38-flash-fc-sig_02=="
    requests_seen: list[tuple[str, dict]] = []

    def handler(req: httpx.Request) -> httpx.Response:
        model_seg = req.url.path.split("/models/")[1].split(":")[0]
        body = json.loads(req.content)
        requests_seen.append((model_seg, body))

        if model_seg == "gemini-3.8-flash":
            return httpx.Response(429, json={"error": {"status": "RESOURCE_EXHAUSTED"}})

        # Simulate Gemini rejecting foreign-model thoughtSignatures on fallback turns.
        for turn in body.get("contents", []):
            if turn.get("role") != "model":
                continue
            for part in turn.get("parts", []):
                if "functionCall" in part:
                    if part.get("thoughtSignature") != SKIP_THOUGHT_SIGNATURE_VALIDATOR:
                        return httpx.Response(
                            400,
                            json={"error": {"status": "INVALID_ARGUMENT", "message": "foreign FC signature"}},
                        )
                elif "thoughtSignature" in part or "thought_signature" in part:
                    return httpx.Response(
                        400,
                        json={"error": {"status": "INVALID_ARGUMENT", "message": "foreign non-FC signature"}},
                    )

        if len(requests_seen) == 2:
            return httpx.Response(
                200,
                json={
                    "candidates": [
                        {
                            "content": {
                                "parts": [
                                    {
                                        "text": (
                                            "Store A is $100 and Store B is $80, so Store A is cheaper than Store B."
                                        )
                                    }
                                ]
                            }
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={"candidates": [{"content": {"parts": [{"text": "Store B ($80) is cheaper than Store A ($100)."}]}}]},
        )

    extra_contents = [
        {
            "role": "model",
            "parts": [
                {"text": "reading store prices", "thought": True, "thoughtSignature": raw_thought_sig},
                {
                    "functionCall": {"name": "read_prices", "args": {}},
                    "thoughtSignature": raw_fc_sig,
                },
            ],
        },
        {
            "role": "user",
            "parts": [
                {
                    "functionResponse": {
                        "name": "read_prices",
                        "response": {"store_a": "$100", "store_b": "$80"},
                    }
                }
            ],
        },
    ]

    async def _run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            exe = TrackAExecutor(
                api_key=FAKE_KEY,
                model="gemini-3.5-flash-lite",
                http_client=client,
                quota_tracker=tracker,
                enable_cascade=True,
            )
            return await exe.run("Which store is cheaper?", deep_solve=True, extra_contents=extra_contents)

    res = asyncio.run(_run())

    assert res.ok is True
    assert res.model == "gemini-3.5-flash-lite"
    assert res.contradiction_fixed is True
    assert res.text == "Store B ($80) is cheaper than Store A ($100)."
    assert [m for m, _ in requests_seen] == [
        "gemini-3.8-flash",
        "gemini-3.5-flash-lite",
        "gemini-3.5-flash-lite",
    ]

    # Call 1 (primary 3.8-flash): raw signatures preserved verbatim.
    call1_parts = requests_seen[0][1]["contents"][1]["parts"]
    assert call1_parts[0]["thoughtSignature"] == raw_thought_sig
    assert call1_parts[1]["thoughtSignature"] == raw_fc_sig
    assert requests_seen[0][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "low"}

    # Call 2 (fallback 3.5-flash-lite): foreign non-FC signature stripped, FC gets skip validator.
    call2_parts = requests_seen[1][1]["contents"][1]["parts"]
    assert "thoughtSignature" not in call2_parts[0]
    assert call2_parts[1]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert requests_seen[1][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}

    # Call 3 (contradiction retry on 3.5-flash-lite): never leaks 3.8-flash raw signatures.
    call3_parts = requests_seen[2][1]["contents"][1]["parts"]
    assert "thoughtSignature" not in call3_parts[0]
    assert call3_parts[1]["thoughtSignature"] == SKIP_THOUGHT_SIGNATURE_VALIDATOR
    assert requests_seen[2][1]["generationConfig"]["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert "Self-contradiction detected" in requests_seen[2][1]["contents"][-1]["parts"][0]["text"]

    assert tracker.count_for("gemini-3.8-flash") == 1
    assert tracker.rate_limited_for("gemini-3.8-flash") == 1
    assert tracker.count_for("gemini-3.5-flash-lite") == 2
    assert tracker.rate_limited_for("gemini-3.5-flash-lite") == 0
