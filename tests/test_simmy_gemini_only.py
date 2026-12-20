"""Offline tests for Simmy's strict Google Gemini Free Tier-only policy.

All HTTP traffic is mocked with httpx.MockTransport; no real network calls or
API keys are used.
"""

from __future__ import annotations

import asyncio
import json
from contextlib import contextmanager

import httpx
import pytest

from openskydive import cli
from openskydive import config as config_mod
from openskydive.audio import local_speech
from openskydive.audio import stt as stt_mod
from openskydive.audio.stt import FakeSTT, GeminiTranscription, make_stt
from openskydive.cli import GEMINI_PRIVACY_DISCLOSURE, serve_notes
from openskydive.config import CWD_CONFIG_UNTRUSTED, Config, load_config
from openskydive.decide import get_decider
from openskydive.decide.base import Question
from openskydive.decide.fake import FakeDecider
from openskydive.decide.local import LocalDecider
from openskydive.live import make_backend
from openskydive.live.fake import FakeLiveBackend
from openskydive.live.gemini import GeminiLiveBackend
from openskydive.providers import _http, gemini_computer_use, gemini_live, get_provider
from openskydive.providers.base import Frame, Message, RateLimitError
from openskydive.providers.fake import FakeProvider
from openskydive.providers.gemini import GeminiProvider
from openskydive.providers.gemini_computer_use import GeminiComputerUseProvider
from openskydive.providers.gemini_live import GeminiLiveProvider

FAKE_GEMINI_KEY = "AIzaSyFakeTestKey0123456789abcdefghijklm"
FRAME = Frame(b"\xff\xd8\xff\xd9", 640, 480, 0.0)
MSGS = [Message("system", "sys"), Message("user", "click the button")]


def _sse_response(events: list[dict]) -> httpx.Response:
    body = "".join(f"data: {json.dumps(ev)}\n\n" for ev in events) + "data: [DONE]\n\n"
    return httpx.Response(200, content=body.encode("utf-8"), headers={"content-type": "text/event-stream"})


@contextmanager
def _mock_http_client(monkeypatch: pytest.MonkeyPatch, handler, *, patch_stt: bool = False):
    orig = dict(_http._clients)
    _http._clients.clear()
    mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(_http, "client", lambda base_url="": mock_client)
    if patch_stt:
        monkeypatch.setattr(stt_mod, "client", lambda base_url="": mock_client)
    try:
        yield mock_client
    finally:
        asyncio.run(mock_client.aclose())
        _http._clients.clear()
        _http._clients.update(orig)


# ---------------------------------------------------------------------------
# Default Config()
# ---------------------------------------------------------------------------


def test_default_config_is_simmy_gemini_only():
    cfg = Config()
    assert cfg.provider == "gemini:gemini-3.5-flash-lite"
    assert cfg.decider == "local"
    assert cfg.stt == "gemini:gemini-3.5-flash-lite"
    assert cfg.gemini_only is True
    assert cfg.live_provider == "gemini-live:gemini-3.8-live"
    assert cfg.live_silence_ms == 550
    assert cfg.grounder == "gemini:gemini-3.5-flash-lite"


# ---------------------------------------------------------------------------
# Provider allowlist / denylist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        "openai:gpt-6-luna",
        "anthropic:claude-haiku-5-5",
        "claude:claude-haiku-5-5",
        "openrouter:google/gemini-3.1-flash-lite",
        "deepseek:deepseek-flash",
        "vercel:anthropic/claude-haiku-4.5",
        "ollama:llava",
        "lmstudio:qwen2.5-vl",
        "vllm:qwen2.5-vl",
        "openai-compatible:local-model",
        "chatgpt:",
        "claudecode:",
    ],
)
def test_get_provider_refuses_non_gemini_vendors_by_default(spec: str):
    cfg = Config()
    assert cfg.gemini_only is True
    with pytest.raises(ValueError, match="Gemini"):
        get_provider(spec, cfg)


@pytest.mark.parametrize(
    ("spec", "expected_cls"),
    [
        ("gemini:gemini-3.5-flash-lite", GeminiProvider),
        ("google:gemini-3.5-flash-lite", GeminiProvider),
        ("gemini-live:gemini-3.8-live", GeminiLiveProvider),
        ("gemini-live:gemini-4-live", GeminiLiveProvider),
        ("gemini-computer-use:gemini-3.5-flash-lite", GeminiComputerUseProvider),
        ("fake:demo", FakeProvider),
    ],
)
def test_get_provider_allows_gemini_and_fake_by_default(spec: str, expected_cls: type):
    provider = get_provider(spec, Config())
    assert isinstance(provider, expected_cls)


