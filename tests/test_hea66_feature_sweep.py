"""HEA-66: every feature dataset loads, and the sweep reads the eval runner's output correctly."""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
FEATURES = sorted((ROOT / "evals/features").glob("*.yaml"))


@pytest.fixture(scope="module")
def sweep():
    spec = importlib.util.spec_from_file_location("feature_sweep", ROOT / "scripts/feature-reliability-sweep.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules["feature_sweep"] = module
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("path", FEATURES, ids=lambda path: path.stem)
def test_every_feature_dataset_parses(path):
    # CI only runs the datasets a PR changes, so an unreadable one would otherwise go unnoticed.
    yaml.safe_load(path.read_text(encoding="utf-8"))


def test_rows_are_read_from_the_runners_own_format(sweep):
    from hearth_daemon.eval.__main__ import _format_row
    from hearth_daemon.eval.runner import EvalSummaryRow

    def line(**fields):
        return _format_row(EvalSummaryRow(p50_latency_s=1.5, p95_latency_s=2, **fields), repeat=5, min_pass=5)

    output = "\n".join([
        "log noise",
        line(name="steady", area="lists", pass_count=5, run_count=5, pass_rate=1.0),
        line(name="wobbly", pass_count=3, run_count=5, pass_rate=.6, flaky=True, last_reason="missing 'x'",
             trace_ids=["abc"]),
        line(name="left out", skipped=True, last_reason="needs a Mac"),
        line(name="gap", unsupported=True, run_count=5),
        "PASS\tonboarding",
    ])
    rows = sweep.parse_rows(output)
    assert rows["steady"] == {"status": "pass", "passed": 5, "runs": 5, "p50_s": 1.5, "p95_s": 2.0}
    assert (rows["wobbly"]["status"], rows["wobbly"]["passed"], rows["wobbly"]["reason"]) == ("flaky", 3, "missing 'x'")
    assert rows["left out"] | {"p50_s": 0, "p95_s": 0} == {
        "status": "skip", "passed": 0, "runs": 0, "p50_s": 0, "p95_s": 0, "reason": "needs a Mac"}
    assert rows["gap"]["status"] == "gap"
    assert (rows["onboarding"]["passed"], rows["onboarding"]["scripted_reply"]) == (5, True)


def test_summary_separates_flaky_failing_and_unscored(sweep):
    def case(passed, status, **extra):
        return {"status": status, "passed": passed, "runs": 5, "p50_s": 0, "p95_s": 0, **extra}

    summary = sweep.summarize([
        {"dataset": "a", "cases": {"good": case(5, "pass"), "wobbly": case(2, "flaky", reason="why"),
                                   "scripted": case(5, "pass", scripted_reply=True)}},
        {"dataset": "b", "cases": {"broken": case(0, "fail"), "skipped": case(0, "skip") | {"runs": 0}}},
        {"dataset": "c", "not_scored": "not an eval dataset"},
        {"dataset": "d", "cases": {}, "error": "crashed"},
    ], "some-model")
    assert summary["model_answers"] == {"cases": 3, "all_five_passed": 1}
    assert summary["scripted_replies"] == {"cases": 1, "all_five_passed": 1}
    assert summary["flaky"] == {"a/wobbly": {"passed": "2/5", "reason": "why"}}
    assert list(summary["failing"]) == ["b/broken"]
    assert list(summary["skipped"]) == ["b/skipped"]
    assert (summary["not_scored"], summary["errors"]) == ({"c": "not an eval dataset"}, {"d": "crashed"})
