"""Unit tests for pure-ctypes DPAPI Credential Manager, unified state paths,
faulthandler crash logging, async Gemini API key verification, and Wave 0 P0 bug fixes."""

from __future__ import annotations

import ast
import asyncio
import ctypes
import json
import os
import socket
import stat
import sys
import time
import types
from pathlib import Path
from typing import Any

import httpx
import pytest

from simmy import redact as redact_mod
from simmy import win_cred
from simmy import win_host as win_host_mod
from simmy.live import tools_win
from simmy.win_cred import (
    CRED_PERSIST_LOCAL_MACHINE,
    CRED_TARGET_GEMINI,
    CRED_TYPE_GENERIC,
    CREDENTIALW,
    ERROR_NOT_FOUND,
    FILETIME,
    MAX_CRED_BLOB_BYTES,
    cred_delete,
    cred_read,
    cred_write,
    delete_gemini_api_key,
    install_faulthandler,
    local_dir,
    logs_dir,
    mask_api_key,
    migrate_legacy_paths,
    resolve_gemini_api_key,
    roaming_dir,
    save_gemini_api_key,
    skills_dir,
    vfs_dir,
)
from simmy.win_host import (
    DEFAULT_SETTINGS,
    LIVE_ERROR_COOLDOWN_S,
    SimmyHost,
    _pick_available_port,
    _scrub_browser_env,
    test_gemini_api_key,
)
from simmy.win_native import WinInputDriver, WinOverlayHost, WinScreenCapture, _OverlayItem

REPO_ROOT = Path(__file__).resolve().parent.parent


# ------------------------------------------------------------------ Win32 ABI
def test_credential_structs_match_win32_x64_abi():
    assert CRED_TYPE_GENERIC == 1
    assert CRED_PERSIST_LOCAL_MACHINE == 2
    assert ERROR_NOT_FOUND == 1168
    assert CRED_TARGET_GEMINI == "Simmy:GEMINI_API_KEY"
    assert MAX_CRED_BLOB_BYTES == 2560

    assert ctypes.sizeof(FILETIME) == 8
    if ctypes.sizeof(ctypes.c_void_p) == 8:
        assert ctypes.sizeof(CREDENTIALW) == 80
        assert CREDENTIALW.CredentialBlob.offset == 40
        assert CREDENTIALW.Persist.offset == 48
        assert CREDENTIALW.UserName.offset == 72


def test_configure_advapi32_binds_explicit_signatures():
    class DummyFn:
        argtypes: Any = None
        restype: Any = None

    class DummyDll:
        def __init__(self) -> None:
            self.CredWriteW = DummyFn()
            self.CredReadW = DummyFn()
            self.CredDeleteW = DummyFn()
            self.CredFree = DummyFn()

    dll = win_cred._configure_advapi32(DummyDll())
    assert len(dll.CredWriteW.argtypes) == 2
    assert len(dll.CredReadW.argtypes) == 4
    assert len(dll.CredDeleteW.argtypes) == 3
    assert len(dll.CredFree.argtypes) == 1
    assert dll.CredFree.restype is None


# ---------------------------------------------------- Mocked advapi32 roundtrip
class _FakeAdvapi32:
    """In-memory stand-in for Windows advapi32 Credential Manager functions."""

    def __init__(self) -> None:
        self.store: dict[str, tuple[bytes, str, str, int, int]] = {}
        self.last_error = 0
        self.freed_pointers: list[int] = []
        self._live_allocs: dict[int, tuple[CREDENTIALW, Any]] = {}
        self.last_write_buf_addr: int = 0
        self.last_write_buf_len: int = 0

    def CredWriteW(self, cred_ptr: Any, flags: int) -> int:
        assert flags == 0
        cred = cred_ptr._obj
        assert cred.Type == CRED_TYPE_GENERIC
        assert cred.Persist == CRED_PERSIST_LOCAL_MACHINE
        size = int(cred.CredentialBlobSize)
        addr = ctypes.cast(cred.CredentialBlob, ctypes.c_void_p).value
        assert addr is not None
        raw = ctypes.string_at(addr, size)
        self.last_write_buf_addr = addr
        self.last_write_buf_len = size
        self.store[str(cred.TargetName)] = (
            raw,
            str(cred.UserName or ""),
            str(cred.Comment or ""),
            int(cred.Type),
            int(cred.Persist),
        )
        self.last_error = 0
        return 1

    def CredReadW(self, target: str, cred_type: int, flags: int, out_ptr: Any) -> int:
        assert cred_type == CRED_TYPE_GENERIC
        assert flags == 0
        entry = self.store.get(target)
        if entry is None:
            self.last_error = ERROR_NOT_FOUND
            return 0
        raw, username, comment, ctype, persist = entry
        blob_buf = ctypes.create_string_buffer(raw, len(raw))
        struct_obj = CREDENTIALW()
        struct_obj.Flags = 0
        struct_obj.Type = ctype
        struct_obj.TargetName = target
        struct_obj.Comment = comment
        struct_obj.CredentialBlobSize = len(raw)
        struct_obj.CredentialBlob = ctypes.cast(blob_buf, ctypes.POINTER(ctypes.c_ubyte))
        struct_obj.Persist = persist
        struct_obj.UserName = username
        addr = ctypes.addressof(struct_obj)
        self._live_allocs[addr] = (struct_obj, blob_buf)
        out_ptr._obj.contents = struct_obj
        self.last_error = 0
        return 1

    def CredDeleteW(self, target: str, cred_type: int, flags: int) -> int:
        assert cred_type == CRED_TYPE_GENERIC
        assert flags == 0
        if target not in self.store:
            self.last_error = ERROR_NOT_FOUND
            return 0
        del self.store[target]
        self.last_error = 0
        return 1

    def CredFree(self, ptr: Any) -> None:
        addr = ctypes.cast(ptr, ctypes.c_void_p).value
        if addr:
            self.freed_pointers.append(addr)
            self._live_allocs.pop(addr, None)


