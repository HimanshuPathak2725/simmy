"""Text-only decision adapter for a local Nemotron server."""

from time import perf_counter

from ..providers._http import client
from .structured import answers, levels, validate

DEFAULT_MODEL = "nvidia/NVIDIA-Nemotron-3.5-Decision-8B-NVFP4"


def _questions(questions):
    result = {}
    for q in questions:
        row = {"instructions": q.instructions, "type": "noul" if q.kind == "predicate" else q.kind}
        if q.kind == "choice":
            row["criteria"] = {option: option for option in q.options}
        elif q.kind == "score":
            row["criteria"] = levels(q)
        result[q.name] = row
    return result


def _rows(questions, reply):
    if not isinstance(reply, dict) or not isinstance(reply.get("answers"), dict):
        raise ValueError("invalid response")
    table = reply["answers"]
    expected = {q.name for q in questions}
    if set(table) != expected:
        raise ValueError("incomplete answers")
    result = []
    for q in questions:
        row = table[q.name]
        if not isinstance(row, dict):
            raise ValueError("invalid answer")
        kind = row.get("type")
        converted = {"name": q.name}
        if q.kind == "predicate":
            if kind != "noul" or "noul" not in row:
                raise ValueError("invalid predicate")
            converted.update(type="predicate", probability=row["noul"])
        elif q.kind == "choice":
            choice = row.get("choice")
            if kind != "choice" or choice not in q.options:
                raise ValueError("invalid choice")
            converted.update(type="choice", choice=choice)
        else:
            if kind != "score" or "score" not in row:
                raise ValueError("invalid score")
            converted.update(type="score", score=row["score"])
        result.append(converted)
    return result


class NemotronDecider:
    text_only = True

    def __init__(self, model=DEFAULT_MODEL, *, base_url="http://127.0.0.1:8000/v1"):
        self.model = model
        self.base_url = base_url.rstrip("/")
        self.name = f"nemotron:{model}"

    async def decide(self, questions, *, text="", images=(), state=None):
        if not questions:
            return []
        validate(questions)
        if images and not text and not state:
            raise ValueError("Nemotron reads text only; provide textual context for this decision")
        started = perf_counter()
        response = await client(self.base_url).post(
            f"{self.base_url}/systemone",
            json={
                "model": self.model,
                "state": {"text": text, "context": state or {}},
                "questions": _questions(questions),
            },
            timeout=10,
        )
        if response.status_code >= 400:
            raise ValueError(f"Nemotron server returned HTTP {response.status_code}")
        try:
            return answers(questions, _rows(questions, response.json()), self.name, started)
        except (ValueError, TypeError, RecursionError):
            raise ValueError("Nemotron server returned no usable answers") from None


def create(model, config):
    return NemotronDecider(model or DEFAULT_MODEL, base_url=config.base_url("nemotron"))
