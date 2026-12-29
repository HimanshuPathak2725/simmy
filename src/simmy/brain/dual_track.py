"""Dual-track Free-Tier Google Gemini brain router, Track-A executor, and Live rollover manager.

Strictly Google Gemini Free Tier only (`Config.gemini_only = True`, verified via
`ensure_gemini_base_url`). Typed turns with mic off stay silent on Track A
(`generateContent`); voice/mic turns use Track B (`BidiGenerateContent` Live API)
with proactive ~45k-token rollover at quiescence barriers.
"""

from __future__ import annotations

import base64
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
from ..providers.gemini import default_thinking
from ..providers.gemini_live import ROLLOVER_TOKEN_THRESHOLD
from ..redact import redact
from .guards import NegationLock, check_answer_contradiction

DEFAULT_GEMINI_BASE_URL = DEFAULT_BASE_URLS["gemini"]
DEFAULT_TRACK_A_MODEL = "gemini-3.8-flash"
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
                tool_calls.append(
                    {
                        "name": str(fc["name"]),
                        "args": dict(raw_args) if isinstance(raw_args, Mapping) else {},
                    }
                )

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
    ) -> None:
        if config is not None and not getattr(config, "gemini_only", True):
            raise ValueError("Simmy TrackAExecutor requires Config.gemini_only=True")

        resolved_base = (
            base_url if base_url is not None else (config.base_url("gemini") if config is not None else "")
        ) or DEFAULT_GEMINI_BASE_URL
        resolved_base = resolved_base.rstrip("/")
        ensure_gemini_base_url(resolved_base)

        resolved_model = _normalize_model_id(model, DEFAULT_TRACK_A_MODEL)
        if resolved_model not in PERMITTED_GEMINI_PLANNER_MODELS:
            raise ValueError(
                f"model {resolved_model!r} is not in PERMITTED_GEMINI_PLANNER_MODELS "
                f"({', '.join(PERMITTED_GEMINI_PLANNER_MODELS)})"
            )

        resolved_key = api_key if api_key is not None else (config.api_key("gemini") if config is not None else None)
        self.base_url: str = resolved_base
        self.model: str = resolved_model
        self._api_key: str | None = resolved_key
        self._http_client: httpx.AsyncClient | None = http_client
        self.negation_lock: NegationLock | None = negation_lock
        self.timeout_s: float = float(timeout_s)
        self.max_tokens: int = int(max_tokens)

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
    ) -> dict[str, Any]:
        """Construct one atomic `contents[0].parts` payload binding JPEG + UIA + prompt."""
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
            contents.append(dict(turn))

        gen_cfg: dict[str, Any] = {
            "maxOutputTokens": int(max_tokens or self.max_tokens),
            "temperature": 0.2,
        }
        thinking = default_thinking(self.model)
        if thinking:
            gen_cfg["thinkingConfig"] = dict(thinking)

        payload: dict[str, Any] = {"contents": contents, "generationConfig": gen_cfg}
        if system_instruction and system_instruction.strip():
            payload["systemInstruction"] = {"parts": [{"text": system_instruction.strip()}]}
        if tools:
            payload["tools"] = [{"functionDeclarations": [_tool_to_declaration(t) for t in tools]}]
        return payload

    async def _post_generate_content(self, payload: dict[str, Any]) -> tuple[httpx.Response | None, str]:
        ensure_gemini_base_url(self.base_url)
        headers = {
            "x-goog-api-key": self._api_key or "",
            "content-type": "application/json",
        }
        candidates = [self.model]
        if self._http_client is None and self.model != "gemini-3.5-flash-lite":
            candidates.append("gemini-3.5-flash-lite")

        last_resp: httpx.Response | None = None
        last_err = ""
        for idx, model_name in enumerate(candidates):
            url = f"{self.base_url}/models/{model_name}:generateContent"
            try:
                if self._http_client is not None:
                    resp = await self._http_client.post(url, headers=headers, json=payload, timeout=self.timeout_s)
                    return resp, ""
                async with httpx.AsyncClient(timeout=self.timeout_s) as client:
                    resp = await client.post(url, headers=headers, json=payload)
            except httpx.HTTPError as exc:
                last_err = redact(f"HTTP transport error: {exc}", (self._api_key or "",))
                if idx + 1 < len(candidates):
                    continue
                return None, last_err

            if resp.status_code in (503, 504) and idx + 1 < len(candidates):
                last_resp = resp
                continue
            if resp.status_code == 200 and model_name != self.model:
                self.model = model_name
            return resp, ""
        return last_resp, last_err

    def _error_result_from_response(self, resp: httpx.Response) -> TrackAResult:
        detail = _extract_error_detail(resp, self._api_key or "")
        if resp.status_code == 429:
            retry_after = (resp.headers.get("retry-after") or "").strip()
            suffix = f" (retry-after: {retry_after}s)" if retry_after else ""
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=self.model,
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
            model=self.model,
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
    ) -> TrackAResult:
        """Execute one silent Track-A turn with NegationLock and 1-shot contradiction retry."""
        ensure_gemini_base_url(self.base_url)
        if not self._api_key:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=self.model,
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
        )
        resp, transport_err = await self._post_generate_content(payload)
        if resp is None:
            return TrackAResult(ok=False, text="", tool_calls=[], model=self.model, speak=False, error=transport_err)
        if resp.status_code >= 400:
            return self._error_result_from_response(resp)

        try:
            body = resp.json()
        except ValueError:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=self.model,
                speak=False,
                error="invalid JSON response from Gemini generateContent",
            )

        text, tool_calls, usage = _parse_generate_content(body if isinstance(body, Mapping) else {})

        active_lock = negation_lock if negation_lock is not None else self.negation_lock
        blocked = self._check_negation_lock(tool_calls, active_lock, target_elements)
        if blocked:
            return TrackAResult(
                ok=False,
                text="",
                tool_calls=[],
                model=self.model,
                speak=False,
                blocked_reason=blocked,
                usage=usage,
                error=blocked,
            )

        # Deterministic self-contradiction check (covering both text replies and `done(answer=...)`
        # tool calls) with at most 1 automatic self-correction retry.
        contradiction_fixed = False
        correction_prompt, offending_answer = self._find_answer_contradiction(text, tool_calls)
        if correction_prompt is not None:
            retry_payload = self.build_payload(
                prompt,
                jpeg_bytes=jpeg_bytes,
                uia_summary=uia_summary,
                system_instruction=system_instruction,
                tools=tools,
                max_tokens=max_tokens,
                extra_contents=(
                    {"role": "model", "parts": [{"text": offending_answer}]},
                    {"role": "user", "parts": [{"text": correction_prompt}]},
                ),
            )
            retry_resp, retry_err = await self._post_generate_content(retry_payload)
            if retry_resp is None:
                return TrackAResult(
                    ok=False,
                    text="",
                    tool_calls=[],
                    model=self.model,
                    speak=False,
                    usage=usage,
                    error=retry_err,
                )
            if retry_resp.status_code >= 400:
                return self._error_result_from_response(retry_resp)
            try:
                retry_body = retry_resp.json()
            except ValueError:
                return TrackAResult(
                    ok=False,
                    text="",
                    tool_calls=[],
                    model=self.model,
                    speak=False,
                    usage=usage,
                    error="invalid JSON response from Gemini contradiction retry",
                )
            retry_text, retry_tools, retry_usage = _parse_generate_content(
                retry_body if isinstance(retry_body, Mapping) else {}
            )
            if retry_usage:
                usage = retry_usage
            retry_blocked = self._check_negation_lock(retry_tools, active_lock, target_elements)
            if retry_blocked:
                return TrackAResult(
                    ok=False,
                    text="",
                    tool_calls=[],
                    model=self.model,
                    speak=False,
                    blocked_reason=retry_blocked,
                    usage=usage,
                    error=retry_blocked,
                )
            if retry_text or retry_tools:
                text = retry_text
                tool_calls = retry_tools
                post_corr, _ = self._find_answer_contradiction(retry_text, retry_tools)
                contradiction_fixed = post_corr is None

        return TrackAResult(
            ok=True,
            text=text,
            tool_calls=tool_calls,
            model=self.model,
            speak=False,
            contradiction_fixed=contradiction_fixed,
            usage=usage,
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
