"""Gemini model catalog, cache semantics, doctor output, and key redaction.

Every network peer here is a fake HTTP server on 127.0.0.1; any other
connection fails the test (`offline`)."""

from __future__ import annotations

import json
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from simmy import catalog
from simmy.cli import main
from simmy.config import Config

GEMINI_KEY = "AIza" + "SyTest0000Secret0000Value0000abcdef"


def _loopback(address) -> bool:
    host = address[0] if isinstance(address, tuple) else address
    return host in ("127.0.0.1", "::1", "localhost")


@pytest.fixture
def offline(monkeypatch):
    """Block every connection and name lookup that is not loopback."""
    real_connect, real_gai = socket.socket.connect, socket.getaddrinfo
    blocked: list = []

    def connect(self, address):
        if not _loopback(address):
            blocked.append(address)
            raise OSError(f"network blocked in test: {address}")
        return real_connect(self, address)

    def getaddrinfo(host, *a, **kw):
        h = host.decode() if isinstance(host, bytes) else host
        if h is not None and not _loopback((h,)):
            blocked.append(h)
            raise socket.gaierror(f"name lookup blocked in test: {h}")
        return real_gai(host, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    return blocked


class FakeServer:
    """Loopback HTTP server. `routes[(method, path)]` -> callable(body) ->
    (status, content_type, bytes). Records every request."""

    def __init__(self):
        self.requests: list[dict] = []
        self.routes: dict = {}
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _serve(self, method):
                n = int(self.headers.get("content-length") or 0)
                raw = self.rfile.read(n) if n else b""
                body = json.loads(raw) if raw else None
                outer.requests.append(
                    {"method": method, "path": self.path, "headers": dict(self.headers), "body": body}
                )
                route = outer.routes.get((method, self.path))
                status, ctype, data = route(body) if route else (404, "application/json", b'{"error":"nope"}')
                self.send_response(status)
                self.send_header("content-type", ctype)
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._serve("GET")

            def do_POST(self):
                self._serve("POST")

            def log_message(self, *a):
                pass

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    s = FakeServer()
    yield s
    s.close()


GEMINI_BODY = {
    "models": [
        {
            "name": "models/gemini-3.5-flash-lite",
            "displayName": "Gemini 3.5 Flash Lite",
            "inputTokenLimit": 1048576,
            "supportedGenerationMethods": ["generateContent"],
        },
        {
            "name": "models/gemini-3.8-live",
            "displayName": "Gemini 3.8 Live",
            "inputTokenLimit": 131072,
            "supportedGenerationMethods": ["bidiGenerateContent"],
        },
        {
            "name": "models/text-embedding-004",
            "displayName": "Text Embedding",
            "supportedGenerationMethods": ["embedContent"],
        },
        {
            "name": "models/imagen-3.0",
            "displayName": "Imagen 3",
            "supportedGenerationMethods": ["generateContent"],
        },
    ]
}


def catalog_cfg(monkeypatch, server, tmp_path) -> Config:
    monkeypatch.setenv("SIMMY_GEMINI_BASE_URL", server.url + "/v1beta")
    server.routes[("GET", "/v1beta/models")] = lambda _: (200, "application/json", json.dumps(GEMINI_BODY).encode())
    return Config(data_dir=str(tmp_path))


def test_catalog_filters_to_gemini_vision_tool_models(offline, server, monkeypatch, tmp_path):
    cfg = catalog_cfg(monkeypatch, server, tmp_path)
    tested = tmp_path / "tested.json"
    tested.write_text(json.dumps({"models": {"gemini": ["gemini-3.5-flash-lite"]}}))
    cat = catalog.load("gemini", cfg, tested_path=tested)
    assert [m.id for m in cat.models] == ["gemini-3.5-flash-lite", "gemini-3.8-live"]
    ms = cat.filtered(vision=True, tools=True)
    assert [m.id for m in ms] == ["gemini-3.5-flash-lite", "gemini-3.8-live"]
    assert ms[0].tested is True and ms[0].context == 1048576
    assert ms[1].tested is False
    assert offline == []


def test_catalog_request_carries_no_key_even_when_key_is_set(offline, server, monkeypatch, tmp_path):
    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)
    cfg = catalog_cfg(monkeypatch, server, tmp_path)
    catalog.load("gemini", cfg)
    assert len(server.requests) == 1
    req = server.requests[0]
    assert req["method"] == "GET" and req["body"] is None
    names = {k.lower() for k in req["headers"]}
    assert "authorization" not in names and "cookie" not in names and "x-goog-api-key" not in names
    assert GEMINI_KEY not in json.dumps(req)


