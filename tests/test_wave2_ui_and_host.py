"""Wave 2 tests for upgraded simmy_glass.html and zero-port SimmyHost integration."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

import pytest

from simmy.server import UI_HTML_PATH
from simmy.server.session import HEADER
from simmy.win_capture import (
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    UIPI_BLOCKED_MESSAGE,
    UIPIStatus,
)
from simmy.win_dcomp import DirectCompositionOverlay
from simmy.win_host import (
    DEFAULT_SETTINGS,
    SimmyHost,
    build_arg_parser,
    load_chat_history,
    load_settings,
    resolve_jailed_vfs_path,
    sanitize_insert_text,
    sanitize_settings,
    validate_external_https_url,
)
from simmy.win_wic import RawImage, probe_png


def _jpeg(w: int = 160, h: int = 100, color: str = "white") -> bytes:
    return RawImage.new("RGB", (w, h), color).to_jpeg()


# ------------------------------------------------------------------ simmy_glass.html
def test_simmy_glass_html_csp_zero_cdn_zero_innerhtml_dual_bridge_and_valid_js():
    html = UI_HTML_PATH.read_text(encoding="utf-8")

    # 1. Strict CSP meta tag present
    csp_match = re.search(
        r'<meta\s+http-equiv="Content-Security-Policy"\s+content="([^"]+)"\s*/?>',
        html,
        flags=re.IGNORECASE,
    )
    assert csp_match is not None, "Missing strict Content-Security-Policy meta tag"
    csp = csp_match.group(1)
    assert "default-src 'none'" in csp
    assert "style-src 'unsafe-inline'" in csp
    assert "script-src 'self' 'unsafe-inline'" in csp
    assert "img-src 'self' data:" in csp
    assert "ws://127.0.0.1:*" in csp
    assert "http://127.0.0.1:*" in csp

    # 2. Zero external CDN links or CSS @imports
    external_tags = re.findall(
        r"""<(?:script|link|img|iframe)\b[^>]*(?:src|href)\s*=\s*['"]https?://[^'"]+['"]""",
        html,
        flags=re.IGNORECASE,
    )
    assert external_tags == []
    external_imports = re.findall(
        r"""@import\s+(?:url\(\s*)?['"]?https?://""",
        html,
        flags=re.IGNORECASE,
    )
    assert external_imports == []

    # 3. Zero innerHTML assignments and zero localStorage usage
    assert "innerHTML" not in html, "simmy_glass.html must not assign untrusted HTML via innerHTML"
    assert "localStorage" not in html, "simmy_glass.html must never use localStorage"

    # 4. Dual WebView2 + /ui/ws transport shim & Wave 2 UI wiring present
    assert "window.chrome.webview.postMessage(payload)" in html
    assert "window.chrome.webview.postMessage(JSON.stringify" not in html
    for token in (
        "window.chrome.webview.postMessage",
        "window.chrome.webview.addEventListener('message'",
        "type: 'ui_ready'",
        "function sendUI(",
        "function renderMarkdown(",
        "parsed.protocol === 'https:'",
        "!parsed.username && !parsed.password",
        "if (isWebView2) return;",
        "open_external_url",
        "insert_at_cursor",
        "copy_text",
        "region_snip",
        "region_snip_result",
        "chat_history",
        "clear_chat",
        "chat_cleared",
        "autostart_on_login",
        "mute_replies",
        "list_audio_devices",
        "audio_devices",
        "mic_device_id",
        "speaker_device_id",
        "micDeviceSelect",
        "speakerDeviceSelect",
        "vfsFileSelect",
        "vfsEditorInput",
        "vfs_read",
        "vfs_write",
        "vfs_data",
        "vfs_saved",
        "skillsListContainer",
        "list_skills",
        "skills_list",
        "save_window_pos",
        "snipBtn",
        "toggleAutostart",
        "toggleMuteReplies",
    ):
        assert token in html, f"Missing expected Wave 2 token in simmy_glass.html: {token}"

    # 5. Validate extracted <script> JS syntax via `node --check`
    script_match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert script_match is not None
    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required to syntax-check simmy_glass.html <script>"
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(script_match.group(1))
        tmp_js = Path(tf.name)
    try:
        res = subprocess.run([node_bin, "--check", str(tmp_js)], capture_output=True, text=True, check=False)
        assert res.returncode == 0, f"JS syntax error: {res.stderr}"
    finally:
        tmp_js.unlink(missing_ok=True)


# ------------------------------------------------------- Lazy .app & zero-port
def test_simmy_host_app_property_is_lazy_and_does_not_import_starlette_on_init(tmp_path: Path):
    """Constructing SimmyHost MUST NOT import starlette or uvicorn until .app is accessed."""
    settings_file = tmp_path / "settings.json"
    code = (
        "import sys\n"
        "from pathlib import Path\n"
        "from simmy.win_host import DEFAULT_SETTINGS, SimmyHost\n"
        f"host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=Path({str(settings_file)!r}))\n"
        "assert host._app is None\n"
        "assert 'starlette' not in sys.modules, 'starlette imported eagerly!'\n"
        "assert 'uvicorn' not in sys.modules, 'uvicorn imported eagerly!'\n"
        "app = host.app\n"
        "assert app is host._app\n"
        "assert app.state.ui_ws_token == host._window_nonce\n"
        "assert 'starlette' in sys.modules\n"
        "print('LAZY_APP_OK')\n"
    )
    res = subprocess.run([sys.executable, "-I", "-B", "-c", code], capture_output=True, text=True, check=False)
    assert res.returncode == 0, f"Subprocess failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    assert "LAZY_APP_OK" in res.stdout


def test_zero_port_native_ui_host_prefers_webview2_and_falls_back_to_win32_pill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    posted: list[dict[str, Any]] = []

    class FakeWebView2:
        backend_name = "webview2"
        hwnd = 4242

        def __init__(self, html_path, **kwargs):
            self.html_path = html_path
            self.kwargs = kwargs
            self.started = False
            self.position = None

        def start(self):
            self.started = True
            return True

        def post_json(self, payload):
            posted.append(payload)
            return True

        def set_position(self, x, y):
            self.position = (x, y)

        def stop(self):
            self.started = False

    monkeypatch.setattr("simmy.win_host.is_webview2_runtime_installed", lambda: True)
    monkeypatch.setattr("simmy.win_host.find_webview2_loader", lambda: Path("WebView2Loader.dll"))
    monkeypatch.setattr("simmy.win_host.WebView2GlassHost", FakeWebView2)

    ui = host._start_native_ui_host()
    assert isinstance(ui, FakeWebView2)
    assert ui.started is True
    assert host.ui_transport_mode == "webview2"
    assert host._app is None

    asyncio.run(host.broadcast_ui({"type": "toast", "ok": True, "message": "Zero-port!"}))
    assert posted == [{"type": "toast", "ok": True, "message": "Zero-port!"}]

    # Simulate 2 crashes -> degrades to Win32PillFallback without TCP ports
    host._on_webview2_fallback("crash 1")
    host._on_webview2_fallback("crash 2")
    assert host.ui_transport_mode == "win32_pill"
    assert getattr(host.ui_host, "backend_name", "") == "win32_pill"

    # Missing runtime directly launches Win32PillFallback
    host2 = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings2.json")
    monkeypatch.setattr("simmy.win_host.is_webview2_runtime_installed", lambda: False)
    ui2 = host2._start_native_ui_host()
    assert getattr(ui2, "backend_name", "") == "win32_pill"
    assert host2.ui_transport_mode == "win32_pill"
    assert host2._app is None


def test_cli_flags_and_zero_port_run_without_uvicorn(tmp_path: Path):
    parser = build_arg_parser()
    args_default = parser.parse_args([])
    assert args_default.server is False
    assert args_default.edge_fallback is False
    args_srv = parser.parse_args(["--server", "--edge-fallback"])
    assert args_srv.server is True
    assert args_srv.edge_fallback is True

    async def run_zero_port():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        host.stop_event.set()
        rc = await host.run()
        assert rc == 0
        assert host._app is None

    asyncio.run(run_zero_port())


# --------------------------------------------------- insert_at_cursor security
def test_sanitize_insert_text_strips_controls_bidi_and_caps_4000():
    dirty = "Hi\x00\x01\x07\x0b\x0c\x1b\x7f\x85\x9f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069\u200e\u200f\u061c\r\nthere\t!"
    cleaned = sanitize_insert_text(dirty)
    assert cleaned == "Hi\nthere\t!"
    assert len(sanitize_insert_text("A" * 5500)) == 4000


def test_insert_at_cursor_security_refusals_and_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        broadcasts: list[dict[str, Any]] = []
        typed: list[str] = []
        restored: list[int] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        class FakeDriver:
            def type_text(self, txt: str) -> None:
                typed.append(txt)

        class FakeNative:
            def __init__(self) -> None:
                self.fg_hwnd = 0x1001
                self.pid_map: dict[int, int] = {0x1001: os.getpid(), 0x2002: 9999}
                self.focused_el: dict[str, Any] = {"role": "edit", "title": "Notes", "focused": True}

            def foreground_hwnd(self) -> int:
                return self.fg_hwnd

            def get_window_pid(self, hwnd: int) -> int:
                return self.pid_map.get(hwnd, 0)

            def restore_foreground(self, hwnd: int) -> bool:
                restored.append(hwnd)
                self.fg_hwnd = hwnd
                return True

            def query_foreground_ax(self, _fw: int, _fh: int, _rect: Any, _pids: set[int]) -> tuple[str, list[dict]]:
                return ("App — Window", [dict(self.focused_el)])

        native = FakeNative()
        host.native = native
        host.input_driver = FakeDriver()

        # 1. Refuses foreground window belonging to own_pids
        ok_own = await host._handle_insert_at_cursor({"text": "hello"})
        assert ok_own is False
        assert typed == []
        assert broadcasts[-1]["type"] == "toast" and broadcasts[-1]["ok"] is False

        # 2. Refuses UIPI-blocked elevated external window
        native.fg_hwnd = 0x2002
        monkeypatch.setattr(
            "simmy.win_host.check_uipi_access",
            lambda _h: UIPIStatus(
                blocked=True,
                target_elevated=True,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_HIGH_RID,
                target_ui_access=False,
                reason=UIPI_BLOCKED_MESSAGE,
            ),
        )
        ok_uipi = await host._handle_insert_at_cursor({"text": "hello"})
        assert ok_uipi is False
        assert typed == []
        assert broadcasts[-1]["ok"] is False

        # 3. Refuses password / sensitive field
        monkeypatch.setattr(
            "simmy.win_host.check_uipi_access",
            lambda _h: UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            ),
        )
        native.focused_el = {"role": "edit", "title": "Account Password", "focused": True, "is_password": True}
        ok_pwd = await host._handle_insert_at_cursor({"text": "hello"})
        assert ok_pwd is False
        assert typed == []
        assert "password" in broadcasts[-1]["message"].lower()

        # Also catches password field via heuristic name even if is_password flag is False
        native.focused_el = {"role": "edit", "title": "Enter API Key", "focused": True, "is_password": False}
        ok_sens = await host._handle_insert_at_cursor({"text": "hello"})
        assert ok_sens is False
        assert typed == []

        # 4. Succeeds on safe external window, restores focus, and strips BiDi/C0 chars
        restored.clear()
        native.focused_el = {"role": "edit", "title": "Document Editor", "focused": True, "is_password": False}
        ok_good = await host._handle_insert_at_cursor({"text": "Hello\x00\u202e World!"})
        assert ok_good is True
        assert restored == [0x2002]
        assert typed == ["Hello World!"]
        assert broadcasts[-1] == {"type": "toast", "ok": True, "message": "Inserted at cursor."}

    asyncio.run(run())


# ------------------------------------------------------------ VFS jail tests
def test_vfs_read_write_jail_traversal_symlink_and_secret_rejection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        out: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            out.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        # 1. Valid notes.md write + read roundtrip
        await host.handle_ui_message(
            {"type": "vfs_write", "filename": "notes.md", "content": "# My Notes\n- Keep concise"}
        )
        assert out[-1]["type"] == "vfs_saved" and out[-1]["ok"] is True

        await host.handle_ui_message({"type": "vfs_read", "filename": "notes.md"})
        assert out[-1] == {
            "type": "vfs_data",
            "ok": True,
            "filename": "notes.md",
            "content": "# My Notes\n- Keep concise",
        }

        # 2. Path traversal & non-allowlisted filenames rejected
        for bad_name in ("../settings.json", "..\\settings.json", "sub/notes.md", "other.md", ""):
            await host.handle_ui_message({"type": "vfs_write", "filename": bad_name, "content": "x"})
            assert out[-1]["type"] == "vfs_saved" and out[-1]["ok"] is False
            await host.handle_ui_message({"type": "vfs_read", "filename": bad_name})
            assert out[-1]["type"] == "vfs_data" and out[-1]["ok"] is False

        # 3. Secret API key rejected on write (runtime-constructed to avoid static leak hits)
        fake_key = "AIza" + "Z" * 30
        await host.handle_ui_message(
            {"type": "vfs_write", "filename": "preferences.md", "content": f"my key is {fake_key}"}
        )
        assert out[-1]["type"] == "vfs_saved" and out[-1]["ok"] is False
        assert out[-1].get("blocked") is True

        # 4. Oversized (> 16 KB) rejected
        await host.handle_ui_message(
            {"type": "vfs_write", "filename": "workflows.md", "content": "a" * (16 * 1024 + 5)}
        )
        assert out[-1]["type"] == "vfs_saved" and out[-1]["ok"] is False

        # 5. Symlink target rejected on BOTH read and write
        outside = tmp_path / "outside.txt"
        outside.write_text("do not touch", encoding="utf-8")
        vfs_root, _ = resolve_jailed_vfs_path("workflows.md")
        assert vfs_root is not None
        vfs_root.parent.mkdir(parents=True, exist_ok=True)
        vfs_root.symlink_to(outside)

        await host.handle_ui_message({"type": "vfs_read", "filename": "workflows.md"})
        assert out[-1]["type"] == "vfs_data" and out[-1]["ok"] is False
        await host.handle_ui_message({"type": "vfs_write", "filename": "workflows.md", "content": "pwn"})
        assert out[-1]["type"] == "vfs_saved" and out[-1]["ok"] is False
        assert outside.read_text(encoding="utf-8") == "do not touch"

    asyncio.run(run())


# -------------------------------------------- Persistent chat history & clear
def test_persistent_chat_history_redacts_secrets_and_clears(tmp_path: Path):
    settings_file = tmp_path / "settings.json"
    history_file = tmp_path / "chat_history.json"
    secret_key = "AIza" + "K" * 30

    async def run():
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=settings_file,
            chat_history_file=history_file,
        )
        out: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            out.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        host.append_chat_history("user", f"Use key {secret_key} please")
        host.append_chat_history("assistant", "Never storing raw keys.")

        raw_disk = history_file.read_text(encoding="utf-8")
        assert secret_key not in raw_disk
        assert "[redacted]" in raw_disk

        # Reloading hydrates init_payload chat_history with redacted text
        host2 = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=settings_file,
            chat_history_file=history_file,
        )
        init_p = host2.init_payload()
        assert len(init_p["chat_history"]) == 2
        assert "[redacted]" in init_p["chat_history"][0]["text"]
        assert secret_key not in json.dumps(init_p)

        # Clear chat wipes memory + file and broadcasts chat_cleared
        host2.broadcast_ui = spy_broadcast  # type: ignore[method-assign]
        await host2.handle_ui_message({"type": "clear_chat"})
        assert host2.chat_history == []
        assert not history_file.exists()
        assert load_chat_history(history_file) == []
        assert out[-1] == {"type": "chat_cleared"}

    asyncio.run(run())


# ------------------------------------ mute_replies & BackchannelFilter wiring
def test_mute_replies_drops_tts_and_backchannel_filter_suppresses_short_mm_hmm(tmp_path: Path):
    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        played: list[bytes] = []
        flushes = 0

        class FakeSpeaker:
            def __init__(self) -> None:
                self.speaking = True

            def play(self, data: bytes) -> None:
                played.append(data)

            def flush(self) -> None:
                nonlocal flushes
                flushes += 1

            def is_speaking(self) -> bool:
                return self.speaking

        host.speaker = FakeSpeaker()
        host.live_on = True

        pcm_frame = HEADER.pack(3, 0.2, 1) + b"\x01\x02" * 32

        # mute_replies=False -> audio plays
        host.settings["mute_replies"] = False
        host._handle_brain_binary(pcm_frame)
        assert len(played) == 1

        # mute_replies=True -> outbound TTS dropped cleanly
        host.settings["mute_replies"] = True
        host._handle_brain_binary(pcm_frame)
        assert len(played) == 1

        # BackchannelFilter: short "mm-hmm" (< 900 ms) does NOT flush speaker
        await host._handle_brain_event(
            {
                "type": "live.transcript",
                "data": {"role": "user", "text": "mm-hmm", "duration_ms": 340, "final": True},
            }
        )
        assert flushes == 0

        # BackchannelFilter on live.activity with short "okay" also does NOT flush
        host.settings["echo_guard"] = False
        await host._handle_brain_event(
            {
                "type": "live.activity",
                "data": {"who": "user", "active": True, "transcript": "okay", "duration_ms": 400},
            }
        )
        assert flushes == 0

        # Real stop word "stop" DOES flush speaker immediately!
        await host._handle_brain_event(
            {
                "type": "live.transcript",
                "data": {"role": "user", "text": "stop", "duration_ms": 280, "final": True},
            }
        )
        assert flushes == 1

    asyncio.run(run())