def test_cred_write_read_delete_roundtrip_and_zeroes_buffer(monkeypatch: pytest.MonkeyPatch):
    fake = _FakeAdvapi32()
    monkeypatch.setattr(win_cred, "_get_advapi32", lambda: fake)
    monkeypatch.setattr(win_cred, "_get_last_error", lambda: fake.last_error)

    memset_calls: list[tuple[int, int, int]] = []
    real_memset = ctypes.memset

    def spy_memset(dst: Any, val: int, count: int) -> Any:
        addr = dst if isinstance(dst, int) else ctypes.addressof(dst)
        memset_calls.append((addr, int(val), int(count)))
        return real_memset(dst, val, count)

    monkeypatch.setattr(win_cred.ctypes, "memset", spy_memset)

    secret = "AIzaSyMockGeminiSecretKey9876543210"
    assert cred_write(CRED_TARGET_GEMINI, secret) is True

    # Buffer was explicitly zeroed via ctypes.memset in finally
    assert (fake.last_write_buf_addr, 0, fake.last_write_buf_len) in memset_calls

    # Stored as exact UTF-16LE bytes
    stored_bytes, username, _comment, ctype, persist = fake.store[CRED_TARGET_GEMINI]
    assert stored_bytes == secret.encode("utf-16-le")
    assert len(stored_bytes) == len(secret) * 2
    assert username == "Simmy"
    assert ctype == CRED_TYPE_GENERIC
    assert persist == CRED_PERSIST_LOCAL_MACHINE

    # Roundtrip read decodes UTF-16LE, zeroes the OS credential blob, and calls CredFree
    before_read_memsets = len(memset_calls)
    assert cred_read(CRED_TARGET_GEMINI) == secret
    assert len(fake.freed_pointers) == 1
    assert any(val == 0 and count == len(stored_bytes) for _, val, count in memset_calls[before_read_memsets:])

    # Delete removes credential; second delete sees ERROR_NOT_FOUND and still returns True
    assert cred_delete(CRED_TARGET_GEMINI) is True
    assert cred_read(CRED_TARGET_GEMINI) is None
    assert fake.last_error == ERROR_NOT_FOUND
    assert cred_delete(CRED_TARGET_GEMINI) is True