def test_catalog_cache_fresh_stale_and_offline_fallback(offline, server, monkeypatch, tmp_path):
    cfg = catalog_cfg(monkeypatch, server, tmp_path)
    t0 = 1_797_000_000.0
    first = catalog.load("gemini", cfg, now=lambda: t0)
    assert first.source == "network" and catalog.cache_path(cfg, "gemini").is_file()
    # Under 24 h: served from the cache, no request.
    again = catalog.load("gemini", cfg, now=lambda: t0 + 3600)
    assert again.source == "cache" and len(server.requests) == 1
    # Over 24 h: fetched again.
    later = catalog.load("gemini", cfg, now=lambda: t0 + catalog.TTL_S + 1)
    assert later.source == "network" and len(server.requests) == 2
    # Network fails: the stale cache, with its date.
    server.routes[("GET", "/v1beta/models")] = lambda _: (503, "application/json", b"{}")
    stale = catalog.load("gemini", cfg, now=lambda: t0 + 3 * catalog.TTL_S)
    assert stale.source.startswith("stale cache") and "503" in stale.source
    assert stale.fetched_at == t0 + catalog.TTL_S + 1 and stale.date.endswith("UTC")
    assert [m.id for m in stale.models] == [m.id for m in first.models]


def test_catalog_with_no_network_and_no_cache_is_a_plain_error(offline, monkeypatch, tmp_path):
    monkeypatch.setenv("SIMMY_GEMINI_BASE_URL", "http://127.0.0.1:9/v1beta")
    with pytest.raises(catalog.CatalogError, match="no cached copy"):
        catalog.load("gemini", Config(data_dir=str(tmp_path)))


def test_models_command_lists_qualifying_gemini_models(offline, server, monkeypatch, tmp_path, capsys):
    catalog_cfg(monkeypatch, server, tmp_path)
    conf = tmp_path / "c.toml"
    conf.write_text(f"data_dir = {json.dumps(str(tmp_path))}\n")
    assert main(["models", "--config", str(conf), "--provider", "gemini", "--vision", "--tools"]) == 0
    out = capsys.readouterr().out
    assert "gemini:gemini-3.5-flash-lite" in out
    assert "text-embedding" not in out and "imagen" not in out
    assert main(["models", "--config", str(conf), "--provider", "gemini", "--vision", "--tools", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert data["vendor"] == "gemini"
    assert [m["id"] for m in data["models"]] == ["gemini-3.5-flash-lite", "gemini-3.8-live"]
    assert all(m["vision"] and m["tools"] for m in data["models"])


def test_committed_tested_list_is_valid():
    data = json.loads(catalog.TESTED_FILE.read_text())
    assert set(data["models"]) == set(catalog.CATALOG_VENDORS)
    assert all(isinstance(ids, list) for ids in data["models"].values())


def test_doctor_lists_gemini_key_by_name_only_and_is_cp1252_safe(monkeypatch, capsys):
    from simmy import cli

    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli, "app_selection", lambda *a, **k: (None, None))
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    # Must encode cleanly on Windows cp1252 terminals (strictly ASCII "INR 0", never U+20B9).
    out.encode("cp1252")
    assert "INR 0" in out

    monkeypatch.setenv("GEMINI_API_KEY", GEMINI_KEY)
    assert main(["doctor"]) == 0
    out = capsys.readouterr().out
    assert "found in $GEMINI_API_KEY" in out and GEMINI_KEY not in out
    out.encode("cp1252")


def test_vercel_key_shape_is_redacted():
    from simmy.redact import redact

    assert redact("bad key vck_AbCdEf0123456789xyz here") == "bad key [redacted] here"


def test_cache_dates_are_utc():
    cat = catalog.Catalog("gemini", [], 0.0, "cache")
    assert cat.date == "1970-01-01 00:00 UTC"