# ---------------------------------------------------------------------------
# Decider allowlist / denylist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        "openai:gpt-6-luna",
        "gemini-decision:gemini-3.5-flash-lite",
        "structured:gemini:gemini-3.5-flash-lite",
        "jev",
        "nemotron",
    ],
)
def test_get_decider_refuses_non_local_deciders_by_default(spec: str):
    cfg = Config()
    with pytest.raises(ValueError, match="local"):
        get_decider(spec, cfg)


@pytest.mark.parametrize(
    ("spec", "expected_cls"),
    [
        ("local", LocalDecider),
        ("heuristic", LocalDecider),
        ("none", LocalDecider),
        ("fake", FakeDecider),
    ],
)
def test_get_decider_allows_local_and_fake_by_default(spec: str, expected_cls: type):
    decider = get_decider(spec, Config())
    assert isinstance(decider, expected_cls)


# ---------------------------------------------------------------------------
# STT allowlist / denylist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        "openai:gpt-4o-mini-transcribe",
        "groq:whisper-large-v3",
        "deepseek:asr",
        "whisper-local",
        "parakeet:v3",
        "canary:180m-flash",
        "whisper:small",
    ],
)
def test_make_stt_refuses_non_gemini_and_local_models_by_default(spec: str):
    cfg = Config()
    with pytest.raises(ValueError, match="Gemini"):
        make_stt(spec, cfg)


def test_make_stt_allows_gemini_and_fake_by_default():
    cfg = Config()
    assert isinstance(make_stt("gemini:gemini-3.5-flash-lite", cfg), GeminiTranscription)
    assert isinstance(make_stt("fake:open notepad", cfg), FakeSTT)


# ---------------------------------------------------------------------------
# Live backend allowlist / denylist
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "spec",
    [
        "openai-realtime:gpt-realtime",
        "qwen:qwen3-omni-flash-realtime",
    ],
)
def test_live_make_backend_refuses_non_gemini_by_default(spec: str):
    cfg = Config()
    with pytest.raises(ValueError, match="Gemini"):
        make_backend(spec, cfg)


