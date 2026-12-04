"""Consistency metrics for repeat-run eval (no Ollama)."""

from __future__ import annotations

from hearth_daemon.eval.reliability import (
    GATE_MIN_REPEAT,
    min_passes_for_repeat,
    outcome_consistent,
    tool_sequence_variance,
    tools_from_run,
)
from hearth_daemon.eval.reliability import summarize_suite_consistency
from hearth_daemon.eval.runner import EvalSummaryRow
from pydantic_evals.reporting import ReportCase


def test_tool_sequence_variance_bounds() -> None:
    assert tool_sequence_variance([("search_web",), ("search_web",)]) == 0.0
    assert tool_sequence_variance([("a",), ("b",)]) == 0.5
    mid = tool_sequence_variance([("a",), ("a",), ("b",)])
    assert 0.0 < mid < 1.0


def test_outcome_consistent() -> None:
    assert outcome_consistent([True, True, True])
    assert outcome_consistent([False, False])
    assert not outcome_consistent([True, False])


def test_min_passes_for_repeat_95_percent() -> None:
    assert min_passes_for_repeat(5) == 5
    assert min_passes_for_repeat(20) == 19
    assert GATE_MIN_REPEAT == 5


def test_tools_from_run_prefers_output() -> None:
    case = ReportCase(
        name="x",
        inputs={},
        metadata=None,
        expected_output=None,
        output={"tools_invoked": ["save_preference"]},
        metrics={},
        attributes={},
        scores={},
        labels={},
        assertions={},
        task_duration=0.1,
        total_duration=0.1,
        source_case_name=None,
        trace_id=None,
        span_id=None,
        evaluator_failures=[],
    )
    assert tools_from_run(case) == ["save_preference"]


def test_summarize_suite_consistency_flaky_list() -> None:
    rows = [
        EvalSummaryRow(name="stable", pass_count=5, run_count=5, pass_rate=1.0, flaky=False),
        EvalSummaryRow(
            name="mixed",
            pass_count=3,
            run_count=5,
            pass_rate=0.6,
            flaky=True,
            outcome_consistent=False,
            tool_sequence_variance=0.4,
        ),
    ]
    summary = summarize_suite_consistency(rows=rows, repeat=5, seed=42)
    assert summary.flaky_cases == ["mixed"]
    assert summary.outcome_consistency_rate == 0.5