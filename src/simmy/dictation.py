"""Hold-to-Dictate & Polish Anywhere engine for Simmy (Google Gemini Free Tier only).

Pure-Python, 100% offline-testable dictation pipeline:
1. ``TERMINAL_PROCESS_NAMES`` and ``strip_terminal_newlines`` prevent dictated
   newlines from auto-executing shell commands in terminal windows.
2. ``looks_like_dangerous_shell`` flags destructive shell snippets before any
   text is auto-inserted.
3. ``GeminiDictationPolisher`` performs a single stateless HTTPS POST to
   Google's official ``generativelanguage.googleapis.com`` endpoint (enforced
   via ``ensure_gemini_base_url``), encoding 16-bit mono PCM as inline WAV,
   cascading across fallback Gemini models on HTTP 429/503/504, and scrubbing
   secrets from all error paths.
4. ``DictationController`` manages the ``idle`` -> ``recording`` -> ``polishing``
   lifecycle with password-field fail-closed refusal, a 60-second RAM buffer
   cap, local short-clip and silence rejection (0 API calls burned), UIPI
   elevated clipboard fallback, and automatic insert-to-copy fallback.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import json
import math
import re
import sys
import threading
from array import array
from dataclasses import dataclass
from typing import Any, Callable, Literal, Mapping, Sequence

import httpx

from .audio.stt import pcm_seconds, pcm_to_wav
from .config import (
    DEFAULT_BASE_URLS,
    PERMITTED_GEMINI_PLANNER_MODELS,
    Config,
    ensure_gemini_base_url,
)
from .providers.gemini import default_thinking
from .redact import MARK, redact

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

DEFAULT_GEMINI_BASE_URL: str = DEFAULT_BASE_URLS["gemini"]
DEFAULT_DICTATION_MODEL: str = "gemini-3.5-flash-lite"
DEFAULT_FALLBACK_MODELS: tuple[str, ...] = ("gemini-3.1-flash-lite",)
DEFAULT_SAMPLE_RATE: int = 16_000
MIN_DICTATION_SECONDS: float = 0.25
MAX_DICTATION_SECONDS: float = 60.0
MAX_PCM_BYTES: int = int(MAX_DICTATION_SECONDS * DEFAULT_SAMPLE_RATE * 2)  # 1,920,000 bytes
DEFAULT_SILENCE_RMS_THRESHOLD: float = 100.0
MAX_DICTATION_TEXT_CHARS: int = 4000

DictationState = Literal["idle", "recording", "polishing"]

TERMINAL_PROCESS_NAMES: frozenset[str] = frozenset(
    {
        "windowsterminal.exe",
        "wt.exe",
        "powershell.exe",
        "pwsh.exe",
        "cmd.exe",
        "conhost.exe",
        "openconsole.exe",
        "mintty.exe",
        "alacritty.exe",
        "wezterm-gui.exe",
        "wezterm.exe",
        "hyper.exe",
        "wsl.exe",
        "bash.exe",
        "git-bash.exe",
        "ubuntu.exe",
        "putty.exe",
        "conemu.exe",
        "conemu64.exe",
        "cmder.exe",
        "kitty.exe",
        "tabby.exe",
    }
)
_TERMINAL_PROCESS_STEMS: frozenset[str] = frozenset(name.removesuffix(".exe") for name in TERMINAL_PROCESS_NAMES)

DICTATION_POLISH_PROMPT: str = (
    "Transcribe this spoken audio cleanly and accurately. "
    "Support English and Hinglish (Hindi-English code-switching) seamlessly, "
    "preserving the speaker's exact intent, technical terms, and natural language mix "
    "without translating Hinglish into formal English unless clearly spoken that way. "
    "Remove filler words (such as 'uh', 'um', 'ah', 'er', 'like', 'you know') and "
    "stammering or false starts. "
    "Fix punctuation, spacing, and capitalization. "
    "Return ONLY the final polished text with no commentary, quotes, or markdown. "
    "If the audio contains only silence or background noise, return an empty string."
)

# Strip C0/C1 control chars (preserving tab and newline) and Unicode BiDi overrides.
_CONTROL_STRIP_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e-\u200f\u061c]")
_NEWLINE_COLLAPSE_RE = re.compile(r"[ \t]*\n+[ \t]*")

# Deterministic destructive-shell patterns (order: more specific rules first).
_DANGEROUS_SHELL_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"\brm\s+(?:-[a-z]*r[a-z]*f[a-z]*|-[a-z]*f[a-z]*r[a-z]*|"
            r"(?:-r|--recursive)\s+(?:-f|--force)|(?:-f|--force)\s+(?:-r|--recursive))\b",
            re.I,
        ),
        "destructive recursive file deletion (rm -rf)",
    ),
    (
        re.compile(r"\b(?:remove-item|ri)\b[^\r\n;|&]*\s-recurse\b", re.I),
        "destructive PowerShell recursive removal (Remove-Item -Recurse)",
    ),
    (
        re.compile(r"\b(?:rmdir|rd)(?:\.exe)?\s+[^\r\n;|&]*/s(?=\s|$|/)", re.I),
        "destructive Windows recursive directory deletion (rmdir /s)",
    ),
    (
        re.compile(
            r"\b(?:del|erase)(?:\.exe)?\s+[^\r\n;|&]*"
            r"(?:/f(?=\s|$|/)[^\r\n;|&]*/s(?=\s|$|/)|/s(?=\s|$|/)[^\r\n;|&]*/f(?=\s|$|/))",
            re.I,
        ),
        "destructive Windows file deletion (del /f /s)",
    ),
    (
        re.compile(r"\breg(?:\.exe)?\s+delete\b", re.I),
        "Windows Registry deletion (reg delete)",
    ),
    (
        re.compile(r"\bformat(?:\.com|\.exe)?\s+(?:[a-z]:|/[a-z])|\bformat-volume\b", re.I),
        "disk formatting command (format)",
    ),
    (
        re.compile(r"\bdiskpart(?:\.exe)?\b", re.I),
        "disk partitioning utility (diskpart)",
    ),
    (
        re.compile(
            r"\b(?:curl|wget)(?:\.exe)?\b[^\r\n]*\|\s*(?:(?:ba|z|da|a|k)?sh|pwsh|powershell|iex)\b",
            re.I,
        ),
        "remote script pipe-to-shell execution (curl | sh)",
    ),
    (
        re.compile(
            r"\b(?:irm|iwr|invoke-restmethod|invoke-webrequest)\b[^\r\n]*\|\s*(?:iex|invoke-expression)\b",
            re.I,
        ),
        "remote PowerShell download-and-execute (irm | iex)",
    ),
    (
        re.compile(
            r"\biex\s*(?:\(|\s+(?:irm|iwr|invoke-restmethod|invoke-webrequest)\b)",
            re.I,
        ),
        "PowerShell download-and-execute (iex)",
    ),
    (
        re.compile(r"\binvoke-expression\b", re.I),
        "dynamic PowerShell execution (Invoke-Expression)",
    ),
    (
        re.compile(
            r"\b(?:powershell|pwsh)(?:\.exe)?\b[^\r\n;|&]*\s+"
            r"(?:-(?:encodedcommand|enc|ec)\b|-e\s+['\"]?[A-Za-z0-9+/]{4,}={0,2}['\"]?(?=\s|$|[;|&]))",
            re.I,
        ),
        "encoded PowerShell command execution (powershell -EncodedCommand)",
    ),
    (
        re.compile(r"\bshutdown(?:\.exe)?\s+(?:/|-[srhtf]\b)|\bstop-computer\b", re.I),
        "system shutdown or reboot command (shutdown)",
    ),
    (
        re.compile(r"\bbcdedit(?:\.exe)?\b", re.I),
        "boot configuration modification (bcdedit)",
    ),
)


# ---------------------------------------------------------------------------
# Pure Helpers
# ---------------------------------------------------------------------------


def _process_basename(process_name: str) -> str:
    """Extract lowercase executable basename across both Windows and POSIX paths."""
    if not isinstance(process_name, str):
        return ""
    raw = process_name.strip().strip('"').strip("'")
    if not raw:
        return ""
    return raw.replace("\\", "/").rsplit("/", 1)[-1].strip().lower()


def is_terminal_process(process_name: str) -> bool:
    """Return True if ``process_name`` refers to a known terminal emulator or shell."""
    base = _process_basename(process_name)
    if not base:
        return False
    return base in TERMINAL_PROCESS_NAMES or base in _TERMINAL_PROCESS_STEMS


def sanitize_dictation_text(text: str) -> str:
    """Strip C0/C1 control characters and Unicode BiDi overrides, capped at 4000 chars."""
    if not isinstance(text, str):
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _CONTROL_STRIP_RE.sub("", normalized)
    return cleaned[:MAX_DICTATION_TEXT_CHARS]


def strip_terminal_newlines(text: str, process_name: str = "") -> str:
    """Prevent terminal auto-execution by flattening newlines for terminal processes.

    If the basename of ``process_name`` (case-insensitive) is in
    ``TERMINAL_PROCESS_NAMES``, strips trailing ``\\r``/``\\n`` and replaces
    internal newlines with single spaces. Otherwise strips outer whitespace
    cleanly while preserving internal line breaks.
    """
    if not isinstance(text, str):
        return ""
    if is_terminal_process(process_name):
        normalized = (
            text.replace("\r\n", "\n")
            .replace("\r", "\n")
            .replace("\u0085", "\n")
            .replace("\u2028", "\n")
            .replace("\u2029", "\n")
        )
        stripped = normalized.strip()
        return _NEWLINE_COLLAPSE_RE.sub(" ", stripped)
    return text.strip()


def looks_like_dangerous_shell(text: str) -> str | None:
    """Return a short human reason if ``text`` matches a destructive shell snippet, else ``None``."""
    if not isinstance(text, str) or not text.strip():
        return None
    for pattern, reason in _DANGEROUS_SHELL_PATTERNS:
        if pattern.search(text):
            return reason
    return None


def pcm16_rms(pcm: bytes) -> float:
    """Compute RMS amplitude for 16-bit signed little-endian mono PCM (pure Python)."""
    n_samples = len(pcm) // 2
    if n_samples <= 0:
        return 0.0
    samples = array("h")
    samples.frombytes(pcm[: n_samples * 2])
    if sys.byteorder != "little":
        samples.byteswap()
    sum_sq = sum(s * s for s in samples)
    return math.sqrt(sum_sq / n_samples)


def _encode_pcm_wav_b64(pcm: bytes, rate: int) -> str:
    """Encode 16-bit mono PCM as base64 WAV (offloaded via asyncio.to_thread)."""
    wav_bytes = pcm_to_wav(pcm, rate)
    return base64.b64encode(wav_bytes).decode("ascii")


def _normalize_model_name(raw: str, default: str = DEFAULT_DICTATION_MODEL) -> str:
    cleaned = (raw or default).strip()
    if ":" in cleaned:
        _, _, cleaned = cleaned.partition(":")
    return cleaned.removeprefix("models/").strip() or default


def _validate_dictation_model(raw: str) -> str:
    """Validate and normalize a Gemini dictation model against PERMITTED_GEMINI_PLANNER_MODELS."""
    if not isinstance(raw, str):
        raise ValueError(f"Invalid Gemini dictation model: {raw!r}")
    text = raw.strip()
    if not text:
        raise ValueError("Gemini dictation model must be a non-empty permitted model ID.")
    if any(ch in text for ch in ("?", "#", "&", "\\", "\r", "\n")) or ".." in text:
        raise ValueError(f"Disallowed path or query characters in Gemini dictation model: {raw!r}")
    if ":" in text:
        vendor, _, rest = text.partition(":")
        if vendor.strip().lower() != "gemini":
            raise ValueError(f"Simmy GeminiDictationPolisher only permits Gemini models, got vendor {vendor!r}.")
        text = rest.strip()
    cleaned = text.removeprefix("models/").strip()
    if "/" in cleaned or cleaned not in PERMITTED_GEMINI_PLANNER_MODELS:
        raise ValueError(
            f"Disallowed Gemini dictation model {raw!r}; permitted models: {', '.join(PERMITTED_GEMINI_PLANNER_MODELS)}"
        )
    return cleaned


def _scrub_secret(text: str, secret: str) -> str:
    if not text:
        return ""
    extra = (secret,) if secret else ()
    scrubbed = redact(text, extra)
    if secret and len(secret) >= 6 and secret in scrubbed:
        scrubbed = scrubbed.replace(secret, MARK)
    return scrubbed


def _extract_error_detail(resp: httpx.Response, secret: str, limit: int = 300) -> str:
    raw = resp.text
    try:
        body = resp.json()
        err = body.get("error", body) if isinstance(body, Mapping) else body
        if isinstance(err, list) and err and isinstance(err[0], Mapping):
            err = err[0].get("error", err[0])
        if isinstance(err, Mapping):
            code = err.get("status") or err.get("code") or ""
            msg = err.get("message") or ""
            raw = f"{code}: {msg}".strip(": ") if (code or msg) else json.dumps(dict(err))
        else:
            raw = str(err)
    except ValueError:
        pass
    return _scrub_secret(raw, secret)[:limit]


def _extract_candidate_text(data: Mapping[str, Any]) -> str:
    parts: list[str] = []
    for cand in data.get("candidates") or ():
        if not isinstance(cand, Mapping):
            continue
        content = cand.get("content")
        if not isinstance(content, Mapping):
            continue
        for part in content.get("parts") or ():
            if not isinstance(part, Mapping) or part.get("thought"):
                continue
            txt = part.get("text")
            if isinstance(txt, str) and txt:
                parts.append(txt)
    return "".join(parts).strip()


async def _maybe_await(val: Any) -> Any:
    if inspect.isawaitable(val):
        return await val
    return val


async def _invoke_quota_record(
    quota_record_fn: Callable[..., Any] | None,
    model_used: str,
    *,
    rate_limited: bool = False,
) -> None:
    if quota_record_fn is None:
        return
    try:
        sig = inspect.signature(quota_record_fn)
        params = list(sig.parameters.values())
        has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in params)
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params)
        accepts_rate_limited = has_varkw or "rate_limited" in sig.parameters
        positional = [
            p for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
        ]
        kwargs: dict[str, Any] = {"rate_limited": rate_limited} if accepts_rate_limited else {}
        args: tuple[Any, ...] = (model_used,) if (has_varargs or len(positional) >= 1) else ()
        is_async = inspect.iscoroutinefunction(quota_record_fn)
        if is_async:
            await quota_record_fn(*args, **kwargs)
        else:
            res = await asyncio.to_thread(quota_record_fn, *args, **kwargs)
            if inspect.isawaitable(res):
                await res
    except Exception:
        # Never break dictation because an accounting callback failed.
        return


# ---------------------------------------------------------------------------
# Result Dataclass & Refusal Error
# ---------------------------------------------------------------------------


class DictationRefusal(RuntimeError):
    """Raised by an insert callback to refuse insertion without clipboard fallback."""


@dataclass
class DictationResult:
    """Structured result of a single dictation polish/insert cycle."""

    ok: bool
    text: str = ""
    raw_seconds: float = 0.0
    inserted: bool = False
    copied_fallback: bool = False
    dangerous_shell_reason: str | None = None
    rate_limited: bool = False
    error: str = ""
    model_used: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "text": self.text,
            "raw_seconds": self.raw_seconds,
            "inserted": self.inserted,
            "copied_fallback": self.copied_fallback,
            "dangerous_shell_reason": self.dangerous_shell_reason,
            "rate_limited": self.rate_limited,
            "error": self.error,
            "model_used": self.model_used,
        }


# ---------------------------------------------------------------------------
# Gemini Dictation Polisher
# ---------------------------------------------------------------------------


class GeminiDictationPolisher:
    """Stateless Google Gemini Free Tier audio transcription and polish client."""

    def __init__(
        self,
        api_key: str | None = None,
        *,
        model: str = DEFAULT_DICTATION_MODEL,
        base_url: str | None = None,
        config: Config | None = None,
        http_client: httpx.AsyncClient | None = None,
        fallback_models: Sequence[str] = DEFAULT_FALLBACK_MODELS,
        prompt: str = DICTATION_POLISH_PROMPT,
        timeout_s: float = 30.0,
        temperature: float = 0.1,
        max_output_tokens: int = 512,
        cascade_on_error: bool = True,
    ) -> None:
        if config is not None and not getattr(config, "gemini_only", True):
            raise ValueError("Simmy GeminiDictationPolisher requires Config.gemini_only=True")

        if base_url is not None:
            resolved_base = base_url.strip().rstrip("/")
        elif config is not None:
            resolved_base = (config.base_url("gemini") or DEFAULT_GEMINI_BASE_URL).strip().rstrip("/")
        else:
            resolved_base = DEFAULT_GEMINI_BASE_URL.rstrip("/")

        ensure_gemini_base_url(resolved_base)

        resolved_model = _validate_dictation_model(model)
        seen = {resolved_model}
        fb_list: list[str] = []
        for fb in fallback_models:
            norm = _validate_dictation_model(fb)
            if norm not in seen:
                seen.add(norm)
                fb_list.append(norm)

        resolved_key = api_key if api_key is not None else (config.api_key("gemini") if config is not None else None)

        self.base_url: str = resolved_base
        self.model: str = resolved_model
        self.fallback_models: tuple[str, ...] = tuple(fb_list)
        self._api_key: str | None = resolved_key
        self._http_client: httpx.AsyncClient | None = http_client
        self.prompt: str = prompt or DICTATION_POLISH_PROMPT
        self.timeout_s: float = float(timeout_s)
        self.temperature: float = float(temperature)
        self.max_output_tokens: int = int(max_output_tokens)
        self.cascade_on_error: bool = bool(cascade_on_error)

    def _build_payload_from_b64(
        self,
        audio_b64: str,
        *,
        model: str | None = None,
        include_thinking: bool = True,
    ) -> dict[str, Any]:
        target_model = model or self.model
        gen_cfg: dict[str, Any] = {
            "temperature": self.temperature,
            "maxOutputTokens": self.max_output_tokens,
        }
        if include_thinking:
            thinking = default_thinking(target_model)
            if thinking:
                gen_cfg["thinkingConfig"] = dict(thinking)
        return {
            "systemInstruction": {"parts": [{"text": self.prompt}]},
            "contents": [
                {
                    "role": "user",
                    "parts": [
                        {"inline_data": {"mime_type": "audio/wav", "data": audio_b64}},
                        {"text": "Transcribe and polish this spoken dictation."},
                    ],
                }
            ],
            "generationConfig": gen_cfg,
        }

    def build_payload(
        self,
        pcm: bytes,
        rate: int = DEFAULT_SAMPLE_RATE,
        *,
        model: str | None = None,
        include_thinking: bool = True,
    ) -> dict[str, Any]:
        """Encode 16-bit mono PCM as WAV and construct a Gemini ``generateContent`` payload."""
        audio_b64 = _encode_pcm_wav_b64(pcm, rate)
        return self._build_payload_from_b64(audio_b64, model=model, include_thinking=include_thinking)

    async def _send_post(
        self,
        url: str,
        headers: dict[str, str],
        payload: dict[str, Any],
    ) -> httpx.Response:
        if self._http_client is not None:
            return await self._http_client.post(url, headers=headers, json=payload, timeout=self.timeout_s)
        async with httpx.AsyncClient(timeout=self.timeout_s) as http:
            return await http.post(url, headers=headers, json=payload)

    async def polish(self, pcm: bytes, rate: int = DEFAULT_SAMPLE_RATE) -> DictationResult:
        """Transcribe and polish 16-bit mono PCM via Google Gemini Free Tier."""
        raw_seconds = round(pcm_seconds(pcm, rate), 3) if pcm and rate > 0 else 0.0
        if not pcm or rate <= 0:
            return DictationResult(ok=False, raw_seconds=raw_seconds, error="No audio data provided.")
        if not self._api_key:
            return DictationResult(
                ok=False,
                raw_seconds=raw_seconds,
                error="No Gemini API key configured (set GEMINI_API_KEY).",
            )

        ensure_gemini_base_url(self.base_url)

        audio_b64 = await asyncio.to_thread(_encode_pcm_wav_b64, pcm, rate)
        headers = {
            "x-goog-api-key": self._api_key,
            "content-type": "application/json",
        }

        candidates: tuple[str, ...] = (self.model, *self.fallback_models) if self.cascade_on_error else (self.model,)

        last_error = ""
        last_rate_limited = False
        last_model = self.model

        for idx, model_name in enumerate(candidates):
            last_model = model_name
            has_next = idx + 1 < len(candidates)
            url = f"{self.base_url}/models/{model_name}:generateContent"
            payload = self._build_payload_from_b64(audio_b64, model=model_name, include_thinking=True)

            try:
                resp = await self._send_post(url, headers, payload)
            except httpx.HTTPError as exc:
                last_error = _scrub_secret(f"Gemini dictation network error: {exc}", self._api_key)
                last_rate_limited = False
                if has_next:
                    continue
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    rate_limited=False,
                    error=last_error,
                    model_used=model_name,
                )

            # Retry once on the same model without thinkingConfig if the model rejects thinking.
            if resp.status_code == 400 and "thinkingConfig" in payload["generationConfig"]:
                detail = _extract_error_detail(resp, self._api_key)
                if "thinking" in detail.lower():
                    retry_payload = self._build_payload_from_b64(audio_b64, model=model_name, include_thinking=False)
                    try:
                        resp = await self._send_post(url, headers, retry_payload)
                    except httpx.HTTPError as exc:
                        last_error = _scrub_secret(f"Gemini dictation network error: {exc}", self._api_key)
                        last_rate_limited = False
                        if has_next:
                            continue
                        return DictationResult(
                            ok=False,
                            raw_seconds=raw_seconds,
                            rate_limited=False,
                            error=last_error,
                            model_used=model_name,
                        )

            if resp.status_code == 429:
                detail = _extract_error_detail(resp, self._api_key)
                retry_after = (resp.headers.get("retry-after") or "").strip()
                suffix = f" (retry-after: {retry_after}s)" if retry_after else ""
                last_rate_limited = True
                last_error = (
                    f"Gemini Free Tier rate limit or quota reached (HTTP 429){suffix}. "
                    f"Simmy stayed strictly on Gemini Free Tier. {detail}"
                ).strip()
                if has_next:
                    continue
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    rate_limited=True,
                    error=last_error,
                    model_used=model_name,
                )

            if resp.status_code in (503, 504):
                detail = _extract_error_detail(resp, self._api_key)
                last_rate_limited = False
                last_error = f"Gemini temporary overload (HTTP {resp.status_code}): {detail}".strip()
                if has_next:
                    continue
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    rate_limited=False,
                    error=last_error,
                    model_used=model_name,
                )

            if resp.status_code >= 400:
                detail = _extract_error_detail(resp, self._api_key)
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    rate_limited=False,
                    error=f"Gemini HTTP {resp.status_code}: {detail}".strip(),
                    model_used=model_name,
                )

            try:
                data = resp.json()
            except ValueError as exc:
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error=_scrub_secret(f"Invalid JSON from Gemini dictation: {exc}", self._api_key),
                    model_used=model_name,
                )

            if isinstance(data, Mapping) and "error" in data:
                err_obj = data["error"] if isinstance(data["error"], Mapping) else {}
                status = str(err_obj.get("status") or "")
                detail = _extract_error_detail(resp, self._api_key)
                if status == "RESOURCE_EXHAUSTED":
                    last_rate_limited = True
                    last_error = f"Gemini Free Tier quota exhausted (RESOURCE_EXHAUSTED): {detail}".strip()
                    if has_next:
                        continue
                    return DictationResult(
                        ok=False,
                        raw_seconds=raw_seconds,
                        rate_limited=True,
                        error=last_error,
                        model_used=model_name,
                    )
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error=f"Gemini error: {detail}".strip(),
                    model_used=model_name,
                )

            text = _extract_candidate_text(data) if isinstance(data, Mapping) else ""
            return DictationResult(
                ok=True,
                text=text,
                raw_seconds=raw_seconds,
                model_used=model_name,
            )

        return DictationResult(
            ok=False,
            raw_seconds=raw_seconds,
            rate_limited=last_rate_limited,
            error=last_error or "Gemini dictation failed.",
            model_used=last_model,
        )

    async def __call__(self, pcm: bytes, rate: int = DEFAULT_SAMPLE_RATE) -> DictationResult:
        return await self.polish(pcm, rate)


# ---------------------------------------------------------------------------
# Dictation State-Machine Controller
# ---------------------------------------------------------------------------


class DictationController:
    """Thread-safe controller for Hold-to-Dictate & Polish Anywhere."""

    def __init__(
        self,
        *,
        polisher: GeminiDictationPolisher | None = None,
        config: Config | None = None,
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        min_seconds: float = MIN_DICTATION_SECONDS,
        max_seconds: float = MAX_DICTATION_SECONDS,
        silence_rms_threshold: float = DEFAULT_SILENCE_RMS_THRESHOLD,
    ) -> None:
        self._polisher: GeminiDictationPolisher | None = polisher
        self._config: Config | None = config
        self._lock = threading.Lock()
        self._sample_rate: int = max(1, int(sample_rate))
        self.min_seconds: float = max(0.0, float(min_seconds))
        self._max_seconds: float = max(1.0, float(max_seconds))
        self._max_pcm_bytes: int = self._compute_max_pcm_bytes(self._max_seconds, self._sample_rate)
        self.silence_rms_threshold: float = max(0.0, float(silence_rms_threshold))

        self._state: DictationState = "idle"
        self._buffer = bytearray()
        self._buffer_capped: bool = False
        self._target_hwnd: int = 0
        self._target_process: str = ""
        self._generation: int = 0

    @staticmethod
    def _compute_max_pcm_bytes(max_seconds: float, rate: int) -> int:
        raw_cap = int(round(max_seconds * rate * 2))
        return max(2, raw_cap - (raw_cap % 2))

    @property
    def sample_rate(self) -> int:
        with self._lock:
            return self._sample_rate

    @sample_rate.setter
    def sample_rate(self, value: int) -> None:
        self.set_sample_rate(value)

    @property
    def max_seconds(self) -> float:
        with self._lock:
            return self._max_seconds

    @max_seconds.setter
    def max_seconds(self, value: float) -> None:
        with self._lock:
            self._max_seconds = max(1.0, float(value))
            self._max_pcm_bytes = self._compute_max_pcm_bytes(self._max_seconds, self._sample_rate)

    @property
    def max_pcm_bytes(self) -> int:
        with self._lock:
            return self._max_pcm_bytes

    @max_pcm_bytes.setter
    def max_pcm_bytes(self, value: int) -> None:
        with self._lock:
            raw = int(value)
            self._max_pcm_bytes = max(2, raw - (raw % 2))

    def set_sample_rate(self, rate: int) -> int:
        """Thread-safely update the capture sample rate and recompute max PCM byte cap."""
        clean_rate = int(rate)
        if clean_rate <= 0:
            raise ValueError(f"sample_rate must be a positive integer, got {rate!r}")
        with self._lock:
            self._sample_rate = clean_rate
            self._max_pcm_bytes = self._compute_max_pcm_bytes(self._max_seconds, clean_rate)
            return self._sample_rate

    @property
    def state(self) -> DictationState:
        with self._lock:
            return self._state

    @property
    def is_recording(self) -> bool:
        return self.state == "recording"

    @property
    def is_polishing(self) -> bool:
        return self.state == "polishing"

    @property
    def target_hwnd(self) -> int:
        with self._lock:
            return self._target_hwnd

    @property
    def target_process(self) -> str:
        with self._lock:
            return self._target_process

    @property
    def buffered_bytes(self) -> int:
        with self._lock:
            return len(self._buffer)

    @property
    def buffered_seconds(self) -> float:
        with self._lock:
            return len(self._buffer) / (2 * self._sample_rate)

    @property
    def buffer_capped(self) -> bool:
        with self._lock:
            return self._buffer_capped

    def start(
        self,
        target_hwnd: int = 0,
        *,
        target_process: str = "",
        is_password: bool = False,
        sample_rate: int | None = None,
    ) -> dict[str, Any]:
        """Begin PCM capture for dictation, failing closed on password fields."""
        clean_rate: int | None = None
        if sample_rate is not None:
            clean_rate = int(sample_rate)
            if clean_rate <= 0:
                raise ValueError(f"sample_rate must be a positive integer, got {sample_rate!r}")

        if is_password:
            with self._lock:
                cur_state = self._state
            return {
                "ok": False,
                "state": cur_state,
                "error": "Refused: focused field is a password input.",
            }

        with self._lock:
            if self._state == "polishing":
                return {
                    "ok": False,
                    "state": self._state,
                    "error": "Dictation is currently polishing a previous recording.",
                }
            if self._state == "recording":
                return {
                    "ok": False,
                    "state": self._state,
                    "error": "Dictation is already recording.",
                }
            if clean_rate is not None:
                self._sample_rate = clean_rate
                self._max_pcm_bytes = self._compute_max_pcm_bytes(self._max_seconds, clean_rate)
            self._buffer.clear()
            self._buffer_capped = False
            self._target_hwnd = int(target_hwnd or 0)
            self._target_process = str(target_process or "")
            self._state = "recording"
            self._generation += 1
            return {
                "ok": True,
                "state": self._state,
                "target_hwnd": self._target_hwnd,
                "target_process": self._target_process,
                "sample_rate": self._sample_rate,
                "max_pcm_bytes": self._max_pcm_bytes,
            }

    def feed_pcm(self, chunk: bytes) -> int:
        """Append 16-bit mono PCM bytes while recording, capped at ``max_pcm_bytes``."""
        if not chunk:
            return 0
        with self._lock:
            if self._state != "recording":
                return 0
            remaining = self._max_pcm_bytes - len(self._buffer)
            if remaining <= 0:
                self._buffer_capped = True
                return 0
            if len(chunk) > remaining:
                take = remaining - (remaining % 2)
                if take > 0:
                    self._buffer.extend(chunk[:take])
                self._buffer_capped = True
                return take
            self._buffer.extend(chunk)
            return len(chunk)

    def cancel(self) -> None:
        """Clear accumulated PCM audio and reset state back to ``idle``."""
        with self._lock:
            self._buffer.clear()
            self._buffer_capped = False
            self._target_hwnd = 0
            self._target_process = ""
            self._state = "idle"
            self._generation += 1

    def _finish_reset(self, expected_generation: int) -> None:
        with self._lock:
            if self._generation == expected_generation:
                self._state = "idle"
                self._target_hwnd = 0
                self._target_process = ""

    def _is_cancelled(self, expected_generation: int) -> bool:
        with self._lock:
            return self._generation != expected_generation

    async def finish(
        self,
        *,
        polish_fn: Callable[[bytes, int], Any] | None = None,
        insert_fn: Callable[[str], Any] | None = None,
        copy_fn: Callable[[str], Any] | None = None,
        is_elevated: bool = False,
        quota_record_fn: Callable[..., Any] | None = None,
    ) -> DictationResult:
        """Finalize recording, polish via Gemini, check safety, and insert or copy."""
        with self._lock:
            if self._state != "recording":
                return DictationResult(
                    ok=False,
                    error=f"Cannot finish dictation while state is {self._state!r}.",
                )
            pcm = bytes(self._buffer)
            sample_rate = self._sample_rate
            target_process = self._target_process
            gen = self._generation
            self._buffer.clear()
            self._buffer_capped = False
            self._state = "polishing"

        secs = pcm_seconds(pcm, sample_rate)
        raw_seconds = round(secs, 3)

        try:
            # Local zero-API pre-flight checks: short clip and silence.
            if secs < self.min_seconds:
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error=f"Clip too short ({secs:.2f}s < {self.min_seconds:.2f}s); skipped without API call.",
                )

            rms = await asyncio.to_thread(pcm16_rms, pcm)
            if rms < self.silence_rms_threshold:
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error="Silence detected; skipped without API call.",
                )

            # Resolve polisher callable.
            polisher_callable: Callable[[bytes, int], Any]
            if polish_fn is not None:
                polisher_callable = polish_fn
                default_model = self._polisher.model if self._polisher is not None else DEFAULT_DICTATION_MODEL
            else:
                if self._polisher is None:
                    self._polisher = GeminiDictationPolisher(config=self._config)
                polisher_callable = self._polisher.polish
                default_model = self._polisher.model

            try:
                raw_out = await _maybe_await(polisher_callable(pcm, sample_rate))
            except Exception as exc:
                pol_key = getattr(self._polisher, "_api_key", None) if self._polisher is not None else None
                extra_secrets = (pol_key,) if isinstance(pol_key, str) and pol_key else ()
                err_text = redact(f"Dictation polish failed: {exc}", extra_secrets)
                if extra_secrets and len(extra_secrets[0]) >= 6 and extra_secrets[0] in err_text:
                    err_text = err_text.replace(extra_secrets[0], MARK)
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error=err_text,
                    model_used=default_model,
                )

            if self._is_cancelled(gen):
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error="Dictation cancelled.",
                )

            # Unpack polisher output (DictationResult, Mapping, or plain str).
            if isinstance(raw_out, DictationResult):
                polish_ok = raw_out.ok
                raw_text = raw_out.text
                rate_limited = raw_out.rate_limited
                polish_error = raw_out.error
                model_used = raw_out.model_used or default_model
            elif isinstance(raw_out, Mapping):
                polish_ok = bool(raw_out.get("ok", True))
                raw_text = str(raw_out.get("text") or "")
                rate_limited = bool(raw_out.get("rate_limited", False))
                polish_error = str(raw_out.get("error") or "")
                model_used = str(raw_out.get("model_used") or default_model)
            elif isinstance(raw_out, str):
                polish_ok = True
                raw_text = raw_out
                rate_limited = False
                polish_error = ""
                model_used = default_model
            else:
                return DictationResult(
                    ok=False,
                    raw_seconds=raw_seconds,
                    error=f"Unexpected polisher return type: {type(raw_out).__name__}",
                    model_used=default_model,
                )

            if not polish_ok:
                if rate_limited:
                    await _invoke_quota_record(quota_record_fn, model_used, rate_limited=True)
                return DictationResult(
                    ok=False,
                    text="",
                    raw_seconds=raw_seconds,
                    rate_limited=rate_limited,
                    error=polish_error or "Dictation polish failed.",
                    model_used=model_used,
                )

            # Record quota usage once a Gemini polish call succeeded.
            await _invoke_quota_record(quota_record_fn, model_used, rate_limited=False)

            cleaned = sanitize_dictation_text(raw_text)
            final_text = strip_terminal_newlines(cleaned, target_process)
            if not final_text:
                return DictationResult(
                    ok=False,
                    text="",
                    raw_seconds=raw_seconds,
                    error="No speech transcribed.",
                    model_used=model_used,
                )

            dangerous_reason = looks_like_dangerous_shell(final_text)

            # If a destructive shell command is detected and insertion/copy was requested,
            # fail closed so destructive commands are never auto-typed.
            if dangerous_reason is not None and (insert_fn is not None or copy_fn is not None):
                return DictationResult(
                    ok=False,
                    text=final_text,
                    raw_seconds=raw_seconds,
                    inserted=False,
                    copied_fallback=False,
                    dangerous_shell_reason=dangerous_reason,
                    error=f"Refused auto-insert: detected {dangerous_reason}.",
                    model_used=model_used,
                )

            # UIPI elevated target (Admin window): cannot inject keys from medium IL, copy instead.
            if is_elevated:
                if copy_fn is not None:
                    copied = await self._run_copy(copy_fn, final_text)
                    return DictationResult(
                        ok=copied,
                        text=final_text,
                        raw_seconds=raw_seconds,
                        inserted=False,
                        copied_fallback=copied,
                        dangerous_shell_reason=dangerous_reason,
                        error="" if copied else "Clipboard fallback failed for elevated window.",
                        model_used=model_used,
                    )
                return DictationResult(
                    ok=False,
                    text=final_text,
                    raw_seconds=raw_seconds,
                    inserted=False,
                    copied_fallback=False,
                    dangerous_shell_reason=dangerous_reason,
                    error="Target window is elevated (UIPI); no clipboard fallback configured.",
                    model_used=model_used,
                )

            # Standard insertion path with automatic clipboard fallback (never after security refusal).
            if insert_fn is not None:
                inserted, refused, refusal_reason = await self._run_insert(insert_fn, final_text)
                if inserted:
                    return DictationResult(
                        ok=True,
                        text=final_text,
                        raw_seconds=raw_seconds,
                        inserted=True,
                        copied_fallback=False,
                        dangerous_shell_reason=dangerous_reason,
                        model_used=model_used,
                    )
                if refused:
                    return DictationResult(
                        ok=False,
                        text=final_text,
                        raw_seconds=raw_seconds,
                        inserted=False,
                        copied_fallback=False,
                        dangerous_shell_reason=dangerous_reason,
                        error=refusal_reason or "Insertion refused for security.",
                        model_used=model_used,
                    )
                if copy_fn is not None:
                    copied = await self._run_copy(copy_fn, final_text)
                    return DictationResult(
                        ok=copied,
                        text=final_text,
                        raw_seconds=raw_seconds,
                        inserted=False,
                        copied_fallback=copied,
                        dangerous_shell_reason=dangerous_reason,
                        error="" if copied else "Insert failed and clipboard fallback also failed.",
                        model_used=model_used,
                    )
                return DictationResult(
                    ok=False,
                    text=final_text,
                    raw_seconds=raw_seconds,
                    inserted=False,
                    copied_fallback=False,
                    dangerous_shell_reason=dangerous_reason,
                    error="Failed to insert dictated text.",
                    model_used=model_used,
                )

            # No insert_fn provided: optional copy_fn or polish-only return.
            if copy_fn is not None:
                copied = await self._run_copy(copy_fn, final_text)
                return DictationResult(
                    ok=copied,
                    text=final_text,
                    raw_seconds=raw_seconds,
                    inserted=False,
                    copied_fallback=copied,
                    dangerous_shell_reason=dangerous_reason,
                    error="" if copied else "Failed to copy dictated text.",
                    model_used=model_used,
                )

            return DictationResult(
                ok=True,
                text=final_text,
                raw_seconds=raw_seconds,
                inserted=False,
                copied_fallback=False,
                dangerous_shell_reason=dangerous_reason,
                model_used=model_used,
            )
        finally:
            self._finish_reset(gen)

    @staticmethod
    async def _run_insert(insert_fn: Callable[[str], Any], text: str) -> tuple[bool, bool, str]:
        try:
            res = await _maybe_await(insert_fn(text))
        except DictationRefusal as exc:
            return False, True, str(exc) or "Insertion refused for security."
        except Exception:
            return False, False, ""
        if isinstance(res, Mapping):
            if bool(res.get("refused", False)):
                reason = str(res.get("error") or res.get("reason") or "Insertion refused for security.")
                return False, True, reason
            return bool(res.get("ok", False)), False, ""
        return (True if res is None else bool(res)), False, ""

    @staticmethod
    async def _run_copy(copy_fn: Callable[[str], Any], text: str) -> bool:
        try:
            res = await _maybe_await(copy_fn(text))
        except Exception:
            return False
        if isinstance(res, Mapping):
            return bool(res.get("ok", False))
        return True if res is None else bool(res)
