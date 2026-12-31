"""Google Gemini Free Tier daily quota tracker (Pacific midnight reset window).

Pure Python stdlib-only local counter persisted as atomic JSON. Never stores
API keys, credentials, or user prompts; only `{day, counts, rate_limited}`.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import tempfile
import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta, timezone, tzinfo
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from . import win_cred

log = logging.getLogger("simmy.quota_tracker")

# Reference Google AI Studio Free Tier daily request budgets (RPD hints).
FREE_TIER_RPD_HINTS: dict[str, int] = {
    "gemini-3.5-flash-lite": 500,
    "gemini-3.1-flash-lite": 500,
    "gemini-3.8-flash": 20,
    "gemini-3.8-live": 20,
    "gemini-4-live": 20,
}

_PACIFIC_TZ_NAME = "America/Los_Angeles"
_PST_FALLBACK = timezone(timedelta(hours=-8), name="PST")
_QUOTA_FILENAME = "quota_usage.json"


def _pacific_tz() -> tzinfo:
    """Return America/Los_Angeles ZoneInfo, falling back to UTC-8 without tzdata."""
    try:
        return ZoneInfo(_PACIFIC_TZ_NAME)
    except (ZoneInfoNotFoundError, KeyError, OSError):
        return _PST_FALLBACK


def pacific_day_key(now_utc: datetime | None = None) -> str:
    """Return YYYY-MM-DD in America/Los_Angeles (Google AI Studio quota reset day)."""
    dt = datetime.now(timezone.utc) if now_utc is None else now_utc
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(_pacific_tz()).strftime("%Y-%m-%d")


def _default_quota_path() -> Path:
    """Return default quota JSON path under Simmy's config directory."""
    config_dir_fn = getattr(win_cred, "config_dir", None)
    if callable(config_dir_fn):
        return Path(config_dir_fn()) / _QUOTA_FILENAME
    return win_cred.roaming_dir() / _QUOTA_FILENAME


def _normalize_model_name(model: str) -> str:
    cleaned = (model or "").strip()
    if ":" in cleaned:
        _, _, cleaned = cleaned.partition(":")
    return cleaned.removeprefix("models/").strip() or "unknown"


def _sanitize_int_map(raw: Any) -> dict[str, int]:
    if not isinstance(raw, dict):
        return {}
    clean: dict[str, int] = {}
    for k, v in raw.items():
        if isinstance(k, str) and k.strip() and isinstance(v, int) and not isinstance(v, bool) and v >= 0:
            clean[_normalize_model_name(k)] = v
    return clean


class QuotaTracker:
    """Thread-safe, atomic-JSON daily Gemini Free Tier call counter.

    Counts automatically reset whenever `pacific_day_key()` advances to a new
    Pacific calendar day. Persists only `{day, counts, rate_limited}`.
    """

    def __init__(
        self,
        path: Path | str | None = None,
        *,
        clock: Callable[[], datetime] | None = None,
    ) -> None:
        self.path: Path = Path(path) if path is not None else _default_quota_path()
        self._clock: Callable[[], datetime] = clock if clock is not None else (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()
        self._day: str = pacific_day_key(self._now())
        self._counts: dict[str, int] = {}
        self._rate_limited: dict[str, int] = {}
        self._load_locked()

    def _now(self) -> datetime:
        return self._clock()

    def _rollover_if_needed_locked(self) -> bool:
        today = pacific_day_key(self._now())
        if today != self._day:
            self._day = today
            self._counts = {}
            self._rate_limited = {}
            return True
        return False

    def _load_locked(self) -> None:
        today = pacific_day_key(self._now())
        self._day = today
        self._counts = {}
        self._rate_limited = {}
        try:
            if not self.path.is_file():
                return
            raw_text = self.path.read_text(encoding="utf-8")
            data = json.loads(raw_text)
        except (OSError, ValueError):
            return
        if not isinstance(data, dict):
            return
        if data.get("day") != today:
            return
        self._counts = _sanitize_int_map(data.get("counts"))
        self._rate_limited = _sanitize_int_map(data.get("rate_limited"))

    def _save_locked(self) -> None:
        payload = {
            "day": self._day,
            "counts": dict(self._counts),
            "rate_limited": dict(self._rate_limited),
        }
        encoded = (json.dumps(payload, indent=2, sort_keys=True) + "\n").encode("utf-8")
        tmp_path: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(
                dir=str(self.path.parent),
                prefix=f"{self.path.name}.",
                suffix=".tmp",
            )
            tmp_path = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(encoded)
                    fh.flush()
                    with contextlib.suppress(OSError):
                        os.fsync(fh.fileno())
            except BaseException:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)
                raise

            last_exc: OSError | None = None
            pending_tmp = tmp_path
            for attempt in range(4):
                try:
                    os.replace(pending_tmp, self.path)
                    tmp_path = None
                    last_exc = None
                    break
                except PermissionError as exc:
                    last_exc = exc
                    if attempt < 3:
                        time.sleep(0.01 * (attempt + 1))
            if last_exc is not None:
                raise last_exc
        except OSError as exc:
            log.debug("Failed to persist quota tracker to %s: %s", self.path, exc)
        finally:
            if tmp_path is not None:
                with contextlib.suppress(OSError):
                    tmp_path.unlink(missing_ok=True)

    @property
    def day(self) -> str:
        """Current Pacific day key (YYYY-MM-DD)."""
        with self._lock:
            self._rollover_if_needed_locked()
            return self._day

    def record_call(self, model: str, *, rate_limited: bool = False) -> int:
        """Record one API call for `model` and return its updated count for today."""
        name = _normalize_model_name(model)
        with self._lock:
            self._rollover_if_needed_locked()
            updated = self._counts.get(name, 0) + 1
            self._counts[name] = updated
            if rate_limited:
                self._rate_limited[name] = self._rate_limited.get(name, 0) + 1
            self._save_locked()
            return updated

    def count_for(self, model: str) -> int:
        """Return today's recorded call count for `model`."""
        name = _normalize_model_name(model)
        with self._lock:
            self._rollover_if_needed_locked()
            return self._counts.get(name, 0)

    def rate_limited_for(self, model: str) -> int:
        """Return today's recorded HTTP 429 rate-limited count for `model`."""
        name = _normalize_model_name(model)
        with self._lock:
            self._rollover_if_needed_locked()
            return self._rate_limited.get(name, 0)

    def summary(self) -> dict[str, Any]:
        """Return structured daily quota usage summary across known and used models."""
        with self._lock:
            self._rollover_if_needed_locked()
            ordered_names = list(
                dict.fromkeys(
                    [
                        *FREE_TIER_RPD_HINTS.keys(),
                        *self._counts.keys(),
                        *self._rate_limited.keys(),
                    ]
                )
            )
            models: dict[str, dict[str, int | None]] = {}
            for name in ordered_names:
                models[name] = {
                    "used": self._counts.get(name, 0),
                    "limit_hint": FREE_TIER_RPD_HINTS.get(name),
                    "rate_limited": self._rate_limited.get(name, 0),
                }
            return {
                "day": self._day,
                "models": models,
                "total_used": sum(self._counts.values()),
            }


__all__ = [
    "FREE_TIER_RPD_HINTS",
    "QuotaTracker",
    "pacific_day_key",
]
