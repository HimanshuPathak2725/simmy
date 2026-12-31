"""Simmy 100% Smart-App-Control-proof signed Windows launcher & zero-port UI host.

Runs strictly under PSF-signed ``pythonw.exe -I -B -m simmy.win_host`` and
renders Simmy's Liquid-Glass floating Living Dot/Pill UI via Microsoft-signed
``WebView2Loader.dll`` (``ICoreWebView2CompositionController`` + Win11
``HostBackdropBrush``) with automatic ``Win32PillFallback`` — opening zero
TCP ports in default desktop mode.

Architecture (zero unsigned executables, zero loopback brain port):
  1. Single-instance mutex (``SingleInstanceGuard``) wakes an existing Simmy.
  2. Zero-copy ``InProcessTransport`` (``asyncio.Queue``) pairing directly with
     ``Hub.websocket`` (Protocol v1) + Dual-Track Gemini Brain (silent typed
     Track A vs voice Track B).
  3. Native Windows engines: ``win_uia`` (MTA batched ``CUIAutomation8``),
     ``win_capture`` (multi-monitor dual-GPU failover + UIPI), ``win_dcomp``
     (144 FPS DirectComposition mood-morph Ghost Cursor), ``win_audio``
     (``CLSID_CWMAudioAEC`` + active-only ``PhysicalTakeoverHook``), and
     ``win_cua`` (4-rung background-first execution).
  4. Optional ``--server`` / ``--edge-fallback`` ASGI mode (``simmy[server]``)
     for headless HTTP/WebSocket control and browser tests.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import collections
import contextlib
import copy
import inspect
import json
import logging
import math
import os
import queue
import re
import secrets
import shutil
import socket
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from . import __version__ as SIMMY_VERSION
from . import redact as redact_mod
from . import win_audio, win_capture, win_uia
from .brain.dual_track import TrackAExecutor, TrackRouter
from .brain.guards import (
    ApprovalStabilityGuard,
    NegationLock,
    ScreenFingerprint,
    check_answer_contradiction,
)
from .commands import MUTATING, Rejected, parse_line, quote
from .config import (
    PERMITTED_GEMINI_LIVE_MODELS,
    PERMITTED_GEMINI_PLANNER_MODELS,
    Config,
)
from .dictation import (
    DictationController,
    DictationResult,
    GeminiDictationPolisher,
    strip_terminal_newlines,
)
from .draw import ALL_DRAW_VERBS
from .live.tools_consolidated import CONSOLIDATED_TOOLS
from .quota_tracker import QuotaTracker
from .redact import redact
from .safety.gate import SafetyGate
from .server import Hub, UI_HTML_PATH, _start_windows_control, socket_path
from .server.session import HEADER
from .server.transport import InProcessTransport
from .skills_and_undo import (
    CompiledSkillEngine,
    SkillStep,
    SkillValidationError,
    UndoEntry,
    UndoStack,
    undo_result_to_dict,
)
from .slash_commands import (
    SMTCController,
    SelectionActionRouter,
    SlashCommandRouter,
    SmartClipboardHistory,
    TimerManager,
)
from .update_checker import (
    UpdateChecker,
    UpdateCheckError,
    UpdateStateStore,
    cleanup_stale_updates,
    detect_install_channel,
    download_verified_msi,
    parse_stable_semver,
    spawn_msi_upgrade_handoff,
    validate_update_url,
)
from .vfs_memory import VFSMemoryError, VFSMemoryStore, VFSSecretError
from .win_audio import (
    BackchannelFilter,
    BargeInAction,
    FullDuplexAudioEngine,
    PhysicalTakeoverHook,
    ProcessVolumeDucker,
    enumerate_audio_devices,
    should_yield_to_human,
)
from .win_capture import check_uipi_access
from .win_cred import (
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
from .win_cua import CuaAction, CuaExecutor, CuaResult
from .win_dcomp import DirectCompositionOverlay
from .win_uia import (
    extract_window_context,
    format_uia_summary,
    is_sensitive_element,
    query_foreground_ax,
)
from .win_webview2 import (
    WebView2GlassHost,
    Win32PillFallback,
    find_webview2_loader,
    is_webview2_runtime_installed,
)
from .win_wic import RawImage

log = logging.getLogger("simmy.win_host")

# Alias expected by callers & tests
PERMITTED_GEMINI_MODELS = PERMITTED_GEMINI_PLANNER_MODELS

DEFAULT_PORT = 8765
SPEAKER_ECHO_TAIL_S = 0.65
LIVE_ERROR_COOLDOWN_S = 30.0
GEMINI_MODELS_CHECK_URL = "https://generativelanguage.googleapis.com/v1beta/models?pageSize=1"
GEMINI_API_KEY_PAGE_URL = "https://aistudio.google.com/apikey"
_SECRET_ENV_SUFFIXES = (
    "_API_KEY",
    "_KEY",
    "_TOKEN",
    "_SECRET",
    "_PASSWORD",
    "_CREDENTIAL",
    "_CREDENTIALS",
)
_BROWSER_ATTACH_TIMEOUT_S = 15.0
_EDGE_HANDOFF_GRACE_S = 6.0

_win_user32_cached: Any = None
_win_kernel32_cached: Any = None


def _configure_win_user32(dll: Any) -> Any:
    """Bind explicit 64-bit-safe argtypes and restype for Win32 user32 calls."""
    import ctypes
    from ctypes import wintypes

    dll.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
    dll.EnumWindows.restype = wintypes.BOOL

    dll.IsWindowVisible.argtypes = [wintypes.HWND]
    dll.IsWindowVisible.restype = wintypes.BOOL

    dll.IsWindow.argtypes = [wintypes.HWND]
    dll.IsWindow.restype = wintypes.BOOL

    dll.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    dll.GetWindowTextLengthW.restype = ctypes.c_int

    dll.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    dll.GetWindowTextW.restype = ctypes.c_int

    dll.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    dll.GetWindowThreadProcessId.restype = wintypes.DWORD

    dll.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    dll.GetClassNameW.restype = ctypes.c_int

    dll.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    dll.PostMessageW.restype = wintypes.BOOL

    if hasattr(dll, "GetForegroundWindow"):
        dll.GetForegroundWindow.argtypes = []
        dll.GetForegroundWindow.restype = wintypes.HWND

    if hasattr(dll, "SetForegroundWindow"):
        dll.SetForegroundWindow.argtypes = [wintypes.HWND]
        dll.SetForegroundWindow.restype = wintypes.BOOL

    if hasattr(dll, "GetWindowRect"):
        dll.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        dll.GetWindowRect.restype = wintypes.BOOL
    return dll


def _configure_win_kernel32(dll: Any) -> Any:
    """Bind explicit 64-bit-safe argtypes and restype for Win32 kernel32 calls."""
    from ctypes import wintypes

    dll.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    dll.OpenProcess.restype = wintypes.HANDLE

    dll.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
    dll.TerminateProcess.restype = wintypes.BOOL

    dll.CloseHandle.argtypes = [wintypes.HANDLE]
    dll.CloseHandle.restype = wintypes.BOOL
    return dll


def _get_win_user32() -> Any:
    """Return dedicated configured user32 WinDLL on Windows, or None on other platforms."""
    global _win_user32_cached
    if sys.platform != "win32":
        return None
    if _win_user32_cached is None:
        import ctypes

        dll = ctypes.WinDLL("user32", use_last_error=True)
        _win_user32_cached = _configure_win_user32(dll)
    return _win_user32_cached


def _get_win_kernel32() -> Any:
    """Return dedicated configured kernel32 WinDLL on Windows, or None on other platforms."""
    global _win_kernel32_cached
    if sys.platform != "win32":
        return None
    if _win_kernel32_cached is None:
        import ctypes

        dll = ctypes.WinDLL("kernel32", use_last_error=True)
        _win_kernel32_cached = _configure_win_kernel32(dll)
    return _win_kernel32_cached


def _get_foreground_hwnd() -> int:
    """Return the active Win32 foreground HWND (0 on non-Windows)."""
    if sys.platform != "win32":
        return 0
    user32 = _get_win_user32()
    if user32 is None or not hasattr(user32, "GetForegroundWindow"):
        return 0
    try:
        return int(user32.GetForegroundWindow() or 0)
    except Exception:
        return 0


def _scale_pcm16(pcm: bytes, gain: float) -> bytes:
    """Scale signed 16-bit LE PCM bytes by ``gain`` using ``win_audio.scale_pcm16_volume`` when available."""
    scale_fn = getattr(win_audio, "scale_pcm16_volume", None)
    if callable(scale_fn):
        return bytes(scale_fn(pcm, gain))
    g = max(0.0, min(1.0, float(gain)))
    if not pcm or g >= 0.999:
        return pcm
    if g <= 0.001:
        return b"\x00" * len(pcm)
    n = len(pcm) // 2
    if n <= 0:
        return pcm
    samples = struct.unpack(f"<{n}h", pcm[: n * 2])
    scaled = [max(-32768, min(32767, int(round(s * g)))) for s in samples]
    return struct.pack(f"<{n}h", *scaled) + pcm[n * 2 :]


def _filter_supported_kwargs(callable_obj: Any, kwargs: dict[str, Any]) -> dict[str, Any]:
    """Return only keyword arguments accepted by ``callable_obj`` (or all if it accepts ``**kwargs``)."""
    try:
        sig = inspect.signature(callable_obj)
    except (TypeError, ValueError):
        return dict(kwargs)
    params = sig.parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return dict(kwargs)
    return {k: v for k, v in kwargs.items() if k in params}


def _is_link_or_junction(path: Path) -> bool:
    """Return True if ``path`` is a symbolic link or an NTFS junction point."""
    if path.is_symlink():
        return True
    is_junc = getattr(path, "is_junction", None)
    return bool(is_junc()) if callable(is_junc) else False


VALID_THEMES = frozenset({"dark", "light"})
VALID_MODES = frozenset({"drive"})
VALID_ACTION_SPEEDS = frozenset({"careful", "slow", "deliberate", "balanced", "fast"})
VALID_FOCUS_POLICIES = frozenset({"automatic", "keep-in-simmy", "keep-in-target"})
VALID_PANELS = frozenset({"dot", "compact", "onboarding", "settings", "palette", "chat"})

DEFAULT_SETTINGS: dict[str, Any] = {
    "onboarding_complete": False,
    "theme": "dark",
    "hotkey": "Ctrl+Shift+Space",
    "custom_instructions": "",
    "action_speed": "balanced",
    "focus_policy": "automatic",
    "overlays_enabled": True,
    "overlay_ttl_s": 6.0,
    "voice_enabled": True,
    "mute_replies": False,
    "mic_device_id": "",
    "speaker_device_id": "",
    "echo_guard": True,
    "live_primary": True,
    "track_a_direct": False,
    "deep_solve": False,
    "planner_model": PERMITTED_GEMINI_PLANNER_MODELS[0],
    "live_model": PERMITTED_GEMINI_LIVE_MODELS[0],
    "default_mode": "drive",
    "private_scope": False,
    "target_app": "",
    "auto_resume_on_idle": False,
    "autostart_on_login": False,
    "check_updates": True,
    "window_pos": None,
}

MAX_CHAT_HISTORY = 100
MAX_INSERT_TEXT_CHARS = 4000
VFS_ALLOWED_FILES = frozenset({"notes.md", "preferences.md", "workflows.md"})
VFS_MAX_BYTES = 16 * 1024
MAX_SKILLS_LIST = 50
_INSERT_STRIP_RE = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069\u200e-\u200f\u061c]")


# -------------------------------------------------------------------- settings
def settings_path() -> Path:
    """Return ``%APPDATA%\\Simmy\\settings.json`` (or XDG fallback on POSIX)."""
    return roaming_dir() / "settings.json"


def _as_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, (int, float)) and value in (0, 1):
        return bool(value)
    if isinstance(value, str):
        low = value.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    return default


def sanitize_settings(raw: dict[str, Any] | None) -> dict[str, Any]:
    """Enforce Gemini-only models, safe bounds, and zero secret keys."""
    out = copy.deepcopy(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out

    # Only copy known non-secret preference keys; API keys are never persisted here.
    for key in DEFAULT_SETTINGS:
        if key in raw:
            out[key] = raw[key]

    planner = str(out.get("planner_model") or "").strip()
    if planner not in PERMITTED_GEMINI_PLANNER_MODELS:
        planner = PERMITTED_GEMINI_PLANNER_MODELS[0]
    out["planner_model"] = planner

    live = str(out.get("live_model") or "").strip()
    if live not in PERMITTED_GEMINI_LIVE_MODELS:
        live = PERMITTED_GEMINI_LIVE_MODELS[0]
    out["live_model"] = live

    theme = str(out.get("theme") or "dark").strip().lower()
    out["theme"] = theme if theme in VALID_THEMES else "dark"

    # Simmy is a full-fledged direct desktop control assistant (Guide mode removed).
    out["default_mode"] = "drive"

    speed = str(out.get("action_speed") or "balanced").strip().lower()
    out["action_speed"] = speed if speed in VALID_ACTION_SPEEDS else "balanced"

    focus = str(out.get("focus_policy") or "automatic").strip().lower()
    out["focus_policy"] = focus if focus in VALID_FOCUS_POLICIES else "automatic"

    hotkey = str(out.get("hotkey") or "").strip()
    out["hotkey"] = hotkey if hotkey else "Ctrl+Shift+Space"

    try:
        ttl = float(out.get("overlay_ttl_s", 6.0))
        if not math.isfinite(ttl):
            ttl = 6.0
    except (TypeError, ValueError):
        ttl = 6.0
    out["overlay_ttl_s"] = max(1.5, min(30.0, ttl))

    instructions = out.get("custom_instructions")
    out["custom_instructions"] = str(instructions)[:1500] if isinstance(instructions, str) else ""

    target_app = out.get("target_app")
    out["target_app"] = str(target_app).strip()[:256] if isinstance(target_app, str) else ""

    for dkey in ("mic_device_id", "speaker_device_id"):
        dval = out.get(dkey)
        out[dkey] = str(dval).strip()[:256] if isinstance(dval, str) else ""

    for bkey in (
        "onboarding_complete",
        "overlays_enabled",
        "voice_enabled",
        "mute_replies",
        "echo_guard",
        "live_primary",
        "track_a_direct",
        "deep_solve",
        "private_scope",
        "auto_resume_on_idle",
        "autostart_on_login",
        "check_updates",
    ):
        out[bkey] = _as_bool(out.get(bkey), bool(DEFAULT_SETTINGS[bkey]))

    wpos = out.get("window_pos")
    if (
        isinstance(wpos, (list, tuple))
        and len(wpos) == 2
        and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in wpos)
    ):
        out["window_pos"] = [float(wpos[0]), float(wpos[1])]
    else:
        out["window_pos"] = None

    return out


def load_settings(path: Path | None = None) -> dict[str, Any]:
    """Load Simmy settings.json, stripping any UTF-8 BOM and sanitizing values."""
    target = path or settings_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return copy.deepcopy(DEFAULT_SETTINGS)
    clean = raw.lstrip("\ufeff").strip()
    if not clean:
        return copy.deepcopy(DEFAULT_SETTINGS)
    try:
        parsed = json.loads(clean)
    except (ValueError, TypeError):
        return copy.deepcopy(DEFAULT_SETTINGS)
    return sanitize_settings(parsed)


def save_settings(settings: dict[str, Any], path: Path | None = None) -> dict[str, Any]:
    """Sanitize and atomically persist settings.json without BOM or API keys."""
    clean = sanitize_settings(settings)
    target = path or settings_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(clean, indent=2) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return clean


# ------------------------------------------------------- chat history & safety
def chat_history_path() -> Path:
    """Return ``%APPDATA%\\Simmy\\chat_history.json`` (or XDG fallback on POSIX)."""
    return roaming_dir() / "chat_history.json"


def _sanitize_chat_entries(raw: Any) -> list[dict[str, Any]]:
    if not isinstance(raw, list):
        return []
    cleaned: list[dict[str, Any]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        raw_role = str(item.get("role") or "").strip().lower()
        if raw_role == "user":
            role = "user"
        elif raw_role in ("assistant", "agent"):
            role = "assistant"
        else:
            continue
        raw_text = item.get("text")
        if not isinstance(raw_text, str):
            continue
        text = redact(raw_text.strip())
        if not text:
            continue
        ts_val = item.get("ts")
        ts = (
            round(float(ts_val), 3)
            if isinstance(ts_val, (int, float)) and not isinstance(ts_val, bool) and math.isfinite(ts_val)
            else 0.0
        )
        cleaned.append({"role": role, "text": text, "ts": ts})
    if len(cleaned) > MAX_CHAT_HISTORY:
        cleaned = cleaned[-MAX_CHAT_HISTORY:]
    return cleaned


def load_chat_history(path: Path | None = None) -> list[dict[str, Any]]:
    """Load persisted redacted chat history (capped at 100 entries)."""
    target = path or chat_history_path()
    try:
        raw = target.read_text(encoding="utf-8")
    except OSError:
        return []
    clean = raw.lstrip("\ufeff").strip()
    if not clean:
        return []
    try:
        parsed = json.loads(clean)
    except (ValueError, TypeError):
        return []
    return _sanitize_chat_entries(parsed)


def save_chat_history(entries: list[dict[str, Any]], path: Path | None = None) -> list[dict[str, Any]]:
    """Redact, cap at 100 entries, and atomically persist ``chat_history.json``."""
    clean = _sanitize_chat_entries(entries)
    target = path or chat_history_path()
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(clean, indent=2, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(dir=str(target.parent), prefix=target.name + ".", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(payload)
        os.replace(tmp_path, target)
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    return clean


def sanitize_insert_text(text: str) -> str:
    """Strip C0/C1 control chars and Unicode BiDi overrides, capped at 4000 chars."""
    if not isinstance(text, str):
        return ""
    normalized = text.replace("\r\n", "\n").replace("\r", "\n")
    cleaned = _INSERT_STRIP_RE.sub("", normalized)
    return cleaned[:MAX_INSERT_TEXT_CHARS]


def resolve_jailed_vfs_path(filename: str, base_dir: Path | None = None) -> tuple[Path | None, str | None]:
    """Strictly jail a VFS filename to allowlisted Markdown files inside ``vfs_dir()``."""
    if not isinstance(filename, str):
        return None, "Invalid VFS filename."
    raw = filename.strip()
    if not raw or "\x00" in raw or "/" in raw or "\\" in raw or ".." in raw:
        return None, "Path traversal or separator rejected."
    if raw not in VFS_ALLOWED_FILES:
        return None, f"Filename {raw!r} is not in allowlist ({', '.join(sorted(VFS_ALLOWED_FILES))})."

    root = base_dir if base_dir is not None else vfs_dir()
    if _is_link_or_junction(root):
        return None, "Refused: VFS root directory is a symlink or junction."
    target = root / raw
    if _is_link_or_junction(target):
        return None, "Refused: VFS target file is a symlink or junction."
    try:
        resolved_root = root.resolve(strict=False)
        resolved_target = target.resolve(strict=False)
        if resolved_target.parent != resolved_root or not resolved_target.is_relative_to(resolved_root):
            return None, "Refused: path escapes VFS directory."
    except OSError as exc:
        return None, f"Invalid VFS path: {exc}"
    return target, None


def validate_external_https_url(url: str) -> str | None:
    """Strictly allowlist ``https://`` URLs without credentials or control chars."""
    if not isinstance(url, str):
        return None
    cleaned = url.strip()
    if not cleaned or len(cleaned) > 2048 or any(ord(ch) < 32 or ch.isspace() for ch in cleaned):
        return None
    try:
        parts = urlsplit(cleaned)
        _ = parts.port
    except ValueError:
        return None
    if (parts.scheme or "").lower() != "https":
        return None
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        return None
    if not (parts.hostname or "").strip():
        return None
    return cleaned


def open_external_https_url(url: str) -> bool:
    """Open a strictly validated ``https://`` URL in the user's browser on Windows."""
    clean = validate_external_https_url(url)
    if clean is None or sys.platform != "win32":
        return False
    try:
        os.startfile(clean)  # type: ignore[attr-defined]
        return True
    except OSError as exc:
        log.warning("Could not open external URL: %s", exc)
        return False


# --------------------------------------------------------------- API key / env
def load_gemini_api_key() -> str | None:
    """Resolve GEMINI_API_KEY via process env, DPAPI Credential Manager, or legacy migration.

    Never writes the key to settings.json and never logs its value.
    """
    return resolve_gemini_api_key()


def has_gemini_api_key() -> bool:
    return bool(load_gemini_api_key())


def save_gemini_api_key_user_env(api_key: str) -> bool:
    """Persist GEMINI_API_KEY into process env + DPAPI Windows Credential Manager.

    Kept under the historic function name for backwards compatibility. Never
    writes plaintext registry values or ``settings.json``.
    """
    return save_gemini_api_key(api_key)


async def test_gemini_api_key(
    api_key: str,
    *,
    transport: Any | None = None,
) -> dict[str, Any]:
    """Validate a Gemini API key via zero-token ``GET /v1beta/models?pageSize=1``.

    Sends the key exclusively in the ``x-goog-api-key`` HTTP header (never a
    URL query parameter) and never includes the raw key in return values or logs.
    """
    cleaned = (api_key or "").strip()
    if not cleaned or not cleaned.isascii() or any(ch.isspace() for ch in cleaned) or len(cleaned) < 20:
        return {
            "ok": False,
            "status": "format_error",
            "message": "Invalid API key format (expected at least 20 ASCII characters with no spaces).",
        }

    import httpx

    client_kwargs: dict[str, Any] = {"timeout": 4.0}
    if transport is not None:
        client_kwargs["transport"] = transport

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(
                GEMINI_MODELS_CHECK_URL,
                headers={"x-goog-api-key": cleaned},
            )
    except (httpx.TimeoutException, httpx.ConnectError, httpx.NetworkError, OSError):
        return {
            "ok": False,
            "status": "offline",
            "message": "Could not reach Google Gemini API (offline or timed out).",
        }
    except Exception as exc:
        log.warning("Gemini API key check error: %s", redact(str(exc), (cleaned,)))
        return {
            "ok": False,
            "status": "offline",
            "message": "Could not verify API key right now.",
        }

    code = int(resp.status_code)
    if 200 <= code < 300:
        return {
            "ok": True,
            "status": "valid",
            "message": "Gemini API key verified.",
        }
    if code in (400, 401, 403):
        return {
            "ok": False,
            "status": "invalid",
            "message": "Google rejected this API key. Check that it is an active Gemini API key.",
        }
    if code == 429:
        return {
            "ok": True,
            "status": "rate_limited",
            "message": "API key recognized (Free Tier currently rate-limited).",
        }
    return {
        "ok": False,
        "status": "offline",
        "message": f"Gemini API returned HTTP {code}; please try again shortly.",
    }


test_gemini_api_key.__test__ = False  # type: ignore[attr-defined]


def open_api_key_page() -> bool:
    """Open the strictly allowlisted Google AI Studio API key page."""
    if sys.platform != "win32":
        return False
    try:
        os.startfile(GEMINI_API_KEY_PAGE_URL)  # type: ignore[attr-defined]
        return True
    except OSError as exc:
        log.warning("Could not open Google AI Studio API key page: %s", exc)
        return False


def update_autostart_registry(enabled: bool) -> None:
    """Register or remove Simmy autostart via signed pythonw.exe in HKCU Run."""
    if sys.platform != "win32":
        return
    try:
        import winreg  # type: ignore[import-not-found]

        key_path = r"Software\Microsoft\Windows\CurrentVersion\Run"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key_path, 0, winreg.KEY_SET_VALUE) as k:
            if enabled:
                exe = Path(sys.executable)
                pythonw = exe.with_name("pythonw.exe")
                launcher = pythonw if pythonw.is_file() else exe
                cmd = f'"{launcher}" -I -B -m simmy.win_host --minimized'
                winreg.SetValueEx(k, "Simmy", 0, winreg.REG_SZ, cmd)
            else:
                with contextlib.suppress(FileNotFoundError):
                    winreg.DeleteValue(k, "Simmy")
    except Exception as exc:
        log.warning("Could not update autostart registry: %s", exc)


