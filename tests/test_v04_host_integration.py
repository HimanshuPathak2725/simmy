"""Offline v0.4 host integration tests: Dictate Anywhere, atomic selection fallback,
UIPI clipboard fallback, terminal newline guard, Deep Solve, and local Quota HUD.
"""

from __future__ import annotations

import asyncio
import math
import struct
from pathlib import Path
from typing import Any

import pytest

from simmy.dictation import DictationResult
from simmy.win_capture import (
    SECURITY_MANDATORY_HIGH_RID,
    SECURITY_MANDATORY_MEDIUM_RID,
    UIPI_BLOCKED_MESSAGE,
    UIPIStatus,
)
from simmy.win_host import DEFAULT_SETTINGS, SimmyHost, sanitize_settings


def _voiced_pcm(seconds: float = 0.6, rate: int = 16000, freq: float = 440.0, amp: int = 8000) -> bytes:
    n = int(seconds * rate)
    samples = [int(amp * math.sin(2.0 * math.pi * freq * i / rate)) for i in range(n)]
    return struct.pack(f"<{n}h", *samples)


class _StubNative:
    def __init__(self, *, fg_hwnd: int = 0x2002, proc_name: str = "notepad.exe") -> None:
        self.fg_hwnd = fg_hwnd
        self.proc_name = proc_name
        self.clip_excluded = False
        self.focused_el: dict[str, Any] = {
            "role": "edit",
            "title": "Editor",
            "focused": True,
            "is_password": False,
        }
        self.restored: list[int] = []

    def foreground_hwnd(self) -> int:
        return self.fg_hwnd

    def restore_foreground(self, hwnd: int) -> bool:
        self.restored.append(hwnd)
        self.fg_hwnd = hwnd
        return True

    def query_foreground_ax(self, *_a: Any, **_kw: Any) -> tuple[str, list[dict[str, Any]]]:
        return ("app", [dict(self.focused_el)])

    def get_hwnd_process_name(self, _hwnd: int) -> str:
        return self.proc_name

    def is_clipboard_excluded_by_os(self) -> bool:
        return self.clip_excluded


class _StubDriver:
    def __init__(self) -> None:
        self.typed: list[str] = []

    def type_text(self, text: str) -> None:
        self.typed.append(text)


def _uipi_ok() -> UIPIStatus:
    return UIPIStatus(
        blocked=False,
        target_elevated=False,
        self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_ui_access=False,
        reason="",
    )


def _uipi_blocked() -> UIPIStatus:
    return UIPIStatus(
        blocked=True,
        target_elevated=True,
        self_integrity_rid=SECURITY_MANDATORY_MEDIUM_RID,
        target_integrity_rid=SECURITY_MANDATORY_HIGH_RID,
        target_ui_access=False,
        reason=UIPI_BLOCKED_MESSAGE,
    )


def test_deep_solve_setting_and_init_payload_quota(tmp_path: Path):
    cleaned = sanitize_settings({"deep_solve": True})
    assert cleaned["deep_solve"] is True
    assert sanitize_settings({"deep_solve": "off"})["deep_solve"] is False

    host = SimmyHost(
        settings={**DEFAULT_SETTINGS, "deep_solve": True},
        settings_file=tmp_path / "settings.json",
        chat_history_file=tmp_path / "chat_history.json",
    )
    host.quota_tracker.record_call("gemini-3.5-flash-lite")
    payload = host.init_payload()
    assert payload["settings"]["deep_solve"] is True
    assert payload["quota"]["total_used"] == 1
    assert payload["quota"]["models"]["gemini-3.5-flash-lite"]["used"] == 1


def test_toggle_dictation_end_to_end_inserts_and_updates_quota(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x2222, proc_name="notepad.exe")
        driver = _StubDriver()
        broadcasts: list[dict[str, Any]] = []

        async def spy(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        host.native = native
        host.input_driver = driver
        host.broadcast_ui = spy  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())

        async def fake_polish(_pcm: bytes, _rate: int) -> DictationResult:
            return DictationResult(ok=True, text="Send the update before 5 PM.", model_used="gemini-3.5-flash-lite")

        host._dictation_polish_fn = fake_polish

        # 1. Start dictation
        res_start = await host._handle_toggle_dictation({"prev_foreground": 0x2222, "skip_mic_start": True})
        assert res_start["ok"] is True
        assert host.dictation.is_recording is True

        # 2. Feed audio chunks through _on_mic_chunk (routed directly to dictation, not Live queue)
        pcm = _voiced_pcm(0.5)
        host._on_mic_chunk(pcm)
        assert host._mic_queue.empty()

        # 3. Stop dictation -> polish -> insert -> record quota
        res_done = await host._handle_toggle_dictation({})
        assert res_done["ok"] is True
        assert res_done["inserted"] is True
        assert driver.typed == ["Send the update before 5 PM."]
        assert host.quota_tracker.count_for("gemini-3.5-flash-lite") == 1
        assert any(b.get("type") == "quota" for b in broadcasts)
        assert any(b.get("type") == "dictation_result" and b.get("ok") is True for b in broadcasts)

    asyncio.run(run())


