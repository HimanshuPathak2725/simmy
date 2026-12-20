"""Local English command recognition for the optional Windows voice launcher."""

from __future__ import annotations

import asyncio
import re
import time
from pathlib import Path

from .sources import resample
from .voice import UnclearSpeech

_PROMPT = "Windows voice commands: open, close, type, write, search, play, send a message."
_COMMUNICATION = re.compile(r"\b(?:message|text|call|email|send)\b", re.I)


class FastEnglish:
    name = "local Whisper tiny.en"
    last_ms = 0.0

    def __init__(self, path: Path, review_path: Path | None = None):
        self.model = self._load(path)
        self.review = self._load(review_path) if review_path else self.model
        if review_path:
            self.name += " with local speech review"

    @staticmethod
    def _load(path: Path):
        from faster_whisper import WhisperModel

        if not (path / "model.bin").is_file() or not (path / "tokenizer.json").is_file():
            raise ValueError(f"missing local English model in {path}")
        return WhisperModel(str(path), device="cpu", compute_type="int8", cpu_threads=6, local_files_only=True)

    @staticmethod
    def _recognize(model, samples, beam):
        segments, _ = model.transcribe(
            samples,
            language="en",
            beam_size=beam,
            temperature=0.0,
            initial_prompt=_PROMPT if beam == 1 else None,
            condition_on_previous_text=False,
            without_timestamps=True,
        )
        parts = list(segments)
        if not parts or any(s.no_speech_prob >= 0.65 for s in parts):
            return "", float("-inf")
        # Keep whole utterances together. Dropping one weak segment can
        # remove a condition or change who a command refers to.
        return "".join(s.text for s in parts).strip(), min(s.avg_logprob for s in parts)

    def _decode(self, pcm: bytes, rate: int) -> str:
        import numpy as np

        samples = np.frombuffer(resample(pcm, rate, 16000), dtype="<i2").astype(np.float32) / 32768.0
        # Remove microphone DC offset and gently lift quiet recordings.
        if not samples.size:
            return ""
        samples -= samples.mean()
        peak = float(np.abs(samples).max())
        if 0.005 < peak < 0.4:
            samples *= min(4.0, 0.4 / peak)
        text, score = self._recognize(self.model, samples, 1)
        if not text:
            return ""
        # Even a confident short phrase can contain a misheard recipient.
        # Re-decode the audio without the command prompt or any substitutions.
        if score < -0.45 or _COMMUNICATION.search(text):
            text, score = self._recognize(self.review, samples, 3)
            if not text or score <= -0.85:
                raise UnclearSpeech()
        return text

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        start = time.perf_counter()
        text = await asyncio.to_thread(self._decode, pcm, rate)
        self.last_ms = 1000 * (time.perf_counter() - start)
        return text