# ----------------------------------------------------------- browser & assets
def find_signed_browser() -> Path | None:
    """Find Microsoft-signed msedge.exe first, falling back to Google-signed chrome.exe."""
    pf_x86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
    pf = os.environ.get("ProgramFiles", r"C:\Program Files")
    local_app = os.environ.get("LOCALAPPDATA", "")

    candidates: list[Path] = [
        Path(pf_x86) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
        Path(pf) / "Microsoft" / "Edge" / "Application" / "msedge.exe",
    ]
    if local_app:
        candidates.append(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe")

    for p in candidates:
        if p.is_file():
            return p

    edge_on_path = shutil.which("msedge") or shutil.which("msedge.exe")
    if edge_on_path and Path(edge_on_path).is_file():
        return Path(edge_on_path)

    chrome_candidates: list[Path] = [
        Path(pf) / "Google" / "Chrome" / "Application" / "chrome.exe",
        Path(pf_x86) / "Google" / "Chrome" / "Application" / "chrome.exe",
    ]
    if local_app:
        chrome_candidates.append(Path(local_app) / "Google" / "Chrome" / "Application" / "chrome.exe")

    for p in chrome_candidates:
        if p.is_file():
            return p

    chrome_on_path = shutil.which("chrome") or shutil.which("chrome.exe")
    if chrome_on_path and Path(chrome_on_path).is_file():
        return Path(chrome_on_path)
    return None


def find_simmy_icon() -> Path | None:
    """Locate simmy.ico in install root or repository assets."""
    here = Path(__file__).resolve()
    exe_dir = Path(sys.executable).resolve().parent
    candidates = [
        exe_dir.parent.parent / "simmy.ico",  # MSI: [INSTALLFOLDER]\simmy.ico
        exe_dir / "simmy.ico",
        here.parent.parent.parent / "assets" / "simmy.ico",  # repo root
        here.parent.parent.parent / "clients" / "desktop" / "resources" / "simmy.ico",
        Path.cwd() / "simmy.ico",
        Path.cwd() / "assets" / "simmy.ico",
    ]
    for p in candidates:
        if p.is_file():
            return p
    return None


def ui_profile_dir() -> Path:
    return local_dir() / "ui-profile"


def _pick_available_port(preferred: int = DEFAULT_PORT) -> int:
    """Probe loopback TCP ports on 127.0.0.1 starting at ``preferred``.

    Tries ``preferred``, then ``preferred + 1`` .. ``preferred + 10``,
    falling back to an OS-assigned ephemeral port (0) if all are occupied.
    """
    base = int(preferred) if int(preferred) > 0 else DEFAULT_PORT
    candidates = [base + offset for offset in range(11) if 1 <= base + offset <= 65535]
    candidates.append(0)
    for candidate in candidates:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            if sys.platform == "win32" and hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
                with contextlib.suppress(OSError):
                    sock.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                sock.bind(("127.0.0.1", candidate))
                return int(sock.getsockname()[1])
            except OSError:
                continue
    return base


def _scrub_browser_env(env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a copy of ``env`` stripped of secret-bearing environment variables."""
    source = os.environ if env is None else env
    extra_upper = {name.upper() for name in redact_mod._secret_env_names()}
    return {
        k: v for k, v in source.items() if not k.upper().endswith(_SECRET_ENV_SUFFIXES) and k.upper() not in extra_upper
    }


# ----------------------------------------------------------- status & cooldown
def _extract_first_quoted_or_arg(rest: str) -> str | None:
    rest = rest.strip()
    if not rest:
        return None
    if rest.startswith('"'):
        after = rest[1:]
        end = after.find('"')
        if end != -1:
            val = after[:end].strip()
            if val:
                return val
    parts = rest.split()
    return parts[0] if parts else None


def describe_action_line(line: str) -> str:
    """Human-readable live action pill text for a Protocol v1 command line."""
    trimmed = line.strip()
    if not trimmed:
        return "Working…"
    parts = trimmed.split(None, 1)
    verb = parts[0].lower()
    rest = parts[1].strip() if len(parts) > 1 else ""

    if verb == "ink" and rest:
        inner = rest.split(None, 1)
        verb = inner[0].lower()
        rest = inner[1].strip() if len(inner) > 1 else ""

    if verb == "open":
        name = _extract_first_quoted_or_arg(rest)
        return f"Opening {name}…" if name else "Opening app…"
    if verb == "close":
        name = _extract_first_quoted_or_arg(rest)
        return f"Closing {name}…" if name else "Closing app…"
    if verb == "url":
        return "Opening link in browser…"
    if verb == "focus_win":
        name = _extract_first_quoted_or_arg(rest)
        return f"Switching to {name}…" if name else "Switching window…"
    if verb == "arrange":
        layout = None
        if rest.startswith('"'):
            after = rest[1:]
            end = after.find('"')
            if end != -1:
                tail = after[end + 1 :].split()
                if tail:
                    layout = tail[0]
        else:
            toks = rest.split()
            if len(toks) >= 2:
                layout = toks[1]
            elif toks:
                layout = toks[0]
        return f"Snapping window ({layout})…" if layout else "Snapping window…"
    if verb == "media":
        toks = rest.split()
        return f"Media control ({toks[0]})…" if toks else "Media control…"
    if verb in ("drag", "drag_path"):
        return "Dragging…"
    if verb in ("click", "double"):
        return "Clicking…"
    if verb == "press":
        return "Clicking…" if rest.startswith("#") else "Pressing shortcut…"
    if verb == "type":
        return "Typing…"
    if verb == "scroll":
        return "Scrolling…"
    if verb in (
        "box",
        "highlight",
        "circle",
        "ellipse",
        "line",
        "arrow",
        "stroke",
        "step",
        "label",
        "card",
        "text",
        "pen",
        "marker",
        "answer",
        "point",
    ):
        return "Drawing overlay…"
    return "Working…"


_RETRY_SPLIT_RE = re.compile(r'[\s:,;"\'()\[\]{}]+')


def parse_retry_seconds(message: str) -> int:
    """Parse Gemini 429 / retryDelay / Retry-After seconds from an error message."""
    default_secs = 15
    tokens = [t for t in _RETRY_SPLIT_RE.split(message or "") if t]

    for i, raw in enumerate(tokens):
        tok = re.sub(r"^[^A-Za-z0-9.]+|[^A-Za-z0-9.]+$", "", raw)
        if not tok:
            continue
        lower = tok.rstrip(".").lower()

        for suffix in ("seconds", "second", "secs", "sec", "s"):
            if lower.endswith(suffix):
                num_str = lower[: -len(suffix)].rstrip(".")
                if num_str and all(ch.isdigit() or ch == "." for ch in num_str):
                    try:
                        val = float(num_str)
                        if math.isfinite(val) and val >= 0.1:
                            return max(1, min(300, math.ceil(val)))
                    except ValueError:
                        pass

        num_tok = lower.rstrip(".")
        if num_tok and all(ch.isdigit() or ch == "." for ch in num_tok):
            try:
                val = float(num_tok)
            except ValueError:
                continue
            if not (math.isfinite(val) and val >= 0.1):
                continue
            next_is_sec = False
            if i + 1 < len(tokens):
                nxt = re.sub(r"^[^A-Za-z0-9]+|[^A-Za-z0-9]+$", "", tokens[i + 1]).lower()
                next_is_sec = nxt in ("s", "sec", "secs", "second", "seconds")
            prev_is_retry = False
            if i > 0:
                prv = re.sub(r"^[^A-Za-z0-9_-]+|[^A-Za-z0-9_-]+$", "", tokens[i - 1]).lower()
                prev_is_retry = prv in ("retry-after", "retry_after", "retrydelay", "retry_delay")
            if next_is_sec or prev_is_retry:
                return max(1, min(300, math.ceil(val)))

    return default_secs


def detect_rate_limit_cooldown(code: str, message: str) -> tuple[int, str] | None:
    """Return ``(seconds, reason)`` if an error represents a Gemini rate limit."""
    lower_msg = (message or "").lower()
    is_rl = (
        (code or "").lower() == "rate_limit"
        or "429" in (message or "")
        or "resource_exhausted" in lower_msg
        or "free tier quota" in lower_msg
    )
    if not is_rl:
        return None
    secs = parse_retry_seconds(message or "")
    reason = (message or "").strip() or "Gemini rate limit reached"
    return secs, reason


# --------------------------------------------------------------- helper calls
def _display_tuple(disp: Any) -> tuple[int, int, int, int, float]:
    """Normalize get_primary_display() return value into (x, y, width, height, scale)."""
    if disp is None:
        return (0, 0, 1920, 1080, 1.0)
    if isinstance(disp, dict):
        origin = disp.get("origin")
        ox = int(origin[0]) if isinstance(origin, (list, tuple)) and len(origin) >= 2 else 0
        oy = int(origin[1]) if isinstance(origin, (list, tuple)) and len(origin) >= 2 else 0
        return (
            int(disp.get("x", ox)),
            int(disp.get("y", oy)),
            int(disp.get("width", disp.get("w", disp.get("width_pt", 1920)))),
            int(disp.get("height", disp.get("h", disp.get("height_pt", 1080)))),
            float(disp.get("scale", 1.0)),
        )
    if isinstance(disp, (tuple, list)) and len(disp) >= 4:
        scale = float(disp[4]) if len(disp) >= 5 else 1.0
        return (int(disp[0]), int(disp[1]), int(disp[2]), int(disp[3]), scale)
    return (
        int(getattr(disp, "x", 0)),
        int(getattr(disp, "y", 0)),
        int(getattr(disp, "width", getattr(disp, "w", getattr(disp, "width_pt", 1920)))),
        int(getattr(disp, "height", getattr(disp, "h", getattr(disp, "height_pt", 1080)))),
        float(getattr(disp, "scale", 1.0)),
    )


def _parse_audio_info(native_mod: Any) -> str:
    if native_mod is None or not hasattr(native_mod, "audio_device_counts"):
        return "Audio unavailable"
    try:
        res = native_mod.audio_device_counts()
        if isinstance(res, str):
            return res
        if isinstance(res, dict):
            ins = int(res.get("inputs", res.get("mics", 0)))
            outs = int(res.get("outputs", res.get("speakers", 0)))
            return f"{ins} mic, {outs} speaker"
        if isinstance(res, (tuple, list)) and len(res) >= 2:
            ins, outs = int(res[0]), int(res[1])
            return f"{ins} mic{'s' if ins != 1 else ''}, {outs} speaker{'s' if outs != 1 else ''}"
    except Exception as exc:
        return f"Audio check failed ({exc})"
    return "Audio ready"


def _build_brain_config(settings: dict[str, Any]) -> Config:
    """Build a strictly Gemini-only brain Config from sanitized settings."""
    clean = sanitize_settings(settings)
    cfg = Config()
    cfg.gemini_only = True
    cfg.decider = "local"
    provider_model = "gemini-3.8-flash" if clean["deep_solve"] else clean["planner_model"]
    cfg.provider = f"gemini:{provider_model}"
    cfg.live_provider = f"gemini-live:{clean['live_model']}"
    cfg.grounder = f"gemini:{clean['planner_model']}"
    cfg.stt = f"gemini:{clean['planner_model']}"
    return cfg


# ----------------------------------------------------------- Simmy Glass Host
class SimmyHost:
    """Coordinates in-process brain, native Windows backends, WebView2/Pill UI, and optional /ui/ws."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_PORT,
        settings: dict[str, Any] | None = None,
        initial_panel: str | None = None,
        minimized: bool = False,
        settings_file: Path | None = None,
        chat_history_file: Path | None = None,
        native_mod: Any = None,
        server_mode: bool = False,
        edge_fallback: bool = False,
    ) -> None:
        self.port = int(port)
        self.settings_file = settings_file
        self.settings = sanitize_settings(settings) if settings is not None else load_settings(settings_file)
        self.minimized = minimized
        self.native = native_mod
        self.server_mode = bool(server_mode)
        self.edge_fallback = bool(edge_fallback)

        if initial_panel in VALID_PANELS:
            self.panel = initial_panel
        elif not self.settings.get("onboarding_complete", False) and not has_gemini_api_key():
            self.panel = "onboarding"
        else:
            self.panel = "compact"

        self.cfg = _build_brain_config(self.settings)
        # Wave 3 shared superpowers state wired into Hub -> Session -> LiveAgent
        self.clipboard_history = SmartClipboardHistory()
        self.undo_stack = UndoStack()
        self.vfs_store = VFSMemoryStore()
        self.skill_engine = CompiledSkillEngine()
        self.timer_manager = TimerManager()
        self.selection_router = SelectionActionRouter()
        self.cua_executor = CuaExecutor()
        self.quota_tracker = QuotaTracker(
            path=(settings_file.parent / "quota_usage.json") if settings_file is not None else None
        )
        self.dictation = DictationController()
        self._dictation_lock: asyncio.Lock = asyncio.Lock()
        self._dictation_active: bool = False
        self._dictation_started_mic: bool = False
        self._dictation_polish_fn: Any = None
        self._last_insert_result: dict[str, Any] | None = None
        self._selection_atomic_capture_fn: Any = None
        self.install_channel = detect_install_channel()
        self.update_state = UpdateStateStore(
            path=(settings_file.parent / "update_state.json") if settings_file is not None else None
        )
        self.update_checker = UpdateChecker(
            current_version=SIMMY_VERSION,
            channel_info=self.install_channel,
            state_store=self.update_state,
        )
        self._update_lock: asyncio.Lock = asyncio.Lock()
        self._update_http_client: Any = None
        self._update_download_fn: Any = None
        self._update_handoff_fn: Any = None
        self._update_handoff_launched: bool = False
        self._last_update_info: dict[str, Any] = self._initial_update_payload()
        self.slash_router = SlashCommandRouter(
            clipboard_history=self.clipboard_history,
            undo_stack=self.undo_stack,
            skill_engine=self.skill_engine,
            timers=self.timer_manager,
        )
        self.hub = Hub(self.cfg, undo_stack=self.undo_stack, vfs_store=self.vfs_store)
        self._window_nonce: str = secrets.token_hex(16)
        self._app: Any = None

        # Runtime state
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_event = asyncio.Event()
        self.ui_clients: set[Any] = set()
        self.ui_host: Any = None
        self.ui_transport_mode: str = "headless"
        self._webview2_crashes: int = 0
        self.brain_ws: Any = None
        self._brain_transport_mode: str = "in_process"
        self.brain_ready = False
        self.state = "idle"
        self.mic_on = False
        self.live_on = False
        self.live_error: str | None = None
        self._live_error_at: float = 0.0
        self.action_status = ""
        self.mic_level = 0.0
        self.task_active = False
        self.paused = False
        self.pending_text_after_live: str | None = None
        self.pending_confirms: dict[str, asyncio.Future[bool]] = {}
        self.negation_lock = NegationLock()
        self._last_route: Any = None
        self._last_frame_jpeg: bytes = b""
        self._pending_snip_jpeg: bytes = b""
        self._track_a_history: list[dict[str, Any]] = []
        self._suppress_live_stop_idle: bool = False
        self._stale_frame_refreshes: int = 0
        self._last_uia_summary: str = ""
        self._last_uia_elements: list[dict[str, Any]] = []
        self._chat_history_file: Path | None = (
            chat_history_file
            if chat_history_file is not None
            else ((settings_file.parent / "chat_history.json") if settings_file is not None else None)
        )
        self.chat_history: list[dict[str, Any]] = load_chat_history(self._chat_history_file)
        self._selection_track_a_fn: Any = None
        self._skill_self_heal_fn: Any = None
        self._skill_confirm_fn: Any = None

        # Media / capture / echo guard / backchannel state
        self._epoch = time.monotonic()
        self._frame_seq = 0
        self._audio_seq = 0
        self._last_frame_at = 0.0
        self._last_activity_at = time.monotonic()
        self._last_frame_size: tuple[int, int] = (1920, 1080)
        self._last_display_rect: tuple[int, int, int, int] = (0, 0, 1920, 1080)
        self._last_voice_out_at = 0.0
        self._speaker_guard_until = 0.0
        self._barge_in_streak = 0
        self._last_mic_ui_push = 0.0
        self._user_speech_started_at = 0.0
        self._last_mic_voiced_at = 0.0
        self._mic_sample_rate: int = 24000
        self._mic_noise_floor: float = 0.0025
        self._mic_pre_roll: collections.deque[bytes] = collections.deque(maxlen=12)
        self._soft_ducked_at: float = 0.0
        self._drop_audio_until: float = 0.0
        self._speaker_open_failed_at: float = 0.0
        self._last_own_input_at = 0.0
        self._last_takeover_at = 0.0
        self._mic_queue: queue.SimpleQueue[bytes] = queue.SimpleQueue()
        self.backchannel_filter: BackchannelFilter = BackchannelFilter()

        # Native handles (Windows only)
        self.capture: Any = None
        self.input_driver: Any = None
        self.overlay: Any = None
        self.mic: Any = None
        self.speaker: Any = None
        self.full_duplex_audio: Any = None
        self.volume_ducker: Any = None
        self.takeover_hook: Any = None
        self.tray: Any = None
        self.esc_hook: Any = None
        self.guard: Any = None
        self.browser_proc: subprocess.Popen[Any] | None = None
        self.ui_hwnd: int = 0
        self._ui_owns_pid: bool = False
        self.prev_foreground_hwnd: int = 0
        self.own_pids: set[int] = {os.getpid()}
        self._display = (0, 0, 1920, 1080, 1.0)
        self._overlay_count = 0
        self._is_maximized = False
        self._pre_max_rect: tuple[int, int, int, int] | None = None
        self._chrome_h = 33
        self._chrome_w = 0

    @property
    def app(self) -> Any:
        """Lazily build the Starlette ASGI app only when explicitly accessed."""
        if self._app is None:
            from .server import create_app as _create_app

            self._app = _create_app(self.cfg, hub=self.hub, ui_ws_handler=self.handle_ui_ws)
            self._app.state.ui_ws_token = self._window_nonce
        return self._app

    @app.setter
    def app(self, value: Any) -> None:
        self._app = value

    @property
    def audio_engine(self) -> Any:
        """Alias for ``self.full_duplex_audio`` used by audio scaling and AEC hooks."""
        return self.full_duplex_audio

    @audio_engine.setter
    def audio_engine(self, value: Any) -> None:
        self.full_duplex_audio = value

    # ----------------------------------------------------------- init / state
    def _initial_update_payload(self) -> dict[str, Any]:
        ch = self.install_channel
        if ch.store_managed or ch.channel == "msix":
            return {
                "status": "store_managed",
                "current_version": SIMMY_VERSION,
                "channel": ch.channel,
                "channel_info": ch.to_dict(),
                "message": "Updates are managed automatically by Microsoft Store.",
            }
        if ch.channel == "source":
            return {
                "status": "dev_source",
                "current_version": SIMMY_VERSION,
                "channel": ch.channel,
                "channel_info": ch.to_dict(),
                "message": "Running from a local source checkout.",
            }
        return {
            "status": "up_to_date",
            "current_version": SIMMY_VERSION,
            "channel": ch.channel,
            "channel_info": ch.to_dict(),
            "message": f"Simmy v{SIMMY_VERSION} installed.",
        }

    def init_payload(self) -> dict[str, Any]:
        has_key = has_gemini_api_key()
        key_hint = mask_api_key(load_gemini_api_key()) if has_key else ""
        return {
            "type": "init",
            "version": SIMMY_VERSION,
            "settings": copy.deepcopy(self.settings),
            "has_key": has_key,
            "key_hint": key_hint,
            "audio_info": _parse_audio_info(self.native),
            "hotkey": self.settings["hotkey"],
            "brain_ready": self.brain_ready,
            "panel": self.panel,
            "chat_history": copy.deepcopy(self.chat_history[-50:]),
            "models": {
                "live": list(PERMITTED_GEMINI_LIVE_MODELS),
                "planner": list(PERMITTED_GEMINI_PLANNER_MODELS),
            },
            "quota": self.quota_tracker.summary(),
            "dictating": bool(self.dictation.is_recording),
            "update": copy.deepcopy(self._last_update_info),
        }

    def append_chat_history(self, role: str, text: str) -> dict[str, Any] | None:
        """Redact, append, cap at 100 entries, and atomically persist chat history."""
        norm_role = "user" if str(role or "").strip().lower() == "user" else "assistant"
        clean_text = redact(str(text or "").strip())
        if not clean_text:
            return None
        if (
            self.chat_history
            and self.chat_history[-1].get("role") == norm_role
            and self.chat_history[-1].get("text") == clean_text
        ):
            return self.chat_history[-1]
        entry = {"role": norm_role, "text": clean_text, "ts": round(time.time(), 3)}
        self.chat_history.append(entry)
        if len(self.chat_history) > MAX_CHAT_HISTORY:
            del self.chat_history[:-MAX_CHAT_HISTORY]
        with contextlib.suppress(OSError):
            save_chat_history(self.chat_history, self._chat_history_file)
        return entry

    def state_payload(self) -> dict[str, Any]:
        return {
            "type": "state",
            "state": self.state,
            "mic_on": self.mic_on,
            "live_on": self.live_on,
            "action_status": self.action_status,
            "mic_level": round(float(self.mic_level), 4),
        }

    async def broadcast_ui(self, payload: dict[str, Any]) -> None:
        if self.ui_host is not None and hasattr(self.ui_host, "post_json"):
            with contextlib.suppress(Exception):
                self.ui_host.post_json(payload)
        if not self.ui_clients:
            return
        text = json.dumps(payload, allow_nan=False)
        dead = []
        for ws in list(self.ui_clients):
            try:
                await ws.send_text(text)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.ui_clients.discard(ws)

    async def emit_state(
        self,
        state: str | None = None,
        *,
        action_status: str | None = None,
        mic_level: float | None = None,
    ) -> None:
        if state is not None:
            self.state = state
            if self.overlay is not None and hasattr(self.overlay, "set_mood"):
                with contextlib.suppress(Exception):
                    self.overlay.set_mood(state)
        if action_status is not None:
            self.action_status = action_status
        if mic_level is not None:
            self.mic_level = max(0.0, min(1.0, float(mic_level)))
        await self.broadcast_ui(self.state_payload())

    async def emit_log(self, line: str) -> None:
        clean = redact(str(line))
        log.info("%s", clean)
        await self.broadcast_ui({"type": "log", "line": clean})

    async def emit_overlay_count(self) -> None:
        count = self._query_overlay_count()
        self._overlay_count = count
        await self.broadcast_ui({"type": "overlay_count", "count": count})

    def _query_overlay_count(self) -> int:
        if self.overlay is None:
            return 0
        for attr in ("active_count", "count", "item_count"):
            val = getattr(self.overlay, attr, None)
            if callable(val):
                with contextlib.suppress(Exception):
                    return int(val())
            elif isinstance(val, int):
                return val
        return self._overlay_count

    # ------------------------------------------------------------ /ui/ws loop
    async def handle_ui_ws(self, ws: Any) -> None:
        await ws.accept()
        self.ui_clients.add(ws)
        try:
            await ws.send_text(json.dumps(self.init_payload(), allow_nan=False))
            await ws.send_text(json.dumps(self.state_payload(), allow_nan=False))
            await ws.send_text(json.dumps({"type": "overlay_count", "count": self._overlay_count}))
            while True:
                raw = await ws.receive_text()
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(msg, dict):
                    await self.handle_ui_message(msg)
        except Exception:
            pass
        finally:
            self.ui_clients.discard(ws)

    async def handle_ui_message(self, msg: dict[str, Any]) -> None:
        kind = str(msg.get("type") or "").strip()
        if not kind:
            return

        if kind == "ui_ready":
            await self.broadcast_ui(self.init_payload())
            await self.broadcast_ui(self.state_payload())
            await self.broadcast_ui({"type": "overlay_count", "count": self._overlay_count})
        elif kind == "submit_text":
            text = str(msg.get("text") or "").strip()
            if text:
                await self._handle_submit_text(text, use_snip=bool(msg.get("use_snip", False)))
        elif kind == "toggle_mic":
            await self._handle_toggle_mic()
        elif kind == "stop":
            await self._handle_stop(scope="user-input")
        elif kind == "resume":
            await self._handle_resume()
        elif kind == "clear_overlays":
            await self._handle_clear_overlays()
        elif kind == "test_overlay":
            await self._handle_test_overlay()
        elif kind == "confirm_reply":
            cid = str(msg.get("confirm_id") or "")
            approved = bool(msg.get("approved", False))
            fut = self.pending_confirms.get(cid)
            if fut is not None and not fut.done():
                fut.set_result(approved)
        elif kind == "complete_onboarding":
            await self._handle_complete_onboarding(msg)
        elif kind == "update_settings":
            await self._handle_update_settings(msg)
        elif kind == "resize":
            w = int(msg.get("width", msg.get("w", 640)))
            h = int(msg.get("height", msg.get("h", 62)))
            ch = msg.get("chrome_h")
            cw = msg.get("chrome_w")
            if isinstance(ch, (int, float)) and 0 < int(ch) <= 80:
                self._chrome_h = int(ch)
            if isinstance(cw, (int, float)) and 0 <= int(cw) <= 40:
                self._chrome_w = int(cw)
            self._resize_ui_window(w, h)
        elif kind == "set_panel":
            p = str(msg.get("panel") or "").strip().lower()
            if p in VALID_PANELS:
                self.panel = p
        elif kind == "drag_start":
            self._begin_ui_drag()
        elif kind == "move_by":
            dx = int(msg.get("dx", 0) or 0)
            dy = int(msg.get("dy", 0) or 0)
            if (dx or dy) and self.ui_hwnd and self.native is not None and hasattr(self.native, "move_window_by"):
                with contextlib.suppress(Exception):
                    self.native.move_window_by(self.ui_hwnd, dx, dy)
        elif kind == "minimize":
            if self.ui_host is not None:
                await self._hide_ui_window()
            elif self.ui_hwnd and self.native is not None and hasattr(self.native, "minimize_window"):
                with contextlib.suppress(Exception):
                    self.native.minimize_window(self.ui_hwnd)
        elif kind == "toggle_maximize":
            await self._handle_toggle_maximize()
        elif kind == "set_pinned":
            pinned = bool(msg.get("pinned", True))
            if self.ui_hwnd and self.native is not None and hasattr(self.native, "set_window_topmost"):
                with contextlib.suppress(Exception):
                    self.native.set_window_topmost(self.ui_hwnd, pinned)
        elif kind == "hide":
            await self._hide_ui_window()
        elif kind == "quit":
            self.request_shutdown()
        elif kind == "clear_memory":
            await self._handle_clear_memory()
        elif kind == "clear_chat":
            await self._handle_clear_chat()
        elif kind == "test_api_key":
            await self._handle_test_api_key(msg)
        elif kind == "delete_api_key":
            await self._handle_delete_api_key()
        elif kind == "open_api_key_page":
            await self._handle_open_api_key_page()
        elif kind == "insert_at_cursor":
            await self._handle_insert_at_cursor(msg)
        elif kind == "region_snip":
            await self._handle_region_snip(msg)
        elif kind == "clear_snip":
            self._pending_snip_jpeg = b""
        elif kind == "list_audio_devices":
            await self._handle_list_audio_devices()
        elif kind == "vfs_read":
            await self._handle_vfs_read(msg)
        elif kind == "vfs_write":
            await self._handle_vfs_write(msg)
        elif kind == "list_skills":
            await self._handle_list_skills()
        elif kind == "save_window_pos":
            await self._handle_save_window_pos(msg)
        elif kind == "copy_text":
            await self._handle_copy_text(msg)
        elif kind == "open_external_url":
            await self._handle_open_external_url(msg)
        elif kind == "undo_last":
            await self._handle_undo_last()
        elif kind == "run_skill":
            await self._handle_run_skill(msg)
        elif kind == "selection_action":
            await self._handle_selection_action(msg)
        elif kind == "toggle_dictation":
            await self._handle_toggle_dictation(msg)
        elif kind == "cancel_dictation":
            await self._handle_cancel_dictation()
        elif kind == "quota_status":
            await self.broadcast_ui({"type": "quota", "quota": self.quota_tracker.summary()})
        elif kind == "check_updates":
            await self._handle_check_updates(manual=True)
        elif kind == "skip_update_version":
            await self._handle_skip_update_version(msg)
        elif kind == "install_update":
            await self._handle_install_update()

    async def _wait_for_brain(self, timeout_s: float = 5.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            if self.brain_ws is not None and self.brain_ready:
                return True
            await asyncio.sleep(0.05)
        return self.brain_ws is not None

    def _live_error_active(self) -> bool:
        """Return True while a recent Live error is still within cooldown."""
        if self.live_error is None:
            return False
        if self._live_error_at > 0.0 and (time.monotonic() - self._live_error_at) >= LIVE_ERROR_COOLDOWN_S:
            self.live_error = None
            self._live_error_at = 0.0
            return False
        return True

    @staticmethod
    def _split_app_label(app_label: str | None) -> tuple[str, str]:
        """Split a formatted `'app — title'` window label into `(app_name, title)`."""
        raw = str(app_label or "").strip()
        if not raw:
            return "", ""
        if " — " in raw:
            app_part, title_part = raw.split(" — ", 1)
            return app_part.strip(), title_part.strip()
        return raw, ""

    async def _capture_uia_summary(self) -> tuple[str, list[dict[str, Any]]]:
        """Capture foreground UIA elements + compact summary with clean `(app_name, title)`."""
        fw, fh = self._last_frame_size
        try:
            ax_fn = (
                getattr(self.native, "query_foreground_ax", None) if self.native is not None else query_foreground_ax
            )
            if not callable(ax_fn):
                return "", []
            app_label, elements = await asyncio.to_thread(
                ax_fn,
                fw,
                fh,
                self._last_display_rect,
                set(self.own_pids),
            )
            el_list = [e for e in elements if isinstance(e, dict)] if isinstance(elements, list) else []
            app_name, win_title = self._split_app_label(app_label)
            if not app_name and not win_title and not el_list:
                return "", []
            fg_hwnd = self._get_target_foreground_hwnd()
            ctx = extract_window_context(
                fg_hwnd,
                el_list,
                app_name=app_name,
                title=win_title,
            )
            summary = format_uia_summary(
                ctx,
                el_list,
                frame_w=fw,
                frame_h=fh,
            )
            self._last_uia_summary = summary
            self._last_uia_elements = el_list
            return summary, el_list
        except Exception as exc:
            log.debug("Track A UIA summary error: %s", exc)
            return "", []

    # ------------------------------------------------------- UI action handlers
    async def _handle_submit_text(self, text: str, *, use_snip: bool = False) -> None:
        self._last_activity_at = time.monotonic()
        instant_cmd = (
            self.slash_router.resolve_instant_command(text)
            if (self.slash_router is not None and not use_snip)
            else None
        )
        if instant_cmd is not None and self.slash_router is not None:
            self.append_chat_history("user", text)
            await self.broadcast_ui({"type": "transcript", "role": "user", "text": text, "final": True})
            res = await self.slash_router.dispatch(instant_cmd, host=self, undo_handlers=self._undo_handlers())
            reply = str((res or {}).get("reply") or "").strip()
            if reply:
                self.append_chat_history("assistant", reply)
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply, "final": True})
            return

        self.paused = False
        self._flush_speaker()
        self.negation_lock.update_from_turn(text, from_user=True)
        self.append_chat_history("user", text)
        await self.broadcast_ui({"type": "transcript", "role": "user", "text": text, "final": True})

        snip_jpeg = b""
        if use_snip and self._pending_snip_jpeg:
            snip_jpeg = self._pending_snip_jpeg
            self._pending_snip_jpeg = b""
            self._last_frame_jpeg = snip_jpeg

        decision = TrackRouter.decide(
            input_kind="text",
            mic_on=self.mic_on,
            live_voice_active=(self.live_on and self.mic_on),
            planner_model=self.settings["planner_model"],
            live_model=self.settings["live_model"],
        )
        self._last_route = decision

        if decision.track == "track_a" and self.settings.get("track_a_direct", False):
            if self.live_on and not self.mic_on and self.brain_ws is not None:
                self._suppress_live_stop_idle = True
                await self._send_brain("live.stop")
                self.live_on = False
            if self.settings.get("focus_policy") == "automatic":
                self._restore_external_focus()
            self.task_active = True
            await self.emit_state("thinking", action_status="")
            try:
                await self._run_track_a_turn(text)
            finally:
                self.task_active = False
                await self.emit_state("idle", action_status="")
            return

        brain_timeout = (
            0.05 if (decision.track == "track_a" and self.brain_ws is None and has_gemini_api_key()) else 5.0
        )
        brain_connected = await self._wait_for_brain(timeout_s=brain_timeout)
        if not brain_connected:
            if decision.track == "track_a" and has_gemini_api_key():
                if self.settings.get("focus_policy") == "automatic":
                    self._restore_external_focus()
                self.task_active = True
                await self.emit_state("thinking", action_status="")
                try:
                    await self._run_track_a_turn(text)
                finally:
                    self.task_active = False
                    await self.emit_state("idle", action_status="")
                return
            await self.emit_log("Brain session not connected yet — please try again.")
            return

        if self.settings.get("focus_policy") == "automatic":
            self._restore_external_focus()

        if snip_jpeg and self.brain_ws is not None:
            self._frame_seq += 1
            self._last_frame_at = time.monotonic()
            header = HEADER.pack(1, self._last_frame_at - self._epoch, self._frame_seq)
            await self.brain_ws.send(header + snip_jpeg)
            await self._send_brain("media.frame.meta", seq=self._frame_seq, display=1, scale=self._display[4])
        else:
            await self._capture_and_send_frame()

        if decision.track == "track_b":
            # Track B (Voice / Live Co-Pilot): only active when mic / live voice is on.
            if not self.live_on and not self._live_error_active() and has_gemini_api_key():
                self.pending_text_after_live = text
                await self._start_live(with_mic=self.mic_on)
                return
            self.task_active = True
            await self.emit_state("thinking", action_status="")
            await self._send_brain("input.text.append", text=text)
            return

        # Track A (Silent Text-First — default when mic is OFF):
        # NEVER start Live audio or hijack speakers for typed prompts.
        if self.live_on and not self.mic_on and self.brain_ws is not None:
            self._suppress_live_stop_idle = True
            await self._send_brain("live.stop")
            self.live_on = False

        uia_summary, _ = await self._capture_uia_summary()
        outbound_text = f"[Current screen]\n{uia_summary}\n\n{text}" if uia_summary else text

        self.task_active = True
        await self.emit_state("thinking", action_status="")
        await self._send_brain("input.text.append", text=outbound_text)

    @staticmethod
    def _match_uia_element_by_target(target: str, elements: list[dict[str, Any]]) -> dict[str, Any] | None:
        raw = (target or "").strip()
        if not raw or not elements:
            return None
        if raw.startswith("#") and raw[1:].isdigit():
            idx = int(raw[1:]) - 1
            if 0 <= idx < len(elements):
                return elements[idx]
        low = raw.lower()
        for el in elements:
            for k in ("title", "label", "name", "id"):
                val = str(el.get(k) or "").strip().lower()
                if val and val == low:
                    return el
        for el in elements:
            hay = " ".join(str(el.get(k) or "") for k in ("title", "label", "name", "id")).lower()
            if low in hay:
                return el
        return None

    async def _execute_track_a_tool_call(
        self,
        tc: dict[str, Any],
        *,
        uia_elements: list[dict[str, Any]] = (),
    ) -> tuple[bool, str, bool]:
        """Dispatch a Track A tool call cleanly through the host command/tool pipeline (ZERO audio)."""
        name = str(tc.get("name") or "").strip()
        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
        if not name:
            return False, "empty tool call name", False

        if self.negation_lock.locked:
            blocked = self.negation_lock.check_action(name, args)
            if blocked:
                await self.emit_log(f"Track A tool blocked (NegationLock): {blocked}")
                return False, blocked, False

        fw, fh = self._last_frame_size
        did_mutate = False

        if name == "done":
            reply = str(args.get("answer") or args.get("summary") or "").strip()
            if reply:
                contradiction = check_answer_contradiction(reply)
                if contradiction:
                    log.warning("Track A done contradiction: %s", contradiction)
                    await self.emit_log(f"Consistency warning: {contradiction}")
                self.append_chat_history("assistant", reply)
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply, "final": True})
            return True, "", False

        if name == "say":
            reply = str(args.get("text") or "").strip()
            if reply:
                contradiction = check_answer_contradiction(reply)
                if contradiction:
                    log.warning("Track A say contradiction: %s", contradiction)
                    await self.emit_log(f"Consistency warning: {contradiction}")
                self.append_chat_history("assistant", reply)
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply, "final": True})
            return True, "", False

        lines_to_run: list[str] = []
        if name == "act":
            raw_lines = args.get("lines")
            if isinstance(raw_lines, str):
                lines_to_run.extend(ln.strip() for ln in raw_lines.splitlines() if ln.strip())
            elif isinstance(raw_lines, list):
                lines_to_run.extend(str(ln).strip() for ln in raw_lines if isinstance(ln, str) and ln.strip())
            steps = args.get("steps")
            if isinstance(steps, list):
                for step in steps[:6]:
                    if not isinstance(step, dict):
                        continue
                    op = str(step.get("op") or "").strip().lower()
                    if op in ("click", "double", "right_click"):
                        tgt = str(step.get("target") or "").strip()
                        matched = self._match_uia_element_by_target(tgt, list(uia_elements))
                        if self.negation_lock.locked:
                            blk = self.negation_lock.check_action("click_element", step, target_element=matched)
                            if blk:
                                await self.emit_log(f"Track A step blocked (NegationLock): {blk}")
                                return False, blk, did_mutate
                        if op == "click" and matched is not None and int(matched.get("elem_ptr") or 0) > 0:
                            cua_res = await self.execute_cua_action(
                                CuaAction(
                                    op="click",
                                    hwnd=int(matched.get("hwnd") or 0),
                                    target=tgt,
                                    elem_ptr=int(matched["elem_ptr"]),
                                    target_element=dict(matched),
                                    allow_foreground=False,
                                )
                            )
                            if cua_res.ok:
                                did_mutate = True
                                continue
                            if cua_res.blocked:
                                reason = cua_res.detail or cua_res.block_reason or "Blocked by CUA gate"
                                await self.emit_log(f"Track A step blocked (CUA): {reason}")
                                return False, reason, did_mutate
                        if matched is not None and all(k in matched for k in ("x", "y", "w", "h")):
                            cx = int(round(float(matched["x"]) + float(matched["w"]) / 2.0))
                            cy = int(round(float(matched["y"]) + float(matched["h"]) / 2.0))
                            if op == "double":
                                lines_to_run.append(f"double {cx} {cy}")
                            elif op == "right_click":
                                lines_to_run.append(f"click {cx} {cy} right")
                            else:
                                lines_to_run.append(f"click {cx} {cy}")
                        elif tgt:
                            lines_to_run.append(f"click @{quote(tgt)}")
                    elif op == "press":
                        keys = str(step.get("keys") or "").strip()
                        if keys:
                            lines_to_run.append(f"press {keys}")
                    elif op == "type":
                        txt = str(step.get("text") or "")
                        if txt:
                            lines_to_run.append(f"type {quote(txt)}")
                        if step.get("press_enter"):
                            lines_to_run.append("press return")
                    elif op == "scroll":
                        direction = str(step.get("direction") or "down").strip().lower()
                        amt = max(40, min(2000, int(step.get("amount") or 400)))
                        dx, dy = {
                            "down": (0, amt),
                            "up": (0, -amt),
                            "right": (amt, 0),
                            "left": (-amt, 0),
                        }.get(direction, (0, amt))
                        lines_to_run.append(f"scroll {fw // 2} {fh // 2} {dx} {dy}")
                    elif op == "wait":
                        ms = max(50, min(4000, int(step.get("ms") or 500)))
                        lines_to_run.append(f"wait {ms}")
        elif name == "open_or_focus_app":
            act = str(args.get("action") or "open").strip().lower()
            app_name = str(args.get("name") or "").strip()
            if act == "open" and app_name:
                lines_to_run.append(f"open {quote(app_name)}")
            elif act == "focus" and app_name:
                lines_to_run.append(f"focus_win {quote(app_name)}")
            elif act == "close" and app_name:
                lines_to_run.append(f"close {quote(app_name)}")
        elif name == "arrange_window":
            layout = str(args.get("layout") or "").strip().lower()
            tgt = str(args.get("target") or "_active").strip() or "_active"
            if layout:
                lines_to_run.append(f"arrange {quote(tgt)} {layout}")
        elif name == "web_research" and args.get("open_in_browser"):
            raw = str(args.get("query_or_url") or "").strip()
            if raw.lower().startswith(("http://", "https://")):
                lines_to_run.append(f"url {quote(raw)}")
        elif name == "files_and_docs" and str(args.get("op") or "").strip().lower() == "media":
            media_act = str(args.get("media_action") or args.get("query_or_path") or "").strip().lower()
            if media_act:
                lines_to_run.append(f"media {media_act}")
        elif name == "annotate_or_diagram":
            act = str(args.get("action") or "box").strip().lower()
            if act == "clear":
                lines_to_run.append("clear")
            elif act == "answer" and str(args.get("text") or "").strip():
                lines_to_run.append(f"answer {quote(str(args['text']).strip())}")

        for line in lines_to_run:
            ok, err, mut, _win_chg, ov = await self._execute_single_command(line, "drive")
            did_mutate = did_mutate or mut
            if ov:
                await self.emit_overlay_count()
            if not ok:
                return False, err, did_mutate
        return True, "", did_mutate

    async def _run_track_a_turn(
        self,
        text: str,
        *,
        executor: Any | None = None,
        tools: Any | None = None,
    ) -> Any:
        """Execute one silent Track A turn binding fresh frame + UIA summary + user text."""
        self.negation_lock.update_from_turn(text, from_user=True)
        if self.brain_ws is not None:
            await self._capture_and_send_frame()
            jpeg_bytes: bytes | None = self._last_frame_jpeg or None
        else:
            jpeg_bytes = None
            cap = self._ensure_capture()
            if cap is not None:
                with contextlib.suppress(Exception):
                    grabbed = await asyncio.to_thread(cap.grab)
                    jpeg_bytes = self._extract_jpeg_bytes(grabbed) or None
                    if jpeg_bytes:
                        self._last_frame_jpeg = jpeg_bytes
                    if isinstance(grabbed, tuple):
                        if len(grabbed) >= 3:
                            self._last_frame_size = (max(1, int(grabbed[1])), max(1, int(grabbed[2])))
                        if len(grabbed) >= 4 and isinstance(grabbed[3], tuple) and len(grabbed[3]) == 4:
                            self._last_display_rect = (
                                int(grabbed[3][0]),
                                int(grabbed[3][1]),
                                max(1, int(grabbed[3][2])),
                                max(1, int(grabbed[3][3])),
                            )
            if jpeg_bytes is None:
                jpeg_bytes = self._last_frame_jpeg or None

        uia_summary, uia_elements = await self._capture_uia_summary()
        vfs_block = ""
        if getattr(self, "vfs_store", None) is not None:
            with contextlib.suppress(Exception):
                vfs_block = str(self.vfs_store.render_fenced_prompt_block() or "")
        sys_parts: list[str] = []
        if vfs_block:
            sys_parts.append(vfs_block)
        custom_inst = str(self.settings.get("custom_instructions") or "").strip()
        if custom_inst:
            sys_parts.append(custom_inst)
        system_instruction = "\n\n".join(sys_parts)

        exec_obj = executor or TrackAExecutor(
            model=self.settings["planner_model"],
            api_key=load_gemini_api_key(),
            negation_lock=self.negation_lock,
            quota_tracker=self.quota_tracker,
            deep_solve=bool(self.settings.get("deep_solve", False)),
        )
        run_fn = getattr(exec_obj, "run", None) or getattr(exec_obj, "execute", None)
        run_kwargs: dict[str, Any] = {
            "jpeg_bytes": jpeg_bytes,
            "uia_summary": uia_summary,
            "tools": CONSOLIDATED_TOOLS if tools is None else tools,
            "negation_lock": self.negation_lock,
        }
        if system_instruction:
            run_kwargs["system_instruction"] = system_instruction
        result = await run_fn(text, **_filter_supported_kwargs(run_fn, run_kwargs))
        await self.broadcast_ui({"type": "quota", "quota": self.quota_tracker.summary()})
        self._track_a_history.append({"user": text[:300], "ok": bool(getattr(result, "ok", False))})
        if len(self._track_a_history) > 12:
            del self._track_a_history[:-12]

        any_mutated = False
        replied_via_tool = False
        if getattr(result, "ok", False):
            tool_calls = getattr(result, "tool_calls", None) or []
            for tc in tool_calls:
                if isinstance(tc, dict):
                    tc_name = str(tc.get("name") or "").strip().lower()
                    if tc_name in ("done", "say"):
                        replied_via_tool = True
                    ok_tc, _err_tc, mutated = await self._execute_track_a_tool_call(tc, uia_elements=uia_elements)
                    any_mutated = any_mutated or mutated
                    if not ok_tc:
                        break
            if any_mutated and self.brain_ws is not None and not self.paused:
                await self._capture_and_send_frame()
            reply_text = str(getattr(result, "text", "") or "").strip()
            if reply_text and not replied_via_tool:
                self.append_chat_history("assistant", reply_text)
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply_text, "final": True})
        elif getattr(result, "blocked_reason", ""):
            await self.emit_log(f"Track A blocked: {result.blocked_reason}")
        else:
            err_msg = str(getattr(result, "error", "") or "Gemini request failed.")
            await self.emit_log(f"Track A error: {err_msg}")
            rl = detect_rate_limit_cooldown("rate_limit" if "429" in err_msg else "track_a", err_msg)
            if rl:
                await self.broadcast_ui({"type": "cooldown", "seconds": rl[0], "reason": rl[1]})
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg[:180]})
        return result

    async def _handle_toggle_mic(self) -> None:
        self._last_activity_at = time.monotonic()
        if self.mic_on:
            await self._stop_mic()
            return
        if not self.settings.get("voice_enabled", True):
            await self.emit_log("Voice is disabled in Settings.")
            return
        if not has_gemini_api_key():
            await self.emit_log("Set GEMINI_API_KEY first to use Gemini Live voice.")
            return
        if not await self._wait_for_brain(timeout_s=5.0):
            await self.emit_log("Brain session starting — please tap Voice again in a moment.")
            return
        self.paused = False
        self.live_error = None
        self._live_error_at = 0.0
        self._last_route = TrackRouter.decide(
            input_kind="voice",
            mic_on=True,
            live_voice_active=True,
            planner_model=self.settings["planner_model"],
            live_model=self.settings["live_model"],
        )
        await self._start_live(with_mic=True)

    async def _handle_stop(self, *, scope: str = "user-input") -> None:
        was_dictating = bool(self._dictation_active or self.dictation.state != "idle")
        if was_dictating:
            self.dictation.cancel()
            self._dictation_active = False
            if self._dictation_started_mic:
                self._dictation_started_mic = False
                await asyncio.to_thread(self._stop_mic_device)
            await self.broadcast_ui({"type": "dictation_state", "recording": False})
        self._flush_speaker()
        self._stop_mic_device()
        self.mic_on = False
        self.mic_level = 0.0
        self.task_active = False
        self._suppress_live_stop_idle = False
        self.paused = True
        self.pending_text_after_live = None
        self._release_all_input()
        if self.volume_ducker is not None and hasattr(self.volume_ducker, "restore"):
            with contextlib.suppress(Exception):
                self.volume_ducker.restore()
        if scope == "escape":
            self._clear_overlays_local()
            await self.emit_overlay_count()
        if self.brain_ws is not None:
            await self._send_brain("computer.input.nack", scope=scope, cmd_ids=[])
        if scope == "escape":
            self.live_on = False
        await self.emit_state("paused", action_status="", mic_level=0.0)
        await self.emit_log("Stopped." if scope != "escape" else "Emergency stop (Esc x2).")

    async def _handle_resume(self) -> None:
        self.paused = False
        next_state = "listening" if self.mic_on else "idle"
        await self.emit_state(next_state, action_status="")
        await self.emit_log("Session resumed.")

    async def _handle_clear_overlays(self) -> None:
        self._clear_overlays_local()
        await self.emit_overlay_count()
        if self.brain_ws is not None:
            await self._send_brain("draw.event", kind="cleared", ids=[], by="user")

    async def _handle_test_overlay(self) -> None:
        if self.overlay is None:
            await self.emit_log("Overlay host unavailable on this platform.")
            return
        fw, fh = self._last_frame_size
        cx, cy = fw // 2, fh // 2
        ttl_ms = int(float(self.settings.get("overlay_ttl_s", 6.0)) * 1000)
        try:
            self._apply_overlay_command(
                f'box {max(10, cx - 140)} {max(10, cy - 54)} 280 108 "Simmy Overlay Ready" color=white',
                ttl_ms=ttl_ms,
            )
            self._apply_overlay_command(
                f"arrow {max(10, cx - 210)} {max(10, cy - 90)} {max(10, cx - 142)} {max(10, cy - 56)} color=white",
                ttl_ms=ttl_ms,
            )
            self._show_simmy_cursor(cx, cy, label="Simmy", frame_coords=True)
            await self.emit_overlay_count()
            await self.emit_log("Test overlay shown.")
        except Exception as exc:
            await self.emit_log(f"Test overlay failed: {exc}")

    async def _handle_complete_onboarding(self, msg: dict[str, Any]) -> None:
        api_key = msg.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            if save_gemini_api_key_user_env(api_key):
                self.live_error = None
                self._live_error_at = 0.0

        patch = msg.get("patch") if isinstance(msg.get("patch"), dict) else {}
        if not patch and isinstance(msg.get("settings"), dict):
            patch = msg["settings"]
        merged = dict(self.settings)
        merged.update(patch)
        merged["default_mode"] = "drive"
        merged["onboarding_complete"] = True
        await self._apply_settings_update(merged)
        self.panel = "compact"
        await self.broadcast_ui(self.init_payload())

    async def _handle_update_settings(self, msg: dict[str, Any]) -> None:
        api_key = msg.get("api_key")
        if isinstance(api_key, str) and api_key.strip():
            if save_gemini_api_key_user_env(api_key):
                self.live_error = None
                self._live_error_at = 0.0

        patch = msg.get("patch") if isinstance(msg.get("patch"), dict) else {}
        if not patch and isinstance(msg.get("settings"), dict):
            patch = msg["settings"]
        if not patch:
            patch = {k: v for k, v in msg.items() if k in DEFAULT_SETTINGS}
        merged = dict(self.settings)
        merged.update(patch)
        await self._apply_settings_update(merged)

    async def _handle_test_api_key(self, msg: dict[str, Any]) -> None:
        raw_key = str(msg.get("api_key") or "").strip()
        save_anyway = bool(msg.get("save_anyway", False))
        result = await test_gemini_api_key(raw_key)
        status = str(result.get("status") or "invalid")
        saved = False
        if status in ("valid", "rate_limited") or (status == "offline" and save_anyway):
            saved = save_gemini_api_key(raw_key)
            if saved:
                self.live_error = None
                self._live_error_at = 0.0
                if status == "offline" and save_anyway:
                    result = {
                        "ok": True,
                        "status": "offline",
                        "message": "Saved offline; Simmy will use this key once online.",
                    }
            else:
                result = {
                    "ok": False,
                    "status": status,
                    "message": (
                        "Key verified, but could not save to Windows Credential Manager."
                        if status in ("valid", "rate_limited")
                        else "Could not save key to Windows Credential Manager."
                    ),
                }
        has_key = has_gemini_api_key()
        key_hint = mask_api_key(load_gemini_api_key()) if has_key else ""
        await self.broadcast_ui(
            {
                "type": "api_key_status",
                "ok": bool(result.get("ok", False)) and (saved if status in ("valid", "rate_limited") else True),
                "status": status,
                "message": str(result.get("message") or ""),
                "saved": saved,
                "has_key": has_key,
                "key_hint": key_hint,
            }
        )
        if saved:
            await self.broadcast_ui(self.init_payload())

    async def _handle_delete_api_key(self) -> None:
        ok = delete_gemini_api_key()
        has_key = has_gemini_api_key()
        key_hint = mask_api_key(load_gemini_api_key()) if has_key else ""
        await self.broadcast_ui(
            {
                "type": "api_key_status",
                "ok": bool(ok) and not has_key,
                "status": "deleted" if not has_key else "error",
                "message": "Gemini API key removed." if not has_key else "Could not remove API key.",
                "saved": False,
                "has_key": has_key,
                "key_hint": key_hint,
            }
        )
        await self.broadcast_ui(self.init_payload())

    async def _handle_open_api_key_page(self) -> None:
        opened = open_api_key_page()
        if not opened and sys.platform == "win32":
            await self.emit_log("Could not open browser for Google AI Studio.")

    async def _apply_settings_update(self, merged: dict[str, Any]) -> None:
        prev = copy.deepcopy(self.settings)
        self.settings = save_settings(merged, self.settings_file)

        # Update in-process Gemini-only brain config live
        provider_model = (
            "gemini-3.8-flash" if self.settings.get("deep_solve", False) else self.settings["planner_model"]
        )
        self.cfg.provider = f"gemini:{provider_model}"
        self.cfg.live_provider = f"gemini-live:{self.settings['live_model']}"
        self.cfg.grounder = f"gemini:{self.settings['planner_model']}"
        self.cfg.stt = f"gemini:{self.settings['planner_model']}"
        self.cfg.gemini_only = True
        self.cfg.decider = "local"

        if not self.settings["echo_guard"]:
            self._speaker_guard_until = 0.0
            self._barge_in_streak = 0

        if self.settings["mute_replies"] and not prev["mute_replies"]:
            self._flush_speaker()

        if (
            self.settings["mic_device_id"] != prev["mic_device_id"]
            or self.settings["speaker_device_id"] != prev["speaker_device_id"]
        ) and self.full_duplex_audio is not None:
            with contextlib.suppress(Exception):
                self.full_duplex_audio.input_device_id = self.settings["mic_device_id"] or None
                self.full_duplex_audio.output_device_id = self.settings["speaker_device_id"] or None
                if hasattr(self.full_duplex_audio, "signal_device_change"):
                    self.full_duplex_audio.signal_device_change()

        if self.settings["autostart_on_login"] != prev["autostart_on_login"]:
            update_autostart_registry(bool(self.settings["autostart_on_login"]))

        if self.settings["hotkey"] != prev["hotkey"] and self.tray is not None and hasattr(self.tray, "set_hotkey"):
            with contextlib.suppress(Exception):
                self.tray.set_hotkey(self.settings["hotkey"])

        if self.settings["theme"] != prev["theme"] and self.ui_hwnd and self.native is not None:
            self._apply_window_theme()

        if self.brain_ws is not None:
            if (
                self.settings["default_mode"] != prev["default_mode"]
                or self.settings["target_app"] != prev["target_app"]
            ):
                mode = self.settings["default_mode"]
                if self.input_driver is not None:
                    raw_held = getattr(self.input_driver, "held_items", [])
                    held = list(raw_held()) if callable(raw_held) else list(raw_held)
                else:
                    held = []
                await self._send_brain(
                    "client.state",
                    mode=mode,
                    drive_consent=(mode == "drive"),
                    target_app=self.settings["target_app"] or None,
                    held=held,
                )
            if self.settings["custom_instructions"] != prev["custom_instructions"]:
                await self._send_brain("memory.set", text=self.settings["custom_instructions"])

        if not self.settings["overlays_enabled"]:
            self._clear_overlays_local()
            await self.emit_overlay_count()

    async def _handle_clear_memory(self) -> None:
        self.settings["custom_instructions"] = ""
        self.settings = save_settings(self.settings, self.settings_file)
        try:
            from .live.tools_win import forget_memory_fact

            forget_memory_fact("*")
        except Exception as exc:
            log.warning("Could not clear local memory.json: %s", exc)
        if self.brain_ws is not None:
            await self._send_brain("memory.set", text="")
        await self.broadcast_ui(self.init_payload())
        await self.emit_log("Session memory cleared.")

    async def _handle_clear_chat(self) -> None:
        if getattr(self, "vfs_store", None) is not None and self.chat_history:
            with contextlib.suppress(Exception):
                self.vfs_store.flush_before_compaction(list(self.chat_history))
        self.chat_history = []
        target = self._chat_history_file or chat_history_path()
        with contextlib.suppress(OSError):
            target.unlink(missing_ok=True)
        await self.broadcast_ui({"type": "chat_cleared"})

    def _raw_foreground_hwnd(self) -> int:
        if self.native is not None and hasattr(self.native, "foreground_hwnd"):
            with contextlib.suppress(Exception):
                return int(self.native.foreground_hwnd() or 0)
        return _get_foreground_hwnd()

    def _get_hwnd_pid(self, hwnd: int) -> int:
        if not hwnd:
            return 0
        if self.native is not None and hasattr(self.native, "get_window_pid"):
            with contextlib.suppress(Exception):
                pid = int(self.native.get_window_pid(hwnd) or 0)
                if pid > 0:
                    return pid
        if sys.platform == "win32":
            user32 = _get_win_user32()
            if user32 is not None:
                with contextlib.suppress(Exception):
                    import ctypes
                    from ctypes import wintypes

                    dw_pid = wintypes.DWORD(0)
                    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(dw_pid))
                    return int(dw_pid.value)
        return 0

    async def _is_focused_control_sensitive(self, target_hwnd: int) -> bool:
        """Fail-closed check whether the focused control in ``target_hwnd`` is a password/secret field."""
        try:
            if target_hwnd and is_sensitive_element(hwnd=target_hwnd):
                return True

            ax_fn = (
                getattr(self.native, "query_foreground_ax", None)
                if self.native is not None and callable(getattr(self.native, "query_foreground_ax", None))
                else query_foreground_ax
            )
            if not callable(ax_fn):
                return True

            fw, fh = self._last_frame_size
            _label, elements = await asyncio.to_thread(
                ax_fn,
                fw,
                fh,
                self._last_display_rect,
                set(self.own_pids),
            )
            if elements is None or not isinstance(elements, list):
                return True

            el_list = [e for e in elements if isinstance(e, dict)]
            if not el_list and self._last_uia_elements:
                el_list = [e for e in self._last_uia_elements if isinstance(e, dict)]

            # Refuse if ANY active/enabled password input is present in the target window.
            for el in el_list:
                if bool(el.get("is_password", False)) and el.get("enabled", True) is not False:
                    return True

            focused_candidates = [e for e in el_list if e.get("focused") is True]
            inspect_list = focused_candidates if focused_candidates else el_list
            for el in inspect_list:
                raw_ct = el.get("control_type")
                ct = int(raw_ct) if isinstance(raw_ct, int) and not isinstance(raw_ct, bool) else None
                if is_sensitive_element(
                    is_password=bool(el.get("is_password", False)),
                    control_type=ct,
                    role=str(el.get("role") or ""),
                    name=str(el.get("name") or el.get("title") or ""),
                    label=str(el.get("label") or ""),
                    placeholder=str(el.get("placeholder") or ""),
                    automation_id=str(el.get("id") or el.get("automation_id") or ""),
                    help_text=str(el.get("help_text") or ""),
                    hwnd=int(el.get("hwnd") or 0),
                ):
                    return True
            return False
        except Exception as exc:
            log.warning("Fail-closed sensitivity check error (%s); refusing insert_at_cursor.", exc)
            return True

    def _is_clipboard_excluded(self) -> bool:
        """Return True if the Windows clipboard carries password-manager exclusion markers."""
        if self.native is not None and callable(getattr(self.native, "is_clipboard_excluded_by_os", None)):
            try:
                return bool(self.native.is_clipboard_excluded_by_os())
            except Exception:
                return True
        if sys.platform == "win32":
            try:
                from . import win_native as _wn

                return bool(_wn.is_clipboard_excluded_by_os())
            except Exception:
                return True
        return False

    async def _handle_insert_at_cursor(self, msg: dict[str, Any]) -> bool:
        """Sanitize and fail-closed inject text into the previous external foreground window."""
        self._last_insert_result = None
        cleaned = sanitize_insert_text(str(msg.get("text") or ""))
        if not cleaned.strip():
            err_msg = "Nothing to insert."
            self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
            return False

        raw_override = msg.get("target_hwnd")
        override_hwnd = 0
        if isinstance(raw_override, int) and not isinstance(raw_override, bool) and raw_override > 0:
            override_hwnd = int(raw_override)
        elif isinstance(raw_override, str) and raw_override.strip().isdigit():
            override_hwnd = int(raw_override.strip())

        raw_fg = self._raw_foreground_hwnd()
        if override_hwnd:
            target_hwnd = override_hwnd
        elif self.prev_foreground_hwnd and self.prev_foreground_hwnd != self.ui_hwnd:
            target_hwnd = int(self.prev_foreground_hwnd)
        else:
            target_hwnd = int(raw_fg)

        if not target_hwnd or (self.ui_hwnd and target_hwnd == self.ui_hwnd):
            err_msg = "Refused: no external target window."
            self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
            return False

        if sys.platform == "win32" and (
            self.native is None or str(getattr(self.native, "__name__", "")).endswith("win_native")
        ):
            user32 = _get_win_user32()
            if user32 is not None and not bool(user32.IsWindow(target_hwnd)):
                err_msg = "Refused: target window no longer exists."
                self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False

        target_pid = self._get_hwnd_pid(target_hwnd)
        if target_pid and target_pid in self.own_pids:
            err_msg = "Refused: cannot insert into Simmy's own window."
            self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
            return False

        # Restore external foreground FIRST to eliminate TOCTOU on inactive windows' focus state.
        if self.native is not None and hasattr(self.native, "restore_foreground"):
            try:
                restored = bool(self.native.restore_foreground(target_hwnd))
            except Exception:
                restored = False
            if not restored:
                err_msg = "Could not restore target window focus."
                self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False
        elif sys.platform == "win32":
            restored = False
            user32 = _get_win_user32()
            if user32 is not None and hasattr(user32, "SetForegroundWindow"):
                with contextlib.suppress(Exception):
                    restored = bool(user32.SetForegroundWindow(target_hwnd))
            if not restored:
                err_msg = "Could not restore target window focus."
                self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False

        # Re-verify actual foreground HWND AFTER restore before running UIPI / sensitivity / typing.
        if sys.platform == "win32" or (self.native is not None and hasattr(self.native, "foreground_hwnd")):
            fg_now = self._raw_foreground_hwnd()
            if not fg_now or fg_now != target_hwnd or (self.ui_hwnd and fg_now == self.ui_hwnd):
                err_msg = "Could not restore target window focus."
                self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False
            fg_pid = self._get_hwnd_pid(fg_now)
            if fg_pid and fg_pid in self.own_pids:
                err_msg = "Refused: cannot insert into Simmy's own window."
                self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False

        uipi = check_uipi_access(target_hwnd)

        # Fail-closed sensitivity check runs BEFORE UIPI clipboard fallback so password fields never copy.
        if await self._is_focused_control_sensitive(target_hwnd):
            err_msg = "Refused: focused field is a password or sensitive input."
            self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
            return False

        # Strip terminal newlines BEFORE UIPI clipboard fallback so elevated Admin Terminals never get newlines copied.
        proc_name = ""
        try:
            proc_fn = (
                getattr(self.native, "get_hwnd_process_name", None)
                if self.native is not None and callable(getattr(self.native, "get_hwnd_process_name", None))
                else None
            )
            if callable(proc_fn):
                proc_name = str(proc_fn(target_hwnd) or "")
            elif sys.platform == "win32":
                from . import win_native as _wn

                proc_name = str(_wn.get_hwnd_process_name(target_hwnd) or "")
        except Exception:
            proc_name = ""
        if proc_name:
            cleaned = strip_terminal_newlines(cleaned, proc_name)
            if not cleaned:
                err_msg = "Nothing to insert."
                self._last_insert_result = {"ok": False, "refused": True, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False

        if getattr(uipi, "blocked", False):
            reason = str(getattr(uipi, "reason", "") or "Target window is elevated (UIPI blocked).")
            copied_uipi = False
            try:
                from .live.tools_win import clipboard_write, looks_like_secret

                clip_excluded = await asyncio.to_thread(self._is_clipboard_excluded)
                if not clip_excluded and looks_like_secret(cleaned) is None:
                    copy_res = await asyncio.to_thread(clipboard_write, cleaned)
                    copied_uipi = bool(isinstance(copy_res, dict) and copy_res.get("ok"))
            except Exception:
                copied_uipi = False
            toast_msg = (
                "Admin window detected (UIPI blocked): copied to clipboard, press Ctrl+V."
                if copied_uipi
                else f"Refused: {reason}"
            )
            self._last_insert_result = {
                "ok": False,
                "refused": True,
                "copied": copied_uipi,
                "reason": toast_msg,
            }
            await self.broadcast_ui({"type": "toast", "ok": False, "copied": copied_uipi, "message": toast_msg})
            return False

        driver = self._ensure_input_driver()
        if driver is None:
            err_msg = "Input driver unavailable."
            self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
            return False

        try:
            if hasattr(driver, "type_text") and callable(driver.type_text):
                await asyncio.to_thread(driver.type_text, cleaned)
            elif hasattr(driver, "execute_line") and callable(driver.execute_line):
                fw, fh = self._last_frame_size
                speed = str(self.settings.get("action_speed", "balanced"))
                ok, _info, err = await asyncio.to_thread(
                    driver.execute_line,
                    f"type {quote(cleaned)}",
                    fw,
                    fh,
                    self._last_display_rect,
                    speed,
                    "drive",
                )
                if not ok:
                    err_msg = str(err or "Insert failed.")
                    self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
                    await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                    return False
            else:
                err_msg = "Input driver cannot type text."
                self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return False
        except Exception as exc:
            err_msg = f"Insert failed: {exc}"
            self._last_insert_result = {"ok": False, "refused": False, "reason": err_msg}
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
            return False

        self._last_insert_result = {"ok": True, "refused": False, "reason": ""}
        await self.broadcast_ui({"type": "toast", "ok": True, "message": "Inserted at cursor."})
        return True

    async def _handle_region_snip(self, msg: dict[str, Any]) -> bool:
        """Grab active display or requested [x, y, w, h] crop and encode compact PNG data URL."""
        jpeg_bytes = b""
        cap = self._ensure_capture()
        if cap is not None and hasattr(cap, "grab"):
            with contextlib.suppress(Exception):
                grabbed = await asyncio.to_thread(cap.grab)
                jpeg_bytes = self._extract_jpeg_bytes(grabbed)
        if not jpeg_bytes:
            jpeg_bytes = self._last_frame_jpeg
        if not jpeg_bytes:
            await self.broadcast_ui(
                {
                    "type": "region_snip_result",
                    "ok": False,
                    "data_url": "",
                    "width": 0,
                    "height": 0,
                    "error": "Screen capture unavailable.",
                }
            )
            return False

        try:
            img = await asyncio.to_thread(RawImage.from_bytes, jpeg_bytes)
        except Exception as exc:
            await self.broadcast_ui(
                {
                    "type": "region_snip_result",
                    "ok": False,
                    "data_url": "",
                    "width": 0,
                    "height": 0,
                    "error": f"Could not decode screen image: {exc}",
                }
            )
            return False

        rect = msg.get("rect")
        if (
            isinstance(rect, (list, tuple))
            and len(rect) == 4
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v) for v in rect)
        ):
            rx, ry, rw, rh = int(rect[0]), int(rect[1]), int(rect[2]), int(rect[3])
            if rw > 0 and rh > 0:
                x0 = max(0, min(img.width - 1, rx))
                y0 = max(0, min(img.height - 1, ry))
                x1 = max(x0 + 1, min(img.width, x0 + rw))
                y1 = max(y0 + 1, min(img.height, y0 + rh))
                img = img.crop((x0, y0, x1, y1))

        self._pending_snip_jpeg = await asyncio.to_thread(img.to_jpeg, 80)

        preview = img
        if preview.width > 480:
            new_h = max(1, int(round(preview.height * (480.0 / float(preview.width)))))
            preview = await asyncio.to_thread(preview.resize, (480, new_h))
        png_bytes = await asyncio.to_thread(preview.to_png)
        data_url = "data:image/png;base64," + base64.b64encode(png_bytes).decode("ascii")
        await self.broadcast_ui(
            {
                "type": "region_snip_result",
                "ok": True,
                "data_url": data_url,
                "width": img.width,
                "height": img.height,
            }
        )
        return True

    async def _handle_list_audio_devices(self) -> None:
        try:
            devices = await asyncio.to_thread(enumerate_audio_devices)
        except Exception as exc:
            log.debug("enumerate_audio_devices error: %s", exc)
            devices = {"inputs": [], "outputs": []}
        await self.broadcast_ui(
            {
                "type": "audio_devices",
                "inputs": list(devices.get("inputs") or []),
                "outputs": list(devices.get("outputs") or []),
                "selected_in": str(self.settings.get("mic_device_id") or ""),
                "selected_out": str(self.settings.get("speaker_device_id") or ""),
            }
        )

    async def _handle_vfs_read(self, msg: dict[str, Any]) -> None:
        filename = str(msg.get("filename") or "").strip()
        try:
            content = self.vfs_store.read_file(filename)
        except (VFSMemoryError, OSError) as exc:
            await self.broadcast_ui(
                {"type": "vfs_data", "ok": False, "filename": filename, "content": "", "error": str(exc)}
            )
            return
        content = re.sub(r"\[redacted\s+[^\]]+\]", "[redacted]", content)
        await self.broadcast_ui({"type": "vfs_data", "ok": True, "filename": filename, "content": content})

    async def _handle_vfs_write(self, msg: dict[str, Any]) -> None:
        filename = str(msg.get("filename") or "").strip()
        content = msg.get("content")
        if not isinstance(content, str):
            await self.broadcast_ui(
                {"type": "vfs_saved", "ok": False, "filename": filename, "error": "Content must be text."}
            )
            return
        try:
            target = self.vfs_store.write_file(filename, content)
        except VFSSecretError as exc:
            await self.broadcast_ui(
                {
                    "type": "vfs_saved",
                    "ok": False,
                    "filename": filename,
                    "blocked": True,
                    "error": str(exc),
                }
            )
            return
        except (VFSMemoryError, OSError) as exc:
            await self.broadcast_ui({"type": "vfs_saved", "ok": False, "filename": filename, "error": str(exc)})
            return
        written_bytes = len(content.replace("\r\n", "\n").replace("\r", "\n").encode("utf-8"))
        await self.broadcast_ui({"type": "vfs_saved", "ok": True, "filename": target.name, "bytes": written_bytes})

    async def _handle_list_skills(self) -> None:
        skills: list[dict[str, Any]] = []
        seen_files: set[str] = set()
        try:
            compiled = self.skill_engine.list_skills()
        except OSError as exc:
            log.debug("list_skills error: %s", exc)
            compiled = []
        for sk in compiled[:MAX_SKILLS_LIST]:
            fname = f"{sk.skill_id}.json"
            seen_files.add(fname.lower())
            skills.append(
                {
                    "id": redact(str(sk.skill_id)[:120]),
                    "name": redact(str(sk.name)[:120]),
                    "description": redact(str(sk.description)[:240]),
                    "steps_count": len(sk.steps),
                    "filename": fname,
                }
            )
        # Backwards-compatible fallback for pre-v1 skill JSON files that omit "schema".
        root = getattr(self.skill_engine, "skills_root", None) or skills_dir()
        if len(skills) < MAX_SKILLS_LIST and root.is_dir() and not _is_link_or_junction(root):
            try:
                from .live.tools_win import looks_like_secret

                with os.scandir(root) as entries:
                    json_entries = sorted(
                        (
                            e
                            for e in entries
                            if e.name.endswith(".json")
                            and e.name.lower() not in seen_files
                            and not e.is_symlink()
                            and e.is_file(follow_symlinks=False)
                        ),
                        key=lambda e: e.name.lower(),
                    )
                for entry in json_entries:
                    if len(skills) >= MAX_SKILLS_LIST:
                        break
                    p = Path(entry.path)
                    if _is_link_or_junction(p):
                        continue
                    try:
                        raw = p.read_bytes()[:65536].decode("utf-8-sig", errors="replace")
                        parsed = json.loads(raw)
                    except (OSError, ValueError, TypeError):
                        continue
                    if not isinstance(parsed, dict) or "schema" in parsed:
                        continue
                    if looks_like_secret(raw) is not None:
                        continue
                    steps = parsed.get("steps")
                    if not isinstance(steps, list):
                        continue
                    skills.append(
                        {
                            "id": redact(str(parsed.get("skill_id") or parsed.get("id") or p.stem)[:120]),
                            "name": redact(str(parsed.get("name") or p.stem)[:120]),
                            "description": redact(str(parsed.get("description") or "")[:240]),
                            "steps_count": len(steps),
                            "filename": entry.name,
                        }
                    )
            except OSError as exc:
                log.debug("list_skills legacy scan error: %s", exc)
        await self.broadcast_ui({"type": "skills_list", "skills": skills})

    def _save_window_pos_sync(self, x: Any, y: Any) -> list[float] | None:
        if (
            not isinstance(x, (int, float))
            or isinstance(x, bool)
            or not isinstance(y, (int, float))
            or isinstance(y, bool)
            or not (math.isfinite(x) and math.isfinite(y))
        ):
            return None
        dx, dy, dw, dh, _ = self._display
        max_x = dx + max(0, dw - 240)
        max_y = dy + max(0, dh - 48)
        cx = float(max(dx, min(max_x, int(round(x)))))
        cy = float(max(dy, min(max_y, int(round(y)))))
        self.settings["window_pos"] = [cx, cy]
        self.settings = save_settings(self.settings, self.settings_file)
        return self.settings["window_pos"]

    async def _handle_save_window_pos(self, msg: dict[str, Any]) -> None:
        saved = self._save_window_pos_sync(msg.get("x"), msg.get("y"))
        if saved is not None and self.ui_host is not None and hasattr(self.ui_host, "set_position"):
            with contextlib.suppress(Exception):
                self.ui_host.set_position(int(saved[0]), int(saved[1]))

    async def _handle_copy_text(self, msg: dict[str, Any]) -> None:
        text = msg.get("text")
        if not isinstance(text, str) or not text:
            await self.broadcast_ui({"type": "toast", "ok": False, "message": "Nothing to copy."})
            return
        from .live.tools_win import clipboard_read, clipboard_write, looks_like_secret

        reason = looks_like_secret(text)
        if reason is not None or redact(text) != text:
            await self.broadcast_ui(
                {"type": "toast", "ok": False, "message": f"Refused: text appears to contain a {reason or 'secret'}."}
            )
            return

        prev_clip: str | None = None
        try:
            prev_res = await asyncio.to_thread(clipboard_read)
            if isinstance(prev_res, dict) and prev_res.get("ok") and isinstance(prev_res.get("text"), str):
                prev_clip = prev_res["text"]
        except Exception:
            prev_clip = None

        res = await asyncio.to_thread(clipboard_write, text)
        if res.get("ok"):
            if prev_clip is not None and self.undo_stack is not None:
                with contextlib.suppress(Exception):
                    self.undo_stack.push(
                        UndoEntry(
                            kind="clipboard",
                            payload={"previous_text": prev_clip},
                            description="Restore previous clipboard text",
                        )
                    )
            if self.clipboard_history is not None:
                with contextlib.suppress(Exception):
                    self.clipboard_history.push(text)
            await self.broadcast_ui({"type": "toast", "ok": True, "message": "Copied to clipboard."})
        else:
            await self.broadcast_ui({"type": "toast", "ok": False, "message": str(res.get("error") or "Copy failed.")})

    # ---------------------------------------------- Wave 3 Undo / Skill / CUA
    def _capture_window_geometry_for_undo(self, hwnd: int) -> tuple[int, int, int, int] | None:
        if not hwnd:
            return None
        if self.native is not None and hasattr(self.native, "get_window_rect_phys"):
            with contextlib.suppress(Exception):
                raw = self.native.get_window_rect_phys(hwnd)
                if isinstance(raw, (tuple, list)) and len(raw) == 4 and int(raw[2]) > 0 and int(raw[3]) > 0:
                    return (int(raw[0]), int(raw[1]), int(raw[2]), int(raw[3]))
        if sys.platform == "win32":
            user32 = _get_win_user32()
            if user32 is not None and hasattr(user32, "GetWindowRect"):
                with contextlib.suppress(Exception):
                    import ctypes
                    from ctypes import wintypes

                    rc = wintypes.RECT()
                    if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                        rw = int(rc.right) - int(rc.left)
                        rh = int(rc.bottom) - int(rc.top)
                        if rw > 0 and rh > 0:
                            return (int(rc.left), int(rc.top), rw, rh)
        return None

    def _capture_window_undo_snapshot(self) -> tuple[int, tuple[int, int, int, int]] | None:
        if self.undo_stack is None:
            return None
        hwnd = self._get_target_foreground_hwnd()
        rect = self._capture_window_geometry_for_undo(hwnd)
        if hwnd and rect is not None:
            return (int(hwnd), rect)
        return None

    def _record_window_geometry_undo(
        self,
        snapshot: tuple[int, tuple[int, int, int, int]] | None,
        target: str,
        layout: str,
    ) -> None:
        if self.undo_stack is None or snapshot is None:
            return
        hwnd, rect = snapshot
        with contextlib.suppress(Exception):
            self.undo_stack.push(
                UndoEntry(
                    kind="window_geometry",
                    payload={"hwnd": int(hwnd), "rect": list(rect)},
                    description=f"Arrange {target or '_active'} ({layout})",
                )
            )

    def _push_window_geometry_undo(self, target: str, layout: str) -> None:
        self._record_window_geometry_undo(self._capture_window_undo_snapshot(), target, layout)

    def _undo_handlers(self) -> dict[str, Any]:
        def _restore_window_geometry(hwnd: int, rect: list[int]) -> bool:
            if not hwnd or len(rect) != 4:
                return False
            rx, ry, rw, rh = (int(v) for v in rect)
            if self.native is not None:
                if hasattr(self.native, "restore_window_rect"):
                    return bool(self.native.restore_window_rect(hwnd, rx, ry, rw, rh))
                if hasattr(self.native, "resize_window"):
                    return bool(
                        self.native.resize_window(
                            hwnd,
                            rw,
                            rh,
                            x=rx,
                            y=ry,
                            logical=False,
                            top_crop=0,
                            side_crop=0,
                        )
                    )
            if sys.platform == "win32":
                user32 = _get_win_user32()
                if user32 is not None and hasattr(user32, "SetWindowPos"):
                    return bool(user32.SetWindowPos(hwnd, None, rx, ry, rw, rh, 0x0004 | 0x0010))
            return False

        def _restore_clipboard(prev_text: str) -> bool:
            from .live.tools_win import clipboard_write

            cw = clipboard_write(prev_text)
            return bool(cw.get("ok"))

        return {
            "window_geometry": _restore_window_geometry,
            "clipboard": _restore_clipboard,
        }

    async def _handle_undo_last(self) -> dict[str, Any]:
        """Execute 0-LLM LIFO undo and broadcast toast + transcript."""
        res = self.undo_stack.undo_last(handlers=self._undo_handlers())
        res_dict = undo_result_to_dict(res)
        if res.ok:
            msg = f"Undid {res.kind}: {res.description}" if res.description else f"Undid {res.kind}."
            await self.broadcast_ui({"type": "toast", "ok": True, "message": msg, "undo": res_dict})
            self.append_chat_history("assistant", msg)
            await self.broadcast_ui({"type": "transcript", "role": "agent", "text": msg, "final": True})
        else:
            msg = res.error or "Nothing to undo."
            await self.broadcast_ui({"type": "toast", "ok": False, "message": msg, "undo": res_dict})
            await self.broadcast_ui({"type": "transcript", "role": "agent", "text": msg, "final": True})
        return res_dict

    def arrange_window(self, target: str, layout: str) -> bool:
        """Window-tiling backend method for SlashCommandRouter `/tile`."""
        driver = self._ensure_input_driver()
        if driver is None or not hasattr(driver, "arrange_window"):
            return False
        before_snapshot = self._capture_window_undo_snapshot()
        ok = bool(driver.arrange_window(target, layout))
        if ok:
            self._record_window_geometry_undo(before_snapshot, target, layout)
        return ok

    def focus_window(self, target: str) -> bool:
        """Window-focus backend method for SlashCommandRouter `/focus`."""
        driver = self._ensure_input_driver()
        if driver is None or not hasattr(driver, "focus_window"):
            return False
        return bool(driver.focus_window(target))

    def media(self, action: str) -> bool | dict[str, Any]:
        """Media control backend method for SlashCommandRouter `/media`."""
        raw = (action or "").strip().lower()
        norm = SMTCController.normalize_action(raw) if raw else "toggle"
        if norm == "status":
            smtc = getattr(self.slash_router, "smtc", None) or SMTCController()
            status_info = smtc.status()
            if not status_info.get("ok") and sys.platform != "win32" and getattr(smtc, "_backend", None) is None:
                status_info = {
                    "ok": True,
                    "action": "status",
                    "platform": sys.platform,
                    "backend": "smtc-unavailable",
                    "available": False,
                    "tokens_used": 0,
                }
            return {"ok": bool(status_info.get("ok", True)), "status": status_info}

        driver_action = "play_pause" if norm in ("", "play", "pause", "toggle") else norm
        driver = self._ensure_input_driver()
        if driver is None or not hasattr(driver, "media"):
            return False
        return bool(driver.media(driver_action))

    def _count_skill_files_fast(self) -> int:
        """Cheaply count non-symlink ``*.json`` skill files via ``os.scandir`` (0 file reads)."""
        root = getattr(self.skill_engine, "skills_root", None) or skills_dir()
        try:
            if not root.is_dir() or _is_link_or_junction(root):
                return 0
            count = 0
            with os.scandir(root) as entries:
                for entry in entries:
                    try:
                        if (
                            entry.name.endswith(".json")
                            and not entry.is_symlink()
                            and entry.is_file(follow_symlinks=False)
                        ):
                            count += 1
                    except OSError:
                        continue
            return count
        except OSError:
            return 0

    def health_snapshot(self) -> dict[str, Any]:
        """Instant <1 ms local health snapshot for SlashCommandRouter `/health`."""
        return {
            "platform": sys.platform,
            "state": self.state,
            "brain_ready": self.brain_ready,
            "live_on": self.live_on,
            "mic_on": self.mic_on,
            "active_timers": len(self.timer_manager.list_active()),
            "clipboard_items": len(self.clipboard_history),
            "undo_depth": len(self.undo_stack),
            "skills_count": self._count_skill_files_fast(),
            "dnd": bool(getattr(self.slash_router, "_dnd_enabled", False)),
        }

    async def execute_cua_action(
        self,
        action: CuaAction,
        *,
        safety_gate: SafetyGate | None = None,
    ) -> CuaResult:
        """Run a background-first 4-rung CUA action guarded by SafetyGate & NegationLock."""
        gate = safety_gate if safety_gate is not None else SafetyGate(platform="windows")
        return await asyncio.to_thread(
            self.cua_executor.execute,
            action,
            safety_gate=gate,
            negation_lock=self.negation_lock,
        )

    @staticmethod
    def _is_uia_element_sensitive(el: dict[str, Any]) -> bool:
        """Return True if a UIA element dict is a password or sensitive credential control."""
        raw_ct = el.get("control_type")
        ct = int(raw_ct) if isinstance(raw_ct, int) and not isinstance(raw_ct, bool) else None
        role = str(el.get("role") or (raw_ct if isinstance(raw_ct, str) else "") or "")
        return bool(
            win_uia.is_sensitive_element(
                is_password=bool(el.get("is_password", False)),
                control_type=ct,
                role=role,
                name=str(el.get("name") or el.get("title") or ""),
                label=str(el.get("label") or ""),
                placeholder=str(el.get("placeholder") or ""),
                automation_id=str(el.get("automation_id") or el.get("id") or ""),
                help_text=str(el.get("help_text") or ""),
                hwnd=int(el.get("hwnd") or 0),
                win32_style=int(el.get("win32_style") or 0),
                password_char=int(el.get("password_char") or 0),
                msaa_state=int(el.get("msaa_state") or 0),
            )
        )

    @classmethod
    def _elements_have_sensitive_focus(cls, els: list[dict[str, Any]]) -> bool:
        for el in els:
            if bool(el.get("is_password", False)) and el.get("enabled", True) is not False:
                return True
        focused = [e for e in els if e.get("focused") is True]
        inspect_els = focused if focused else els
        return any(cls._is_uia_element_sensitive(el) for el in inspect_els)

    async def _default_skill_self_heal(
        self,
        skill: Any,
        step_idx: int,
        step: SkillStep,
        elements: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        """Track A self-heal callback invoked ONLY when a compiled skill locator misses."""
        if not elements or not has_gemini_api_key():
            return None
        compact = [
            {
                "index": i,
                "name": str(el.get("name") or el.get("title") or "")[:80],
                "role": str(el.get("role") or el.get("control_type") or "")[:40],
                "automation_id": str(el.get("automation_id") or el.get("id") or "")[:60],
            }
            for i, el in enumerate(elements[:40])
            if isinstance(el, dict) and not self._is_uia_element_sensitive(el)
        ]
        if not compact:
            return None
        allowed_indices = {int(item["index"]) for item in compact}
        prompt = (
            f"Compiled skill {getattr(skill, 'skill_id', '')!r} step #{step_idx} ({step.op}) missed locator "
            f"{step.locator.to_dict() if step.locator else {}}. Pick the single best matching UIA element index "
            f'from this list and reply ONLY with JSON {{"index": <int>}} or {{"index": null}}:\n'
            f"{json.dumps(compact)}"
        )
        exec_obj = TrackAExecutor(
            model=self.settings["planner_model"],
            api_key=load_gemini_api_key(),
            negation_lock=self.negation_lock,
            quota_tracker=self.quota_tracker,
        )
        res = await exec_obj.run(prompt, jpeg_bytes=self._last_frame_jpeg or None, negation_lock=self.negation_lock)
        if not getattr(res, "ok", False) or not getattr(res, "text", ""):
            return None
        match = re.search(r'"index"\s*:\s*(\d+)', res.text)
        if not match:
            return None
        chosen_idx = int(match.group(1))
        if chosen_idx in allowed_indices and 0 <= chosen_idx < len(elements):
            return dict(elements[chosen_idx])
        return None

    async def _handle_run_skill(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Load and replay a declarative compiled UIA skill with SafetyGate + NegationLock + self-heal."""
        skill_id = str(msg.get("skill_id") or msg.get("id") or "").strip()
        if not skill_id:
            err = "run_skill requires a skill_id."
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err})
            return {"ok": False, "error": err}

        try:
            skill = self.skill_engine.load_skill(skill_id)
        except (FileNotFoundError, SkillValidationError, ValueError) as exc:
            err = str(exc)
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err})
            return {"ok": False, "skill_id": skill_id, "error": err}

        async def _elements_fn() -> list[dict[str, Any]]:
            _summary, els = await self._capture_uia_summary()
            if els:
                return els
            return list(self._last_uia_elements)

        gate = SafetyGate(platform="windows")
        raw_confirm_fn = self._skill_confirm_fn
        msg_confirmed = bool(msg.get("confirmed", False))
        confirmed_steps: set[int] = set()

        async def _tracking_confirm_fn(step: SkillStep, reason: str) -> bool:
            if raw_confirm_fn is None:
                return False
            try:
                sig = inspect.signature(raw_confirm_fn)
                params = [
                    p
                    for p in sig.parameters.values()
                    if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
                ]
                has_varargs = any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in sig.parameters.values())
                if has_varargs or len(params) >= 2:
                    raw_res = raw_confirm_fn(step, reason)
                elif len(params) == 1:
                    raw_res = raw_confirm_fn(reason)
                else:
                    raw_res = raw_confirm_fn()
                approved = bool(await raw_res if inspect.isawaitable(raw_res) else raw_res)
            except Exception:
                approved = False
            if approved:
                confirmed_steps.add(id(step))
            return approved

        async def _execute_step_fn(step: SkillStep, matched_el: dict[str, Any] | None) -> dict[str, Any]:
            if step.op == "wait":
                await asyncio.sleep(max(0.0, min(10.0, float(step.ms) / 1000.0)))
                return {"ok": True, "via": "wait"}

            confirmed = bool(msg_confirmed or (id(step) in confirmed_steps))

            # Background-first CUA rung when element pointer is available
            if matched_el is not None and int(matched_el.get("elem_ptr") or 0) > 0:
                cua_op = "set_value" if step.op == "fill_field" else step.op
                cua_action = CuaAction(
                    op=cua_op,
                    hwnd=int(matched_el.get("hwnd") or 0),
                    target=str(matched_el.get("name") or matched_el.get("title") or ""),
                    text=step.value,
                    elem_ptr=int(matched_el["elem_ptr"]),
                    target_element=dict(matched_el),
                    submit=bool(step.submit),
                    confirmed=confirmed,
                    allow_foreground=False,
                )
                cua_res = await self.execute_cua_action(cua_action, safety_gate=gate)
                if (
                    cua_res.blocked
                    and cua_res.block_reason == "safety_gate_confirm_required"
                    and not confirmed
                    and raw_confirm_fn is not None
                ):
                    if await _tracking_confirm_fn(step, cua_res.detail or "Skill step requires confirmation"):
                        cua_action.confirmed = True
                        cua_res = await self.execute_cua_action(cua_action, safety_gate=gate)
                if cua_res.ok:
                    if step.op == "fill_field" and step.submit:
                        if self.negation_lock.locked:
                            neg_reason = self.negation_lock.check_action("press", {"keys": "return"})
                            if neg_reason:
                                return {"ok": False, "error": neg_reason}
                        ok_enter, err_enter, *_ = await self._execute_single_command("press return", "drive")
                        if not ok_enter:
                            return {"ok": False, "error": err_enter or "Failed to dispatch Enter after fill_field."}
                    return {"ok": True, "via": cua_res.rung}
                if cua_res.blocked:
                    return {"ok": False, "error": cua_res.detail or cua_res.block_reason}

            if step.op == "press":
                ok, err, *_ = await self._execute_single_command(f"press {step.keys}", "drive")
                return {"ok": ok, "error": err}

            if step.op in ("invoke", "click", "toggle", "select"):
                if matched_el is not None and all(k in matched_el for k in ("x", "y", "w", "h")):
                    cx = int(round(float(matched_el["x"]) + float(matched_el["w"]) / 2.0))
                    cy = int(round(float(matched_el["y"]) + float(matched_el["h"]) / 2.0))
                    ok, err, *_ = await self._execute_single_command(f"click {cx} {cy}", "drive")
                    return {"ok": ok, "error": err}
                return {"ok": False, "error": f"Matched element for {step.op} lacks coordinates or elem_ptr."}

            if step.op == "fill_field":
                lines: list[str] = []
                if matched_el is not None and all(k in matched_el for k in ("x", "y", "w", "h")):
                    cx = int(round(float(matched_el["x"]) + float(matched_el["w"]) / 2.0))
                    cy = int(round(float(matched_el["y"]) + float(matched_el["h"]) / 2.0))
                    lines.append(f"click {cx} {cy}")
                if step.clear:
                    lines.append("press ctrl+a")
                    lines.append("press backspace")
                if step.value:
                    lines.append(f"type {quote(step.value)}")
                if step.submit:
                    lines.append("press return")
                for line in lines:
                    ok, err, *_ = await self._execute_single_command(line, "drive")
                    if not ok:
                        return {"ok": False, "error": err}
                return {"ok": True}

            return {"ok": False, "error": f"Unsupported skill op: {step.op!r}"}

        heal_fn = self._skill_self_heal_fn if callable(self._skill_self_heal_fn) else self._default_skill_self_heal
        replay_res = await self.skill_engine.replay(
            skill,
            elements_fn=_elements_fn,
            execute_step_fn=_execute_step_fn,
            safety_gate=gate,
            negation_lock=self.negation_lock,
            self_heal_fn=heal_fn,
            confirm_fn=_tracking_confirm_fn if raw_confirm_fn is not None else None,
        )
        out = {
            "type": "skill_result",
            "ok": replay_res.ok,
            "skill_id": replay_res.skill_id,
            "steps_executed": replay_res.steps_executed,
            "steps_total": replay_res.steps_total,
            "gemini_calls": replay_res.gemini_calls,
            "tokens_used": replay_res.tokens_used,
            "healed_steps": list(replay_res.healed_steps),
            "blocked_reason": replay_res.blocked_reason,
            "error": replay_res.error,
        }
        await self.broadcast_ui(out)
        toast_msg = (
            f"Ran skill {skill.name} ({replay_res.steps_executed}/{replay_res.steps_total} steps)."
            if replay_res.ok
            else (replay_res.blocked_reason or replay_res.error or f"Skill {skill.skill_id} failed.")
        )
        await self.broadcast_ui({"type": "toast", "ok": replay_res.ok, "message": toast_msg})
        return out

    async def _handle_selection_action(self, msg: dict[str, Any]) -> dict[str, Any]:
        """Run 1-hotkey Act on Selected Text: fail-closed password check -> Track A -> fail-closed insert."""
        action = str(msg.get("action") or "rewrite").strip().lower()
        target_lang = str(msg.get("target_lang") or "English").strip()
        style = str(msg.get("style") or "clear and concise").strip()
        apply_insert = bool(msg.get("insert", True))

        target_hwnd = self._get_target_foreground_hwnd()
        explicit_password = bool(msg.get("is_password", False))
        focused_sensitive = explicit_password or await self._is_focused_control_sensitive(target_hwnd)

        selected_text = str(msg.get("selected_text") or "")
        if not selected_text and not focused_sensitive:
            fw, fh = self._last_frame_size
            rich_fn = (
                getattr(self.native, "query_foreground_ax_rich", None)
                if self.native is not None and callable(getattr(self.native, "query_foreground_ax_rich", None))
                else getattr(win_uia, "query_foreground_ax_rich", None)
            )
            if callable(rich_fn):
                try:
                    if inspect.iscoroutinefunction(rich_fn):
                        snap = await rich_fn(fw, fh, self._last_display_rect, set(self.own_pids))
                    else:
                        snap = await asyncio.to_thread(
                            rich_fn,
                            fw,
                            fh,
                            self._last_display_rect,
                            set(self.own_pids),
                        )
                    snap_els = [e for e in (getattr(snap, "elements", None) or ()) if isinstance(e, dict)]
                    snap_hwnd = int(getattr(snap, "hwnd", 0) or 0)
                    if (snap_hwnd and is_sensitive_element(hwnd=snap_hwnd)) or self._elements_have_sensitive_focus(
                        snap_els
                    ):
                        focused_sensitive = True
                        selected_text = ""
                    else:
                        snap_ctx = getattr(snap, "context", None)
                        if isinstance(snap_ctx, dict):
                            raw_sel = snap_ctx.get("selected_text")
                            if isinstance(raw_sel, str) and raw_sel.strip():
                                selected_text = raw_sel
                except Exception as exc:
                    log.debug("query_foreground_ax_rich failed during selection_action: %s", exc)
                    selected_text = ""

            if not selected_text and not focused_sensitive:
                try:
                    _summary, els = await self._capture_uia_summary()
                    if self._elements_have_sensitive_focus(els):
                        focused_sensitive = True
                        selected_text = ""
                    else:
                        for el in els:
                            if (
                                el.get("focused")
                                and isinstance(el.get("selected_text"), str)
                                and el["selected_text"].strip()
                            ):
                                selected_text = el["selected_text"]
                                break
                except Exception:
                    selected_text = ""

            if not selected_text and not focused_sensitive:
                try:
                    atomic_fn = self._selection_atomic_capture_fn
                    if not callable(atomic_fn):
                        if self.native is not None and callable(
                            getattr(self.native, "capture_selected_text_atomic", None)
                        ):
                            atomic_fn = self.native.capture_selected_text_atomic
                        elif sys.platform == "win32":
                            from . import win_native as _wn

                            atomic_fn = _wn.capture_selected_text_atomic
                    if callable(atomic_fn):
                        if inspect.iscoroutinefunction(atomic_fn):
                            raw_atomic = await atomic_fn(target_hwnd)
                        else:
                            raw_atomic = await asyncio.to_thread(atomic_fn, target_hwnd)
                        if isinstance(raw_atomic, str) and raw_atomic.strip():
                            selected_text = raw_atomic
                except Exception as exc:
                    log.debug("capture_selected_text_atomic fallback failed: %s", exc)

        use_deep_solve = bool(msg.get("deep_solve", self.settings.get("deep_solve", False)))

        async def _default_track_a(prompt: str) -> Any:
            exec_obj = TrackAExecutor(
                model=self.settings["planner_model"],
                api_key=load_gemini_api_key(),
                negation_lock=self.negation_lock,
                quota_tracker=self.quota_tracker,
                deep_solve=use_deep_solve,
            )
            res_ta = await exec_obj.run(prompt, negation_lock=self.negation_lock)
            await self.broadcast_ui({"type": "quota", "quota": self.quota_tracker.summary()})
            return res_ta

        track_a_fn = self._selection_track_a_fn if callable(self._selection_track_a_fn) else _default_track_a

        insert_ok = False

        async def _insert_fn(transformed: str) -> bool:
            nonlocal insert_ok
            insert_ok = await self._handle_insert_at_cursor({"text": transformed})
            return insert_ok

        res = await self.selection_router.run(
            action,
            selected_text=selected_text,
            is_password=focused_sensitive,
            track_a_fn=track_a_fn,
            insert_fn=_insert_fn if apply_insert else None,
            target_lang=target_lang,
            style=style,
        )
        if apply_insert and res.get("ok"):
            res["inserted"] = bool(insert_ok)

        await self.broadcast_ui({"type": "selection_action_result", **res})
        if res.get("ok"):
            reply_txt = str(res.get("text") or "").strip()
            if reply_txt:
                self.append_chat_history("assistant", reply_txt)
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply_txt, "final": True})
        else:
            await self.broadcast_ui(
                {
                    "type": "toast",
                    "ok": False,
                    "message": str(res.get("error") or "Selection action failed."),
                }
            )
        return res

    async def _handle_cancel_dictation(self) -> None:
        self.dictation.cancel()
        self._dictation_active = False
        if self._dictation_started_mic:
            self._dictation_started_mic = False
            await asyncio.to_thread(self._stop_mic_device)
        await self.broadcast_ui({"type": "dictation_state", "recording": False})
        await self.emit_state("listening" if self.mic_on else "idle", action_status="")

    async def _handle_toggle_dictation(self, msg: dict[str, Any] | None = None) -> dict[str, Any]:
        """Toggle Hold/Press-to-Dictate & Polish Anywhere (Ctrl+Alt+D)."""
        payload = msg if isinstance(msg, dict) else {}
        self._last_activity_at = time.monotonic()

        async with self._dictation_lock:
            if self._dictation_active and self.dictation.state == "recording":
                self._dictation_active = False
                finish_called = False
                try:
                    if self._dictation_started_mic:
                        self._dictation_started_mic = False
                        await asyncio.to_thread(self._stop_mic_device)
                    await self.broadcast_ui({"type": "dictation_state", "recording": False, "polishing": True})
                    await self.emit_state("thinking", action_status="Polishing dictation...")

                    target_hwnd = int(self.dictation.target_hwnd or self._get_target_foreground_hwnd())
                    uipi = check_uipi_access(target_hwnd) if target_hwnd else None
                    is_elevated = bool(getattr(uipi, "blocked", False))

                    if is_elevated and target_hwnd and await self._is_focused_control_sensitive(target_hwnd):
                        self.dictation.cancel()
                        refusal_msg = "Refused: focused field is a password or sensitive input."
                        res_dict = DictationResult(ok=False, error=refusal_msg).to_dict()
                        await self.broadcast_ui({"type": "dictation_state", "recording": False})
                        await self.broadcast_ui({"type": "dictation_result", **res_dict})
                        await self.broadcast_ui({"type": "toast", "ok": False, "message": refusal_msg})
                        return res_dict

                    async def _default_polish(pcm: bytes, rate: int) -> Any:
                        polisher = GeminiDictationPolisher(
                            api_key=load_gemini_api_key(),
                            model=self.settings["planner_model"],
                        )
                        return await polisher.polish(pcm, rate)

                    polish_fn = self._dictation_polish_fn if callable(self._dictation_polish_fn) else _default_polish

                    async def _insert_fn(clean_text: str) -> Any:
                        self._last_insert_result = None
                        insert_msg: dict[str, Any] = {"text": clean_text}
                        if target_hwnd:
                            insert_msg["target_hwnd"] = target_hwnd
                        res_ins = await self._handle_insert_at_cursor(insert_msg)
                        if isinstance(res_ins, dict):
                            return res_ins
                        if res_ins:
                            return True
                        last = self._last_insert_result
                        if isinstance(last, dict) and last.get("refused"):
                            return {
                                "ok": False,
                                "refused": True,
                                "error": str(last.get("reason") or "Insertion refused for security."),
                            }
                        return False

                    async def _copy_fn(clean_text: str) -> bool:
                        from .live.tools_win import clipboard_write, looks_like_secret

                        if looks_like_secret(clean_text) is not None:
                            return False
                        if await asyncio.to_thread(self._is_clipboard_excluded):
                            return False
                        res_c = await asyncio.to_thread(clipboard_write, clean_text)
                        return bool(isinstance(res_c, dict) and res_c.get("ok"))

                    finish_called = True
                    result = await self.dictation.finish(
                        polish_fn=polish_fn,
                        insert_fn=_insert_fn,
                        copy_fn=_copy_fn,
                        is_elevated=is_elevated,
                        quota_record_fn=self.quota_tracker.record_call,
                    )
                    res_dict = result.to_dict()
                    await self.broadcast_ui({"type": "dictation_state", "recording": False})
                    await self.broadcast_ui({"type": "dictation_result", **res_dict})
                    await self.broadcast_ui({"type": "quota", "quota": self.quota_tracker.summary()})

                    if result.ok:
                        if result.copied_fallback:
                            toast_msg = (
                                "Admin window detected: copied dictation to clipboard, press Ctrl+V."
                                if is_elevated
                                else "Could not type directly: copied dictation to clipboard, press Ctrl+V."
                            )
                            await self.broadcast_ui({"type": "toast", "ok": True, "message": toast_msg})
                    else:
                        if result.rate_limited:
                            rl = detect_rate_limit_cooldown("rate_limit", result.error)
                            if rl:
                                await self.broadcast_ui({"type": "cooldown", "seconds": rl[0], "reason": rl[1]})
                        await self.broadcast_ui(
                            {"type": "toast", "ok": False, "message": str(result.error or "Dictation failed.")[:180]}
                        )
                    return res_dict
                except Exception as exc:
                    if not finish_called or self.dictation.state != "idle":
                        self.dictation.cancel()
                    err_msg = redact(f"Dictation failed: {exc}")
                    res_dict = DictationResult(ok=False, error=err_msg).to_dict()
                    with contextlib.suppress(Exception):
                        await self.broadcast_ui({"type": "dictation_state", "recording": False})
                        await self.broadcast_ui({"type": "dictation_result", **res_dict})
                        await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg[:180]})
                    return res_dict
                finally:
                    self._dictation_active = False
                    if self._dictation_started_mic:
                        self._dictation_started_mic = False
                        with contextlib.suppress(Exception):
                            await asyncio.to_thread(self._stop_mic_device)
                    if self.dictation.state != "idle":
                        self.dictation.cancel()
                    next_state = "paused" if self.paused else ("listening" if self.mic_on else "idle")
                    with contextlib.suppress(Exception):
                        await self.emit_state(next_state, action_status="")

            # Start recording (resync flag if prior state was already idle)
            self._dictation_active = False
            prev_fg = int(payload.get("prev_foreground") or 0)
            if prev_fg:
                self._capture_external_foreground(prev_fg)
            target_hwnd = self._get_target_foreground_hwnd()
            focused_sensitive = bool(payload.get("is_password", False)) or await self._is_focused_control_sensitive(
                target_hwnd
            )

            target_proc = str(payload.get("target_process") or "")
            if not target_proc and target_hwnd:
                try:
                    proc_fn = (
                        getattr(self.native, "get_hwnd_process_name", None)
                        if self.native is not None and callable(getattr(self.native, "get_hwnd_process_name", None))
                        else None
                    )
                    if callable(proc_fn):
                        target_proc = str(proc_fn(target_hwnd) or "")
                    elif sys.platform == "win32":
                        from . import win_native as _wn

                        target_proc = str(_wn.get_hwnd_process_name(target_hwnd) or "")
                except Exception:
                    target_proc = ""

            req_rate = payload.get("sample_rate")
            start_rate = (
                int(req_rate) if isinstance(req_rate, int) and not isinstance(req_rate, bool) and req_rate > 0 else None
            )
            start_res = self.dictation.start(
                target_hwnd=target_hwnd,
                target_process=target_proc,
                is_password=focused_sensitive,
                sample_rate=start_rate,
            )
            if not start_res.get("ok"):
                await self.broadcast_ui(
                    {
                        "type": "toast",
                        "ok": False,
                        "message": str(start_res.get("error") or "Cannot start dictation."),
                    }
                )
                return start_res

            self._dictation_active = True
            self._dictation_started_mic = False
            try:
                if not payload.get("skip_mic_start", False):
                    if self.mic is None and self.full_duplex_audio is None:
                        started_mic = await asyncio.to_thread(self._start_mic_device)
                        if started_mic:
                            self._dictation_started_mic = True
                            self.dictation.set_sample_rate(self._mic_sample_rate)
                        else:
                            self.dictation.cancel()
                            self._dictation_active = False
                            err = {"ok": False, "error": "Microphone unavailable for dictation."}
                            await self.broadcast_ui({"type": "toast", "ok": False, "message": err["error"]})
                            return err
                    else:
                        self.dictation.set_sample_rate(self._mic_sample_rate)

                await self.broadcast_ui({"type": "dictation_state", "recording": True})
                await self.emit_state("listening", action_status="Dictating... press Ctrl+Alt+D to insert")
                return start_res
            except Exception as exc:
                self.dictation.cancel()
                self._dictation_active = False
                if self._dictation_started_mic:
                    self._dictation_started_mic = False
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(self._stop_mic_device)
                err_msg = redact(f"Could not start dictation: {exc}")
                with contextlib.suppress(Exception):
                    await self.broadcast_ui({"type": "dictation_state", "recording": False})
                    await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg[:180]})
                return {"ok": False, "error": err_msg}

    async def _handle_open_external_url(self, msg: dict[str, Any]) -> bool:
        raw_url = str(msg.get("url") or "")
        clean = validate_external_https_url(raw_url)
        if clean is None:
            await self.broadcast_ui(
                {"type": "toast", "ok": False, "message": "Blocked: only https:// links are allowed."}
            )
            return False
        opened = open_external_https_url(clean)
        if not opened and sys.platform == "win32":
            await self.emit_log("Could not open external link in browser.")
        return opened

    async def _handle_check_updates(self, *, manual: bool = False) -> dict[str, Any]:
        """Check for newer Simmy releases; strictly disabled on Microsoft Store MSIX builds."""
        async with self._update_lock:
            if self.install_channel.store_managed or self.install_channel.channel == "msix":
                info = self._initial_update_payload()
                self._last_update_info = info
                await self.broadcast_ui({"type": "update_status", "update": info})
                return info

            try:
                result = await self.update_checker.check(
                    manual=manual,
                    http_client=self._update_http_client,
                )
                info = result.to_dict()
            except Exception as exc:
                info = {
                    **self._initial_update_payload(),
                    "status": "error",
                    "error": str(exc)[:180],
                    "message": "Could not check for updates right now.",
                }

            was_throttled = info.get("status") == "throttled"
            if was_throttled and self._last_update_info.get("status") == "available":
                broadcast_info = self._last_update_info
            else:
                self._last_update_info = info
                broadcast_info = info

            await self.broadcast_ui({"type": "update_status", "update": broadcast_info})
            if manual:
                if was_throttled:
                    await self.broadcast_ui(
                        {
                            "type": "toast",
                            "ok": True,
                            "message": "Please wait 30 seconds before checking for updates again.",
                        }
                    )
                elif broadcast_info.get("status") == "available":
                    ver = str(broadcast_info.get("latest_version") or "")
                    await self.broadcast_ui({"type": "toast", "ok": True, "message": f"Simmy v{ver} is available."})
                elif broadcast_info.get("status") == "up_to_date":
                    await self.broadcast_ui(
                        {"type": "toast", "ok": True, "message": f"Simmy v{SIMMY_VERSION} is up to date."}
                    )
                elif broadcast_info.get("status") == "error":
                    await self.broadcast_ui(
                        {
                            "type": "toast",
                            "ok": False,
                            "message": str(broadcast_info.get("message") or "Update check failed."),
                        }
                    )
            return broadcast_info

    async def _handle_skip_update_version(self, msg: dict[str, Any]) -> dict[str, Any]:
        async with self._update_lock:
            if self.install_channel.store_managed or self.install_channel.channel == "msix":
                return self._last_update_info
            ver = str(msg.get("version") or self._last_update_info.get("latest_version") or "").strip()
            parsed = parse_stable_semver(ver)
            if parsed is None:
                return self._last_update_info
            clean_ver = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
            await asyncio.to_thread(self.update_checker.dismiss_version, clean_ver)
            self._last_update_info = {**self._last_update_info, "dismissed": True}
            await self.broadcast_ui({"type": "update_status", "update": self._last_update_info})
            await self.broadcast_ui({"type": "toast", "ok": True, "message": f"Skipped update v{clean_ver}."})
            return self._last_update_info

    async def _handle_install_update(self) -> dict[str, Any]:
        """Download, SHA-256 verify, and hand off an MSI upgrade (strictly refused on MSIX)."""
        if self.install_channel.store_managed or self.install_channel.channel == "msix":
            err = {"ok": False, "error": "Updates are managed automatically by Microsoft Store."}
            await self.broadcast_ui({"type": "update_status", "update": self._last_update_info})
            await self.broadcast_ui({"type": "toast", "ok": False, "message": err["error"]})
            return err

        if self.stop_event.is_set() or self._update_handoff_launched or bool(self._last_update_info.get("installing")):
            return {"ok": False, "error": "Update is already in progress."}

        async with self._update_lock:
            if self.install_channel.store_managed or self.install_channel.channel == "msix":
                err = {"ok": False, "error": "Updates are managed automatically by Microsoft Store."}
                await self.broadcast_ui({"type": "update_status", "update": self._last_update_info})
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err["error"]})
                return err

            if self.stop_event.is_set() or self._update_handoff_launched:
                return {"ok": False, "error": "Update is already in progress."}

            info = dict(self._last_update_info)
            latest_ver = str(info.get("latest_version") or "").strip()
            if info.get("status") != "available" or not latest_ver:
                err = {"ok": False, "error": "No verified update is currently available."}
                await self.broadcast_ui({"type": "update_status", "update": self._last_update_info})
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err["error"]})
                return err

            if not self.install_channel.can_auto_install:
                cmd = str(self.install_channel.upgrade_command or "").strip()
                rel_url = str(info.get("release_url") or "").strip()
                if rel_url:
                    with contextlib.suppress(Exception):
                        validate_update_url(rel_url)
                        await asyncio.to_thread(open_external_https_url, rel_url)
                toast = (
                    f"Run `{cmd}` or download v{latest_ver} from the release page."
                    if cmd
                    else f"Opened Simmy v{latest_ver} release page."
                )
                await self.broadcast_ui({"type": "update_status", "update": self._last_update_info})
                await self.broadcast_ui({"type": "toast", "ok": True, "message": toast})
                return {"ok": True, "mode": "external", "version": latest_ver}

            msi_url = str(info.get("msi_url") or "").strip()
            checksums_url = str(info.get("checksums_url") or "").strip()
            if not msi_url or not checksums_url:
                err = {"ok": False, "error": "Release metadata is missing verified MSI download URLs."}
                await self.broadcast_ui({"type": "update_status", "update": self._last_update_info})
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err["error"]})
                return err

            installing_info = {**info, "installing": True, "message": f"Downloading Simmy v{latest_ver}..."}
            self._last_update_info = installing_info
            await self.broadcast_ui({"type": "update_status", "update": installing_info})
            try:
                dl_fn = self._update_download_fn if callable(self._update_download_fn) else download_verified_msi
                dl_kwargs = _filter_supported_kwargs(
                    dl_fn,
                    {
                        "http_client": self._update_http_client,
                        "channel_info": self.install_channel,
                        "expected_sha256": str(info.get("msi_sha256") or ""),
                    },
                )
                msi_path = await dl_fn(
                    msi_url,
                    checksums_url,
                    latest_ver,
                    **dl_kwargs,
                )
                handoff_fn = self._update_handoff_fn if callable(self._update_handoff_fn) else spawn_msi_upgrade_handoff
                launched = await asyncio.to_thread(
                    handoff_fn,
                    msi_path,
                    channel_info=self.install_channel,
                )
            except (UpdateCheckError, Exception) as exc:
                err_msg = str(exc)[:180] or "Update download failed."
                reset_info = {**info, "installing": False}
                self._last_update_info = reset_info
                await self.broadcast_ui({"type": "update_status", "update": reset_info})
                await self.broadcast_ui({"type": "toast", "ok": False, "message": err_msg})
                return {"ok": False, "error": err_msg}

            if not launched:
                reset_info = {**info, "installing": False}
                self._last_update_info = reset_info
                await self.broadcast_ui({"type": "update_status", "update": reset_info})
                await self.broadcast_ui(
                    {"type": "toast", "ok": False, "message": "Could not launch Windows Installer handoff."}
                )
                return {"ok": False, "error": "Could not launch Windows Installer handoff."}

            self._update_handoff_launched = True
            await self.broadcast_ui(
                {"type": "toast", "ok": True, "message": f"Restarting Simmy to install v{latest_ver}..."}
            )
            self.request_shutdown()
            return {"ok": True, "mode": "msi_handoff", "version": latest_ver, "msi_path": str(msi_path)}

    async def _background_update_check_loop(self) -> None:
        """Clean up stale downloads and run one quiet 24h-throttled update check 25s after boot."""
        if self.install_channel.store_managed or self.install_channel.channel == "msix":
            return
        with contextlib.suppress(Exception):
            await asyncio.to_thread(cleanup_stale_updates)
        if not self.install_channel.can_self_check or not self.settings.get("check_updates", True):
            return
        try:
            await asyncio.wait_for(self.stop_event.wait(), timeout=25.0)
            return
        except asyncio.TimeoutError:
            pass
        if self.stop_event.is_set():
            return
        with contextlib.suppress(Exception):
            await self._handle_check_updates(manual=False)

    def _sync_volume_ducker_pids(self) -> None:
        ducker = self.volume_ducker
        if ducker is None:
            return
        pids = set(self.own_pids)
        if hasattr(ducker, "set_own_pids") and callable(ducker.set_own_pids):
            with contextlib.suppress(Exception):
                ducker.set_own_pids(pids)
        elif hasattr(ducker, "own_pids"):
            with contextlib.suppress(Exception):
                if isinstance(ducker.own_pids, set):
                    ducker.own_pids.update(pids)
                else:
                    ducker.own_pids = set(pids)
        if hasattr(ducker, "_own_pids") and isinstance(ducker._own_pids, set):
            with contextlib.suppress(Exception):
                ducker._own_pids.update(pids)

    def _duck_other_audio(self) -> None:
        if self.volume_ducker is None or not hasattr(self.volume_ducker, "duck"):
            return
        self._sync_volume_ducker_pids()
        with contextlib.suppress(Exception):
            self.volume_ducker.duck()

    # ------------------------------------------------------------ Live & audio
    async def _start_live(self, *, with_mic: bool) -> None:
        if self.brain_ws is None:
            return
        if self.live_on:
            if with_mic and not self.mic_on:
                if self._start_mic_device():
                    self.mic_on = True
                    self._duck_other_audio()
                    await self._capture_and_send_frame()
                    await self.emit_state("listening")
            return

        if with_mic:
            if self._start_mic_device():
                self.mic_on = True
                self._duck_other_audio()
            else:
                await self.emit_log("Microphone unavailable — continuing Gemini Live with typing + speakers.")
                self.mic_on = False

        self._ensure_speaker()
        await self._capture_and_send_frame()
        live_spec = f"gemini-live:{self.settings['live_model']}"
        await self._send_brain("live.start", provider=live_spec)
        await self.emit_state("listening" if self.mic_on else "thinking")

    async def _stop_mic(self) -> None:
        self._stop_mic_device()
        self.mic_on = False
        self.mic_level = 0.0
        if self.volume_ducker is not None and hasattr(self.volume_ducker, "restore"):
            with contextlib.suppress(Exception):
                self.volume_ducker.restore()
        if self.live_on and self.brain_ws is not None:
            await self._send_brain("input.audio.end")
        await self.emit_state("thinking" if self.task_active else "idle", mic_level=0.0)

    def _on_mic_chunk(self, chunk: bytes) -> None:
        if not chunk:
            return
        raw = bytes(chunk)
        if self._dictation_active and self.dictation.state == "recording":
            self.dictation.feed_pcm(raw)
            return
        self._mic_queue.put(raw)

    def _start_mic_device(self) -> bool:
        if self.mic is not None or self.full_duplex_audio is not None:
            return True
        # Drain any stale buffered chunks & reset adaptive voice gate state
        while True:
            try:
                self._mic_queue.get_nowait()
            except queue.Empty:
                break
        self._last_mic_voiced_at = 0.0
        self._mic_noise_floor = 0.0025
        self._mic_pre_roll.clear()
        if sys.platform == "win32" and (
            self.native is None or getattr(self.native, "__name__", "").endswith("win_native")
        ):
            try:
                engine = FullDuplexAudioEngine(
                    on_audio_frame=self._on_mic_chunk,
                    backchannel_filter=self.backchannel_filter,
                    input_device_id=self.settings.get("mic_device_id") or None,
                    output_device_id=self.settings.get("speaker_device_id") or None,
                )
                if engine.start(wait_ready_s=4.5) and getattr(engine, "backend_name", "none") != "none":
                    self.full_duplex_audio = engine
                    self.mic = engine
                    self._mic_sample_rate = int(getattr(engine, "sample_rate", 16000) or 16000)
                    self._sync_live_input_audio_rate()
                    return True
                if getattr(engine, "last_error", ""):
                    log.debug("FullDuplexAudioEngine did not start (%s); trying MicRecorder", engine.last_error)
                with contextlib.suppress(Exception):
                    engine.stop()
            except Exception as exc:
                log.debug("FullDuplexAudioEngine unavailable, falling back to MicRecorder: %s", exc)
        if self.native is None or not hasattr(self.native, "MicRecorder"):
            return False
        try:
            rec = self.native.MicRecorder(on_chunk=self._on_mic_chunk)
            rec.start()
            self.mic = rec
            self._mic_sample_rate = 24000
            self._sync_live_input_audio_rate()
            return True
        except Exception as exc:
            log.warning("MicRecorder failed: %s", exc)
            return False

    def _stop_mic_device(self) -> None:
        self._last_mic_voiced_at = 0.0
        self._mic_pre_roll.clear()
        if self.full_duplex_audio is not None:
            with contextlib.suppress(Exception):
                self.full_duplex_audio.stop()
            if self.mic is self.full_duplex_audio:
                self.mic = None
            self.full_duplex_audio = None
        if self.mic is None:
            return
        with contextlib.suppress(Exception):
            self.mic.stop()
        self.mic = None

    def _sync_live_input_audio_rate(self) -> None:
        """Keep in-process LiveAgent's input sample rate aligned with the active Windows mic."""
        if self._brain_transport_mode != "in_process":
            return
        sessions = getattr(self.hub, "sessions", None)
        if not isinstance(sessions, dict):
            return
        for sess in list(sessions.values()):
            live_agent = getattr(sess, "live", None)
            if live_agent is not None:
                live_agent.input_audio_rate = int(self._mic_sample_rate or 24000)

    def _restore_tts_volume(self) -> None:
        self._soft_ducked_at = 0.0
        if self.audio_engine is not None and hasattr(self.audio_engine, "set_tts_volume"):
            with contextlib.suppress(Exception):
                self.audio_engine.set_tts_volume(1.0)

    def _ensure_speaker(self) -> None:
        if self.speaker is not None:
            return
        if self._speaker_open_failed_at > 0.0 and (time.monotonic() - self._speaker_open_failed_at) < 10.0:
            return
        if self.native is None or not hasattr(self.native, "SpeakerPlayer"):
            return
        try:
            sp = self.native.SpeakerPlayer()
            sp.start()
            self.speaker = sp
            self._speaker_open_failed_at = 0.0
        except Exception as exc:
            self._speaker_open_failed_at = time.monotonic()
            log.warning("SpeakerPlayer unavailable: %s", exc)
            self.speaker = None

    def _flush_speaker(self) -> None:
        if self.speaker is not None:
            with contextlib.suppress(Exception):
                self.speaker.flush()
        self._restore_tts_volume()
        if self.backchannel_filter is not None and hasattr(self.backchannel_filter, "reset"):
            with contextlib.suppress(Exception):
                self.backchannel_filter.reset()
        self._speaker_guard_until = 0.0
        self._barge_in_streak = 0
        self._last_voice_out_at = 0.0

    def _is_speaker_playing(self) -> bool:
        if self.speaker is None:
            return False
        val = getattr(self.speaker, "is_speaking", False)
        return bool(val() if callable(val) else val)

    def _speaker_output_level(self) -> float:
        if self.speaker is None:
            return 0.0
        val = getattr(self.speaker, "output_level", 0.0)
        return float(val() if callable(val) else val)

    def _is_echo_guarded(self) -> bool:
        if not self.settings.get("echo_guard", True):
            return False
        now = time.monotonic()
        speaking = self._is_speaker_playing()
        recent = self._last_voice_out_at > 0 and (now - self._last_voice_out_at) <= SPEAKER_ECHO_TAIL_S
        if speaking or recent:
            self._speaker_guard_until = now + SPEAKER_ECHO_TAIL_S
            return True
        return now < self._speaker_guard_until

    def _pcm_rms(self, chunk: bytes) -> float:
        if self.native is not None and hasattr(self.native, "pcm16_rms"):
            try:
                return float(self.native.pcm16_rms(chunk))
            except Exception:
                pass
        n = len(chunk) // 2
        if n <= 0:
            return 0.0
        samples = struct.unpack(f"<{n}h", chunk[: n * 2])
        acc = sum(s * s for s in samples)
        return math.sqrt(acc / n) / 32768.0

    def _drain_mic_chunks(self) -> list[bytes]:
        chunks: list[bytes] = []
        while True:
            try:
                chunks.append(self._mic_queue.get_nowait())
            except queue.Empty:
                break
        return chunks

    async def _media_pump_loop(self) -> None:
        """Pump Echo-Guarded mic audio + on-demand screen frames to the local brain."""
        while not self.stop_event.is_set():
            try:
                if self.mic is not None and not (self.brain_ws is not None and self.live_on and self.mic_on):
                    self._drain_mic_chunks()

                if self.brain_ws is not None and self.live_on and self.mic_on and self.mic is not None:
                    chunks = self._drain_mic_chunks()
                    aec_backend = str(getattr(self.audio_engine, "backend_name", "") or "").lower()
                    hw_aec_active = aec_backend in ("aec_dmo", "aec")
                    echo_guarded = self._is_echo_guarded()
                    now_mic = time.monotonic()

                    # Watchdog: never let TTS stay soft-ducked at 15% after agent stops speaking or >1.5s.
                    agent_speaking = self._is_speaker_playing() or echo_guarded
                    if self._soft_ducked_at > 0.0 and (not agent_speaking or (now_mic - self._soft_ducked_at) >= 1.5):
                        self._restore_tts_volume()

                    async def _send_with_adaptive_gate(chunk_bytes: bytes, rms_val: float, now_ts: float) -> None:
                        gate_thresh = max(0.003, min(0.014, self._mic_noise_floor * 2.5))
                        was_open = self._last_mic_voiced_at > 0.0 and (now_ts - self._last_mic_voiced_at) <= 1.6
                        if rms_val >= gate_thresh:
                            if not was_open and self._mic_pre_roll:
                                for pre_chunk in list(self._mic_pre_roll):
                                    await self._send_audio_chunk(pre_chunk)
                                self._mic_pre_roll.clear()
                            self._last_mic_voiced_at = now_ts
                            await self._send_audio_chunk(chunk_bytes)
                        else:
                            # Slowly adapt ambient noise floor on quiet frames
                            self._mic_noise_floor = max(
                                0.0015, min(0.012, self._mic_noise_floor * 0.98 + rms_val * 0.02)
                            )
                            if was_open:
                                await self._send_audio_chunk(chunk_bytes)
                            else:
                                self._mic_pre_roll.append(chunk_bytes)

                    if hw_aec_active:
                        self._barge_in_streak = 0
                        new_level = 0.0
                        for chunk in chunks:
                            rms = self._pcm_rms(chunk)
                            new_level = rms
                            if self.backchannel_filter is not None:
                                vad_act = self.backchannel_filter.on_vad_frame(
                                    rms,
                                    agent_speaking=agent_speaking,
                                )
                                if (
                                    vad_act == BargeInAction.SOFT_DUCK.value
                                    and self.audio_engine is not None
                                    and hasattr(self.audio_engine, "set_tts_volume")
                                ):
                                    with contextlib.suppress(Exception):
                                        self.audio_engine.set_tts_volume(self.backchannel_filter.soft_duck_volume)
                                        self._soft_ducked_at = now_mic
                            await _send_with_adaptive_gate(chunk, rms, now_mic)
                    elif echo_guarded:
                        # Non-AEC fallback: do NOT run BackchannelFilter soft-ducking on uncancelled
                        # speaker echo (would permanently duck TTS to 15%). Require loud near-field barge-in.
                        sp_lvl = self._speaker_output_level()
                        thresh = max(0.16, sp_lvl * 1.9 + 0.05)
                        barged_in = False
                        last_rms = 0.0
                        for chunk in chunks:
                            if barged_in:
                                last_rms = self._pcm_rms(chunk)
                                self._last_mic_voiced_at = now_mic
                                await self._send_audio_chunk(chunk)
                                continue
                            rms = self._pcm_rms(chunk)
                            if rms >= thresh:
                                self._barge_in_streak += 1
                                if self._barge_in_streak >= 2:
                                    self._flush_speaker()
                                    self._barge_in_streak = 0
                                    self._last_mic_voiced_at = now_mic
                                    self._drop_audio_until = now_mic + 0.6
                                    barged_in = True
                                    last_rms = rms
                                    await self._send_audio_chunk(chunk)
                            else:
                                self._barge_in_streak = 0
                        new_level = last_rms if barged_in else 0.0
                    else:
                        self._barge_in_streak = 0
                        new_level = 0.0
                        for chunk in chunks:
                            rms = self._pcm_rms(chunk)
                            new_level = rms
                            await _send_with_adaptive_gate(chunk, rms, now_mic)

                    now = time.monotonic()
                    if abs(new_level - self.mic_level) > 0.015 or (now - self._last_mic_ui_push) >= 0.08:
                        self.mic_level = new_level
                        self._last_mic_ui_push = now
                        await self.broadcast_ui(self.state_payload())

                # Periodic screen frames ONLY while mic is live or a task is actively running
                should_capture = (self.mic_on or self.task_active) and not self.paused and self.brain_ws is not None
                if should_capture:
                    interval = 1.0 if self.live_on else 1.2
                    if (time.monotonic() - self._last_frame_at) >= interval:
                        await self._capture_and_send_frame()

                await asyncio.sleep(0.025 if (self.mic_on or self.task_active) else 0.08)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                log.debug("media pump tick error: %s", exc)
                await asyncio.sleep(0.1)

    async def _send_audio_chunk(self, pcm: bytes) -> None:
        if self.brain_ws is None or not pcm:
            return
        payload_pcm = pcm
        if self._brain_transport_mode == "in_process":
            self._sync_live_input_audio_rate()
        elif self._mic_sample_rate != 24000:
            from .live.base import resample_pcm16

            payload_pcm = resample_pcm16(pcm, self._mic_sample_rate, 24000)
        self._audio_seq += 1
        header = HEADER.pack(2, time.monotonic() - self._epoch, self._audio_seq)
        await self.brain_ws.send(header + payload_pcm)

    # -------------------------------------------------------- Screen capture
    def _ensure_capture(self) -> Any:
        if self.capture is not None:
            return self.capture
        if self.native is not None and hasattr(self.native, "WinScreenCapture"):
            try:
                self.capture = self.native.WinScreenCapture()
                return self.capture
            except Exception as exc:
                log.warning("WinScreenCapture init failed: %s", exc)
        return None

    @staticmethod
    def _extract_jpeg_bytes(grabbed: Any) -> bytes:
        if not grabbed:
            return b""
        if isinstance(grabbed, tuple):
            return bytes(grabbed[0]) if grabbed[0] else b""
        if isinstance(grabbed, (bytes, bytearray)):
            return bytes(grabbed)
        return bytes(getattr(grabbed, "jpeg", b""))

    async def _capture_and_send_frame(self) -> bool:
        if self.brain_ws is None:
            return False
        cap = self._ensure_capture()
        if cap is None:
            return False
        try:
            grabbed = await asyncio.to_thread(cap.grab)
        except Exception as exc:
            log.debug("screen grab failed: %s", exc)
            return False
        if not grabbed:
            return False

        jpeg: bytes
        width, height = self._last_frame_size
        disp_rect = self._last_display_rect
        if isinstance(grabbed, tuple):
            jpeg = bytes(grabbed[0])
            if len(grabbed) >= 3:
                width, height = int(grabbed[1]), int(grabbed[2])
            if len(grabbed) >= 4 and isinstance(grabbed[3], tuple) and len(grabbed[3]) == 4:
                disp_rect = (int(grabbed[3][0]), int(grabbed[3][1]), int(grabbed[3][2]), int(grabbed[3][3]))
        elif isinstance(grabbed, (bytes, bytearray)):
            jpeg = bytes(grabbed)
        else:
            jpeg = bytes(getattr(grabbed, "jpeg", b""))
            width = int(getattr(grabbed, "width", width))
            height = int(getattr(grabbed, "height", height))

        if not jpeg:
            return False

        self._frame_seq += 1
        self._last_frame_at = time.monotonic()
        self._last_frame_size = (width, height)
        self._last_display_rect = disp_rect
        self._last_frame_jpeg = jpeg
        header = HEADER.pack(1, self._last_frame_at - self._epoch, self._frame_seq)
        await self.brain_ws.send(header + jpeg)
        await self._send_brain(
            "media.frame.meta",
            seq=self._frame_seq,
            display=1,
            scale=self._display[4],
            region=[int(disp_rect[0]), int(disp_rect[1]), int(disp_rect[2]), int(disp_rect[3])],
        )
        return True

    # ------------------------------------------------------- Brain transport
    async def _send_brain(self, _event_type: str, /, **data: Any) -> None:
        if self.brain_ws is None:
            return
        await self.brain_ws.send(json.dumps({"type": _event_type, "data": data}, allow_nan=False))

    async def _brain_client_loop(self) -> None:
        """Connect directly to `self.hub.websocket` over zero-copy InProcessTransport."""
        self._brain_transport_mode = "in_process"
        while not self.stop_event.is_set():
            client_end, server_end = InProcessTransport.pair(path="/v1/session")

            async def _run_hub_session(srv: Any = server_end) -> None:
                try:
                    await self.hub.websocket(srv)
                finally:
                    await srv.close()

            hub_task = asyncio.create_task(_run_hub_session())
            try:
                self.brain_ws = client_end
                mode = "drive"
                x, y, w, h, scale = self._display
                await self._send_brain(
                    "session.create",
                    platform="windows",
                    modes=["drive"],
                    mode=mode,
                    drive_consent=True,
                    capabilities=["ax.query", "live", "voice.out", "draw"],
                    target_app=self.settings["target_app"] or None,
                    displays=[{"id": 1, "x": x, "y": y, "width": w, "height": h, "scale": scale}],
                )
                if self.settings.get("custom_instructions"):
                    await self._send_brain("memory.set", text=self.settings["custom_instructions"])

                async for raw in client_end:
                    if self.stop_event.is_set():
                        break
                    if isinstance(raw, (bytes, bytearray)):
                        self._handle_brain_binary(bytes(raw))
                    else:
                        await self._handle_brain_event(json.loads(raw))
            except asyncio.CancelledError:
                break
            except Exception as exc:
                if not self.stop_event.is_set():
                    log.debug("brain client reconnect after: %s", exc)
            finally:
                self.brain_ws = None
                self.brain_ready = False
                self.live_on = False
                self._stop_mic_device()
                self.mic_on = False
                self.mic_level = 0.0
                self.task_active = False
                if self.volume_ducker is not None and hasattr(self.volume_ducker, "restore"):
                    with contextlib.suppress(Exception):
                        self.volume_ducker.restore()
                with contextlib.suppress(Exception):
                    await client_end.close()
                if not hub_task.done():
                    hub_task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await hub_task
            if not self.stop_event.is_set():
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.stop_event.wait(), timeout=0.4)

    def _handle_brain_binary(self, payload: bytes) -> None:
        if len(payload) < HEADER.size:
            return
        kind, _ts, _seq = HEADER.unpack_from(payload)
        body = payload[HEADER.size :]
        if kind == 3 and body and self.live_on:
            if self.settings.get("mute_replies", False):
                return
            if self._drop_audio_until > 0.0 and time.monotonic() < self._drop_audio_until:
                return
            self._last_voice_out_at = time.monotonic()
            self._ensure_speaker()
            if self.speaker is not None:
                out_pcm = body
                engine = self.audio_engine
                if engine is not None:
                    try:
                        tts_vol = float(getattr(engine, "tts_volume", 1.0))
                    except (TypeError, ValueError):
                        tts_vol = 1.0
                    if 0.0 <= tts_vol < 0.999:
                        out_pcm = _scale_pcm16(body, tts_vol)
                with contextlib.suppress(Exception):
                    self.speaker.play(out_pcm)

    def _classify_user_barge_in(
        self,
        transcript: str,
        *,
        duration_ms: float | None = None,
        server_interrupted: bool = False,
    ) -> str:
        """Classify user speech against BackchannelFilter, returning a BargeInAction value."""
        if duration_ms is None:
            if self._user_speech_started_at > 0.0:
                eff_dur = max(0.0, (time.monotonic() - self._user_speech_started_at) * 1000.0)
            else:
                eff_dur = 0.0
        else:
            eff_dur = max(0.0, float(duration_ms))
        if self.backchannel_filter is None:
            return BargeInAction.BARGE_IN.value
        return str(
            self.backchannel_filter.classify_utterance(
                transcript,
                eff_dur,
                server_interrupted=bool(server_interrupted),
            )
        )

    async def _handle_brain_event(self, event: dict[str, Any]) -> None:
        kind = event.get("type", "")
        data = event.get("data") or {}
        self._last_activity_at = time.monotonic()

        if kind == "session.created":
            self.brain_ready = True
            await self.broadcast_ui(self.init_payload())
            await self.emit_state("idle", action_status="")
        elif kind == "computer.label.updated":
            label = str(data.get("label") or "")
            mapped = {
                "Thinking": "thinking",
                "Working": "working",
                "Waiting for you": "approval",
                "Paused": "paused",
                "Listening": "listening" if self.mic_on else ("thinking" if self.task_active else "idle"),
            }.get(label, "idle")
            if mapped == "paused":
                self.paused = True
                self.task_active = False
            if mapped == "working":
                await self.emit_state(mapped)
            else:
                await self.emit_state(mapped, action_status="")
        elif kind == "computer.commands":
            await self._handle_computer_commands(data)
        elif kind == "ax.query":
            await self._handle_ax_query(data)
        elif kind == "confirm.request":
            asyncio.create_task(self._handle_confirm_request(data))
        elif kind == "live.transcript":
            role = str(data.get("role") or "agent")
            text = str(data.get("text") or "")
            is_final = bool(data.get("final", data.get("is_final", False)))
            if role == "user" and is_final and text.strip():
                if (
                    self._is_speaker_playing()
                    or data.get("interrupted") is not None
                    or data.get("duration_ms") is not None
                ):
                    action = self._classify_user_barge_in(
                        text,
                        duration_ms=data.get("duration_ms"),
                        server_interrupted=bool(data.get("interrupted", False)),
                    )
                    if action == BargeInAction.BACKCHANNEL_RESTORE.value:
                        self._restore_tts_volume()
                    elif action == BargeInAction.BARGE_IN.value and (
                        self._is_speaker_playing() or bool(data.get("interrupted", False))
                    ):
                        self._flush_speaker()
            if role == "agent" and is_final:
                self.task_active = False
                self._restore_tts_volume()
                await self.emit_state("listening" if self.mic_on else "idle", action_status="")
            if is_final and text.strip():
                self.append_chat_history(role, text)
            await self.broadcast_ui({"type": "transcript", "role": role, "text": text, "final": is_final})
        elif kind == "say":
            text = str(data.get("text") or "").strip()
            if text:
                if not self.live_on:
                    contradiction = check_answer_contradiction(text)
                    if contradiction:
                        log.warning("Track A contradiction in say event: %s", contradiction)
                        await self.emit_log(f"Consistency warning: {contradiction}")
                self.append_chat_history("assistant", text)
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": text, "final": True})
        elif kind == "live.state":
            on = bool(data.get("on", False))
            err = data.get("error")
            self.live_on = on
            if err:
                self.live_error = str(err)
                self._live_error_at = time.monotonic()
                await self.emit_log(f"Live: {err}")
                rl = detect_rate_limit_cooldown("rate_limit" if "429" in str(err) else "live", str(err))
                if rl:
                    await self.broadcast_ui({"type": "cooldown", "seconds": rl[0], "reason": rl[1]})
            if not on:
                self._flush_speaker()
                self._stop_mic_device()
                self.mic_on = False
                self.mic_level = 0.0
                if self.volume_ducker is not None and hasattr(self.volume_ducker, "restore"):
                    with contextlib.suppress(Exception):
                        self.volume_ducker.restore()
                if self._suppress_live_stop_idle:
                    self._suppress_live_stop_idle = False
                    if self.task_active:
                        await self.emit_state("thinking", action_status="", mic_level=0.0)
                    return
                self.task_active = False
                pending = self.pending_text_after_live
                self.pending_text_after_live = None
                if pending and self.brain_ws is not None:
                    self.task_active = True
                    await self.emit_state("thinking", action_status="")
                    await self._send_brain("input.text.append", text=pending)
                    return
                await self.emit_state("idle", action_status="", mic_level=0.0)
            else:
                self._suppress_live_stop_idle = False
                self.live_error = None
                self._live_error_at = 0.0
                pending = self.pending_text_after_live
                self.pending_text_after_live = None
                if pending and self.brain_ws is not None:
                    self.task_active = True
                    await self.emit_state("thinking", action_status="")
                    await self._send_brain("input.text.append", text=pending)
                else:
                    await self.emit_state("listening" if self.mic_on else "idle")
        elif kind == "live.activity":
            interrupted = data.get("interrupted") is True
            who = str(data.get("who") or "")
            active = bool(data.get("active", False))
            transcript_hint = str(data.get("transcript") or data.get("text") or "").strip()
            if who == "user" and active and self._user_speech_started_at <= 0.0:
                self._user_speech_started_at = time.monotonic()
            should_flush = False
            if interrupted or (who == "user" and active and not self.settings.get("echo_guard", True)):
                if transcript_hint and self.backchannel_filter is not None:
                    action = self._classify_user_barge_in(
                        transcript_hint,
                        duration_ms=data.get("duration_ms"),
                        server_interrupted=interrupted,
                    )
                    should_flush = action != BargeInAction.BACKCHANNEL_RESTORE.value
                else:
                    should_flush = True
            if who == "user" and not active:
                self._user_speech_started_at = 0.0
            if who == "agent" and not active:
                self.task_active = False
                self._restore_tts_volume()
                await self.emit_state("listening" if self.mic_on else "idle", action_status="")
            if should_flush:
                self._flush_speaker()
        elif kind == "task.updated":
            st = str(data.get("state") or "")
            if st == "active":
                self.task_active = True
            elif st == "done":
                self.task_active = False
                await self.emit_state("listening" if self.mic_on else "happy", action_status="")
            elif st == "stopped":
                self.task_active = False
                await self.emit_state("listening" if self.mic_on else "paused", action_status="")
        elif kind == "ink.draw":
            if self.settings.get("overlays_enabled", True) and self.overlay is not None:
                params = data.get("params") or {}
                if data.get("shape") == "rect" and all(k in params for k in ("x", "y", "w", "h")):
                    self._apply_overlay_command(
                        f"box {params['x']} {params['y']} {params['w']} {params['h']} color={data.get('color', '#F5F5F7')}",
                        ttl_ms=int(data.get("ttl_ms", 1200)),
                    )
                    await self.emit_overlay_count()
        elif kind == "error":
            code = str(data.get("code") or "brain")
            message = str(data.get("message") or "")
            await self.emit_log(f"Brain ({code}): {message}")
            rl = detect_rate_limit_cooldown(code, message)
            if rl:
                await self.broadcast_ui({"type": "cooldown", "seconds": rl[0], "reason": rl[1]})
            if code != "audio":
                self.task_active = False
                await self.emit_state("error", action_status="")

    # -------------------------------------------------- Command execution
    async def _handle_computer_commands(self, data: dict[str, Any]) -> None:
        cmds = data.get("cmds") or []
        if not cmds:
            return

        skip_verbs = {"say", "done", "note", "task", "inspect", "label", "clear"}
        primary = next(
            (c for c in cmds if (str(c.get("line") or "").strip().split()[:1] or [""])[0].lower() not in skip_verbs),
            cmds[0],
        )
        await self.emit_state("working", action_status=describe_action_line(str(primary.get("line") or "")))

        has_mutating_batch = any(
            (str(c.get("line") or "").strip().split()[:1] or [""])[0].lower() in MUTATING for c in cmds
        )

        results: list[dict[str, Any]] = []
        has_window_change = False
        has_mutating = False
        overlay_touched = False

        hook_activated = False
        if has_mutating_batch and self.takeover_hook is not None and hasattr(self.takeover_hook, "activate"):
            with contextlib.suppress(Exception):
                self.takeover_hook.activate()
                hook_activated = True
        try:
            for item in cmds:
                cmd_id = str(item.get("cmd_id") or "")
                line = str(item.get("line") or "").strip()
                mode = "drive"
                ok, err, did_mutate, did_win, did_overlay = await self._execute_single_command(line, mode)
                has_mutating = has_mutating or did_mutate
                has_window_change = has_window_change or did_win
                overlay_touched = overlay_touched or did_overlay
                results.append({"cmd_id": cmd_id, "at": time.monotonic() - self._epoch, "ok": ok, "error": err})
        finally:
            if hook_activated and self.takeover_hook is not None and hasattr(self.takeover_hook, "deactivate"):
                with contextlib.suppress(Exception):
                    self.takeover_hook.deactivate()

        await self._send_brain("computer.command.results", results=results)
        if overlay_touched:
            await self.emit_overlay_count()

        if has_mutating and not self.paused:
            await asyncio.sleep(0.45 if has_window_change else 0.22)
            await self._capture_and_send_frame()

    def _frame_to_screen(self, fx: float, fy: float) -> tuple[int, int]:
        """Map frame-space coordinates `(fx, fy)` to physical virtual-screen `(sx, sy)`."""
        fw, fh = self._last_frame_size
        d_left, d_top, d_w, d_h = self._last_display_rect
        sx = int(round(d_left + (float(fx) / float(max(1, fw))) * float(max(1, d_w))))
        sy = int(round(d_top + (float(fy) / float(max(1, fh))) * float(max(1, d_h))))
        return sx, sy

    async def _execute_single_command(
        self,
        line: str,
        mode: str,
    ) -> tuple[bool, str, bool, bool, bool]:
        """Execute one Protocol v1 line. Returns (ok, error, mutating, window_change, overlay_touched)."""
        trimmed = (line or "").strip()
        if trimmed and self.negation_lock.locked and not trimmed.startswith(("#", "//")):
            toks = trimmed.split(None, 1)
            first_tok = toks[0].lower()
            rest_tok = toks[1].strip() if len(toks) > 1 else ""
            non_mutating_verbs = {
                "say",
                "done",
                "note",
                "task",
                "inspect",
                "wait",
                "ink",
                "point",
                "point_at",
                "el_point",
            } | set(ALL_DRAW_VERBS)
            if first_tok not in non_mutating_verbs:
                neg_args: dict[str, Any] = {"line": trimmed}
                target_el: dict[str, Any] | None = None
                if first_tok not in ("type", "write"):
                    m_ref = re.search(r'@(?:"([^"]+)"|\'([^\']+)\')', rest_tok)
                    if m_ref:
                        lbl = (m_ref.group(1) or m_ref.group(2) or "").strip()
                        if lbl:
                            neg_args["target"] = lbl
                            target_el = {"name": lbl, "title": lbl}
                    else:
                        q_tgt = _extract_first_quoted_or_arg(rest_tok)
                        if q_tgt and (rest_tok.startswith(('"', "'")) or first_tok in ("close", "focus_win")):
                            neg_args["target"] = q_tgt
                            target_el = {"name": q_tgt, "title": q_tgt}
                blocked_reason = self.negation_lock.check_action("act", neg_args, target_element=target_el)
                if blocked_reason:
                    await self.emit_log(f"Action blocked (NegationLock): {blocked_reason}")
                    return False, blocked_reason, False, False, False

        fw, fh = self._last_frame_size
        parsed = parse_line(line, width=fw, height=fh)
        if parsed is None:
            return True, "", False, False, False
        if isinstance(parsed, Rejected):
            return False, f"bad_command: {parsed.reason}", False, False, False

        verb = parsed.verb
        args = parsed.args

        if verb in ("say", "done", "note", "task", "inspect"):
            return True, "", False, False, False
        if verb == "wait":
            await asyncio.sleep(max(0.0, min(10.0, float(args.get("ms", 100)) / 1000.0)))
            return True, "", False, False, False

        # Draw / guide overlay verbs
        if verb in ALL_DRAW_VERBS or verb in ("point_at", "el_point"):
            if not self.settings.get("overlays_enabled", True):
                return True, "", False, False, False
            ttl_ms = int(float(self.settings.get("overlay_ttl_s", 6.0)) * 1000)
            ok, err = self._apply_overlay_command(line, ttl_ms=ttl_ms)
            if verb == "stroke" and isinstance(args.get("pts"), list) and args["pts"]:
                px, py = args["pts"][-1]
                self._show_simmy_cursor(px, py, label="Drawing", frame_coords=True)
            return ok, err or "", False, False, True

        # Simmy desktop host executes directly in Control (drive) mode.
        if mode == "dry-run":
            return True, "", False, False, False

        # Smart UIPI pre-check: exempt window-management / app-switching verbs from fg_hwnd UIPI,
        # and for coordinate actions inspect the actual window under the mapped screen point.
        uipi_exempt = ("open", "url", "focus_win", "arrange", "close", "media")
        coord_verbs = ("click", "double", "drag", "drag_path", "move", "scroll")
        if verb in MUTATING and verb not in uipi_exempt:
            target_hwnd = 0
            if verb in coord_verbs:
                pt_xy: tuple[float, float] | None = None
                if "x" in args and "y" in args:
                    pt_xy = (float(args["x"]), float(args["y"]))
                elif "x1" in args and "y1" in args:
                    pt_xy = (float(args["x1"]), float(args["y1"]))
                elif verb == "drag_path" and isinstance(args.get("points"), list) and args["points"]:
                    first_pt = args["points"][0]
                    if isinstance(first_pt, (list, tuple)) and len(first_pt) >= 2:
                        pt_xy = (float(first_pt[0]), float(first_pt[1]))
                if pt_xy is not None:
                    sx, sy = self._frame_to_screen(pt_xy[0], pt_xy[1])
                    hwnd_at_pt = getattr(win_capture, "hwnd_at_point", None)
                    if callable(hwnd_at_pt):
                        with contextlib.suppress(Exception):
                            target_hwnd = int(hwnd_at_pt(sx, sy) or 0)
            if not target_hwnd:
                target_hwnd = self._get_target_foreground_hwnd()
            if target_hwnd:
                uipi = check_uipi_access(target_hwnd)
                if getattr(uipi, "blocked", False):
                    reason = str(
                        getattr(uipi, "reason", "") or "Target window runs elevated and blocks input injection (UIPI)."
                    )
                    await self.emit_log(f"Input blocked (UIPI): {reason}")
                    return False, reason, False, False, False

        # DisplayFrameFence staleness check before executing coordinate actions.
        if verb in coord_verbs and self.capture is not None:
            stale_fn = getattr(self.capture, "is_frame_stale", None)
            if not callable(stale_fn):
                fence = getattr(self.capture, "fence", None)
                stale_fn = getattr(fence, "is_stale", None) if fence is not None else None
            if callable(stale_fn):
                try:
                    fg_for_fence = self._get_target_foreground_hwnd() or None
                    try:
                        stale_res = stale_fn(current_hwnd=fg_for_fence)
                    except TypeError:
                        stale_res = stale_fn()
                    if isinstance(stale_res, tuple):
                        is_stale = bool(stale_res[0])
                        stale_reason = str(stale_res[1]) if len(stale_res) > 1 else "stale"
                    else:
                        is_stale = bool(stale_res)
                        stale_reason = "stale"
                    if is_stale:
                        self._stale_frame_refreshes += 1
                        log.debug("DisplayFrameFence stale before %s (%s); refreshing frame", verb, stale_reason)
                        if self.brain_ws is not None:
                            await self._capture_and_send_frame()
                        elif hasattr(self.capture, "grab"):
                            with contextlib.suppress(Exception):
                                grabbed = await asyncio.to_thread(self.capture.grab)
                                fresh = self._extract_jpeg_bytes(grabbed)
                                if fresh:
                                    self._last_frame_jpeg = fresh
                except Exception as exc:
                    log.debug("DisplayFrameFence check error: %s", exc)

        # Cooperative yield check: if human moved mouse/typed within 250 ms, yield politely
        if verb in MUTATING and verb not in uipi_exempt:
            if should_yield_to_human(250):
                await asyncio.sleep(0.28)
                if should_yield_to_human(250):
                    await self.emit_log("Yielding to active user input.")
                    return False, "Yielded to active user input.", False, False, False

        # Show floating Simmy Bot cursor companion / DirectComposition ghost cursor + click ripples
        if verb in ("click", "double", "move") and "x" in args and "y" in args:
            self._show_simmy_cursor(
                args["x"],
                args["y"],
                label="Clicking" if verb != "move" else "Moving",
                frame_coords=True,
            )
            if verb in ("click", "double"):
                self._trigger_click_ripple(args["x"], args["y"], frame_coords=True)
        elif verb == "drag" and all(k in args for k in ("x1", "y1", "x2", "y2")):
            self._show_simmy_cursor(args["x2"], args["y2"], label="Dragging", frame_coords=True)
        elif verb == "drag_path" and args.get("points"):
            px, py = args["points"][-1]
            self._show_simmy_cursor(px, py, label="Dragging", frame_coords=True)

        driver = self._ensure_input_driver()
        if driver is None:
            return False, "input driver unavailable", False, False, False

        before_arrange_snapshot = self._capture_window_undo_snapshot() if verb == "arrange" else None

        speed = str(self.settings.get("action_speed", "balanced"))
        ok, _info, err = await asyncio.to_thread(
            driver.execute_line,
            line,
            fw,
            fh,
            self._last_display_rect,
            speed,
            mode,
        )
        if ok and verb in MUTATING:
            self._last_own_input_at = time.monotonic()
        if verb == "arrange" and ok:
            self._record_window_geometry_undo(
                before_arrange_snapshot,
                str(args.get("text") or "_active"),
                str(args.get("layout") or ""),
            )
        is_win = verb in ("open", "close", "url", "focus_win", "arrange")
        is_mut = verb in MUTATING
        return bool(ok), str(err or ""), is_mut, is_win, False

    def _ensure_input_driver(self) -> Any:
        if self.input_driver is not None:
            return self.input_driver
        if self.native is not None and hasattr(self.native, "WinInputDriver"):
            try:
                self.input_driver = self.native.WinInputDriver(exclude_pids=set(self.own_pids))
                return self.input_driver
            except Exception as exc:
                log.warning("WinInputDriver init failed: %s", exc)
        return None

    def _release_all_input(self) -> None:
        if self.input_driver is not None:
            with contextlib.suppress(Exception):
                self.input_driver.release_all()

    # --------------------------------------------------------- Overlay helpers
    def _apply_overlay_command(self, line: str, *, ttl_ms: int = 6000) -> tuple[bool, str | None]:
        if self.overlay is None:
            return True, None
        fw, fh = self._last_frame_size
        if hasattr(self.overlay, "apply_draw_line"):
            return self.overlay.apply_draw_line(line, fw, fh, self._last_display_rect, ttl_ms=ttl_ms)
        parsed = parse_line(line, width=fw, height=fh)
        if parsed is None or isinstance(parsed, Rejected):
            return True, None
        if parsed.verb == "clear":
            with contextlib.suppress(Exception):
                self.overlay.clear()
            return True, None
        if hasattr(self.overlay, "add_annotation"):
            args = parsed.args
            color = str(args.get("color") or "#F5F5F7")
            text = str(args.get("label") or args.get("text") or "")
            if all(k in args for k in ("x", "y", "w", "h")):
                x0, y0 = self._frame_to_screen(args["x"], args["y"])
                x1, y1 = self._frame_to_screen(args["x"] + args["w"], args["y"] + args["h"])
                rect = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            elif all(k in args for k in ("x1", "y1", "x2", "y2")):
                x0, y0 = self._frame_to_screen(args["x1"], args["y1"])
                x1, y1 = self._frame_to_screen(args["x2"], args["y2"])
                rect = (min(x0, x1), min(y0, y1), max(x0, x1), max(y0, y1))
            elif "x" in args and "y" in args:
                cx, cy = self._frame_to_screen(args["x"], args["y"])
                rect = (cx - 40, cy - 20, cx + 40, cy + 20)
            else:
                dx, dy, dw, dh, _ = self._display
                rect = (dx + dw // 2 - 140, dy + dh // 2 - 40, dx + dw // 2 + 140, dy + dh // 2 + 40)
            with contextlib.suppress(Exception):
                self.overlay.add_annotation(parsed.verb, rect, text=text, color=color, ttl_ms=ttl_ms)
        return True, None

    def _show_simmy_cursor(self, x: float, y: float, *, label: str = "", frame_coords: bool = False) -> None:
        if self.overlay is None or not self.settings.get("overlays_enabled", True):
            return
        if hasattr(self.overlay, "move_cursor"):
            with contextlib.suppress(Exception):
                sx, sy = self._frame_to_screen(x, y) if frame_coords else (int(round(x)), int(round(y)))
                self.overlay.move_cursor(sx, sy, label=label)
                return
        if hasattr(self.overlay, "show_action_bot"):
            with contextlib.suppress(Exception):
                if frame_coords:
                    fw, fh = self._last_frame_size
                    self.overlay.show_action_bot(
                        x,
                        y,
                        label=label,
                        ttl_ms=1400,
                        frame_w=fw,
                        frame_h=fh,
                        display_rect=self._last_display_rect,
                    )
                else:
                    self.overlay.show_action_bot(x, y, label=label, ttl_ms=1400)

    def _trigger_click_ripple(self, x: float, y: float, *, frame_coords: bool = False) -> None:
        if self.overlay is None or not self.settings.get("overlays_enabled", True):
            return
        if hasattr(self.overlay, "click_ripple"):
            with contextlib.suppress(Exception):
                sx, sy = self._frame_to_screen(x, y) if frame_coords else (int(round(x)), int(round(y)))
                self.overlay.click_ripple(sx, sy)

    def _clear_overlays_local(self) -> None:
        self._overlay_count = 0
        if self.overlay is not None:
            with contextlib.suppress(Exception):
                self.overlay.clear()

    # ------------------------------------------------------------ AX & Confirm
    async def _handle_ax_query(self, data: dict[str, Any]) -> None:
        query_id = str(data.get("query_id") or "")
        fw, fh = self._last_frame_size
        result: dict[str, Any] = {
            "query_id": query_id,
            "app": None,
            "frame": [fw, fh],
            "windows": [],
            "elements": [],
        }
        if self.native is not None and hasattr(self.native, "query_foreground_ax"):
            try:
                app_label, elements = await asyncio.to_thread(
                    self.native.query_foreground_ax,
                    fw,
                    fh,
                    self._last_display_rect,
                    set(self.own_pids),
                )
                result["app"] = app_label
                if isinstance(elements, list):
                    result["elements"] = elements
            except Exception as exc:
                log.debug("query_foreground_ax error: %s", exc)
        await self._send_brain("ax.result", **result)

    def _get_target_foreground_hwnd(self) -> int:
        """Return the active target window HWND (excluding Simmy's own UI window)."""
        fg = 0
        if self.native is not None and hasattr(self.native, "foreground_hwnd"):
            with contextlib.suppress(Exception):
                fg = int(self.native.foreground_hwnd() or 0)
        elif sys.platform == "win32":
            user32 = _get_win_user32()
            if user32 is not None and hasattr(user32, "GetForegroundWindow"):
                with contextlib.suppress(Exception):
                    fg = int(user32.GetForegroundWindow() or 0)
        if fg and fg == self.ui_hwnd and self.prev_foreground_hwnd:
            return int(self.prev_foreground_hwnd)
        return int(fg or self.prev_foreground_hwnd or 0)

    async def _capture_approval_fingerprint(self) -> ScreenFingerprint:
        """Capture target window identity, xywh geometry, and visual hash without blocking the loop."""
        hwnd = self._get_target_foreground_hwnd()
        pid = 0
        title = ""
        rect: tuple[int, int, int, int] = (0, 0, 0, 0)

        if hwnd and self.native is not None:
            if hasattr(self.native, "get_window_rect_phys"):
                with contextlib.suppress(Exception):
                    raw_rect = self.native.get_window_rect_phys(hwnd)
                    if isinstance(raw_rect, (tuple, list)) and len(raw_rect) == 4:
                        rect = (int(raw_rect[0]), int(raw_rect[1]), max(0, int(raw_rect[2])), max(0, int(raw_rect[3])))
            if hasattr(self.native, "get_window_title"):
                with contextlib.suppress(Exception):
                    title = str(self.native.get_window_title(hwnd) or "")
            if hasattr(self.native, "get_window_pid"):
                with contextlib.suppress(Exception):
                    pid = int(self.native.get_window_pid(hwnd) or 0)

        if hwnd and sys.platform == "win32":
            user32 = _get_win_user32()
            if user32 is not None:
                with contextlib.suppress(Exception):
                    import ctypes
                    from ctypes import wintypes

                    if not pid:
                        dw_pid = wintypes.DWORD(0)
                        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(dw_pid))
                        pid = int(dw_pid.value)
                    if not title:
                        tlen = user32.GetWindowTextLengthW(hwnd)
                        if tlen > 0:
                            buf = ctypes.create_unicode_buffer(tlen + 1)
                            user32.GetWindowTextW(hwnd, buf, tlen + 1)
                            title = buf.value
                    if rect == (0, 0, 0, 0) and hasattr(user32, "GetWindowRect"):
                        rc = wintypes.RECT()
                        if user32.GetWindowRect(hwnd, ctypes.byref(rc)):
                            # Normalize Win32 RECT (left, top, right, bottom) consistently to xywh.
                            rect = (
                                int(rc.left),
                                int(rc.top),
                                max(0, int(rc.right) - int(rc.left)),
                                max(0, int(rc.bottom) - int(rc.top)),
                            )

        fw, fh = self._last_frame_size
        disp_origin_x, disp_origin_y = int(self._display[0]), int(self._display[1])
        phys_w = max(1, int(self._display[2]))
        phys_h = max(1, int(self._display[3]))
        if self._last_display_rect != (0, 0, 1920, 1080) or self._display[:4] == (0, 0, 1920, 1080):
            disp_origin_x = int(self._last_display_rect[0])
            disp_origin_y = int(self._last_display_rect[1])
            phys_w = max(1, int(self._last_display_rect[2]))
            phys_h = max(1, int(self._last_display_rect[3]))

        jpeg_bytes = self._last_frame_jpeg
        if self.capture is not None and hasattr(self.capture, "grab"):
            with contextlib.suppress(Exception):
                grabbed = await asyncio.to_thread(self.capture.grab)
                fresh_jpeg = self._extract_jpeg_bytes(grabbed)
                if fresh_jpeg:
                    jpeg_bytes = fresh_jpeg
                if isinstance(grabbed, tuple):
                    if len(grabbed) >= 3:
                        fw, fh = int(grabbed[1]), int(grabbed[2])
                    if len(grabbed) >= 4 and isinstance(grabbed[3], tuple) and len(grabbed[3]) == 4:
                        disp_origin_x = int(grabbed[3][0])
                        disp_origin_y = int(grabbed[3][1])
                        phys_w = max(1, int(grabbed[3][2]))
                        phys_h = max(1, int(grabbed[3][3]))

        frame_scale = (float(max(1, fw)) / float(phys_w), float(max(1, fh)) / float(phys_h))
        capture_kwargs: dict[str, Any] = {
            "hwnd": hwnd,
            "pid": pid,
            "title": title,
            "control_type": "",
            "automation_id": "",
            "name": "",
            "rect": rect,
            "jpeg_bytes": jpeg_bytes,
        }
        try:
            return ApprovalStabilityGuard.capture(
                **capture_kwargs,
                rect_format="xywh",
                display_origin=(disp_origin_x, disp_origin_y),
                frame_scale=frame_scale,
            )
        except TypeError:
            return ApprovalStabilityGuard.capture(**capture_kwargs)

    async def _handle_confirm_request(self, data: dict[str, Any]) -> None:
        cid = str(data.get("confirm_id") or "")
        summary = str(data.get("summary") or "Approve action?")
        countdown_s = float(data.get("countdown_s") or 60.0)
        countdown_s = max(1.0, min(120.0, countdown_s))

        # Remember the active external target window BEFORE surfacing the approval dialog
        # so focus returns to the browser/app cleanly after the user approves.
        target_hwnd = self._get_target_foreground_hwnd()
        if target_hwnd and target_hwnd != self.ui_hwnd:
            self.prev_foreground_hwnd = target_hwnd

        # Capture pre-approval fingerprint BEFORE surfacing the confirm dialog.
        maybe_before = self._capture_approval_fingerprint()
        before_fp = await maybe_before if inspect.isawaitable(maybe_before) else maybe_before

        # Surface floating glass window so the user immediately sees the approval prompt
        self._show_ui_window()
        await self.emit_state("approval")
        await self.broadcast_ui(
            {
                "type": "confirm",
                "confirm_id": cid,
                "summary": summary,
                "countdown_s": countdown_s,
            }
        )

        loop = asyncio.get_running_loop()
        fut: asyncio.Future[bool] = loop.create_future()
        self.pending_confirms[cid] = fut
        try:
            approved = await asyncio.wait_for(fut, timeout=countdown_s)
        except TimeoutError:
            approved = False
        finally:
            self.pending_confirms.pop(cid, None)

        if approved:
            maybe_after = self._capture_approval_fingerprint()
            after_fp = await maybe_after if inspect.isawaitable(maybe_after) else maybe_after
            try:
                stable, drift_reason = ApprovalStabilityGuard.verify(before_fp, after_fp, max_pixel_drift=12.0)
            except TypeError:
                stable, drift_reason = ApprovalStabilityGuard.verify(before_fp, after_fp)
            if not stable:
                approved = False
                log.info("Approval stability drift (%s): %s", cid, drift_reason)
                await self.emit_log("Cancelled: target window or screen changed while waiting for approval.")
            elif target_hwnd and target_hwnd != self.ui_hwnd and self.native is not None:
                if hasattr(self.native, "restore_foreground"):
                    with contextlib.suppress(Exception):
                        self.native.restore_foreground(target_hwnd)
                        await asyncio.sleep(0.06)

        if self.brain_ws is not None:
            await self._send_brain("confirm.reply", confirm_id=cid, approved=bool(approved))
        await self.emit_state("working" if approved else "idle")

    # -------------------------------------------------------- Browser & HWND
    def _window_nonce_token(self) -> str:
        return f"[Simmy-{self._window_nonce}]"

    def _matches_browser_window(
        self,
        *,
        pid: int,
        win_pid: int,
        class_name: str,
        title: str,
    ) -> str | None:
        """Return ``'pid'`` or ``'nonce'`` if a Chromium HWND belongs to this Simmy instance."""
        if not class_name.startswith("Chrome_WidgetWin_"):
            return None
        if pid > 0 and win_pid == pid:
            return "pid"
        if self._window_nonce_token() in title:
            return "nonce"
        return None

    def _launch_browser(self) -> subprocess.Popen[Any] | None:
        browser = find_signed_browser()
        if browser is None:
            log.error("No signed Edge or Chrome browser found for Simmy UI.")
            return None
        profile = ui_profile_dir()
        profile.mkdir(parents=True, exist_ok=True)
        url = f"http://127.0.0.1:{self.port}/ui?nonce={self._window_nonce}"
        cmd = [
            str(browser),
            f"--app={url}",
            f"--user-data-dir={profile}",
            "--guest",
            "--window-size=600,96",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-sync",
            "--disable-fre",
            "--disable-features=msEdgeSidebarV2,msEdgeAccountConsistency,msImplicitSignIn,msUndersideButton",
        ]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        proc = subprocess.Popen(cmd, creationflags=creationflags, env=_scrub_browser_env())
        self.browser_proc = proc
        self._register_own_pid(proc.pid)
        return proc

    def _register_own_pid(self, pid: int) -> None:
        self.own_pids.add(int(pid))
        if self.input_driver is not None and hasattr(self.input_driver, "add_exclude_pid"):
            self.input_driver.add_exclude_pid(int(pid))
        self._sync_volume_ducker_pids()

    def _find_browser_hwnd(self, pid: int) -> tuple[int, bool]:
        user32 = _get_win_user32()
        if user32 is None:
            return 0, False
        import ctypes
        from ctypes import wintypes

        found: list[int] = []
        fallback: list[int] = []
        cb_factory = getattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE)

        @cb_factory(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
        def enum_cb(hwnd, _lparam):
            if not user32.IsWindowVisible(hwnd):
                return True
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, buf, length + 1)
            title = buf.value
            win_pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(win_pid))
            cls_buf = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls_buf, 64)
            match_kind = self._matches_browser_window(
                pid=pid,
                win_pid=int(win_pid.value),
                class_name=cls_buf.value,
                title=title,
            )
            if match_kind == "pid":
                found.append(int(hwnd))
                self._register_own_pid(int(win_pid.value))
                return False
            if match_kind == "nonce":
                fallback.append(int(hwnd))
            return True

        user32.EnumWindows(enum_cb, 0)
        if found:
            return found[0], True
        if fallback:
            return fallback[0], False
        return 0, False

    async def _attach_and_watch_browser(self) -> None:
        if self.browser_proc is None:
            return
        start = time.monotonic()
        deadline = start + _BROWSER_ATTACH_TIMEOUT_S
        handoff_grace = start + _EDGE_HANDOFF_GRACE_S
        while not self.stop_event.is_set() and time.monotonic() < deadline:
            hwnd, owns_pid = self._find_browser_hwnd(self.browser_proc.pid)
            if hwnd:
                self.ui_hwnd = hwnd
                self._ui_owns_pid = owns_pid
                self._style_and_position_ui_window()
                break
            now = time.monotonic()
            if self.browser_proc.poll() is not None and not self.ui_clients and now >= min(deadline, handoff_grace):
                break
            await asyncio.sleep(0.1)

        # Watch for user closing the Edge app window (Alt+F4 / close button)
        user32 = _get_win_user32()
        is_window = user32.IsWindow if user32 is not None else None

        while not self.stop_event.is_set():
            if self.ui_hwnd and is_window is not None:
                if not is_window(self.ui_hwnd):
                    self.request_shutdown()
                    break
            elif self.browser_proc.poll() is not None and not self.ui_clients:
                self.request_shutdown()
                break
            await asyncio.sleep(0.25)

    def _style_and_position_ui_window(self) -> None:
        if not self.ui_hwnd or self.native is None:
            return
        exclude_capture = os.environ.get("SIMMY_ALLOW_CAPTURE_TEST") != "1"
        dark = self.settings.get("theme", "dark") == "dark"
        # Default launch is ALWAYS sleek compact floating bar (600x58) unless explicitly opened to a panel!
        init_w = 600 if self.panel in ("", "compact") else 640
        init_h = {
            "onboarding": 500,
            "palette": 346,
            "settings": 520,
            "chat": 400,
        }.get(self.panel, 58)
        wpos = self.settings.get("window_pos")
        pos_x: int | None = None
        pos_y: int | None = None
        if isinstance(wpos, list) and len(wpos) == 2:
            dx, dy, dw, dh, _ = self._display
            pos_x = max(dx, min(dx + dw - init_w, int(wpos[0])))
            pos_y = max(dy, min(dy + dh - init_h, int(wpos[1])))

        if hasattr(self.native, "style_glass_window"):
            with contextlib.suppress(Exception):
                self.native.style_glass_window(
                    self.ui_hwnd,
                    dark=dark,
                    width=init_w,
                    height=init_h,
                    x=pos_x,
                    y=pos_y,
                    exclude_capture=exclude_capture,
                    top_crop=self._chrome_h,
                    side_crop=self._chrome_w,
                )
        if self.minimized and hasattr(self.native, "hide_window"):
            with contextlib.suppress(Exception):
                self.native.hide_window(self.ui_hwnd)

    def _apply_window_theme(self) -> None:
        dark = self.settings.get("theme", "dark") == "dark"
        if self.ui_host is not None:
            set_theme_fn = getattr(self.ui_host, "set_theme", None)
            if callable(set_theme_fn):
                with contextlib.suppress(Exception):
                    set_theme_fn(dark)
            return
        if not self.ui_hwnd or self.native is None or not hasattr(self.native, "style_glass_window"):
            return
        exclude_capture = os.environ.get("SIMMY_ALLOW_CAPTURE_TEST") != "1"
        with contextlib.suppress(Exception):
            self.native.style_glass_window(
                self.ui_hwnd,
                dark=dark,
                exclude_capture=exclude_capture,
            )

    def _resize_ui_window(self, width: int, height: int) -> None:
        if self._is_maximized:
            return
        w = max(44, min(1920, int(width)))
        h = max(44, min(1080, int(height)))
        if self.ui_host is not None and hasattr(self.ui_host, "resize"):
            scale = 1.0
            if sys.platform == "win32":
                if self.ui_hwnd and self.native is not None and hasattr(self.native, "_window_dpi_scale"):
                    with contextlib.suppress(Exception):
                        scale = max(1.0, float(self.native._window_dpi_scale(self.ui_hwnd)))
                elif len(self._display) >= 5:
                    scale = max(1.0, float(self._display[4]))
            phys_w = max(44, min(3840, round(w * scale)))
            phys_h = max(44, min(2160, round(h * scale)))
            with contextlib.suppress(Exception):
                self.ui_host.resize(phys_w, phys_h)
            return
        if not self.ui_hwnd or self.native is None or not hasattr(self.native, "resize_window"):
            return
        top_crop = int(getattr(self, "_chrome_h", 38))
        side_crop = int(getattr(self, "_chrome_w", 0))
        with contextlib.suppress(Exception):
            self.native.resize_window(self.ui_hwnd, w, h, top_crop=top_crop, side_crop=side_crop)

    async def _handle_toggle_maximize(self) -> None:
        if self.ui_host is not None:
            margin = 12
            if not self._is_maximized:
                pos = getattr(self.ui_host, "position", None)
                cur_w = max(240, int(getattr(self.ui_host, "width", 600) or 600))
                cur_h = max(44, int(getattr(self.ui_host, "height", 58) or 58))
                if isinstance(pos, (tuple, list)) and len(pos) >= 2:
                    self._pre_max_rect = (int(pos[0]), int(pos[1]), cur_w, cur_h)
                elif self.ui_hwnd and self.native is not None and hasattr(self.native, "get_window_rect_phys"):
                    with contextlib.suppress(Exception):
                        self._pre_max_rect = self.native.get_window_rect_phys(self.ui_hwnd)
                else:
                    wpos = self.settings.get("window_pos")
                    if isinstance(wpos, list) and len(wpos) == 2:
                        self._pre_max_rect = (int(round(wpos[0])), int(round(wpos[1])), cur_w, cur_h)
                    else:
                        dx, dy, _, _, _ = self._display
                        self._pre_max_rect = (dx + 48, dy + 48, cur_w, cur_h)

                if self.ui_hwnd and self.native is not None and hasattr(self.native, "get_work_area_logical"):
                    wl, wt, lw, lh = self.native.get_work_area_logical(self.ui_hwnd)
                    scale = float(getattr(self.native, "_window_dpi_scale", lambda _h: self._display[4])(self.ui_hwnd))
                    pw = round(lw * scale)
                    ph = round(lh * scale)
                    margin_px = round(margin * scale)
                else:
                    wl, wt, pw, ph, scale = self._display
                    margin_px = round(margin * scale)

                target_w = max(640, int(pw) - margin_px * 2)
                target_h = max(420, int(ph) - margin_px * 2)
                target_x = int(wl) + margin_px
                target_y = int(wt) + margin_px
                if hasattr(self.ui_host, "set_position"):
                    with contextlib.suppress(Exception):
                        self.ui_host.set_position(target_x, target_y)
                if hasattr(self.ui_host, "resize"):
                    with contextlib.suppress(Exception):
                        self.ui_host.resize(target_w, target_h)
                self._is_maximized = True
            else:
                self._is_maximized = False
                restore_w = 600
                restore_h = 58
                px: int | None = None
                py: int | None = None
                if self._pre_max_rect is not None:
                    px, py = int(self._pre_max_rect[0]), int(self._pre_max_rect[1])
                    if len(self._pre_max_rect) >= 4:
                        restore_w = max(240, int(self._pre_max_rect[2]))
                        restore_h = max(44, int(self._pre_max_rect[3]))
                if px is not None and py is not None and hasattr(self.ui_host, "set_position"):
                    with contextlib.suppress(Exception):
                        self.ui_host.set_position(px, py)
                if hasattr(self.ui_host, "resize"):
                    with contextlib.suppress(Exception):
                        self.ui_host.resize(restore_w, restore_h)
            await self.broadcast_ui({"type": "window_state", "maximized": self._is_maximized})
            return

        if not self.ui_hwnd or self.native is None:
            return
        top_crop = int(getattr(self, "_chrome_h", 38))
        side_crop = int(getattr(self, "_chrome_w", 0))
        if not self._is_maximized:
            if hasattr(self.native, "get_window_rect_phys"):
                self._pre_max_rect = self.native.get_window_rect_phys(self.ui_hwnd)
            if hasattr(self.native, "get_work_area_logical") and hasattr(self.native, "resize_window"):
                wl, wt, lw, lh = self.native.get_work_area_logical(self.ui_hwnd)
                scale = getattr(self.native, "_window_dpi_scale", lambda _h: 1.0)(self.ui_hwnd)
                top_px = round(top_crop * scale)
                side_px = round((side_crop / 2.0) * scale)
                # Inset 12px margin from monitor edges so maximized window still shows crisp solid border!
                margin = 12
                self.native.resize_window(
                    self.ui_hwnd,
                    max(640, lw - margin * 2),
                    max(420, lh - margin * 2),
                    x=wl + round(margin * scale) - side_px,
                    y=wt + round(margin * scale) - top_px,
                    top_crop=top_crop,
                    side_crop=side_crop,
                    radius=12,
                )
            self._is_maximized = True
        else:
            self._is_maximized = False
            px = None
            py = None
            if self._pre_max_rect is not None:
                px, py = self._pre_max_rect[0], self._pre_max_rect[1]
            if hasattr(self.native, "resize_window"):
                self.native.resize_window(
                    self.ui_hwnd,
                    600,
                    58,
                    x=px,
                    y=py,
                    top_crop=top_crop,
                    side_crop=side_crop,
                    radius=14,
                )
        await self.broadcast_ui({"type": "window_state", "maximized": self._is_maximized})

    def _begin_ui_drag(self) -> None:
        if not self.ui_hwnd or self.native is None or not hasattr(self.native, "begin_window_drag"):
            return
        is_native_host = self.ui_host is not None

        def _on_drag_done(fx: int, fy: int) -> None:
            if self.ui_host is not None:
                with contextlib.suppress(Exception):
                    self.ui_host.position = (int(fx), int(fy))
            self._on_ui_window_moved(int(fx), int(fy))

        drag_fn = self.native.begin_window_drag
        kwargs = _filter_supported_kwargs(drag_fn, {"frameless": is_native_host, "on_done": _on_drag_done})
        with contextlib.suppress(Exception):
            drag_fn(self.ui_hwnd, **kwargs)

    def _capture_external_foreground(self, candidate: int = 0) -> None:
        fg = candidate
        if not fg and self.native is not None and hasattr(self.native, "foreground_hwnd"):
            with contextlib.suppress(Exception):
                fg = int(self.native.foreground_hwnd() or 0)
        if not fg or fg == self.ui_hwnd:
            return
        fg_pid = self._get_hwnd_pid(fg)
        if fg_pid and fg_pid in self.own_pids:
            return
        self.prev_foreground_hwnd = fg

    def _restore_external_focus(self) -> None:
        if not self.prev_foreground_hwnd or self.native is None or not hasattr(self.native, "restore_foreground"):
            return
        with contextlib.suppress(Exception):
            self.native.restore_foreground(self.prev_foreground_hwnd)

    def _show_ui_window(self, prev_foreground: int = 0, *, summon: bool = False) -> None:
        self._capture_external_foreground(prev_foreground)
        if self.ui_host is not None and hasattr(self.ui_host, "show"):
            with contextlib.suppress(Exception):
                if hasattr(self.ui_host, "resume_from_idle"):
                    self.ui_host.resume_from_idle()
                show_fn = self.ui_host.show
                show_kwargs = _filter_supported_kwargs(show_fn, {"activate": True})
                show_fn(**show_kwargs)
                req_focus = getattr(self.ui_host, "request_focus", None)
                if callable(req_focus):
                    req_focus()
            if summon and self.loop is not None and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(
                    lambda: asyncio.create_task(self.broadcast_ui({"type": "summon", "focus_input": True}))
                )
            return
        if not self.ui_hwnd or self.native is None:
            return
        if hasattr(self.native, "show_window"):
            with contextlib.suppress(Exception):
                self.native.show_window(self.ui_hwnd)
        if summon and self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(
                lambda: asyncio.create_task(self.broadcast_ui({"type": "summon", "focus_input": True}))
            )

    async def _hide_ui_window(self) -> None:
        if self.ui_host is not None and hasattr(self.ui_host, "hide"):
            with contextlib.suppress(Exception):
                self.ui_host.hide()
                if hasattr(self.ui_host, "suspend_idle"):
                    self.ui_host.suspend_idle()
        elif self.ui_hwnd and self.native is not None and hasattr(self.native, "hide_window"):
            with contextlib.suppress(Exception):
                self.native.hide_window(self.ui_hwnd)
        self._restore_external_focus()

    def toggle_ui_visibility(self, prev_foreground: int = 0) -> None:
        if self.ui_host is not None:
            if self.ui_hwnd and self.native is not None and hasattr(self.native, "is_window_visible"):
                visible = True
                with contextlib.suppress(Exception):
                    visible = bool(self.native.is_window_visible(self.ui_hwnd))
            else:
                visible = bool(getattr(self.ui_host, "visible", getattr(self.ui_host, "_visible", True)))
            is_foreground = True
            if visible and self.ui_hwnd and self.native is not None and hasattr(self.native, "foreground_hwnd"):
                with contextlib.suppress(Exception):
                    is_foreground = int(self.native.foreground_hwnd() or 0) == self.ui_hwnd
            # Wake dot -> compact or bring unfocused visible window to front instead of hiding it!
            if visible and self.panel != "dot" and is_foreground:
                if self.loop is not None:
                    self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._hide_ui_window()))
            else:
                self._show_ui_window(prev_foreground, summon=True)
            return
        if not self.ui_hwnd or self.native is None:
            return
        visible = True
        if hasattr(self.native, "is_window_visible"):
            with contextlib.suppress(Exception):
                visible = bool(self.native.is_window_visible(self.ui_hwnd))
        if visible and self.panel != "dot":
            if self.loop is not None:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._hide_ui_window()))
        else:
            self._show_ui_window(prev_foreground, summon=True)

    def _handle_tray_event(self, kind: str, payload: dict[str, Any]) -> None:
        prev_fg = int(payload.get("prev_foreground") or 0)
        if kind == "wake":
            self._show_ui_window(prev_fg)
        elif kind == "toggle":
            self.toggle_ui_visibility(prev_fg)
        elif kind == "toggle_voice":
            if self.loop is not None:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._handle_toggle_mic()))
        elif kind == "settings":
            self.panel = "settings"
            self._show_ui_window(prev_fg)
            if self.loop is not None:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.broadcast_ui(self.init_payload())))
        elif kind == "quit":
            self.request_shutdown()
        elif kind == "undo_last":
            if self.loop is not None and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._handle_undo_last()))
        elif kind == "selection_action":
            self._capture_external_foreground(prev_fg)
            action_name = str(payload.get("action") or "rewrite")
            if self.loop is not None and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(
                    lambda act=action_name: asyncio.create_task(self._handle_selection_action({"action": act}))
                )
        elif kind == "toggle_dictation":
            self._capture_external_foreground(prev_fg)
            if self.loop is not None and not self.loop.is_closed():
                self.loop.call_soon_threadsafe(
                    lambda fg=prev_fg: asyncio.create_task(self._handle_toggle_dictation({"prev_foreground": fg}))
                )
        elif kind == "hotkey_conflict":
            reason = str(payload.get("reason") or "hotkey conflict")
            if self.loop is not None:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.emit_log(f"Hotkey: {reason}")))

    def request_shutdown(self) -> None:
        if getattr(self, "vfs_store", None) is not None and self.chat_history:
            with contextlib.suppress(Exception):
                self.vfs_store.flush_before_compaction(list(self.chat_history))
        if self.loop is not None and not self.stop_event.is_set():
            self.loop.call_soon_threadsafe(self.stop_event.set)
        else:
            self.stop_event.set()

    # ------------------------------------------------- Wave 2 native callbacks
    def _on_ui_host_message(self, payload: dict[str, Any] | str) -> None:
        msg: Any = payload
        if isinstance(msg, str):
            try:
                msg = json.loads(msg)
            except ValueError:
                return
        if not isinstance(msg, dict):
            return
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(lambda m=msg: asyncio.create_task(self.handle_ui_message(m)))

    def _on_ui_window_moved(self, x: int, y: int) -> None:
        with contextlib.suppress(Exception):
            self._save_window_pos_sync(x, y)

    def _saved_window_pos_clamped(self, width: int, height: int) -> tuple[int, int] | None:
        wpos = self.settings.get("window_pos")
        if not (isinstance(wpos, list) and len(wpos) == 2):
            return None
        dx, dy, dw, dh, _ = self._display
        px = max(dx, min(dx + max(0, dw - width), int(round(wpos[0]))))
        py = max(dy, min(dy + max(0, dh - height), int(round(wpos[1]))))
        return (px, py)

    def _create_win32_pill(self) -> Any:
        saved_pos = self._saved_window_pos_clamped(360, 52)
        pill_kwargs: dict[str, Any] = {
            "on_message": self._on_ui_host_message,
            "on_window_moved": self._on_ui_window_moved,
            "on_close": self.request_shutdown,
        }
        if saved_pos is not None:
            pill_kwargs["x"] = saved_pos[0]
            pill_kwargs["y"] = saved_pos[1]
        filtered = _filter_supported_kwargs(Win32PillFallback, pill_kwargs)
        pill = Win32PillFallback(**filtered)
        return pill

    def _on_webview2_fallback(self, reason: str = "") -> None:
        self._webview2_crashes += 1
        if (
            self._webview2_crashes >= 2
            and self.ui_host is not None
            and getattr(self.ui_host, "fallback", None) is None
            and getattr(self.ui_host, "backend_name", "") != "win32_pill"
        ):
            with contextlib.suppress(Exception):
                self.ui_host.stop()
            pill = self._create_win32_pill()
            pill.start()
            self.ui_host = pill
        self.ui_hwnd = int(getattr(self.ui_host, "hwnd", 0) or 0)
        self.ui_transport_mode = "win32_pill"
        log.warning("WebView2 fell back to Win32PillFallback: %s", reason or "unavailable")
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(
                lambda r=reason: asyncio.create_task(
                    self.emit_log(f"Switched UI to native Win32 pill ({r or 'fallback'}).")
                )
            )

    def _on_physical_takeover(self, reason: str = "") -> None:
        now = time.monotonic()
        if (now - self._last_takeover_at) < 1.0:
            return
        self._last_takeover_at = now
        log.info("Physical user takeover detected (%s); stopping automation.", reason or "input")
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._handle_stop(scope="user-input")))
        else:
            self.paused = True
            self.task_active = False

    def _on_emergency_kill(self, reason: str = "") -> None:
        log.info("Emergency kill triggered (%s).", reason or "escape")
        if self.loop is not None and not self.loop.is_closed():
            self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._handle_stop(scope="escape")))
        else:
            if getattr(self, "dictation", None) is not None and (
                self._dictation_active or self.dictation.state != "idle"
            ):
                with contextlib.suppress(Exception):
                    self.dictation.cancel()
            self._dictation_active = False
            if self._dictation_started_mic:
                self._dictation_started_mic = False
                self._stop_mic_device()
            self.paused = True
            self.task_active = False

    def _default_window_pos(self, width: int, height: int, *, dpi_scale: float = 1.0) -> tuple[int, int]:
        """Compute clean Spotlight-style default coordinates when no saved ``window_pos`` exists."""
        dx, dy, dw, dh, _ = self._display
        w = max(44, int(width))
        h = max(44, int(height))
        if self.panel == "dot":
            inset_x = round(28 * dpi_scale)
            inset_y = round(72 * dpi_scale)
            return (max(dx, dx + dw - w - inset_x), max(dy, dy + dh - h - inset_y))
        px = dx + max(0, (dw - w) // 2)
        if self.panel in ("", "compact"):
            py = dy + max(round(28 * dpi_scale), round(dh * 0.14))
        else:
            py = dy + max(round(28 * dpi_scale), (dh - h) // 3)
        return (int(px), int(py))

    def _start_native_ui_host(self) -> Any:
        """Start zero-port native WebView2GlassHost, degrading automatically to Win32PillFallback."""
        init_w_logical = 56 if self.panel == "dot" else (600 if self.panel in ("", "compact") else 720)
        init_h_logical = {
            "dot": 56,
            "onboarding": 520,
            "palette": 360,
            "settings": 540,
            "chat": 500,
        }.get(self.panel, 58)
        dpi_scale = max(1.0, float(self._display[4])) if (sys.platform == "win32" and len(self._display) >= 5) else 1.0
        init_w = round(init_w_logical * dpi_scale)
        init_h = round(init_h_logical * dpi_scale)
        saved_pos = self._saved_window_pos_clamped(init_w, init_h)
        target_pos = (
            saved_pos if saved_pos is not None else self._default_window_pos(init_w, init_h, dpi_scale=dpi_scale)
        )
        if is_webview2_runtime_installed() and find_webview2_loader() is not None:
            try:
                wv_kwargs: dict[str, Any] = {
                    "user_data_dir": local_dir() / "webview2-profile",
                    "on_message": self._on_ui_host_message,
                    "on_window_moved": self._on_ui_window_moved,
                    "on_fallback": self._on_webview2_fallback,
                    "on_close": self.request_shutdown,
                    "width": init_w,
                    "height": init_h,
                    "x": target_pos[0],
                    "y": target_pos[1],
                }
                filtered_wv = _filter_supported_kwargs(WebView2GlassHost, wv_kwargs)
                host = WebView2GlassHost(UI_HTML_PATH, **filtered_wv)
                host.start()
                self.ui_host = host
                self.ui_transport_mode = str(getattr(host, "backend_name", "webview2") or "webview2")
                self.ui_hwnd = int(getattr(host, "hwnd", 0) or 0)
                if hasattr(host, "set_position"):
                    if getattr(host, "position", None) != target_pos:
                        with contextlib.suppress(Exception):
                            host.set_position(target_pos[0], target_pos[1])
                if self.minimized and hasattr(host, "hide"):
                    with contextlib.suppress(Exception):
                        host.hide()
                return host
            except Exception as exc:
                log.warning("WebView2GlassHost failed (%s); falling back to Win32PillFallback.", exc)

        pill = self._create_win32_pill()
        pill.start()
        self.ui_host = pill
        self.ui_transport_mode = str(getattr(pill, "backend_name", "win32_pill") or "win32_pill")
        self.ui_hwnd = int(getattr(pill, "hwnd", 0) or 0)
        pill_pos = self._saved_window_pos_clamped(360, 52)
        if pill_pos is not None and hasattr(pill, "set_position"):
            if getattr(pill, "position", None) != pill_pos:
                with contextlib.suppress(Exception):
                    pill.set_position(pill_pos[0], pill_pos[1])
        if self.minimized and hasattr(pill, "hide"):
            with contextlib.suppress(Exception):
                pill.hide()
        return pill

    # --------------------------------------------------------- Native setup
    def _init_native_subsystems(self) -> bool:
        """Initialize DPI, single-instance guard, DComp overlay, audio ducker recovery, takeover hook, tray."""
        if sys.platform != "win32":
            return True
        if self.native is None:
            from . import win_native

            self.native = win_native

        with contextlib.suppress(Exception):
            self.native.init_dpi()

        # Single-instance guard: wakes running Simmy and exits cleanly if already active
        if hasattr(self.native, "SingleInstanceGuard"):
            try:
                guard = self.native.SingleInstanceGuard()
                if not getattr(guard, "acquired", True):
                    return False
                self.guard = guard
            except Exception as exc:
                log.warning("SingleInstanceGuard warning: %s", exc)

        if hasattr(self.native, "get_primary_display"):
            with contextlib.suppress(Exception):
                self._display = _display_tuple(self.native.get_primary_display())
                dx, dy, dw, dh, _ = self._display
                self._last_frame_size = (dw, dh)
                self._last_display_rect = (dx, dy, dw, dh)

        # Recover any audio sessions left ducked by a prior crash
        try:
            self.volume_ducker = ProcessVolumeDucker(own_pids=set(self.own_pids))
            self.volume_ducker.recover_from_crash()
        except Exception as exc:
            log.debug("ProcessVolumeDucker recovery warning: %s", exc)

        # Prefer GPU DirectComposition overlay, falling back to GDI WinOverlayHost
        try:
            dcomp_ov = DirectCompositionOverlay()
            dcomp_backend = dcomp_ov.start()
            if sys.platform == "win32" and dcomp_backend == "headless":
                with contextlib.suppress(Exception):
                    dcomp_ov.stop()
                raise RuntimeError("DirectCompositionOverlay returned headless on Windows")
            self.overlay = dcomp_ov
        except Exception as exc:
            log.debug("DirectCompositionOverlay unavailable (%s); falling back to WinOverlayHost.", exc)
            if hasattr(self.native, "WinOverlayHost"):
                with contextlib.suppress(Exception):
                    self.overlay = self.native.WinOverlayHost(auto_start=True)

        # Active-only physical takeover hook (installed ONLY during active command execution)
        with contextlib.suppress(Exception):
            self.takeover_hook = PhysicalTakeoverHook(
                on_takeover=self._on_physical_takeover,
                on_kill=self._on_emergency_kill,
            )

        if hasattr(self.native, "WinTrayHost"):
            with contextlib.suppress(Exception):
                icon = find_simmy_icon()
                self.tray = self.native.WinTrayHost(
                    hotkey_spec=self.settings["hotkey"],
                    icon_path=icon,
                    on_event=self._handle_tray_event,
                    auto_start=True,
                )

        if hasattr(self.native, "EscapeKillHook"):
            with contextlib.suppress(Exception):
                self.esc_hook = self.native.EscapeKillHook(
                    on_kill=lambda: self._on_emergency_kill("escape"),
                    auto_start=True,
                )

        return True

    def _cleanup_native(self) -> None:
        if getattr(self, "dictation", None) is not None and (self._dictation_active or self.dictation.state != "idle"):
            with contextlib.suppress(Exception):
                self.dictation.cancel()
            self._dictation_active = False
            self._dictation_started_mic = False
        if getattr(self, "timer_manager", None) is not None and hasattr(self.timer_manager, "cancel_all"):
            with contextlib.suppress(Exception):
                self.timer_manager.cancel_all()
        if getattr(self, "cua_executor", None) is not None and hasattr(self.cua_executor, "close"):
            with contextlib.suppress(Exception):
                self.cua_executor.close()
        self._flush_speaker()
        self._stop_mic_device()
        self._release_all_input()
        if self.takeover_hook is not None and hasattr(self.takeover_hook, "deactivate"):
            with contextlib.suppress(Exception):
                self.takeover_hook.deactivate()
        if self.volume_ducker is not None and hasattr(self.volume_ducker, "restore"):
            with contextlib.suppress(Exception):
                self.volume_ducker.restore()
        for obj in (self.ui_host, self.speaker, self.capture, self.overlay, self.esc_hook, self.tray, self.guard):
            if obj is None:
                continue
            for method in ("stop", "close", "release"):
                fn = getattr(obj, method, None)
                if callable(fn):
                    with contextlib.suppress(Exception):
                        fn()
                    break
        if self.ui_hwnd and self.ui_host is None:
            with contextlib.suppress(Exception):
                import ctypes
                from ctypes import wintypes

                u = _get_win_user32()
                k32 = _get_win_kernel32()
                if u is not None:
                    u.PostMessageW(self.ui_hwnd, 0x0010, 0, 0)
                    # Give Edge's window 0.6s to close gracefully; ONLY force-terminate
                    # if we strictly own that exact browser process (never a foreign broker PID).
                    ui_pid = wintypes.DWORD(0)
                    u.GetWindowThreadProcessId(self.ui_hwnd, ctypes.byref(ui_pid))
                    for _ in range(6):
                        if not u.IsWindow(self.ui_hwnd):
                            break
                        time.sleep(0.1)
                    if (
                        self._ui_owns_pid
                        and k32 is not None
                        and self.browser_proc is not None
                        and u.IsWindow(self.ui_hwnd)
                        and ui_pid.value
                        and int(ui_pid.value) == int(self.browser_proc.pid)
                        and int(ui_pid.value) != os.getpid()
                    ):
                        h = k32.OpenProcess(0x0001, False, ui_pid.value)
                        if h:
                            try:
                                k32.TerminateProcess(h, 0)
                            finally:
                                k32.CloseHandle(h)
        if self.browser_proc is not None and self.browser_proc.poll() is None:
            with contextlib.suppress(Exception):
                self.browser_proc.terminate()
                self.browser_proc.wait(timeout=2.0)
            if self.browser_proc.poll() is None:
                with contextlib.suppress(Exception):
                    self.browser_proc.kill()

    # --------------------------------------------------------------- Main run
    async def run(self) -> int:
        self.loop = asyncio.get_running_loop()
        with contextlib.suppress(Exception):
            migrate_legacy_paths()
        with contextlib.suppress(Exception):
            install_faulthandler()
        load_gemini_api_key()

        server: Any = None
        server_task: asyncio.Task[Any] | None = None
        use_http = bool(self.server_mode or self.edge_fallback)
        uvicorn_mod: Any = None
        asgi_app: Any = None

        if use_http:
            try:
                import starlette  # noqa: F401
                import uvicorn as _uvicorn

                uvicorn_mod = _uvicorn
                asgi_app = self.app
            except ImportError as exc:
                log.warning(
                    "HTTP server dependency unavailable (%s); falling back to zero-port native runtime.",
                    exc,
                )
                use_http = False
                uvicorn_mod = None
                asgi_app = None

        if self.stop_event.is_set():
            return 0

        if not self._init_native_subsystems():
            return 0

        if use_http and uvicorn_mod is not None and asgi_app is not None:
            chosen_port = _pick_available_port(self.port)
            if chosen_port != self.port:
                log.info("Port %d is busy; using loopback port %d instead.", self.port, chosen_port)
                self.port = chosen_port

            uv_cfg = uvicorn_mod.Config(
                asgi_app,
                host="127.0.0.1",
                port=self.port,
                log_level="warning",
                access_log=False,
                ws="websockets",
                ws_max_size=8 << 20,
            )
            server = uvicorn_mod.Server(uv_cfg)
            server_task = asyncio.create_task(server.serve())

            for _ in range(100):
                if getattr(server, "started", False) or server_task.done():
                    break
                await asyncio.sleep(0.05)

            if server_task.done():
                exc = server_task.exception()
                if exc is not None:
                    log.error("Simmy local server failed to start on 127.0.0.1:%d: %s", self.port, exc)
                self._cleanup_native()
                return 1
            self.ui_transport_mode = "edge_ws" if self.edge_fallback else "http_server"

        control_cm = None
        if sys.platform == "win32" and use_http:
            with contextlib.suppress(Exception):
                control_cm = await _start_windows_control(self.hub, socket_path(self.port))

        client_task = asyncio.create_task(self._brain_client_loop())
        pump_task = asyncio.create_task(self._media_pump_loop())
        update_task = asyncio.create_task(self._background_update_check_loop())
        watch_task: asyncio.Task[Any] | None = None

        if sys.platform == "win32":
            if self.edge_fallback and use_http:
                self._launch_browser()
                watch_task = asyncio.create_task(self._attach_and_watch_browser())
            elif not self.server_mode:
                self._start_native_ui_host()

        try:
            await self.stop_event.wait()
        finally:
            if getattr(self, "dictation", None) is not None and (
                self._dictation_active or self.dictation.state != "idle"
            ):
                with contextlib.suppress(Exception):
                    self.dictation.cancel()
                self._dictation_active = False
                if self._dictation_started_mic:
                    self._dictation_started_mic = False
                    with contextlib.suppress(Exception):
                        await asyncio.to_thread(self._stop_mic_device)
                with contextlib.suppress(Exception):
                    await self.broadcast_ui({"type": "dictation_state", "recording": False})
            if server is not None:
                server.should_exit = True
            for t in (pump_task, client_task, update_task, watch_task):
                if t is not None and not t.done():
                    t.cancel()
            await asyncio.gather(
                *[t for t in (pump_task, client_task, update_task, watch_task, server_task) if t is not None],
                return_exceptions=True,
            )
            if control_cm is not None:
                with contextlib.suppress(Exception):
                    await control_cm.__aexit__(None, None, None)
            self._cleanup_native()

        return 0


# ------------------------------------------------------------------------ CLI
def _configure_pythonw_stdio() -> None:
    """When launched under pythonw.exe, stdout/stderr can be None; redirect safely."""
    with contextlib.suppress(Exception):
        migrate_legacy_paths()
    with contextlib.suppress(Exception):
        install_faulthandler()

    log_dir = logs_dir()
    log_file: Path | None = None
    try:
        log_dir.mkdir(parents=True, exist_ok=True)
        log_file = log_dir / "win_host.log"
    except OSError:
        log_file = None

    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        target = str(log_file) if log_file is not None else os.devnull
        sys.stderr = open(target, "a", encoding="utf-8", buffering=1)

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="simmy.win_host",
        description="Simmy — signed Windows Liquid-Glass host & local Gemini-only brain",
    )
    parser.add_argument("--minimized", action="store_true", help="Start hidden in the system tray")
    parser.add_argument("--onboarding", action="store_true", help="Open directly on the onboarding panel")
    parser.add_argument(
        "--open-panel",
        choices=("onboarding", "settings", "palette", "chat"),
        default=None,
        help="Open directly to a specific Simmy UI panel",
    )
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Loopback HTTP/WS port (default: 8765)")
    parser.add_argument("--server", action="store_true", help="Run loopback HTTP/WebSocket server via uvicorn")
    parser.add_argument(
        "--edge-fallback",
        action="store_true",
        help="Force legacy Edge --app mode over loopback HTTP/WebSocket",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_pythonw_stdio()
    args = build_arg_parser().parse_args(argv)
    panel = "onboarding" if args.onboarding else args.open_panel
    host = SimmyHost(
        port=args.port,
        initial_panel=panel,
        minimized=args.minimized,
        server_mode=bool(args.server),
        edge_fallback=bool(args.edge_fallback),
    )
    try:
        return asyncio.run(host.run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
