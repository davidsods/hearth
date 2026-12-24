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

_CALENDAR_FLAGS = ("HEARTH_NB_CALENDAR_READ_ENABLED", "HEARTH_NB_CALENDAR_WRITE_ENABLED")


@dataclass
class CalendarWriteRoutingCheck(Evaluator):
    """Pass when the hearth-nb router offers ``tool`` for the prompt (HEA-97).

    Both calendar flags are on for the check only, then restored. The eval
    output records invoked tools, not offered ones, so this reads the route.
    """

    tool: str = "create_event"

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        import os

        from hearth_nb.intent_router import route_from_intent
        from hearth_nb.tool_prepare import offered_tools_for_user_turn
        from hearth_nb.tools.catalog import HEARTH_TOOL_CATALOG

        prompt = str(ctx.inputs.get("prompt") or "") if isinstance(ctx.inputs, dict) else ""
        backup = {key: os.environ.get(key) for key in _CALENDAR_FLAGS}
        try:
            for key in _CALENDAR_FLAGS:
                os.environ[key] = "1"
            route = route_from_intent(prompt)
            offered = offered_tools_for_user_turn(prompt, [e.name for e in HEARTH_TOOL_CATALOG])
        finally:
            for key, old in backup.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old
        if self.tool not in offered:
            return EvaluationReason(
                value=False,
                reason=f"{self.tool} not offered (intent={route.turn_intent}, offered={offered})",
            )
        return True


@dataclass
class CalendarConfirmThreadContract(Evaluator):
    """HEA-351: a reply-to yes on a delivered calendar confirm writes once; other threads fail closed."""

    mode: str = "delivered"

    async def evaluate(self, ctx: EvaluatorContext) -> dict[str, bool]:
        from hearth_nb_dev.eval.calendar_confirm_fixture import probe_calendar_confirm_thread

        return await probe_calendar_confirm_thread(self.mode)


@dataclass
class CalendarWriteCountCheck(Evaluator):
    """Count events saved by the synthetic calendar backend during this case."""

    expected_writes: int

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        from hearth_nb.calendar_write import _TEST_WRITE_BACKEND, FakeCalendarWriteBackend

        if not isinstance(_TEST_WRITE_BACKEND, FakeCalendarWriteBackend):
            return EvaluationReason(value=False, reason="Missing synthetic calendar write fixture")
        count = len(_TEST_WRITE_BACKEND.events)
        if count != self.expected_writes:
            return EvaluationReason(value=False, reason=f"Expected {self.expected_writes} events, got {count}")
        return True
