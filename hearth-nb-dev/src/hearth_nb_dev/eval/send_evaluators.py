"""Evaluators for HEA-53 outbound send rows."""

from __future__ import annotations

from hearth_daemon.eval.evaluators import Evaluator
from hearth_daemon.eval.models import HearthEvalOutput


class OutboundSendCountCheck(Evaluator):
    expected_sends: int = 0

    def evaluate(self, output: HearthEvalOutput, ctx: object) -> tuple[bool, str]:
        from hearth_nb.send.backend import recording_backend

        count = len(recording_backend().sent_by_key)
        if count != self.expected_sends:
            return False, f"expected {self.expected_sends} outbound send(s), got {count}"
        return True, ""