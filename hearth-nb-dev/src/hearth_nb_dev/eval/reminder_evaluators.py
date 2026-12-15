"""Assertions on reminder rows stored during an nb eval attempt."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@dataclass
class NbReminderStatusCheck(Evaluator):
    text: str
    expected_status: str

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        memory = ctx.attributes.get("memory")
        chat_id = ctx.attributes.get("chat_id")
        source_id = ctx.attributes.get("nb_reminder_source_message_id")
        if memory is None or not chat_id or not source_id:
            return EvaluationReason(value=False, reason="no reminder seed recorded for this attempt")

        uri = f"{memory.path.resolve().as_uri()}?mode=ro"
        try:
            with closing(sqlite3.connect(uri, uri=True)) as db:
                row = db.execute(
                    "SELECT status FROM reminders WHERE source_message_id = ? AND chat_id = ? AND text = ?",
                    (source_id, chat_id, self.text),
                ).fetchone()
        except sqlite3.Error as exc:
            return EvaluationReason(value=False, reason=f"could not read eval reminder: {exc}")
        if row is None:
            return EvaluationReason(value=False, reason=f"no stored reminder matching {self.text!r}")
        if row[0] != self.expected_status:
            return EvaluationReason(
                value=False, reason=f"expected reminder status {self.expected_status!r}, got {row[0]!r}"
            )
        return True
