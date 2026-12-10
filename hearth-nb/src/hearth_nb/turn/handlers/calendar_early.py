"""Deterministic macOS + Google calendar reads for agenda-style questions."""

from __future__ import annotations

from hearth_nb.calendar_read import (
    CALENDAR_DAY_UNRESOLVED_MSG,
    format_calendar_reply,
    list_events_for_query,
    nb_calendar_read_enabled,
    parse_calendar_query,
    user_message_whats_on_calendar,
)
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class CalendarReadEarlyHandler:
    name = "calendar_read_early"

    def match(self, ctx: TurnContext) -> bool:
        if not nb_calendar_read_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_whats_on_calendar(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        query = parse_calendar_query(ctx.user_text, tz_name=default_user_timezone())
        if not query.resolved:
            return HandlerResult(reply=CALENDAR_DAY_UNRESOLVED_MSG, run_finalize_reply=True)
        result = list_events_for_query(query)
        reply = redact_secrets(format_calendar_reply(query, result))
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("list_calendar_events", text_len=len(reply))
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )