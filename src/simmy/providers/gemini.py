"""Google Gemini `streamGenerateContent` (SSE) over httpx."""

from __future__ import annotations

import asyncio
import re
from typing import AsyncIterator, Sequence

from ..config import ensure_gemini_base_url
from ._http import sse_json
from .base import Frame, Message, ProviderError, RateLimitError, StreamTiming, ToolSpec

MAX_TRANSIENT_429_WAIT_S = 8.0


def default_thinking(model: str) -> dict | None:
    """Lowest-latency thinking setting for a control loop.

    Gemini 2.x Flash takes `thinkingBudget: 0`; Gemini 3.x Flash (except 3.8)
    uses `thinkingLevel: minimal`; Gemini 4 models and `gemini-3.8-flash`
    reject `minimal` and support `low` as their lowest level. Gemini 2/3 Pro
    models keep defaults.
    """
    m = re.search(r"gemini-(\d+)(?:\.(\d+))?", model)
    major = int(m.group(1)) if m else 2
    minor = int(m.group(2)) if m and m.group(2) is not None else 0
    if major >= 4:
        if any(tag in model for tag in ("live", "image", "tts", "embedding", "decision")):
            return None
        return {"thinkingLevel": "low"}
    if "flash" not in model:
        return None
    if major < 3:
        return {"thinkingBudget": 0}
    if major == 3 and minor >= 8:
        return {"thinkingLevel": "low"}
    return {"thinkingLevel": "minimal"}


def build_payload(messages: list[Message], images: Sequence[Frame], max_tokens: int, thinking: dict | None) -> dict:
    system = "\n\n".join(m.content for m in messages if m.role == "system")
    contents: list[dict] = []
    for m in messages:
        if m.role == "system":
            continue
        role = "model" if m.role == "assistant" else "user"
        contents.append({"role": role, "parts": [{"text": m.content}]})
    if images:
        if not contents or contents[-1]["role"] != "user":
            contents.append({"role": "user", "parts": []})
        parts = [{"inline_data": {"mime_type": f.mime, "data": f.b64()}} for f in images]
        contents[-1]["parts"] = parts + contents[-1]["parts"]
    gen: dict = {"maxOutputTokens": max_tokens, "temperature": 0.2}
    if thinking:
        gen["thinkingConfig"] = dict(thinking)
    payload: dict = {"contents": contents, "generationConfig": gen}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    return payload


class GeminiProvider:
    supports_images = True
    supports_audio_in = True  # via inline audio parts; the MVP streams text only
    # Gemini writes points on a 0-1000 grid whatever the prompt asks; the brain
    # converts them to the frame's pixels (commands.grid_to_frame).
    coordinate_space = "norm1000"

    def __init__(self, model: str, api_key: str | None, base_url: str, thinking: dict | None | str = "auto"):
        self.model = model.removeprefix("models/")
        self.name = f"gemini:{self.model}"
        self._key = api_key
        self.base_url = base_url
        # Flash models think by default; for a control loop latency matters more.
        self.thinking = default_thinking(self.model) if thinking == "auto" else thinking
        self.timing = StreamTiming()

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
    ) -> AsyncIterator[str]:
        if not self._key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")
        url = f"{self.base_url}/models/{self.model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": self._key, "content-type": "application/json"}
        retried_429 = False
        retried_503 = False
        while True:
            self.timing = StreamTiming()
            payload = build_payload(messages, images, max_tokens, self.thinking)
            yielded = False
            try:
                async for ev in sse_json(
                    url, headers=headers, payload=payload, timing=self.timing, base_url=self.base_url
                ):
                    if "error" in ev:
                        err_obj = ev["error"] if isinstance(ev["error"], dict) else {}
                        status = str(err_obj.get("status", "unknown"))
                        detail = str(err_obj.get("message", "") or "").strip()
                        if status == "RESOURCE_EXHAUSTED":
                            raise RateLimitError(
                                "Google Gemini Free Tier quota exhausted or rate-limited (RESOURCE_EXHAUSTED). "
                                "Simmy stopped rather than switching to a paid provider. Wait for your Free Tier quota to reset and retry.",
                                quota_exhausted=True,
                            )
                        msg = f"Gemini error ({status}): {detail}" if detail else f"Gemini error: {status}"
                        raise ProviderError(msg)
                    for cand in ev.get("candidates", []):
                        for part in cand.get("content", {}).get("parts", []):
                            text = part.get("text")
                            if text and not part.get("thought"):
                                self.timing.mark_token()
                                yielded = True
                                yield text
                    usage = ev.get("usageMetadata")
                    if usage:
                        self.timing.input_tokens = usage.get("promptTokenCount")
                        self.timing.output_tokens = usage.get("candidatesTokenCount")
            except RateLimitError as exc:
                # Retry at most once for a short transient per-minute rate limit;
                # stop immediately if Free Tier quota is exhausted or wait is long.
                if (
                    not yielded
                    and not retried_429
                    and not exc.quota_exhausted
                    and exc.retry_after_s is not None
                    and exc.retry_after_s <= MAX_TRANSIENT_429_WAIT_S
                ):
                    retried_429 = True
                    await asyncio.sleep(max(0.1, exc.retry_after_s))
                    continue
                raise RateLimitError(
                    "Google Gemini Free Tier rate limit or quota reached (HTTP 429). "
                    "Simmy stopped instead of falling back to any paid provider. "
                    "Wait a moment or check your Google AI Studio Free Tier quota before retrying.",
                    retry_after_s=exc.retry_after_s,
                    quota_exhausted=exc.quota_exhausted,
                ) from None
            except ProviderError as exc:
                # Some models reject a thinking setting with HTTP 400; drop it once and retry.
                if self.thinking and not yielded and "HTTP 400" in str(exc):
                    self.thinking = None
                    continue
                # Retry once on transient Gemini 503/504 overload before failing.
                err_s = str(exc)
                if (
                    not yielded
                    and not retried_503
                    and ("HTTP 503" in err_s or "HTTP 504" in err_s or "UNAVAILABLE" in err_s)
                ):
                    retried_503 = True
                    await asyncio.sleep(0.8)
                    continue
                raise
            self.timing.mark_done()
            return


def create(model: str, config) -> GeminiProvider:
    base = config.base_url("gemini")
    if getattr(config, "gemini_only", False):
        ensure_gemini_base_url(base)
    return GeminiProvider(model, config.api_key("gemini"), base)
