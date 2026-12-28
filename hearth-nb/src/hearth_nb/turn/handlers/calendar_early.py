"""Deterministic macOS + Google calendar reads for agenda-style questions."""

from __future__ import annotations

from datetime import datetime
from zoneinfo import ZoneInfo

from hearth_nb.calendar_availability import (
    AvailabilityRequest,
    Slot,
    availability_request,
    availability_windows,
    booking_availability_request,
    find_free_slots,
    first_bookable_slot,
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
from hearth_nb.calendar_travel import travel_answer, travel_question
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.secret_redaction import redact_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.handlers.calendar_write_early import request_calendar_write
from hearth_nb.turn.protocol import HandlerResult


def _format_slot(slot: Slot) -> str:
    start, end = slot
    clock = "%I:%M:%S %p" if start.second or end.second else "%I:%M %p"
    return f"{start:%a %b} {start.day}, {start.strftime(clock).lstrip('0')}–{end.strftime(clock).lstrip('0')}"


async def _propose_booking(ctx: TurnContext, slot: Slot, purpose: str) -> HandlerResult:
    from hearth_nb.calendar_write import nb_calendar_write_enabled
    from hearth_nb.tools.calendar_write import CreateEventTool
    from hearth_nb.tools.registry import wrap_tool

    if not nb_calendar_write_enabled():
        return HandlerResult(reply="Calendar writing is disabled. I couldn't propose a booking.")
    if ctx.approval_gate is None:
        return HandlerResult(reply="I can't save a calendar approval right now. I did not change your calendar.")
    start, end = slot
    title = purpose[:1].upper() + purpose[1:] if purpose else "Calendar hold"
    # The read route does not offer create_event to the model. Use the same gated
    # tool directly, with the proposed slot and no attendee or invite arguments.
    tool = wrap_tool(CreateEventTool(), gate=ctx.approval_gate, chat_id=ctx.chat_id)
    proposal = await request_calendar_write(
        ctx, tool, {"title": title, "start": start.isoformat(), "end": end.isoformat()},
    )
    proposal.tools_invoked = ["list_calendar_events", tool.name]
    return proposal


async def _check_availability(
    ctx: TurnContext, request: AvailabilityRequest, *, book: bool = False,
) -> HandlerResult:
    from hearth_nb.document_memory import document_memory_store

    minutes = request.minimum_minutes
    if not 1 <= minutes <= 24 * 60:
        return HandlerResult(reply="How long do you need? Give me a duration between 1 minute and 24 hours.")
    preference = document_memory_store(ctx.settings.data_dir).get_preference("working_hours")
    now = datetime.now(ZoneInfo(default_user_timezone()))
    try:
        windows = availability_windows(
            request, working_hours(preference.value if preference else ""), now, require_date=book,
        )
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
    if book:
        if (slot := first_bookable_slot(slots, minutes, reference=now)) is None:
            return HandlerResult(reply=f"{no_slots} What other time should I check?")
        return await _propose_booking(ctx, slot, request.purpose)
    listing = "Free windows" + (f" for {minutes} minutes or more" if request.minutes else "")
    listing += ":\n" + "\n".join(f"• {_format_slot(slot)}" for slot in slots[:12])
    if len(slots) > 12:
        listing += f"\nShowing the first 12 of {len(slots)} windows."
    return HandlerResult(reply=listing)


class CalendarReadEarlyHandler:
    name = "calendar_read_early"

    def match(self, ctx: TurnContext) -> bool:
        if travel_question(ctx.user_text):
            return True
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return availability_request(ctx.user_text) is not None or (
            nb_calendar_read_enabled() and user_message_whats_on_calendar(ctx.user_text)
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        if travel_question(ctx.user_text):
            return HandlerResult(reply=travel_answer(ctx), remember_history=False, run_finalize_reply=True)
        if (booking := booking_availability_request(ctx.user_text)) is not None:
            return await _check_availability(ctx, booking, book=True)
        if (request := availability_request(ctx.user_text)) is not None:
            return await _check_availability(ctx, request)
        query = parse_calendar_query(ctx.user_text, tz_name=default_user_timezone())
        if not query.resolved:
            return HandlerResult(reply=CALENDAR_DAY_UNRESOLVED_MSG, run_finalize_reply=True)
        result = list_events_for_query(query)
        reply = redact_reply(format_calendar_reply(query, result))
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("list_calendar_events", text_len=len(reply))
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )
