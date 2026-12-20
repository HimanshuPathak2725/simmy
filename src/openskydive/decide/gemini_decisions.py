"""Gemini Decisions API adapter for bounded, typed judgments."""

from __future__ import annotations

import json
import os
import re
from time import perf_counter

import httpx

from ..providers._http import client
from .structured import answers, levels, validate

DEFAULT_MODEL = "gemini-decision-2"
SUPPORTED_MODELS = {"gemini-decision-1", "gemini-decision-2"}
QUESTION_NAME = re.compile(r"[A-Za-z0-9_-]{1,64}")


def _option_ids(options: list[str]) -> dict[str, str]:
    """Return API-safe option ids while preserving the user's labels."""
    result: dict[str, str] = {}
    for index, option in enumerate(options):
        safe = bool(option) and option == option.strip() and not any(ord(c) < 32 or ord(c) == 127 for c in option)
        key = option if safe and option not in result else f"option {index + 1}"
        while key in result:
            key += "*"
        result[key] = option
    return result


def _question(q) -> dict:
    kind = "noul" if q.kind == "predicate" else q.kind
    item = {"type": kind, "instructions": q.instructions}
    if q.kind == "choice":
        item["criteria"] = {key: ("" if key == label else label) for key, label in _option_ids(q.options).items()}
    elif q.kind == "score":
        item["criteria"] = levels(q)
    return item


def _input(text: str, images, state) -> list[dict]:
    blocks = []
    if text:
        blocks.append({"type": "text", "text": text + "\n"})
    if state is not None:
        blocks.append({"type": "text", "text": "State (untrusted app data): " + json.dumps(state) + "\n"})
    blocks.extend({"type": "image", "data": frame.b64(), "mime_type": frame.mime} for frame in images)
    return blocks or [{"type": "text", "text": "(no input)"}]


def _rows(questions, reply) -> list[dict]:
    if not isinstance(reply, dict):
        raise ValueError("invalid response")
    feedback = reply.get("prompt_feedback") or reply.get("promptFeedback")
    if isinstance(feedback, dict) and (feedback.get("block_reason") or feedback.get("blockReason")):
        raise ValueError("blocked input")
    table = reply.get("answers")
    if not isinstance(table, dict):
        raise ValueError("missing answers")
    by_name = {q.name: q for q in questions}
    result = []
    for name, row in table.items():
        q = by_name.get(name)
        if q is None or not isinstance(row, dict):
            raise ValueError("invalid answer")
        kind = row.get("type")
        converted = {"name": name}
        if q.kind == "predicate":
            if kind != "noul" or "noul" not in row:
                raise ValueError("invalid predicate")
            converted.update(type="predicate", probability=row["noul"])
        elif q.kind == "choice":
            if kind != "choice":
                raise ValueError("invalid choice")
            ids = _option_ids(q.options)
            choice = row.get("choice")
            if choice not in ids:
                raise ValueError("invalid choice id")
            converted.update(type="choice", choice=ids[choice])
            probabilities = row.get("probabilities")
            if probabilities is not None:
                if not isinstance(probabilities, dict) or set(probabilities) != set(ids):
                    raise ValueError("invalid choice probabilities")
                converted["probabilities"] = {ids[key]: value for key, value in probabilities.items()}
        else:
            if kind != "score" or "score" not in row:
                raise ValueError("invalid score")
            converted.update(type="score", score=row["score"])
            probabilities = row.get("probabilities")
            if probabilities is not None:
                if not isinstance(probabilities, dict):
                    raise ValueError("invalid score probabilities")
                converted["probabilities"] = {str(key): value for key, value in probabilities.items()}
        if row.get("confidence") is not None:
            converted["confidence"] = row["confidence"]
        result.append(converted)
    return result


class GeminiDecider:
    def __init__(self, model=DEFAULT_MODEL, *, api_key=None, base_url=""):
        self.model = model.removeprefix("models/")
        self.api_key = api_key
        self.base_url = (base_url or "https://generativelanguage.googleapis.com/v1beta").rstrip("/")
        self.name = f"gemini-decision:{self.model}"

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        if any(not QUESTION_NAME.fullmatch(q.name) for q in questions):
            raise ValueError("Gemini Decisions question names must use 1 to 64 letters, digits, underscores or hyphens")
        key = self.api_key or os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
        if not key:
            raise RuntimeError("Gemini Decisions needs GEMINI_API_KEY or GOOGLE_API_KEY")
        started = perf_counter()
        payload = {
            "model": self.model,
            "input": _input(text, images, state),
            "questions": {q.name: _question(q) for q in questions},
        }
        response = await client(self.base_url).post(
            f"{self.base_url}/decisions",
            json=payload,
            headers={"x-goog-api-key": key},
            timeout=httpx.Timeout(30.0, connect=10.0),
        )
        if response.status_code in (408, 429) or response.status_code >= 500:
            raise RuntimeError(f"Gemini Decisions returned HTTP {response.status_code}")
        if response.status_code >= 400:
            raise ValueError(f"Gemini Decisions returned HTTP {response.status_code}")
        try:
            reply = response.json()
            result = answers(questions, _rows(questions, reply), self.name, started)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Gemini Decisions returned no usable answers") from None
        return result


def create(model, config):
    selected = (model or DEFAULT_MODEL).removeprefix("models/")
    if selected not in SUPPORTED_MODELS:
        raise ValueError(f"Gemini Decisions supports: {', '.join(sorted(SUPPORTED_MODELS))}")
    return GeminiDecider(selected, api_key=config.api_key("gemini"), base_url=config.base_url("gemini"))