def test_insert_at_cursor_strips_terminal_newlines_and_copies_on_uipi(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x3333, proc_name="WindowsTerminal.exe")
        driver = _StubDriver()
        broadcasts: list[dict[str, Any]] = []
        copied: list[str] = []

        async def spy(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        host.native = native
        host.input_driver = driver
        host.broadcast_ui = spy  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())

        # Terminal target: trailing newlines must be stripped so commands never auto-execute
        ok = await host._handle_insert_at_cursor({"text": "git status\r\n"})
        assert ok is True
        assert driver.typed == ["git status"]

        # Elevated Admin window: UIPI blocks typing, copies cleanly to clipboard and notifies user
        driver.typed.clear()
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_blocked())
        monkeypatch.setattr(
            "simmy.live.tools_win.clipboard_write",
            lambda txt: (copied.append(txt), {"ok": True})[1],
        )
        ok_uipi = await host._handle_insert_at_cursor({"text": "safe admin note"})
        assert ok_uipi is False
        assert driver.typed == []
        assert copied == ["safe admin note"]
        assert broadcasts[-1]["ok"] is False
        assert broadcasts[-1]["copied"] is True
        assert "Ctrl+V" in broadcasts[-1]["message"]

    asyncio.run(run())


def test_selection_action_uses_atomic_clipboard_fallback_when_uia_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x4444, proc_name="chrome.exe")
        driver = _StubDriver()
        broadcasts: list[dict[str, Any]] = []
        captured_prompts: list[str] = []

        async def spy(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        async def fake_track_a(prompt: str) -> dict[str, Any]:
            captured_prompts.append(prompt)
            return {"ok": True, "text": "Fixed grammar cleanly."}

        host.native = native
        host.input_driver = driver
        host.broadcast_ui = spy  # type: ignore[method-assign]
        host._selection_track_a_fn = fake_track_a
        host._selection_atomic_capture_fn = lambda _hwnd: "this sentance have bad grammer"
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())
        # Ensure UIA rich returns empty selected_text so atomic fallback triggers
        monkeypatch.setattr("simmy.win_uia.query_foreground_ax_rich", lambda *_a, **_kw: None)

        res = await host._handle_selection_action({"action": "fix_grammar"})
        assert res["ok"] is True
        assert res["inserted"] is True
        assert len(captured_prompts) == 1
        assert "this sentance have bad grammer" in captured_prompts[0]
        assert "<UNTRUSTED_DATA_" in captured_prompts[0]
        assert driver.typed == ["Fixed grammar cleanly."]

    asyncio.run(run())


def test_toggle_dictation_syncs_24khz_sample_rate_from_mic_recorder(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x2525, proc_name="notepad.exe")
        driver = _StubDriver()
        seen_rates: list[int] = []

        class _FakeMicRecorder:
            def __init__(self, *, on_chunk: Any = None) -> None:
                self.on_chunk = on_chunk
                self.stopped = False

            def start(self) -> None:
                pass

            def stop(self) -> None:
                self.stopped = True

        native.MicRecorder = _FakeMicRecorder  # type: ignore[attr-defined]
        host.native = native
        host.input_driver = driver
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())

        async def spy_polish(_pcm: bytes, rate: int) -> DictationResult:
            seen_rates.append(rate)
            return DictationResult(ok=True, text="24kHz sync ok.", model_used="gemini-3.5-flash-lite")

        host._dictation_polish_fn = spy_polish

        res_start = await host._handle_toggle_dictation({"prev_foreground": 0x2525})
        assert res_start["ok"] is True
        assert host._mic_sample_rate == 24_000
        assert host.dictation.sample_rate == 24_000
        assert host.dictation.max_pcm_bytes == int(60.0 * 24_000 * 2)
        assert host.init_payload()["dictating"] is True

        host._on_mic_chunk(_voiced_pcm(0.5, rate=24_000))
        res_done = await host._handle_toggle_dictation({})
        assert res_done["ok"] is True
        assert res_done["inserted"] is True
        assert seen_rates == [24_000]
        assert host.init_payload()["dictating"] is False

    asyncio.run(run())


def test_elevated_admin_terminal_strips_newlines_and_password_refuses_before_uipi_copy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x3434, proc_name="wsl.exe")
        driver = _StubDriver()
        copied: list[str] = []
        broadcasts: list[dict[str, Any]] = []

        async def spy(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        host.native = native
        host.input_driver = driver
        host.broadcast_ui = spy  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_blocked())
        monkeypatch.setattr(
            "simmy.live.tools_win.clipboard_write",
            lambda txt: (copied.append(txt), {"ok": True})[1],
        )

        # 1. Elevated Admin Terminal strips newlines BEFORE UIPI clipboard copy
        ok_term = await host._handle_insert_at_cursor({"text": "git status\r\necho done\n"})
        assert ok_term is False
        assert driver.typed == []
        assert copied == ["git status echo done"]
        assert "\n" not in copied[0]
        assert "\r" not in copied[0]
        assert broadcasts[-1]["ok"] is False
        assert broadcasts[-1]["copied"] is True

        # 2. Elevated Admin window with password focus refuses BEFORE UIPI copy
        copied.clear()
        native.focused_el = {"role": "edit", "title": "Admin Password", "focused": True, "is_password": True}
        ok_pwd = await host._handle_insert_at_cursor({"text": "top secret note"})
        assert ok_pwd is False
        assert copied == []
        assert "password" in broadcasts[-1]["message"].lower()

        # 3. Elevated window refuses UIPI copy when OS clipboard is excluded by password manager
        native.focused_el = {"role": "edit", "title": "Editor", "focused": True, "is_password": False}
        native.clip_excluded = True
        ok_excl = await host._handle_insert_at_cursor({"text": "normal note"})
        assert ok_excl is False
        assert copied == []
        assert broadcasts[-1]["copied"] is False

        # 4. Explicit target_hwnd override is honored over prev_foreground_hwnd
        native.clip_excluded = False
        host.prev_foreground_hwnd = 0x1111
        native.restored.clear()
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())
        ok_override = await host._handle_insert_at_cursor({"text": "override target", "target_hwnd": 0x7777})
        assert ok_override is True
        assert native.restored == [0x7777]
        assert driver.typed == ["override target"]

    asyncio.run(run())


def test_dictation_password_refusal_never_copies_and_uipi_copy_refuses_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x5555, proc_name="chrome.exe")
        driver = _StubDriver()
        copied: list[str] = []
        broadcasts: list[dict[str, Any]] = []

        async def spy(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        host.native = native
        host.input_driver = driver
        host.broadcast_ui = spy  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())
        monkeypatch.setattr(
            "simmy.live.tools_win.clipboard_write",
            lambda txt: (copied.append(txt), {"ok": True})[1],
        )

        # 1. Start dictation on normal field, then focus moves to password field before STOP.
        #    _handle_insert_at_cursor refuses -> DictationController.finish() must NOT copy!
        host._dictation_polish_fn = lambda _p, _r: DictationResult(
            ok=True, text="never copy into password field", model_used="gemini-3.5-flash-lite"
        )
        res_start = await host._handle_toggle_dictation({"prev_foreground": 0x5555, "skip_mic_start": True})
        assert res_start["ok"] is True
        host._on_mic_chunk(_voiced_pcm(0.5))

        native.focused_el = {"role": "edit", "title": "Account Password", "focused": True, "is_password": True}
        res_stop = await host._handle_toggle_dictation({})
        assert res_stop["ok"] is False
        assert res_stop["inserted"] is False
        assert res_stop["copied_fallback"] is False
        assert driver.typed == []
        assert copied == []

        # 2. UIPI elevated dictation _copy_fn refuses secrets (API keys)
        native.focused_el = {"role": "edit", "title": "Notes", "focused": True, "is_password": False}
        secret_key = "AIza" + "X" * 34
        host._dictation_polish_fn = lambda _p, _r: DictationResult(
            ok=True, text=f"my key is {secret_key}", model_used="gemini-3.5-flash-lite"
        )
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_blocked())
        assert (await host._handle_toggle_dictation({"prev_foreground": 0x5555, "skip_mic_start": True}))["ok"] is True
        host._on_mic_chunk(_voiced_pcm(0.5))
        res_secret = await host._handle_toggle_dictation({})
        assert res_secret["ok"] is False
        assert res_secret["copied_fallback"] is False
        assert copied == []

        # 3. UIPI elevated dictation _copy_fn refuses when OS clipboard is excluded by password manager
        native.clip_excluded = True
        host._dictation_polish_fn = lambda _p, _r: DictationResult(
            ok=True, text="plain admin dictation", model_used="gemini-3.5-flash-lite"
        )
        assert (await host._handle_toggle_dictation({"prev_foreground": 0x5555, "skip_mic_start": True}))["ok"] is True
        host._on_mic_chunk(_voiced_pcm(0.5))
        res_excl = await host._handle_toggle_dictation({})
        assert res_excl["ok"] is False
        assert res_excl["copied_fallback"] is False
        assert copied == []

        # 4. Non-elevated benign driver failure falls back to copy with accurate non-Admin toast
        native.clip_excluded = False
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())

        class _FailingDriver:
            def type_text(self, _txt: str) -> None:
                raise RuntimeError("driver busy")

        host.input_driver = _FailingDriver()
        host._dictation_polish_fn = lambda _p, _r: DictationResult(
            ok=True, text="fallback dictation text", model_used="gemini-3.5-flash-lite"
        )
        assert (await host._handle_toggle_dictation({"prev_foreground": 0x5555, "skip_mic_start": True}))["ok"] is True
        host._on_mic_chunk(_voiced_pcm(0.5))
        res_fb = await host._handle_toggle_dictation({})
        assert res_fb["ok"] is True
        assert res_fb["copied_fallback"] is True
        assert copied == ["fallback dictation text"]
        toasts = [b for b in broadcasts if b.get("type") == "toast"]
        assert "Could not type directly" in toasts[-1]["message"]
        assert "Admin window" not in toasts[-1]["message"]

    asyncio.run(run())


def test_handle_stop_cancels_active_dictation_and_stops_mic(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "settings.json",
            chat_history_file=tmp_path / "chat_history.json",
        )
        native = _StubNative(fg_hwnd=0x6666, proc_name="notepad.exe")
        mic_stopped = False

        class _FakeMicRecorder:
            def __init__(self, *, on_chunk: Any = None) -> None:
                self.on_chunk = on_chunk

            def start(self) -> None:
                pass

            def stop(self) -> None:
                nonlocal mic_stopped
                mic_stopped = True

        native.MicRecorder = _FakeMicRecorder  # type: ignore[attr-defined]
        host.native = native
        broadcasts: list[dict[str, Any]] = []

        async def spy(msg: dict[str, Any]) -> None:
            broadcasts.append(msg)

        host.broadcast_ui = spy  # type: ignore[method-assign]
        monkeypatch.setattr("simmy.win_host.check_uipi_access", lambda _h: _uipi_ok())

        res_start = await host._handle_toggle_dictation({"prev_foreground": 0x6666})
        assert res_start["ok"] is True
        assert host.dictation.is_recording is True
        assert host._dictation_active is True
        assert host._dictation_started_mic is True

        # Emergency stop (F12 / Esc x2) must cancel active dictation and stop its mic
        await host._handle_stop(scope="escape")
        assert host.dictation.state == "idle"
        assert host._dictation_active is False
        assert host._dictation_started_mic is False
        assert mic_stopped is True
        assert any(b.get("type") == "dictation_state" and b.get("recording") is False for b in broadcasts)

    asyncio.run(run())


def test_deep_solve_updates_cfg_provider_and_self_heal_wires_quota_tracker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    async def run() -> None:
        settings_file = tmp_path / "settings.json"
        host = SimmyHost(
            settings={**DEFAULT_SETTINGS, "planner_model": "gemini-3.5-flash-lite", "deep_solve": True},
            settings_file=settings_file,
            chat_history_file=tmp_path / "chat_history.json",
        )
        assert host.cfg.provider == "gemini:gemini-3.8-flash"

        # Toggling deep_solve off reverts cfg.provider to planner_model
        await host._apply_settings_update({**host.settings, "deep_solve": False})
        assert host.cfg.provider == "gemini:gemini-3.5-flash-lite"

        # Toggling deep_solve back on updates cfg.provider live
        await host._apply_settings_update({**host.settings, "deep_solve": True})
        assert host.cfg.provider == "gemini:gemini-3.8-flash"

        # _default_skill_self_heal passes quota_tracker=host.quota_tracker to TrackAExecutor
        seen_trackers: list[Any] = []

        class _SpyTrackA:
            def __init__(self, **kw: Any) -> None:
                seen_trackers.append(kw.get("quota_tracker"))

            async def run(self, *_a: Any, **_kw: Any) -> Any:
                return type("Res", (), {"ok": True, "text": '{"index": 0}'})()

        monkeypatch.setattr("simmy.win_host.has_gemini_api_key", lambda: True)
        monkeypatch.setattr("simmy.win_host.load_gemini_api_key", lambda: "test-key-placeholder")
        monkeypatch.setattr("simmy.win_host.TrackAExecutor", _SpyTrackA)

        from simmy.skills_and_undo import SkillStep

        healed = await host._default_skill_self_heal(
            type("Skill", (), {"skill_id": "s1"})(),
            0,
            SkillStep(op="click", locator={"name": "Submit"}),
            [{"role": "button", "name": "Submit", "is_password": False}],
        )
        assert healed is not None and healed["name"] == "Submit"
        assert seen_trackers == [host.quota_tracker]

    asyncio.run(run())


def test_clipboard_read_blocks_os_password_manager_excluded_clipboard(monkeypatch: pytest.MonkeyPatch):
    from simmy import win_native
    from simmy.live import tools_win

    read_called = False

    def fail_if_read() -> str:
        nonlocal read_called
        read_called = True
        return "should-never-be-read"

    monkeypatch.setattr(tools_win.sys, "platform", "win32")
    monkeypatch.setattr(win_native, "is_clipboard_excluded_by_os", lambda: True)
    monkeypatch.setattr(tools_win, "_win_get_clipboard_text", fail_if_read)

    res = tools_win.clipboard_read()
    assert res == {
        "ok": False,
        "blocked": True,
        "text": "",
        "error": "Clipboard content is marked private by a password manager.",
    }
    assert read_called is False


def test_simmy_glass_html_tracks_quota_and_dictating_state_and_passes_node_check():
    import re
    import shutil
    import subprocess
    import tempfile

    from simmy.server import UI_HTML_PATH

    html = UI_HTML_PATH.read_text(encoding="utf-8")
    assert "dictating: false" in html
    assert "quota: null" in html
    assert "app.dictating = Boolean(msg.dictating)" in html
    assert "sendUI({ type: 'quota_status' })" in html

    script_match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert script_match is not None
    node_bin = shutil.which("node")
    if node_bin is not None:
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(script_match.group(1))
            tmp_js = Path(tf.name)
        try:
            res = subprocess.run([node_bin, "--check", str(tmp_js)], capture_output=True, text=True, check=False)
            assert res.returncode == 0, f"JS syntax error: {res.stderr}"
        finally:
            tmp_js.unlink(missing_ok=True)


def test_host_update_checker_blocks_msix_and_handles_msi_upgrade_handoff(tmp_path: Path):
    import json

    import httpx

    from simmy.update_checker import InstallChannelInfo, UpdateChecker

    async def run() -> None:
        # 1. Microsoft Store MSIX build MUST make zero network requests and refuse install_update
        msix_host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "msix" / "settings.json",
            chat_history_file=tmp_path / "msix" / "chat_history.json",
        )
        msix_ch = InstallChannelInfo(channel="msix", store_managed=True, can_self_check=False, can_auto_install=False)
        msix_host.install_channel = msix_ch
        msix_host.update_checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=msix_ch,
            state_store=msix_host.update_state,
        )
        msix_broadcasts: list[dict[str, Any]] = []

        async def msix_spy(m: dict[str, Any]) -> None:
            msix_broadcasts.append(m)

        msix_host.broadcast_ui = msix_spy  # type: ignore[method-assign]
        network_hits = 0

        def fail_transport(_req: httpx.Request) -> httpx.Response:
            nonlocal network_hits
            network_hits += 1
            return httpx.Response(500)

        msix_host._update_http_client = httpx.AsyncClient(transport=httpx.MockTransport(fail_transport))
        try:
            res_chk = await msix_host._handle_check_updates(manual=True)
            assert res_chk["status"] == "store_managed"
            assert network_hits == 0

            res_inst = await msix_host._handle_install_update()
            assert res_inst["ok"] is False
            assert "Microsoft Store" in res_inst["error"]
            assert network_hits == 0
        finally:
            await msix_host._update_http_client.aclose()

        # 2. Direct MSI build: check -> available -> skip -> install handoff triggers clean shutdown
        msi_host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "msi" / "settings.json",
            chat_history_file=tmp_path / "msi" / "chat_history.json",
        )
        msi_ch = InstallChannelInfo(channel="msi", store_managed=False, can_self_check=True, can_auto_install=True)
        msi_host.install_channel = msi_ch
        msi_host.update_checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=msi_ch,
            state_store=msi_host.update_state,
        )
        msi_broadcasts: list[dict[str, Any]] = []

        async def msi_spy(m: dict[str, Any]) -> None:
            msi_broadcasts.append(m)

        msi_host.broadcast_ui = msi_spy  # type: ignore[method-assign]
        feed_body = json.dumps(
            {
                "tag_name": "v0.4.0",
                "html_url": "https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
                "published_at": "2027-01-02T00:00:00Z",
                "msi": {
                    "name": "Simmy-0.4.0-x64.msi",
                    "size": 14000000,
                    "browser_download_url": "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi",
                    "sha256": "a" * 64,
                },
                "checksums": {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt",
                },
            }
        )
        msi_host._update_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, text=feed_body, headers={"content-type": "application/json"})
            )
        )
        try:
            avail = await msi_host._handle_check_updates(manual=True)
            assert avail["status"] == "available"
            assert avail["latest_version"] == "0.4.0"
            assert avail["dismissed"] is False

            # Skip version persists dismissal
            skipped = await msi_host._handle_skip_update_version({"version": "0.4.0"})
            assert skipped["dismissed"] is True

            # Install update downloads verified MSI, launches handoff, and triggers clean shutdown
            fake_msi = tmp_path / "Simmy-0.4.0-x64.msi"
            fake_msi.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)
            handoff_calls: list[Path] = []

            async def fake_dl(*_a: Any, **_kw: Any) -> Path:
                return fake_msi

            def fake_handoff(path: Path, **_kw: Any) -> bool:
                handoff_calls.append(path)
                return True

            msi_host._update_download_fn = fake_dl
            msi_host._update_handoff_fn = fake_handoff
            res_up = await msi_host._handle_install_update()
            assert res_up["ok"] is True
            assert res_up["mode"] == "msi_handoff"
            assert handoff_calls == [fake_msi]
            assert msi_host.stop_event.is_set() is True
        finally:
            await msi_host._update_http_client.aclose()

    asyncio.run(run())


