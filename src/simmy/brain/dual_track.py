"""Dual-track Free-Tier Google Gemini brain router, Track-A executor, and Live rollover manager.

Strictly Google Gemini Free Tier only (`Config.gemini_only = True`, verified via
`ensure_gemini_base_url`). Typed turns with mic off stay silent on Track A
(`generateContent`); voice/mic turns use Track B (`BidiGenerateContent` Live API)
with proactive ~45k-token rollover at quiescence barriers.
"""

from __future__ import annotations

import asyncio
import base64
import copy
import json
from dataclasses import dataclass, field
from typing import Any, Literal, Mapping, Sequence

import httpx

from ..config import (
    DEFAULT_BASE_URLS,
    PERMITTED_GEMINI_LIVE_MODELS,
    PERMITTED_GEMINI_PLANNER_MODELS,
    Config,
    ensure_gemini_base_url,
)
from ..providers.base import ToolSpec
from ..providers.gemini import (
    build_model_tool_turn,
    default_thinking,
    extract_thought_signature,
    inject_skip_thought_signature_validator,
    preserve_thought_signatures,
)
from ..providers.gemini_live import ROLLOVER_TOKEN_THRESHOLD
from ..quota_tracker import QuotaTracker
from ..redact import redact
from .guards import NegationLock, check_answer_contradiction

DEFAULT_GEMINI_BASE_URL = DEFAULT_BASE_URLS["gemini"]
DEFAULT_TRACK_A_MODEL = "gemini-3.8-flash"
DEEP_SOLVE_TRACK_A_MODEL = "gemini-3.8-flash"
FREE_TIER_CASCADE_FALLBACKS: tuple[str, ...] = (
    "gemini-3.5-flash-lite",
    "gemini-3.1-flash-lite",
)
DEFAULT_TRACK_B_MODEL = "gemini-4-live"
MAX_HANDOVER_SUMMARY_CHARS = 400


# ---------------------------------------------------------------------------
# Dual-Track Router
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RouteDecision:
    """Routing decision between silent Track A (REST) and voice Track B (Live)."""

    track: Literal["track_a", "track_b"]
    model: str
    speak_reply: bool
    reason: str


def _normalize_model_id(raw: str, default: str) -> str:
    cleaned = (raw or default).strip()
    if ":" in cleaned:
        _, _, cleaned = cleaned.partition(":")
    return cleaned.removeprefix("models/").strip() or default


class TrackRouter:
    """Deterministic router enforcing silent text-first Track A vs voice Track B."""

    @staticmethod
    def decide(
        *,
        input_kind: Literal["text", "voice"],
        mic_on: bool,
        live_voice_active: bool,
        planner_model: str = DEFAULT_TRACK_A_MODEL,
        live_model: str = DEFAULT_TRACK_B_MODEL,
        mute_replies: bool = False,
    ) -> RouteDecision:
        if input_kind not in ("text", "voice"):
            raise ValueError(f"unsupported input_kind: {input_kind!r}")

        if input_kind == "text" and not mic_on and not live_voice_active:
            chosen = _normalize_model_id(planner_model, DEFAULT_TRACK_A_MODEL)
            if chosen not in PERMITTED_GEMINI_PLANNER_MODELS:
                raise ValueError(
                    f"planner model {chosen!r} is not in PERMITTED_GEMINI_PLANNER_MODELS "
                    f"({', '.join(PERMITTED_GEMINI_PLANNER_MODELS)})"
                )
            return RouteDecision(
                track="track_a",
                model=chosen,
                speak_reply=False,
                reason="typed_silent_text_first",
            )

        chosen_live = _normalize_model_id(live_model, DEFAULT_TRACK_B_MODEL)
        if chosen_live not in PERMITTED_GEMINI_LIVE_MODELS:
            raise ValueError(
                f"live model {chosen_live!r} is not in PERMITTED_GEMINI_LIVE_MODELS "
                f"({', '.join(PERMITTED_GEMINI_LIVE_MODELS)})"
            )
        if input_kind == "voice":
            reason = "voice_input"
        elif mic_on:
            reason = "mic_on"
        else:
            reason = "live_voice_active"
        return RouteDecision(
            track="track_b",
            model=chosen_live,
            speak_reply=not mute_replies,
            reason=reason,
        )


