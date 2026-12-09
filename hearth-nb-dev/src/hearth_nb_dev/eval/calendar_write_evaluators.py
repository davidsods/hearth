"""HEA-97 phrase → event-field evaluators (hermetic, no model)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from zoneinfo import ZoneInfo

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@dataclass
class CalendarEventParseCheck(Evaluator):
    """Parse the case prompt and compare to expected title/start/end/location."""

    title: str
    start_local: str
    end_local: str | None = None
    location: str | None = None
    tz_name: str = "America/Los_Angeles"
    reference_utc: str = "2026-12-07T18:00:00+00:00"

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        from hearth_nb.calendar_write import CalendarWriteClarify, parse_schedule_phrase

        prompt = ""
        if isinstance(ctx.inputs, dict):
            prompt = str(ctx.inputs.get("prompt") or "")
        if not prompt.strip():
            return EvaluationReason(value=False, reason="missing prompt")
        ref = datetime.fromisoformat(self.reference_utc)
        try:
            parsed = parse_schedule_phrase(
                prompt,
                tz_name=self.tz_name,
                reference_utc=ref,
            )
        except CalendarWriteClarify as exc:
            return EvaluationReason(value=False, reason=f"unexpected clarify: {exc.question}")
        except Exception as exc:
            return EvaluationReason(value=False, reason=str(exc))
        if parsed.title != self.title:
            return EvaluationReason(
                value=False,
                reason=f"title expected {self.title!r}, got {parsed.title!r}",
            )
        tz = ZoneInfo(self.tz_name)
        want_start = datetime.fromisoformat(self.start_local)
        if want_start.tzinfo is None:
            want_start = want_start.replace(tzinfo=tz)
        if parsed.start != want_start:
            return EvaluationReason(
                value=False,
                reason=f"start expected {want_start!r}, got {parsed.start!r}",
            )
        if self.end_local:
            want_end = datetime.fromisoformat(self.end_local)
            if want_end.tzinfo is None:
                want_end = want_end.replace(tzinfo=tz)
            if parsed.end != want_end:
                return EvaluationReason(
                    value=False,
                    reason=f"end expected {want_end!r}, got {parsed.end!r}",
                )
        if self.location is not None:
            if parsed.location != self.location:
                return EvaluationReason(
                    value=False,
                    reason=f"location expected {self.location!r}, got {parsed.location!r}",
                )
        return True