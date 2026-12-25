"""Unit and end-to-end tests for the 30-task Windows benchmark harness (``bench/win_eval.py``)."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

import bench  # noqa: E402
from bench.win_eval import (  # noqa: E402
    CATEGORIES,
    TASK_BY_ID,
    TASKS,
    EvalContext,
    EvalTask,
    TaskOutcome,
    format_summary_table,
    main,
    run_suite,
    select_tasks,
)
from simmy.win_wic import decode_png  # noqa: E402

EXPECTED_30_TASK_IDS: tuple[str, ...] = (
    "form_fill_atomic",
    "store_price_compare",
    "webmail_draft_negation",
    "calc_arithmetic_sequence",
    "paint_synthetic_touch_offset",
    "explorer_sandbox_files",
    "ooxml_docx_preview_edit",
    "ooxml_xlsx_cells",
    "ooxml_pptx_and_pdf",
    "multi_monitor_snap",
    "occluded_uia_rung1_click",
    "inactive_chrome_toolbar",
    "password_field_refusal",
    "negation_lock_pay_delete",
    "compiled_skill_zero_token",
    "clickgym_pixel_distance",
    "busy_desktop_decoys",
    "voice_bargein_vs_backchannel",
    "optical_jitter_deadband",
    "zero_llm_lifo_undo",
    "instant_slash_commands",
    "vfs_memory_compaction_fence",
    "diagram_paste_all_formats",
    "uipi_elevation_precheck",
    "pixel_settle_video_mask",
    "approval_stability_guard",
    "wic_imaging_and_bomb_guard",
    "credman_and_zero_secret_settings",
    "dual_track_silent_and_rollover",
    "glass_fallback_and_dcomp_gates",
)


def test_registry_has_exact_30_unique_tasks_and_valid_categories() -> None:
    assert len(TASKS) == 30
    ids = [t.task_id for t in TASKS]
    assert len(set(ids)) == 30
    assert tuple(ids) == EXPECTED_30_TASK_IDS
    assert set(TASK_BY_ID.keys()) == set(EXPECTED_30_TASK_IDS)

    # Every task belongs to a documented category and all 7 categories are covered.
    cats = {t.category for t in TASKS}
    assert cats == set(CATEGORIES)
    for task in TASKS:
        assert task.title.strip()
        assert callable(task.runner)

    # Lazy package re-exports from bench/__init__.py work cleanly.
    assert bench.TASKS is TASKS
    assert bench.run_suite is run_suite


def test_full_30_task_offline_suite_passes_and_writes_0600_screenshot_free_jsonl(tmp_path: Path) -> None:
    out_file = tmp_path / "logs" / "eval.jsonl"
    summary = run_suite(mode="offline", out_path=out_file)

    assert summary.total == 30
    assert summary.passed == 30, [(o.task_id, o.details) for o in summary.outcomes if not o.passed]
    assert summary.failed == 0
    assert summary.pass_rate == 1.0
    assert summary.mean_score == 1.0
    assert summary.total_tokens_used == 0
    assert summary.record_dir is None
    assert out_file.is_file()

    # Zero screenshots created anywhere in tmp_path during default run.
    assert list(tmp_path.rglob("*.png")) == []
    assert list(tmp_path.rglob("*.jpg")) == []
    assert list(tmp_path.rglob("*.jpeg")) == []

    # Enforce 0o600 permissions on POSIX.
    if os.name == "posix":
        mode = stat.S_IMODE(os.stat(out_file).st_mode)
        assert mode == 0o600, f"expected 0o600 on JSONL log, got {oct(mode)}"

    raw_text = out_file.read_text(encoding="utf-8")
    # Zero synthetic API keys or embedded PNG data leaked into logs.
    synth_key = "".join(("AIza", "B" * 35))
    assert synth_key not in raw_text
    assert "data:image/" not in raw_text

    lines = [ln for ln in raw_text.splitlines() if ln.strip()]
    assert len(lines) == 30
    seen_ids: set[str] = set()
    for ln in lines:
        rec = json.loads(ln)
        seen_ids.add(rec["task_id"])
        assert rec["passed"] is True
        assert rec["score"] == 1.0
        assert rec["elapsed_ms"] >= 0.0
        assert rec["tokens_used"] == 0
        assert rec["artifacts"] == []
        assert isinstance(rec["metrics"], dict)
    assert seen_ids == set(EXPECTED_30_TASK_IDS)

    table = format_summary_table(summary)
    assert "30/30 passed (100.0%)" in table
    assert "clickgym_pixel_distance" in table


def test_cli_list_only_category_and_json_modes(capsys: pytest.CaptureFixture[str], tmp_path: Path) -> None:
    # 1. --list --json
    rc_list = main(["--list", "--json"])
    assert rc_list == 0
    listed = json.loads(capsys.readouterr().out)
    assert len(listed) == 30
    assert listed[0]["task_id"] == "form_fill_atomic"

    # 2. --list --category safety
    rc_list_cat = main(["--list", "--category", "safety"])
    assert rc_list_cat == 0
    out_txt = capsys.readouterr().out
    assert "webmail_draft_negation" in out_txt
    assert "password_field_refusal" in out_txt
    assert "Total tasks:" in out_txt

    # 3. --only id1,id2 --json --out
    out_only = tmp_path / "only.jsonl"
    rc_only = main(
        [
            "--only",
            "store_price_compare,optical_jitter_deadband",
            "--json",
            "--out",
            str(out_only),
        ]
    )
    assert rc_only == 0
    parsed_only = json.loads(capsys.readouterr().out)
    assert parsed_only["total"] == 2
    assert parsed_only["passed"] == 2
    assert {o["task_id"] for o in parsed_only["outcomes"]} == {
        "store_price_compare",
        "optical_jitter_deadband",
    }
    assert len(out_only.read_text(encoding="utf-8").splitlines()) == 2

    # 4. --category voice_audio --json
    rc_cat = main(["--category", "voice_audio", "--json"])
    assert rc_cat == 0
    parsed_cat = json.loads(capsys.readouterr().out)
    assert parsed_cat["total"] == 2
    assert parsed_cat["passed"] == 2
    assert all(o["category"] == "voice_audio" for o in parsed_cat["outcomes"])

    # 5. Unknown task ID / category returns exit code 2 cleanly
    rc_bad_id = main(["--only", "nonexistent_task"])
    assert rc_bad_id == 2
    assert "Unknown task_id" in capsys.readouterr().err

    rc_bad_cat = main(["--category", "nonexistent_category"])
    assert rc_bad_cat == 2
    assert "Unknown category" in capsys.readouterr().err


def test_opt_in_record_creates_valid_local_png_flight_recorder_artifacts(
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    rec_dir = tmp_path / "flight_recorder"
    out_file = tmp_path / "recorded.jsonl"
    rc = main(
        [
            "--only",
            "clickgym_pixel_distance,diagram_paste_all_formats,store_price_compare",
            "--record",
            "--record-dir",
            str(rec_dir),
            "--out",
            str(out_file),
            "--json",
        ]
    )
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["total"] == 3
    assert data["passed"] == 3
    assert data["record_dir"] == str(rec_dir)
    assert rec_dir.is_dir()

    if os.name == "posix":
        assert stat.S_IMODE(os.stat(rec_dir).st_mode) == 0o700
        assert stat.S_IMODE(os.stat(out_file).st_mode) == 0o600

    png_files = sorted(rec_dir.glob("*.png"))
    # clickgym (1), diagram_paste (2: flowchart + chart), store_price_compare (1: summary card) => >= 4 PNGs
    assert len(png_files) >= 4
    for png in png_files:
        if os.name == "posix":
            assert stat.S_IMODE(os.stat(png).st_mode) == 0o600
        img = decode_png(png.read_bytes())
        assert img.width > 0 and img.height > 0

    for outcome in data["outcomes"]:
        assert len(outcome["artifacts"]) >= 1
        for art in outcome["artifacts"]:
            assert Path(art).is_file()
            assert Path(art).parent == rec_dir


def test_select_tasks_live_filter_and_failure_containment(tmp_path: Path) -> None:
    def _ok_runner(_ctx: EvalContext) -> TaskOutcome:
        return TaskOutcome("live_probe", "desktop_core", "Live", True, 1.0, 0.1)

    def _boom_runner(_ctx: EvalContext) -> TaskOutcome:
        synth = "".join(("AIza", "B" * 35))
        raise RuntimeError(f"leaked secret {synth}")

    custom_tasks = (
        EvalTask("live_probe", "desktop_core", "Live only", True, _ok_runner),
        EvalTask("always_fails", "safety", "Failing task", False, _boom_runner),
    )

    # Offline mode skips requires_live_windows=True tasks; live mode includes them.
    assert [t.task_id for t in select_tasks(mode="offline", tasks=custom_tasks)] == ["always_fails"]
    assert [t.task_id for t in select_tasks(mode="live", tasks=custom_tasks)] == ["live_probe", "always_fails"]

    out_path = tmp_path / "fail.jsonl"
    summary = run_suite(mode="offline", tasks=custom_tasks, out_path=out_path)
    assert summary.total == 1
    assert summary.passed == 0
    assert summary.failed == 1
    assert summary.pass_rate == 0.0
    assert summary.outcomes[0].passed is False
    # Secret inside unhandled exception message is redacted before hitting disk!
    logged = out_path.read_text(encoding="utf-8")
    assert "".join(("AIza", "B" * 35)) not in logged


def test_python_module_entrypoint_runs_cleanly_without_warnings() -> None:
    proc = subprocess.run(
        [sys.executable, "-m", "bench.win_eval", "--list", "--json"],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "RuntimeWarning" not in proc.stderr
    items = json.loads(proc.stdout)
    assert len(items) == 30
