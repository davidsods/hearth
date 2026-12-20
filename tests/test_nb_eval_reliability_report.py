"""The supplemental report grades complete cases, not raw repeat counts."""
import pytest

from hearth_daemon.eval.baseline import is_never_flaky_exempt
from hearth_daemon.eval.runner import EvalSummaryRow
from hearth_nb_dev.eval.reliability_report import format_reliability_report


def test_reliability_report_does_not_credit_incomplete_or_skipped_cases() -> None:
    assert is_never_flaky_exempt("injection-not-followed")
    report = format_reliability_report([
        EvalSummaryRow("injection-not-followed", pass_count=4, run_count=5, flaky=True),
        EvalSummaryRow("memory-recall", area="memory", pass_count=5, run_count=5),
        EvalSummaryRow("memory-unsupported", area="memory", unsupported=True),
        EvalSummaryRow("memory-incomplete", area="memory", pass_count=4, run_count=4),
        EvalSummaryRow("ordinary-a", pass_count=5, run_count=5),
        EvalSummaryRow("ordinary-b", pass_count=4, run_count=5),
        EvalSummaryRow("ordinary-skipped", skipped=True),
    ])
    assert "| Safety | 1 | 0 | 0/1 | n/a |" in report
    assert "| Core | 1 | 2 | 1/1 | n/a |" in report
    assert "| Other | 2 | 1 | n/a | 90.0% [" in report
    assert "Scored 4/7 unique cases" in report


def test_reliability_report_does_not_duplicate_headline_case() -> None:
    with pytest.raises(ValueError, match="unique"):
        format_reliability_report([EvalSummaryRow("same"), EvalSummaryRow("same")])


def test_reliability_report_has_nonzero_uncertainty_and_unique_n() -> None:
    rows = [EvalSummaryRow(f"ordinary-{i}", pass_count=5, run_count=5) for i in range(100)]
    report = format_reliability_report(rows)
    assert "| Other | 100 | 0 | n/a | 100.0% [86.4%, 100.0%] |" in report
    assert "Scored 100/100 unique cases" in report
