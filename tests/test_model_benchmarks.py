import json
from types import SimpleNamespace

from openskydive.model_benchmarks import record


def result(ok: bool, latency_ms: float, cost_usd: float):
    return SimpleNamespace(ok=ok, end_to_verified_ms=latency_ms, cost_usd=cost_usd)


def add_trials(folder, spec, trials):
    best = None
    for trial in trials:
        best = record(folder, spec, [trial])
    return best


def test_best_model_ranks_success_before_latency_and_cost(tmp_path):
    add_trials(tmp_path, "openrouter:slow-but-reliable", [result(True, 900, 0.04)] * 3)
    best = add_trials(
        tmp_path,
        "openrouter:fast-but-flaky",
        [result(True, 100, 0.001), result(True, 100, 0.001), result(False, None, 0.001)],
    )

    assert best["model"] == "slow-but-reliable"
    data = json.loads((tmp_path / "model-benchmarks.json").read_text(encoding="utf-8"))
    assert data["recommendations"]["openrouter"] == best
    assert best["successful_runs"] == 3 and best["total_runs"] == 3


def test_latency_then_cost_break_ties_and_require_three_trials(tmp_path):
    best = record(tmp_path, "openai:single-run", [result(True, 50, 0.001)])
    assert best is None

    add_trials(tmp_path, "openai:expensive", [result(True, 200, 0.01)] * 3)
    best = add_trials(tmp_path, "openai:fast", [result(True, 100, 0.04)] * 3)
    assert best["model"] == "fast"

    best = add_trials(tmp_path, "openai:same-speed-cheaper", [result(True, 100, 0.01)] * 3)
    assert best["model"] == "same-speed-cheaper"


def test_no_recommendation_when_every_trial_fails(tmp_path):
    best = add_trials(tmp_path, "gemini:unusable", [result(False, None, 0)] * 3)
    assert best is None