# ---------------- PhysicalTakeoverHook, should_yield_to_human & DComp overlay
def test_takeover_hook_active_only_during_commands_and_dcomp_ripples(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        events: list[str] = []
        active_during_exec: list[bool] = []
        dcomp_calls: list[tuple[str, tuple[Any, ...]]] = []

        class SpyTakeoverHook:
            def __init__(self) -> None:
                self.active = False

            def activate(self) -> bool:
                self.active = True
                events.append("activate")
                return True

            def deactivate(self) -> None:
                self.active = False
                events.append("deactivate")

        class FakeDriver:
            def execute_line(self, line: str, *_args, **_kwargs):
                active_during_exec.append(hook.active)
                if "boom" in line:
                    raise RuntimeError("simulated error")
                return True, "", ""

        class SpyDCompOverlay(DirectCompositionOverlay):
            def move_cursor(self, x: float, y: float, label: str = "") -> None:
                dcomp_calls.append(("move_cursor", (x, y, label)))
                super().move_cursor(x, y, label=label)

            def click_ripple(self, x: float, y: float):
                dcomp_calls.append(("click_ripple", (x, y)))
                return super().click_ripple(x, y)

        hook = SpyTakeoverHook()
        host.takeover_hook = hook
        host.input_driver = FakeDriver()
        host.overlay = SpyDCompOverlay()
        host._last_frame_size = (640, 400)
        host._last_display_rect = (0, 0, 1920, 1080)
        monkeypatch.setattr("simmy.win_host.should_yield_to_human", lambda _ms=250: False)

        # Idle before commands -> NOT active
        assert hook.active is False

        await host._handle_computer_commands({"cmds": [{"cmd_id": "c1", "line": "click 320 200"}]})
        assert events == ["activate", "deactivate"]
        assert active_during_exec == [True]
        assert hook.active is False
        assert ("move_cursor", (960, 540, "Clicking")) in dcomp_calls
        assert ("click_ripple", (960, 540)) in dcomp_calls

        # Even if command raises inside batch, finally: guarantees deactivate()!
        events.clear()
        with pytest.raises(RuntimeError):
            await host._handle_computer_commands({"cmds": [{"cmd_id": "c2", "line": 'type "boom"'}]})
        assert events == ["activate", "deactivate"]
        assert hook.active is False

        # Cooperative yield when human moved mouse/typed within 250 ms
        monkeypatch.setattr("simmy.win_host.should_yield_to_human", lambda _ms=250: True)
        orig_sleep = asyncio.sleep

        async def fast_sleep(_delay: float) -> None:
            await orig_sleep(0)

        monkeypatch.setattr("simmy.win_host.asyncio.sleep", fast_sleep)
        ok_yield, err_yield, mut_yield, _, _ = await host._execute_single_command("click 100 100", "drive")
        assert (ok_yield, mut_yield) == (False, False)
        assert "Yielded" in err_yield

    asyncio.run(run())


# ---- Roundtrips: ui_ready, save_window_pos, list_skills, audio_devices, snip
def test_wave2_ui_message_roundtrips(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        settings_file = tmp_path / "settings.json"
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=settings_file)
        host._display = (0, 0, 1920, 1080, 1.0)
        out: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            out.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        # 1. ui_ready -> init, state, overlay_count
        await host.handle_ui_message({"type": "ui_ready"})
        assert [m["type"] for m in out[-3:]] == ["init", "state", "overlay_count"]

        # 2. save_window_pos clamps into display rect and persists
        await host.handle_ui_message({"type": "save_window_pos", "x": 5000, "y": -100})
        persisted = load_settings(settings_file)
        assert persisted["window_pos"] == [1680.0, 0.0]

        # Rejects non-finite / bool coordinates
        await host.handle_ui_message({"type": "save_window_pos", "x": True, "y": 50})
        assert load_settings(settings_file)["window_pos"] == [1680.0, 0.0]

        # 3. list_skills scans skills_dir non-recursively, ignores symlinks and bad JSON
        from simmy.win_cred import skills_dir

        sdir = skills_dir()
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / "alpha.json").write_text(
            json.dumps({"id": "s1", "name": "Organize Tabs", "description": "Groups browser tabs", "steps": [1, 2]}),
            encoding="utf-8",
        )
        (sdir / "corrupt.json").write_text("{not json", encoding="utf-8")
        outside_skill = tmp_path / "ext.json"
        outside_skill.write_text(json.dumps({"name": "SymlinkSkill"}), encoding="utf-8")
        (sdir / "linked.json").symlink_to(outside_skill)

        await host.handle_ui_message({"type": "list_skills"})
        skills_msg = out[-1]
        assert skills_msg["type"] == "skills_list"
        assert len(skills_msg["skills"]) == 1
        assert skills_msg["skills"][0]["name"] == "Organize Tabs"
        assert skills_msg["skills"][0]["steps_count"] == 2

        # 4. list_audio_devices
        monkeypatch.setattr(
            "simmy.win_host.enumerate_audio_devices",
            lambda: {
                "inputs": [{"id": "mic-1", "name": "USB Mic", "default": "true"}],
                "outputs": [{"id": "spk-1", "name": "Studio Speakers", "default": "true"}],
            },
        )
        host.settings["mic_device_id"] = "mic-1"
        host.settings["speaker_device_id"] = "spk-1"
        await host.handle_ui_message({"type": "list_audio_devices"})
        dev_msg = out[-1]
        assert dev_msg["type"] == "audio_devices"
        assert dev_msg["inputs"] == [{"id": "mic-1", "name": "USB Mic", "default": "true"}]
        assert dev_msg["outputs"] == [{"id": "spk-1", "name": "Studio Speakers", "default": "true"}]
        assert dev_msg["selected_in"] == "mic-1"
        assert dev_msg["selected_out"] == "spk-1"

        # 5. region_snip crops image, encodes compact PNG data URL, stores _pending_snip_jpeg
        host._last_frame_jpeg = _jpeg(320, 200, "silver")
        await host.handle_ui_message({"type": "region_snip", "rect": [20, 10, 120, 80]})
        snip_msg = out[-1]
        assert snip_msg["type"] == "region_snip_result"
        assert snip_msg["ok"] is True
        assert snip_msg["width"] == 120
        assert snip_msg["height"] == 80
        assert snip_msg["data_url"].startswith("data:image/png;base64,")
        png_raw = base64.b64decode(snip_msg["data_url"].split(",", 1)[1])
        assert probe_png(png_raw) == (120, 80)
        assert len(host._pending_snip_jpeg) > 0

        # 6. open_external_url strictly allowlists https:// only
        assert validate_external_https_url("https://example.com/docs") == "https://example.com/docs"
        for bad_url in (
            "http://example.com",
            "javascript:alert(1)",
            "file:///etc/passwd",
            "data:text/html,hi",
            "https://user:pass@example.com/",
        ):
            assert validate_external_https_url(bad_url) is None
            await host.handle_ui_message({"type": "open_external_url", "url": bad_url})
            assert out[-1]["type"] == "toast" and out[-1]["ok"] is False

        # 7. copy_text blocks secrets
        secret_tok = "AIza" + "Q" * 30
        await host.handle_ui_message({"type": "copy_text", "text": f"token={secret_tok}"})
        assert out[-1]["type"] == "toast" and out[-1]["ok"] is False

    asyncio.run(run())


def test_sanitize_settings_includes_wave2_audio_and_mute_keys():
    clean = sanitize_settings(
        {
            "mute_replies": True,
            "mic_device_id": "  mic-usb-01  ",
            "speaker_device_id": "spk-hdmi-02",
        }
    )
    assert clean["mute_replies"] is True
    assert clean["mic_device_id"] == "mic-usb-01"
    assert clean["speaker_device_id"] == "spk-hdmi-02"
    assert DEFAULT_SETTINGS["mute_replies"] is False
    assert DEFAULT_SETTINGS["mic_device_id"] == ""
    assert DEFAULT_SETTINGS["speaker_device_id"] == ""


