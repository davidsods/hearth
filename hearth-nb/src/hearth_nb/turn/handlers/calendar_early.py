"""Deterministic macOS + Google calendar reads for agenda-style questions."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from hearth_nb.calendar_availability import (
    AvailabilityRequest,
    Slot,
    availability_request,
    availability_windows,
    find_free_slots,
    working_hours,
)
from hearth_nb.calendar_read import (
    CALENDAR_DAY_UNRESOLVED_MSG,
    CalendarQuery,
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


def _format_slot(slot: Slot) -> str:
    start, end = slot
    clock = "%I:%M:%S %p" if start.second or end.second else "%I:%M %p"
    return f"{start:%a %b} {start.day}, {start.strftime(clock).lstrip('0')}–{end.strftime(clock).lstrip('0')}"


def _check_availability(ctx: TurnContext, request: AvailabilityRequest) -> HandlerResult:
    from hearth_nb.document_memory import document_memory_store

    minutes = request.minimum_minutes
    if not 1 <= minutes <= 24 * 60:
        return HandlerResult(reply="How long do you need? Give me a duration between 1 minute and 24 hours.")
    preference = document_memory_store(ctx.settings.data_dir).get_preference("working_hours")
    now = datetime.now(ZoneInfo(default_user_timezone()))
    try:
        windows = availability_windows(request, working_hours(preference.value if preference else ""), now)
    except ValueError:
        return HandlerResult(reply="Which date should I check?")
    part = f" in the {part_of_day}" if (part_of_day := request.part_of_day) else ""
    weekend = f" {request.weekend}" if request.weekend else ""
    when = f"{weekend} {request.clock[2]}" if request.clock else f"{part}{weekend}"
    no_slots = f"There are no free slots that fit{when} within your working hours."
    if not windows:
        return HandlerResult(reply=no_slots)
    query = CalendarQuery(windows[0][0], windows[-1][1], "that time", True)
    result = list_events_for_query(query, require_complete=True)
    if ctx.tracing_hook is not None:
        ctx.tracing_hook.record_deterministic_tool("list_calendar_events", status=result.permission)
    if result.permission != "granted":
        return HandlerResult(reply=format_calendar_reply(query, result))
    slots = find_free_slots(windows, result.events, minutes)
    if not slots:
        return HandlerResult(reply=no_slots)
    listing = "Free windows" + (f" for {minutes} minutes or more" if request.minutes else "")
    listing += ":\n" + "\n".join(f"• {_format_slot(slot)}" for slot in slots[:12])
    if len(slots) > 12:
        listing += f"\nShowing the first 12 of {len(slots)} windows."
    return HandlerResult(reply=listing)


class CalendarReadEarlyHandler:
    name = "calendar_read_early"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return availability_request(ctx.user_text) is not None or (
            nb_calendar_read_enabled() and user_message_whats_on_calendar(ctx.user_text)
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        if (request := availability_request(ctx.user_text)) is not None:
            return _check_availability(ctx, request)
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
