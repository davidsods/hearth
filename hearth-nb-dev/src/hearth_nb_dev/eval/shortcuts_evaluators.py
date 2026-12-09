"""Evaluators for HEA-86 shortcut run-call assertions."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_nb_dev.eval.shortcuts_fixture import shortcuts_eval_run_count


@dataclass
class ShortcutRunCountCheck(Evaluator):
    """Assert how many ``shortcuts run`` invocations the fake CLI saw."""

    expected_runs: int = 0

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        actual = shortcuts_eval_run_count()
        if actual == self.expected_runs:
            return True
        return EvaluationReason(
            value=False,
            reason=f"expected {self.expected_runs} shortcut run(s), saw {actual}",
        )