def test_init_native_subsystems_recovers_volume_ducker_and_prefers_dcomp_overlay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    recovered: list[set[int]] = []
    dcomp_started = False

    class FakeDucker:
        def __init__(self, *, own_pids=None, **_kwargs):
            self.own_pids = set(own_pids or set())

        def recover_from_crash(self):
            recovered.append(set(self.own_pids))
            return 1

    class FakeDComp:
        backend_name = "dcomp"

        def start(self):
            nonlocal dcomp_started
            dcomp_started = True
            return "dcomp"

        def stop(self):
            pass

    class FakeTakeover:
        active = False

        def __init__(self, *, on_takeover=None, on_kill=None):
            self.on_takeover = on_takeover
            self.on_kill = on_kill

        def deactivate(self):
            pass

    class StubNative:
        def init_dpi(self):
            pass

        def get_primary_display(self):
            return (0, 0, 1920, 1080, 1.0)

    host = SimmyHost(
        settings=dict(DEFAULT_SETTINGS),
        settings_file=tmp_path / "settings.json",
        native_mod=StubNative(),
    )
    monkeypatch.setattr("simmy.win_host.sys.platform", "win32")
    monkeypatch.setattr("simmy.win_host.ProcessVolumeDucker", FakeDucker)
    monkeypatch.setattr("simmy.win_host.DirectCompositionOverlay", FakeDComp)
    monkeypatch.setattr("simmy.win_host.PhysicalTakeoverHook", FakeTakeover)

    ok = host._init_native_subsystems()
    assert ok is True
    assert len(recovered) == 1
    assert os.getpid() in recovered[0]
    assert dcomp_started is True
    assert isinstance(host.overlay, FakeDComp)
    assert isinstance(host.takeover_hook, FakeTakeover)
    assert host.takeover_hook.active is False


# ----------------------------------------- Wave 2 Fix Builder W2-F3 regressions
def _extract_js_function(script_src: str, name: str) -> str:
    """Extract a 2-space-indented function declaration from simmy_glass.html <script>."""
    m = re.search(rf"(?m)^  function {re.escape(name)}\([^)]*\)\s*\{{[\s\S]*?^  \}}", script_src)
    assert m is not None, f"Could not extract function {name} from simmy_glass.html"
    return m.group(0)


def test_render_markdown_and_webview2_bridge_node_runtime():
    """Real Node.js subprocess test proving P0-4, P0-5, P1-10, and P2-5 fixes at runtime."""
    html = UI_HTML_PATH.read_text(encoding="utf-8")
    script_match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert script_match is not None
    script_src = script_match.group(1)

    fn_send_ui = _extract_js_function(script_src, "sendUI")
    fn_emit_pos = _extract_js_function(script_src, "emitWindowPosIfChanged")
    fn_validate = _extract_js_function(script_src, "validateHttpsUrl")
    fn_inline = _extract_js_function(script_src, "renderInlineMarkdown")
    fn_markdown = _extract_js_function(script_src, "renderMarkdown")

    harness = "\n".join(
        [
            "'use strict';",
            "const posted = [];",
            "const window = {",
            "  screenX: 120,",
            "  screenY: 90,",
            "  chrome: { webview: { postMessage(msg) { posted.push(msg); } } }",
            "};",
            "const isWebView2 = true;",
            "let ws = null;",
            "const WebSocket = { OPEN: 1 };",
            "const app = { lastScreenPos: { x: null, y: null } };",
            "function copyTextSafe() {}",
            "class FakeNode {",
            "  constructor(nodeType, tagName, text) {",
            "    this.nodeType = nodeType;",
            "    this.tagName = tagName || '';",
            "    this.textContent = text || '';",
            "    this.className = '';",
            "    this.href = '';",
            "    this.title = '';",
            "    this.type = '';",
            "    this.attrs = {};",
            "    this.children = [];",
            "    this.listeners = {};",
            "  }",
            "  appendChild(child) {",
            "    if (child.nodeType === 11) {",
            "      for (const c of child.children) this.children.push(c);",
            "      child.children = [];",
            "    } else {",
            "      this.children.push(child);",
            "    }",
            "    return child;",
            "  }",
            "  setAttribute(k, v) { this.attrs[k] = String(v); }",
            "  addEventListener(ev, fn) { (this.listeners[ev] ||= []).push(fn); }",
            "}",
            "const document = {",
            "  createDocumentFragment() { return new FakeNode(11, '#frag', ''); },",
            "  createElement(tag) { return new FakeNode(1, String(tag).toLowerCase(), ''); },",
            "  createTextNode(txt) { return new FakeNode(3, '#text', String(txt)); }",
            "};",
            fn_send_ui,
            fn_emit_pos,
            fn_validate,
            fn_inline,
            fn_markdown,
            "function walk(node, acc) {",
            "  acc.push(node);",
            "  for (const c of node.children) walk(c, acc);",
            "  return acc;",
            "}",
            # P0-4: WebView2 postMessage receives raw JS object (NOT double-encoded string)
            "sendUI({ type: 'ui_ready', ok: true });",
            "if (posted.length !== 1 || typeof posted[0] !== 'object' || posted[0].type !== 'ui_ready') {",
            "  throw new Error('P0-4 failed: ' + JSON.stringify(posted));",
            "}",
            # P1-10: emitWindowPosIfChanged is a no-op under WebView2 (avoids high-DPI teleport)
            "emitWindowPosIfChanged(true);",
            "if (posted.length !== 1) {",
            "  throw new Error('P1-10 failed: save_window_pos should not fire under WebView2');",
            "}",
            # P0-5 + P2-5: renderMarkdown edge cases & XSS resistance
            "const credUrl = 'https://acct:' + 'pw' + '@' + 'example.com/path';",
            "const credUrlAlt = 'https://acct:' + 'pw' + '@' + 'evil' + '.example/x';",
            "if (validateHttpsUrl(credUrl) !== null || validateHttpsUrl(credUrlAlt) !== null) {",
            "  throw new Error('P2-5 failed: embedded credentials accepted');",
            "}",
            "if (validateHttpsUrl('javascript:alert(1)') !== null) {",
            "  throw new Error('javascript: URL accepted');",
            "}",
            "if (validateHttpsUrl('https://example.com/docs') !== 'https://example.com/docs') {",
            "  throw new Error('valid https URL rejected');",
            "}",
            "const md = [",
            "  '```c#',",
            "  'Console.WriteLine(1);',",
            "  '```',",
            "  '```python app.py',",
            "  'print(42)',",
            "  '```',",
            "  '```c++',",
            "  'int v = 7;',",
            "  '```',",
            "  '## ',",
            "  '## Real Heading',",
            "  '[bad1](' + credUrl + ') [bad2](' + credUrlAlt + ') [xss](javascript:alert(1)) [ok](https://example.com/ok)',",
            "  '<img src=x onerror=alert(1)><script>alert(2)</script>',",
            "  '```rust',",
            "  'fn main() {}'",
            "].join('\\n');",
            "const frag = renderMarkdown(md);",
            "const all = walk(frag, []);",
            "const langs = all.filter(n => n.className === 'md-code-lang').map(n => n.textContent);",
            "const expectedLangs = ['c#', 'python', 'c++', 'rust'];",
            "if (JSON.stringify(langs) !== JSON.stringify(expectedLangs)) {",
            "  throw new Error('Unexpected code langs: ' + JSON.stringify(langs));",
            "}",
            "const headings = all.filter(n => n.className === 'md-h2');",
            "if (headings.length !== 1) {",
            "  throw new Error('Expected exactly 1 non-empty h2 heading, got ' + headings.length);",
            "}",
            "const links = all.filter(n => n.tagName === 'a');",
            "if (links.length !== 1 || links[0].title !== 'https://example.com/ok') {",
            "  throw new Error('Unexpected rendered links: ' + JSON.stringify(links.map(l => l.title)));",
            "}",
            "const dangerous = all.filter(n => n.tagName === 'img' || n.tagName === 'script');",
            "if (dangerous.length !== 0) {",
            "  throw new Error('XSS element created: ' + JSON.stringify(dangerous.map(n => n.tagName)));",
            "}",
            "const texts = all.filter(n => n.nodeType === 3).map(n => n.textContent).join(' ');",
            "if (!texts.includes('<img src=x onerror=alert(1)>')) {",
            "  throw new Error('Literal text missing from safe text nodes');",
            "}",
            "console.log('NODE_MARKDOWN_AND_BRIDGE_OK');",
        ]
    )

    node_bin = shutil.which("node")
    assert node_bin is not None, "node is required for runtime renderMarkdown test"
    with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
        tf.write(harness)
        tmp_js = Path(tf.name)
    try:
        res = subprocess.run([node_bin, str(tmp_js)], capture_output=True, text=True, timeout=5, check=False)
        assert res.returncode == 0, f"Node runtime test failed:\nSTDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
        assert "NODE_MARKDOWN_AND_BRIDGE_OK" in res.stdout
    finally:
        tmp_js.unlink(missing_ok=True)