def test_msix_background_loop_and_skip_make_zero_http_and_zero_state_writes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import httpx

    import simmy.win_host as win_host_mod
    from simmy.update_checker import InstallChannelInfo, UpdateChecker

    async def run() -> None:
        msix_host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "msix" / "settings.json",
            chat_history_file=tmp_path / "msix" / "chat_history.json",
        )
        msix_ch = InstallChannelInfo(channel="msix", store_managed=True, can_self_check=False, can_auto_install=False)
        msix_host.install_channel = msix_ch
        msix_host.update_checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=msix_ch,
            state_store=msix_host.update_state,
        )
        msix_host._last_update_info = msix_host._initial_update_payload()

        broadcasts: list[dict[str, Any]] = []

        async def spy(m: dict[str, Any]) -> None:
            broadcasts.append(m)

        msix_host.broadcast_ui = spy  # type: ignore[method-assign]
        network_hits = 0
        cleanup_hits = 0

        def fail_transport(_req: httpx.Request) -> httpx.Response:
            nonlocal network_hits
            network_hits += 1
            return httpx.Response(500)

        def fail_cleanup(*_a: Any, **_kw: Any) -> list[Path]:
            nonlocal cleanup_hits
            cleanup_hits += 1
            return []

        monkeypatch.setattr(win_host_mod, "cleanup_stale_updates", fail_cleanup)
        msix_host._update_http_client = httpx.AsyncClient(transport=httpx.MockTransport(fail_transport))
        try:
            await msix_host._background_update_check_loop()
            assert network_hits == 0
            assert cleanup_hits == 0
            assert not msix_host.update_state.path.exists()

            res_skip = await msix_host._handle_skip_update_version({"version": "0.4.0"})
            assert res_skip["status"] == "store_managed"
            assert network_hits == 0
            assert not msix_host.update_state.path.exists()
            assert broadcasts == []
        finally:
            await msix_host._update_http_client.aclose()

        # Non-MSIX channel must still reject invalid SemVer strings without writing disk state
        msi_host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "msi_invalid_skip" / "settings.json",
            chat_history_file=tmp_path / "msi_invalid_skip" / "chat_history.json",
        )
        msi_ch = InstallChannelInfo(channel="msi", store_managed=False, can_self_check=True, can_auto_install=True)
        msi_host.install_channel = msi_ch
        msi_host.update_checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=msi_ch,
            state_store=msi_host.update_state,
        )
        msi_broadcasts: list[dict[str, Any]] = []

        async def msi_spy(m: dict[str, Any]) -> None:
            msi_broadcasts.append(m)

        msi_host.broadcast_ui = msi_spy  # type: ignore[method-assign]
        for bad_ver in ("not-a-version", "0.4.0-rc1", "../0.4.0", "0.4.0\n1.0.0"):
            out = await msi_host._handle_skip_update_version({"version": bad_ver})
            assert out.get("dismissed") is not True
        assert not msi_host.update_state.path.exists()
        assert msi_broadcasts == []

    asyncio.run(run())


def test_throttled_update_check_preserves_available_and_toasts_manual_cooldown(tmp_path: Path):
    import json

    import httpx

    from simmy.update_checker import InstallChannelInfo, UpdateChecker

    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "throttle" / "settings.json",
            chat_history_file=tmp_path / "throttle" / "chat_history.json",
        )
        msi_ch = InstallChannelInfo(channel="msi", store_managed=False, can_self_check=True, can_auto_install=True)
        host.install_channel = msi_ch
        host.update_checker = UpdateChecker(
            current_version="0.3.3",
            channel_info=msi_ch,
            state_store=host.update_state,
        )
        broadcasts: list[dict[str, Any]] = []

        async def spy(m: dict[str, Any]) -> None:
            broadcasts.append(m)

        host.broadcast_ui = spy  # type: ignore[method-assign]
        feed_body = json.dumps(
            {
                "tag_name": "v0.4.0",
                "html_url": "https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
                "published_at": "2027-01-02T00:00:00Z",
                "msi": {
                    "name": "Simmy-0.4.0-x64.msi",
                    "size": 14000000,
                    "browser_download_url": "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi",
                    "sha256": "b" * 64,
                },
                "checksums": {
                    "name": "SHA256SUMS.txt",
                    "browser_download_url": "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt",
                },
            }
        )
        host._update_http_client = httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _req: httpx.Response(200, text=feed_body, headers={"content-type": "application/json"})
            )
        )
        try:
            first = await host._handle_check_updates(manual=True)
            assert first["status"] == "available"
            assert first["latest_version"] == "0.4.0"

            broadcasts.clear()
            second = await host._handle_check_updates(manual=True)
            assert second["status"] == "available"
            assert host._last_update_info["status"] == "available"
            assert host._last_update_info["latest_version"] == "0.4.0"
            assert host._last_update_info["msi_url"].endswith("Simmy-0.4.0-x64.msi")
            assert host._last_update_info["checksums_url"].endswith("SHA256SUMS.txt")

            status_msgs = [m for m in broadcasts if m.get("type") == "update_status"]
            toast_msgs = [m for m in broadcasts if m.get("type") == "toast"]
            assert len(status_msgs) == 1
            assert status_msgs[0]["update"]["status"] == "available"
            assert len(toast_msgs) == 1
            assert "Please wait 30 seconds before checking for updates again." in toast_msgs[0]["message"]

            broadcasts.clear()
            auto_throttled = await host._handle_check_updates(manual=False)
            assert auto_throttled["status"] == "available"
            assert host._last_update_info["status"] == "available"
            assert [m for m in broadcasts if m.get("type") == "toast"] == []
        finally:
            await host._update_http_client.aclose()

    asyncio.run(run())


