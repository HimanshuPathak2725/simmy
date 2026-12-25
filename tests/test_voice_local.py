"""Voice language handling, Gemini STT prompt, offline multilingual local decider,
and shared test fixtures (`offline`, `whisper`, `_fake_capture`)."""

import asyncio
import io
import json
import socket
import threading
import wave
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from simmy.audio.stt import (
    GeminiTranscription,
    language_name,
    make_stt,
    normalize_language,
    voice_stays_local,
)
from simmy.brain.prompt import system_prompt
from simmy.cli import build_parser, main, voice_check
from simmy.config import Config
from simmy.decide import base as dq
from simmy.decide.local import LocalDecider, risk_level

SPANISH = "Abre una pestaña nueva."


# ------------------------------------------------------------------ fixtures
def _loopback(address) -> bool:
    if isinstance(address, (str, bytes)):  # AF_UNIX path
        return True
    host = address[0]
    return host in {"127.0.0.1", "::1", "localhost"} or str(host).startswith("127.")


@pytest.fixture
def offline(monkeypatch):
    """Block every connection and name lookup that is not loopback."""
    real_connect, real_connect_ex, real_gai = socket.socket.connect, socket.socket.connect_ex, socket.getaddrinfo
    blocked: list = []

    def connect(self, address):
        if not _loopback(address):
            blocked.append(address)
            raise OSError(f"network blocked in test: {address}")
        return real_connect(self, address)

    def connect_ex(self, address):
        if not _loopback(address):
            blocked.append(address)
            return 65  # EHOSTUNREACH
        return real_connect_ex(self, address)

    def getaddrinfo(host, *a, **kw):
        h = host.decode() if isinstance(host, bytes) else host
        if h is not None and not _loopback((h,)):
            blocked.append(h)
            raise socket.gaierror(f"name lookup blocked in test: {h}")
        return real_gai(host, *a, **kw)

    monkeypatch.setattr(socket.socket, "connect", connect)
    monkeypatch.setattr(socket.socket, "connect_ex", connect_ex)
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    with pytest.raises(OSError):  # the block itself works
        socket.create_connection(("93.184.216.34", 80), timeout=1)
    blocked.clear()
    return blocked