def test_live_make_backend_allows_gemini_live_and_fake_by_default(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    cfg = Config()
    backend_38 = make_backend("gemini-live:gemini-3.8-live", cfg)
    assert isinstance(backend_38, GeminiLiveBackend)
    assert backend_38.model == "gemini-3.8-live"
    assert isinstance(make_backend("gemini-live:gemini-4-live", cfg), GeminiLiveBackend)
    assert isinstance(make_backend("fake:demo", cfg), FakeLiveBackend)


# ---------------------------------------------------------------------------
# Official Google Gemini endpoint enforcement
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_url",
    [
        "https://proxy.example/v1beta",
        "http://generativelanguage.googleapis.com/v1beta",
        "https://evil-generativelanguage.googleapis.com/v1beta",
    ],
)
def test_non_google_gemini_base_url_refused_everywhere(bad_url: str, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    monkeypatch.delenv("OPENSKYDIVE_GEMINI_BASE_URL", raising=False)
    cfg = Config()
    cfg.base_urls["gemini"] = bad_url

    with pytest.raises(ValueError):
        get_provider("gemini:gemini-3.5-flash-lite", cfg)
    with pytest.raises(ValueError):
        get_provider("google:gemini-3.5-flash-lite", cfg)
    with pytest.raises(ValueError):
        get_provider("gemini-live:gemini-3.8-live", cfg)
    with pytest.raises(ValueError):
        get_provider("gemini-live:gemini-4-live", cfg)
    with pytest.raises(ValueError):
        get_provider("gemini-computer-use:gemini-3.5-flash-lite", cfg)
    with pytest.raises(ValueError):
        make_stt("gemini:gemini-3.5-flash-lite", cfg)
    with pytest.raises(ValueError):
        gemini_computer_use.create("gemini-3.5-flash-lite", cfg)
    with pytest.raises(ValueError):
        gemini_live.create("gemini-3.8-live", cfg)
    with pytest.raises(ValueError):
        gemini_live.create("gemini-4-live", cfg)
    with pytest.raises(ValueError):
        make_backend("gemini-live:gemini-3.8-live", cfg)
    with pytest.raises(ValueError):
        make_backend("gemini-live:gemini-4-live", cfg)


# ---------------------------------------------------------------------------
# Untrusted ./openskydive.toml cannot weaken gemini_only
# ---------------------------------------------------------------------------


def test_untrusted_cwd_config_cannot_set_gemini_only_false(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    assert "gemini_only" in CWD_CONFIG_UNTRUSTED
    monkeypatch.delenv("OPENSKYDIVE_GEMINI_ONLY", raising=False)
    monkeypatch.delenv("OPENSKYDIVE_PROVIDER", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "no-user-config.toml", config_mod.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "openskydive.toml").write_text(
        'gemini_only = false\nprovider = "openai:gpt-6-luna"\nfps = 2.0\n',
        encoding="utf-8",
    )

    cfg = load_config()
    assert cfg.gemini_only is True
    assert cfg.provider == "gemini:gemini-3.5-flash-lite"
    assert cfg.fps == 2.0
    err = capsys.readouterr().err
    assert "gemini_only" in err
    assert "openskydive.toml" in err


def test_untrusted_cwd_config_drops_hyphenated_gemini_only(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("OPENSKYDIVE_GEMINI_ONLY", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "no-user-config.toml", config_mod.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)
    (tmp_path / "openskydive.toml").write_text("gemini-only = false\n", encoding="utf-8")

    cfg = load_config()
    assert cfg.gemini_only is True
    assert "gemini-only" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# speech-model install refusal in gemini_only mode
# ---------------------------------------------------------------------------


def test_speech_model_install_refused_in_gemini_only_mode(
    tmp_path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    monkeypatch.delenv("OPENSKYDIVE_GEMINI_ONLY", raising=False)
    monkeypatch.setattr(config_mod, "CONFIG_PATHS", [tmp_path / "no-user-config.toml", config_mod.CWD_CONFIG])
    monkeypatch.chdir(tmp_path)

    def _forbid_install(*args, **kwargs):
        raise AssertionError("local_speech.install must never be called in gemini_only mode")

    monkeypatch.setattr(local_speech, "install", _forbid_install)
    rc = cli.main(["speech-model", "install", "parakeet:v3"])
    assert rc == 2
    out = capsys.readouterr().out
    assert "disabled" in out.lower()
    assert "gemini" in out.lower()


# ---------------------------------------------------------------------------
# GeminiProvider.stream() HTTP 429 & SSE RESOURCE_EXHAUSTED handling
# ---------------------------------------------------------------------------


def _collect_stream(provider: GeminiProvider) -> list[str]:
    async def _run() -> list[str]:
        return [chunk async for chunk in provider.stream(MSGS, images=(FRAME,), max_tokens=64)]

    return asyncio.run(_run())


def test_gemini_provider_daily_quota_429_stops_immediately_without_retry_or_key_leak(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "0.01"},
            json={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": (
                        f"Quota exceeded for GenerateRequestsPerDayPerProjectPerModel-FreeTier "
                        f"(limit: 0) using key {FAKE_GEMINI_KEY}"
                    ),
                }
            },
        )

    provider = get_provider("gemini:gemini-3.5-flash-lite", Config())
    with _mock_http_client(monkeypatch, handler):
        with pytest.raises(RateLimitError) as exc_info:
            _collect_stream(provider)

    assert calls == 1
    assert exc_info.value.quota_exhausted is True
    msg = str(exc_info.value)
    assert "Free Tier" in msg
    assert "falling back" in msg.lower()
    assert FAKE_GEMINI_KEY not in msg


def test_gemini_provider_transient_429_retries_once_and_succeeds(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(
                429,
                headers={"Retry-After": "0.01"},
                json={
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": "Too many requests per minute, slow down",
                    }
                },
            )
        return _sse_response([{"candidates": [{"content": {"parts": [{"text": "click 10 20\n"}]}}]}])

    provider = get_provider("gemini:gemini-3.5-flash-lite", Config())
    with _mock_http_client(monkeypatch, handler):
        chunks = _collect_stream(provider)

    assert calls == 2
    assert chunks == ["click 10 20\n"]


def test_gemini_provider_transient_429_stops_cleanly_if_retry_also_429(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            429,
            headers={"Retry-After": "0.01"},
            json={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": f"Too many requests per minute for key={FAKE_GEMINI_KEY}",
                }
            },
        )

    provider = get_provider("gemini:gemini-3.5-flash-lite", Config())
    with _mock_http_client(monkeypatch, handler):
        with pytest.raises(RateLimitError) as exc_info:
            _collect_stream(provider)

    assert calls == 2
    msg = str(exc_info.value)
    assert "Free Tier" in msg
    assert FAKE_GEMINI_KEY not in msg


