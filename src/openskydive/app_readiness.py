"""Read the macOS app's permission snapshot for `openskydive doctor`."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from pathlib import Path

STATUS_FILE = Path("Library/Application Support/OpenSkydive/readiness.json")
_SAFE_LABEL = re.compile(r"[A-Za-z0-9 ._+-]{1,64}")
_MICROPHONE = {"allowed", "not-asked", "denied", "restricted", "unknown"}
_MODEL_SETUP = {"ready", "attention", "checking"}
_BRAIN = {"off", "connecting", "connected", "unreachable"}


def status_path(home: Path | None = None) -> Path:
    return (home or Path.home()) / STATUS_FILE


def read_status(path: Path | None = None) -> dict | None:
    try:
        data = json.loads((path or status_path()).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != 1:
        return None
    required = {
        "checked_at": str,
        "app_version": str,
        "screen_recording": bool,
        "screen_frames_seen": bool,
        "accessibility": bool,
        "microphone": str,
        "provider": str,
        "model_setup": str,
        "brain": str,
        "disclosure_accepted": bool,
    }
    if any(type(data.get(key)) is not kind for key, kind in required.items()):
        return None
    frame_time = data.get("screen_frame_at")
    if frame_time is not None and not isinstance(frame_time, str):
        return None
    shortcut = data.get("talk_shortcut_registered")
    if shortcut is not None and type(shortcut) is not bool:
        return None
    if data["microphone"] not in _MICROPHONE or data["model_setup"] not in _MODEL_SETUP or data["brain"] not in _BRAIN:
        return None
    if not _SAFE_LABEL.fullmatch(data["app_version"]) or not _SAFE_LABEL.fullmatch(data["provider"]):
        return None
    try:
        datetime.fromisoformat(data["checked_at"].replace("Z", "+00:00"))
        if frame_time is not None:
            datetime.fromisoformat(frame_time.replace("Z", "+00:00"))
    except ValueError:
        return None
    return data


def _age(checked_at: str, now: datetime | None = None) -> str:
    try:
        then = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None:
            current = current.replace(tzinfo=timezone.utc)
        seconds = max(0, int((current - then).total_seconds()))
    except (TypeError, ValueError):
        return "time unknown"
    if seconds < 90:
        return "just now"
    if seconds < 90 * 60:
        return f"{round(seconds / 60)} min ago"
    if seconds < 36 * 3600:
        return f"{round(seconds / 3600)} h ago"
    return f"{round(seconds / 86400)} days ago"


def report(status: dict | None) -> tuple[list[str], list[str]]:
    if status is None:
        return ["OpenSkydive.app readiness: no status recorded yet."], [
            "Open OpenSkydive.app once. Its Readiness pane records app-specific permissions for this doctor check."
        ]

    frame_time = status.get("screen_frame_at")
    frame_recent = False
    if isinstance(frame_time, str):
        try:
            captured = datetime.fromisoformat(frame_time.replace("Z", "+00:00"))
            if captured.tzinfo is None:
                captured = captured.replace(tzinfo=timezone.utc)
            now = datetime.now(timezone.utc)
            frame_recent = 0 <= (now - captured).total_seconds() <= 5
        except ValueError:
            frame_recent = False
    # Older status records had only the boolean, which was refreshed at each
    # capture. Treat that as current only while the whole status is still fresh.
    if frame_time is None and status["screen_frames_seen"]:
        frame_recent = _age_seconds(status["checked_at"]) <= 5
    screen_ok = status["screen_recording"] or frame_recent
    shortcut = status.get("talk_shortcut_registered")
    lines = [f"OpenSkydive.app readiness (checked {_age(status['checked_at'])}, version {status['app_version']}):"]
    lines.append(f"  {'Screen Recording':<20} {'ok' if screen_ok else 'MISSING'}")
    frame_label = (
        "recent frame received"
        if frame_recent
        else ("not observed yet" if status["brain"] != "connected" else "MISSING")
    )
    lines.append(f"  {'Capture stream':<20} {frame_label}")
    lines.append(f"  {'Accessibility':<20} {'ok' if status['accessibility'] else 'MISSING'}")
    lines.append(f"  {'Microphone':<20} {status['microphone']}")
    shortcut_status = "not checked" if shortcut is None else ("ok" if shortcut else "NOT REGISTERED")
    lines.append(f"  {'Talk shortcut':<20} {shortcut_status}")
    model = status["model_setup"]
    model_label = {"ready": "ready", "attention": "needs attention", "checking": "checking"}[model]
    lines.append(f"  {'Selected provider':<20} {status['provider']} ({model_label})")
    lines.append(f"  {'Brain connection':<20} {status['brain']}")
    lines.append(f"  {'Disclosure':<20} {'accepted' if status['disclosure_accepted'] else 'needs review'}")

    fixes = []
    if not screen_ok:
        fixes.append(
            "Open System Settings > Privacy & Security > Screen Recording, allow OpenSkydive.app, then quit and reopen the app."
        )
    if status["brain"] == "connected" and not frame_recent:
        fixes.append(
            "OpenSkydive.app is connected but no recent screen frame was recorded. Check Screen Recording access, then refresh Readiness or reconnect."
        )
    if not status["accessibility"]:
        fixes.append(
            "Open System Settings > Privacy & Security > Accessibility, allow OpenSkydive.app, then quit and reopen the app."
        )
    if status["microphone"] == "denied":
        fixes.append("Allow microphone access for OpenSkydive.app in System Settings, or use typed requests.")
    if status["microphone"] == "restricted":
        fixes.append("Microphone access is restricted by macOS policy; use typed requests or change that policy.")
    if shortcut is False:
        fixes.append("Choose a different talk shortcut in OpenSkydive.app > Settings > Shortcuts.")
    if model == "attention":
        fixes.append("Complete the selected provider setup in OpenSkydive.app > Settings > Models.")
    if not status["disclosure_accepted"]:
        fixes.append("Review and accept the current data-sharing disclosure in OpenSkydive.app before connecting.")
    if status["brain"] == "unreachable":
        fixes.append("Reconnect OpenSkydive.app to its configured local brain from the app.")
    return lines, fixes


def _age_seconds(checked_at: str) -> float:
    try:
        then = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
        if then.tzinfo is None:
            then = then.replace(tzinfo=timezone.utc)
        return max(0.0, (datetime.now(timezone.utc) - then).total_seconds())
    except ValueError:
        return float("inf")
