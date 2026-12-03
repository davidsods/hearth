"""Baseline content-hash gate and pass-rate thresholds."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hearth_daemon.eval.baseline import (
    check_content_hash,
    check_pass_rates,
    fresh_baseline_header,
)
from hearth_daemon.eval.content_hash import compute_eval_content_hash


def test_content_hash_gate_passes_with_committed_baseline() -> None:
    baseline = json.loads((Path(__file__).resolve().parents[1] / "evals/baseline.json").read_text())
    result = check_content_hash(baseline)
    assert result.ok, result.reasons


def test_content_hash_gate_fails_when_dataset_tampered(tmp_path: Path) -> None:
    v2 = Path(__file__).resolve().parents[1] / "evals/v2.yaml"
    tampered = tmp_path / "v2.yaml"
    tampered.write_text(v2.read_text() + "\n# tamper\n", encoding="utf-8")
    baseline = fresh_baseline_header(content_hash=compute_eval_content_hash())
    baseline["content_hash"] = "deadbeef"
    result = check_content_hash(baseline, dataset_path=tampered)
    assert not result.ok
    assert any("mismatch" in r for r in result.reasons)


def test_pass_rate_gate_fails_below_threshold() -> None:
    baseline = {
        "status": "captured",
        "thresholds": {"min_pass_rate": 0.95, "per_case_min_pass_rate": 0.95},
        "aggregate": {"pass_rate": 0.99},
        "cases": {"exact-reply": {"pass_rate": 0.9}},
    }
    result = check_pass_rates(
        baseline,
        case_pass_rates={"exact-reply": 0.5, "other": 1.0},
        overall_pass_rate=0.97,
    )
    assert not result.ok
    assert any("exact-reply" in r for r in result.reasons)


def test_pass_rate_gate_passes_when_pending() -> None:
    baseline = {"status": "pending", "thresholds": {"min_pass_rate": 0.95}}
    result = check_pass_rates(baseline, case_pass_rates={}, overall_pass_rate=0.0)
    assert result.ok