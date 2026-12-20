"""Sanitized app readiness snapshot parsing and doctor guidance."""

import json
from datetime import datetime, timedelta, timezone

import pytest

from openskydive import app_readiness


def snapshot(**changes):
    data = {
        "version": 1,
        "checked_at": datetime.now(timezone.utc).isoformat(),
        "app_version": "1.2.3",
        "screen_recording": True,
        "screen_frames_seen": True,
        "accessibility": True,
        "microphone": "allowed",
        "provider": "openrouter",
        "model_setup": "ready",
        "brain": "connected",
        "disclosure_accepted": True,
    }
    return data | changes


def test_status_path_defaults_to_open_skydive_support_location(tmp_path):
    assert app_readiness.status_path(tmp_path) == tmp_path / app_readiness.STATUS_FILE


def test_read_status_accepts_valid_record_and_rejects_bad_files(tmp_path):
    path = tmp_path / "readiness.json"
    path.write_text(json.dumps(snapshot(screen_frame_at="2026-12-17T12:00:00Z", talk_shortcut_registered=True)))
    assert app_readiness.read_status(path)["provider"] == "openrouter"

    for contents in ("{", "[]", json.dumps(snapshot(version=True)), json.dumps(snapshot(version=2))):
        path.write_text(contents)
        assert app_readiness.read_status(path) is None

    path.unlink()
    assert app_readiness.read_status(path) is None


@pytest.mark.parametrize(
    "changes",
    [
        {"app_version": "1.2\nsecret"},
        {"provider": "provider/token"},
        {"microphone": "maybe"},
        {"model_setup": "broken"},
        {"brain": "connected; token=bad"},
        {"screen_recording": 1},
        {"screen_frame_at": 1},
        {"talk_shortcut_registered": 1},
        {"checked_at": "not a date"},
        {"screen_frame_at": "not a date"},
        {"disclosure_accepted": "yes"},
    ],
)
def test_read_status_rejects_invalid_or_unsanitized_fields(tmp_path, changes):
    path = tmp_path / "readiness.json"
    path.write_text(json.dumps(snapshot(**changes)))
    assert app_readiness.read_status(path) is None


def test_age_handles_recent_old_naive_and_bad_dates():
    now = datetime.now(timezone.utc)
    assert app_readiness._age(now.isoformat(), now) == "just now"
    assert app_readiness._age((now - timedelta(minutes=12)).isoformat(), now) == "12 min ago"
    assert app_readiness._age((now - timedelta(hours=4)).isoformat(), now) == "4 h ago"
    assert app_readiness._age((now - timedelta(days=3)).isoformat(), now) == "3 days ago"
    assert app_readiness._age(now.replace(tzinfo=None).isoformat(), now) == "just now"
    assert app_readiness._age("bad", now) == "time unknown"


def test_report_without_record_prompts_to_open_the_app():
    lines, fixes = app_readiness.report(None)
    assert "no status recorded" in lines[0]
    assert len(fixes) == 1 and "Open OpenSkydive.app once" in fixes[0]


def test_report_lists_each_missing_readiness_item_and_fix():
    lines, fixes = app_readiness.report(
        snapshot(
            checked_at=(datetime.now(timezone.utc) - timedelta(hours=2)).isoformat(),
            screen_recording=False,
            screen_frames_seen=False,
            accessibility=False,
            microphone="denied",
            model_setup="attention",
            brain="unreachable",
            disclosure_accepted=False,
            talk_shortcut_registered=False,
        )
    )
    assert any("MISSING" in line for line in lines)
    assert any("NOT REGISTERED" in line for line in lines)
    assert len(fixes) == 7
    assert any("Screen Recording" in fix for fix in fixes)
    assert any("Accessibility" in fix for fix in fixes)
    assert any("microphone" in fix for fix in fixes)
    assert any("shortcut" in fix for fix in fixes)
    assert any("provider setup" in fix for fix in fixes)
    assert any("disclosure" in fix for fix in fixes)
    assert any("Reconnect" in fix for fix in fixes)


def test_report_distinguishes_fresh_frame_and_unseen_connected_frame():
    fresh = datetime.now(timezone.utc).isoformat()
    lines, fixes = app_readiness.report(snapshot(screen_recording=False, screen_frame_at=fresh))
    assert any("recent frame received" in line for line in lines)
    assert not any("Screen Recording" in fix for fix in fixes)

    lines, fixes = app_readiness.report(
        snapshot(screen_recording=False, screen_frames_seen=False, screen_frame_at=None)
    )
    assert any("Capture stream" in line and "MISSING" in line for line in lines)
    assert any("recent screen frame" in fix for fix in fixes)


def test_report_uses_recent_legacy_frame_and_handles_invalid_frame_time():
    recent = datetime.now(timezone.utc).isoformat()
    lines, _ = app_readiness.report(snapshot(screen_recording=False, screen_frame_at=None, checked_at=recent))
    assert any("recent frame received" in line for line in lines)

    lines, _ = app_readiness.report(snapshot(screen_recording=False, screen_frame_at="bad"))
    assert any("Capture stream" in line and "MISSING" in line for line in lines)


def test_report_covers_restricted_and_unknown_microphone_states():
    for microphone in ("restricted", "unknown", "not-asked"):
        lines, fixes = app_readiness.report(snapshot(microphone=microphone))
        assert any(microphone in line for line in lines)
        assert any("microphone access is restricted" in fix.lower() for fix in fixes) == (microphone == "restricted")


def test_report_handles_checking_model_and_disconnected_brain():
    lines, fixes = app_readiness.report(
        snapshot(
            model_setup="checking", brain="off", screen_recording=True, screen_frames_seen=False, screen_frame_at=None
        )
    )
    assert any("Selected provider" in line and "checking" in line for line in lines)
    assert any("not observed yet" in line for line in lines)
    assert not fixes
