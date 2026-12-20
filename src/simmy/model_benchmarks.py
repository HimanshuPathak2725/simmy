"""Local planner benchmark history and default-model recommendations."""

from __future__ import annotations

import json
import os
import statistics
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

MIN_RUNS = 3
MAX_RUNS = 5_000
APP_VENDORS = {"openai", "anthropic", "gemini", "openrouter", "deepseek"}
VENDOR_ALIASES = {
    "claude": "anthropic",
    "google": "gemini",
    "gemini-live": "gemini",
    "gemini-computer-use": "gemini",
    "openai-decisions": "openai",
    "openai-realtime": "openai",
    "realtime": "openai",
    "decisions": "openai",
}


def _model(spec: str) -> tuple[str, str] | None:
    """Return (app vendor, model id) for benchmarked cloud model specs."""
    vendor, separator, model = spec.partition(":")
    vendor, model = vendor.strip().lower(), model.strip()
    if vendor == "structured":
        return _model(model)
    vendor = VENDOR_ALIASES.get(vendor, vendor)
    if not separator or vendor not in APP_VENDORS or not model:
        return None
    return vendor, model


def _summary(rows: list[dict[str, Any]]) -> dict[str, Any]:
    successes = [r for r in rows if r.get("ok") is True]
    latencies = [float(r["latency_ms"]) for r in successes if r.get("latency_ms") is not None]
    costs = [float(r["cost_usd"]) for r in successes if r.get("cost_usd") is not None]
    return {
        "model": rows[0]["model"],
        "successful_runs": len(successes),
        "total_runs": len(rows),
        "success_rate": len(successes) / len(rows),
        "median_latency_ms": statistics.median(latencies) if latencies else None,
        "median_cost_usd": statistics.median(costs) if costs else None,
    }


def _rank(result: dict[str, Any]) -> tuple[float, float, float, str]:
    latency = result["median_latency_ms"]
    cost = result["median_cost_usd"]
    return (
        -float(result["success_rate"]),
        float(latency) if latency is not None else float("inf"),
        float(cost) if cost is not None else float("inf"),
        str(result["model"]).casefold(),
    )


def _load(path: Path) -> dict[str, Any]:
    try:
        body = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"version": 1, "runs": []}
    if not isinstance(body, dict) or body.get("version") != 1 or not isinstance(body.get("runs"), list):
        return {"version": 1, "runs": []}
    rows = [
        row
        for row in body["runs"]
        if isinstance(row, dict) and _model(f"{row.get('vendor', '')}:{row.get('model', '')}")
    ]
    return {"version": 1, "runs": rows[-MAX_RUNS:]}


def record(data_dir: str | Path, planner_spec: str, results: list[Any]) -> dict[str, Any] | None:
    """Append planner runs, update per-provider and overall recommendations."""
    model = _model(planner_spec)
    if model is None:
        return None
    vendor, model_id = model
    path = Path(data_dir).expanduser() / "model-benchmarks.json"
    body = _load(path)
    stamp = datetime.now(timezone.utc).isoformat(timespec="seconds")
    for result in results:
        body["runs"].append(
            {
                "vendor": vendor,
                "model": model_id,
                "ok": bool(result.ok),
                "latency_ms": result.end_to_verified_ms,
                "cost_usd": result.cost_usd,
                "recorded_at": stamp,
            }
        )
    body["runs"] = body["runs"][-MAX_RUNS:]

    groups: dict[str, dict[str, list[dict[str, Any]]]] = defaultdict(lambda: defaultdict(list))
    for row in body["runs"]:
        groups[row["vendor"]][row["model"]].append(row)
    recommendations: dict[str, dict[str, Any]] = {}
    for row_vendor, models in groups.items():
        eligible = []
        for rows in models.values():
            if len(rows) < MIN_RUNS:
                continue
            summary = _summary(rows)
            if summary["successful_runs"]:
                eligible.append(summary)
        if eligible:
            recommendations[row_vendor] = min(eligible, key=_rank) | {"vendor": row_vendor}

    body["updated_at"] = stamp
    body["minimum_runs"] = MIN_RUNS
    body["recommendations"] = recommendations
    if recommendations:
        _, best_result = min(recommendations.items(), key=lambda pair: _rank(pair[1]))
        body["best"] = best_result
    else:
        body["best"] = None

    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(body, indent=2) + "\n", encoding="utf-8")
    try:
        os.chmod(tmp, 0o600)
    except OSError:
        pass
    os.replace(tmp, path)
    return body["best"]
