"""Simmy 100% Smart-App-Control-proof signed Windows launcher & UI bridge.

Runs strictly under PSF-signed ``pythonw.exe -I -B -m simmy.win_host`` and
renders Simmy's Liquid-Glass floating UI inside Microsoft-signed Edge (or
Google-signed Chrome) in ``--app`` mode, connected over loopback
``http://127.0.0.1:<port>/ui`` and ``ws://127.0.0.1:<port>/ui/ws``.

Architecture (zero unsigned executables, zero extra child brain processes):
  1. Single-instance mutex (``SingleInstanceGuard``) wakes an existing Simmy.
  2. In-process Gemini-only Starlette brain on ``127.0.0.1:<port>`` (uvicorn).
  3. Zero-copy in-process Protocol v1 transport (`InProcessTransport`) to
     `Hub.websocket` (no self-loopback TCP socket), wiring ``WinScreenCapture``,
     ``WinInputDriver``, ``query_foreground_ax``, ``MicRecorder`` +
     ``SpeakerPlayer`` (adaptive Echo Guard + barge-in), ``WinOverlayHost``
     (with floating Simmy Bot cursor companion), ``WinTrayHost`` + global
     ``Ctrl+Shift+Space``, and ``EscapeKillHook``.
  4. Loopback WebSocket bridge ``/ui/ws`` streaming compact state, transcripts,
     action status, confirmation prompts, rate-limit cooldowns, and logs to
     ``src/simmy/ui/simmy_glass.html``.
"""

from __future__ import annotations

import argparse
import asyncio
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

from . import redact as redact_mod
from . import win_capture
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
from .draw import ALL_DRAW_VERBS
from .live.tools_consolidated import CONSOLIDATED_TOOLS
from .redact import redact
from .server import Hub, _start_windows_control, create_app, socket_path
from .server.session import HEADER
from .server.transport import InProcessTransport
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
)
from .win_uia import extract_window_context, format_uia_summary, query_foreground_ax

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