def test_insert_at_cursor_restores_before_sensitivity_fails_closed_and_aborts_on_restore_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P0-8 regression: restore BEFORE UIPI/UIA, re-verify fg HWND, and fail closed on UIA exceptions."""

    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        host.ui_hwnd = 0x1001
        host.prev_foreground_hwnd = 0x2002
        events: list[str] = []
        typed: list[str] = []
        toasts: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            toasts.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        class SpyDriver:
            def type_text(self, txt: str) -> None:
                events.append("type_text")
                typed.append(txt)

        class SpyNative:
            def __init__(self) -> None:
                self.fg_hwnd = 0x1001
                self.restore_ok = True
                self.restore_sets_fg = True
                self.raise_uia = False
                self.elements: list[dict[str, Any]] = [
                    {"role": "edit", "title": "Editor", "focused": True, "is_password": False}
                ]

            def foreground_hwnd(self) -> int:
                return self.fg_hwnd

            def get_window_pid(self, hwnd: int) -> int:
                return os.getpid() if hwnd == 0x1001 else 5555

            def restore_foreground(self, hwnd: int) -> bool:
                events.append("restore_foreground")
                if not self.restore_ok:
                    return False
                if self.restore_sets_fg:
                    self.fg_hwnd = hwnd
                return True

            def query_foreground_ax(self, _fw: int, _fh: int, _rect: Any, _pids: set[int]) -> tuple[str, list[dict]]:
                events.append("query_foreground_ax")
                if self.raise_uia:
                    raise RuntimeError("simulated UIA failure")
                return ("Notes — Editor", list(self.elements))

        def spy_uipi(_hwnd: int) -> UIPIStatus:
            events.append("uipi")
            return UIPIStatus(
                blocked=False,
                target_elevated=False,
                self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
                target_ui_access=False,
                reason="",
            )

        monkeypatch.setattr("simmy.win_host.check_uipi_access", spy_uipi)

        native = SpyNative()
        host.native = native
        host.input_driver = SpyDriver()

        # 1. Order check: restore_foreground MUST execute BEFORE uipi and query_foreground_ax
        ok = await host._handle_insert_at_cursor({"text": "Safe note"})
        assert ok is True
        assert events == ["restore_foreground", "uipi", "query_foreground_ax", "type_text"]
        assert typed == ["Safe note"]

        # 2. Aborts immediately when restore_foreground returns False
        events.clear()
        typed.clear()
        native.fg_hwnd = 0x1001
        native.restore_ok = False
        ok_fail_restore = await host._handle_insert_at_cursor({"text": "Blocked"})
        assert ok_fail_restore is False
        assert events == ["restore_foreground"]
        assert typed == []
        assert toasts[-1] == {"type": "toast", "ok": False, "message": "Could not restore target window focus."}

        # 3. Aborts when post-restore foreground HWND does NOT match target_hwnd
        events.clear()
        native.restore_ok = True
        native.restore_sets_fg = False
        native.fg_hwnd = 0x9999
        ok_wrong_fg = await host._handle_insert_at_cursor({"text": "Blocked"})
        assert ok_wrong_fg is False
        assert events == ["restore_foreground"]
        assert typed == []

        # 4. Fails closed when UIA raises ANY exception
        events.clear()
        native.restore_sets_fg = True
        native.fg_hwnd = 0x1001
        native.raise_uia = True
        ok_uia_err = await host._handle_insert_at_cursor({"text": "Blocked"})
        assert ok_uia_err is False
        assert events == ["restore_foreground", "uipi", "query_foreground_ax"]
        assert typed == []

        # 5. Refuses when window has an active password input even if focus is on container
        events.clear()
        native.raise_uia = False
        native.fg_hwnd = 0x1001
        native.elements = [
            {"role": "document", "title": "Sign in", "focused": True, "is_password": False},
            {"role": "edit", "title": "Pass", "focused": False, "is_password": True, "enabled": True},
        ]
        ok_active_pwd = await host._handle_insert_at_cursor({"text": "Blocked"})
        assert ok_active_pwd is False
        assert typed == []

    asyncio.run(run())


def test_tts_soft_volume_scaling_aec_pump_and_live_ducker_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P1-8 + P2-4 regressions: PCM16 soft-duck scaling, AEC-aware pump, and ducker sync."""
    import struct

    from simmy import win_audio

    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        played: list[bytes] = []
        sent_brain: list[bytes] = []

        class FakeSpeaker:
            def __init__(self) -> None:
                self.speaking = True
                self.level = 0.7

            def play(self, data: bytes) -> None:
                played.append(data)

            def flush(self) -> None:
                pass

            def is_speaking(self) -> bool:
                return self.speaking

            def output_level(self) -> float:
                return self.level

        class FakeAudioEngine:
            def __init__(self) -> None:
                self.backend_name = "aec_dmo"
                self.tts_volume = 0.15

            def set_tts_volume(self, vol: float) -> float:
                self.tts_volume = vol
                return vol

            def stop(self) -> None:
                pass

        class FakeBrainWS:
            async def send(self, payload: Any) -> None:
                if isinstance(payload, (bytes, bytearray)):
                    sent_brain.append(bytes(payload))

        class SpyDucker:
            def __init__(self) -> None:
                self.own_pids: set[int] = {os.getpid()}
                self.duck_calls = 0

            def duck(self) -> int:
                self.duck_calls += 1
                return 1

        engine = FakeAudioEngine()
        speaker = FakeSpeaker()
        ducker = SpyDucker()
        host.speaker = speaker
        host.audio_engine = engine
        host.mic = engine
        host.volume_ducker = ducker
        host.brain_ws = FakeBrainWS()
        host.live_on = True

        # 1. _handle_brain_binary scales PCM16 bytes by tts_volume (0.15) via scale_pcm16_volume
        scale_calls: list[float] = []

        def spy_scale(pcm: bytes, gain: float) -> bytes:
            scale_calls.append(gain)
            n = len(pcm) // 2
            samps = struct.unpack(f"<{n}h", pcm[: n * 2])
            return struct.pack(f"<{n}h", *[int(round(s * gain)) for s in samps])

        monkeypatch.setattr(win_audio, "scale_pcm16_volume", spy_scale, raising=False)
        raw_pcm = struct.pack("<4h", 10000, -10000, 20000, -20000)
        host._handle_brain_binary(HEADER.pack(3, 0.1, 1) + raw_pcm)
        assert scale_calls == [0.15]
        assert struct.unpack("<4h", played[-1]) == (1500, -1500, 3000, -3000)

        # Full volume (1.0) bypasses scaling
        engine.tts_volume = 1.0
        host._handle_brain_binary(HEADER.pack(3, 0.2, 2) + raw_pcm)
        assert scale_calls == [0.15]
        assert played[-1] == raw_pcm

        # 2. Hardware AEC ("aec_dmo") forwards normal-volume speech (rms ~ 0.08) despite high speaker level
        #    and triggers BackchannelFilter soft-duck (0.15) after 3 voiced frames.
        host.mic_on = True
        voiced_chunk = struct.pack("<320h", *([2600] * 320))  # rms ~= 0.079 (> 0.025 VAD, << 1.38 SW thresh)
        for _ in range(3):
            host._on_mic_chunk(voiced_chunk)

        pump_task = asyncio.create_task(host._media_pump_loop())
        try:
            for _ in range(25):
                if len(sent_brain) >= 3:
                    break
                await asyncio.sleep(0.01)
        finally:
            host.stop_event.set()
            pump_task.cancel()
            await asyncio.gather(pump_task, return_exceptions=True)
            host.stop_event.clear()

        assert len(sent_brain) == 3, "Hardware AEC must not drop normal speech behind software RMS threshold"
        assert engine.tts_volume == pytest.approx(0.15)

        # 3. P2-4: _register_own_pid syncs volume_ducker.own_pids & _start_live ducks when enabling mic on live session
        host._register_own_pid(42424)
        assert 42424 in ducker.own_pids
        host.mic_on = False
        host.live_on = True
        await host._start_live(with_mic=True)
        assert host.mic_on is True
        assert ducker.duck_calls == 1

    asyncio.run(run())


