import asyncio

import httpx

from simmy.providers import _http


def collect(monkeypatch, body: str) -> list[str]:
    async def stream():
        transport = httpx.MockTransport(lambda _: httpx.Response(200, text=body))
        async with httpx.AsyncClient(transport=transport) as client:
            monkeypatch.setattr(_http, "client", lambda base_url="": client)
            out: list[str] = []
            async for ev in _http.sse_json("https://example.invalid/stream", headers={}, payload={}):
                for cand in ev.get("candidates", []):
                    for part in cand.get("content", {}).get("parts", []):
                        if part.get("text"):
                            out.append(part["text"])
            return out

    return asyncio.run(stream())


def test_multiline_event_keeps_nested_data_and_ignores_comments(monkeypatch):
    body = (
        "event: message\r\n"
        'data: {"candidates": [\r\n'
        ": keepalive\r\n"
        'data: {"content": {"parts": [{"text": "hello"}]}}\r\n'
        "data:]}\r\n\r\n"
        "data: [DONE]\r\n\r\n"
        'data: {"candidates": [{"content": {"parts": [{"text": "ignored"}]}}]}\r\n\r\n'
    )
    assert collect(monkeypatch, body) == ["hello"]


def test_blank_line_discards_incomplete_event_and_eof_keeps_last_event(monkeypatch):
    body = 'data: {"candidates":\n\ndata: {"candidates":\ndata: [{"content": {"parts": [{"text": "last"}]}}]}'
    assert collect(monkeypatch, body) == ["last"]


def test_single_line_events_without_blank_separators(monkeypatch):
    body = (
        'data: {"candidates": [{"content": {"parts": [{"text": "one"}]}}]}\n'
        'data: {"candidates": [{"content": {"parts": [{"text": "two"}]}}]}\n'
        "data: [DONE]\n"
    )
    assert collect(monkeypatch, body) == ["one", "two"]


def test_bad_line_does_not_hide_next_complete_object(monkeypatch):
    body = 'data: not-json\ndata: {"candidates": [{"content": {"parts": [{"text": "ok"}]}}]}\n\n'
    assert collect(monkeypatch, body) == ["ok"]