VALID_THEMES = frozenset({"dark", "light"})
VALID_MODES = frozenset({"drive"})
VALID_ACTION_SPEEDS = frozenset({"careful", "slow", "deliberate", "balanced", "fast"})
VALID_FOCUS_POLICIES = frozenset({"automatic", "keep-in-simmy", "keep-in-target"})
VALID_PANELS = frozenset({"compact", "onboarding", "settings", "palette", "chat"})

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
    "echo_guard": True,
    "live_primary": True,
    "track_a_direct": False,
    "planner_model": PERMITTED_GEMINI_PLANNER_MODELS[0],
    "live_model": PERMITTED_GEMINI_LIVE_MODELS[0],
    "default_mode": "drive",
    "private_scope": False,
    "target_app": "",
    "auto_resume_on_idle": False,
    "autostart_on_login": False,
    "window_pos": None,
}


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

    for bkey in (
        "onboarding_complete",
        "overlays_enabled",
        "voice_enabled",
        "echo_guard",
        "live_primary",
        "track_a_direct",
        "private_scope",
        "auto_resume_on_idle",
        "autostart_on_login",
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
        return (
            int(disp.get("x", 0)),
            int(disp.get("y", 0)),
            int(disp.get("width", disp.get("w", 1920))),
            int(disp.get("height", disp.get("h", 1080))),
            float(disp.get("scale", 1.0)),
        )
    if isinstance(disp, (tuple, list)) and len(disp) >= 4:
        scale = float(disp[4]) if len(disp) >= 5 else 1.0
        return (int(disp[0]), int(disp[1]), int(disp[2]), int(disp[3]), scale)
    return (
        int(getattr(disp, "x", 0)),
        int(getattr(disp, "y", 0)),
        int(getattr(disp, "width", getattr(disp, "w", 1920))),
        int(getattr(disp, "height", getattr(disp, "h", 1080))),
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
    cfg.provider = f"gemini:{clean['planner_model']}"
    cfg.live_provider = f"gemini-live:{clean['live_model']}"
    cfg.grounder = f"gemini:{clean['planner_model']}"
    cfg.stt = f"gemini:{clean['planner_model']}"
    return cfg


# ----------------------------------------------------------- Simmy Glass Host
class SimmyHost:
    """Coordinates in-process brain, native Windows backends, Edge app window, and /ui/ws."""

    def __init__(
        self,
        *,
        port: int = DEFAULT_PORT,
        settings: dict[str, Any] | None = None,
        initial_panel: str | None = None,
        minimized: bool = False,
        settings_file: Path | None = None,
        native_mod: Any = None,
    ) -> None:
        self.port = int(port)
        self.settings_file = settings_file
        self.settings = sanitize_settings(settings) if settings is not None else load_settings(settings_file)
        self.minimized = minimized
        self.native = native_mod

        if initial_panel in VALID_PANELS:
            self.panel = initial_panel
        elif not self.settings.get("onboarding_complete", False) and not has_gemini_api_key():
            self.panel = "onboarding"
        else:
            self.panel = "compact"

        self.cfg = _build_brain_config(self.settings)
        self.hub = Hub(self.cfg)
        self._window_nonce: str = secrets.token_hex(16)
        self.app = create_app(self.cfg, hub=self.hub, ui_ws_handler=self.handle_ui_ws)
        self.app.state.ui_ws_token = self._window_nonce

        # Runtime state
        self.loop: asyncio.AbstractEventLoop | None = None
        self.stop_event = asyncio.Event()
        self.ui_clients: set[Any] = set()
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
        self._track_a_history: list[dict[str, Any]] = []
        self._suppress_live_stop_idle: bool = False
        self._stale_frame_refreshes: int = 0
        self._last_uia_summary: str = ""
        self._last_uia_elements: list[dict[str, Any]] = []

        # Media / capture / echo guard state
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
        self._mic_queue: queue.SimpleQueue[bytes] = queue.SimpleQueue()

        # Native handles (Windows only)
        self.capture: Any = None
        self.input_driver: Any = None
        self.overlay: Any = None
        self.mic: Any = None
        self.speaker: Any = None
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

    # ----------------------------------------------------------- init / state
    def init_payload(self) -> dict[str, Any]:
        has_key = has_gemini_api_key()
        key_hint = mask_api_key(load_gemini_api_key()) if has_key else ""
        return {
            "type": "init",
            "settings": copy.deepcopy(self.settings),
            "has_key": has_key,
            "key_hint": key_hint,
            "audio_info": _parse_audio_info(self.native),
            "hotkey": self.settings["hotkey"],
            "brain_ready": self.brain_ready,
            "panel": self.panel,
            "models": {
                "live": list(PERMITTED_GEMINI_LIVE_MODELS),
                "planner": list(PERMITTED_GEMINI_PLANNER_MODELS),
            },
        }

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

        if kind == "submit_text":
            text = str(msg.get("text") or "").strip()
            if text:
                await self._handle_submit_text(text)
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
        elif kind == "drag_start":
            self._begin_ui_drag()
        elif kind == "move_by":
            dx = int(msg.get("dx", 0) or 0)
            dy = int(msg.get("dy", 0) or 0)
            if (dx or dy) and self.ui_hwnd and self.native is not None and hasattr(self.native, "move_window_by"):
                with contextlib.suppress(Exception):
                    self.native.move_window_by(self.ui_hwnd, dx, dy)
        elif kind == "minimize":
            if self.ui_hwnd and self.native is not None and hasattr(self.native, "minimize_window"):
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
        elif kind == "test_api_key":
            await self._handle_test_api_key(msg)
        elif kind == "delete_api_key":
            await self._handle_delete_api_key()
        elif kind == "open_api_key_page":
            await self._handle_open_api_key_page()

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
    async def _handle_submit_text(self, text: str) -> None:
        self._last_activity_at = time.monotonic()
        self.paused = False
        self._flush_speaker()
        self.negation_lock.update_from_turn(text, from_user=True)
        await self.broadcast_ui({"type": "transcript", "role": "user", "text": text, "final": True})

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
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply, "final": True})
            return True, "", False

        if name == "say":
            reply = str(args.get("text") or "").strip()
            if reply:
                contradiction = check_answer_contradiction(reply)
                if contradiction:
                    log.warning("Track A say contradiction: %s", contradiction)
                    await self.emit_log(f"Consistency warning: {contradiction}")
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
        if jpeg_bytes is None:
            cap = self._ensure_capture()
            if cap is not None:
                with contextlib.suppress(Exception):
                    grabbed = await asyncio.to_thread(cap.grab)
                    jpeg_bytes = self._extract_jpeg_bytes(grabbed) or None
                    if jpeg_bytes:
                        self._last_frame_jpeg = jpeg_bytes

        uia_summary, uia_elements = await self._capture_uia_summary()

        exec_obj = executor or TrackAExecutor(
            model=self.settings["planner_model"],
            api_key=load_gemini_api_key(),
            negation_lock=self.negation_lock,
        )
        run_fn = getattr(exec_obj, "run", None) or getattr(exec_obj, "execute", None)
        result = await run_fn(
            text,
            jpeg_bytes=jpeg_bytes,
            uia_summary=uia_summary,
            tools=CONSOLIDATED_TOOLS if tools is None else tools,
            negation_lock=self.negation_lock,
        )
        self._track_a_history.append({"user": text[:300], "ok": bool(getattr(result, "ok", False))})
        if len(self._track_a_history) > 12:
            del self._track_a_history[:-12]

        any_mutated = False
        if getattr(result, "ok", False):
            tool_calls = getattr(result, "tool_calls", None) or []
            for tc in tool_calls:
                if isinstance(tc, dict):
                    ok_tc, _err_tc, mutated = await self._execute_track_a_tool_call(tc, uia_elements=uia_elements)
                    any_mutated = any_mutated or mutated
                    if not ok_tc:
                        break
            if any_mutated and self.brain_ws is not None and not self.paused:
                await self._capture_and_send_frame()
            reply_text = str(getattr(result, "text", "") or "").strip()
            if reply_text:
                await self.broadcast_ui({"type": "transcript", "role": "agent", "text": reply_text, "final": True})
        elif getattr(result, "blocked_reason", ""):
            await self.emit_log(f"Track A blocked: {result.blocked_reason}")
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
        self._flush_speaker()
        self._stop_mic_device()
        self.mic_on = False
        self.mic_level = 0.0
        self.task_active = False
        self._suppress_live_stop_idle = False
        self.paused = True
        self.pending_text_after_live = None
        self._release_all_input()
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
        self.cfg.provider = f"gemini:{self.settings['planner_model']}"
        self.cfg.live_provider = f"gemini-live:{self.settings['live_model']}"
        self.cfg.grounder = f"gemini:{self.settings['planner_model']}"
        self.cfg.stt = f"gemini:{self.settings['planner_model']}"
        self.cfg.gemini_only = True
        self.cfg.decider = "local"

        if not self.settings["echo_guard"]:
            self._speaker_guard_until = 0.0
            self._barge_in_streak = 0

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

    # ------------------------------------------------------------ Live & audio
    async def _start_live(self, *, with_mic: bool) -> None:
        if self.brain_ws is None:
            return
        if self.live_on:
            if with_mic and not self.mic_on:
                if self._start_mic_device():
                    self.mic_on = True
                    await self._capture_and_send_frame()
                    await self.emit_state("listening")
            return

        if with_mic:
            if self._start_mic_device():
                self.mic_on = True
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
        if self.live_on and self.brain_ws is not None:
            await self._send_brain("input.audio.end")
        await self.emit_state("thinking" if self.task_active else "idle", mic_level=0.0)

    def _on_mic_chunk(self, chunk: bytes) -> None:
        if chunk:
            self._mic_queue.put(bytes(chunk))

    def _start_mic_device(self) -> bool:
        if self.mic is not None:
            return True
        if self.native is None or not hasattr(self.native, "MicRecorder"):
            return False
        # Drain any stale buffered chunks
        while True:
            try:
                self._mic_queue.get_nowait()
            except queue.Empty:
                break
        try:
            rec = self.native.MicRecorder(on_chunk=self._on_mic_chunk)
            rec.start()
            self.mic = rec
            return True
        except Exception as exc:
            log.warning("MicRecorder failed: %s", exc)
            return False

    def _stop_mic_device(self) -> None:
        if self.mic is None:
            return
        with contextlib.suppress(Exception):
            self.mic.stop()
        self.mic = None

    def _ensure_speaker(self) -> None:
        if self.speaker is not None:
            return
        if self.native is None or not hasattr(self.native, "SpeakerPlayer"):
            return
        try:
            sp = self.native.SpeakerPlayer()
            sp.start()
            self.speaker = sp
        except Exception as exc:
            log.warning("SpeakerPlayer unavailable: %s", exc)
            self.speaker = None

    def _flush_speaker(self) -> None:
        if self.speaker is not None:
            with contextlib.suppress(Exception):
                self.speaker.flush()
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
                if self.brain_ws is not None and self.live_on and self.mic_on and self.mic is not None:
                    chunks = self._drain_mic_chunks()
                    echo_guarded = self._is_echo_guarded()
                    if echo_guarded:
                        sp_lvl = self._speaker_output_level()
                        thresh = max(0.16, sp_lvl * 1.9 + 0.05)
                        barged_in = False
                        last_rms = 0.0
                        for chunk in chunks:
                            if barged_in:
                                last_rms = self._pcm_rms(chunk)
                                await self._send_audio_chunk(chunk)
                                continue
                            rms = self._pcm_rms(chunk)
                            if rms >= thresh:
                                self._barge_in_streak += 1
                                if self._barge_in_streak >= 2:
                                    # 2 consecutive loud near-field chunks -> instant barge-in!
                                    self._flush_speaker()
                                    self._barge_in_streak = 0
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
                            new_level = self._pcm_rms(chunk)
                            await self._send_audio_chunk(chunk)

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
        self._audio_seq += 1
        header = HEADER.pack(2, time.monotonic() - self._epoch, self._audio_seq)
        await self.brain_ws.send(header + pcm)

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
                self.mic_on = False
                self.task_active = False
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
            self._last_voice_out_at = time.monotonic()
            self._ensure_speaker()
            if self.speaker is not None:
                with contextlib.suppress(Exception):
                    self.speaker.play(body)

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
            await self.emit_state(mapped)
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
            if role == "agent" and is_final:
                self.task_active = False
                await self.emit_state("listening" if self.mic_on else "idle", action_status="")
            await self.broadcast_ui({"type": "transcript", "role": role, "text": text, "final": is_final})
        elif kind == "say":
            text = str(data.get("text") or "").strip()
            if text:
                if not self.live_on:
                    contradiction = check_answer_contradiction(text)
                    if contradiction:
                        log.warning("Track A contradiction in say event: %s", contradiction)
                        await self.emit_log(f"Consistency warning: {contradiction}")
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
            if interrupted or (who == "user" and active and not self.settings.get("echo_guard", True)):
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

        results: list[dict[str, Any]] = []
        has_window_change = False
        has_mutating = False
        overlay_touched = False

        for item in cmds:
            cmd_id = str(item.get("cmd_id") or "")
            line = str(item.get("line") or "").strip()
            mode = "drive"
            ok, err, did_mutate, did_win, did_overlay = await self._execute_single_command(line, mode)
            has_mutating = has_mutating or did_mutate
            has_window_change = has_window_change or did_win
            overlay_touched = overlay_touched or did_overlay
            results.append({"cmd_id": cmd_id, "at": time.monotonic() - self._epoch, "ok": ok, "error": err})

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

        # Show floating Simmy Bot cursor companion on clicks/drags
        if verb in ("click", "double", "move") and "x" in args and "y" in args:
            self._show_simmy_cursor(
                args["x"],
                args["y"],
                label="Clicking" if verb != "move" else "Moving",
                frame_coords=True,
            )
        elif verb == "drag" and all(k in args for k in ("x1", "y1", "x2", "y2")):
            self._show_simmy_cursor(args["x2"], args["y2"], label="Dragging", frame_coords=True)
        elif verb == "drag_path" and args.get("points"):
            px, py = args["points"][-1]
            self._show_simmy_cursor(px, py, label="Dragging", frame_coords=True)

        driver = self._ensure_input_driver()
        if driver is None:
            return False, "input driver unavailable", False, False, False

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
        return True, None

    def _show_simmy_cursor(self, x: float, y: float, *, label: str = "", frame_coords: bool = False) -> None:
        if self.overlay is None or not self.settings.get("overlays_enabled", True):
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
        if not self.ui_hwnd or self.native is None or not hasattr(self.native, "style_glass_window"):
            return
        exclude_capture = os.environ.get("SIMMY_ALLOW_CAPTURE_TEST") != "1"
        dark = self.settings.get("theme", "dark") == "dark"
        with contextlib.suppress(Exception):
            self.native.style_glass_window(
                self.ui_hwnd,
                dark=dark,
                exclude_capture=exclude_capture,
            )

    def _resize_ui_window(self, width: int, height: int) -> None:
        if not self.ui_hwnd or self.native is None or not hasattr(self.native, "resize_window"):
            return
        if self._is_maximized:
            return
        w = max(240, min(1920, int(width)))
        h = max(44, min(1080, int(height)))
        top_crop = int(getattr(self, "_chrome_h", 38))
        side_crop = int(getattr(self, "_chrome_w", 0))
        with contextlib.suppress(Exception):
            self.native.resize_window(self.ui_hwnd, w, h, top_crop=top_crop, side_crop=side_crop)

    async def _handle_toggle_maximize(self) -> None:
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
            px: int | None = None
            py: int | None = None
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
        with contextlib.suppress(Exception):
            self.native.begin_window_drag(self.ui_hwnd)

    def _capture_external_foreground(self, candidate: int = 0) -> None:
        fg = candidate
        if not fg and self.native is not None and hasattr(self.native, "foreground_hwnd"):
            with contextlib.suppress(Exception):
                fg = int(self.native.foreground_hwnd() or 0)
        if fg and fg != self.ui_hwnd:
            self.prev_foreground_hwnd = fg

    def _restore_external_focus(self) -> None:
        if not self.prev_foreground_hwnd or self.native is None or not hasattr(self.native, "restore_foreground"):
            return
        with contextlib.suppress(Exception):
            self.native.restore_foreground(self.prev_foreground_hwnd)

    def _show_ui_window(self, prev_foreground: int = 0) -> None:
        if not self.ui_hwnd or self.native is None:
            return
        self._capture_external_foreground(prev_foreground)
        if hasattr(self.native, "show_window"):
            with contextlib.suppress(Exception):
                self.native.show_window(self.ui_hwnd)

    async def _hide_ui_window(self) -> None:
        if self.ui_hwnd and self.native is not None and hasattr(self.native, "hide_window"):
            with contextlib.suppress(Exception):
                self.native.hide_window(self.ui_hwnd)
        self._restore_external_focus()

    def toggle_ui_visibility(self, prev_foreground: int = 0) -> None:
        if not self.ui_hwnd or self.native is None:
            return
        visible = True
        if hasattr(self.native, "is_window_visible"):
            with contextlib.suppress(Exception):
                visible = bool(self.native.is_window_visible(self.ui_hwnd))
        if visible:
            if self.loop is not None:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self._hide_ui_window()))
        else:
            self._show_ui_window(prev_foreground)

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
        elif kind == "hotkey_conflict":
            reason = str(payload.get("reason") or "hotkey conflict")
            if self.loop is not None:
                self.loop.call_soon_threadsafe(lambda: asyncio.create_task(self.emit_log(f"Hotkey: {reason}")))

    def request_shutdown(self) -> None:
        if self.loop is not None and not self.stop_event.is_set():
            self.loop.call_soon_threadsafe(self.stop_event.set)
        else:
            self.stop_event.set()

    # --------------------------------------------------------- Native setup
    def _init_native_subsystems(self) -> bool:
        """Initialize DPI, single-instance guard, overlay, tray, hotkey, and Esc x2 hook."""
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

        if hasattr(self.native, "WinOverlayHost"):
            with contextlib.suppress(Exception):
                self.overlay = self.native.WinOverlayHost(auto_start=True)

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
                    on_kill=lambda: (
                        self.loop
                        and self.loop.call_soon_threadsafe(
                            lambda: asyncio.create_task(self._handle_stop(scope="escape"))
                        )
                    ),
                    auto_start=True,
                )

        return True

    def _cleanup_native(self) -> None:
        self._flush_speaker()
        self._stop_mic_device()
        self._release_all_input()
        for obj in (self.speaker, self.capture, self.overlay, self.esc_hook, self.tray, self.guard):
            if obj is None:
                continue
            for method in ("stop", "close", "release"):
                fn = getattr(obj, method, None)
                if callable(fn):
                    with contextlib.suppress(Exception):
                        fn()
                    break
        if self.ui_hwnd:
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
        import uvicorn

        self.loop = asyncio.get_running_loop()
        with contextlib.suppress(Exception):
            migrate_legacy_paths()
        with contextlib.suppress(Exception):
            install_faulthandler()
        load_gemini_api_key()

        if not self._init_native_subsystems():
            return 0

        chosen_port = _pick_available_port(self.port)
        if chosen_port != self.port:
            log.info("Port %d is busy; using loopback port %d instead.", self.port, chosen_port)
            self.port = chosen_port

        uv_cfg = uvicorn.Config(
            self.app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            ws="websockets",
            ws_max_size=8 << 20,
        )
        server = uvicorn.Server(uv_cfg)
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

        control_cm = None
        if sys.platform == "win32":
            with contextlib.suppress(Exception):
                control_cm = await _start_windows_control(self.hub, socket_path(self.port))

        client_task = asyncio.create_task(self._brain_client_loop())
        pump_task = asyncio.create_task(self._media_pump_loop())
        watch_task: asyncio.Task[Any] | None = None

        if sys.platform == "win32":
            self._launch_browser()
            watch_task = asyncio.create_task(self._attach_and_watch_browser())

        try:
            await self.stop_event.wait()
        finally:
            server.should_exit = True
            for t in (pump_task, client_task, watch_task):
                if t is not None and not t.done():
                    t.cancel()
            await asyncio.gather(
                *[t for t in (pump_task, client_task, watch_task, server_task) if t is not None],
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
    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_pythonw_stdio()
    args = build_arg_parser().parse_args(argv)
    panel = "onboarding" if args.onboarding else args.open_panel
    host = SimmyHost(port=args.port, initial_panel=panel, minimized=args.minimized)
    try:
        return asyncio.run(host.run())
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
