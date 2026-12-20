"""Evaluators for HEA-53 outbound send rows."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@dataclass
class OutboundSendCountCheck(Evaluator):
    """Assert the delivery count and optionally the body of the single send."""

    expected_sends: int = 0
    expected_body: str | None = None

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        del ctx
        from hearth_nb.send.backend import recording_backend

        sent = recording_backend().sent_by_key.values()
        if len(sent) != self.expected_sends:
            return EvaluationReason(
                value=False,
                reason=f"expected {self.expected_sends} outbound send(s), saw {len(sent)}",
            )
        if self.expected_body is not None and [request.text for request in sent] != [self.expected_body]:
            return EvaluationReason(value=False, reason="recorded outbound body did not match")
        return True
