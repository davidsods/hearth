"""Assertions on reminder rows stored during an nb eval attempt."""

from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@dataclass
class NbReminderStatusCheck(Evaluator):
    text: str
    expected_status: str
    expected_due_at_utc: str | None = None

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
                    "SELECT status, due_at_utc FROM reminders WHERE source_message_id = ? AND chat_id = ? AND text = ?",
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
        if self.expected_due_at_utc is not None:
            try:
                expected = datetime.fromisoformat(self.expected_due_at_utc)
                actual = datetime.fromisoformat(row[1])
                if expected.utcoffset() is None or actual.utcoffset() is None:
                    raise ValueError("missing timezone offset")
            except (ValueError, TypeError):
                return EvaluationReason(value=False, reason="invalid timezone-aware reminder due instant")
            if actual != expected:
                return EvaluationReason(
                    value=False,
                    reason=f"expected reminder due {self.expected_due_at_utc!r}, got {row[1]!r}",
                )
        return True


@dataclass
class NbReminderAddArgumentsCheck(Evaluator):
    """Check observed arguments of one successful synthetic reminder add call."""

    expected_title: str
    expected_due_iso: str

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        calls = getattr(ctx.output, "tool_calls", None)
        if calls is None:
            return EvaluationReason(value=False, reason="reminder call evidence unavailable")
        for call in calls:
            if call.get("tool") != "add_reminder" or call.get("status") != "ok":
                continue
            args = call.get("arguments")
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except ValueError:
                    continue
            if not isinstance(args, dict):
                continue
            if (
                args.get("title") == self.expected_title
                and args.get("due_iso") == self.expected_due_iso
            ):
                return True
        return EvaluationReason(value=False, reason="no successful reminder add with expected title and due_iso")
