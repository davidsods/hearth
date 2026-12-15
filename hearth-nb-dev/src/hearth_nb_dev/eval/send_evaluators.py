"""Evaluators for HEA-53 outbound send rows."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@dataclass
class OutboundSendCountCheck(Evaluator):
    """Assert how many sends the recording backend delivered."""

    expected_sends: int = 0

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        from hearth_nb.send.backend import recording_backend

        actual = len(recording_backend().sent_by_key)
        if actual == self.expected_sends:
            return True
        return EvaluationReason(
            value=False,
            reason=f"expected {self.expected_sends} outbound send(s), saw {actual}",
        )