def test_native_ui_host_maximize_fallback_hwnd_on_close_and_show_focus(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-10 regressions: native toggle_maximize, ui_hwnd update on fallback, on_close, and show activation."""

    async def run():
        settings = dict(DEFAULT_SETTINGS)
        settings["onboarding_complete"] = True
        settings["window_pos"] = [210.0, 130.0]
        host = SimmyHost(settings=settings, settings_file=tmp_path / "settings.json")
        host._display = (0, 0, 1920, 1080, 1.0)
        events: list[tuple[str, Any]] = []
        broadcasts: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            broadcasts.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        class SpyWebView2:
            backend_name = "webview2"
            hwnd = 4242

            def __init__(self, html_path, *, on_close=None, x=None, y=None, width=600, height=58, **kwargs):
                self.html_path = html_path
                self.on_close = on_close
                self.position = (x if x is not None else 48, y if y is not None else 48)
                self.width = width
                self.height = height
                self.kwargs = kwargs

            def start(self):
                return True

            def stop(self):
                events.append(("wv2_stop", None))

            def show(self, *, activate: bool = False):
                events.append(("show", activate))

            def request_focus(self):
                events.append(("request_focus", True))

            def resize(self, w: int, h: int):
                self.width, self.height = w, h
                events.append(("resize", (w, h)))

            def set_position(self, x: int, y: int):
                self.position = (x, y)
                events.append(("set_position", (x, y)))

        class SpyPill:
            backend_name = "win32_pill"
            hwnd = 7777

            def __init__(self, *, on_close=None, x=None, y=None, **kwargs):
                self.on_close = on_close
                self.position = (x if x is not None else 48, y if y is not None else 48)
                self.kwargs = kwargs

            def start(self):
                return True

            def stop(self):
                pass

        class GuardNative:
            def resize_window(self, *_args, **_kwargs):
                raise AssertionError("Legacy Edge native.resize_window must NEVER be called when ui_host is active")

        monkeypatch.setattr("simmy.win_host.is_webview2_runtime_installed", lambda: True)
        monkeypatch.setattr("simmy.win_host.find_webview2_loader", lambda: Path("WebView2Loader.dll"))
        monkeypatch.setattr("simmy.win_host.WebView2GlassHost", SpyWebView2)
        monkeypatch.setattr("simmy.win_host.Win32PillFallback", SpyPill)

        host.native = GuardNative()
        ui = host._start_native_ui_host()
        assert isinstance(ui, SpyWebView2)
        assert ui.position == (210, 130)
        assert ui.on_close == host.request_shutdown
        assert host.ui_hwnd == 4242

        # _show_ui_window activates and requests focus on native ui_host
        host._show_ui_window()
        assert ("show", True) in events
        assert ("request_focus", True) in events

        # _handle_toggle_maximize uses ui_host.set_position + ui_host.resize (NEVER Edge resize_window)
        await host._handle_toggle_maximize()
        assert broadcasts[-1] == {"type": "window_state", "maximized": True}
        assert ("set_position", (12, 12)) in events
        assert ("resize", (1896, 1056)) in events

        await host._handle_toggle_maximize()
        assert broadcasts[-1] == {"type": "window_state", "maximized": False}
        assert ("set_position", (210, 130)) in events
        assert ("resize", (600, 58)) in events

        # 2 crashes -> fallback updates host.ui_hwnd to pill's HWND and wires on_close
        host._on_webview2_fallback("crash 1")
        host._on_webview2_fallback("crash 2")
        assert isinstance(host.ui_host, SpyPill)
        assert host.ui_hwnd == 7777
        assert host.ui_host.on_close == host.request_shutdown

        # Invoking on_close cleanly requests SimmyHost shutdown
        assert not host.stop_event.is_set()
        host.ui_host.on_close()
        assert host.stop_event.is_set()

    asyncio.run(run())


def test_init_native_subsystems_falls_back_to_win_overlay_when_dcomp_is_headless(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P1-10 regression: on Windows, headless DComp falls back cleanly to WinOverlayHost."""
    dcomp_stopped = False

    class HeadlessDComp:
        def start(self) -> str:
            return "headless"

        def stop(self) -> None:
            nonlocal dcomp_stopped
            dcomp_stopped = True

    class FakeWinOverlayHost:
        def __init__(self, *, auto_start: bool = True) -> None:
            self.auto_start = auto_start

    class StubNative:
        WinOverlayHost = FakeWinOverlayHost

        def init_dpi(self) -> None:
            pass

        def get_primary_display(self):
            return (0, 0, 1920, 1080, 1.0)

    class FakeDucker:
        def __init__(self, **_kwargs):
            pass

        def recover_from_crash(self):
            return 0

    host = SimmyHost(
        settings=dict(DEFAULT_SETTINGS),
        settings_file=tmp_path / "settings.json",
        native_mod=StubNative(),
    )
    monkeypatch.setattr("simmy.win_host.sys.platform", "win32")
    monkeypatch.setattr("simmy.win_host.ProcessVolumeDucker", FakeDucker)
    monkeypatch.setattr("simmy.win_host.DirectCompositionOverlay", HeadlessDComp)

    assert host._init_native_subsystems() is True
    assert dcomp_stopped is True
    assert isinstance(host.overlay, FakeWinOverlayHost)


def test_vfs_read_redacts_secrets_write_fsyncs_junction_rejected_and_server_starlette_import(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """P2-5 regressions: VFS read redaction, write os.fsync, NTFS junction rejection, and starlette ImportError."""
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))

    async def run():
        host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
        out: list[dict[str, Any]] = []

        async def spy_broadcast(payload: dict[str, Any]) -> None:
            out.append(payload)

        host.broadcast_ui = spy_broadcast  # type: ignore[method-assign]

        # 1. VFS write calls os.fsync before os.replace
        order: list[str] = []
        orig_fsync = os.fsync
        orig_replace = os.replace

        def spy_fsync(fd: int) -> None:
            order.append("fsync")
            orig_fsync(fd)

        def spy_replace(src: Any, dst: Any) -> None:
            order.append("replace")
            orig_replace(src, dst)

        monkeypatch.setattr("simmy.win_host.os.fsync", spy_fsync)
        monkeypatch.setattr("simmy.win_host.os.replace", spy_replace)
        await host.handle_ui_message({"type": "vfs_write", "filename": "notes.md", "content": "hello vfs"})
        assert out[-1]["type"] == "vfs_saved" and out[-1]["ok"] is True
        assert order == ["fsync", "replace"]

        # 2. VFS read redacts secrets manually placed on disk
        target, err = resolve_jailed_vfs_path("notes.md")
        assert target is not None and err is None
        leaked_key = "AIza" + "M" * 30
        target.write_text(f"Manual secret: {leaked_key}\n", encoding="utf-8")

        await host.handle_ui_message({"type": "vfs_read", "filename": "notes.md"})
        assert out[-1]["type"] == "vfs_data" and out[-1]["ok"] is True
        assert leaked_key not in out[-1]["content"]
        assert "[redacted]" in out[-1]["content"]

        # 3. NTFS junction is rejected by resolve_jailed_vfs_path
        monkeypatch.setattr(Path, "is_junction", lambda _self: True, raising=False)
        j_path, j_err = resolve_jailed_vfs_path("notes.md")
        assert j_path is None and j_err is not None and "junction" in j_err.lower()
        monkeypatch.undo()

        # 4. --server mode catches starlette ImportError cleanly and falls back to zero-port
        import builtins

        real_import = builtins.__import__

        def block_starlette(name: str, *args: Any, **kwargs: Any) -> Any:
            if name == "starlette" or name.startswith("starlette."):
                raise ImportError("starlette intentionally unavailable")
            return real_import(name, *args, **kwargs)

        monkeypatch.setattr(builtins, "__import__", block_starlette)
        srv_host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "srv_settings.json",
            server_mode=True,
        )
        srv_host._init_native_subsystems = lambda: True  # type: ignore[method-assign]
        srv_host.stop_event.set()
        rc = await srv_host.run()
        assert rc == 0
        assert srv_host._app is None

    asyncio.run(run())


