"""Gemini Live backend for the always-on session (default: gemini-4-live).

Audio and video go in through `realtimeInput`, function calls come back as
`toolCall` and are answered with `toolResponse`. Built on
`providers.gemini_live.GeminiLiveSession`, which handles the 1 fps video cap,
context window compression (past the 2-minute audio+video cap) and session
resumption (past the 10-minute socket cap and the 120 s idle close).
"""

from __future__ import annotations

import base64
import re
from typing import Any, AsyncIterator, Sequence

from ..providers.base import Message
from ..providers.gemini_live import (
    DEFAULT_BASE_URL,
    DEFAULT_COMPRESSION_TARGET_TOKENS,
    DEFAULT_COMPRESSION_TRIGGER_TOKENS,
    GeminiLiveSession,
    LiveSessionConfig,
    ProviderError,
)
from ..redact import redact
from ..types import Frame, ToolSpec
from .base import LiveEvent, Usage, resample_pcm16

FREE_TIER_LIVE_QUOTA_ERROR = (
    "Google Gemini Free Tier quota/rate limit reached (HTTP 429 / RESOURCE_EXHAUSTED). "
    "Simmy stopped instead of switching to any paid provider. Wait and retry."
)


def _is_quota_error(text: str = "", *, code: Any = None, status: Any = None) -> bool:
    if code == 429 or str(code) == "429":
        return True
    upper = f"{status or ''} {text or ''}".upper()
    return "RESOURCE_EXHAUSTED" in upper or "HTTP 429" in upper or re.search(r"\b429\b", upper) is not None


def usage_from(meta: dict[str, Any]) -> Usage:
    """`usageMetadata` -> Usage. Each turn bills the whole context window."""
    u = Usage()
    for d in meta.get("promptTokensDetails") or []:
        n = int(d.get("tokenCount") or 0)
        m = d.get("modality")
        if m == "AUDIO":
            u.in_audio += n
        elif m in ("IMAGE", "VIDEO"):
            u.in_image += n
        else:
            u.in_text += n
    if not meta.get("promptTokensDetails"):
        u.in_text += int(meta.get("promptTokenCount") or 0)
    for d in meta.get("responseTokensDetails") or []:
        n = int(d.get("tokenCount") or 0)
        if d.get("modality") == "AUDIO":
            u.out_audio += n
        else:
            u.out_text += n
    if not meta.get("responseTokensDetails"):
        u.out_text += int(meta.get("responseTokenCount") or 0)
    u.out_text += int(meta.get("thoughtsTokenCount") or 0)
    return u


