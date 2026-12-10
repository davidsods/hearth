"""Evaluators for HEA-256 Apple Reminders write assertions."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_nb_dev.eval.apple_reminders_fixture import apple_reminders_eval_write_count


@dataclass
class AppleRemindersWriteCountCheck(Evaluator):
    expected_writes: int = 0

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        actual = apple_reminders_eval_write_count()
        if actual == self.expected_writes:
            return True
        return EvaluationReason(
            value=False,
            reason=f"expected {self.expected_writes} Apple Reminders write(s), saw {actual}",
        )