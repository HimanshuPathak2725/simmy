"""Pure-ctypes Windows DPAPI Credential Manager, unified state paths, and crash logging.

Stores Simmy's Gemini API key exclusively in the per-user Windows Credential
Manager via ``advapi32.dll`` (DPAPI-encrypted at rest, never passed on any
command line like ``cmdkey.exe`` and never written to plaintext registry keys
or ``settings.json``).

Imports cleanly on non-Windows platforms so cross-platform ABI and unit tests
run identically on 64-bit Linux and 64-bit Windows.
"""

from __future__ import annotations

import contextlib
import ctypes
import faulthandler
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

from .redact import remember_env

log = logging.getLogger("simmy.win_cred")

# -------------------------------------------------------------------- constants
CRED_TYPE_GENERIC = 1
CRED_PERSIST_LOCAL_MACHINE = 2
ERROR_NOT_FOUND = 1168
CRED_TARGET_GEMINI = "Simmy:GEMINI_API_KEY"
MAX_CRED_BLOB_BYTES = 2560

_CRASH_LOG_MAX_BYTES = 2 * 1024 * 1024  # 2 MB
_LEGACY_LOCAL_FILES = ("tasks.sqlite", "model-benchmarks.json")

# Cross-platform Win32 ctypes aliases with natural MSVC/x64 alignment.
if sys.platform == "win32":
    from ctypes import wintypes

    DWORD = wintypes.DWORD
    BOOL = wintypes.BOOL
    LPWSTR = wintypes.LPWSTR
    LPCWSTR = wintypes.LPCWSTR
else:
    DWORD = ctypes.c_uint32
    BOOL = ctypes.c_int
    LPWSTR = ctypes.c_wchar_p
    LPCWSTR = ctypes.c_wchar_p


# ------------------------------------------------------------ Win32 ABI structs
class FILETIME(ctypes.Structure):
    """Win32 FILETIME structure (8 bytes, natural alignment)."""

    _fields_ = [
        ("dwLowDateTime", DWORD),
        ("dwHighDateTime", DWORD),
    ]


class CREDENTIALW(ctypes.Structure):
    """Win32 CREDENTIALW structure (80 bytes on 64-bit, natural MSVC alignment).

    NEVER set ``_pack_ = 1``: ``CredentialBlob`` must sit at offset 40,
    ``Persist`` at offset 48, and ``UserName`` at offset 72 on 64-bit.
    """

    _fields_ = [
        ("Flags", DWORD),
        ("Type", DWORD),
        ("TargetName", LPWSTR),
        ("Comment", LPWSTR),
        ("LastWritten", FILETIME),
        ("CredentialBlobSize", DWORD),
        ("CredentialBlob", ctypes.POINTER(ctypes.c_ubyte)),
        ("Persist", DWORD),
        ("AttributeCount", DWORD),
        ("Attributes", ctypes.c_void_p),
        ("TargetAlias", LPWSTR),
        ("UserName", LPWSTR),
    ]


# --------------------------------------------------------------- advapi32 glue
_advapi32_cached: Any = None
_crash_log_fh: Any = None
_legacy_migration_done: bool = False
_CRED_MIGRATED_MARKER = ".cred_migrated"


def _configure_advapi32(dll: Any) -> Any:
    """Bind explicit argtypes and restype for Credential Manager Win32 APIs."""
    dll.CredWriteW.argtypes = [ctypes.POINTER(CREDENTIALW), DWORD]
    dll.CredWriteW.restype = BOOL

    dll.CredReadW.argtypes = [
        LPCWSTR,
        DWORD,
        DWORD,
        ctypes.POINTER(ctypes.POINTER(CREDENTIALW)),
    ]
    dll.CredReadW.restype = BOOL

    dll.CredDeleteW.argtypes = [LPCWSTR, DWORD, DWORD]
    dll.CredDeleteW.restype = BOOL

    dll.CredFree.argtypes = [ctypes.c_void_p]
    dll.CredFree.restype = None
    return dll