class GeminiLiveBackend:
    max_fps = 1.0
    audio_rate = 16_000  # native rate; the API also resamples other rates
    prefers_crops = False  # frames are a video stream: keep them whole

    def __init__(
        self,
        model: str = "gemini-3.8-live",
        *,
        api_key: str | None,
        base_url: str = DEFAULT_BASE_URL,
        silence_ms: int | None = 550,
        proactive_video: bool = False,
        thinking_level: str | None = None,
        media_resolution: str | None = "MEDIA_RESOLUTION_HIGH",
        tool_behavior: str | None = "BLOCKING",
    ):
        if not api_key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")
        self.model = model.removeprefix("models/")
        self.name = f"gemini-live:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.config = LiveSessionConfig(
            input_audio_transcription=True,
            silence_duration_ms=silence_ms,
            proactive_video=proactive_video,
            thinking_level=thinking_level,
            media_resolution=media_resolution,
            tool_behavior=tool_behavior,
            compression_trigger_tokens=DEFAULT_COMPRESSION_TRIGGER_TOKENS,
            compression_target_tokens=DEFAULT_COMPRESSION_TARGET_TOKENS,
            max_reconnects=1_000_000,
        )
        self.session: GeminiLiveSession | None = None
        self.frames_sent = 0

    async def connect(self, system: str, tools: Sequence[ToolSpec]) -> None:
        self.session = GeminiLiveSession(
            model=self.model,
            api_key=self._key,
            base_url=self.base_url,
            config=self.config,
            system_instruction=system,
            tools=tools,
        )
        try:
            await self.session.connect()
        except Exception as exc:
            raw = str(exc)
            if _is_quota_error(raw):
                raise ProviderError(FREE_TIER_LIVE_QUOTA_ERROR) from None
            raise ProviderError(redact(raw, (self._key,))) from None

    async def update_instructions(self, system: str, note: str) -> None:
        if self.session is None:
            return
        self.session.system_instruction = system
        if getattr(self.session, "_ws", None) is not None and note:
            await self.session.send_client_content([Message("user", note)], turn_complete=False)

    @property
    def reconnects(self) -> int:
        return self.session.state.reconnect_count if self.session else 0

    @property
    def idle_s(self) -> float:
        s = self.session
        if s is None or s.last_send_at is None:
            return 0.0
        return s._clock() - s.last_send_at

    async def send_audio(self, pcm: bytes, rate: int) -> None:
        chunk = resample_pcm16(pcm, rate, self.audio_rate)
        await self.session.send_audio(chunk, sample_rate=self.audio_rate)

    async def send_audio_end(self) -> None:
        if self.session is not None:
            await self.session.send_audio_end()

    async def send_frame(self, frame: Frame, note: str = "", *, wait: bool = False) -> bool:
        ok = await self.session.send_frame(frame, wait=wait)
        if ok:
            self.frames_sent += 1
        return ok

    async def send_text(self, text: str) -> None:
        await self.session.send_text(text)

    async def send_multimodal_turn(
        self,
        jpeg_bytes: bytes | None,
        text: str,
        *,
        turn_complete: bool = True,
    ) -> None:
        if self.session is None:
            raise ProviderError("Gemini Live session is not connected")
        await self.session.send_multimodal_turn(jpeg_bytes, text, turn_complete=turn_complete)
        if jpeg_bytes:
            self.frames_sent += 1

    @property
    def needs_rollover(self) -> bool:
        s = self.session
        if s is None:
            return False
        fn = getattr(s, "should_rollover", None)
        return bool(fn()) if callable(fn) else False

    async def rollover(self, *, handover_summary: str = "") -> None:
        if self.session is None:
            return
        fn = getattr(self.session, "rollover", None)
        if not callable(fn):
            return
        try:
            await fn(handover_summary=handover_summary)
        except Exception as exc:
            raw = str(exc)
            if _is_quota_error(raw):
                raise ProviderError(FREE_TIER_LIVE_QUOTA_ERROR) from None
            raise ProviderError(redact(raw, (self._key,))) from None

    async def send_tool_result(self, call_id: str, name: str, result: dict) -> None:
        await self.session.send_tool_response([{"id": call_id, "name": name, "response": result}])

    async def events(self) -> AsyncIterator[LiveEvent]:
        s = self.session
        turn_closed = False
        seen_out_tx_in_turn = False
        while True:
            try:
                msg = await s.recv_message()
            except ProviderError as exc:
                raw = str(exc)
                text = FREE_TIER_LIVE_QUOTA_ERROR if _is_quota_error(raw) else redact(raw, (self._key,))
                yield LiveEvent("error", text=text)
                yield LiveEvent("closed")
                return
            if "error" in msg:
                err = msg["error"]
                if isinstance(err, dict):
                    code = err.get("code")
                    status = err.get("status")
                    detail = str(err.get("message") or "")
                    if _is_quota_error(detail, code=code, status=status):
                        yield LiveEvent("error", text=FREE_TIER_LIVE_QUOTA_ERROR)
                        yield LiveEvent("closed")
                        return
                    text = redact(str(status or code or "error"), (self._key,))
                else:
                    raw = str(err or "error")
                    if _is_quota_error(raw):
                        yield LiveEvent("error", text=FREE_TIER_LIVE_QUOTA_ERROR)
                        yield LiveEvent("closed")
                        return
                    text = redact(raw, (self._key,))
                yield LiveEvent("error", text=text)
                continue
            call = msg.get("toolCall")
            if isinstance(call, dict):
                for fc in call.get("functionCalls") or []:
                    turn_closed = False
                    yield LiveEvent(
                        "tool_call", call_id=str(fc.get("id", "")), name=fc.get("name", ""), args=fc.get("args") or {}
                    )
            cancel = msg.get("toolCallCancellation") or msg.get("tool_call_cancellation")
            if isinstance(cancel, dict):
                ids = [str(i) for i in (cancel.get("ids") or [])]
                if ids:
                    yield LiveEvent("tool_cancel", args={"ids": ids})
            va = msg.get("voiceActivity")
            if isinstance(va, dict):
                active = va.get("type") == "ACTIVITY_START"
                if active:
                    turn_closed = False
                yield LiveEvent("activity", active=active)
            meta = msg.get("usageMetadata")
            if isinstance(meta, dict):
                yield LiveEvent("usage", usage=usage_from(meta))
            sc = msg.get("serverContent")
            if isinstance(sc, dict):
                if sc.get("interrupted"):
                    turn_closed = False
                    seen_out_tx_in_turn = False
                    yield LiveEvent("interrupted")
                tx = sc.get("inputTranscription")
                if isinstance(tx, dict) and (tx.get("text") or tx.get("finished")):
                    turn_closed = False
                    yield LiveEvent("transcript_in", text=str(tx.get("text") or ""), final=bool(tx.get("finished")))
                out = sc.get("outputTranscription")
                has_out_text = isinstance(out, dict) and bool(out.get("text"))
                if has_out_text:
                    seen_out_tx_in_turn = True
                turn = sc.get("modelTurn")
                if isinstance(turn, dict):
                    for part in turn.get("parts") or []:
                        if not isinstance(part, dict) or part.get("thought"):
                            continue
                        inline = part.get("inlineData")
                        if isinstance(inline, dict) and inline.get("data"):
                            turn_closed = False
                            yield LiveEvent("audio_out", audio=base64.b64decode(inline["data"]))
                        if part.get("text") and not has_out_text and not seen_out_tx_in_turn:
                            turn_closed = False
                            yield LiveEvent("transcript_out", text=part["text"])
                if has_out_text:
                    turn_closed = False
                    yield LiveEvent("transcript_out", text=out["text"], final=bool(out.get("finished")))
                done_turn = bool(sc.get("turnComplete") or sc.get("generationComplete"))
                if done_turn and sc.get("interactionStatus") != "IN_PROGRESS" and not turn_closed:
                    turn_closed = True
                    seen_out_tx_in_turn = False
                    yield LiveEvent("turn_complete")

    async def close(self) -> None:
        if self.session is not None:
            await self.session.close()


def create(model: str, config, **kw) -> GeminiLiveBackend:
    from ..config import ensure_gemini_base_url

    base = config.base_url("gemini") or DEFAULT_BASE_URL
    if getattr(config, "gemini_only", False):
        ensure_gemini_base_url(base)
    return GeminiLiveBackend(
        model or "gemini-3.8-live",
        api_key=config.api_key("gemini"),
        base_url=base,
        **kw,
    )