class FakeWhisper:
    """Loopback HTTP fixture kept for voice wire tests."""

    def __init__(self, text=SPANISH, status=200, location=None):
        self.text, self.status, self.location = text, status, location
        self.requests: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.requests.append({"method": "GET", "path": self.path})
                body = b'{"data": []}' if self.path.endswith("/models") else b"ok"
                self.send_response(200)
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                raw = self.rfile.read(int(self.headers["content-length"]))
                msg = BytesParser(policy=HTTP).parsebytes(
                    b"content-type: " + self.headers["content-type"].encode() + b"\r\n\r\n" + raw
                )
                fields, wav = {}, b""
                for part in msg.iter_parts():
                    name = part.get_param("name", header="content-disposition")
                    if part.get_filename():
                        wav = part.get_payload(decode=True)
                    else:
                        fields[name] = part.get_content().strip()
                with wave.open(io.BytesIO(wav)) as w:
                    audio = {"rate": w.getframerate(), "seconds": w.getnframes() / w.getframerate()}
                outer.requests.append(
                    {
                        "method": "POST",
                        "path": self.path,
                        "fields": fields,
                        "audio": audio,
                        "auth": self.headers.get("authorization"),
                    }
                )
                if outer.location:
                    self.send_response(outer.status)
                    self.send_header("location", outer.location)
                    self.send_header("content-length", "0")
                    self.end_headers()
                    return
                body = json.dumps({"text": outer.text}).encode()
                self.send_response(outer.status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def posts(self):
        return [r for r in self.requests if r["method"] == "POST"]

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def whisper(monkeypatch):
    fake = FakeWhisper()
    monkeypatch.setenv("SIMMY_WHISPER_LOCAL_BASE_URL", fake.url)
    yield fake
    fake.close()


def _fake_capture(monkeypatch):
    from simmy.types import DisplayGeometry
    from simmy.win_wic import RawImage

    class Backend:
        name = "test"

        def grab(self, display, max_edge):
            return RawImage.new("RGB", (320, 200), "white")

    display = DisplayGeometry(1, 0, 0, 320, 200, 1.0)
    monkeypatch.setattr("simmy.capture.backends.make_backend", lambda *a, **k: Backend())
    monkeypatch.setattr("simmy.capture.displays.pick_display", lambda *a, **k: display)
    monkeypatch.setattr("simmy.capture.displays.cursor_position", lambda: (10.0, 10.0))


# --------------------------------------------------------------- language
def test_language_codes_normalize_and_reject_junk():
    assert normalize_language("") == "" and normalize_language("auto") == ""
    assert normalize_language("ES") == "es" and normalize_language("pt-BR") == "pt"
    assert normalize_language("pt_BR") == "pt" and normalize_language("zh-Hans") == "zh"
    assert language_name("es") == "Spanish" and language_name("hi") == "Hindi"
    for bad in ("--provider", "español", "e", "es es", "12"):
        with pytest.raises(ValueError):
            normalize_language(bad)
    with pytest.raises(SystemExit):
        main(["doctor", "--stt-language", "--bad--"])


def test_planner_prompt_names_the_language_and_keeps_commands_english():
    plain = system_prompt()
    assert "any language" in plain and "Language: the user speaks" not in plain
    es = system_prompt(language="es")
    assert "the user speaks Spanish" in es and "Command words stay in English" in es
    assert system_prompt(language="ja").count("Japanese") >= 2


def test_gemini_transcription_names_the_language_in_its_prompt():
    es = make_stt("gemini:gemini-3.5-flash-lite", Config(stt_language="es"))
    assert isinstance(es, GeminiTranscription) and es.prompt.startswith("The speaker uses Spanish.")
    assert make_stt("gemini:x", Config()).prompt == GeminiTranscription._PROMPT


def test_voice_stays_local_is_false_and_non_gemini_stt_is_refused():
    assert voice_stays_local(Config()) is False
    assert voice_stays_local(Config(stt="whisper-local")) is False
    for spec in ("whisper-local", "openai:gpt-4o-mini-transcribe", "deepseek:asr", "parakeet:v3"):
        with pytest.raises(ValueError, match="Gemini"):
            make_stt(spec, Config(gemini_only=False))


# ------------------------------------------------------------------ doctor
def test_doctor_voice_check_reports_gemini_and_refuses_non_gemini(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    line, fix = voice_check(Config(stt="gemini:gemini-3.5-flash-lite", stt_language="es"))
    assert "sent to https://generativelanguage.googleapis.com/v1beta" in line and "Spanish" in line
    assert fix is not None and "GEMINI_API_KEY" in fix and "INR 0" in fix

    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "SyFakeTestKey0123456789abcdefghijklm")
    line, fix = voice_check(Config(stt="gemini:gemini-3.5-flash-lite", stt_language="es"))
    assert "key missing" not in line and fix is None

    line, fix = voice_check(Config(stt="whisper-local"))
    assert "disabled" in line and fix is not None


def test_doctor_prints_the_voice_line(capsys, monkeypatch):
    import simmy.cli as cli

    monkeypatch.setenv("GEMINI_API_KEY", "AIza" + "SyFakeTestKey0123456789abcdefghijklm")
    monkeypatch.setattr(cli, "_perm_checks", lambda: [])
    monkeypatch.setattr(cli, "app_selection", lambda: (None, None))
    monkeypatch.setattr(cli, "_port_open", lambda *a: False)
    assert main(["doctor", "--stt", "gemini:gemini-3.5-flash-lite", "--stt-language", "es"]) == 0
    out = capsys.readouterr().out
    assert "Voice (speech-to-text): gemini:gemini-3.5-flash-lite" in out and "Spanish" in out


# ------------------------------------------------- multilingual local checks
def test_offline_decider_hears_requests_and_risk_in_other_languages():
    d = LocalDecider()

    def addressed(text):
        return asyncio.run(d.decide([dq.addressed_to_agent()], text=text))[0].probability

    for text in (
        "abre una pestaña nueva",
        "ouvre un nouvel onglet",
        "öffne einen neuen Tab",
        "abra uma nova aba",
        "открой новую вкладку",
        "افتح علامة تبويب جديدة",
        "नया टैब खोलो",
        "打开一个新标签页",
        "新しいタブを開いて",
        "새 탭 열어줘",
    ):
        assert addressed(text) > 0.5, text
    assert addressed("yeah see you tomorrow") < 0.5
    assert addressed("we had such a nice day") < 0.5
    for text in ("I'll procure the parts", "they formed a clique", "I've a feeling it will rain"):
        assert addressed(text) < 0.5, text
    for text in (
        "envía el correo",
        "supprime le fichier",
        "lösche alles",
        "pague a conta",
        "удали файл",
        "احذف الملف",
        "फ़ाइल हटाओ",
        "删除文件",
        "ファイルを削除",
        "파일 삭제",
    ):
        assert risk_level(text) == 4.0, text


def test_session_created_reports_voice_local_false():
    from jsonschema import Draft202012Validator

    from simmy.server.session import Session

    spec = json.loads((Path(__file__).resolve().parents[1] / "protocol" / "simmy-protocol.v1.json").read_text())
    validator = Draft202012Validator(spec)

    class WS:
        def __init__(self):
            self.sent = []

        async def send(self, msg):
            self.sent.append(json.loads(msg))

    async def created(stt):
        ws = WS()
        await Session(Config(stt=stt, provider="fake:demo", decider="local"), ws=ws).create(
            {"mode": "dry-run", "modes": ["dry-run"]}
        )
        return next(e for e in ws.sent if e["type"] == "session.created")

    for stt in ("gemini:gemini-3.5-flash-lite", "fake:x"):
        ev = asyncio.run(created(stt))
        assert ev["data"]["voice_local"] is False, stt
        assert not list(validator.iter_errors(ev)), ev


def test_cli_flags_exist():
    for argv in (
        ["run", "--stt-language", "es"],
        ["serve", "--stt-language", "fr"],
        ["doctor", "--stt", "gemini:gemini-3.5-flash-lite"],
    ):
        assert build_parser().parse_args(argv).stt_language in {"es", "fr", None}