def test_cred_write_rejects_oversized_blob_and_non_windows_short_circuits(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(win_cred, "_get_advapi32", lambda: None)
    assert cred_write(CRED_TARGET_GEMINI, "AIzaSyShortCircuitKey12345") is False
    assert cred_read(CRED_TARGET_GEMINI) is None
    assert cred_delete(CRED_TARGET_GEMINI) is False

    oversized = "A" * (MAX_CRED_BLOB_BYTES // 2 + 1)
    with pytest.raises(ValueError, match="2560"):
        cred_write(CRED_TARGET_GEMINI, oversized)


def test_mask_api_key_never_exposes_full_key():
    assert mask_api_key(None) == ""
    assert mask_api_key("") == ""
    assert mask_api_key("   ") == ""
    assert mask_api_key("shortkey") == "••••"
    masked = mask_api_key("AIzaSyFakeKeyMiddleSecret9999")
    assert masked == "AIza••••9999"
    assert "MiddleSecret" not in masked


def test_resolve_save_delete_gemini_api_key_precedence(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    fake = _FakeAdvapi32()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(win_cred, "_legacy_migration_done", False)
    monkeypatch.setattr(win_cred, "_get_advapi32", lambda: fake)
    monkeypatch.setattr(win_cred, "_get_last_error", lambda: fake.last_error)
    legacy_deletes: list[bool] = []
    monkeypatch.setattr(win_cred, "_delete_legacy_hkcu_env_key", lambda: legacy_deletes.append(True) or True)
    monkeypatch.setattr(win_cred, "_read_legacy_windows_registry_key", lambda: None)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    assert resolve_gemini_api_key() is None

    # One-time legacy registry migration writes into Credential Manager and clears HKCU plaintext
    legacy_key = "AIzaSyLegacyRegistryMigrated1234"
    monkeypatch.setattr(win_cred, "_read_legacy_windows_registry_key", lambda: legacy_key)
    assert resolve_gemini_api_key() == legacy_key
    assert CRED_TARGET_GEMINI in fake.store
    assert os.environ.get("GEMINI_API_KEY") == legacy_key
    assert len(legacy_deletes) == 1
    assert (roaming_dir() / ".cred_migrated").is_file()

    # Save writes to DPAPI Credential Manager and process env
    key1 = "AIzaSySavedIntoCredMan1234567890"
    assert save_gemini_api_key(key1) is True
    assert os.environ.get("GEMINI_API_KEY") == key1
    assert CRED_TARGET_GEMINI in fake.store

    # Clearing env still resolves from Credential Manager and re-populates env
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    assert resolve_gemini_api_key() == key1
    assert os.environ.get("GEMINI_API_KEY") == key1

    # Process env takes precedence over Credential Manager
    key2 = "AIzaSyEnvOverridePrecedence12345"
    monkeypatch.setenv("GEMINI_API_KEY", key2)
    assert resolve_gemini_api_key() == key2

    # Delete clears both process env vars, Credential Manager, and legacy HKCU key
    monkeypatch.setenv("GOOGLE_API_KEY", "AIzaSyGoogleFallback1234567890")
    assert delete_gemini_api_key() is True
    assert "GEMINI_API_KEY" not in os.environ
    assert "GOOGLE_API_KEY" not in os.environ
    assert CRED_TARGET_GEMINI not in fake.store


def test_delete_gemini_api_key_never_resurrects_legacy_registry_key(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-6 regression: once deleted, resolve_gemini_api_key() MUST NEVER resurrect a legacy registry key."""
    fake = _FakeAdvapi32()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(win_cred, "_legacy_migration_done", False)
    monkeypatch.setattr(win_cred, "_get_advapi32", lambda: fake)
    monkeypatch.setattr(win_cred, "_get_last_error", lambda: fake.last_error)

    hkcu_deleted: list[bool] = []
    monkeypatch.setattr(win_cred, "_delete_legacy_hkcu_env_key", lambda: hkcu_deleted.append(True) or True)
    # Simulate a read-only HKLM key that remains in the registry even after HKCU deletion.
    zombie_key = "AIzaSyReadOnlyHklmZombieKey123456"
    monkeypatch.setattr(win_cred, "_read_legacy_windows_registry_key", lambda: zombie_key)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)

    assert save_gemini_api_key("AIzaSyActiveUserKey1234567890123") is True
    assert delete_gemini_api_key() is True
    assert len(hkcu_deleted) >= 1

    # Same-session resolve must return None (no zombie resurrection)
    assert resolve_gemini_api_key() is None
    assert "GEMINI_API_KEY" not in os.environ
    assert CRED_TARGET_GEMINI not in fake.store

    # Even after simulated restart (_legacy_migration_done reset), .cred_migrated prevents resurrection
    monkeypatch.setattr(win_cred, "_legacy_migration_done", False)
    assert resolve_gemini_api_key() is None
    assert "GEMINI_API_KEY" not in os.environ


def test_save_gemini_api_key_does_not_update_env_when_cred_write_fails(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    class FailingAdvapi32(_FakeAdvapi32):
        def CredWriteW(self, cred_ptr: Any, flags: int) -> int:
            self.last_error = 5  # ERROR_ACCESS_DENIED
            return 0

    fake = FailingAdvapi32()
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    monkeypatch.setattr(win_cred, "_get_advapi32", lambda: fake)
    monkeypatch.setattr(win_cred, "_get_last_error", lambda: fake.last_error)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    assert save_gemini_api_key("AIzaSyFailedPersistKey1234567890") is False
    assert "GEMINI_API_KEY" not in os.environ


def test_install_faulthandler_closes_file_when_enable_raises(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    opened: list[Any] = []
    real_fdopen = os.fdopen
    real_open = open

    def spy_fdopen(*args: Any, **kwargs: Any) -> Any:
        fh = real_fdopen(*args, **kwargs)
        opened.append(fh)
        return fh

    def spy_open(*args: Any, **kwargs: Any) -> Any:
        fh = real_open(*args, **kwargs)
        opened.append(fh)
        return fh

    def boom(**_kwargs: Any) -> None:
        raise RuntimeError("faulthandler boom")

    monkeypatch.setattr(win_cred.os, "fdopen", spy_fdopen)
    monkeypatch.setattr("builtins.open", spy_open)
    monkeypatch.setattr(win_cred.faulthandler, "enable", boom)

    res = install_faulthandler(tmp_path / "crash.log")
    assert res is None
    assert len(opened) == 1
    assert opened[0].closed is True


# -------------------------------------------- Unified state paths & crash log
def test_unified_state_paths_and_legacy_migration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    roam = tmp_path / "AppData" / "Roaming"
    loc = tmp_path / "AppData" / "Local"
    user_prof = tmp_path / "Profile"
    monkeypatch.setenv("APPDATA", str(roam))
    monkeypatch.setenv("LOCALAPPDATA", str(loc))
    monkeypatch.setenv("USERPROFILE", str(user_prof))

    assert roaming_dir() == roam / "Simmy"
    assert local_dir() == loc / "Simmy"
    assert logs_dir() == loc / "Simmy" / "logs"
    assert vfs_dir() == roam / "Simmy" / "vfs"
    assert skills_dir() == roam / "Simmy" / "skills"

    legacy = user_prof / ".simmy"
    legacy.mkdir(parents=True)
    (legacy / "tasks.sqlite").write_bytes(b"sqlite-payload")
    (legacy / "model-benchmarks.json").write_text('{"ok": true}\n', encoding="utf-8")

    first = migrate_legacy_paths()
    assert len(first) == 2
    assert (local_dir() / "tasks.sqlite").read_bytes() == b"sqlite-payload"
    assert (local_dir() / "model-benchmarks.json").read_text(encoding="utf-8") == '{"ok": true}\n'
    # Non-destructive: legacy originals still exist
    assert (legacy / "tasks.sqlite").is_file()

    # Idempotent: modifying destination is never overwritten on second call
    (local_dir() / "tasks.sqlite").write_bytes(b"newer-sqlite")
    second = migrate_legacy_paths()
    assert second == []
    assert (local_dir() / "tasks.sqlite").read_bytes() == b"newer-sqlite"


def test_install_faulthandler_creates_rotates_and_retains_handle(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    crash = logs_dir() / "crash.log"
    crash.parent.mkdir(parents=True, exist_ok=True)
    # Seed > 2 MB file to exercise rotation
    crash.write_bytes(b"x" * (2 * 1024 * 1024 + 64))

    installed = install_faulthandler()
    assert installed == crash
    assert crash.is_file()
    assert crash.stat().st_size < 1024
    assert (crash.parent / "crash.log.1").is_file()
    assert win_cred._crash_log_fh is not None
    assert not win_cred._crash_log_fh.closed

    if os.name == "posix":
        mode = stat.S_IMODE(crash.stat().st_mode)
        assert mode == 0o600


# ---------------------------------------------- Async Gemini API key live test
def test_gemini_api_key_live_validation_and_header_only_auth():
    captured: list[httpx.Request] = []
    secret_key = "AIza" + "Y" * 30

    def make_transport(status_code: int) -> httpx.MockTransport:
        def handler(request: httpx.Request) -> httpx.Response:
            captured.append(request)
            return httpx.Response(status_code, json={"models": []})

        return httpx.MockTransport(handler)

    # 1. Valid (200)
    res_ok = asyncio.run(test_gemini_api_key(secret_key, transport=make_transport(200)))
    assert res_ok["ok"] is True
    assert res_ok["status"] == "valid"
    assert secret_key not in json.dumps(res_ok)
    assert len(captured) == 1
    req = captured[0]
    assert req.headers.get("x-goog-api-key") == secret_key
    assert secret_key not in str(req.url)
    assert "key=" not in str(req.url).lower()
    assert str(req.url) == "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"

    # 2. Invalid (401 & 403)
    for code in (401, 403):
        res_bad = asyncio.run(test_gemini_api_key(secret_key, transport=make_transport(code)))
        assert res_bad["ok"] is False
        assert res_bad["status"] == "invalid"
        assert secret_key not in json.dumps(res_bad)

    # 3. Rate-limited (429)
    res_rl = asyncio.run(test_gemini_api_key(secret_key, transport=make_transport(429)))
    assert res_rl["ok"] is True
    assert res_rl["status"] == "rate_limited"
    assert secret_key not in json.dumps(res_rl)

    # 4. Offline (network error)
    def offline_handler(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("network down")

    res_off = asyncio.run(test_gemini_api_key(secret_key, transport=httpx.MockTransport(offline_handler)))
    assert res_off["ok"] is False
    assert res_off["status"] == "offline"
    assert secret_key not in json.dumps(res_off)

    # 5. Format errors (no network call — includes non-ASCII rejection)
    before = len(captured)
    for bad in (
        "",
        "   ",
        "too-short",
        "AIzaSyHas A Space Inside 123456",
        "AIzaSyNonAsciiKey\u20141234567890",
    ):
        res_fmt = asyncio.run(test_gemini_api_key(bad, transport=make_transport(200)))
        assert res_fmt["ok"] is False
        assert res_fmt["status"] == "format_error"
    assert len(captured) == before


# ---------------------------------------------- Wave 0 P0 bug regression tests
def test_win_input_driver_speed_factor_and_held_items_callable():
    driver = WinInputDriver()
    assert driver._speed_factor("fast") == 0.72
    assert driver._speed_factor("careful") == 1.35
    assert driver._speed_factor("slow") == 1.50
    assert driver._speed_factor("deliberate") == 1.50
    assert driver._speed_factor("balanced") == 1.0
    assert driver._speed_factor("") == 1.0

    assert driver.held_items() == []
    driver._held_keys.append("ctrl")
    driver._held_buttons.append("left")
    assert driver.held_items() == ["ctrl", "mouse:left"]


def test_apply_settings_update_calls_held_items_without_type_error(tmp_path: Path):
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    host.input_driver = WinInputDriver()
    host.input_driver._held_keys.append("shift")

    sent: list[dict[str, Any]] = []

    class FakeBrainWS:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    host.brain_ws = FakeBrainWS()
    merged = dict(host.settings)
    merged["target_app"] = "Notepad"
    asyncio.run(host._apply_settings_update(merged))

    client_state = [m for m in sent if m.get("type") == "client.state"]
    assert len(client_state) == 1
    assert client_state[0]["data"]["held"] == ["shift"]


def test_live_error_cooldown_expires_instead_of_permanent_lockout(tmp_path: Path):
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    assert LIVE_ERROR_COOLDOWN_S == 30.0

    # Simulate a transient live.state error from the brain
    asyncio.run(host._handle_brain_event({"type": "live.state", "data": {"on": False, "error": "transient drop"}}))
    assert host.live_error == "transient drop"
    assert host._live_error_at > 0.0
    assert host._live_error_active() is True

    # Simulate cooldown expiry (> 30s elapsed)
    host._live_error_at = time.monotonic() - (LIVE_ERROR_COOLDOWN_S + 1.0)
    assert host._live_error_active() is False
    assert host.live_error is None
    assert host._live_error_at == 0.0


def test_clear_memory_clears_memory_json_and_custom_instructions(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    mem_file = tmp_path / "memory.json"
    monkeypatch.setenv("SIMMY_MEMORY_PATH", str(mem_file))
    saved = tools_win.save_memory_fact("editor", "VS Code")
    assert saved["ok"] is True
    assert tools_win.load_memory() == {"editor": "VS Code"}

    settings_file = tmp_path / "settings.json"
    init_settings = dict(DEFAULT_SETTINGS)
    init_settings["custom_instructions"] = "Prefer shortcuts"
    host = SimmyHost(settings=init_settings, settings_file=settings_file)

    sent: list[dict[str, Any]] = []

    class FakeBrainWS:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    host.brain_ws = FakeBrainWS()
    ui_msgs: list[dict[str, Any]] = []

    class FakeUiWS:
        async def send_text(self, raw: str) -> None:
            ui_msgs.append(json.loads(raw))

    host.ui_clients.add(FakeUiWS())
    asyncio.run(host._handle_clear_memory())

    assert host.settings["custom_instructions"] == ""
    assert tools_win.load_memory() == {}
    assert any(m.get("type") == "memory.set" and m["data"]["text"] == "" for m in sent)
    assert any(m.get("type") == "init" and m["settings"]["custom_instructions"] == "" for m in ui_msgs)


def test_pick_available_port_falls_back_when_preferred_port_busy():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as blocker:
        blocker.bind(("127.0.0.1", 0))
        blocker.listen(1)
        busy_port = blocker.getsockname()[1]

        chosen = _pick_available_port(busy_port)
        assert chosen != busy_port
        assert 1 <= chosen <= 65535


def test_edge_nonce_window_matching_never_hijacks_other_tabs(tmp_path: Path):
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    nonce_token = host._window_nonce_token()
    assert nonce_token.startswith("[Simmy-") and nonce_token.endswith("]")

    # User's unrelated Edge browser tab mentioning Simmy MUST NOT match!
    assert (
        host._matches_browser_window(
            pid=1001,
            win_pid=2002,
            class_name="Chrome_WidgetWin_1",
            title="Simmy - GitHub - Microsoft Edge",
        )
        is None
    )
    # Another Simmy instance with a different nonce MUST NOT match!
    assert (
        host._matches_browser_window(
            pid=1001,
            win_pid=2002,
            class_name="Chrome_WidgetWin_1",
            title="Simmy [Simmy-deadbeef]",
        )
        is None
    )
    # Non-Chromium window even with same PID MUST NOT match!
    assert (
        host._matches_browser_window(
            pid=1001,
            win_pid=1001,
            class_name="Notepad",
            title=f"Simmy {nonce_token}",
        )
        is None
    )
    # Exact PID match -> 'pid'
    assert (
        host._matches_browser_window(
            pid=1001,
            win_pid=1001,
            class_name="Chrome_WidgetWin_1",
            title="Simmy",
        )
        == "pid"
    )
    # Exact nonce token match (e.g. Edge handed window to singleton broker PID) -> 'nonce'
    assert (
        host._matches_browser_window(
            pid=1001,
            win_pid=3003,
            class_name="Chrome_WidgetWin_1",
            title=f"Simmy {nonce_token}",
        )
        == "nonce"
    )


def test_scrub_browser_env_strips_secrets_and_keeps_system_vars(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(redact_mod, "_extra_envs", set(redact_mod._extra_envs))
    redact_mod.remember_env("SIMMY_CUSTOM_VAULT")
    raw_env = {
        "PATH": "/usr/bin",
        "APPDATA": "C:\\Users\\runneradmin\\AppData\\Roaming",
        "LOCALAPPDATA": "C:\\Users\\runneradmin\\AppData\\Local",
        "GEMINI_API_KEY": "AIzaSySecret1",
        "GOOGLE_API_KEY": "AIzaSySecret2",
        "OPENAI_API_KEY": "sk-secret",
        "MY_CUSTOM_KEY": "secret3",
        "GITHUB_TOKEN": "ghp_secret",
        "CLIENT_SECRET": "topsecret",
        "DB_PASSWORD": "pw",
        "AWS_CREDENTIAL": "cred1",
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp/creds.json",
        "SIMMY_CUSTOM_VAULT": "custom-secret",
    }
    scrubbed = _scrub_browser_env(raw_env)
    assert scrubbed == {
        "PATH": "/usr/bin",
        "APPDATA": "C:\\Users\\runneradmin\\AppData\\Roaming",
        "LOCALAPPDATA": "C:\\Users\\runneradmin\\AppData\\Local",
    }


def test_win_native_has_zero_pil_imports():
    src = (REPO_ROOT / "src" / "simmy" / "win_native.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("PIL"), f"Found PIL import in win_native.py: {alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("PIL"), f"Found PIL import in win_native.py: from {mod}"


def test_uninstall_ps1_is_ascii_and_purges_all_unified_locations():
    text = (REPO_ROOT / "uninstall.ps1").read_text(encoding="utf-8")
    assert text.isascii(), "uninstall.ps1 must stay pure ASCII"
    assert "APPDATA" in text
    assert "LOCALAPPDATA" in text
    assert "USERPROFILE" in text
    assert ".simmy" in text
    assert "/delete:LegacyGeneric:target=Simmy:GEMINI_API_KEY" in text
    assert "/delete:Simmy:GEMINI_API_KEY" in text
    assert "cmdkey.exe" in text


def test_win_native_capture_and_overlay_use_win_wic_contract(monkeypatch: pytest.MonkeyPatch):
    """Verify WinScreenCapture.grab and WinOverlayHost.render_image strictly use RawImage contract."""
    ops: list[str] = []

    class FakeRawImage:
        def __init__(self, mode: str, size: tuple[int, int]) -> None:
            self.mode = mode
            self.size = size
            self.width, self.height = size

        @classmethod
        def new(cls, mode: str, size: tuple[int, int], color: Any) -> FakeRawImage:
            ops.append(f"new:{mode}:{size}")
            return cls(mode, size)

        @classmethod
        def from_bgra(cls, w: int, h: int, bgra: bytes, strip_alpha: bool = True) -> FakeRawImage:
            ops.append(f"from_bgra:{w}x{h}:{strip_alpha}")
            return cls("RGB" if strip_alpha else "RGBA", (w, h))

        def resize(self, size: tuple[int, int]) -> FakeRawImage:
            ops.append(f"resize:{size}")
            return FakeRawImage(self.mode, size)

        def to_jpeg(self, quality: int = 82) -> bytes:
            ops.append(f"to_jpeg:{quality}")
            return b"\xff\xd8\xff\xd9"

        def to_premultiplied_bgra(self) -> bytes:
            ops.append("to_premultiplied_bgra")
            return b"\x00" * (self.width * self.height * 4)

        def fill_rect(self, x0: int, y0: int, x1: int, y1: int, color: Any) -> None:
            ops.append("fill_rect")

        def draw_rect(self, x0: int, y0: int, x1: int, y1: int, color: Any, width: int = 1, radius: int = 0) -> None:
            ops.append("draw_rect")

        def draw_line(self, x0: int, y0: int, x1: int, y1: int, color: Any, width: int = 2) -> None:
            ops.append("draw_line")

        def draw_circle(self, cx: int, cy: int, r: int, color: Any, fill: Any = None, width: int = 2) -> None:
            ops.append("draw_circle")

        def draw_text(self, x: int, y: int, text: str, color: Any, scale: int = 2) -> tuple[int, int]:
            ops.append("draw_text")
            return (len(text) * 6 * scale, 8 * scale)

    fake_mod = types.ModuleType("simmy.win_wic")
    fake_mod.RawImage = FakeRawImage  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "simmy.win_wic", fake_mod)

    # 1. Exercise WinScreenCapture.grab with scaling
    class FakeShot:
        size = (2560, 1440)
        bgra = b"\x00" * (2560 * 1440 * 4)

    class FakeSct:
        monitors = [
            {"left": 0, "top": 0, "width": 2560, "height": 1440},
            {"left": 0, "top": 0, "width": 2560, "height": 1440},
        ]

        def grab(self, _mon: dict[str, int]) -> FakeShot:
            return FakeShot()

    monkeypatch.setattr("simmy.win_native.IS_WIN", False)
    monkeypatch.setattr("simmy.win_capture.IS_WIN", False)
    monkeypatch.setattr("simmy.win_capture.enum_monitors", lambda: [])
    monkeypatch.setattr("simmy.win_capture.get_cursor_tip_position", lambda: None)
    cap = WinScreenCapture()
    cap._tls.sct = FakeSct()
    jpeg, out_w, out_h, rect = cap.grab(max_width=1280, quality=80)
    assert jpeg.startswith(b"\xff\xd8")
    assert (out_w, out_h) == (1280, 720)
    assert rect == (0, 0, 2560, 1440)
    assert "from_bgra:2560x1440:True" in ops
    assert "resize:(1280, 720)" in ops
    assert "to_jpeg:80" in ops

    # 2. Exercise WinOverlayHost.render_image across every overlay item kind
    host = WinOverlayHost(auto_start=False)
    vrect = (0, 0, 800, 600)
    host._vrect = vrect
    col = (245, 245, 247, 255)
    items = [
        _OverlayItem(kind="box", data={"rect": (20.0, 40.0, 120.0, 60.0)}, color=col, label="Box"),
        _OverlayItem(kind="circle", data={"cx": 200.0, "cy": 150.0, "r": 30.0}, color=col, label="Circ"),
        _OverlayItem(kind="ellipse", data={"rect": (240.0, 100.0, 80.0, 40.0)}, color=col, label="Ell"),
        _OverlayItem(kind="line", data={"x1": 10.0, "y1": 10.0, "x2": 100.0, "y2": 50.0}, color=col),
        _OverlayItem(kind="arrow", data={"x1": 30.0, "y1": 200.0, "x2": 180.0, "y2": 260.0}, color=col, label="Go"),
        _OverlayItem(kind="stroke", data={"points": [(10.0, 300.0), (50.0, 320.0), (90.0, 310.0)]}, color=col),
        _OverlayItem(kind="step", data={"x": 350.0, "y": 200.0, "n": 1}, color=col, label="Click"),
        _OverlayItem(kind="point", data={"x": 400.0, "y": 250.0}, color=col, label="Here"),
        _OverlayItem(kind="action_bot", data={"x": 450.0, "y": 300.0}, color=col, label="Clicking"),
        _OverlayItem(kind="label", data={"x": 50.0, "y": 400.0, "text": "Hello"}, color=col),
        _OverlayItem(kind="card", data={"x": 200.0, "y": 350.0, "text": "Card body with multiple words"}, color=col),
        _OverlayItem(kind="answer", data={"x": None, "y": None, "text": "Answer text"}, color=col),
    ]
    rendered = host.render_image(items, vrect)
    assert isinstance(rendered, FakeRawImage)
    assert rendered.size == (800, 600)
    assert len(rendered.to_premultiplied_bgra()) == 800 * 600 * 4
    for expected_op in ("fill_rect", "draw_rect", "draw_line", "draw_circle", "draw_text"):
        assert expected_op in ops


# ----------------------------------------- Wave 0 Critic P0/P1 regression tests
def test_handle_clear_overlays_sends_draw_event_without_type_error(tmp_path: Path):
    """P0-4 regression: _send_brain positional-only _event_type allows kind='cleared' kwarg."""
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    sent: list[dict[str, Any]] = []

    class FakeBrainWS:
        async def send(self, raw: str) -> None:
            sent.append(json.loads(raw))

    host.brain_ws = FakeBrainWS()
    asyncio.run(host._handle_clear_overlays())

    assert sent == [{"type": "draw.event", "data": {"kind": "cleared", "ids": [], "by": "user"}}]


def test_execute_single_command_handles_rejected_cleanly(tmp_path: Path):
    """P0-5 regression: out-of-bounds command returns Rejected error tuple instead of AttributeError."""
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    host._last_frame_size = (1920, 1080)

    ok, err, did_mutate, did_win, did_overlay = asyncio.run(host._execute_single_command("click 99999 99999", "drive"))
    assert ok is False
    assert err.startswith("bad_command: ")
    assert (did_mutate, did_win, did_overlay) == (False, False, False)


def test_win32_user32_and_kernel32_signatures_and_no_bare_windll():
    """P0-7 regression: dedicated WinDLL instances with explicit 64-bit argtypes/restype, zero ctypes.windll."""
    from ctypes import wintypes

    win_host_src = (REPO_ROOT / "src" / "simmy" / "win_host.py").read_text(encoding="utf-8")
    assert "ctypes.windll" not in win_host_src

    class DummyFn:
        argtypes: Any = None
        restype: Any = None

    class DummyUser32:
        def __init__(self) -> None:
            for name in (
                "EnumWindows",
                "IsWindowVisible",
                "IsWindow",
                "GetWindowTextLengthW",
                "GetWindowTextW",
                "GetWindowThreadProcessId",
                "GetClassNameW",
                "PostMessageW",
            ):
                setattr(self, name, DummyFn())

    class DummyKernel32:
        def __init__(self) -> None:
            for name in ("OpenProcess", "TerminateProcess", "CloseHandle"):
                setattr(self, name, DummyFn())

    u32 = win_host_mod._configure_win_user32(DummyUser32())
    assert u32.EnumWindows.argtypes == [ctypes.c_void_p, wintypes.LPARAM]
    assert u32.IsWindow.argtypes == [wintypes.HWND]
    assert u32.IsWindow.restype is wintypes.BOOL
    assert u32.PostMessageW.argtypes == [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    assert u32.GetWindowThreadProcessId.restype is wintypes.DWORD

    k32 = win_host_mod._configure_win_kernel32(DummyKernel32())
    assert k32.OpenProcess.argtypes == [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    assert k32.OpenProcess.restype is wintypes.HANDLE
    assert k32.TerminateProcess.argtypes == [wintypes.HANDLE, wintypes.UINT]
    assert k32.CloseHandle.argtypes == [wintypes.HANDLE]


def test_foreign_broker_pid_never_excluded_or_terminated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P0-7 + P1-4 regression: nonce-matched foreign broker PID is never excluded or terminated."""
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    excluded: list[int] = []

    class FakeInputDriver:
        def add_exclude_pid(self, pid: int) -> None:
            excluded.append(pid)

        def release_all(self) -> None:
            pass

    host.input_driver = FakeInputDriver()
    nonce_title = f"Simmy {host._window_nonce_token()}"
    broker_pid = 3003
    launched_pid = 1001

    class FakeUser32:
        def __init__(self) -> None:
            self.posted: list[tuple[int, int]] = []
            self.window_alive = True

        def EnumWindows(self, cb: Any, _lparam: int) -> int:
            cb(7777, 0)
            return 1

        def IsWindowVisible(self, _hwnd: int) -> int:
            return 1

        def GetWindowTextLengthW(self, _hwnd: int) -> int:
            return len(nonce_title)

        def GetWindowTextW(self, _hwnd: int, buf: Any, _n: int) -> int:
            buf.value = nonce_title
            return len(nonce_title)

        def GetWindowThreadProcessId(self, _hwnd: int, out_pid: Any) -> int:
            out_pid._obj.value = broker_pid
            return 1

        def GetClassNameW(self, _hwnd: int, buf: Any, _n: int) -> int:
            buf.value = "Chrome_WidgetWin_1"
            return len("Chrome_WidgetWin_1")

        def PostMessageW(self, hwnd: int, msg: int, _wp: int, _lp: int) -> int:
            self.posted.append((hwnd, msg))
            return 1

        def IsWindow(self, _hwnd: int) -> int:
            return 1 if self.window_alive else 0

    class FakeKernel32:
        def __init__(self) -> None:
            self.opened: list[int] = []
            self.terminated: list[int] = []
            self.closed: list[int] = []

        def OpenProcess(self, _access: int, _inherit: bool, pid: int) -> int:
            self.opened.append(int(pid))
            return 9001

        def TerminateProcess(self, handle: int, _code: int) -> int:
            self.terminated.append(int(handle))
            return 1

        def CloseHandle(self, handle: int) -> int:
            self.closed.append(int(handle))
            return 1

    fake_u32 = FakeUser32()
    fake_k32 = FakeKernel32()
    monkeypatch.setattr(win_host_mod, "_get_win_user32", lambda: fake_u32)
    monkeypatch.setattr(win_host_mod, "_get_win_kernel32", lambda: fake_k32)
    monkeypatch.setattr(win_host_mod.time, "sleep", lambda _s: None)

    hwnd, owns_pid = host._find_browser_hwnd(launched_pid)
    assert hwnd == 7777
    assert owns_pid is False
    assert broker_pid not in host.own_pids
    assert broker_pid not in excluded

    class FakeProc:
        pid = launched_pid

        def poll(self) -> int | None:
            return 0

    host.browser_proc = FakeProc()  # type: ignore[assignment]
    host.ui_hwnd = hwnd
    host._ui_owns_pid = owns_pid
    host._cleanup_native()

    # WM_CLOSE sent to window, but foreign broker PID is NEVER terminated!
    assert (7777, 0x0010) in fake_u32.posted
    assert fake_k32.opened == []
    assert fake_k32.terminated == []

    # When Simmy strictly owns the PID (owns_pid=True and ui_pid == browser_proc.pid), force-terminate works
    broker_pid = launched_pid
    host._ui_owns_pid = True
    host._cleanup_native()
    assert fake_k32.opened == [launched_pid]
    assert fake_k32.terminated == [9001]
    assert fake_k32.closed == [9001]


def test_attach_browser_waits_through_edge_handoff_grace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """P1-4 regression: early browser_proc exit during Edge singleton handoff does not trigger premature shutdown."""
    host = SimmyHost(settings=dict(DEFAULT_SETTINGS), settings_file=tmp_path / "settings.json")
    monkeypatch.setattr(win_host_mod, "_EDGE_HANDOFF_GRACE_S", 1.5)
    monkeypatch.setattr(win_host_mod, "_BROWSER_ATTACH_TIMEOUT_S", 3.0)

    class ImmediateExitProc:
        pid = 4242

        def poll(self) -> int:
            return 0  # Edge launcher exited immediately after handing off to broker

    host.browser_proc = ImmediateExitProc()  # type: ignore[assignment]
    attempts = 0

    def fake_find(_pid: int) -> tuple[int, bool]:
        nonlocal attempts
        attempts += 1
        if attempts >= 3:
            return (8888, False)
        return (0, False)

    styled: list[int] = []
    monkeypatch.setattr(host, "_find_browser_hwnd", fake_find)
    monkeypatch.setattr(host, "_style_and_position_ui_window", lambda: styled.append(host.ui_hwnd))

    class FakeUser32Watch:
        def __init__(self) -> None:
            self.checks = 0

        def IsWindow(self, hwnd: int) -> int:
            self.checks += 1
            # Simulate user closing the window on the second watch poll
            return 1 if self.checks == 1 else 0

    monkeypatch.setattr(win_host_mod, "_get_win_user32", lambda: FakeUser32Watch())

    asyncio.run(host._attach_and_watch_browser())

    assert attempts == 3
    assert host.ui_hwnd == 8888
    assert host._ui_owns_pid is False
    assert styled == [8888]
    assert host.stop_event.is_set()
