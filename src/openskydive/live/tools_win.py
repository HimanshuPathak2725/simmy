"""Beyond-Skydive OS, workspace, clipboard, file, and system intelligence helpers.

Zero extra third-party dependencies: uses Python stdlib + Win32 ctypes on Windows,
with clean cross-platform fallbacks so offline tests run anywhere.
"""

from __future__ import annotations

import csv
import ctypes
import io
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

from ..redact import MARK as REDACT_MARK
from ..redact import redact

CF_UNICODETEXT = 13
GMEM_MOVEABLE = 0x0002
PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
DWMWA_CLOAKED = 14

MAX_CLIPBOARD_READ_CHARS = 16_000
MAX_CLIPBOARD_WRITE_CHARS = 16_000
MAX_FILE_READ_CHARS = 16_000

_SEARCH_MAX_DEPTH = 4
_SEARCH_MAX_VISITED = 3500
_SEARCH_TIMEOUT_S = 1.8

# Directories never traversed during local file search.
_SKIP_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "appdata",
        "application data",
        "__pycache__",
        ".mypy_cache",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".azure",
        ".docker",
        ".cache",
        ".config",
        "$recycle.bin",
        "system volume information",
        "windows",
        "programdata",
        "program files",
        "program files (x86)",
    }
)

# Sensitive directory segments that are strictly refused for both search and read.
_SENSITIVE_DIR_PARTS = frozenset(
    {
        ".ssh",
        ".gnupg",
        ".aws",
        ".kube",
        ".azure",
        ".docker",
        "appdata",
        "application data",
        "credential manager",
        "credentials",
        "vault",
        "keychains",
    }
)

_SENSITIVE_EXACT_NAMES = frozenset(
    {
        ".env",
        "id_rsa",
        "id_dsa",
        "id_ecdsa",
        "id_ed25519",
        "id_rsa.pub",
        "known_hosts",
        "authorized_keys",
        "login data",
        "login data for account",
        "cookies",
        "web data",
        "local state",
        "ntuser.dat",
        "sam",
        "shadow",
        "passwd",
        ".netrc",
        "_netrc",
        ".npmrc",
        ".pypirc",
        ".git-credentials",
        "credentials",
        "credentials.json",
        "credentials.yml",
        "credentials.yaml",
        "secrets.json",
        "secrets.yml",
        "secrets.yaml",
        "key4.db",
        "logins.json",
    }
)

_SENSITIVE_EXTENSIONS = frozenset(
    {
        ".pem",
        ".key",
        ".p12",
        ".pfx",
        ".jks",
        ".keystore",
        ".kdbx",
        ".ppk",
        ".ovpn",
        ".env",
    }
)

_SENSITIVE_NAME_RE = re.compile(
    r"(?:^|[._\-\s])(?:secret|secrets|token|tokens|password|passwords|passwd|credential|credentials|private[_-]?key|id_rsa|id_ed25519)(?:$|[._\-\s])",
    re.I,
)

_BINARY_EXTENSIONS = frozenset(
    {
        ".exe",
        ".dll",
        ".sys",
        ".bin",
        ".dat",
        ".zip",
        ".7z",
        ".rar",
        ".tar",
        ".gz",
        ".bz2",
        ".xz",
        ".pdf",
        ".png",
        ".jpg",
        ".jpeg",
        ".gif",
        ".webp",
        ".bmp",
        ".ico",
        ".svgz",
        ".mp3",
        ".mp4",
        ".wav",
        ".flac",
        ".ogg",
        ".avi",
        ".mkv",
        ".mov",
        ".wmv",
        ".sqlite",
        ".sqlite3",
        ".db",
        ".pyc",
        ".pyo",
        ".pyd",
        ".so",
        ".dylib",
        ".o",
        ".obj",
        ".class",
        ".jar",
        ".docx",
        ".xlsx",
        ".pptx",
        ".msi",
        ".iso",
        ".dmg",
        ".pkg",
        ".lnk",
    }
)

# Extra secret patterns beyond openskydive.redact._PATTERNS for clipboard protection.
_EXTRA_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private key", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("AWS access key", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")),
    ("GitHub token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("Slack token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{10,}\b")),
    ("Stripe key", re.compile(r"\b[sr]k_(?:live|test)_[A-Za-z0-9]{16,}\b")),
    (
        "credential assignment",
        re.compile(r"(?im)^\s*(?:password|passwd|pwd|secret|api[_-]?key|access[_-]?token|private[_-]?key)\s*[:=]\s*\S{6,}"),
    ),
)

_IGNORED_WINDOW_PROCS = frozenset(
    {
        "simmy",
        "simmy-app",
        "simmy-desktop",
        "openskydive",
        "openskydive-app",
        "textinputhost",
        "shellexperiencehost",
        "startmenuexperiencehost",
        "searchhost",
        "searchapp",
        "lockapp",
    }
)

_IGNORED_WINDOW_CLASSES = frozenset(
    {
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
        "NotifyIconOverflowWindow",
        "TopLevelWindowForOverflowXamlIsland",
    }
)

_IGNORED_WINDOW_TITLES = frozenset(
    {
        "program manager",
        "windows input experience",
        "microsoft text input application",
    }
)


# ---------------------------------------------------------------------------
# Path & secret safety helpers (cross-platform, unit-testable everywhere)
# ---------------------------------------------------------------------------


def is_sensitive_path(path: Path, *, base: Path | None = None) -> bool:
    """Return True if `path` looks like a secret, credential, key, or sensitive OS path."""
    check_path = path
    if base is not None:
        try:
            check_path = path.relative_to(base)
        except ValueError:
            check_path = path
    parts_low = [p.casefold() for p in check_path.parts]
    if any(part in _SENSITIVE_DIR_PARTS for part in parts_low[:-1]):
        return True
    name_low = path.name.casefold()
    if not name_low:
        return True
    if name_low in _SENSITIVE_EXACT_NAMES:
        return True
    if name_low.startswith(".env.") or name_low.endswith(".env"):
        return True
    if path.suffix.casefold() in _SENSITIVE_EXTENSIONS:
        return True
    if "credentials" in name_low or "secret" in name_low or "password" in name_low or "passwd" in name_low:
        return True
    if _SENSITIVE_NAME_RE.search(name_low):
        return True
    return False


def looks_like_secret(text: str) -> str | None:
    """Return a short reason if `text` appears to contain a raw secret/token/key, else None."""
    if not text:
        return None
    if redact(text) != text:
        return "API key, auth header, or JWT token"
    for label, pattern in _EXTRA_SECRET_PATTERNS:
        if pattern.search(text):
            return label
    return None


def sanitize_clipboard_text(text: str, max_chars: int = 4000) -> dict[str, Any]:
    """Validate and bound clipboard text before returning it to the live model."""
    limit = max(1, min(MAX_CLIPBOARD_READ_CHARS, int(max_chars or 4000)))
    if not text:
        return {"ok": True, "text": "", "empty": True, "length": 0, "truncated": False}
    reason = looks_like_secret(text)
    if reason is not None:
        return {
            "ok": False,
            "blocked": True,
            "error": (
                f"Clipboard appears to contain a sensitive {reason} and was not read for safety."
            ),
        }
    return {
        "ok": True,
        "text": text[:limit],
        "empty": False,
        "length": len(text),
        "truncated": len(text) > limit,
    }


# ---------------------------------------------------------------------------
# 1. Open windows enumeration (Win32 ctypes)
# ---------------------------------------------------------------------------


def list_open_windows(limit: int = 25) -> list[dict[str, Any]]:
    """Return visible top-level windows across the Windows desktop."""
    max_items = max(1, min(100, int(limit or 25)))
    if sys.platform != "win32":
        return []

    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    try:
        dwmapi = ctypes.WinDLL("dwmapi", use_last_error=True)
        dwmapi.DwmGetWindowAttribute.argtypes = [
            wintypes.HWND,
            wintypes.DWORD,
            ctypes.c_void_p,
            wintypes.DWORD,
        ]
        dwmapi.DwmGetWindowAttribute.restype = ctypes.c_long
    except Exception:
        dwmapi = None

    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.IsZoomed.restype = wintypes.BOOL
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.restype = ctypes.c_int
    user32.GetWindowTextW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowTextW.restype = ctypes.c_int
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetClassNameW.restype = ctypes.c_int
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.GetWindowRect.restype = wintypes.BOOL
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowThreadProcessId.restype = wintypes.DWORD

    kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = [
        wintypes.HANDLE,
        wintypes.DWORD,
        wintypes.LPWSTR,
        ctypes.POINTER(wintypes.DWORD),
    ]
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel32.CloseHandle.restype = wintypes.BOOL

    own_pid = os.getpid()
    windows: list[dict[str, Any]] = []

    def _is_cloaked(hwnd: int) -> bool:
        if dwmapi is None:
            return False
        cloaked = wintypes.DWORD(0)
        hr = dwmapi.DwmGetWindowAttribute(hwnd, DWMWA_CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
        return hr == 0 and cloaked.value != 0

    def _proc_stem(pid_val: int) -> str:
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_val)
        if not handle:
            return ""
        try:
            size = wintypes.DWORD(32768)
            buf = ctypes.create_unicode_buffer(size.value)
            if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
                return Path(buf.value).stem.casefold()
            return ""
        finally:
            kernel32.CloseHandle(handle)

    enum_cb_type = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

    def _visit(hwnd: int, _lparam: int) -> bool:
        if len(windows) >= max_items:
            return False
        if not user32.IsWindowVisible(hwnd):
            return True
        if _is_cloaked(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            return True
        title_buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, title_buf, length + 1)
        title = " ".join(title_buf.value.split()).strip()
        if not title or title.casefold() in _IGNORED_WINDOW_TITLES:
            return True

        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, len(cls_buf))
        cls_name = cls_buf.value
        if cls_name in _IGNORED_WINDOW_CLASSES:
            return True

        pid = wintypes.DWORD(0)
        user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if pid.value == own_pid:
            return True
        app = _proc_stem(pid.value) or "unknown"
        if app in _IGNORED_WINDOW_PROCS:
            return True
        if app == "explorer" and cls_name not in {"CabinetWClass", "ExploreWClass"}:
            return True

        iconic = bool(user32.IsIconic(hwnd))
        zoomed = bool(user32.IsZoomed(hwnd))
        rect = wintypes.RECT()
        if not user32.GetWindowRect(hwnd, ctypes.byref(rect)):
            return True
        w = max(0, int(rect.right - rect.left))
        h = max(0, int(rect.bottom - rect.top))
        if not iconic and (w <= 1 or h <= 1):
            return True

        state = "minimized" if iconic else ("maximized" if zoomed else "normal")
        windows.append(
            {
                "app": app,
                "title": title[:200],
                "state": state,
                "rect": [int(rect.left), int(rect.top), w, h],
            }
        )
        return True

    user32.EnumWindows(enum_cb_type(_visit), 0)
    return windows


# ---------------------------------------------------------------------------
# 2. Clipboard read & write (Win32 ctypes)
# ---------------------------------------------------------------------------


def _win_get_clipboard_text() -> str:
    """Read raw Unicode text from the Windows clipboard."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.IsClipboardFormatAvailable.argtypes = [wintypes.UINT]
    user32.IsClipboardFormatAvailable.restype = wintypes.BOOL
    user32.GetClipboardData.argtypes = [wintypes.UINT]
    user32.GetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL

    opened = False
    for _ in range(4):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)
    if not opened:
        raise OSError("Windows clipboard is busy; try again")
    try:
        if not user32.IsClipboardFormatAvailable(CF_UNICODETEXT):
            return ""
        handle = user32.GetClipboardData(CF_UNICODETEXT)
        if not handle:
            return ""
        ptr = kernel32.GlobalLock(handle)
        if not ptr:
            return ""
        try:
            return ctypes.wstring_at(ptr)
        finally:
            kernel32.GlobalUnlock(handle)
    finally:
        user32.CloseClipboard()


def _win_set_clipboard_text(text: str) -> None:
    """Write Unicode text to the Windows clipboard."""
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)

    user32.OpenClipboard.argtypes = [wintypes.HWND]
    user32.OpenClipboard.restype = wintypes.BOOL
    user32.CloseClipboard.argtypes = []
    user32.CloseClipboard.restype = wintypes.BOOL
    user32.EmptyClipboard.argtypes = []
    user32.EmptyClipboard.restype = wintypes.BOOL
    user32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    user32.SetClipboardData.restype = wintypes.HANDLE
    kernel32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    kernel32.GlobalAlloc.restype = wintypes.HGLOBAL
    kernel32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalLock.restype = ctypes.c_void_p
    kernel32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalUnlock.restype = wintypes.BOOL
    kernel32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    kernel32.GlobalFree.restype = wintypes.HGLOBAL

    encoded = (text + "\x00").encode("utf-16-le")
    hmem = kernel32.GlobalAlloc(GMEM_MOVEABLE, len(encoded))
    if not hmem:
        raise MemoryError("GlobalAlloc failed for clipboard write")
    ptr = kernel32.GlobalLock(hmem)
    if not ptr:
        kernel32.GlobalFree(hmem)
        raise OSError("GlobalLock failed for clipboard write")
    try:
        ctypes.memmove(ptr, encoded, len(encoded))
    finally:
        kernel32.GlobalUnlock(hmem)

    opened = False
    for _ in range(4):
        if user32.OpenClipboard(None):
            opened = True
            break
        time.sleep(0.015)
    if not opened:
        kernel32.GlobalFree(hmem)
        raise OSError("Windows clipboard is busy; try again")
    try:
        user32.EmptyClipboard()
        if not user32.SetClipboardData(CF_UNICODETEXT, hmem):
            kernel32.GlobalFree(hmem)
            raise OSError("SetClipboardData failed")
    finally:
        user32.CloseClipboard()


def clipboard_read(max_chars: int = 4000) -> dict[str, Any]:
    """Read Windows clipboard Unicode text safely (refuses raw secrets/keys/JWTs)."""
    if sys.platform != "win32":
        return {"ok": False, "error": "Clipboard access is only available on Windows"}
    try:
        raw = _win_get_clipboard_text()
    except Exception as exc:
        return {"ok": False, "error": f"Could not read clipboard: {exc}"}
    return sanitize_clipboard_text(raw, max_chars=max_chars)


def clipboard_write(text: str) -> dict[str, Any]:
    """Write Unicode text to the Windows clipboard (max 16,000 chars)."""
    if not isinstance(text, str):
        return {"ok": False, "error": "clipboard_write requires text"}
    if len(text) > MAX_CLIPBOARD_WRITE_CHARS:
        return {
            "ok": False,
            "error": f"Clipboard text exceeds maximum length of {MAX_CLIPBOARD_WRITE_CHARS} characters",
        }
    if sys.platform != "win32":
        return {"ok": False, "error": "Clipboard access is only available on Windows"}
    try:
        _win_set_clipboard_text(text)
    except Exception as exc:
        return {"ok": False, "error": f"Could not write clipboard: {exc}"}
    return {"ok": True, "length": len(text)}


# ---------------------------------------------------------------------------
# 3. Safe local file search & text preview
# ---------------------------------------------------------------------------


def _search_roots(home: Path, folder: str) -> tuple[list[tuple[Path, int]], str | None]:
    """Return list of `(root_dir, max_depth)` pairs for `folder`, or an error."""
    key = (folder or "user").strip().lower()
    if key == "user":
        candidates: list[tuple[Path, int]] = [
            (home / "Desktop", _SEARCH_MAX_DEPTH),
            (home / "Documents", _SEARCH_MAX_DEPTH),
            (home / "Downloads", _SEARCH_MAX_DEPTH),
            (home / "OneDrive" / "Desktop", _SEARCH_MAX_DEPTH),
            (home / "OneDrive" / "Documents", _SEARCH_MAX_DEPTH),
            (home, 0),  # home root files only (avoid crawling huge dev/app folders)
        ]
    elif key == "desktop":
        candidates = [(home / "Desktop", _SEARCH_MAX_DEPTH), (home / "OneDrive" / "Desktop", _SEARCH_MAX_DEPTH)]
    elif key == "documents":
        candidates = [(home / "Documents", _SEARCH_MAX_DEPTH), (home / "OneDrive" / "Documents", _SEARCH_MAX_DEPTH)]
    elif key == "downloads":
        candidates = [(home / "Downloads", _SEARCH_MAX_DEPTH)]
    elif key == "home":
        candidates = [(home, _SEARCH_MAX_DEPTH)]
    else:
        return [], f"unknown folder {folder!r}; use 'user', 'desktop', 'documents', 'downloads', or 'home'"

    roots: list[tuple[Path, int]] = []
    seen: set[Path] = set()
    for path, depth in candidates:
        try:
            if not path.is_dir():
                continue
            resolved = path.resolve()
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        roots.append((resolved, depth))
    return roots, None


def search_local_files(
    query: str,
    folder: str = "user",
    limit: int = 15,
    *,
    home_dir: Path | None = None,
) -> dict[str, Any]:
    """Fast, bounded non-destructive search across Desktop/Documents/Downloads/user home."""
    q = (query or "").strip()
    if not q:
        return {"ok": False, "error": "search_files requires a non-empty query"}
    tokens = [t for t in q.casefold().split() if t]
    max_results = max(1, min(50, int(limit or 15)))
    home = (home_dir or Path.home()).resolve()
    roots, err = _search_roots(home, folder)
    if err:
        return {"ok": False, "error": err}

    deadline = time.monotonic() + _SEARCH_TIMEOUT_S
    visited = 0
    timed_out = False
    seen_files: set[Path] = set()
    found: list[tuple[float, dict[str, Any]]] = []

    for root, max_depth in roots:
        stack: list[tuple[Path, int]] = [(root, 0)]
        while stack:
            if visited >= _SEARCH_MAX_VISITED:
                break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            current, depth = stack.pop()
            try:
                with os.scandir(current) as it:
                    for entry in it:
                        visited += 1
                        if visited > _SEARCH_MAX_VISITED:
                            break
                        if visited % 128 == 0 and time.monotonic() >= deadline:
                            timed_out = True
                            break
                        try:
                            if entry.is_symlink():
                                continue
                            name = entry.name
                            name_low = name.casefold()
                            p = Path(entry.path)
                            if entry.is_dir(follow_symlinks=False):
                                if depth >= max_depth:
                                    continue
                                if name.startswith(".") or name_low in _SKIP_DIRS or name_low in _SENSITIVE_DIR_PARTS:
                                    continue
                                stack.append((p, depth + 1))
                                continue
                            if not entry.is_file(follow_symlinks=False):
                                continue
                            if is_sensitive_path(p, base=home):
                                continue
                            rel_low = str(p.relative_to(root)).casefold()
                            if all(tok in name_low or tok in rel_low for tok in tokens):
                                resolved_file = p.resolve()
                                if resolved_file in seen_files or is_sensitive_path(resolved_file, base=home):
                                    continue
                                seen_files.add(resolved_file)
                                st = entry.stat(follow_symlinks=False)
                                mod_str = datetime.fromtimestamp(st.st_mtime).astimezone().strftime("%Y-%m-%d %H:%M")
                                found.append(
                                    (
                                        st.st_mtime,
                                        {
                                            "name": name,
                                            "path": str(resolved_file),
                                            "size_kb": round(st.st_size / 1024, 1),
                                            "modified": mod_str,
                                        },
                                    )
                                )
                        except OSError:
                            continue
            except OSError:
                continue
        if visited >= _SEARCH_MAX_VISITED or timed_out:
            break

    found.sort(key=lambda item: item[0], reverse=True)
    matches = [item[1] for item in found[:max_results]]
    return {
        "ok": True,
        "query": q,
        "folder": (folder or "user").strip().lower(),
        "matches": matches,
        "count": len(matches),
        "truncated": timed_out or visited >= _SEARCH_MAX_VISITED or len(found) > max_results,
    }


def _default_allowed_roots() -> tuple[Path, ...]:
    roots = [Path.home().resolve()]
    if sys.platform == "win32":
        c_users = Path("C:\\Users")
        if c_users.is_dir():
            resolved = c_users.resolve()
            if resolved not in roots:
                roots.append(resolved)
    return tuple(roots)


def _matched_root(path: Path, roots: tuple[Path, ...]) -> Path | None:
    matching: list[Path] = []
    for root in roots:
        try:
            if path.is_relative_to(root):
                matching.append(root)
        except ValueError:
            continue
    if not matching:
        return None
    return max(matching, key=lambda r: len(r.parts))


def read_local_text_file(
    path: str,
    max_chars: int = 4000,
    *,
    allowed_roots: tuple[Path, ...] | None = None,
) -> dict[str, Any]:
    """Safe read-only preview of a local text/code/markdown/json/csv/log file."""
    raw_path = (path or "").strip()
    if not raw_path:
        return {"ok": False, "error": "read_text_file requires a file path"}
    limit = max(1, min(MAX_FILE_READ_CHARS, int(max_chars or 4000)))

    try:
        candidate = Path(raw_path).expanduser()
        resolved = candidate.resolve(strict=False)
    except Exception as exc:
        return {"ok": False, "error": f"Invalid path: {exc}"}

    roots = tuple(r.resolve() for r in allowed_roots) if allowed_roots is not None else _default_allowed_roots()
    root_match = _matched_root(resolved, roots)
    if root_match is None:
        return {"ok": False, "blocked": True, "error": "Access refused: file is outside allowed user folders"}

    if is_sensitive_path(candidate, base=root_match) or is_sensitive_path(resolved, base=root_match):
        return {
            "ok": False,
            "blocked": True,
            "error": "Access refused: file or folder appears to contain secrets or credentials",
        }

    if not resolved.exists():
        return {"ok": False, "error": f"File not found: {raw_path}"}
    if not resolved.is_file():
        return {"ok": False, "error": "Path is not a regular file"}

    if resolved.suffix.casefold() in _BINARY_EXTENSIONS:
        return {"ok": False, "blocked": True, "error": f"Refused binary file type ({resolved.suffix})"}

    try:
        size_bytes = resolved.stat().st_size
        read_limit_bytes = max(16_384, limit * 4 + 64)
        with resolved.open("rb") as fh:
            raw = fh.read(read_limit_bytes)
    except OSError as exc:
        return {"ok": False, "error": f"Could not read file: {exc}"}

    if b"\x00" in raw:
        return {"ok": False, "blocked": True, "error": "Refused binary file (contains null bytes)"}

    try:
        decoded = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        sample = raw[:4096]
        if sample:
            ctrl = sum(1 for b in sample if b < 32 and b not in (9, 10, 13))
            if ctrl / len(sample) > 0.15:
                return {"ok": False, "blocked": True, "error": "Refused binary or non-text file"}
        decoded = raw.decode("utf-8", errors="replace")

    safe_text = redact(decoded)
    for label, pat in _EXTRA_SECRET_PATTERNS:
        if pat.search(safe_text):
            safe_text = pat.sub(f"[redacted {label}]", safe_text)

    truncated = len(safe_text) > limit or size_bytes > read_limit_bytes
    return {
        "ok": True,
        "path": str(resolved),
        "name": resolved.name,
        "size_bytes": size_bytes,
        "content": safe_text[:limit],
        "truncated": truncated,
    }


# ---------------------------------------------------------------------------
# 4. System diagnostics snapshot (stdlib + Win32 ctypes)
# ---------------------------------------------------------------------------


def _win_battery_info() -> dict[str, Any] | None:
    from ctypes import wintypes

    class SYSTEM_POWER_STATUS(ctypes.Structure):
        _fields_ = [
            ("ACLineStatus", wintypes.BYTE),
            ("BatteryFlag", wintypes.BYTE),
            ("BatteryLifePercent", wintypes.BYTE),
            ("SystemStatusFlag", wintypes.BYTE),
            ("BatteryLifeTime", wintypes.DWORD),
            ("BatteryFullLifeTime", wintypes.DWORD),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetSystemPowerStatus.argtypes = [ctypes.POINTER(SYSTEM_POWER_STATUS)]
    kernel32.GetSystemPowerStatus.restype = wintypes.BOOL
    st = SYSTEM_POWER_STATUS()
    if not kernel32.GetSystemPowerStatus(ctypes.byref(st)):
        return None
    has_battery = (st.BatteryFlag & 128) == 0 and st.BatteryFlag != 255
    plugged_in: bool | None = True if st.ACLineStatus == 1 else (False if st.ACLineStatus == 0 else None)
    percent: int | None = int(st.BatteryLifePercent) if st.BatteryLifePercent <= 100 else None
    return {
        "has_battery": has_battery,
        "percent": percent,
        "plugged_in": plugged_in,
    }


def _win_memory_info() -> dict[str, Any]:
    from ctypes import wintypes

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_uint64),
            ("ullAvailPhys", ctypes.c_uint64),
            ("ullTotalPageFile", ctypes.c_uint64),
            ("ullAvailPageFile", ctypes.c_uint64),
            ("ullTotalVirtual", ctypes.c_uint64),
            ("ullAvailVirtual", ctypes.c_uint64),
            ("ullAvailExtendedVirtual", ctypes.c_uint64),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    mem = MEMORYSTATUSEX()
    mem.dwLength = ctypes.sizeof(MEMORYSTATUSEX)
    if not kernel32.GlobalMemoryStatusEx(ctypes.byref(mem)) or mem.ullTotalPhys <= 0:
        return {}
    gb = 1024**3
    total_gb = mem.ullTotalPhys / gb
    free_gb = mem.ullAvailPhys / gb
    used_gb = max(0.0, total_gb - free_gb)
    return {
        "total_gb": round(total_gb, 2),
        "used_gb": round(used_gb, 2),
        "free_gb": round(free_gb, 2),
        "used_percent": int(mem.dwMemoryLoad),
    }


def _linux_memory_info() -> dict[str, Any]:
    meminfo = Path("/proc/meminfo")
    if not meminfo.is_file():
        return {}
    vals: dict[str, int] = {}
    try:
        for line in meminfo.read_text(encoding="utf-8", errors="ignore").splitlines():
            k, _, rest = line.partition(":")
            parts = rest.strip().split()
            if parts and parts[0].isdigit():
                vals[k] = int(parts[0])  # KiB
    except OSError:
        return {}
    total_kb = vals.get("MemTotal", 0)
    avail_kb = vals.get("MemAvailable", vals.get("MemFree", 0))
    if total_kb <= 0:
        return {}
    gb = 1024**2
    total_gb = total_kb / gb
    free_gb = avail_kb / gb
    used_gb = max(0.0, total_gb - free_gb)
    return {
        "total_gb": round(total_gb, 2),
        "used_gb": round(used_gb, 2),
        "free_gb": round(free_gb, 2),
        "used_percent": round(used_gb / total_gb * 100),
    }


def _parse_tasklist_csv(output: str, top_n: int = 5) -> list[dict[str, Any]]:
    """Aggregate `tasklist /FO CSV /NH` output by process name and return top N by RAM."""
    totals_kb: dict[str, int] = defaultdict(int)
    counts: dict[str, int] = defaultdict(int)
    reader = csv.reader(io.StringIO(output))
    for row in reader:
        if len(row) < 5:
            continue
        name = row[0].strip()
        mem_str = row[4].strip()
        if not name or name.casefold() in {"system idle process", "memory compression"}:
            continue
        digits = "".join(ch for ch in mem_str if ch.isdigit())
        if not digits:
            continue
        totals_kb[name] += int(digits)
        counts[name] += 1
    ranked = sorted(totals_kb.items(), key=lambda kv: kv[1], reverse=True)[:top_n]
    return [
        {
            "name": name,
            "memory_mb": round(kb / 1024, 1),
            "processes": counts[name],
        }
        for name, kb in ranked
    ]


def _win_top_processes(top_n: int = 5) -> list[dict[str, Any]]:
    try:
        system_root = Path(os.environ.get("SystemRoot", r"C:\Windows"))
        tasklist = system_root / "System32" / "tasklist.exe"
        cmd = [str(tasklist) if tasklist.is_file() else "tasklist", "/FO", "CSV", "/NH"]
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=2.0,
            check=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if res.returncode != 0 or not res.stdout:
            return []
        return _parse_tasklist_csv(res.stdout, top_n=top_n)
    except Exception:
        return []


def get_system_info() -> dict[str, Any]:
    """Return a fast snapshot of local date/time, battery, RAM, and top RAM processes."""
    now = datetime.now().astimezone()
    battery: dict[str, Any] | None = None
    memory: dict[str, Any] = {}
    top_processes: list[dict[str, Any]] = []

    if sys.platform == "win32":
        try:
            battery = _win_battery_info()
        except Exception:
            battery = None
        try:
            memory = _win_memory_info()
        except Exception:
            memory = {}
        top_processes = _win_top_processes(top_n=5)
    else:
        memory = _linux_memory_info()

    return {
        "ok": True,
        "local_time": now.strftime("%Y-%m-%d %H:%M:%S %Z").strip(),
        "date": now.strftime("%Y-%m-%d"),
        "weekday": now.strftime("%A"),
        "platform": sys.platform,
        "battery": battery,
        "memory": memory,
        "top_processes": top_processes,
    }