def _get_advapi32() -> Any:
    """Return configured advapi32 WinDLL on Windows, or None on other platforms."""
    global _advapi32_cached
    if sys.platform != "win32":
        return None
    if _advapi32_cached is None:
        dll = ctypes.WinDLL("advapi32", use_last_error=True)
        _advapi32_cached = _configure_advapi32(dll)
    return _advapi32_cached


def _get_last_error() -> int:
    """Return thread Win32 last error code (0 on non-Windows)."""
    if hasattr(ctypes, "get_last_error"):
        return int(ctypes.get_last_error())
    return 0


# ------------------------------------------------ DPAPI Credential Manager API
def cred_write(
    target: str,
    secret: str,
    *,
    username: str = "Simmy",
    comment: str = "Simmy Gemini API Key",
) -> bool:
    """Store ``secret`` in Windows Credential Manager under ``target`` (UTF-16LE).

    Zeroes the temporary credential buffer in memory before returning.
    Short-circuits cleanly to ``False`` on non-Windows platforms.
    """
    if not target or not secret:
        return False
    raw = secret.encode("utf-16-le")
    if len(raw) > MAX_CRED_BLOB_BYTES:
        raise ValueError(f"Credential blob exceeds maximum {MAX_CRED_BLOB_BYTES} bytes")

    dll = _get_advapi32()
    if dll is None:
        return False

    buf = ctypes.create_string_buffer(raw, len(raw))
    try:
        cred = CREDENTIALW()
        cred.Flags = 0
        cred.Type = CRED_TYPE_GENERIC
        cred.TargetName = target
        cred.Comment = comment
        cred.CredentialBlobSize = len(raw)
        cred.CredentialBlob = ctypes.cast(buf, ctypes.POINTER(ctypes.c_ubyte))
        cred.Persist = CRED_PERSIST_LOCAL_MACHINE
        cred.AttributeCount = 0
        cred.Attributes = None
        cred.TargetAlias = None
        cred.UserName = username

        ok = bool(dll.CredWriteW(ctypes.byref(cred), 0))
        if not ok:
            log.warning("CredWriteW failed for target %s (error %d)", target, _get_last_error())
        return ok
    finally:
        ctypes.memset(ctypes.addressof(buf), 0, ctypes.sizeof(buf))


def cred_read(target: str) -> str | None:
    """Read a UTF-16LE generic credential from Windows Credential Manager.

    Returns ``None`` on non-Windows or when the credential does not exist
    (``ERROR_NOT_FOUND == 1168``). Always frees the OS buffer with ``CredFree``.
    """
    if not target:
        return None
    dll = _get_advapi32()
    if dll is None:
        return None

    pcred = ctypes.POINTER(CREDENTIALW)()
    ok = bool(dll.CredReadW(target, CRED_TYPE_GENERIC, 0, ctypes.byref(pcred)))
    if not ok:
        err = _get_last_error()
        if err != ERROR_NOT_FOUND:
            log.warning("CredReadW failed for target %s (error %d)", target, err)
        return None

    try:
        if not pcred:
            return None
        cred = pcred.contents
        size = int(cred.CredentialBlobSize)
        if size <= 0 or not cred.CredentialBlob:
            return None
        raw = ctypes.string_at(cred.CredentialBlob, size)
        try:
            text = raw.decode("utf-16-le").strip("\x00")
        except UnicodeDecodeError:
            # Handle legacy odd-length or UTF-8 blobs gracefully without crashing.
            text = raw.decode("utf-8", errors="ignore").strip("\x00")
        return text if text else None
    finally:
        if pcred:
            with contextlib.suppress(Exception):
                cred = pcred.contents
                blob_size = int(cred.CredentialBlobSize)
                if blob_size > 0 and cred.CredentialBlob:
                    blob_addr = ctypes.cast(cred.CredentialBlob, ctypes.c_void_p).value
                    if blob_addr:
                        ctypes.memset(blob_addr, 0, blob_size)
            dll.CredFree(pcred)


