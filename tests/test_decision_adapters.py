"""Offline contract tests for the Gemini Decisions and local Nemotron adapters."""

import asyncio
from types import SimpleNamespace

import pytest

from openskydive.decide.base import Question
from openskydive.decide import gemini_decisions, nemotron


class FakeResponse:
    def __init__(self, body, status=200):
        self.body, self.status_code = body, status

    def json(self):
        return self.body


class FakeClient:
    def __init__(self, response):
        self.response, self.calls = response, []

    async def post(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


def questions():
    return [
        Question("addressed", "predicate", "Addressed to assistant?"),
        Question("target", "choice", "Which target?", ["Save", "Cancel"]),
        Question("risk", "score", "Risk level?", levels=3),
    ]


def test_gemini_adapter_builds_typed_payload_and_maps_answers(monkeypatch):
    client = FakeClient(
        FakeResponse(
            {
                "answers": {
                    "addressed": {"type": "noul", "noul": 0.8},
                    "target": {
                        "type": "choice",
                        "choice": "Save",
                        "probabilities": {"Save": 0.9, "Cancel": 0.1},
                        "confidence": 0.9,
                    },
                    "risk": {"type": "score", "score": 1, "probabilities": {"0": 0.2, "1": 0.7}},
                }
            }
        )
    )
    monkeypatch.setattr(gemini_decisions, "client", lambda _url: client)
    frame = SimpleNamespace(b64=lambda: "encoded", mime="image/jpeg")
    decider = gemini_decisions.GeminiDecider(
        "models/gemini-decision-2", api_key="secret", base_url="https://unit.test/"
    )
    result = asyncio.run(decider.decide(questions(), text="inspect", images=[frame], state={"app": "editor"}))

    url, request = client.calls[0]
    assert url == "https://unit.test/decisions"
    assert request["headers"] == {"x-goog-api-key": "secret"}
    assert request["json"]["input"] == [
        {"type": "text", "text": "inspect\n"},
        {"type": "text", "text": 'State (untrusted app data): {"app": "editor"}\n'},
        {"type": "image", "data": "encoded", "mime_type": "image/jpeg"},
    ]
    assert request["json"]["questions"]["target"]["criteria"] == {"Save": "", "Cancel": ""}
    assert [answer.choice for answer in result if answer.kind == "choice"] == ["Save"]
    assert result[0].probability == 0.8 and result[2].score == 1


def test_gemini_adapter_handles_empty_missing_key_invalid_models_and_http_errors(monkeypatch):
    decider = gemini_decisions.GeminiDecider(api_key="")
    assert asyncio.run(decider.decide([])) == []
    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        asyncio.run(decider.decide([questions()[0]]))
    with pytest.raises(ValueError, match="question names"):
        asyncio.run(gemini_decisions.GeminiDecider(api_key="x").decide([Question("bad name", "predicate", "x")]))
    with pytest.raises(ValueError, match="supports"):
        gemini_decisions.create("other", SimpleNamespace())

    client = FakeClient(FakeResponse({}, status=429))
    monkeypatch.setattr(gemini_decisions, "client", lambda _url: client)
    with pytest.raises(RuntimeError, match="HTTP 429"):
        asyncio.run(gemini_decisions.GeminiDecider(api_key="x").decide([questions()[0]]))
    client.response = FakeResponse({}, status=400)
    with pytest.raises(ValueError, match="HTTP 400"):
        asyncio.run(gemini_decisions.GeminiDecider(api_key="x").decide([questions()[0]]))
    client.response = FakeResponse({"promptFeedback": {"blockReason": "SAFETY"}})
    with pytest.raises(ValueError, match="no usable answers"):
        asyncio.run(gemini_decisions.GeminiDecider(api_key="x").decide([questions()[0]]))


def test_gemini_option_ids_and_row_validation_cover_untrusted_model_output():
    assert gemini_decisions._option_ids(["x", "x", " a ", "line\nbreak"]) == {
        "x": "x",
        "option 2": "x",
        "option 3": " a ",
        "option 4": "line\nbreak",
    }
    q = questions()
    for reply in (None, {"answers": []}, {"answers": {"missing": {}}}, {"answers": {"risk": {"type": "score"}}}):
        with pytest.raises(ValueError):
            gemini_decisions._rows(q, reply)


def test_nemotron_adapter_is_text_only_and_maps_answers(monkeypatch):
    client = FakeClient(
        FakeResponse(
            {
                "answers": {
                    "addressed": {"type": "noul", "noul": 0.9},
                    "target": {"type": "choice", "choice": "Cancel"},
                    "risk": {"type": "score", "score": 2},
                }
            }
        )
    )
    monkeypatch.setattr(nemotron, "client", lambda _url: client)
    decider = nemotron.NemotronDecider(base_url="http://127.0.0.1:8000/v1/")
    result = asyncio.run(decider.decide(questions(), text="clicked cancel", state={"window": "editor"}))
    url, request = client.calls[0]
    assert url == "http://127.0.0.1:8000/v1/systemone"
    assert request["json"]["state"] == {"text": "clicked cancel", "context": {"window": "editor"}}
    assert request["json"]["questions"]["risk"]["criteria"][0].startswith("Level 0")
    assert result[0].probability == 0.9 and result[1].choice == "Cancel" and result[2].score == 2


def test_nemotron_errors_empty_input_and_response_are_safe(monkeypatch):
    decider = nemotron.NemotronDecider()
    assert asyncio.run(decider.decide([])) == []
    with pytest.raises(ValueError, match="text only"):
        asyncio.run(decider.decide([questions()[0]], images=[object()]))

    client = FakeClient(FakeResponse({}, status=503))
    monkeypatch.setattr(nemotron, "client", lambda _url: client)
    with pytest.raises(ValueError, match="HTTP 503"):
        asyncio.run(decider.decide([questions()[0]], text="context"))
    client.response = FakeResponse({"answers": {}})
    with pytest.raises(ValueError, match="no usable answers"):
        asyncio.run(decider.decide([questions()[0]], text="context"))
