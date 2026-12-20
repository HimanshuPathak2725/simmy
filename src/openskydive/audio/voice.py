"""Voice pipeline: audio chunks -> VAD -> partial + final STT ->
`addressed_to_agent` decision -> utterance callbacks.

Acting before the utterance ends: while speech is ongoing we transcribe the
audio so far every `partial_every_s`. As soon as a partial is judged
addressed to the agent with p >= `act_threshold`, `on_intent(partial)` fires
and the brain can start. The final transcript is delivered later through
`on_final` so the brain can correct course.
"""

from __future__ import annotations

import asyncio
import re
import time
from dataclasses import dataclass, field
from typing import AsyncIterator, Awaitable, Callable

from ..decide import base as dq
from ..decide.base import Decider
from .stt import STT
from .utterance import clean_transcript
from .vad import EnergyVAD

INTENT_COMPLETE = dq.Question(
    name="intent_complete",
    kind="predicate",
    instructions=(
        "This is a partial live transcript; the speaker may still be talking. Does it "
        "already contain a complete, actionable request (what to do and on what), so an "
        "assistant could start acting now without waiting for the rest?"
    ),
)


@dataclass
class VoiceEvent:
    kind: str  # partial | intent | final | ignored | stt_error
    text: str
    t: float  # seconds since pipeline start
    probability: float | None = None
    stt_ms: float = 0.0
    decide_ms: float = 0.0


class TranscriptionFailed(RuntimeError):
    """Speech was heard but could not be transcribed: not the same as silence
    or speech meant for someone else (public issue #166)."""


class UnclearSpeech(TranscriptionFailed):
    """Speech remained uncertain after recognition."""


def stt_failure_reason(exc: BaseException) -> str:
    """A short reason for a failed transcription: a status code or the kind of
    failure, never the provider's response text."""
    import httpx

    if isinstance(exc, UnclearSpeech):
        return "unclear audio, please repeat the full command"
    if isinstance(exc, httpx.TimeoutException):
        return "timed out"
    if isinstance(exc, httpx.ConnectError):
        return "no server answered"
    if isinstance(exc, httpx.TransportError):
        return "network error"
    text = str(exc)
    if m := re.search(r"\bHTTP (\d{3})\b", text):
        return f"HTTP {m.group(1)}"
    if "no API key" in text:
        return "no API key"
    return type(exc).__name__