def cred_delete(target: str) -> bool:
    """Delete a generic credential from Windows Credential Manager.

    Treats ``ERROR_NOT_FOUND (1168)`` as success (idempotent).
    """
    if not target:
        return False
    dll = _get_advapi32()
    if dll is None:
        return False

    ok = bool(dll.CredDeleteW(target, CRED_TYPE_GENERIC, 0))
    if ok:
        return True
    err = _get_last_error()
    if err == ERROR_NOT_FOUND:
        return True
    log.warning("CredDeleteW failed for target %s (error %d)", target, err)
    return False


# ----------------------------------------------------------- Gemini API key API
def mask_api_key(key: str | None) -> str:
    """Return a display-safe masked hint (e.g. ``AIza••••XXXX``), never the full key."""
    cleaned = (key or "").strip()
    if not cleaned:
        return ""
    if len(cleaned) >= 12:
        return f"{cleaned[:4]}••••{cleaned[-4:]}"
    return "••••"


def _read_legacy_windows_registry_key() -> str | None:
    """Read legacy plaintext GEMINI_API_KEY / GOOGLE_API_KEY from Windows Environment registry."""
    if sys.platform != "win32":
        return None
    try:
        import winreg  # type: ignore[import-not-found]

        scopes = (
            (winreg.HKEY_CURRENT_USER, r"Environment"),
            (
                winreg.HKEY_LOCAL_MACHINE,
                r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment",
            ),
        )
        for root, subkey in scopes:
            try:
                with winreg.OpenKey(root, subkey) as k:
                    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                        try:
                            val, _ = winreg.QueryValueEx(k, name)
                            if isinstance(val, str) and val.strip():
                                return val.strip()
                        except OSError:
                            continue
            except OSError:
                continue
    except Exception:
        pass
    return None


def _cred_migrated_marker_path() -> Path:
    return roaming_dir() / _CRED_MIGRATED_MARKER


def _is_legacy_migration_done() -> bool:
    if _legacy_migration_done:
        return True
    try:
        return _cred_migrated_marker_path().is_file()
    except OSError:
        return False


def _mark_legacy_migration_done() -> None:
    global _legacy_migration_done
    _legacy_migration_done = True
    try:
        marker = _cred_migrated_marker_path()
        marker.parent.mkdir(parents=True, exist_ok=True)
        marker.write_text("1\n", encoding="utf-8")
    except OSError:
        pass


def _delete_legacy_hkcu_env_key() -> bool:
    """Remove legacy plaintext GEMINI_API_KEY / GOOGLE_API_KEY from HKCU\\Environment."""
    if sys.platform != "win32":
        return False
    deleted = False
    try:
        import winreg  # type: ignore[import-not-found]

        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment", 0, winreg.KEY_SET_VALUE) as k:
            for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
                try:
                    winreg.DeleteValue(k, name)
                    deleted = True
                except (FileNotFoundError, OSError):
                    continue
    except OSError:
        return False

    if deleted:
        with contextlib.suppress(Exception):
            from ctypes import wintypes

            dword_ptr = ctypes.c_size_t
            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.SendMessageTimeoutW.argtypes = [
                wintypes.HWND,
                wintypes.UINT,
                wintypes.WPARAM,
                wintypes.LPCWSTR,
                wintypes.UINT,
                wintypes.UINT,
                ctypes.POINTER(dword_ptr),
            ]
            user32.SendMessageTimeoutW.restype = ctypes.c_ssize_t
            res = dword_ptr(0)
            user32.SendMessageTimeoutW(
                wintypes.HWND(0xFFFF),  # HWND_BROADCAST
                0x001A,  # WM_SETTINGCHANGE
                0,
                "Environment",
                0x0002,  # SMTO_ABORTIFHUNG
                1000,
                ctypes.byref(res),
            )
    return deleted


