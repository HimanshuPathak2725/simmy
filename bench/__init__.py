"""Empirical 30-task Windows benchmark harness for Simmy v0.3.

External ground-truth verification only (zero LLM self-grading), supporting
offline CI mode, live Windows probes, privacy-hardened ``0o600`` JSONL
reporting, and an opt-in local visual flight recorder (``--record``).
"""

from __future__ import annotations

from typing import Any

__all__ = [
    "CATEGORIES",
    "EvalContext",
    "EvalTask",
    "SuiteSummary",
    "TASK_BY_ID",
    "TASKS",
    "TaskOutcome",
    "format_summary_table",
    "main",
    "run_suite",
    "run_task",
    "select_tasks",
]


def __getattr__(name: str) -> Any:
    if name in __all__:
        from . import win_eval

        return getattr(win_eval, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
