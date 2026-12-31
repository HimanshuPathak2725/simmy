"""Privacy-clean update checker, channel detector, and verified MSI handoff for Simmy.

Enforces Microsoft Store Policy 10.2.7: when running inside an MSIX package
(detected via ``kernel32.GetCurrentPackageFullName``), all self-update network
checks and MSI download/install paths are strictly disabled with zero HTTP calls.

For direct non-Store Windows channels (MSI, Portable ZIP, Scoop), checks the
static ``release.json`` feed over HTTPS with strict host allowlisting, manual
redirect hop validation, ETag conditional requests, 24-hour auto throttling,
30-second manual cooldown, and SHA-256 + CFBF magic verification before spawning
a detached PowerShell MSI handoff.

Pure Python stdlib + ``httpx`` + ``ctypes`` only (zero unsigned binaries).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import ctypes
import hashlib
import hmac
import json
import logging
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlsplit

import httpx

from . import __version__
from .win_cred import local_dir, roaming_dir

log = logging.getLogger("simmy.update_checker")

# -------------------------------------------------------------------- constants
InstallChannel = Literal["msix", "msi", "portable", "scoop", "source"]
UpdateStatus = Literal["available", "up_to_date", "store_managed", "dev_source", "throttled", "error"]

ERROR_SUCCESS = 0
ERROR_INSUFFICIENT_BUFFER = 122
APPMODEL_ERROR_NO_PACKAGE = 15700

INITIAL_RELEASE_HOSTS: frozenset[str] = frozenset(
    {
        "getsimmy.pages.dev",
        "himanshupathak2725.github.io",
        "github.com",
    }
)
CDN_REDIRECT_HOSTS: frozenset[str] = frozenset(
    {
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
ALLOWED_UPDATE_HOSTS: frozenset[str] = INITIAL_RELEASE_HOSTS | CDN_REDIRECT_HOSTS

GITHUB_RELEASES_PATH_PREFIX = "/HimanshuPathak2725/simmy/releases/"

PRIMARY_FEED_URL = "https://getsimmy.pages.dev/release.json"
FALLBACK_FEED_URL = "https://himanshupathak2725.github.io/simmy/release.json"
UPDATE_USER_AGENT = "Simmy-UpdateCheck"

MAX_FEED_BYTES = 65_536
MAX_CHECKSUMS_BYTES = 65_536
MAX_MSI_BYTES = 50 * 1024 * 1024
MIN_FREE_DISK_BYTES = 120 * 1024 * 1024
MAX_REDIRECTS = 5
MSI_CFBF_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"

DEFAULT_AUTO_CHECK_INTERVAL_S = 86400.0
DEFAULT_MANUAL_COOLDOWN_S = 30.0
DEFAULT_HTTP_TIMEOUT_S = 10.0
DEFAULT_DOWNLOAD_TIMEOUT_S = 60.0
DEFAULT_MSI_TOTAL_TIMEOUT_S = 180.0
STREAM_CHUNK_SIZE = 65_536

DETACHED_PROCESS = 0x00000008
CREATE_NEW_PROCESS_GROUP = 0x00000200

_STABLE_SEMVER_RE = re.compile(r"v?(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})\.(0|[1-9]\d{0,5})")
_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")
_SHA256SUMS_LINE_RE = re.compile(r"^([0-9a-fA-F]{64})\s+\*?(.+)$")
_REDIRECT_STATUSES = frozenset({301, 302, 303, 307, 308})
_STALE_UPDATE_SUFFIXES = frozenset({".part", ".msi", ".ps1", ".log"})

_kernel32_cached: Any = None


class UpdateCheckError(Exception):
    """Raised when an update URL, feed response, checksum, or installer handoff is refused."""


class _RetryableFeedError(UpdateCheckError):
    """Internal marker for network errors, timeouts, 429, and 5xx responses eligible for fallback."""


# --------------------------------------------------------------- Win32 helpers
def _configure_kernel32(dll: Any) -> Any:
    """Bind strict 64-bit ctypes signature for kernel32.GetCurrentPackageFullName."""
    fn = getattr(dll, "GetCurrentPackageFullName", None)
    if fn is not None:
        fn.argtypes = [ctypes.POINTER(ctypes.c_uint32), ctypes.c_wchar_p]
        fn.restype = ctypes.c_int32
    return dll


def _get_kernel32() -> Any:
    """Return configured kernel32 WinDLL on Windows, or None on non-Windows."""
    global _kernel32_cached
    if sys.platform != "win32":
        return None
    if _kernel32_cached is None:
        try:
            dll = ctypes.WinDLL("kernel32", use_last_error=True)
            _kernel32_cached = _configure_kernel32(dll)
        except OSError:
            return None
    return _kernel32_cached


def is_running_in_msix() -> bool:
    """Return True if the current Windows process has MSIX package identity.

    Uses ``kernel32.GetCurrentPackageFullName`` with strict 64-bit ctypes.
    Returns True ONLY on ``ERROR_SUCCESS (0)`` or ``ERROR_INSUFFICIENT_BUFFER (122)``.
    Returns False on ``APPMODEL_ERROR_NO_PACKAGE (15700)``, on non-Windows platforms,
    or if the Win32 symbol is unavailable.
    """
    if sys.platform != "win32":
        return False
    dll = _get_kernel32()
    if dll is None:
        return False
    fn = getattr(dll, "GetCurrentPackageFullName", None)
    if fn is None:
        return False
    try:
        length = ctypes.c_uint32(0)
        rc = int(fn(ctypes.byref(length), None))
    except (OSError, AttributeError, ValueError, TypeError):
        return False
    return rc in (ERROR_SUCCESS, ERROR_INSUFFICIENT_BUFFER)


def _norm_win_dir(path_val: str | Path) -> str:
    """Normalize a Windows directory path for case-insensitive equality checks."""
    raw = str(path_val).strip().replace("/", "\\")
    while len(raw) > 3 and raw.endswith("\\"):
        raw = raw[:-1]
    return raw.lower()


def _has_msi_uninstall_entry(expected_install_root: str | Path | None = None) -> bool:
    """Check HKCU Uninstall registry keys for a per-user Simmy MSI registration.

    When ``expected_install_root`` is supplied, also verifies that the registry entry's
    ``InstallLocation`` matches ``expected_install_root`` so an unrelated portable copy
    is not misclassified as an MSI install.
    """
    if sys.platform != "win32":
        return False
    expected_norm = _norm_win_dir(expected_install_root) if expected_install_root else ""
    try:
        import winreg  # type: ignore[import-not-found]

        uninstall_root = r"Software\Microsoft\Windows\CurrentVersion\Uninstall"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, uninstall_root) as root:
            idx = 0
            while True:
                try:
                    sub_name = winreg.EnumKey(root, idx)
                except OSError:
                    break
                idx += 1
                try:
                    with winreg.OpenKey(root, sub_name) as sub:
                        display_name, _ = winreg.QueryValueEx(sub, "DisplayName")
                        if not (isinstance(display_name, str) and display_name.strip() == "Simmy"):
                            continue
                        if expected_norm:
                            try:
                                install_loc, _ = winreg.QueryValueEx(sub, "InstallLocation")
                            except OSError:
                                continue
                            if not isinstance(install_loc, str) or not install_loc.strip():
                                continue
                            if _norm_win_dir(install_loc) != expected_norm:
                                continue
                        return True
                except OSError:
                    continue
    except Exception:
        return False
    return False


# ---------------------------------------------------- Install channel detection
@dataclass(frozen=True)
class InstallChannelInfo:
    """Detected installation channel and allowed update capabilities."""

    channel: InstallChannel
    store_managed: bool = False
    can_self_check: bool = True
    can_auto_install: bool = False
    upgrade_command: str = ""
    install_root: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "store_managed": self.store_managed,
            "can_self_check": self.can_self_check,
            "can_auto_install": self.can_auto_install,
            "upgrade_command": self.upgrade_command,
            "install_root": self.install_root,
        }


def _find_brain_install_root(executable_str: str) -> Path | None:
    """Return the install directory containing ``brain/`` for an executable path, if any."""
    try:
        exe_path = Path(executable_str)
    except (TypeError, ValueError):
        return None
    for parent in exe_path.parents:
        if parent.name.lower() == "brain":
            return parent.parent
    return None


def _has_portable_launcher_next_to_brain(executable_str: str) -> tuple[bool, str]:
    """Return (exists, install_root_str) when ``Simmy.cmd`` sits beside ``brain/``."""
    root = _find_brain_install_root(executable_str)
    if root is None:
        return False, ""
    root_str = str(root)
    for name in ("Simmy.cmd", "simmy.cmd"):
        try:
            if (root / name).is_file():
                return True, root_str
        except OSError:
            continue
    return False, root_str


def detect_install_channel(
    executable: str | Path | None = None,
    repo_root: str | Path | None = None,
    msix_checker: Callable[[], bool] | None = None,
    has_msi_uninstall: Callable[[], bool] | None = None,
) -> InstallChannelInfo:
    """Detect how Simmy was installed and which update behaviors are permitted.

    Precedence:
      1. MSIX package identity (``msix_checker()``) -> Store-managed, zero network checks.
      2. Scoop install path (``\\scoop\\apps\\simmy\\`` or ``/scoop/apps/simmy/``).
      3. Git source checkout (``repo_root / ".git"`` exists and executable is inside
         ``.venv`` or outside installed ``brain/python``).
      4. Portable ZIP layout (``Simmy.cmd`` next to ``brain/``).
      5. Per-user MSI HKCU Uninstall entry (``has_msi_uninstall()`` / ``InstallLocation`` match).
      6. Fallback: ``"msi"`` if under ``Programs\\Simmy``, else ``"portable"``.
    """
    check_msix = is_running_in_msix if msix_checker is None else msix_checker
    if check_msix():
        return InstallChannelInfo(
            channel="msix",
            store_managed=True,
            can_self_check=False,
            can_auto_install=False,
            upgrade_command="",
        )

    exe_str = str(sys.executable if executable is None else executable)
    exe_norm_slash = exe_str.replace("\\", "/").lower()
    exe_norm_backslash = exe_str.replace("/", "\\").lower()
    brain_root = _find_brain_install_root(exe_str)
    install_root = str(brain_root) if brain_root is not None else ""

    if "\\scoop\\apps\\simmy\\" in exe_norm_backslash or "/scoop/apps/simmy/" in exe_norm_slash:
        return InstallChannelInfo(
            channel="scoop",
            store_managed=False,
            can_self_check=True,
            can_auto_install=False,
            upgrade_command="scoop update simmy",
            install_root=install_root,
        )

    if repo_root is not None:
        resolved_repo = Path(repo_root)
    else:
        here = Path(__file__).resolve()
        resolved_repo = here.parents[2] if len(here.parents) > 2 else here.parent

    git_exists = False
    try:
        git_exists = (resolved_repo / ".git").exists()
    except OSError:
        git_exists = False

    in_venv = "/.venv/" in exe_norm_slash or "/venv/" in exe_norm_slash
    in_brain_python = "/brain/python/" in exe_norm_slash
    if git_exists and (in_venv or not in_brain_python):
        return InstallChannelInfo(
            channel="source",
            store_managed=False,
            can_self_check=False,
            can_auto_install=False,
            upgrade_command="",
            install_root=str(resolved_repo),
        )

    has_portable_cmd, portable_root = _has_portable_launcher_next_to_brain(exe_str)
    if has_portable_cmd:
        return InstallChannelInfo(
            channel="portable",
            store_managed=False,
            can_self_check=True,
            can_auto_install=False,
            upgrade_command="",
            install_root=portable_root,
        )

    msi_registered = (
        _has_msi_uninstall_entry(expected_install_root=install_root or None)
        if has_msi_uninstall is None
        else has_msi_uninstall()
    )
    if msi_registered:
        return InstallChannelInfo(
            channel="msi",
            store_managed=False,
            can_self_check=True,
            can_auto_install=True,
            upgrade_command="",
            install_root=install_root,
        )

    if "/programs/simmy/" in exe_norm_slash or exe_norm_slash.endswith("/programs/simmy"):
        return InstallChannelInfo(
            channel="msi",
            store_managed=False,
            can_self_check=True,
            can_auto_install=True,
            upgrade_command="",
            install_root=install_root,
        )

    return InstallChannelInfo(
        channel="portable",
        store_managed=False,
        can_self_check=True,
        can_auto_install=False,
        upgrade_command="",
        install_root=install_root,
    )


# ----------------------------------------- Host allowlist, SemVer, feed parsing
def validate_update_url(
    url: str,
    *,
    allowed_hosts: frozenset[str] = ALLOWED_UPDATE_HOSTS,
    allow_cdn: bool = True,
    require_repo_path: bool = False,
) -> str:
    """Validate that ``url`` is an HTTPS URL on an allowed host with pinned repo paths."""
    if not isinstance(url, str):
        raise UpdateCheckError("Update URL must be a string.")
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in url):
        raise UpdateCheckError("Update URL contains disallowed control characters.")
    cleaned = url.strip()
    if not cleaned:
        raise UpdateCheckError("Update URL must not be empty.")
    if " " in cleaned:
        raise UpdateCheckError("Update URL contains disallowed whitespace.")
    try:
        parts = urlsplit(cleaned)
        port = parts.port
    except ValueError as exc:
        raise UpdateCheckError(f"Malformed update URL: {cleaned!r}") from exc

    if parts.scheme.lower() != "https":
        raise UpdateCheckError(f"Refused non-HTTPS update URL scheme: {parts.scheme or 'missing'!r}")
    if parts.username is not None or parts.password is not None or "@" in parts.netloc:
        raise UpdateCheckError("Refused update URL with embedded credentials.")
    if "\\" in parts.netloc:
        raise UpdateCheckError("Refused update URL with backslash in host authority.")
    if port is not None and port != 443:
        raise UpdateCheckError(f"Refused update URL with non-standard port: {port}")

    host = (parts.hostname or "").lower()
    effective_hosts = allowed_hosts if allow_cdn else (allowed_hosts - CDN_REDIRECT_HOSTS)
    if not host or host not in effective_hosts:
        raise UpdateCheckError(f"Refused update URL on disallowed host: {host or 'missing'!r}")

    raw_path = parts.path or ""
    decoded_path = unquote(raw_path)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in decoded_path):
        raise UpdateCheckError("Update URL path contains disallowed control characters.")
    if "\\" in raw_path or "\\" in decoded_path:
        raise UpdateCheckError("Refused update URL with backslash in path.")
    for candidate_path in (raw_path, decoded_path):
        if any(seg == ".." for seg in candidate_path.split("/")):
            raise UpdateCheckError("Refused update URL with parent traversal path segment.")

    if host == "github.com":
        if not raw_path.startswith(GITHUB_RELEASES_PATH_PREFIX) or not decoded_path.startswith(
            GITHUB_RELEASES_PATH_PREFIX
        ):
            raise UpdateCheckError(f"Refused github.com update URL outside {GITHUB_RELEASES_PATH_PREFIX!r}.")
    elif require_repo_path and host == "himanshupathak2725.github.io":
        if not raw_path.startswith("/simmy/") or not decoded_path.startswith("/simmy/"):
            raise UpdateCheckError("Refused github.io update URL outside '/simmy/'.")

    return cleaned


def parse_stable_semver(raw: str) -> tuple[int, int, int] | None:
    """Parse a strict stable ``X.Y.Z`` or ``vX.Y.Z`` version; reject pre-releases and metadata."""
    if not isinstance(raw, str):
        return None
    if "\n" in raw or "\r" in raw:
        return None
    match = _STABLE_SEMVER_RE.fullmatch(raw.strip())
    if match is None:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def _format_semver(ver: tuple[int, int, int]) -> str:
    return f"{ver[0]}.{ver[1]}.{ver[2]}"


def _normalize_version_str(raw: str) -> str:
    parsed = parse_stable_semver(raw)
    if parsed is not None:
        return _format_semver(parsed)
    return raw.strip().lstrip("v") if isinstance(raw, str) else ""


def is_newer_version(candidate: str, current: str) -> bool:
    """Return True strictly when both are valid stable SemVer and ``candidate > current``."""
    cand = parse_stable_semver(candidate)
    curr = parse_stable_semver(current)
    if cand is None or curr is None:
        return False
    return cand > curr


@dataclass(frozen=True)
class ReleaseAssetInfo:
    """Validated downloadable release artifact metadata."""

    name: str = ""
    browser_download_url: str = ""
    sha256: str = ""
    size: int = 0


@dataclass(frozen=True)
class ReleaseMetadata:
    """Parsed and URL-validated release feed payload."""

    tag_name: str
    version: str
    html_url: str
    published_at: str = ""
    msi: ReleaseAssetInfo | None = None
    zip: ReleaseAssetInfo | None = None
    checksums_url: str = ""
    checksums_name: str = "SHA256SUMS.txt"


def _parse_asset_block(
    raw: Any,
    label: str,
    *,
    allowed_hosts: frozenset[str],
) -> ReleaseAssetInfo | None:
    if raw is None:
        return None
    if not isinstance(raw, dict):
        raise UpdateCheckError(f"Release feed '{label}' block must be an object.")
    url_raw = raw.get("browser_download_url", "")
    download_url = ""
    if url_raw is not None and url_raw != "":
        if not isinstance(url_raw, str):
            raise UpdateCheckError(f"Release feed '{label}.browser_download_url' must be a string.")
        download_url = validate_update_url(url_raw, allowed_hosts=allowed_hosts, allow_cdn=False)

    sha_raw = raw.get("sha256", "")
    sha_clean = ""
    if sha_raw is not None and sha_raw != "":
        if not isinstance(sha_raw, str) or _SHA256_HEX_RE.fullmatch(sha_raw.strip()) is None:
            raise UpdateCheckError(f"Release feed '{label}.sha256' is not a valid 64-hex SHA-256.")
        sha_clean = sha_raw.strip().lower()

    size_raw = raw.get("size", 0)
    if isinstance(size_raw, bool) or not isinstance(size_raw, int) or size_raw < 0:
        raise UpdateCheckError(f"Release feed '{label}.size' must be a non-negative integer.")

    name_raw = raw.get("name", "")
    if name_raw is not None and not isinstance(name_raw, str):
        raise UpdateCheckError(f"Release feed '{label}.name' must be a string.")

    return ReleaseAssetInfo(
        name=(name_raw or "").strip(),
        browser_download_url=download_url,
        sha256=sha_clean,
        size=size_raw,
    )


def parse_release_feed(
    payload: dict[str, Any],
    *,
    allowed_hosts: frozenset[str] = INITIAL_RELEASE_HOSTS,
) -> ReleaseMetadata:
    """Validate and normalize a ``release.json`` payload, forbidding direct CDN URLs."""
    if not isinstance(payload, dict):
        raise UpdateCheckError("Release feed JSON root must be an object.")

    tag_raw = payload.get("tag_name")
    if not isinstance(tag_raw, str) or not tag_raw.strip():
        raise UpdateCheckError("Release feed is missing a valid 'tag_name'.")
    tag_name = tag_raw.strip()

    html_raw = payload.get("html_url")
    if not isinstance(html_raw, str) or not html_raw.strip():
        raise UpdateCheckError("Release feed is missing a valid 'html_url'.")
    html_url = validate_update_url(html_raw, allowed_hosts=allowed_hosts, allow_cdn=False)

    published_raw = payload.get("published_at", "")
    if published_raw is not None and not isinstance(published_raw, str):
        raise UpdateCheckError("Release feed 'published_at' must be a string.")
    published_at = (published_raw or "").strip()

    msi_info = _parse_asset_block(payload.get("msi"), "msi", allowed_hosts=allowed_hosts)
    zip_info = _parse_asset_block(payload.get("zip"), "zip", allowed_hosts=allowed_hosts)

    checksums_url = ""
    checksums_name = "SHA256SUMS.txt"
    checksums_raw = payload.get("checksums")
    if checksums_raw is not None:
        if not isinstance(checksums_raw, dict):
            raise UpdateCheckError("Release feed 'checksums' block must be an object.")
        cs_url_raw = checksums_raw.get("browser_download_url", "")
        if cs_url_raw is not None and cs_url_raw != "":
            if not isinstance(cs_url_raw, str):
                raise UpdateCheckError("Release feed 'checksums.browser_download_url' must be a string.")
            checksums_url = validate_update_url(cs_url_raw, allowed_hosts=allowed_hosts, allow_cdn=False)
        cs_name_raw = checksums_raw.get("name", "")
        if isinstance(cs_name_raw, str) and cs_name_raw.strip():
            checksums_name = cs_name_raw.strip()

    parsed_ver = parse_stable_semver(tag_name)
    version = _format_semver(parsed_ver) if parsed_ver is not None else ""

    return ReleaseMetadata(
        tag_name=tag_name,
        version=version,
        html_url=html_url,
        published_at=published_at,
        msi=msi_info,
        zip=zip_info,
        checksums_url=checksums_url,
        checksums_name=checksums_name,
    )


# ------------------------------------------------------ Persistent update state
@dataclass(frozen=True)
class UpdateState:
    """Persisted update check state stored at ``%APPDATA%\\Simmy\\update_state.json``."""

    last_checked_at: float = 0.0
    etag: str = ""
    dismissed_version: str = ""
    last_available_version: str = ""
    last_release_url: str = ""
    last_msi_url: str = ""
    last_checksums_url: str = ""
    last_msi_sha256: str = ""
    last_msi_size: int = 0
    last_etag_url: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "last_checked_at": self.last_checked_at,
            "etag": self.etag,
            "dismissed_version": self.dismissed_version,
            "last_available_version": self.last_available_version,
            "last_release_url": self.last_release_url,
            "last_msi_url": self.last_msi_url,
            "last_checksums_url": self.last_checksums_url,
            "last_msi_sha256": self.last_msi_sha256,
            "last_msi_size": self.last_msi_size,
            "last_etag_url": self.last_etag_url,
        }


def _sanitize_header_token(val: Any, *, max_len: int = 256) -> str:
    if not isinstance(val, str):
        return ""
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in val):
        return ""
    cleaned = val.strip()
    if not cleaned or len(cleaned) > max_len:
        return ""
    return cleaned


def _sanitize_sha256(val: Any) -> str:
    if not isinstance(val, str):
        return ""
    cleaned = val.strip()
    if _SHA256_HEX_RE.fullmatch(cleaned) is None:
        return ""
    return cleaned.lower()


def _sanitize_msi_size(val: Any) -> int:
    if isinstance(val, bool) or not isinstance(val, int):
        return 0
    if val < 0 or val > MAX_MSI_BYTES:
        return 0
    return val


def _validate_cached_url(
    url: Any,
    *,
    allowed_hosts: frozenset[str] = INITIAL_RELEASE_HOSTS,
    allow_cdn: bool = False,
) -> str:
    if not isinstance(url, str) or not url.strip():
        return ""
    try:
        return validate_update_url(url, allowed_hosts=allowed_hosts, allow_cdn=allow_cdn)
    except UpdateCheckError:
        return ""


def _interval_elapsed(last_checked_at: float, now: float, interval_s: float) -> bool:
    if last_checked_at <= 0.0:
        return True
    if last_checked_at > now:
        return True
    return (now - last_checked_at) >= interval_s


def _state_from_dict(data: Any) -> UpdateState:
    if not isinstance(data, dict):
        return UpdateState()
    raw_ts = data.get("last_checked_at", 0.0)
    if isinstance(raw_ts, (int, float)) and not isinstance(raw_ts, bool) and math.isfinite(raw_ts) and raw_ts >= 0.0:
        last_checked_at = float(raw_ts)
    else:
        last_checked_at = 0.0

    etag = _sanitize_header_token(data.get("etag", ""))
    dismissed = data.get("dismissed_version", "")
    dismissed_version = _normalize_version_str(dismissed) if isinstance(dismissed, str) and dismissed.strip() else ""
    last_avail = data.get("last_available_version", "")
    last_available_version = (
        _normalize_version_str(last_avail) if isinstance(last_avail, str) and last_avail.strip() else ""
    )
    last_release_url = _validate_cached_url(
        data.get("last_release_url", ""), allowed_hosts=INITIAL_RELEASE_HOSTS, allow_cdn=False
    )
    last_msi_url = _validate_cached_url(
        data.get("last_msi_url", ""), allowed_hosts=INITIAL_RELEASE_HOSTS, allow_cdn=False
    )
    last_checksums_url = _validate_cached_url(
        data.get("last_checksums_url", ""), allowed_hosts=INITIAL_RELEASE_HOSTS, allow_cdn=False
    )
    last_msi_sha256 = _sanitize_sha256(data.get("last_msi_sha256", ""))
    last_msi_size = _sanitize_msi_size(data.get("last_msi_size", 0))
    last_etag_url = _validate_cached_url(
        data.get("last_etag_url", ""), allowed_hosts=INITIAL_RELEASE_HOSTS, allow_cdn=False
    )

    return UpdateState(
        last_checked_at=last_checked_at,
        etag=etag,
        dismissed_version=dismissed_version,
        last_available_version=last_available_version,
        last_release_url=last_release_url,
        last_msi_url=last_msi_url,
        last_checksums_url=last_checksums_url,
        last_msi_sha256=last_msi_sha256,
        last_msi_size=last_msi_size,
        last_etag_url=last_etag_url,
    )


class UpdateStateStore:
    """Thread-safe, atomic JSON persistence for update check metadata."""

    def __init__(self, path: Path | None = None) -> None:
        self.path: Path = Path(path) if path is not None else (roaming_dir() / "update_state.json")
        self._lock = threading.RLock()

    def load(self) -> UpdateState:
        """Load update state cleanly, recovering to defaults if missing or corrupt."""
        with self._lock:
            try:
                raw = self.path.read_text(encoding="utf-8")
            except FileNotFoundError:
                return UpdateState()
            except OSError as exc:
                log.debug("Could not read update state %s: %s", self.path, exc)
                return UpdateState()
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError) as exc:
                log.warning("Recovering from corrupt update state %s: %s", self.path, exc)
                return UpdateState()
            return _state_from_dict(parsed)

    def save(self, state: UpdateState) -> None:
        """Atomically persist ``state`` via same-directory temp file and ``os.replace``."""
        with self._lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            serialized = json.dumps(state.to_dict(), indent=2, sort_keys=True) + "\n"
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent),
                prefix=self.path.name + ".",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                if os.name == "posix":
                    with contextlib.suppress(OSError):
                        os.chmod(tmp_path, 0o600)
                with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                    fd = -1
                    fh.write(serialized)
                    fh.flush()
                    with contextlib.suppress(OSError):
                        os.fsync(fh.fileno())
                os.replace(tmp_path, self.path)
            except BaseException:
                if fd >= 0:
                    with contextlib.suppress(OSError):
                        os.close(fd)
                tmp_path.unlink(missing_ok=True)
                raise

    def update(self, fn: Callable[[UpdateState], UpdateState]) -> UpdateState:
        """Atomically load current disk state, apply ``fn``, save, and return the new state."""
        with self._lock:
            current = self.load()
            updated = fn(current)
            self.save(updated)
            return updated

    def should_auto_check(
        self,
        now: float | None = None,
        interval_s: float = DEFAULT_AUTO_CHECK_INTERVAL_S,
    ) -> bool:
        """Return True if a background auto-check is due (handles backward clock skew)."""
        ts = time.time() if now is None else float(now)
        state = self.load()
        return _interval_elapsed(state.last_checked_at, ts, interval_s)

    def can_manual_check(
        self,
        now: float | None = None,
        cooldown_s: float = DEFAULT_MANUAL_COOLDOWN_S,
    ) -> bool:
        """Return True if manual check cooldown has elapsed (handles backward clock skew)."""
        ts = time.time() if now is None else float(now)
        state = self.load()
        return _interval_elapsed(state.last_checked_at, ts, cooldown_s)

    def dismiss_version(self, version: str) -> UpdateState:
        """Persist a skipped version so unsolicited prompts stay silent for it."""
        normalized = _normalize_version_str(version)
        return self.update(
            lambda cur: UpdateState(
                last_checked_at=cur.last_checked_at,
                etag=cur.etag,
                dismissed_version=normalized,
                last_available_version=cur.last_available_version,
                last_release_url=cur.last_release_url,
                last_msi_url=cur.last_msi_url,
                last_checksums_url=cur.last_checksums_url,
                last_msi_sha256=cur.last_msi_sha256,
                last_msi_size=cur.last_msi_size,
                last_etag_url=cur.last_etag_url,
            )
        )


# ----------------------------------------------------------- HTTP fetch helpers
def _tls_verify() -> Any:
    try:
        import certifi

        return certifi.where()
    except ImportError:
        return True


def _reject_json_constant(token: str) -> Any:
    raise ValueError(f"Disallowed JSON constant: {token!r}")


async def _fetch_feed_once(
    client: httpx.AsyncClient,
    url: str,
    *,
    headers: dict[str, str],
    allowed_hosts: frozenset[str],
    max_bytes: int = MAX_FEED_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    total_timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> tuple[int, bytes, str, str]:
    """GET ``url`` with manual allowlisted redirect hops, returning (status, body, etag, final_url)."""
    current_url = validate_update_url(url, allowed_hosts=allowed_hosts, allow_cdn=False)
    allow_cdn_hop = False
    hop_headers = dict(headers)
    hop_headers["Accept-Encoding"] = "identity"
    deadline = time.monotonic() + float(total_timeout_s)

    for hop in range(max_redirects + 1):
        current_url = validate_update_url(current_url, allowed_hosts=allowed_hosts, allow_cdn=allow_cdn_hop)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise _RetryableFeedError("Update feed timed out.")
        try:
            async with asyncio.timeout(remaining):
                async with client.stream("GET", current_url, headers=hop_headers, follow_redirects=False) as resp:
                    status = resp.status_code
                    if status in _REDIRECT_STATUSES:
                        location = (resp.headers.get("location") or "").strip()
                        if not location:
                            raise UpdateCheckError("Update server returned a redirect without Location.")
                        if hop >= max_redirects:
                            raise UpdateCheckError("Too many redirects while checking for updates.")
                        prev_host = (urlsplit(current_url).hostname or "").lower()
                        allow_cdn_hop = prev_host == "github.com" or prev_host in CDN_REDIRECT_HOSTS
                        next_url = validate_update_url(
                            urljoin(current_url, location),
                            allowed_hosts=allowed_hosts,
                            allow_cdn=allow_cdn_hop,
                        )
                        next_host = (urlsplit(next_url).hostname or "").lower()
                        if next_host != prev_host:
                            for hdr_key in [k for k in hop_headers if k.lower() == "if-none-match"]:
                                hop_headers.pop(hdr_key, None)
                        current_url = next_url
                        continue

                    if status == 304:
                        etag = _sanitize_header_token(resp.headers.get("etag", ""))
                        return (304, b"", etag, current_url)

                    if status == 429 or 500 <= status < 600:
                        raise _RetryableFeedError(f"Update feed returned HTTP {status}.")

                    if status != 200:
                        raise UpdateCheckError(f"Update feed returned HTTP {status}.")

                    content_type = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if content_type != "application/json" and not content_type.endswith("+json"):
                        raise UpdateCheckError(
                            f"Refused non-JSON update feed response (Content-Type: {content_type or 'missing'})."
                        )

                    cl_header = resp.headers.get("content-length")
                    if cl_header is not None:
                        try:
                            if int(cl_header) > max_bytes:
                                raise UpdateCheckError(f"Update feed exceeded {max_bytes} byte size cap.")
                        except ValueError:
                            pass

                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                        if time.monotonic() > deadline:
                            raise _RetryableFeedError("Update feed timed out.")
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise UpdateCheckError(f"Update feed exceeded {max_bytes} byte size cap.")

                    etag = _sanitize_header_token(resp.headers.get("etag", ""))
                    return (200, bytes(buf), etag, current_url)
        except UpdateCheckError:
            raise
        except TimeoutError as exc:
            raise _RetryableFeedError("Update feed timed out.") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise _RetryableFeedError(f"Could not reach update feed: {exc}") from exc

    raise UpdateCheckError("Too many redirects while checking for updates.")


# --------------------------------------------------------------- UpdateChecker
@dataclass(frozen=True)
class UpdateCheckResult:
    """Result of an update check suitable for UI notifications and IPC serialization."""

    status: UpdateStatus
    current_version: str
    channel_info: InstallChannelInfo
    latest_version: str = ""
    tag_name: str = ""
    release_url: str = ""
    published_at: str = ""
    msi_url: str = ""
    msi_sha256: str = ""
    msi_size: int = 0
    zip_url: str = ""
    zip_sha256: str = ""
    zip_size: int = 0
    checksums_url: str = ""
    dismissed: bool = False
    not_modified: bool = False
    from_cache: bool = False
    feed_url: str = ""
    message: str = ""
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "current_version": self.current_version,
            "channel": self.channel_info.channel,
            "channel_info": self.channel_info.to_dict(),
            "latest_version": self.latest_version,
            "tag_name": self.tag_name,
            "release_url": self.release_url,
            "published_at": self.published_at,
            "msi_url": self.msi_url,
            "msi_sha256": self.msi_sha256,
            "msi_size": self.msi_size,
            "zip_url": self.zip_url,
            "zip_sha256": self.zip_sha256,
            "zip_size": self.zip_size,
            "checksums_url": self.checksums_url,
            "dismissed": self.dismissed,
            "not_modified": self.not_modified,
            "from_cache": self.from_cache,
            "feed_url": self.feed_url,
            "message": self.message,
            "error": self.error,
        }


class UpdateChecker:
    """Channel-aware, privacy-clean update checker with ETag caching and fallback."""

    def __init__(
        self,
        *,
        current_version: str | None = None,
        channel_info: InstallChannelInfo | None = None,
        state_store: UpdateStateStore | None = None,
        primary_url: str = PRIMARY_FEED_URL,
        fallback_url: str = FALLBACK_FEED_URL,
        allowed_hosts: frozenset[str] = ALLOWED_UPDATE_HOSTS,
        auto_check_interval_s: float = DEFAULT_AUTO_CHECK_INTERVAL_S,
        manual_cooldown_s: float = DEFAULT_MANUAL_COOLDOWN_S,
        timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
    ) -> None:
        self.current_version: str = (current_version or __version__).strip()
        self.channel_info: InstallChannelInfo = channel_info if channel_info is not None else detect_install_channel()
        self.state_store: UpdateStateStore = state_store if state_store is not None else UpdateStateStore()
        self.primary_url: str = primary_url
        self.fallback_url: str = fallback_url
        self.allowed_hosts: frozenset[str] = allowed_hosts
        self.auto_check_interval_s: float = auto_check_interval_s
        self.manual_cooldown_s: float = manual_cooldown_s
        self.timeout_s: float = timeout_s

    def dismiss_version(self, version: str) -> UpdateState:
        """Persist ``version`` as skipped by the user."""
        return self.state_store.dismiss_version(version)

    async def check(
        self,
        *,
        manual: bool = False,
        http_client: httpx.AsyncClient | None = None,
        now: float | None = None,
    ) -> UpdateCheckResult:
        """Check for a newer stable Simmy release, honoring Store policy and throttling."""
        # CRITICAL Microsoft Store Policy 10.2.7 guard: zero network calls in MSIX.
        if self.channel_info.store_managed or self.channel_info.channel == "msix":
            return UpdateCheckResult(
                status="store_managed",
                current_version=self.current_version,
                channel_info=self.channel_info,
                message="Updates are managed automatically by the Microsoft Store.",
            )

        if not manual and self.channel_info.channel == "source":
            return UpdateCheckResult(
                status="dev_source",
                current_version=self.current_version,
                channel_info=self.channel_info,
                message="Automatic update checks are disabled in source checkouts.",
            )

        ts = time.time() if now is None else float(now)
        state = await asyncio.to_thread(self.state_store.load)
        cached_release_url = _validate_cached_url(
            state.last_release_url, allowed_hosts=self.allowed_hosts, allow_cdn=False
        )
        cached_msi_url = _validate_cached_url(state.last_msi_url, allowed_hosts=self.allowed_hosts, allow_cdn=False)
        cached_checksums_url = _validate_cached_url(
            state.last_checksums_url, allowed_hosts=self.allowed_hosts, allow_cdn=False
        )
        cached_msi_sha256 = _sanitize_sha256(state.last_msi_sha256)
        cached_msi_size = _sanitize_msi_size(state.last_msi_size)
        cached_has_update = is_newer_version(state.last_available_version, self.current_version)
        cached_dismissed = bool(
            state.last_available_version
            and state.dismissed_version
            and _normalize_version_str(state.last_available_version) == _normalize_version_str(state.dismissed_version)
        )

        if not manual and not _interval_elapsed(state.last_checked_at, ts, self.auto_check_interval_s):
            return UpdateCheckResult(
                status="throttled",
                current_version=self.current_version,
                channel_info=self.channel_info,
                latest_version=state.last_available_version if cached_has_update else self.current_version,
                tag_name=f"v{state.last_available_version}" if cached_has_update else "",
                release_url=cached_release_url,
                msi_url=cached_msi_url if cached_has_update else "",
                msi_sha256=cached_msi_sha256 if cached_has_update else "",
                msi_size=cached_msi_size if cached_has_update else 0,
                checksums_url=cached_checksums_url if cached_has_update else "",
                dismissed=cached_dismissed if cached_has_update else False,
                from_cache=True,
                message="Skipped auto-check within 24-hour interval.",
            )

        if manual and not _interval_elapsed(state.last_checked_at, ts, self.manual_cooldown_s):
            return UpdateCheckResult(
                status="throttled",
                current_version=self.current_version,
                channel_info=self.channel_info,
                latest_version=state.last_available_version if cached_has_update else self.current_version,
                tag_name=f"v{state.last_available_version}" if cached_has_update else "",
                release_url=cached_release_url,
                msi_url=cached_msi_url if cached_has_update else "",
                msi_sha256=cached_msi_sha256 if cached_has_update else "",
                msi_size=cached_msi_size if cached_has_update else 0,
                checksums_url=cached_checksums_url if cached_has_update else "",
                dismissed=cached_dismissed if cached_has_update else False,
                from_cache=True,
                message="Please wait 30 seconds before checking for updates again.",
            )

        base_headers: dict[str, str] = {
            "User-Agent": UPDATE_USER_AGENT,
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }

        urls: list[str] = [self.primary_url]
        if self.fallback_url and self.fallback_url != self.primary_url:
            urls.append(self.fallback_url)

        owns_client = http_client is None
        client = (
            http_client
            if http_client is not None
            else httpx.AsyncClient(
                follow_redirects=False,
                timeout=httpx.Timeout(self.timeout_s),
                verify=_tls_verify(),
            )
        )

        try:
            status_code = 0
            raw_body = b""
            resp_etag = ""
            final_url = ""
            last_retryable_err: _RetryableFeedError | None = None

            for idx, feed_url in enumerate(urls):
                req_headers = dict(base_headers)
                if state.etag and state.last_etag_url and feed_url == state.last_etag_url:
                    req_headers["If-None-Match"] = state.etag
                try:
                    status_code, raw_body, resp_etag, final_url = await _fetch_feed_once(
                        client,
                        feed_url,
                        headers=req_headers,
                        allowed_hosts=self.allowed_hosts,
                        max_bytes=MAX_FEED_BYTES,
                        max_redirects=MAX_REDIRECTS,
                        total_timeout_s=self.timeout_s,
                    )
                    last_retryable_err = None
                    break
                except _RetryableFeedError as exc:
                    last_retryable_err = exc
                    if idx + 1 < len(urls):
                        log.debug("Primary update feed failed (%s); falling back to %s", exc, urls[idx + 1])
                        continue
                    raise

            if last_retryable_err is not None:
                raise last_retryable_err

            if status_code == 304:

                def _apply_304(cur: UpdateState) -> UpdateState:
                    effective_etag = resp_etag or cur.etag or state.etag
                    return UpdateState(
                        last_checked_at=ts,
                        etag=effective_etag,
                        dismissed_version=cur.dismissed_version,
                        last_available_version=cur.last_available_version or state.last_available_version,
                        last_release_url=_validate_cached_url(
                            cur.last_release_url or cached_release_url,
                            allowed_hosts=self.allowed_hosts,
                            allow_cdn=False,
                        ),
                        last_msi_url=_validate_cached_url(
                            cur.last_msi_url or cached_msi_url,
                            allowed_hosts=self.allowed_hosts,
                            allow_cdn=False,
                        ),
                        last_checksums_url=_validate_cached_url(
                            cur.last_checksums_url or cached_checksums_url,
                            allowed_hosts=self.allowed_hosts,
                            allow_cdn=False,
                        ),
                        last_msi_sha256=_sanitize_sha256(cur.last_msi_sha256 or cached_msi_sha256),
                        last_msi_size=_sanitize_msi_size(cur.last_msi_size or cached_msi_size),
                        last_etag_url=final_url if effective_etag else "",
                    )

                saved_state = await asyncio.to_thread(self.state_store.update, _apply_304)
                res_has_update = is_newer_version(saved_state.last_available_version, self.current_version)
                res_dismissed = bool(
                    res_has_update
                    and saved_state.dismissed_version
                    and _normalize_version_str(saved_state.last_available_version)
                    == _normalize_version_str(saved_state.dismissed_version)
                )
                if res_has_update:
                    return UpdateCheckResult(
                        status="available",
                        current_version=self.current_version,
                        channel_info=self.channel_info,
                        latest_version=saved_state.last_available_version,
                        tag_name=f"v{saved_state.last_available_version}",
                        release_url=saved_state.last_release_url,
                        msi_url=saved_state.last_msi_url,
                        msi_sha256=saved_state.last_msi_sha256,
                        msi_size=saved_state.last_msi_size,
                        checksums_url=saved_state.last_checksums_url,
                        dismissed=res_dismissed,
                        not_modified=True,
                        from_cache=True,
                        feed_url=final_url,
                        message=f"Simmy {saved_state.last_available_version} is available.",
                    )
                return UpdateCheckResult(
                    status="up_to_date",
                    current_version=self.current_version,
                    channel_info=self.channel_info,
                    latest_version=self.current_version,
                    release_url=saved_state.last_release_url,
                    not_modified=True,
                    from_cache=True,
                    feed_url=final_url,
                    message="Simmy is up to date.",
                )

            try:
                decoded = raw_body.decode("utf-8")
                payload = json.loads(decoded, parse_constant=_reject_json_constant)
            except (UnicodeDecodeError, ValueError) as exc:
                raise UpdateCheckError("Update feed did not contain valid JSON.") from exc

            meta = parse_release_feed(payload, allowed_hosts=self.allowed_hosts)
            has_newer = bool(meta.version) and is_newer_version(meta.version, self.current_version)
            msi = meta.msi
            zip_asset = meta.zip

            def _apply_200(cur: UpdateState) -> UpdateState:
                return UpdateState(
                    last_checked_at=ts,
                    etag=resp_etag,
                    dismissed_version=cur.dismissed_version,
                    last_available_version=meta.version if has_newer else "",
                    last_release_url=meta.html_url,
                    last_msi_url=msi.browser_download_url if (has_newer and msi) else "",
                    last_checksums_url=meta.checksums_url if has_newer else "",
                    last_msi_sha256=msi.sha256 if (has_newer and msi) else "",
                    last_msi_size=msi.size if (has_newer and msi) else 0,
                    last_etag_url=final_url if resp_etag else "",
                )

            saved_state = await asyncio.to_thread(self.state_store.update, _apply_200)
            dismissed = bool(
                has_newer
                and saved_state.dismissed_version
                and _normalize_version_str(meta.version) == _normalize_version_str(saved_state.dismissed_version)
            )

            if has_newer:
                return UpdateCheckResult(
                    status="available",
                    current_version=self.current_version,
                    channel_info=self.channel_info,
                    latest_version=meta.version,
                    tag_name=meta.tag_name,
                    release_url=meta.html_url,
                    published_at=meta.published_at,
                    msi_url=msi.browser_download_url if msi else "",
                    msi_sha256=msi.sha256 if msi else "",
                    msi_size=msi.size if msi else 0,
                    zip_url=zip_asset.browser_download_url if zip_asset else "",
                    zip_sha256=zip_asset.sha256 if zip_asset else "",
                    zip_size=zip_asset.size if zip_asset else 0,
                    checksums_url=meta.checksums_url,
                    dismissed=dismissed,
                    feed_url=final_url,
                    message=f"Simmy {meta.version} is available.",
                )

            return UpdateCheckResult(
                status="up_to_date",
                current_version=self.current_version,
                channel_info=self.channel_info,
                latest_version=meta.version or self.current_version,
                tag_name=meta.tag_name,
                release_url=meta.html_url,
                published_at=meta.published_at,
                msi_url=msi.browser_download_url if msi else "",
                msi_sha256=msi.sha256 if msi else "",
                msi_size=msi.size if msi else 0,
                zip_url=zip_asset.browser_download_url if zip_asset else "",
                zip_sha256=zip_asset.sha256 if zip_asset else "",
                zip_size=zip_asset.size if zip_asset else 0,
                checksums_url=meta.checksums_url,
                feed_url=final_url,
                message="Simmy is up to date.",
            )
        except UpdateCheckError as exc:
            return UpdateCheckResult(
                status="error",
                current_version=self.current_version,
                channel_info=self.channel_info,
                error=str(exc),
                message=str(exc),
            )
        finally:
            if owns_client:
                await client.aclose()


# ------------------------------------ Verified MSI downloader & stale cleanup
def updates_dir() -> Path:
    """Return private per-user updates directory (``local_dir() / 'updates'``)."""
    return local_dir() / "updates"


def cleanup_stale_updates(
    directory: Path | None = None,
    max_age_s: float = 86400.0,
    *,
    now: float | None = None,
) -> list[Path]:
    """Safely delete leftover ``.part`` and stale ``.msi``/``.ps1``/``.log`` files older than ``max_age_s``."""
    target_dir = updates_dir() if directory is None else Path(directory)
    removed: list[Path] = []
    try:
        if not target_dir.is_dir():
            return removed
        entries = list(target_dir.iterdir())
    except OSError:
        return removed

    ts = time.time() if now is None else float(now)
    for entry in entries:
        try:
            if entry.is_symlink() or not entry.is_file():
                continue
            if entry.suffix.lower() not in _STALE_UPDATE_SUFFIXES:
                continue
            st = entry.stat()
            age = ts - st.st_mtime
            if age >= max_age_s:
                entry.unlink(missing_ok=True)
                removed.append(entry)
        except OSError as exc:
            log.debug("Skipped stale update cleanup for %s: %s", entry, exc)
            continue
    return removed


def parse_sha256sums(text: str, filename: str) -> str | None:
    """Extract the lowercase 64-hex SHA-256 digest for ``filename`` from ``SHA256SUMS.txt``."""
    target = filename.strip()
    if not target:
        return None
    found: str | None = None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        match = _SHA256SUMS_LINE_RE.match(stripped)
        if match is None:
            continue
        digest = match.group(1).lower()
        entry_name = match.group(2).strip()
        if entry_name.startswith("./"):
            entry_name = entry_name[2:]
        if entry_name == target:
            if found is not None and found != digest:
                raise UpdateCheckError(f"Conflicting SHA-256 entries for {target} in SHA256SUMS.txt.")
            found = digest
    return found


def _default_disk_free_bytes(path: Path) -> int:
    return int(shutil.disk_usage(path).free)


def _prepare_download_dir(target_dir: Path, disk_free_fn: Callable[[Path], int]) -> int:
    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(target_dir, 0o700)
    return int(disk_free_fn(target_dir))


def _create_part_file(target_dir: Path, final_name: str) -> tuple[Any, Path]:
    fd, part_name = tempfile.mkstemp(
        dir=str(target_dir),
        prefix=f".{final_name}.",
        suffix=".part",
    )
    part_path = Path(part_name)
    try:
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(part_path, 0o600)
        fh = os.fdopen(fd, "wb")
        fd = -1
        return fh, part_path
    except BaseException:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        part_path.unlink(missing_ok=True)
        raise


async def _fetch_text_asset(
    client: httpx.AsyncClient,
    url: str,
    *,
    allowed_hosts: frozenset[str],
    max_bytes: int = MAX_CHECKSUMS_BYTES,
    max_redirects: int = MAX_REDIRECTS,
    total_timeout_s: float = DEFAULT_HTTP_TIMEOUT_S,
) -> str:
    headers = {
        "User-Agent": UPDATE_USER_AGENT,
        "Accept": "text/plain, application/octet-stream",
        "Accept-Encoding": "identity",
    }
    current_url = validate_update_url(url, allowed_hosts=allowed_hosts, allow_cdn=False)
    allow_cdn_hop = False
    deadline = time.monotonic() + float(total_timeout_s)

    for hop in range(max_redirects + 1):
        current_url = validate_update_url(current_url, allowed_hosts=allowed_hosts, allow_cdn=allow_cdn_hop)
        remaining = deadline - time.monotonic()
        if remaining <= 0.0:
            raise UpdateCheckError("Timed out while fetching SHA256SUMS.txt.")
        try:
            async with asyncio.timeout(remaining):
                async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                    status = resp.status_code
                    if status in _REDIRECT_STATUSES:
                        location = (resp.headers.get("location") or "").strip()
                        if not location:
                            raise UpdateCheckError("Checksum server returned a redirect without Location.")
                        if hop >= max_redirects:
                            raise UpdateCheckError("Too many redirects while fetching SHA256SUMS.txt.")
                        prev_host = (urlsplit(current_url).hostname or "").lower()
                        allow_cdn_hop = prev_host == "github.com" or prev_host in CDN_REDIRECT_HOSTS
                        current_url = validate_update_url(
                            urljoin(current_url, location),
                            allowed_hosts=allowed_hosts,
                            allow_cdn=allow_cdn_hop,
                        )
                        continue
                    if status != 200:
                        raise UpdateCheckError(f"Could not download SHA256SUMS.txt (HTTP {status}).")
                    ctype = (resp.headers.get("content-type") or "").split(";", 1)[0].strip().lower()
                    if ctype == "text/html":
                        raise UpdateCheckError("Refused HTML response while fetching SHA256SUMS.txt.")
                    cl_header = resp.headers.get("content-length")
                    if cl_header is not None:
                        try:
                            if int(cl_header) > max_bytes:
                                raise UpdateCheckError(f"SHA256SUMS.txt exceeded {max_bytes} byte size cap.")
                        except ValueError:
                            pass
                    buf = bytearray()
                    async for chunk in resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                        if time.monotonic() > deadline:
                            raise UpdateCheckError("Timed out while fetching SHA256SUMS.txt.")
                        buf.extend(chunk)
                        if len(buf) > max_bytes:
                            raise UpdateCheckError(f"SHA256SUMS.txt exceeded {max_bytes} byte size cap.")
                    try:
                        return buf.decode("utf-8")
                    except UnicodeDecodeError as exc:
                        raise UpdateCheckError("SHA256SUMS.txt is not valid UTF-8 text.") from exc
        except UpdateCheckError:
            raise
        except TimeoutError as exc:
            raise UpdateCheckError("Timed out while fetching SHA256SUMS.txt.") from exc
        except (httpx.HTTPError, OSError) as exc:
            raise UpdateCheckError(f"Could not download SHA256SUMS.txt: {exc}") from exc

    raise UpdateCheckError("Too many redirects while fetching SHA256SUMS.txt.")


async def download_verified_msi(
    msi_url: str,
    checksums_url: str,
    expected_version: str,
    *,
    expected_sha256: str = "",
    dest_dir: Path | None = None,
    http_client: httpx.AsyncClient | None = None,
    disk_free_fn: Callable[[Path], int] | None = None,
    channel_info: InstallChannelInfo | None = None,
    allowed_hosts: frozenset[str] = ALLOWED_UPDATE_HOSTS,
    timeout_s: float = DEFAULT_DOWNLOAD_TIMEOUT_S,
    total_timeout_s: float | None = None,
    progress_cb: Callable[[int, int], None] | None = None,
) -> Path:
    """Download an MSI installer into a private user folder and verify SHA-256 and CFBF header.

    Refuses MSIX installations, non-allowlisted URLs/redirects, direct CDN initial URLs,
    mismatched filenames, low disk space (< 120 MB), missing or mismatched checksums,
    oversized streams (> 50 MB), slow-trickle timeouts, and invalid CFBF magic headers.
    Leaves zero ``.part`` files behind on any failure.
    """
    if channel_info is not None:
        if channel_info.store_managed or channel_info.channel == "msix":
            raise UpdateCheckError("Microsoft Store (MSIX) installations cannot download MSI updates.")
    elif is_running_in_msix():
        raise UpdateCheckError("Microsoft Store (MSIX) installations cannot download MSI updates.")

    parsed_ver = parse_stable_semver(expected_version)
    if parsed_ver is None:
        raise UpdateCheckError(f"Invalid expected version: {expected_version!r}")
    clean_version = _format_semver(parsed_ver)
    final_name = f"Simmy-{clean_version}-x64.msi"

    if not isinstance(expected_sha256, str):
        raise UpdateCheckError("expected_sha256 must be a 64-character hex string.")
    cleaned_expected_sha = expected_sha256.strip()
    pinned_sha256 = ""
    if cleaned_expected_sha:
        if _SHA256_HEX_RE.fullmatch(cleaned_expected_sha) is None:
            raise UpdateCheckError("expected_sha256 must be a valid 64-character hex SHA-256.")
        pinned_sha256 = cleaned_expected_sha.lower()

    validated_msi_url = validate_update_url(msi_url, allowed_hosts=allowed_hosts, allow_cdn=False)
    validated_checksums_url = validate_update_url(checksums_url, allowed_hosts=allowed_hosts, allow_cdn=False)

    url_filename = PurePosixPath(urlsplit(validated_msi_url).path).name
    if not url_filename or url_filename not in {final_name, "Simmy-x64.msi"}:
        raise UpdateCheckError(f"MSI download URL filename {url_filename!r} does not match expected {final_name!r}.")

    target_dir = updates_dir() if dest_dir is None else Path(dest_dir)
    check_disk = _default_disk_free_bytes if disk_free_fn is None else disk_free_fn
    free_bytes = await asyncio.to_thread(_prepare_download_dir, target_dir, check_disk)
    if free_bytes < MIN_FREE_DISK_BYTES:
        raise UpdateCheckError(
            f"Not enough free disk space to download update ({free_bytes} bytes free, need {MIN_FREE_DISK_BYTES})."
        )

    owns_client = http_client is None
    client = (
        http_client
        if http_client is not None
        else httpx.AsyncClient(
            follow_redirects=False,
            timeout=httpx.Timeout(timeout_s),
            verify=_tls_verify(),
        )
    )

    try:
        sums_text = await _fetch_text_asset(
            client,
            validated_checksums_url,
            allowed_hosts=allowed_hosts,
            max_bytes=MAX_CHECKSUMS_BYTES,
            max_redirects=MAX_REDIRECTS,
            total_timeout_s=timeout_s,
        )
        checksums_sha256 = parse_sha256sums(sums_text, url_filename)
        if checksums_sha256 is None and url_filename == "Simmy-x64.msi":
            checksums_sha256 = parse_sha256sums(sums_text, final_name)
        if checksums_sha256 is None:
            raise UpdateCheckError(f"{url_filename} was not listed in SHA256SUMS.txt.")

        if pinned_sha256 and not hmac.compare_digest(pinned_sha256, checksums_sha256):
            raise UpdateCheckError("MSI SHA-256 mismatch between release metadata and SHA256SUMS.txt.")
        verified_sha256 = checksums_sha256

        final_path = target_dir / final_name
        file_lock = threading.Lock()
        part_fh: Any = None
        part_path: Path | None = None
        completed = False

        def _write_and_hash(fh: Any, hasher_obj: Any, data: bytes) -> None:
            with file_lock:
                if fh.closed:
                    return
                hasher_obj.update(data)
                fh.write(data)

        def _flush_and_close(fh: Any) -> None:
            with file_lock:
                if fh.closed:
                    return
                try:
                    fh.flush()
                    with contextlib.suppress(OSError):
                        os.fsync(fh.fileno())
                finally:
                    fh.close()

        def _close_and_cleanup(fh: Any, temp_path: Path | None, is_done: bool) -> None:
            with file_lock:
                if fh is not None:
                    with contextlib.suppress(OSError):
                        if not fh.closed:
                            fh.close()
                if not is_done and temp_path is not None:
                    with contextlib.suppress(OSError):
                        temp_path.unlink(missing_ok=True)

        try:
            current_url = validated_msi_url
            allow_cdn_hop = False
            headers = {
                "User-Agent": UPDATE_USER_AGENT,
                "Accept": "application/octet-stream",
                "Accept-Encoding": "identity",
            }
            msi_budget_s = (
                max(float(timeout_s), DEFAULT_MSI_TOTAL_TIMEOUT_S)
                if total_timeout_s is None
                else float(total_timeout_s)
            )
            deadline = time.monotonic() + msi_budget_s
            hasher = hashlib.sha256()
            header_prefix = bytearray()
            total_bytes = 0
            streamed = False

            for hop in range(MAX_REDIRECTS + 1):
                current_url = validate_update_url(current_url, allowed_hosts=allowed_hosts, allow_cdn=allow_cdn_hop)
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise UpdateCheckError("MSI download timed out.")
                try:
                    async with asyncio.timeout(remaining):
                        async with client.stream("GET", current_url, headers=headers, follow_redirects=False) as resp:
                            status = resp.status_code
                            if status in _REDIRECT_STATUSES:
                                location = (resp.headers.get("location") or "").strip()
                                if not location:
                                    raise UpdateCheckError("MSI download server returned a redirect without Location.")
                                if hop >= MAX_REDIRECTS:
                                    raise UpdateCheckError("Too many redirects while downloading MSI.")
                                prev_host = (urlsplit(current_url).hostname or "").lower()
                                allow_cdn_hop = prev_host == "github.com" or prev_host in CDN_REDIRECT_HOSTS
                                current_url = validate_update_url(
                                    urljoin(current_url, location),
                                    allowed_hosts=allowed_hosts,
                                    allow_cdn=allow_cdn_hop,
                                )
                                continue

                            if status != 200:
                                raise UpdateCheckError(f"Could not download MSI installer (HTTP {status}).")

                            content_length = 0
                            cl_raw = resp.headers.get("content-length")
                            if cl_raw is not None:
                                try:
                                    content_length = int(cl_raw)
                                except ValueError:
                                    content_length = 0
                                if content_length > MAX_MSI_BYTES:
                                    raise UpdateCheckError(f"MSI installer exceeds {MAX_MSI_BYTES} byte hard cap.")

                            part_fh, part_path = await asyncio.to_thread(_create_part_file, target_dir, final_name)
                            async for chunk in resp.aiter_bytes(chunk_size=STREAM_CHUNK_SIZE):
                                if time.monotonic() > deadline:
                                    raise UpdateCheckError("MSI download timed out.")
                                if not chunk:
                                    continue
                                total_bytes += len(chunk)
                                if total_bytes > MAX_MSI_BYTES:
                                    raise UpdateCheckError(f"MSI download exceeded {MAX_MSI_BYTES} byte hard cap.")
                                if len(header_prefix) < len(MSI_CFBF_MAGIC):
                                    need = len(MSI_CFBF_MAGIC) - len(header_prefix)
                                    header_prefix.extend(chunk[:need])
                                    if (
                                        len(header_prefix) >= len(MSI_CFBF_MAGIC)
                                        and bytes(header_prefix) != MSI_CFBF_MAGIC
                                    ):
                                        raise UpdateCheckError(
                                            "Downloaded file is not a valid Windows Installer MSI (bad CFBF magic)."
                                        )
                                await asyncio.to_thread(_write_and_hash, part_fh, hasher, chunk)
                                if progress_cb is not None:
                                    progress_cb(total_bytes, content_length)

                            await asyncio.to_thread(_flush_and_close, part_fh)
                            streamed = True
                            break
                except UpdateCheckError:
                    raise
                except TimeoutError as exc:
                    raise UpdateCheckError("MSI download timed out.") from exc
                except (httpx.HTTPError, OSError) as exc:
                    raise UpdateCheckError(f"MSI download failed: {exc}") from exc

            if not streamed or part_path is None:
                raise UpdateCheckError("Too many redirects while downloading MSI.")

            if total_bytes < len(MSI_CFBF_MAGIC) or bytes(header_prefix) != MSI_CFBF_MAGIC:
                raise UpdateCheckError("Downloaded file is not a valid Windows Installer MSI (bad CFBF magic).")

            actual_sha256 = hasher.hexdigest().lower()
            if not hmac.compare_digest(actual_sha256, verified_sha256):
                raise UpdateCheckError(
                    f"MSI SHA-256 mismatch (expected {verified_sha256}, got {actual_sha256}); deleted partial file."
                )

            await asyncio.to_thread(os.replace, part_path, final_path)
            completed = True
            return final_path
        finally:
            try:
                await asyncio.to_thread(_close_and_cleanup, part_fh, part_path, completed)
            except BaseException:
                _close_and_cleanup(part_fh, part_path, completed)
                raise
    finally:
        if owns_client:
            await client.aclose()


# ------------------------------------------------ Detached PowerShell handoff
def _ps_path_expr(path_value: str | Path, label: str) -> str:
    """Render a path as a pure-ASCII, injection-safe PowerShell 5.1 expression."""
    raw_untrimmed = str(path_value)
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in raw_untrimmed):
        raise UpdateCheckError(f"{label} contains forbidden control characters.")
    raw = raw_untrimmed.strip()
    if not raw:
        raise UpdateCheckError(f"{label} must not be empty.")
    if '"' in raw:
        raise UpdateCheckError(f"{label} contains forbidden quote characters.")
    if raw.endswith("\\"):
        raise UpdateCheckError(f"{label} must not end with a trailing backslash.")
    if raw.isascii():
        escaped = raw.replace("'", "''")
        return f"'{escaped}'"
    encoded = base64.b64encode(raw.encode("utf-8")).decode("ascii")
    return f"[System.Text.Encoding]::UTF8.GetString([System.Convert]::FromBase64String('{encoded}'))"


def build_msi_handoff_script(
    msi_path: str | Path,
    current_pid: int,
    relaunch_exe: str | Path,
    work_dir: str | Path,
    log_path: str | Path,
) -> str:
    """Build a pure-ASCII PowerShell 5.1 script for detached MSI upgrade and relaunch.

    Behavior:
      1. Waits up to 10 seconds for ``current_pid`` to exit cleanly.
      2. Runs ``%SystemRoot%\\System32\\msiexec.exe /i "<msi>" /qb /norestart /l*v "<log>"``.
      3. Retries up to 2 times (5 second delay) on exit code 1618
         (``ERROR_INSTALL_ALREADY_RUNNING``).
      4. Relaunches ``relaunch_exe -I -B -m simmy.win_host`` cleanly.
    """
    if isinstance(current_pid, bool) or not isinstance(current_pid, int) or current_pid <= 0:
        raise UpdateCheckError(f"current_pid must be a positive integer, got {current_pid!r}")

    msi_expr = _ps_path_expr(msi_path, "msi_path")
    relaunch_expr = _ps_path_expr(relaunch_exe, "relaunch_exe")
    work_expr = _ps_path_expr(work_dir, "work_dir")
    log_expr = _ps_path_expr(log_path, "log_path")

    lines = [
        "# Simmy detached MSI upgrade handoff script (pure ASCII, PowerShell 5.1)",
        "$ErrorActionPreference = 'SilentlyContinue'",
        "Set-StrictMode -Version Latest",
        "",
        f"$TargetPid = {current_pid}",
        f"$MsiPath = {msi_expr}",
        f"$RelaunchExe = {relaunch_expr}",
        f"$WorkDir = {work_expr}",
        f"$LogPath = {log_expr}",
        "",
        "# Wait up to 10 seconds for the running Simmy process to exit cleanly.",
        "$Deadline = [DateTime]::UtcNow.AddSeconds(10)",
        "while ([DateTime]::UtcNow -lt $Deadline) {",
        "  $Running = Get-Process -Id $TargetPid -ErrorAction SilentlyContinue",
        "  if ($null -eq $Running) {",
        "    break",
        "  }",
        "  Start-Sleep -Milliseconds 250",
        "}",
        "",
        "# Resolve Windows Installer from SystemRoot\\System32 (never unqualified PATH/cwd lookup).",
        "$MsiExec = if ([string]::IsNullOrWhiteSpace($env:SystemRoot)) {",
        "  'C:\\Windows\\System32\\msiexec.exe'",
        "} else {",
        "  (Join-Path $env:SystemRoot 'System32\\msiexec.exe')",
        "}",
        "",
        "# Execute per-user MSI upgrade; retry up to 2 times on exit code 1618.",
        "$MaxAttempts = 3",
        "$ExitCode = -1",
        "for ($Attempt = 1; $Attempt -le $MaxAttempts; $Attempt++) {",
        "  $MsiArgs = @('/i', \"`\"$MsiPath`\"\", '/qb', '/norestart', '/l*v', \"`\"$LogPath`\"\")",
        "  $Proc = Start-Process -FilePath $MsiExec -ArgumentList $MsiArgs -Wait -PassThru",
        "  if ($null -ne $Proc -and $null -ne $Proc.ExitCode) {",
        "    $ExitCode = [int]$Proc.ExitCode",
        "  } else {",
        "    $ExitCode = -1",
        "  }",
        "  if ($ExitCode -eq 1618 -and $Attempt -lt $MaxAttempts) {",
        "    Start-Sleep -Seconds 5",
        "    continue",
        "  }",
        "  break",
        "}",
        "",
        "# Relaunch Simmy cleanly after MSI completion.",
        "if (Test-Path -LiteralPath $RelaunchExe -PathType Leaf) {",
        "  $RelaunchArgs = @('-I', '-B', '-m', 'simmy.win_host')",
        "  if (Test-Path -LiteralPath $WorkDir -PathType Container) {",
        "    Start-Process -FilePath $RelaunchExe -ArgumentList $RelaunchArgs -WorkingDirectory $WorkDir",
        "  } else {",
        "    Start-Process -FilePath $RelaunchExe -ArgumentList $RelaunchArgs",
        "  }",
        "}",
        "",
        "# Best-effort self-cleanup.",
        "$ScriptSelf = $MyInvocation.MyCommand.Path",
        "if (-not [string]::IsNullOrWhiteSpace($ScriptSelf) -and (Test-Path -LiteralPath $ScriptSelf -PathType Leaf)) {",
        "  Remove-Item -LiteralPath $ScriptSelf -Force -ErrorAction SilentlyContinue",
        "}",
        "",
    ]
    script = "\n".join(lines)
    if not script.isascii():
        raise UpdateCheckError("Generated MSI handoff script must be pure ASCII.")
    return script


def _resolve_powershell_exe() -> str:
    if sys.platform == "win32":
        sys_root = (os.environ.get("SystemRoot") or r"C:\Windows").strip()
        candidate = Path(sys_root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
        if candidate.is_file():
            return str(candidate)
    return "powershell.exe"


def _default_relaunch_exe() -> Path:
    exe = Path(sys.executable)
    if exe.name.lower() == "python.exe":
        sibling = exe.with_name("pythonw.exe")
        if sibling.is_file():
            return sibling
    return exe


def spawn_msi_upgrade_handoff(
    msi_path: str | Path,
    *,
    current_pid: int | None = None,
    relaunch_exe: str | Path | None = None,
    work_dir: str | Path | None = None,
    log_path: str | Path | None = None,
    script_dir: Path | None = None,
    channel_info: InstallChannelInfo | None = None,
    popen_fn: Callable[..., Any] | None = None,
) -> bool:
    """Write the detached MSI handoff script into ``updates_dir()`` and spawn it on Windows.

    Refuses MSIX channels and unverified/missing MSI files. Returns False on non-Windows
    unless ``popen_fn`` is explicitly supplied for testing.
    """
    if channel_info is not None:
        if channel_info.store_managed or channel_info.channel == "msix":
            raise UpdateCheckError("Microsoft Store (MSIX) installations cannot launch MSI upgrades.")
    elif is_running_in_msix():
        raise UpdateCheckError("Microsoft Store (MSIX) installations cannot launch MSI upgrades.")

    msi = Path(msi_path)
    if not msi.is_file():
        raise UpdateCheckError(f"MSI installer not found: {msi}")
    try:
        with msi.open("rb") as fh:
            magic = fh.read(len(MSI_CFBF_MAGIC))
    except OSError as exc:
        raise UpdateCheckError(f"Could not inspect MSI installer: {exc}") from exc
    if magic != MSI_CFBF_MAGIC:
        raise UpdateCheckError("Refused to launch MSI handoff for file without valid CFBF magic header.")

    if sys.platform != "win32" and popen_fn is None:
        return False

    pid = os.getpid() if current_pid is None else current_pid
    target_dir = updates_dir() if script_dir is None else Path(script_dir)
    target_dir.mkdir(parents=True, exist_ok=True)
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.chmod(target_dir, 0o700)

    resolved_relaunch = Path(relaunch_exe) if relaunch_exe is not None else _default_relaunch_exe()
    if work_dir is not None:
        resolved_work = Path(work_dir)
    else:
        brain_root = _find_brain_install_root(str(resolved_relaunch))
        resolved_work = brain_root if brain_root is not None else resolved_relaunch.parent

    resolved_log = Path(log_path) if log_path is not None else (target_dir / f"simmy-upgrade-{pid}.log")
    script_text = build_msi_handoff_script(
        msi_path=msi,
        current_pid=pid,
        relaunch_exe=resolved_relaunch,
        work_dir=resolved_work,
        log_path=resolved_log,
    )

    script_path = target_dir / f"simmy-handoff-{pid}-{int(time.time())}.ps1"
    fd, tmp_name = tempfile.mkstemp(dir=str(target_dir), prefix=".handoff-", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        if os.name == "posix":
            with contextlib.suppress(OSError):
                os.chmod(tmp_path, 0o600)
        with os.fdopen(fd, "w", encoding="ascii", newline="\r\n") as fh:
            fd = -1
            fh.write(script_text)
            fh.flush()
            with contextlib.suppress(OSError):
                os.fsync(fh.fileno())
        os.replace(tmp_path, script_path)
    except BaseException:
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        tmp_path.unlink(missing_ok=True)
        raise

    cmd = [
        _resolve_powershell_exe(),
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-ExecutionPolicy",
        "Bypass",
        "-File",
        str(script_path),
    ]
    if sys.platform == "win32":
        sys_root = (os.environ.get("SystemRoot") or r"C:\Windows").strip() or r"C:\Windows"
        handoff_cwd = str(Path(sys_root) / "System32")
    else:
        handoff_cwd = str(target_dir)

    spawner = subprocess.Popen if popen_fn is None else popen_fn
    try:
        _proc = spawner(
            cmd,
            cwd=handoff_cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            creationflags=DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP,
        )
        if isinstance(_proc, subprocess.Popen):
            proc_obj: Any = _proc
            handle = getattr(proc_obj, "_handle", None)
            if handle is not None and hasattr(handle, "Close"):
                with contextlib.suppress(OSError):
                    handle.Close()
            proc_obj._child_created = False
            proc_obj.returncode = 0
        _proc = None
        return True
    except OSError as exc:
        log.warning("Failed to spawn detached MSI upgrade handoff: %s", exc)
        script_path.unlink(missing_ok=True)
        return False


__all__ = [
    "ALLOWED_UPDATE_HOSTS",
    "APPMODEL_ERROR_NO_PACKAGE",
    "CDN_REDIRECT_HOSTS",
    "CREATE_NEW_PROCESS_GROUP",
    "DEFAULT_AUTO_CHECK_INTERVAL_S",
    "DEFAULT_MANUAL_COOLDOWN_S",
    "DETACHED_PROCESS",
    "ERROR_INSUFFICIENT_BUFFER",
    "ERROR_SUCCESS",
    "FALLBACK_FEED_URL",
    "GITHUB_RELEASES_PATH_PREFIX",
    "INITIAL_RELEASE_HOSTS",
    "InstallChannel",
    "InstallChannelInfo",
    "MAX_FEED_BYTES",
    "MAX_MSI_BYTES",
    "MAX_REDIRECTS",
    "MIN_FREE_DISK_BYTES",
    "MSI_CFBF_MAGIC",
    "PRIMARY_FEED_URL",
    "ReleaseAssetInfo",
    "ReleaseMetadata",
    "UPDATE_USER_AGENT",
    "UpdateCheckError",
    "UpdateCheckResult",
    "UpdateChecker",
    "UpdateState",
    "UpdateStateStore",
    "UpdateStatus",
    "build_msi_handoff_script",
    "cleanup_stale_updates",
    "detect_install_channel",
    "download_verified_msi",
    "is_newer_version",
    "is_running_in_msix",
    "parse_release_feed",
    "parse_sha256sums",
    "parse_stable_semver",
    "spawn_msi_upgrade_handoff",
    "updates_dir",
    "validate_update_url",
]