def resolve_gemini_api_key() -> str | None:
    """Resolve Gemini API key with precedence: process env -> DPAPI CredMan -> one-time legacy migration."""
    global _legacy_migration_done
    # 1. Process environment
    for name in ("GEMINI_API_KEY", "GOOGLE_API_KEY"):
        val = (os.environ.get(name) or "").strip()
        if val:
            remember_env(name)
            remember_env("GEMINI_API_KEY")
            return val

    # 2. Windows Credential Manager (DPAPI)
    cred_val = cred_read(CRED_TARGET_GEMINI)
    if cred_val and cred_val.strip():
        cleaned = cred_val.strip()
        os.environ["GEMINI_API_KEY"] = cleaned
        remember_env("GEMINI_API_KEY")
        return cleaned

    # 3. One-time legacy migration from HKCU / HKLM Environment registry on Windows
    if not _is_legacy_migration_done():
        legacy_val = _read_legacy_windows_registry_key()
        if legacy_val:
            migrated = False
            with contextlib.suppress(Exception):
                migrated = cred_write(CRED_TARGET_GEMINI, legacy_val)
            if migrated:
                _delete_legacy_hkcu_env_key()
                _mark_legacy_migration_done()
            else:
                _legacy_migration_done = True
            os.environ["GEMINI_API_KEY"] = legacy_val
            remember_env("GEMINI_API_KEY")
            return legacy_val

    return None


def save_gemini_api_key(api_key: str) -> bool:
    """Save Gemini API key to process env and DPAPI Credential Manager (never registry or settings.json)."""
    cleaned = (api_key or "").strip()
    if not cleaned:
        return False
    if len(cleaned.encode("utf-16-le")) > MAX_CRED_BLOB_BYTES:
        return False

    if _get_advapi32() is not None:
        if not cred_write(CRED_TARGET_GEMINI, cleaned):
            return False
        _delete_legacy_hkcu_env_key()
        _mark_legacy_migration_done()

    os.environ["GEMINI_API_KEY"] = cleaned
    remember_env("GEMINI_API_KEY")
    return True


def delete_gemini_api_key() -> bool:
    """Remove Gemini API key from process env, Windows Credential Manager, and legacy HKCU registry."""
    os.environ.pop("GEMINI_API_KEY", None)
    os.environ.pop("GOOGLE_API_KEY", None)
    _delete_legacy_hkcu_env_key()
    _mark_legacy_migration_done()

    if _get_advapi32() is not None:
        return cred_delete(CRED_TARGET_GEMINI)
    return True


# --------------------------------------------------------- Unified State Paths
def roaming_dir() -> Path:
    """Return Simmy's roaming config directory (``%APPDATA%\\Simmy`` on Windows, XDG config on POSIX).

    Stores user-facing configuration and state: ``settings.json``, ``memory.json``,
    ``config.toml``, ``vfs/``, and ``skills/``.
    """
    appdata = (os.environ.get("APPDATA") or "").strip()
    if appdata:
        return Path(appdata) / "Simmy"
    if sys.platform == "win32":
        return Path.home() / "AppData" / "Roaming" / "Simmy"
    xdg = (os.environ.get("XDG_CONFIG_HOME") or "").strip()
    if xdg:
        return Path(xdg) / "simmy"
    return Path.home() / ".config" / "simmy"


def local_dir() -> Path:
    """Return Simmy's local machine data directory (``%LOCALAPPDATA%\\Simmy`` on Windows).

    Stores machine-local artifacts: ``logs/``, ``ui-profile/``, ``cache/``, ``runs/``,
    ``tasks.sqlite``, ``control-*.json``, ``catalog/``, and ``model-benchmarks.json``.
    """
    local = (os.environ.get("LOCALAPPDATA") or "").strip()
    if local:
        return Path(local) / "Simmy"
    if sys.platform == "win32":
        return Path.home() / "AppData" / "Local" / "Simmy"
    xdg = (os.environ.get("XDG_DATA_HOME") or "").strip()
    if xdg:
        return Path(xdg) / "simmy"
    return Path.home() / ".local" / "share" / "simmy"


def logs_dir() -> Path:
    """Return ``local_dir() / 'logs'``."""
    return local_dir() / "logs"