# ---------------------------------------------------------------------------
# Track A Executor (Silent Single-Turn Atomic frame + UIA + text)
# ---------------------------------------------------------------------------


@dataclass
class TrackAResult:
    """Structured result of a Track-A Gemini `generateContent` turn."""

    ok: bool
    text: str
    tool_calls: list[dict[str, Any]]
    model: str
    speak: bool = False
    blocked_reason: str = ""
    contradiction_fixed: bool = False
    usage: dict[str, int] = field(default_factory=dict)
    error: str = ""
    model_parts: list[dict[str, Any]] = field(default_factory=list)


def _validate_planner_model(raw: str) -> str:
    resolved = _normalize_model_id(raw, DEFAULT_TRACK_A_MODEL)
    if resolved not in PERMITTED_GEMINI_PLANNER_MODELS:
        raise ValueError(
            f"model {resolved!r} is not in PERMITTED_GEMINI_PLANNER_MODELS "
            f"({', '.join(PERMITTED_GEMINI_PLANNER_MODELS)})"
        )
    return resolved


def _tool_to_declaration(tool: ToolSpec | Mapping[str, Any]) -> dict[str, Any]:
    if isinstance(tool, ToolSpec):
        decl: dict[str, Any] = {"name": tool.name, "description": tool.description}
        if tool.parameters:
            decl["parameters"] = tool.parameters
        return decl
    decl = {
        "name": str(tool["name"]),
        "description": str(tool.get("description", "")),
    }
    if tool.get("parameters"):
        decl["parameters"] = dict(tool["parameters"])
    return decl


def _extract_error_detail(resp: httpx.Response, secret: str) -> str:
    raw = resp.text
    try:
        body = resp.json()
        err = body.get("error", body) if isinstance(body, dict) else body
        if isinstance(err, dict):
            code = err.get("status") or err.get("code") or ""
            msg = err.get("message") or ""
            raw = f"{code}: {msg}".strip(": ") if (code or msg) else json.dumps(err)
    except ValueError:
        pass
    return redact(raw, (secret,))[:400]


def _extract_model_parts(data: Mapping[str, Any]) -> list[dict[str, Any]]:
    """Collect candidate parts while preserving raw `thoughtSignature` tokens verbatim."""
    raw_parts: list[Mapping[str, Any]] = []
    for cand in data.get("candidates") or ():
        if not isinstance(cand, Mapping):
            continue
        content = cand.get("content")
        if not isinstance(content, Mapping):
            continue
        for part in content.get("parts") or ():
            if isinstance(part, Mapping):
                raw_parts.append(part)
    return preserve_thought_signatures(raw_parts)


def _parse_generate_content(data: Mapping[str, Any]) -> tuple[str, list[dict[str, Any]], dict[str, int]]:
    texts: list[str] = []
    tool_calls: list[dict[str, Any]] = []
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
                texts.append(txt)
            fc = part.get("functionCall") or part.get("function_call")
            if isinstance(fc, Mapping) and fc.get("name"):
                raw_args = fc.get("args")
                tc: dict[str, Any] = {
                    "name": str(fc["name"]),
                    "args": dict(raw_args) if isinstance(raw_args, Mapping) else {},
                }
                sig = extract_thought_signature(part)
                if sig is not None:
                    tc["thoughtSignature"] = sig
                tool_calls.append(tc)

    usage: dict[str, int] = {}
    meta = data.get("usageMetadata") or data.get("usage_metadata")
    if isinstance(meta, Mapping):
        for src_key, dst_key in (
            ("promptTokenCount", "prompt_tokens"),
            ("candidatesTokenCount", "candidates_tokens"),
            ("totalTokenCount", "total_tokens"),
        ):
            val = meta.get(src_key)
            if isinstance(val, int) and not isinstance(val, bool):
                usage[dst_key] = val

    return "".join(texts).strip(), tool_calls, usage


