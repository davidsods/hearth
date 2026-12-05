"""Regression gate logic with fixture baselines (no Ollama)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from hearth_daemon.eval.content_hash import compute_eval_content_hash
from hearth_daemon.eval.reliability import (
    SuiteConsistencySummary,
    resolve_baseline_path,
    run_regression_gate,
    suite_baseline_path,
)

REPO = Path(__file__).resolve().parents[1]
RELIABILITY_TOOLS = REPO / "evals/reliability-tools.yaml"


def _consistency(rate: float = 1.0) -> SuiteConsistencySummary:
    return SuiteConsistencySummary(
        repeat=5,
        seed=42,
        case_count=3,
        outcome_consistency_rate=rate,
        mean_tool_sequence_variance=0.0,
        flaky_cases=[],
        tool_sequence_flaky_cases=[],
    )


@pytest.fixture
def tools_baseline(tmp_path: Path) -> Path:
    baseline = tmp_path / "reliability-tools.json"
    data = json.loads(
        (REPO / "evals/baselines/reliability-tools.json").read_text(encoding="utf-8")
    )
    data["status"] = "captured"
    data["aggregate"] = {
        "pass_rate": 0.97,
        "outcome_consistency_rate": 0.9,
        "mean_tool_sequence_variance": 0.05,
    }
    data["cases"] = {
        "rel-greeting-no-tools": {"pass_rate": 0.96},
    }
    baseline.write_text(json.dumps(data), encoding="utf-8")
    return baseline


def test_resolve_baseline_path_prefers_baselines_dir() -> None:
    path = resolve_baseline_path(RELIABILITY_TOOLS, None)
    assert path.name == "reliability-tools.json"
    assert path.parent.name == "baselines"


def test_resolve_baseline_path_ignores_pre_nb_reference_dir() -> None:
    pre_nb = REPO / "evals/baselines/pre-nb"
    assert pre_nb.is_dir(), "HEA-157 reference baselines expected under evals/baselines/pre-nb/"
    for dataset_path in sorted((REPO / "evals").glob("*.yaml")):
        resolved = resolve_baseline_path(dataset_path, None)
        canonical = suite_baseline_path(dataset_path)
        assert resolved == canonical
        assert "pre-nb" not in resolved.parts
        pre_nb_file = pre_nb / f"{dataset_path.stem}.json"
        if pre_nb_file.is_file():
            assert resolved != pre_nb_file


def test_gate_fails_low_repeat(tools_baseline: Path) -> None:
    result = run_regression_gate(
        baseline_path=tools_baseline,
        dataset_path=RELIABILITY_TOOLS,
        case_pass_rates={"rel-greeting-no-tools": 1.0},
        overall_pass_rate=1.0,
        repeat=3,
        seed=42,
        consistency=_consistency(),
    )
    assert not result.ok
    assert any("repeat>=" in r for r in result.reasons)


def test_gate_passes_pending_baseline(tmp_path: Path) -> None:
    baseline = tmp_path / "b.json"
    baseline.write_text(
        json.dumps(
            {
                "status": "pending",
                "content_hash": compute_eval_content_hash(dataset_path=RELIABILITY_TOOLS),
                "thresholds": {"min_pass_rate": 0.95, "per_case_min_pass_rate": 0.95},
                "aggregate": {},
                "cases": {},
            }
        ),
        encoding="utf-8",
    )
    result = run_regression_gate(
        baseline_path=baseline,
        dataset_path=RELIABILITY_TOOLS,
        case_pass_rates={"rel-greeting-no-tools": 0.5},
        overall_pass_rate=0.5,
        repeat=5,
        seed=42,
        consistency=_consistency(0.5),
    )
    assert result.ok, result.reasons


def test_gate_fails_consistency_regression(tools_baseline: Path) -> None:
    data = json.loads(tools_baseline.read_text(encoding="utf-8"))
    result = run_regression_gate(
        baseline_path=tools_baseline,
        dataset_path=RELIABILITY_TOOLS,
        case_pass_rates={
            "rel-greeting-no-tools": 0.96,
            "rel-factual-no-tools": 0.96,
            "rel-exact-token": 0.96,
        },
        overall_pass_rate=0.97,
        repeat=5,
        seed=42,
        consistency=_consistency(0.5),
        baseline_consistency=data.get("aggregate"),
    )
    assert not result.ok
    assert any("consistency regressed" in r for r in result.reasons)


def test_gate_cli_mock_smoke() -> None:
    import os
    import subprocess
    import sys

    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO / "src") + (
        f":{env['PYTHONPATH']}" if env.get("PYTHONPATH") else ""
    )

    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval",
            "--dataset",
            str(RELIABILITY_TOOLS),
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    assert "GATE_FAIL" not in (proc.stderr or "")
    assert proc.returncode in (0, 1, 5), proc.stderr or proc.stdout


def test_gate_exits_missing_baseline_for_baselineless_suite(tmp_path: Path) -> None:
    import os
    import shutil
    import subprocess
    import sys

    # Use a temp copy with a unique stem so the check keeps working after the real
    # reliability-action-verify baseline is committed (HEA-162 Mac capture).
    source = REPO / "evals/reliability-action-verify.yaml"
    dataset = tmp_path / "hermetic-no-baseline-suite.yaml"
    shutil.copyfile(source, dataset)
    baseline = REPO / "evals/baselines" / f"{dataset.stem}.json"
    assert dataset.is_file()
    assert not baseline.is_file()
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO / "src")
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hearth_daemon.eval",
            "--dataset",
            str(dataset),
            "--mock",
            "--repeat",
            "5",
            "--seed",
            "42",
            "--gate",
        ],
        cwd=REPO,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    combined = (proc.stderr or "") + (proc.stdout or "")
    assert "BASELINE_MISSING" in combined
    assert proc.returncode == 3, proc.stderr or proc.stdout
