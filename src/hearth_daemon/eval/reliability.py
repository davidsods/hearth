"""Repeat-run consistency metrics and regression gate helpers (HEA-66)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

from pydantic_evals.reporting import ReportCase

from pathlib import Path

from hearth_daemon.eval.baseline import (
    DEFAULT_PER_CASE_MIN_PASS_RATE,
    baseline_pending,
    check_content_hash,
    check_pass_rates,
    load_baseline,
)

GATE_MIN_REPEAT = 5
DEFAULT_EVAL_REPEAT = 5


def min_passes_for_repeat(repeat: int, *, min_pass_rate: float = DEFAULT_PER_CASE_MIN_PASS_RATE) -> int:
    """Minimum passing runs required for a case to count as passed."""
    if repeat <= 1:
        return 1
    return max(1, math.ceil(min_pass_rate * repeat))


def tools_from_run(case: ReportCase) -> list[str]:
    out = case.output
    if isinstance(out, dict):
        raw = out.get("tools_invoked")
        if raw is not None:
            return [str(t) for t in raw]
    attr = case.attributes.get("tools_invoked")
    if attr is not None:
        return [str(t) for t in attr]
    return []


def tool_sequence_variance(sequences: list[tuple[str, ...]]) -> float:
    """0.0 when every run uses the same tool sequence; 1.0 when all differ."""
    if len(sequences) <= 1:
        return 0.0
    from collections import Counter

    counts = Counter(sequences)
    mode_count = counts.most_common(1)[0][1]
    return 1.0 - (mode_count / len(sequences))


def outcome_consistent(passed_flags: list[bool]) -> bool:
    if not passed_flags:
        return True
    return all(passed_flags) or not any(passed_flags)


@dataclass
class SuiteConsistencySummary:
    repeat: int
    seed: int | None
    case_count: int
    outcome_consistency_rate: float
    mean_tool_sequence_variance: float
    flaky_cases: list[str]
    tool_sequence_flaky_cases: list[str]


def summarize_suite_consistency(
    *,
    rows: list[Any],
    repeat: int,
    seed: int | None = None,
) -> SuiteConsistencySummary:
    """Aggregate consistency from eval summary rows (must expose attrs below)."""
    runnable = [
        r
        for r in rows
        if not getattr(r, "skipped", False) and not getattr(r, "unsupported", False)
    ]
    if not runnable:
        return SuiteConsistencySummary(
            repeat=repeat,
            seed=seed,
            case_count=0,
            outcome_consistency_rate=1.0,
            mean_tool_sequence_variance=0.0,
            flaky_cases=[],
            tool_sequence_flaky_cases=[],
        )
    consistent = sum(1 for r in runnable if getattr(r, "outcome_consistent", True))
    variances = [float(getattr(r, "tool_sequence_variance", 0.0)) for r in runnable]
    mean_var = sum(variances) / len(variances) if variances else 0.0
    flaky = [r.name for r in runnable if getattr(r, "flaky", False)]
    tool_flaky = [
        r.name
        for r in runnable
        if float(getattr(r, "tool_sequence_variance", 0.0)) > 0.0
    ]
    return SuiteConsistencySummary(
        repeat=repeat,
        seed=seed,
        case_count=len(runnable),
        outcome_consistency_rate=consistent / len(runnable),
        mean_tool_sequence_variance=mean_var,
        flaky_cases=flaky,
        tool_sequence_flaky_cases=tool_flaky,
    )


def suite_baseline_path(dataset_path: Path) -> Path:
    """Committed regression baseline for a dataset stem under evals/baselines/."""
    repo_root = Path(__file__).resolve().parents[3]
    return repo_root / "evals" / "baselines" / f"{dataset_path.stem}.json"


def resolve_baseline_path(dataset_path: Path, override: Path | None) -> Path:
    if override is not None:
        return override
    canonical = suite_baseline_path(dataset_path)
    if canonical.is_file():
        return canonical
    if dataset_path.name == "v2.yaml":
        legacy = dataset_path.resolve().parents[0] / "baseline.json"
        if legacy.is_file():
            return legacy
    return canonical


@dataclass
class RegressionGateResult:
    ok: bool
    reasons: list[str]
    repeat: int
    seed: int | None
    baseline_path: Path
    consistency: SuiteConsistencySummary | None = None


def run_regression_gate(
    *,
    baseline_path: Path,
    dataset_path: Path,
    case_pass_rates: dict[str, float],
    overall_pass_rate: float,
    repeat: int,
    seed: int | None,
    consistency: SuiteConsistencySummary | None = None,
    baseline_consistency: dict[str, Any] | None = None,
) -> RegressionGateResult:
    reasons: list[str] = []

    if repeat < GATE_MIN_REPEAT:
        reasons.append(f"gate requires repeat>={GATE_MIN_REPEAT} (got {repeat})")

    if not baseline_path.is_file():
        reasons.append(f"baseline file missing: {baseline_path}")
        return RegressionGateResult(
            ok=False,
            reasons=reasons,
            repeat=repeat,
            seed=seed,
            baseline_path=baseline_path,
            consistency=consistency,
        )

    data = load_baseline(baseline_path)
    hash_result = check_content_hash(data, dataset_path=dataset_path)
    if not hash_result.ok:
        reasons.extend(hash_result.reasons)

    rate_result = check_pass_rates(
        data,
        case_pass_rates=case_pass_rates,
        overall_pass_rate=overall_pass_rate,
    )
    if not rate_result.ok:
        reasons.extend(rate_result.reasons)

    if consistency is not None and not baseline_pending(data):
        base_agg = data.get("aggregate") or {}
        base_oc = base_agg.get("outcome_consistency_rate")
        if base_oc is not None:
            if consistency.outcome_consistency_rate + 1e-9 < float(base_oc):
                reasons.append(
                    "outcome consistency regressed "
                    f"({consistency.outcome_consistency_rate:.2%} < baseline {float(base_oc):.2%})"
                )
        if baseline_consistency:
            base_mean = baseline_consistency.get("mean_tool_sequence_variance")
            if base_mean is not None:
                if consistency.mean_tool_sequence_variance > float(base_mean) + 0.05:
                    reasons.append(
                        "tool-sequence variance regressed "
                        f"(mean {consistency.mean_tool_sequence_variance:.3f} "
                        f"> baseline {float(base_mean):.3f} + slack)"
                    )

    return RegressionGateResult(
        ok=not reasons,
        reasons=reasons,
        repeat=repeat,
        seed=seed,
        baseline_path=baseline_path,
        consistency=consistency,
    )


def format_seed_report(seed: int | None, *, repeat: int) -> str:
    seed_part = f"seed={seed}" if seed is not None else "seed=(not fixed; Ollama)"
    return f"repeat={repeat} {seed_part}"