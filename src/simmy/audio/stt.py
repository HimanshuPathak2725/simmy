"""Google Gemini speech-to-text (plus `fake:` for offline tests).

Specs:
  gemini:<model>   Google Gemini generateContent with inline WAV audio
  fake:<text>      returns fixed text (tests)

`stt_language` (config, `--stt-language`) is an ISO 639-1 code such as "es"
named in the Gemini transcription prompt; empty means detect automatically.
"""

from __future__ import annotations

import base64
import io
import math
import re
import time
import wave
from typing import Protocol

import httpx

from ..config import Config, ensure_gemini_base_url, split_spec
from ..providers._http import _safe_error_text, client

# Codes for the languages the docs and the app offer. Any ISO 639-1 code works.
LANGUAGES = {
    "en": "English",
    "es": "Spanish",
    "fr": "French",
    "de": "German",
    "pt": "Portuguese",
    "ar": "Arabic",
    "hi": "Hindi",
    "zh": "Chinese",
    "ja": "Japanese",
    "ko": "Korean",
    "ru": "Russian",
    "it": "Italian",
    "nl": "Dutch",
    "pl": "Polish",
    "tr": "Turkish",
    "uk": "Ukrainian",
}
_CODE = re.compile(r"^[a-z]{2,3}$")


def normalize_language(code: str | None) -> str:
    """ "es", "ES", "pt-BR", "pt_BR" -> "es", "es", "pt", "pt". "" or "auto" -> ""."""
    raw = (code or "").strip().lower().replace("_", "-")
    if raw in {"", "auto", "detect"}:
        return ""
    base = raw.split("-", 1)[0]
    if not _CODE.match(base):
        raise ValueError(f"unknown language {code!r}: use an ISO 639-1 code such as es, fr or pt-BR, or auto")
    return base


def language_name(code: str | None) -> str:
    base = normalize_language(code)
    return LANGUAGES.get(base, base)


VENDOR_LABELS = {"gemini": "Gemini"}


class MissingSTTKey(RuntimeError):
    """The configured speech-to-text vendor has no key."""

    def __init__(self, name: str):
        super().__init__(f"no API key for STT {name}")
        vendor = split_spec(name)[0]
        self.vendor_label = VENDOR_LABELS.get(vendor, vendor)


class AudioTooLong(RuntimeError):
    """The speech service takes shorter audio than this. Nothing was sent."""

    def __init__(self, vendor_label: str, seconds: float, limit_s: float):
        super().__init__(
            f"{vendor_label} speech-to-text takes at most {limit_s:.0f} s at a time; "
            f"this was {math.ceil(seconds)} s, so nothing was sent"
        )
        self.vendor_label, self.seconds, self.limit_s = vendor_label, seconds, limit_s


class STT(Protocol):
    name: str

    async def transcribe(self, pcm: bytes, rate: int) -> str: ...


def pcm_to_wav(pcm: bytes, rate: int) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(pcm)
    return buf.getvalue()


def pcm_seconds(pcm: bytes, rate: int) -> float:
    """Length of 16-bit mono PCM."""
    return len(pcm) / (2 * rate) if rate > 0 else 0.0


class GeminiTranscription:
    _PROMPT = "Transcribe this audio verbatim. Return only the spoken words, or an empty string if there is no speech."

    def __init__(self, model: str, api_key: str | None, base_url: str, language: str = ""):
        self.model = (model or "gemini-3.5-flash-lite").removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        self.language = normalize_language(language)
        self.last_ms = 0.0

    @property
    def prompt(self) -> str:
        if not self.language:
            return self._PROMPT
        return f"The speaker uses {language_name(self.language)}. " + self._PROMPT

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        if not self._key:
            raise MissingSTTKey(self.name)
        audio_b64 = base64.b64encode(pcm_to_wav(pcm, rate)).decode("ascii")
        payload = {
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
                        {"text": self.prompt},
                    ],
                }
            ],
            "generationConfig": {"temperature": 0.0, "maxOutputTokens": 256},
        }
        t0 = time.perf_counter()
        resp = await client(self.base_url).post(
            f"{self.base_url}/models/{self.model}:generateContent",
            headers={"x-goog-api-key": self._key, "content-type": "application/json"},
            json=payload,
            timeout=httpx.Timeout(30.0),
        )
        self.last_ms = (time.perf_counter() - t0) * 1000
        if resp.status_code == 429:
            raise RuntimeError(
                "Gemini Free Tier rate limit or quota reached during voice transcription (HTTP 429). "
                "Simmy stopped instead of switching providers. Wait a moment and try again."
            )
        if resp.status_code >= 400:
            raise RuntimeError(f"STT HTTP {resp.status_code}: {_safe_error_text(resp.content, 200)}")
        parts = [
            part.get("text", "")
            for cand in resp.json().get("candidates", [])
            for part in cand.get("content", {}).get("parts", [])
            if part.get("text") and not part.get("thought")
        ]
        return "".join(parts).strip()


class FakeSTT:
    def __init__(self, text: str = ""):
        self.text = text
        self.name = "fake"
        self.calls = 0

    async def transcribe(self, pcm: bytes, rate: int) -> str:
        self.calls += 1
        # Partial transcripts grow with audio length, like a real recognizer.
        words = self.text.split()
        secs = len(pcm) / 2 / rate
        n = max(1, min(len(words), int(secs * 3)))
        return " ".join(words[:n])


def voice_stays_local(config: Config) -> bool:
    """Simmy uses Google Gemini for voice transcription (no local speech models)."""
    return False


def make_stt(spec: str, config: Config) -> STT:
    vendor, model = split_spec(spec)
    language = getattr(config, "stt_language", "")
    if vendor == "fake":
        return FakeSTT(model)
    if vendor == "gemini":
        base = config.base_url("gemini")
        if getattr(config, "gemini_only", False):
            ensure_gemini_base_url(base)
        return GeminiTranscription(model, config.api_key("gemini"), base, language)
    raise ValueError(
        f"Simmy uses Google Gemini for optional voice transcription (gemini:gemini-3.5-flash-lite); "
        f"STT backend {spec!r} is disabled (no local speech models or non-Gemini providers)."
    )