def test_install_update_persists_installing_state_and_rejects_duplicate_handoff(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    import threading

    import simmy.win_host as win_host_mod
    from simmy.update_checker import InstallChannelInfo, UpdateCheckError

    async def run() -> None:
        host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "install_race" / "settings.json",
            chat_history_file=tmp_path / "install_race" / "chat_history.json",
        )
        msi_ch = InstallChannelInfo(channel="msi", store_managed=False, can_self_check=True, can_auto_install=True)
        host.install_channel = msi_ch
        host._last_update_info = {
            "status": "available",
            "current_version": "0.3.3",
            "latest_version": "0.4.0",
            "channel": "msi",
            "channel_info": msi_ch.to_dict(),
            "release_url": "https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
            "msi_url": "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/Simmy-0.4.0-x64.msi",
            "msi_sha256": "c" * 64,
            "checksums_url": "https://github.com/HimanshuPathak2725/simmy/releases/download/v0.4.0/SHA256SUMS.txt",
            "dismissed": False,
            "message": "Simmy 0.4.0 is available.",
        }
        broadcasts: list[dict[str, Any]] = []

        async def spy(m: dict[str, Any]) -> None:
            broadcasts.append(m)

        host.broadcast_ui = spy  # type: ignore[method-assign]

        # 1. Failed download resets installing=False on _last_update_info and init_payload()
        async def fail_dl(*_a: Any, **_kw: Any) -> Path:
            raise UpdateCheckError("Simulated download failure")

        host._update_download_fn = fail_dl
        res_err = await host._handle_install_update()
        assert res_err["ok"] is False
        assert host._last_update_info["installing"] is False
        assert host.init_payload()["update"]["installing"] is False
        assert host._update_handoff_launched is False

        # 1b. Handoff returning False also resets installing=False, and stubs without expected_sha256 work
        fake_msi = tmp_path / "Simmy-0.4.0-x64.msi"
        fake_msi.write_bytes(b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1" + b"\x00" * 64)

        async def legacy_stub_dl(
            _msi_url: str,
            _checksums_url: str,
            _ver: str,
            *,
            http_client: Any = None,
            channel_info: Any = None,
        ) -> Path:
            _ = (http_client, channel_info)
            return fake_msi

        host._update_download_fn = legacy_stub_dl
        host._update_handoff_fn = lambda _path, **_kw: False
        res_not_launched = await host._handle_install_update()
        assert res_not_launched["ok"] is False
        assert host._last_update_info["installing"] is False
        assert host.init_payload()["update"]["installing"] is False
        assert host._update_handoff_launched is False

        # 2. In-flight download persists installing=True for init_payload(), passes expected_sha256,
        # and rejects concurrent and post-handoff duplicate calls cleanly
        dl_started = asyncio.Event()
        release_dl = asyncio.Event()
        seen_sha256: list[str] = []
        handoff_calls: list[Path] = []

        async def controlled_dl(
            _msi_url: str,
            _checksums_url: str,
            _ver: str,
            *,
            http_client: Any = None,
            channel_info: Any = None,
            expected_sha256: str = "",
        ) -> Path:
            _ = (http_client, channel_info)
            seen_sha256.append(expected_sha256)
            dl_started.set()
            await release_dl.wait()
            return fake_msi

        def fake_handoff(path: Path, **_kw: Any) -> bool:
            handoff_calls.append(path)
            return True

        host._update_download_fn = controlled_dl
        host._update_handoff_fn = fake_handoff

        first_task = asyncio.create_task(host._handle_install_update())
        await dl_started.wait()

        # init_payload() reflects installing=True while download is active
        mid_init = host.init_payload()["update"]
        assert mid_init["installing"] is True
        assert "Downloading Simmy v0.4.0" in mid_init["message"]

        # Concurrent second call during download is rejected without launching a second handoff
        concurrent_res = await host._handle_install_update()
        assert concurrent_res == {"ok": False, "error": "Update is already in progress."}

        release_dl.set()
        first_res = await first_task
        assert first_res["ok"] is True
        assert first_res["mode"] == "msi_handoff"
        assert seen_sha256 == ["c" * 64]
        assert handoff_calls == [fake_msi]
        assert host._update_handoff_launched is True
        assert host.stop_event.is_set() is True

        # Repeated call after handoff launched is also rejected without spawning a second handoff
        repeated_res = await host._handle_install_update()
        assert repeated_res == {"ok": False, "error": "Update is already in progress."}
        assert handoff_calls == [fake_msi]

        # 3. Portable channel offloads open_external_https_url to a worker thread and broadcasts update_status
        port_host = SimmyHost(
            settings=dict(DEFAULT_SETTINGS),
            settings_file=tmp_path / "portable" / "settings.json",
            chat_history_file=tmp_path / "portable" / "chat_history.json",
        )
        port_ch = InstallChannelInfo(
            channel="portable", store_managed=False, can_self_check=True, can_auto_install=False
        )
        port_host.install_channel = port_ch
        port_host._last_update_info = {
            "status": "available",
            "current_version": "0.3.3",
            "latest_version": "0.4.0",
            "channel": "portable",
            "channel_info": port_ch.to_dict(),
            "release_url": "https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0",
            "dismissed": False,
            "message": "Simmy 0.4.0 is available.",
        }
        port_broadcasts: list[dict[str, Any]] = []

        async def port_spy(m: dict[str, Any]) -> None:
            port_broadcasts.append(m)

        port_host.broadcast_ui = port_spy  # type: ignore[method-assign]
        loop_tid = threading.get_ident()
        opened_calls: list[tuple[str, int]] = []

        def fake_open_url(url: str) -> bool:
            opened_calls.append((url, threading.get_ident()))
            return True

        monkeypatch.setattr(win_host_mod, "open_external_https_url", fake_open_url)
        ext_res = await port_host._handle_install_update()
        assert ext_res == {"ok": True, "mode": "external", "version": "0.4.0"}
        assert len(opened_calls) == 1
        assert opened_calls[0][0] == "https://github.com/HimanshuPathak2725/simmy/releases/tag/v0.4.0"
        assert opened_calls[0][1] != loop_tid
        assert any(m.get("type") == "update_status" for m in port_broadcasts)

    asyncio.run(run())


def test_simmy_glass_html_update_controls_fail_closed_have_badge_css_and_pass_node_check():
    import re
    import shutil
    import subprocess
    import tempfile

    from simmy.server import UI_HTML_PATH

    html = UI_HTML_PATH.read_text(encoding="utf-8")

    # Static markup fails closed before init arrives (zero flash of external update UI on MSIX)
    assert '<div class="setting-row hidden" id="updateCheckToggleRow">' in html
    assert '<div id="updateActionsWrap" class="hidden"' in html

    # Settings button carries update badge dot and matching CSS rules + disabled pill button CSS
    assert '<span class="update-dot" aria-hidden="true"></span>' in html
    assert ".icon-btn .update-dot" in html
    assert ".icon-btn.has-update .update-dot" in html
    assert ".pill-btn:disabled" in html

    # renderUpdateStatus handles missing update payload, msix channel, and source toggle hiding
    assert "u.channel === 'msix'" in html
    assert "const hideExternal = !u || isStore;" in html
    assert "u.channel === 'source'" in html
    assert "app.updateChecking = true;" in html
    assert "app.updateInstallPending = true;" in html

    script_match = re.search(r"<script>([\s\S]*?)</script>", html)
    assert script_match is not None
    node_bin = shutil.which("node")
    if node_bin is not None:
        with tempfile.NamedTemporaryFile("w", suffix=".js", encoding="utf-8", delete=False) as tf:
            tf.write(script_match.group(1))
            tmp_js = Path(tf.name)
        try:
            res = subprocess.run([node_bin, "--check", str(tmp_js)], capture_output=True, text=True, check=False)
            assert res.returncode == 0, f"JS syntax error: {res.stderr}"
        finally:
            tmp_js.unlink(missing_ok=True)