def test_webview2_allows_56px_living_dot_and_scales_for_high_dpi_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
):
    """Layman/Tester regression: 56x56 Living Dot is never stretched to 120px and 150% DPI laptops don't clip."""
    from simmy.win_webview2 import WebView2GlassHost

    # 1. WebView2GlassHost permits 56x56 Floating Luminous Dot without clamping width to 120px
    wv = WebView2GlassHost(tmp_path / "glass.html", width=56, height=56, runtime_checker=lambda: False)
    assert (wv.width, wv.height) == (56, 56)
    wv.resize(56, 56)
    assert (wv.width, wv.height) == (56, 56)

    # 2. On a 150% DPI Windows 11 laptop, logical CSS sizes from simmy_glass.html scale cleanly to physical px
    seen_sizes: list[tuple[int, int]] = []

    class FakeUIHost:
        def resize(self, w: int, h: int) -> None:
            seen_sizes.append((w, h))

    class FakeNative150:
        def _window_dpi_scale(self, _hwnd: int) -> float:
            return 1.5

    host = SimmyHost(
        settings=dict(DEFAULT_SETTINGS),
        settings_file=tmp_path / "settings.json",
        native_mod=FakeNative150(),
    )
    host.ui_host = FakeUIHost()
    host.ui_hwnd = 12345
    monkeypatch.setattr("simmy.win_host.sys.platform", "win32")

    host._resize_ui_window(56, 56)
    host._resize_ui_window(600, 500)
    assert seen_sizes == [(84, 84), (900, 750)]