def _contents_have_model_calls_or_signatures(contents: Any) -> bool:
    if not isinstance(contents, Sequence) or isinstance(contents, (str, bytes)):
        return False
    for turn in contents:
        if not isinstance(turn, Mapping):
            continue
        if turn.get("role") not in ("model", "assistant"):
            continue
        parts = turn.get("parts")
        if not isinstance(parts, Sequence) or isinstance(parts, (str, bytes)):
            continue
        for part in parts:
            if isinstance(part, Mapping) and (
                "functionCall" in part
                or "function_call" in part
                or "thoughtSignature" in part
                or "thought_signature" in part
            ):
                return True
    return False


class TrackAExecutor:
    """Single-turn atomic `frame + UIA + text` executor for silent Gemini Track A."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        model: str = DEFAULT_TRACK_A_MODEL,
        base_url: str | None = None,
        config: Config | None = None,
        http_client: httpx.AsyncClient | None = None,
        negation_lock: NegationLock | None = None,
        timeout_s: float = 30.0,
        max_tokens: int = 800,
        quota_tracker: QuotaTracker | None = None,
        deep_solve: bool = False,
        enable_cascade: bool | None = None,
    ) -> None:
        if config is not None and not getattr(config, "gemini_only", True):
            raise ValueError("Simmy TrackAExecutor requires Config.gemini_only=True")

        resolved_base = (
            base_url if base_url is not None else (config.base_url("gemini") if config is not None else "")
        ) or DEFAULT_GEMINI_BASE_URL
        resolved_base = resolved_base.rstrip("/")
        ensure_gemini_base_url(resolved_base)

        resolved_model = _validate_planner_model(model)
        if deep_solve:
            _validate_planner_model(DEEP_SOLVE_TRACK_A_MODEL)

        resolved_key = api_key if api_key is not None else (config.api_key("gemini") if config is not None else None)
        self.base_url: str = resolved_base
        self.model: str = resolved_model
        self._api_key: str | None = resolved_key
        self._http_client: httpx.AsyncClient | None = http_client
        self.negation_lock: NegationLock | None = negation_lock
        self.timeout_s: float = float(timeout_s)
        self.max_tokens: int = int(max_tokens)
        self.quota_tracker: QuotaTracker | None = quota_tracker
        self.deep_solve: bool = bool(deep_solve)
        self._enable_cascade_override: bool | None = None if enable_cascade is None else bool(enable_cascade)

    @property
    def enable_cascade(self) -> bool:
        """Whether Free Tier cascade failover on HTTP 429/503/504 is enabled."""
        if self._enable_cascade_override is not None:
            return self._enable_cascade_override
        return self._http_client is None

    @enable_cascade.setter
    def enable_cascade(self, value: bool | None) -> None:
        self._enable_cascade_override = None if value is None else bool(value)

    def _resolve_turn_model(self, *, deep_solve: bool | None = None) -> str:
        use_deep = self.deep_solve if deep_solve is None else bool(deep_solve)
        if use_deep:
            return _validate_planner_model(DEEP_SOLVE_TRACK_A_MODEL)
        return _validate_planner_model(self.model)

    def build_payload(
        self,
        prompt: str,
        *,
        jpeg_bytes: bytes | None = None,
        uia_summary: str = "",
        system_instruction: str = "",
        tools: Sequence[ToolSpec | Mapping[str, Any]] = (),
        max_tokens: int | None = None,
        extra_contents: Sequence[Mapping[str, Any]] = (),
        model: str | None = None,
        skip_thought_signature_validator: bool = False,
    ) -> dict[str, Any]:
        """Construct one atomic `contents[0].parts` payload binding JPEG + UIA + prompt."""
        effective_model = _validate_planner_model(model) if model is not None else self._resolve_turn_model()
        parts: list[dict[str, Any]] = []
        if jpeg_bytes:
            parts.append(
                {
                    "inline_data": {
                        "mime_type": "image/jpeg",
                        "data": base64.b64encode(jpeg_bytes).decode("ascii"),
                    }
                }
            )
        if uia_summary and uia_summary.strip():
            parts.append({"text": f"[UIA Summary]\n{uia_summary.strip()}"})
        parts.append({"text": prompt})

        contents: list[dict[str, Any]] = [{"role": "user", "parts": parts}]
        for turn in extra_contents:
            if not isinstance(turn, Mapping):
                continue
            turn_copy = copy.deepcopy(dict(turn))
            role_raw = str(turn_copy.get("role") or "")
            if role_raw in ("model", "assistant"):
                turn_copy["role"] = "model"
                raw_parts = turn_copy.get("parts")
                if isinstance(raw_parts, Sequence) and not isinstance(raw_parts, (str, bytes)):
                    turn_copy["parts"] = preserve_thought_signatures(
                        raw_parts,
                        skip_missing=skip_thought_signature_validator,
                    )
                elif isinstance(turn_copy.get("tool_calls"), Sequence) and not isinstance(
                    turn_copy["tool_calls"], (str, bytes)
                ):
                    tool_turn = build_model_tool_turn(
                        turn_copy.pop("tool_calls"),
                        skip_missing=skip_thought_signature_validator,
                    )
                    turn_copy["parts"] = tool_turn["parts"]
            contents.append(turn_copy)

        gen_cfg: dict[str, Any] = {
            "maxOutputTokens": int(max_tokens or self.max_tokens),
            "temperature": 0.2,
        }
        thinking = default_thinking(effective_model)
        if thinking:
            gen_cfg["thinkingConfig"] = dict(thinking)

        payload: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
        if system_instruction and system_instruction.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_instruction.strip()}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": [_tool_to_declaration(t) for t in tools]}]
        return payload

    @staticmethod
    def _adapt_payload_for_fallback(payload: dict[str, Any], fallback_model: str) -> dict[str, Any]:
        """Adjust thinkingConfig and cross-model thought signatures when cascading models."""
        adapted = dict(payload)
        gen_cfg = payload.get("generationConfig")
        if isinstance(gen_cfg, Mapping):
            new_gen = copy.deepcopy(dict(gen_cfg))
            fb_thinking = default_thinking(fallback_model)
            if fb_thinking:
                new_gen["thinkingConfig"] = dict(fb_thinking)
            else:
                new_gen.pop("thinkingConfig", None)
            adapted["generationConfig"] = new_gen
        contents = payload.get("contents")
        if (
            isinstance(contents, Sequence)
            and not isinstance(contents, (str, bytes))
            and _contents_have_model_calls_or_signatures(contents)
        ):
            adapted["contents"] = inject_skip_thought_signature_validator(contents, force=True)
        return adapted

    async def _post_generate_content_with_model(
        self,
        payload: dict[str, Any],
        *,
        model: str | None = None,
        enable_cascade: bool | None = None,
    ) -> tuple[httpx.Response | None, str, str]:
        ensure_gemini_base_url(self.base_url)
        primary_model = _validate_planner_model(model) if model is not None else self._resolve_turn_model()
        headers = {
            "x-goog-api-key": self._api_key or "",
            "content-type": "application/json",
        }
        candidates: list[str] = [primary_model]
        cascade_active = self.enable_cascade if enable_cascade is None else bool(enable_cascade)
        if cascade_active:
            for fb in FREE_TIER_CASCADE_FALLBACKS:
                if fb in PERMITTED_GEMINI_PLANNER_MODELS and fb not in candidates:
                    candidates.append(fb)

        last_resp: httpx.Response | None = None
        last_err = ""
        used_model = primary_model
        for idx, model_name in enumerate(candidates):
            used_model = model_name
            url = f"{self.base_url}/models/{model_name}:generateContent"
            req_payload = (
                payload if model_name == primary_model else self._adapt_payload_for_fallback(payload, model_name)
            )
            try:
                if self._http_client is not None:
                    resp = await self._http_client.post(url, headers=headers, json=req_payload, timeout=self.timeout_s)
                else:
                    async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                        resp = await client.post(url, headers=headers, json=req_payload)
            except httpx.HTTPError as exc:
                last_err = redact(f"HTTP transport error: {exc}", (self._api_key or "",))
                if idx + 1 < len(candidates):
                    continue
                return None, last_err, used_model

            if self.quota_tracker is not None:
                if resp.status_code == 429:
                    await asyncio.to_thread(self.quota_tracker.record_call, model_name, rate_limited=True)
                elif 200 <= resp.status_code < 300:
                    await asyncio.to_thread(self.quota_tracker.record_call, model_name, rate_limited=False)

            if resp.status_code in (429, 503, 504) and idx + 1 < len(candidates):
                last_resp = resp
                continue
            return resp, "", used_model
        return last_resp, last_err, used_model

    async def _post_generate_content(
        self,
        payload: dict[str, Any],
        *,
        model: str | None = None,
        enable_cascade: bool | None = None,
    ) -> tuple[httpx.Response | None, str]:
        resp, err, _used_model = await self._post_generate_content_with_model(
            payload,
            model=model,
            enable_cascade=enable_cascade,
        )
        return resp, err

    def _error_result_from_response(self, resp: httpx.Response, *, model: str | None = None) -> TrackAResult:
        active_model = model or self.model
        detail = _extract_error_detail(resp, self._api_key or "")
        if resp.status_code == 429:
            retry_after = (resp.headers.get("retry-after") or "").strip()
            suffix = f" (retry-after: {retry_after}s)" if retry_after else ""
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=active_model,
                speak=False,
                error=(
                    f"rate_limited: Google Gemini Free Tier HTTP 429{suffix}. "
                    f"Simmy stopped rather than falling back to any paid provider. {detail}"
                ).strip(),
            )
        return TrackAResult(
            ok=False,
            text="",
            tool_calls=[],
            model=active_model,
            speak=False,
            error=f"HTTP {resp.status_code}: {detail}",
        )

    def _check_negation_lock(
        self,
        tool_calls: Sequence[Mapping[str, Any]],
        lock: NegationLock | None,
        target_elements: Mapping[str, Mapping[str, Any]] | None,
    ) -> str | None:
        if lock is None:
            return None
        for tc in tool_calls:
            name = str(tc.get("name", ""))
            args = tc.get("args")
            args_map = args if isinstance(args, Mapping) else {}
            target_el: Mapping[str, Any] | None = None
            if target_elements:
                target_key = args_map.get("target") or name
                if isinstance(target_key, str) and target_key in target_elements:
                    target_el = target_elements[target_key]
                elif name in target_elements:
                    target_el = target_elements[name]
            reason = lock.check_action(name, args_map, target_element=target_el)
            if reason:
                return reason
        return None

    @staticmethod
    def _find_answer_contradiction(
        text: str,
        tool_calls: Sequence[Mapping[str, Any]],
    ) -> tuple[str | None, str]:
        """Run `check_answer_contradiction` on direct text replies and `done(answer=...)` calls."""
        if text and (not tool_calls or all(str(tc.get("name") or "").strip().lower() == "done" for tc in tool_calls)):
            corr = check_answer_contradiction(text)
            if corr is not None:
                return corr, text
        for tc in tool_calls:
            if str(tc.get("name") or "").strip().lower() != "done":
                continue
            args = tc.get("args")
            if not isinstance(args, Mapping):
                continue
            for field_name in ("answer", "summary"):
                val = args.get(field_name)
                if isinstance(val, str) and val.strip():
                    corr = check_answer_contradiction(val)
                    if corr is not None:
                        return corr, val
        return None, ""

    async def run(
        self,
        prompt: str,
        *,
        jpeg_bytes: bytes | None = None,
        uia_summary: str = "",
        system_instruction: str = "",
        tools: Sequence[ToolSpec | Mapping[str, Any]] = (),
        negation_lock: NegationLock | None = None,
        target_elements: Mapping[str, Mapping[str, Any]] | None = None,
        max_tokens: int | None = None,
        deep_solve: bool | None = None,
        extra_contents: Sequence[Mapping[str, Any]] = (),
        skip_thought_signature_validator: bool = False,
    ) -> TrackAResult:
        """Execute one silent Track-A turn with NegationLock and 1-shot contradiction retry."""
        ensure_gemini_base_url(self.base_url)
        turn_model = self._resolve_turn_model(deep_solve=deep_solve)
        if not self._api_key:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=turn_model,
                speak=False,
                error="no Gemini API key (set GEMINI_API_KEY)",
            )

        payload = self.build_payload(
            prompt,
            jpeg_bytes=jpeg_bytes,
            uia_summary=uia_summary,
            system_instruction=system_instruction,
            tools=tools,
            max_tokens=max_tokens,
            extra_contents=extra_contents,
            model=turn_model,
            skip_thought_signature_validator=skip_thought_signature_validator,
        )
        resp, transport_err, active_model = await self._post_generate_content_with_model(payload, model=turn_model)
        if resp is None:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=active_model,
                speak=False,
                error=transport_err,
            )
        if resp.status_code >= 400:
            return self._error_result_from_response(resp, model=active_model)

        try:
            body = resp.json()
        except ValueError:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=active_model,
                speak=False,
                error="invalid JSON response from Gemini generateContent",
            )

        body_map = body if isinstance(body, Mapping) else {}
        text, tool_calls, usage = _parse_generate_content(body_map)
        model_parts = _extract_model_parts(body_map)

        active_lock = negation_lock if negation_lock is not None else self.negation_lock
        blocked = self._check_negation_lock(tool_calls, active_lock, target_elements)
        if blocked:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=active_model,
                speak=False,
                blocked_reason=blocked,
                usage=usage,
                error=blocked,
                model_parts=model_parts,
            )

        # Deterministic self-contradiction check (covering both text replies and `done(answer=...)`
        # tool calls) with at most 1 automatic self-correction retry.
        contradiction_fixed = False
        correction_prompt, offending_answer = self._find_answer_contradiction(text, tool_calls)
        if correction_prompt is not None:
            switched_model = active_model != turn_model
            retry_payload = self.build_payload(
                prompt,
                jpeg_bytes=jpeg_bytes,
                uia_summary=uia_summary,
                system_instruction=system_instruction,
                tools=tools,
                max_tokens=max_tokens,
                extra_contents=(
                    *extra_contents,
                    {"role": "model", "parts": [{"text": offending_answer}]},
                    {"role": "user", "parts": [{"text": correction_prompt}]},
                ),
                model=active_model,
                skip_thought_signature_validator=skip_thought_signature_validator or switched_model,
            )
            if switched_model:
                retry_payload["contents"] = inject_skip_thought_signature_validator(
                    retry_payload["contents"],
                    force=True,
                )
            retry_resp, retry_err, active_model = await self._post_generate_content_with_model(
                retry_payload,
                model=active_model,
            )
            if retry_resp is None:
                return TrackAResult(
                    ok=False,
                    text="",
                    tool_calls=[],
                    model=active_model,
                    speak=False,
                    usage=usage,
                    error=retry_err,
                )
            if retry_resp.status_code >= 400:
                return self._error_result_from_response(retry_resp, model=active_model)
            try:
                retry_body = retry_resp.json()
            except ValueError:
                return TrackAResult(
                    ok=False,
                    text="",
                    tool_calls=[],
                    model=active_model,
                    speak=False,
                    usage=usage,
                    error="invalid JSON response from Gemini contradiction retry",
                )
            retry_map = retry_body if isinstance(retry_body, Mapping) else {}
            retry_text, retry_tools, retry_usage = _parse_generate_content(retry_map)
            retry_parts = _extract_model_parts(retry_map)
            if retry_usage:
                usage = retry_usage
            retry_blocked = self._check_negation_lock(retry_tools, active_lock, target_elements)
            if retry_blocked:
                return TrackAResult(
                    ok=False,
                    text="",
                    tool_calls=[],
                    model=active_model,
                    speak=False,
                    blocked_reason=retry_blocked,
                    usage=usage,
                    error=retry_blocked,
                    model_parts=retry_parts,
                )
            if retry_text or retry_tools:
                text = retry_text
                tool_calls = retry_tools
                model_parts = retry_parts
                post_corr, _ = self._find_answer_contradiction(retry_text, retry_tools)
                contradiction_fixed = post_corr is None

        return TrackAResult(
            ok=True,
            text=text,
            tool_calls=tool_calls,
            model=active_model,
            speak=False,
            contradiction_fixed=contradiction_fixed,
            usage=usage,
            model_parts=model_parts,
        )


# ---------------------------------------------------------------------------
# Proactive Live Rollover Quiescence Manager
# ---------------------------------------------------------------------------


class LiveRolloverManager:
    """Coordinates proactive ~45k-token Gemini Live rollover at safe quiescence barriers."""

    def __init__(self, *, threshold_tokens: int = ROLLOVER_TOKEN_THRESHOLD) -> None:
        self.threshold_tokens: int = int(threshold_tokens)
        self.rollover_armed: bool = False
        self.active_tools: int = 0
        self.user_speaking: bool = False
        self.last_prompt_tokens: int = 0
        self.rollover_count: int = 0

    def on_usage(self, prompt_tokens: int) -> bool:
        """Record latest prompt token count; arm rollover once threshold is reached."""
        tokens = max(0, int(prompt_tokens))
        self.last_prompt_tokens = tokens
        if tokens >= self.threshold_tokens:
            self.rollover_armed = True
        return self.rollover_armed

    def tool_started(self) -> None:
        self.active_tools += 1

    def tool_finished(self) -> None:
        self.active_tools = max(0, self.active_tools - 1)

    def set_user_speaking(self, speaking: bool) -> None:
        self.user_speaking = bool(speaking)

    def can_rollover_now(self, *, turn_complete: bool) -> bool:
        """True ONLY when rollover is armed and all in-flight activity has reached quiescence."""
        return bool(self.rollover_armed and turn_complete and self.active_tools == 0 and not self.user_speaking)

    def mark_rolled_over(self) -> None:
        self.rollover_armed = False
        self.last_prompt_tokens = 0
        self.rollover_count += 1

    def reset(self) -> None:
        self.rollover_armed = False
        self.active_tools = 0
        self.user_speaking = False
        self.last_prompt_tokens = 0

    @staticmethod
    def build_handover_summary(
        goal: str,
        recent_steps: Sequence[str],
        active_window: str = "",
    ) -> str:
        """Build a compact <= 400-character context handover summary for the fresh Live session."""
        clean_goal = " ".join((goal or "").split())
        clean_win = " ".join((active_window or "").split())
        clean_steps = [" ".join(str(s).split()) for s in recent_steps if str(s).strip()]

        sections: list[str] = []
        if clean_goal:
            sections.append(f"Goal: {clean_goal[:160]}")
        if clean_win:
            sections.append(f"Window: {clean_win[:80]}")
        if clean_steps:
            # Keep the most recent steps within the remaining character budget.
            prefix = " | ".join(sections)
            budget = MAX_HANDOVER_SUMMARY_CHARS - len(prefix) - (len(" | Steps: ") if prefix else len("Steps: "))
            picked: list[str] = []
            used = 0
            for step in reversed(clean_steps[-6:]):
                clipped = step[:90]
                cost = len(clipped) + (2 if picked else 0)
                if used + cost > max(0, budget):
                    if not picked and budget > 6:
                        picked.append(clipped[: budget - 3].rstrip() + "...")
                    break
                picked.append(clipped)
                used += cost
            if picked:
                picked.reverse()
                sections.append("Steps: " + "; ".join(picked))

        summary = " | ".join(sections)
        if len(summary) > MAX_HANDOVER_SUMMARY_CHARS:
            summary = summary[: MAX_HANDOVER_SUMMARY_CHARS - 3].rstrip() + "..."
        return summary