@dataclass
class VoicePipeline:
    stt: STT
    decider: Decider | None
    partial_every_s: float | None = 1.0  # None transcribes only completed utterances.
    act_threshold: float = 0.7
    min_words_for_intent: int = 4
    events: list[VoiceEvent] = field(default_factory=list)
    # Reasons of the final transcriptions that failed (stt_failure_reason).
    stt_failures: list[str] = field(default_factory=list)
    on_intent: Callable[[str], Awaitable[None] | None] | None = None
    on_final: Callable[[str], Awaitable[None] | None] | None = None
    hangover_ms: int = 500
    on_error: Callable[[str], None] | None = None
    keep_history: bool = True
    prepare_final: Callable[[str], str] | None = None
    decode_after_ms: int | None = None

    async def _addressed(self, text: str, partial: bool = False) -> tuple[float | None, float]:
        """P(addressed to agent). For partials, batch `intent_complete` in the
        same call and return the smaller of the two probabilities, so we only
        act early once the request itself is already clear."""
        if self.decider is None:
            return 1.0, 0.0
        questions = [dq.addressed_to_agent()]
        if partial:
            questions.append(INTENT_COMPLETE)
        t0 = time.perf_counter()
        try:
            answers = await asyncio.wait_for(self.decider.decide(questions, text=text), 5.0)
            probs = [a.probability for a in answers if a.probability is not None]
            return (min(probs) if probs else None), (time.perf_counter() - t0) * 1000
        except Exception:
            return None, (time.perf_counter() - t0) * 1000

    async def _emit(self, cb, text: str) -> None:
        if cb is None:
            return
        r = cb(text)
        if asyncio.iscoroutine(r):
            await r

    async def run(self, chunks: AsyncIterator[tuple[bytes, int]]) -> list[VoiceEvent]:
        start = time.monotonic()
        vad: EnergyVAD | None = None
        last_partial = 0.0
        self._fired = False
        pending: asyncio.Task | None = None
        pending_fired = False
        decoding: asyncio.Task | None = None
        obsolete = False

        async def partial(pcm: bytes, rate: int) -> None:
            nonlocal pending_fired
            t0 = time.perf_counter()
            try:
                text = clean_transcript(await self.stt.transcribe(pcm, rate))
            except Exception:
                return
            stt_ms = (time.perf_counter() - t0) * 1000
            ev = VoiceEvent("partial", text, time.monotonic() - start, stt_ms=stt_ms)
            self.events.append(ev)
            if self._fired or len(text.split()) < self.min_words_for_intent:
                return
            p, dms = await self._addressed(text, partial=True)
            if p is not None and p >= self.act_threshold and not self._fired:
                self._fired = True
                pending_fired = True
                self.events.append(VoiceEvent("intent", text, time.monotonic() - start, p, stt_ms, dms))
                await self._emit(self.on_intent, text)

        async def finish_utterance(pcm: bytes, rate: int) -> None:
            nonlocal pending, decoding, obsolete
            # Stop unpublished partials. An intent callback that already
            # started may need the final transcript before it can return.
            if pending is not None and not pending_fired:
                if pending.done():
                    await pending
                else:
                    pending.cancel()
                    await asyncio.gather(pending, return_exceptions=True)
                pending = None
            if decoding is not None and obsolete:
                await asyncio.gather(decoding, return_exceptions=True)
                decoding = None
            await self._final(pcm, rate, start, decoding)
            decoding = None
            obsolete = False
            self._fired = False

        try:
            async for pcm, rate in chunks:
                if vad is None:
                    vad = EnergyVAD(rate=rate, hangover_ms=self.hangover_ms)
                for ev in vad.feed(pcm):
                    if ev.kind == "start":
                        last_partial = time.monotonic()
                        self._fired = False
                    elif ev.kind == "speech":
                        # Overlap local recognition with the end pause. If the
                        # speaker continues, never dispatch the shorter text.
                        if self.decode_after_ms is not None:
                            if decoding is not None and vad.silence_ms == 0:
                                obsolete = True
                            if obsolete and decoding is not None and decoding.done():
                                await asyncio.gather(decoding, return_exceptions=True)
                                decoding = None
                                obsolete = False
                            if decoding is None and vad.silence_ms >= self.decode_after_ms:
                                decoding = asyncio.create_task(self.stt.transcribe(ev.pcm, rate))
                        if (
                            self.partial_every_s is not None
                            and time.monotonic() - last_partial >= self.partial_every_s
                            and (pending is None or pending.done())
                        ):
                            last_partial = time.monotonic()
                            pending_fired = False
                            pending = asyncio.create_task(partial(ev.pcm, rate))
                    elif ev.kind == "end":
                        await finish_utterance(ev.pcm, rate)
                        if not self.keep_history:
                            self.events.clear()
                            self.stt_failures.clear()
            if vad is not None:
                for ev in vad.flush():
                    await finish_utterance(ev.pcm, rate)
            if pending is not None:
                await pending
            return self.events
        finally:
            if decoding is not None:
                decoding.cancel()
                await asyncio.gather(decoding, return_exceptions=True)
            if pending is not None:
                pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    async def _final(self, pcm: bytes, rate: int, start: float, decoding: asyncio.Task | None = None) -> None:
        t0 = time.perf_counter()
        try:
            text = clean_transcript(await (decoding if decoding is not None else self.stt.transcribe(pcm, rate)))
        except Exception as exc:
            reason = stt_failure_reason(exc)
            self.stt_failures.append(reason)
            self.events.append(VoiceEvent("stt_error", reason, time.monotonic() - start))
            if self.on_error:
                self.on_error(reason)
            return
        stt_ms = (time.perf_counter() - t0) * 1000
        if text and self.prepare_final is not None:
            text = self.prepare_final(text)
        if not text:
            return
        fired = self._fired
        p, dms = (1.0, 0.0) if fired else await self._addressed(text)
        # p is None only when a configured decider failed or gave no answer:
        # fail closed, so speech nobody judged as addressed never starts a task.
        kind = "final" if (p is not None and p >= 0.5) else "ignored"
        self.events.append(VoiceEvent(kind, text, time.monotonic() - start, p, stt_ms, dms))
        if kind == "final":
            if not self._fired:
                self._fired = True
                await self._emit(self.on_intent, text)
            await self._emit(self.on_final, text)
