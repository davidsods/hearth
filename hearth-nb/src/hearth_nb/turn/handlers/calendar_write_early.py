"""Deterministic calendar create requests (HEA-97).

"Book haircut Saturday 11am" parses to one event, so Hearth calls the gated
create_event itself and relays the approval question. Small models often skip
the tool and claim the booking. An ambiguous clock time gets one question.
Moves, multi-part requests and other unresolved requests still go to the model.
"""

from __future__ import annotations

import re

from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_BLOCKED = re.compile(
    r"\b(?:and\s+then|and\s+also|then\s+also|also|remind(?:er)?|e-?mail|mail|text|message|"
    r"invite|every|daily|weekly|monthly|each)\b",
    re.IGNORECASE,
)

# "to my Hearth Test calendar" names the calendar; it must reach create_event so
# the write lands there (unknown names make the tool ask), never the default.
_NAMED_CALENDAR = re.compile(
    r"\s*\b(?:to|on|in|into)\s+(?:my|the)\s+(?P<name>[\w'&.\- ]{1,40}?)\s+calendar\b",
    re.IGNORECASE,
)
_CALLED = re.compile(
    r"^(?:an?\s+|the\s+)?(?:new\s+)?(?:event|appointment|meeting|entry)?\s*(?:called|named|titled)\s+",
    re.IGNORECASE,
)


def parse_calendar_create_request(text: str, *, tz_name: str) -> dict | str | None:
    """Return create_event arguments, a clock clarification, or ``None`` to fall through."""
    from hearth_nb.calendar_write import (
        CalendarWriteAmbiguousTime,
        CalendarWriteClarify,
        CalendarWriteValidationError,
        parse_schedule_phrase,
    )
    from hearth_nb.calendar_write_routing import (
        user_message_requests_calendar_create,
        user_message_requests_calendar_move,
    )

    if not text or _BLOCKED.search(text):
        return None
    if not user_message_requests_calendar_create(text) or user_message_requests_calendar_move(text):
        return None
    calendar: str | None = None
    if (named := _NAMED_CALENDAR.search(text)) is not None:
        calendar = named.group("name").strip()
        text = (text[: named.start()] + text[named.end() :]).strip()
    try:
        parsed = parse_schedule_phrase(text, tz_name=tz_name)
    except CalendarWriteAmbiguousTime as exc:
        for clause in re.split(r"\s+and\s+", text, flags=re.I)[1:]:
            if user_message_requests_calendar_create(clause) or user_message_requests_calendar_move(clause):
                return None
        return exc.question
    except (CalendarWriteClarify, CalendarWriteValidationError):
        return None
    title = _CALLED.sub("", parsed.title).strip() or parsed.title
    if title == "Event":
        return None
    args: dict = {
        "title": title,
        "start": parsed.start.isoformat(),
        "end": parsed.end.isoformat(),
    }
    if calendar:
        args["calendar"] = calendar
    if parsed.location:
        args["location"] = parsed.location
    return args


def _approval_user_reply(content: str) -> str:
    marker = "Tell the user: "
    if marker in content:
        return content.split(marker, 1)[-1].strip()
    return content.strip()


class CalendarWriteEarlyHandler:
    name = "calendar_write_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.calendar_write import nb_calendar_write_enabled
        from hearth_nb.intent_router import TurnIntent
        from hearth_nb.reminders.runtime import default_user_timezone

        if not nb_calendar_write_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        if getattr(ctx.turn_route, "turn_intent", None) != TurnIntent.CALENDAR_WRITE:
            return False
        if ctx.registry is None or ctx.registry.get("create_event") is None:
            return False
        return parse_calendar_create_request(ctx.user_text, tz_name=default_user_timezone()) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.action_verify import classify_tool_result
        from hearth_nb.reminders.runtime import default_user_timezone

        request = parse_calendar_create_request(ctx.user_text, tz_name=default_user_timezone())
        tool = ctx.registry.get("create_event") if ctx.registry is not None else None
        if request is None or tool is None:
            return None
        if isinstance(request, str):
            return HandlerResult(reply=request)
        content = str(await tool.execute(**request))
        ctx.state.tool_results.append(
            classify_tool_result("create_event", content, source="deterministic_calendar")
        )
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("create_event", result=content)
        reply = _approval_user_reply(content) if "APPROVAL_REQUIRED" in content else content
        return HandlerResult(reply=reply, run_finalize_reply=True, tools_invoked=["create_event"])