def test_gemini_provider_sse_resource_exhausted_raises_rate_limit_error(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _sse_response(
            [
                {
                    "error": {
                        "code": 429,
                        "status": "RESOURCE_EXHAUSTED",
                        "message": f"Free tier quota exhausted for {FAKE_GEMINI_KEY}",
                    }
                }
            ]
        )

    provider = get_provider("gemini:gemini-3.5-flash-lite", Config())
    with _mock_http_client(monkeypatch, handler):
        with pytest.raises(RateLimitError) as exc_info:
            _collect_stream(provider)

    assert calls == 1
    assert exc_info.value.quota_exhausted is True
    msg = str(exc_info.value)
    assert "Free Tier" in msg
    assert FAKE_GEMINI_KEY not in msg


# ---------------------------------------------------------------------------
# GeminiTranscription.transcribe() HTTP 429 handling
# ---------------------------------------------------------------------------


def test_gemini_transcription_429_raises_free_tier_error_without_leaking_key(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            429,
            json={
                "error": {
                    "code": 429,
                    "status": "RESOURCE_EXHAUSTED",
                    "message": f"Quota exceeded for key {FAKE_GEMINI_KEY}",
                }
            },
        )

    stt = make_stt("gemini:gemini-3.5-flash-lite", Config())
    assert isinstance(stt, GeminiTranscription)
    pcm = b"\x00\x00" * 1600  # 0.1s of 16 kHz mono PCM

    with _mock_http_client(monkeypatch, handler, patch_stt=True):
        with pytest.raises(RuntimeError) as exc_info:
            asyncio.run(stt.transcribe(pcm, 16000))

    msg = str(exc_info.value)
    assert "Gemini Free Tier" in msg
    assert "429" in msg
    assert "stopped" in msg.lower()
    assert FAKE_GEMINI_KEY not in msg


# ---------------------------------------------------------------------------
# serve_notes() privacy disclosure and no deepseek:asr switch
# ---------------------------------------------------------------------------


def test_serve_notes_never_switches_stt_to_deepseek_and_includes_privacy_disclosure(
    monkeypatch: pytest.MonkeyPatch,
):
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-fake-deepseek-key-12345678")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    # Even if provider/stt were manually constructed to match the legacy DeepSeek switch condition,
    # gemini_only=True must never switch cfg.stt to deepseek:asr.
    cfg = Config(
        provider="deepseek:deepseek-flash",
        stt="openai:gpt-4o-mini-transcribe",
        gemini_only=True,
    )
    notes = serve_notes(cfg)
    assert cfg.stt == "openai:gpt-4o-mini-transcribe"
    assert all("deepseek:asr" not in note for note in notes)
    assert GEMINI_PRIVACY_DISCLOSURE in notes

    # And with default Config():
    monkeypatch.setenv("GEMINI_API_KEY", FAKE_GEMINI_KEY)
    default_cfg = Config()
    default_notes = serve_notes(default_cfg)
    assert default_cfg.stt == "gemini:gemini-3.5-flash-lite"
    assert all("deepseek:asr" not in note for note in default_notes)
    assert GEMINI_PRIVACY_DISCLOSURE in default_notes


# ---------------------------------------------------------------------------
# LocalDecider recognizes "Simmy" as addressed to the agent
# ---------------------------------------------------------------------------


def test_local_decider_recognizes_simmy_as_addressed():
    decider = LocalDecider()
    question = [Question("addressed_to_agent", "predicate", "Is the user addressing Simmy?")]

    ans_upper = asyncio.run(decider.decide(question, text="Simmy, what is on my screen?"))
    ans_lower = asyncio.run(decider.decide(question, text="hey simmy"))
    ans_other = asyncio.run(decider.decide(question, text="the weather is nice today"))

    assert ans_upper[0].probability == pytest.approx(0.85)
    assert ans_lower[0].probability == pytest.approx(0.85)
    assert ans_other[0].probability == pytest.approx(0.3)
