import json
from types import SimpleNamespace

from simmy.model_benchmarks import record


def result(ok: bool, latency_ms: float, cost_usd: float):
    return SimpleNamespace(ok=ok, end_to_verified_ms=latency_ms, cost_usd=cost_usd)


def add_trials(folder, spec, trials):
    best = None
    for trial in trials:
        best = record(folder, spec, [trial])
    return best


def test_best_model_ranks_success_before_latency_and_cost(tmp_path):
    add_trials(tmp_path, "gemini:slow-but-reliable", [result(True, 900, 0.04)] * 3)
    best = add_trials(
        tmp_path,
        "gemini:fast-but-flaky",
        [result(True, 100, 0.001), result(True, 100, 0.001), result(False, None, 0.001)],
    )

    assert best["model"] == "slow-but-reliable"
    data = json.loads((tmp_path / "model-benchmarks.json").read_text(encoding="utf-8"))
    assert data["recommendations"]["gemini"] == best
    assert best["successful_runs"] == 3 and best["total_runs"] == 3


def test_latency_then_cost_break_ties_and_require_three_trials(tmp_path):
    best = record(tmp_path, "gemini:single-run", [result(True, 50, 0.001)])
    assert best is None

    add_trials(tmp_path, "gemini:expensive", [result(True, 200, 0.01)] * 3)
    best = add_trials(tmp_path, "gemini:fast", [result(True, 100, 0.04)] * 3)
    assert best["model"] == "fast"

    best = add_trials(tmp_path, "gemini:same-speed-cheaper", [result(True, 100, 0.01)] * 3)
    assert best["model"] == "same-speed-cheaper"


def test_no_recommendation_when_every_trial_fails(tmp_path):
    best = add_trials(tmp_path, "gemini:unusable", [result(False, None, 0)] * 3)
    assert best is None


def test_non_gemini_specs_are_ignored(tmp_path):
    assert record(tmp_path, "openai:gpt-test", [result(True, 50, 0.0)] * 3) is None
