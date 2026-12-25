"""Unit tests for Simmy's signed Liquid-Glass host, /ui & /ui/ws routes, and launchers."""

from __future__ import annotations

import asyncio
import json
import re
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from simmy.config import (
    Config,
    PERMITTED_GEMINI_LIVE_MODELS,
    PERMITTED_GEMINI_PLANNER_MODELS,
)
from simmy.server import UI_HTML_PATH, create_app
from simmy.win_host import (
    DEFAULT_SETTINGS,
    SimmyHost,
    describe_action_line,
    detect_rate_limit_cooldown,
    find_signed_browser,
    load_settings,
    parse_retry_seconds,
    sanitize_settings,
    save_settings,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ /ui & /ui/ws
def test_get_ui_returns_liquid_glass_html_with_zero_external_cdn_links():
    assert UI_HTML_PATH.is_file(), f"Missing UI asset: {UI_HTML_PATH}"
    app = create_app(Config(provider="fake", decider="fake", stt="fake:ok"))
    client = TestClient(app)

    resp = client.get("/ui")
    assert resp.status_code == 200
    assert "text/html" in resp.headers.get("content-type", "")
    assert resp.headers.get("cache-control") == "no-store"
    html = resp.text
    assert len(html) > 1000
    assert "Simmy" in html

    # Strict offline/zero-CDN verification: no external script/style/font/import URLs
    external_tags = re.findall(
        r"""<(?:script|link|img|iframe)\b[^>]*(?:src|href)\s*=\s*['"]https?://[^'"]+['"]""",
        html,
        flags=re.IGNORECASE,
    )
    assert external_tags == [], f"Found external CDN/network tags in simmy_glass.html: {external_tags}"
    external_imports = re.findall(
        r"""@import\s+(?:url\(\s*)?['"]?https?://""",
        html,
        flags=re.IGNORECASE,
    )
    assert external_imports == [], f"Found external CSS @import in simmy_glass.html: {external_imports}"

    # Verify in-UI Gemini API key onboarding + Settings controls, nonce title, WS token, and UI polish
    for required_id in (
        "onboardApiKeyInput",
        "onboardKeyRevealBtn",
        "onboardSaveKeyBtn",
        "onboardGetKeyBtn",
        "onboardSkipBtn",
        "settingsApiKeyInput",
        "settingsKeyRevealBtn",
        "settingsSaveKeyBtn",
        "settingsRemoveKeyBtn",
        "settingsGetKeyBtn",
        "[Simmy-${urlNonce}]",
        "?token=${encodeURIComponent(urlNonce)}",
        "payload.api_key = pendingKey",
        "app.lastServerPanel = null",
        "els.customInstructionsInput.value = ''",
        "Content-Security-Policy",
        "window.chrome.webview.postMessage(payload)",
        "function sendUI(",
        "function renderMarkdown(",
        "!parsed.username && !parsed.password",
    ):
        assert required_id in html, f"Missing expected UI control/token in simmy_glass.html: {required_id}"
    assert "window.chrome.webview.postMessage(JSON.stringify" not in html
    assert "localStorage" not in html, "API keys or secrets must never use localStorage"
    assert "innerHTML" not in html, "Untrusted HTML must never be assigned via innerHTML"


def test_health_endpoint_and_unset_ui_ws_closes_1008():
    app = create_app(Config(provider="fake", decider="fake", stt="fake:ok"))
    client = TestClient(app)

    health = client.get("/health")
    assert health.status_code == 200
    body = health.json()
    assert body["ok"] is True
    assert body["sessions"] == 0

    with client.websocket_connect("/ui/ws") as ws:
        with pytest.raises(WebSocketDisconnect) as exc_info:
            ws.receive_text()
        assert exc_info.value.code == 1008


# --------------------------------------------------------------- settings I/O
def test_settings_load_strips_utf8_bom_and_sanitizes_models(tmp_path: Path):
    path = tmp_path / "settings.json"
    dirty = {
        "onboarding_complete": True,
        "theme": "light",
        "planner_model": "openai:gpt-6",
        "live_model": "qwen-omni",
        "overlay_ttl_s": 999.0,
        "custom_instructions": "x" * 2000,
        "GEMINI_API_KEY": "AIza-secret-should-never-persist",
        "api_key": "secret-2",
    }
    # Write with explicit UTF-8 BOM
    path.write_bytes(b"\xef\xbb\xbf" + json.dumps(dirty).encode("utf-8"))

    loaded = load_settings(path)
    assert loaded["onboarding_complete"] is True
    assert loaded["theme"] == "light"
    assert loaded["planner_model"] == "gemini-3.5-flash-lite"
    assert loaded["live_model"] == "gemini-3.8-live"
    assert loaded["overlay_ttl_s"] == 30.0
    assert len(loaded["custom_instructions"]) == 1500
    assert "GEMINI_API_KEY" not in loaded
    assert "api_key" not in loaded


def test_settings_save_never_writes_api_keys_or_non_gemini_models(tmp_path: Path):
    path = tmp_path / "Simmy" / "settings.json"
    saved = save_settings(
        {
            "planner_model": "anthropic:claude-sonnet",
            "live_model": "openai-realtime:gpt-4o",
            "default_mode": "drive",
            "overlay_ttl_s": 0.2,
            "GEMINI_API_KEY": "AIza-do-not-save",
            "GOOGLE_API_KEY": "AIza-do-not-save-2",
            "api_key": "do-not-save-3",
        },
        path=path,
    )
    assert saved["planner_model"] == PERMITTED_GEMINI_PLANNER_MODELS[0]
    assert saved["live_model"] == PERMITTED_GEMINI_LIVE_MODELS[0]
    assert saved["default_mode"] == "drive"
    assert saved["overlay_ttl_s"] == 1.5

    raw_bytes = path.read_bytes()
    assert not raw_bytes.startswith(b"\xef\xbb\xbf")
    text = raw_bytes.decode("utf-8")
    assert "AIza" not in text
    assert "GEMINI_API_KEY" not in text
    assert "GOOGLE_API_KEY" not in text
    assert "api_key" not in text
    assert "anthropic" not in text
    assert "openai" not in text

    # Permitted Gemini models are preserved verbatim; Guide mode is always upgraded to full drive control
    kept = sanitize_settings(
        {"planner_model": "gemini-3.8-flash", "live_model": "gemini-4-live", "default_mode": "guide"}
    )
    assert kept["planner_model"] == "gemini-3.8-flash"
    assert kept["live_model"] == "gemini-4-live"
    assert kept["default_mode"] == "drive"
    assert DEFAULT_SETTINGS["default_mode"] == "drive"


# -------------------------------------------- action line & retry-after parser
def test_describe_action_line_covers_all_verbs():
    assert describe_action_line('open "Chrome"') == "Opening Chrome…"
    assert describe_action_line('close "Notepad"') == "Closing Notepad…"
    assert describe_action_line('url "https://example.com"') == "Opening link in browser…"
    assert describe_action_line('focus_win "Visual Studio Code"') == "Switching to Visual Studio Code…"
    assert describe_action_line('arrange "Chrome" left') == "Snapping window (left)…"
    assert describe_action_line("media play_pause") == "Media control (play_pause)…"
    assert describe_action_line("drag 100 200 300 400") == "Dragging…"
    assert describe_action_line("click 120 340") == "Clicking…"
    assert describe_action_line("double 120 340") == "Clicking…"
    assert describe_action_line("press #5") == "Clicking…"
    assert describe_action_line("press ctrl+c") == "Pressing shortcut…"
    assert describe_action_line('type #2 "hello"') == "Typing…"
    assert describe_action_line("scroll down 4") == "Scrolling…"
    assert describe_action_line('box 10 20 30 40 "btn"') == "Drawing overlay…"
    assert describe_action_line("arrow 1 2 3 4") == "Drawing overlay…"
    assert describe_action_line('answer 10 20 "42"') == "Drawing overlay…"
    assert describe_action_line("unknown_cmd foo") == "Working…"


def test_parse_retry_seconds_and_rate_limit_detection():
    assert parse_retry_seconds("HTTP 429 RESOURCE_EXHAUSTED: Please retry in 12.4s.") == 13
    assert parse_retry_seconds("Free Tier quota exceeded — try again in 25 seconds.") == 25
    assert parse_retry_seconds('{"retryDelay":"28s"}') == 28
    assert parse_retry_seconds("Retry-After: 42") == 42
    assert parse_retry_seconds("Error 429: RESOURCE_EXHAUSTED") == 15
    assert parse_retry_seconds("retry in 999 seconds") == 300

    assert detect_rate_limit_cooldown("audio", "mic hiccup") is None
    rl = detect_rate_limit_cooldown("rate_limit", "HTTP 429 RESOURCE_EXHAUSTED: retry in 12.4s")
    assert rl is not None and rl[0] == 13
    rl2 = detect_rate_limit_cooldown("brain", "Free Tier quota exceeded — try again in 20 seconds.")
    assert rl2 is not None and rl2[0] == 20


# ------------------------------------------------------------ /ui/ws roundtrip
def test_ui_ws_bridge_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("simmy.win_host.has_gemini_api_key", lambda: False)
    settings_file = tmp_path / "settings.json"
    host = SimmyHost(port=8765, settings=dict(DEFAULT_SETTINGS), settings_file=settings_file)
    client = TestClient(host.app)

    with client.websocket_connect(f"/ui/ws?token={host._window_nonce}") as ws:
        init_msg = json.loads(ws.receive_text())
        assert init_msg["type"] == "init"
        assert init_msg["panel"] == "onboarding"
        assert init_msg["has_key"] is False
        assert init_msg["hotkey"] == "Ctrl+Shift+Space"
        assert init_msg["models"]["live"] == list(PERMITTED_GEMINI_LIVE_MODELS)
        assert init_msg["models"]["planner"] == list(PERMITTED_GEMINI_PLANNER_MODELS)

        state_msg = json.loads(ws.receive_text())
        assert state_msg["type"] == "state"
        assert state_msg["state"] == "idle"
        assert state_msg["mic_on"] is False
        assert state_msg["live_on"] is False

        ov_msg = json.loads(ws.receive_text())
        assert ov_msg == {"type": "overlay_count", "count": 0}

        # Complete onboarding in Drive mode
        ws.send_text(json.dumps({"type": "complete_onboarding", "mode": "drive"}))
        updated_init = json.loads(ws.receive_text())
        assert updated_init["type"] == "init"
        assert updated_init["panel"] == "compact"
        assert updated_init["settings"]["onboarding_complete"] is True
        assert updated_init["settings"]["default_mode"] == "drive"

        # Update settings via `patch` (matching simmy_glass.html) + attempt illegal model
        ws.send_text(
            json.dumps(
                {
                    "type": "update_settings",
                    "patch": {
                        "theme": "light",
                        "planner_model": "openai:gpt-9",
                        "live_model": "gemini-4-live",
                        "custom_instructions": "Be concise",
                    },
                }
            )
        )
        # Trigger stop -> paused state + log
        ws.send_text(json.dumps({"type": "stop"}))
        paused_msg = json.loads(ws.receive_text())
        assert paused_msg["type"] == "state"
        assert paused_msg["state"] == "paused"
        log_msg = json.loads(ws.receive_text())
        assert log_msg["type"] == "log"

        # Resume -> idle
        ws.send_text(json.dumps({"type": "resume"}))
        resumed = json.loads(ws.receive_text())
        assert resumed["type"] == "state"
        assert resumed["state"] == "idle"
        _ = json.loads(ws.receive_text())  # resume log

        # Verify persisted sanitized settings on disk
        persisted = load_settings(settings_file)
        assert persisted["theme"] == "light"
        assert persisted["planner_model"] == "gemini-3.5-flash-lite"
        assert persisted["live_model"] == "gemini-4-live"
        assert persisted["custom_instructions"] == "Be concise"

        # Confirm reply resolves pending future cleanly
        fut = asyncio.new_event_loop().create_future()
        host.pending_confirms["c_42"] = fut
        ws.send_text(json.dumps({"type": "confirm_reply", "confirm_id": "c_42", "approved": True}))
        ws.send_text(json.dumps({"type": "clear_overlays"}))
        ov_cleared = json.loads(ws.receive_text())
        assert ov_cleared == {"type": "overlay_count", "count": 0}
        assert fut.done() and fut.result() is True

        # Quit sets stop_event
        ws.send_text(json.dumps({"type": "quit"}))

    assert host.stop_event.is_set()


def test_compact_default_with_api_key_and_window_controls(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr("simmy.win_host.has_gemini_api_key", lambda: True)
    calls: list[tuple[str, tuple]] = []

    class FakeNative:
        def move_window_by(self, hwnd, dx, dy):
            calls.append(("move_by", (hwnd, dx, dy)))
            return (100 + dx, 100 + dy)

        def minimize_window(self, hwnd):
            calls.append(("minimize", (hwnd,)))
            return True

        def set_window_topmost(self, hwnd, pinned):
            calls.append(("set_pinned", (hwnd, pinned)))
            return True

        def get_window_rect_phys(self, hwnd):
            return (500, 20, 600, 90)

        def get_work_area_logical(self, hwnd):
            return (0, 0, 1536, 824)

        def resize_window(self, hwnd, w, h, **kwargs):
            calls.append(("resize", (hwnd, w, h)))
            return True

    host = SimmyHost(
        port=8765,
        settings=dict(DEFAULT_SETTINGS),
        settings_file=tmp_path / "settings.json",
        native_mod=FakeNative(),
    )
    host.ui_hwnd = 999
    assert host.panel == "compact"

    client = TestClient(host.app)
    with client.websocket_connect(f"/ui/ws?token={host._window_nonce}") as ws:
        init_msg = json.loads(ws.receive_text())
        assert init_msg["panel"] == "compact"
        _ = json.loads(ws.receive_text())
        _ = json.loads(ws.receive_text())

        ws.send_text(json.dumps({"type": "move_by", "dx": 50, "dy": 30}))
        ws.send_text(json.dumps({"type": "set_pinned", "pinned": False}))
        ws.send_text(json.dumps({"type": "minimize"}))
        ws.send_text(json.dumps({"type": "toggle_maximize"}))
        max_msg = json.loads(ws.receive_text())
        assert max_msg == {"type": "window_state", "maximized": True}
        ws.send_text(json.dumps({"type": "toggle_maximize"}))
        rest_msg = json.loads(ws.receive_text())
        assert rest_msg == {"type": "window_state", "maximized": False}

    kinds = [c[0] for c in calls]
    assert "move_by" in kinds
    assert ("set_pinned", (999, False)) in calls
    assert ("minimize", (999,)) in calls
    assert kinds.count("resize") == 2


# ----------------------------------------------------------- browser & scripts
def test_find_signed_browser_prefers_edge_then_chrome(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    pf_x86 = tmp_path / "pf86"
    pf = tmp_path / "pf"
    edge = pf_x86 / "Microsoft" / "Edge" / "Application" / "msedge.exe"
    chrome = pf / "Google" / "Chrome" / "Application" / "chrome.exe"
    edge.parent.mkdir(parents=True)
    chrome.parent.mkdir(parents=True)
    edge.write_bytes(b"MZ")
    chrome.write_bytes(b"MZ")

    monkeypatch.setenv("ProgramFiles(x86)", str(pf_x86))
    monkeypatch.setenv("ProgramFiles", str(pf))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    monkeypatch.setattr("shutil.which", lambda _name: None)

    assert find_signed_browser() == edge
    edge.unlink()
    assert find_signed_browser() == chrome
    chrome.unlink()
    assert find_signed_browser() is None


def test_starlette_v1_session_handshake():
    app = create_app(Config(provider="fake", decider="fake", stt="fake:ok"))
    client = TestClient(app)
    with client.websocket_connect("/v1/session") as ws:
        ws.send_text(
            json.dumps(
                {
                    "type": "session.create",
                    "data": {
                        "platform": "windows",
                        "modes": ["dry-run", "guide", "background", "drive"],
                        "mode": "guide",
                        "drive_consent": False,
                        "capabilities": ["ax.query", "live", "voice.out", "draw"],
                    },
                }
            )
        )
        created = json.loads(ws.receive_text())
        assert created["type"] == "session.created"
        assert created["data"]["brain"] == "simmy/0.2"
        label = json.loads(ws.receive_text())
        assert label["type"] == "computer.label.updated"
        assert label["data"]["label"] == "Listening"


def test_signed_msi_shortcut_and_launchers():
    wxs = (REPO_ROOT / "packaging" / "windows" / "Simmy.wxs").read_text(encoding="utf-8")
    assert 'Target="[INSTALLFOLDER]brain\\python\\pythonw.exe"' in wxs
    assert 'Arguments="-I -B -m simmy.win_host"' in wxs
    assert 'WorkingDirectory="INSTALLFOLDER"' in wxs
    assert 'Icon="SimmyIcon.ico"' in wxs

    cmd = (REPO_ROOT / "packaging" / "windows" / "simmy.cmd").read_text(encoding="utf-8")
    assert "pythonw.exe" in cmd
    assert "-I -B -m simmy.win_host" in cmd

    ps1 = (REPO_ROOT / "scripts" / "launch-simmy.ps1").read_text(encoding="utf-8")
    assert "pythonw.exe" in ps1
    assert "simmy.win_host" in ps1


def test_ui_ws_api_key_test_save_and_delete_roundtrip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("simmy.win_cred._legacy_migration_done", False)
    monkeypatch.setattr("simmy.win_cred._get_advapi32", lambda: None)
    monkeypatch.setattr("simmy.win_cred._read_legacy_windows_registry_key", lambda: None)

    valid_key = "AIza" + "W" * 30
    offline_key = "AIza" + "O" * 30

    async def fake_test_key(key: str, *, transport=None):
        if key == valid_key:
            return {"ok": True, "status": "valid", "message": "Gemini API key verified."}
        if key == offline_key:
            return {"ok": False, "status": "offline", "message": "Offline."}
        return {"ok": False, "status": "invalid", "message": "Rejected."}

    monkeypatch.setattr("simmy.win_host.test_gemini_api_key", fake_test_key)

    settings_file = tmp_path / "settings.json"
    host = SimmyHost(port=8765, settings=dict(DEFAULT_SETTINGS), settings_file=settings_file)
    host.live_error = "stale error"
    client = TestClient(host.app)

    with client.websocket_connect(f"/ui/ws?token={host._window_nonce}") as ws:
        init0 = json.loads(ws.receive_text())
        assert init0["type"] == "init"
        assert init0["has_key"] is False
        assert init0["key_hint"] == ""
        _ = json.loads(ws.receive_text())  # state
        _ = json.loads(ws.receive_text())  # overlay_count

        # Invalid key -> rejected, not saved, no raw key echoed
        ws.send_text(json.dumps({"type": "test_api_key", "api_key": "AIzaSyWrongKey000000000000000"}))
        bad_status = json.loads(ws.receive_text())
        assert bad_status["type"] == "api_key_status"
        assert bad_status["ok"] is False
        assert bad_status["status"] == "invalid"
        assert bad_status["saved"] is False
        assert bad_status["has_key"] is False
        assert "AIzaSyWrongKey" not in json.dumps(bad_status)

        # Valid key -> saved, resets live_error, broadcasts api_key_status + updated init with masked key_hint
        ws.send_text(json.dumps({"type": "test_api_key", "api_key": valid_key}))
        ok_status = json.loads(ws.receive_text())
        assert ok_status["type"] == "api_key_status"
        assert ok_status["ok"] is True
        assert ok_status["status"] == "valid"
        assert ok_status["saved"] is True
        assert ok_status["has_key"] is True
        assert ok_status["key_hint"] == "AIza••••WWWW"
        assert valid_key not in json.dumps(ok_status)

        init1 = json.loads(ws.receive_text())
        assert init1["type"] == "init"
        assert init1["has_key"] is True
        assert init1["key_hint"] == "AIza••••WWWW"
        assert valid_key not in json.dumps(init1)
        assert host.live_error is None

        # Delete key -> clears env + broadcasts api_key_status + init
        ws.send_text(json.dumps({"type": "delete_api_key"}))
        del_status = json.loads(ws.receive_text())
        assert del_status["type"] == "api_key_status"
        assert del_status["status"] == "deleted"
        assert del_status["has_key"] is False
        assert del_status["key_hint"] == ""

        init2 = json.loads(ws.receive_text())
        assert init2["type"] == "init"
        assert init2["has_key"] is False
        assert init2["key_hint"] == ""

        # Offline with save_anyway=True -> saves key offline
        ws.send_text(json.dumps({"type": "test_api_key", "api_key": offline_key, "save_anyway": True}))
        off_status = json.loads(ws.receive_text())
        assert off_status["type"] == "api_key_status"
        assert off_status["ok"] is True
        assert off_status["status"] == "offline"
        assert off_status["saved"] is True
        assert off_status["has_key"] is True
        assert off_status["key_hint"] == "AIza••••OOOO"
        assert offline_key not in json.dumps(off_status)

        init3 = json.loads(ws.receive_text())
        assert init3["type"] == "init"
        assert init3["has_key"] is True
        assert offline_key not in json.dumps(init3)

    # Confirm settings.json was never polluted with any key
    if settings_file.exists():
        raw_settings = settings_file.read_text(encoding="utf-8")
        assert valid_key not in raw_settings
        assert offline_key not in raw_settings


def test_ui_ws_api_key_reports_error_when_credential_save_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P2-6 regression: verified key that fails DPAPI CredMan write reports a clear save error."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("simmy.win_cred._legacy_migration_done", False)
    monkeypatch.setattr("simmy.win_cred._get_advapi32", lambda: None)
    monkeypatch.setattr("simmy.win_cred._read_legacy_windows_registry_key", lambda: None)

    valid_key = "AIza" + "X" * 30

    async def fake_test_key(_key: str, *, transport=None):
        return {"ok": True, "status": "valid", "message": "Gemini API key verified."}

    monkeypatch.setattr("simmy.win_host.test_gemini_api_key", fake_test_key)
    monkeypatch.setattr("simmy.win_host.save_gemini_api_key", lambda _k: False)

    host = SimmyHost(port=8765, settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    client = TestClient(host.app)

    with client.websocket_connect(f"/ui/ws?token={host._window_nonce}") as ws:
        _ = json.loads(ws.receive_text())  # init
        _ = json.loads(ws.receive_text())  # state
        _ = json.loads(ws.receive_text())  # overlay_count

        ws.send_text(json.dumps({"type": "test_api_key", "api_key": valid_key}))
        status_msg = json.loads(ws.receive_text())
        assert status_msg["type"] == "api_key_status"
        assert status_msg["ok"] is False
        assert status_msg["saved"] is False
        assert "could not save to Windows Credential Manager" in status_msg["message"]


def test_cswsh_origin_and_token_protections_on_ui_ws_session_and_control(tmp_path: Path):
    """P1-1 regression: CSWSH Origin checks, /ui/ws token auth, /v1/session Origin ban, and /v1/control token."""
    host = SimmyHost(port=8765, settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    token = host._window_nonce
    client = TestClient(host.app)

    # 1. /ui/ws rejects missing or wrong token
    for bad_path in ("/ui/ws", "/ui/ws?token=wrongtoken"):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(bad_path):
                pass
        assert exc_info.value.code == 1008

    # 2. /ui/ws rejects external, null, https, and mismatched-port Origin headers even with valid token
    for bad_headers in (
        {"Origin": "https://evil.example", "Host": "127.0.0.1:8765"},
        {"Origin": "http://evil.example:8765", "Host": "127.0.0.1:8765"},
        {"Origin": "null", "Host": "127.0.0.1:8765"},
        {"Origin": "https://127.0.0.1:8765", "Host": "127.0.0.1:8765"},
        {"Origin": "http://127.0.0.1:9999", "Host": "127.0.0.1:8765"},
        {"Origin": "http://127.0.0.1", "Host": "127.0.0.1:8765"},
    ):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect(f"/ui/ws?token={token}", headers=bad_headers):
                pass
        assert exc_info.value.code == 1008

    # 3. /ui/ws accepts matching same-port loopback Origin + valid token
    with client.websocket_connect(
        f"/ui/ws?token={token}",
        headers={"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"},
    ) as ws:
        init_msg = json.loads(ws.receive_text())
        assert init_msg["type"] == "init"

    # 4. /v1/session rejects ANY Origin header (strictly native/in-process clients only)
    for origin in ("https://evil.example", "http://127.0.0.1:8765", "null"):
        with pytest.raises(WebSocketDisconnect) as exc_info:
            with client.websocket_connect("/v1/session", headers={"Origin": origin}):
                pass
        assert exc_info.value.code == 1008

    # 5. /v1/control requires per-app random control_token
    assert isinstance(host.app.state.control_token, str) and len(host.app.state.control_token) >= 24
    assert client.post("/v1/control", json={"method": "observe"}).status_code == 403
    assert client.post("/v1/control", json={"token": "wrong", "method": "observe"}).status_code == 403
    ok_resp = client.post("/v1/control", json={"token": host.app.state.control_token, "method": "observe"})
    assert ok_resp.status_code == 200
    assert ok_resp.json() == {"offline": True}
