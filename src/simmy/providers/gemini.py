"""Google Gemini `streamGenerateContent` (SSE) over httpx."""

from __future__ import annotations

import asyncio
import copy
import re
from typing import Any, AsyncIterator, Mapping, Sequence

from ..config import ensure_gemini_base_url
from ._http import sse_json
from .base import Frame, Message, ProviderError, RateLimitError, StreamTiming, ToolSpec

MAX_TRANSIENT_429_WAIT_S = 8.0
SKIP_THOUGHT_SIGNATURE_VALIDATOR = "skip_thought_signature_validator"


def extract_thought_signature(part: Mapping[str, Any]) -> str | None:
    """Return raw `thoughtSignature` / `thought_signature` verbatim without altering characters."""
    for key in ("thoughtSignature", "thought_signature"):
        val = part.get(key)
        if isinstance(val, str) and val:
            return val
    return None


def _is_function_call_part(part: Mapping[str, Any]) -> bool:
    fc = part.get("functionCall") or part.get("function_call")
    return isinstance(fc, Mapping) and bool(fc.get("name"))


def preserve_thought_signatures(
    parts: Sequence[Mapping[str, Any]],
    *,
    skip_missing: bool = False,
) -> list[dict[str, Any]]:
    """Copy Gemini content parts while preserving raw `thoughtSignature` tokens verbatim.

    Normalizes snake_case `function_call` / `thought_signature` keys into Gemini REST
    camelCase (`functionCall` / `thoughtSignature`) without decoding, re-encoding, or
    mutating base64url characters (`-`, `_`, `+`, `/`, `=`).

    When `skip_missing=True`, any `functionCall` part lacking a `thoughtSignature`
    receives `SKIP_THOUGHT_SIGNATURE_VALIDATOR` so Gemini 3/4 never rejects replayed
    tool turns with HTTP 400.
    """
    preserved: list[dict[str, Any]] = []
    for raw_part in parts:
        if not isinstance(raw_part, Mapping):
            continue
        part = copy.deepcopy(dict(raw_part))
        sig = extract_thought_signature(part)
        part.pop("thought_signature", None)
        if "function_call" in part:
            fc_snake = part.pop("function_call")
            if fc_snake is not None and not part.get("functionCall"):
                part["functionCall"] = fc_snake
        if sig is not None:
            part["thoughtSignature"] = sig
        elif skip_missing and _is_function_call_part(part):
            part["thoughtSignature"] = SKIP_THOUGHT_SIGNATURE_VALIDATOR
        preserved.append(part)
    return preserved


def inject_skip_thought_signature_validator(
    contents: Sequence[Mapping[str, Any]],
    *,
    force: bool = False,
) -> list[dict[str, Any]]:
    """Ensure replayed model `functionCall` turns carry a valid or bypass `thoughtSignature`.

    When `force=False` (default), existing raw `thoughtSignature` values are kept
    untouched and only `functionCall` parts missing a signature receive
    `SKIP_THOUGHT_SIGNATURE_VALIDATOR`.

    When `force=True` (use when switching models mid-loop), every model `functionCall`
    part receives `SKIP_THOUGHT_SIGNATURE_VALIDATOR` and any foreign `thoughtSignature`
    or `thought_signature` keys are stripped from non-`functionCall` model parts so
    cross-model replay never fails thought-signature validation with HTTP 400.
    """
    updated: list[dict[str, Any]] = []
    for raw_turn in contents:
        if not isinstance(raw_turn, Mapping):
            continue
        turn = copy.deepcopy(dict(raw_turn))
        role = str(turn.get("role") or "")
        if role == "assistant":
            role = "model"
            turn["role"] = "model"
        if role == "model" and isinstance(turn.get("parts"), Sequence) and not isinstance(turn["parts"], (str, bytes)):
            parts = preserve_thought_signatures(turn["parts"], skip_missing=True)
            if force:
                for part in parts:
                    if _is_function_call_part(part):
                        part["thoughtSignature"] = SKIP_THOUGHT_SIGNATURE_VALIDATOR
                        part.pop("thought_signature", None)
                    else:
                        part.pop("thoughtSignature", None)
                        part.pop("thought_signature", None)
            turn["parts"] = parts
        updated.append(turn)
    return updated


def build_model_tool_turn(
    parts_or_calls: Sequence[Mapping[str, Any]],
    *,
    skip_missing: bool = False,
) -> dict[str, Any]:
    """Build a replayable Gemini `role='model'` turn from raw parts or parsed tool-call dicts."""
    normalized_parts: list[dict[str, Any]] = []
    for item in parts_or_calls:
        if not isinstance(item, Mapping):
            continue
        if "functionCall" in item or "function_call" in item or "text" in item or "inline_data" in item:
            normalized_parts.extend(preserve_thought_signatures([item], skip_missing=skip_missing))
            continue
        if item.get("name"):
            raw_args = item.get("args")
            part: dict[str, Any] = {
                "functionCall": {
                    "name": str(item["name"]),
                    "args": copy.deepcopy(dict(raw_args)) if isinstance(raw_args, Mapping) else {},
                }
            }
            sig = extract_thought_signature(item)
            if sig is not None:
                part["thoughtSignature"] = sig
            elif skip_missing:
                part["thoughtSignature"] = SKIP_THOUGHT_SIGNATURE_VALIDATOR
            normalized_parts.append(part)
    return {"role": "model", "parts": normalized_parts}


def _tool_to_declaration(tool: ToolSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(tool, ToolSpec):
        decl: dict[str, Any] = {"name": tool.name, "description": tool.description}
        if tool.parameters:
            decl["parameters"] = copy.deepcopy(tool.parameters)
        return decl
    decl = {
        "name": str(tool["name"]),
        "description": str(tool.get("description", "")),
    }
    if tool.get("parameters"):
        decl["parameters"] = copy.deepcopy(dict(tool["parameters"]))
    return decl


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


def _turn_from_message(m: Message | Mapping[str, Any], *, skip_missing: bool = False) -> dict[str, Any]:
    if isinstance(m, Mapping):
        role_raw = str(m.get("role") or "user")
        role = "model" if role_raw in ("assistant", "model") else role_raw
        raw_parts = m.get("parts")
        if isinstance(raw_parts, Sequence) and not isinstance(raw_parts, (str, bytes)):
            parts = (
                preserve_thought_signatures(raw_parts, skip_missing=skip_missing)
                if role == "model"
                else [copy.deepcopy(dict(p)) for p in raw_parts if isinstance(p, Mapping)]
            )
            return {"role": role, "parts": parts}
        return {"role": role, "parts": [{"text": str(m.get("content", ""))}]}

    role = "model" if m.role == "assistant" else "user"
    extra_parts = getattr(m, "parts", None)
    if isinstance(extra_parts, Sequence) and not isinstance(extra_parts, (str, bytes)) and extra_parts:
        parts = (
            preserve_thought_signatures(extra_parts, skip_missing=skip_missing)
            if role == "model"
            else [copy.deepcopy(dict(p)) for p in extra_parts if isinstance(p, Mapping)]
        )
        return {"role": role, "parts": parts}

    tool_calls = getattr(m, "tool_calls", None)
    if role == "model" and isinstance(tool_calls, Sequence) and not isinstance(tool_calls, (str, bytes)) and tool_calls:
        turn_parts: list[dict[str, Any]] = []
        if m.content:
            turn_parts.append({"text": m.content})
        turn_parts.extend(build_model_tool_turn(tool_calls, skip_missing=skip_missing)["parts"])
        return {"role": "model", "parts": turn_parts}

    return {"role": role, "parts": [{"text": m.content}]}


def build_payload(
    messages: Sequence[Message | Mapping[str, Any]],
    images: Sequence[Frame],
    max_tokens: int,
    thinking: dict | None,
    *,
    extra_contents: Sequence[Mapping[str, Any]] = (),
    tools: Sequence[ToolSpec | Mapping[str, Any]] = (),
    skip_thought_signature_validator: bool = False,
) -> dict:
    system_chunks: list[str] = []
    contents: list[dict[str, Any]] = []
    for m in messages:
        role_val = m.get("role") if isinstance(m, Mapping) else m.role
        if role_val == "system":
            text_val = str(m.get("content", "")) if isinstance(m, Mapping) else m.content
            system_chunks.append(text_val)
            continue
        contents.append(_turn_from_message(m, skip_missing=skip_thought_signature_validator))
    system = "\n\n".join(system_chunks)

    if images:
        if not contents or contents[-1]["role"] != "user":
            contents.append({"role": "user", "parts": []})
        parts = [{"inline_data": {"mime_type": f.mime, "data": f.b64()}} for f in images]
        contents[-1]["parts"] = parts + contents[-1]["parts"]

    for turn in extra_contents:
        if isinstance(turn, Mapping):
            contents.append(_turn_from_message(turn, skip_missing=skip_thought_signature_validator))

    gen: dict[str, Any] = {"maxOutputTokens": max_tokens, "temperature": 0.2}
    if thinking:
        gen["thinkingConfig"] = dict(thinking)
    payload: dict[str, Any] = {"contents": contents, "generationConfig": gen}
    if system:
        payload["systemInstruction"] = {"parts": [{"text": system}]}
    if tools:
        payload["tools"] = [{"functionDeclarations": [_tool_to_declaration(t) for t in tools]}]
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
        self.thinking: dict[str, Any] | None = (
            default_thinking(self.model)
            if thinking == "auto"
            else (dict(thinking) if isinstance(thinking, dict) else None)
        )
        self.timing = StreamTiming()
        self.last_model_parts: list[dict[str, Any]] = []
        self.last_tool_calls: list[dict[str, Any]] = []
        self.last_thought_signatures: list[str] = []

    def replay_tool_turn(self, *, switch_model: bool = False) -> dict[str, Any]:
        """Build a replayable model turn from the latest streamed function-call parts."""
        source = self.last_model_parts if self.last_model_parts else self.last_tool_calls
        turn = build_model_tool_turn(source, skip_missing=switch_model)
        if switch_model:
            return inject_skip_thought_signature_validator([turn], force=True)[0]
        return turn

    async def stream(
        self,
        messages: list[Message],
        *,
        images: Sequence[Frame] = (),
        tools: Sequence[ToolSpec] = (),
        max_tokens: int = 800,
        extra_contents: Sequence[Mapping[str, Any]] = (),
        skip_thought_signature_validator: bool = False,
    ) -> AsyncIterator[str]:
        if not self._key:
            raise ProviderError("no Gemini API key (set GEMINI_API_KEY)")
        url = f"{self.base_url}/models/{self.model}:streamGenerateContent?alt=sse"
        headers = {"x-goog-api-key": self._key, "content-type": "application/json"}
        retried_429 = False
        retried_503 = False
        while True:
            self.timing = StreamTiming()
            self.last_model_parts = []
            self.last_tool_calls = []
            self.last_thought_signatures = []
            payload = build_payload(
                messages,
                images,
                max_tokens,
                self.thinking,
                extra_contents=extra_contents,
                tools=tools,
                skip_thought_signature_validator=skip_thought_signature_validator,
            )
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
                            if not isinstance(part, Mapping):
                                continue
                            sig = extract_thought_signature(part)
                            if sig is not None:
                                self.last_thought_signatures.append(sig)
                            fc = part.get("functionCall") or part.get("function_call")
                            if isinstance(fc, Mapping) and fc.get("name"):
                                self.last_model_parts.extend(preserve_thought_signatures([part]))
                                raw_args = fc.get("args")
                                tc_entry: dict[str, Any] = {
                                    "name": str(fc["name"]),
                                    "args": copy.deepcopy(dict(raw_args)) if isinstance(raw_args, Mapping) else {},
                                }
                                if sig is not None:
                                    tc_entry["thoughtSignature"] = sig
                                self.last_tool_calls.append(tc_entry)
                            elif sig is not None:
                                self.last_model_parts.extend(preserve_thought_signatures([part]))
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