def vfs_dir() -> Path:
    """Return ``roaming_dir() / 'vfs'``."""
    return roaming_dir() / "vfs"


def skills_dir() -> Path:
    """Return ``roaming_dir() / 'skills'``."""
    return roaming_dir() / "skills"


def _legacy_dot_simmy_dir() -> Path:
    userprofile = (os.environ.get("USERPROFILE") or "").strip()
    if userprofile:
        return Path(userprofile) / ".simmy"
    return Path.home() / ".simmy"


def migrate_legacy_paths() -> list[str]:
    """Safely and idempotently copy legacy ``~/.simmy`` state files into ``local_dir()``.

    Copies non-destructively only when the source file exists and the destination
    does not yet exist. Never raises ``OSError`` on startup.
    """
    migrated: list[str] = []
    legacy_root = _legacy_dot_simmy_dir()
    dest_root = local_dir()
    try:
        if not legacy_root.is_dir():
            return migrated
    except OSError:
        return migrated

    for filename in _LEGACY_LOCAL_FILES:
        src = legacy_root / filename
        dst = dest_root / filename
        try:
            if not src.is_file() or dst.exists():
                continue
            if src.resolve() == dst.resolve():
                continue
            dest_root.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(dest_root), prefix=filename + ".", suffix=".tmp")
            os.close(fd)
            tmp_path = Path(tmp_name)
            try:
                shutil.copy2(src, tmp_path)
                os.replace(tmp_path, dst)
            except BaseException:
                tmp_path.unlink(missing_ok=True)
                raise
            migrated.append(str(dst))
        except OSError as exc:
            log.debug("Legacy migration skipped for %s: %s", filename, exc)
            continue

    return migrated


def install_faulthandler(log_path: Path | None = None) -> Path | None:
    """Enable ``faulthandler`` crash dumps to ``logs_dir() / 'crash.log'``.

    Rotates the crash log when it exceeds 2 MB, restricts permissions to
    ``0o600`` on POSIX, and retains the open file handle at module scope so GC
    never closes it.
    """
    global _crash_log_fh
    target = log_path or (logs_dir() / "crash.log")
    try:
        target.parent.mkdir(parents=True, exist_ok=True)
        try:
            if target.is_file() and target.stat().st_size > _CRASH_LOG_MAX_BYTES:
                rotated = target.with_name(target.name + ".1")
                with contextlib.suppress(OSError):
                    os.replace(target, rotated)
        except OSError:
            pass

        if os.name == "posix":
            fd = os.open(str(target), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                with contextlib.suppress(OSError):
                    os.chmod(target, 0o600)
                fh = os.fdopen(fd, "a", encoding="utf-8")
            except BaseException:
                with contextlib.suppress(OSError):
                    os.close(fd)
                raise
        else:
            fh = open(target, "a", encoding="utf-8")

        try:
            faulthandler.enable(file=fh, all_threads=True)
        except BaseException:
            with contextlib.suppress(Exception):
                fh.close()
            raise
        prev = _crash_log_fh
        _crash_log_fh = fh
        if prev is not None and prev is not fh:
            with contextlib.suppress(Exception):
                prev.close()
        return target
    except Exception as exc:
        log.debug("Could not install faulthandler crash log: %s", exc)
        return None


__all__ = [
    "BOOL",
    "CREDENTIALW",
    "CRED_PERSIST_LOCAL_MACHINE",
    "CRED_TARGET_GEMINI",
    "CRED_TYPE_GENERIC",
    "DWORD",
    "ERROR_NOT_FOUND",
    "FILETIME",
    "LPCWSTR",
    "LPWSTR",
    "MAX_CRED_BLOB_BYTES",
    "cred_delete",
    "cred_read",
    "cred_write",
    "delete_gemini_api_key",
    "install_faulthandler",
    "local_dir",
    "logs_dir",
    "mask_api_key",
    "migrate_legacy_paths",
    "resolve_gemini_api_key",
    "roaming_dir",
    "save_gemini_api_key",
    "skills_dir",
    "vfs_dir",
]
