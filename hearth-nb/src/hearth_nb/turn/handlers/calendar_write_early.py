"""Send clear calendar creates and moves through the gated calendar tools."""

from __future__ import annotations

import re
from datetime import datetime, time

from hearth_nb.calendar_read import (
    _RE_NAMED_MONTH_DAY,
    _RE_NEXT_WEEK,
    _RE_SLASH_DATE,
    _RE_THE_ORDINAL,
    _WD,
    _prepare_calendar_text,
)
from hearth_nb.calendar_write_routing import (
    _MOVE,
    user_message_requests_calendar_create,
    user_message_requests_calendar_move,
)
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
_MOVE_DAY = "|".join((
    r"today|tomorrow|(?:next\s+|this\s+)?(?:" + "|".join(_WD) + r")",
    _RE_NEXT_WEEK.pattern,
    _RE_NAMED_MONTH_DAY.pattern,
    _RE_SLASH_DATE.pattern,
    _RE_THE_ORDINAL.pattern,
))
_MOVE_CLOCK = (
    r"(?P<meridiem_clock>(?:0?[1-9]|1[0-2])(?::[0-5][0-9])?\s*[ap]\.?m\.?)"
    r"|(?:[01]?[0-9]|2[0-3]):[0-5][0-9]|noon|midnight"
)
_MOVE_SOURCE = re.compile(
    rf"\s+(?:from|on)\s+(?P<day>{_MOVE_DAY})(?:\s+at\s+(?:{_MOVE_CLOCK}))?$",
    re.IGNORECASE,
)
_MOVE_REFERENCE_QUALIFIER = re.compile(
    rf"\b(?:from|on|at|before|after|around|between|during|tonight|yesterday|"
    rf"morning|afternoon|evening|(?:last|this|next)\s+(?:week|weekend|month)|{_MOVE_DAY}|{_MOVE_CLOCK})\b",
    re.IGNORECASE,
)
# The shared date and clock helpers search within a phrase. Require a complete
# destination first so unsupported time qualifiers fall through.
_MOVE_WHEN = re.compile(
    rf"(?:(?:on\s+)?(?P<day>{_MOVE_DAY})(?:\s+|$))?"
    rf"(?:(?:at\s+)?(?P<clock>{_MOVE_CLOCK}))?",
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


def _parse_move_request(text: str) -> tuple[str, str | None, str | None, time | None] | None:
    from hearth_nb.calendar_write import _parse_clock

    if _BLOCKED.search(text) or not user_message_requests_calendar_move(text):
        return None
    prepared = _prepare_calendar_text(text).lower()
    clauses = re.split(r"\s+(?:and|or|then)\s+|[;,\n]|[.?!]\s+", prepared)
    if any(
        user_message_requests_calendar_create(clause) or user_message_requests_calendar_move(clause)
        for clause in clauses[1:]
    ):
        return None

    prepared = " ".join(prepared.split())
    verb = _MOVE.match(prepared)
    if verb is None:
        return None
    reference, _, when = prepared[verb.end():].strip().rpartition(" to ")
    if len(clauses) > 1 and " to " in reference and user_message_requests_calendar_move(clauses[0]):
        return None
    timing = _MOVE_WHEN.fullmatch(when.rstrip(" .?!"))
    if not reference or timing is None or not (timing["day"] or timing["meridiem_clock"]):
        return None
    source = _MOVE_SOURCE.search(reference)
    if source is not None:
        reference = reference[:source.start()]
    if _MOVE_REFERENCE_QUALIFIER.search(reference):
        return None
    reference = _normalize_event_reference(reference)
    if not reference:
        return None
    clock = None
    if timing["clock"]:
        parsed_clock = _parse_clock(timing["clock"])
        clock = time(*parsed_clock) if parsed_clock else time.fromisoformat(timing["clock"].zfill(5))
    return reference, source["day"] if source else None, timing["day"], clock


def _normalize_event_reference(text: str) -> str:
    text = re.sub(r"\b(?:my|the|our)\b", "", text.lower()).strip(" \t\"'“”‘’.?!")
    text = re.sub(r"(?:^|\s)(?:event|appointment|meeting)(?:\s+(?:event|appointment|meeting))*$", "", text)
    return " ".join(text.split())


def _previous_assistant_reply(ctx: TurnContext) -> str:
    if ctx.history is not None and (messages := ctx.history.messages(10**12)):
        # A tool-derived reply can be fenced as user data. Never skip it to use an older reply.
        last = messages[-1]
        return last["content"] if last["role"] == "assistant" else ""
    return next((text for role, text in reversed(ctx.prior_messages or ()) if role == "assistant"), "")


def _reply_mentions_event(reply: str, title: str) -> bool:
    for prefix in ("Created calendar event ", "Updated calendar event ", "I'll schedule ", "I'll move "):
        if reply.startswith(prefix):
            return reply.startswith(prefix + repr(title))
    return re.search(rf"(?<!\w){re.escape(title)}(?!\w)", reply) is not None


def _resolve_move_request(
    ctx: TurnContext, request: tuple[str, str | None, str | None, time | None], *, tz_name: str
) -> dict | str | None:
    from hearth_nb.calendar_event_registry import list_stored_calendar_events
    from hearth_nb.calendar_write import _MSG_UNKNOWN_EVENT_ID, _default_tz, _format_when_range, _resolve_day_phrase

    reference, source_phrase, day_phrase, clock = request
    events = list_stored_calendar_events()
    pronoun = reference in {"it", "that", "this"}
    candidates = events if pronoun else [
        event for event in events if reference == _normalize_event_reference(event.title)
    ]
    if pronoun and (not candidates or (
        len(candidates) == 1 and not _reply_mentions_event(_previous_assistant_reply(ctx), candidates[0].title)
    )):
        return None
    if not candidates:
        if reference.split()[0] in {"it", "that", "this"} or any(
            (title := _normalize_event_reference(event.title))
            and re.search(rf"(?<!\w){re.escape(title)}(?!\w)", reference)
            for event in events
        ):
            return None
        return _MSG_UNKNOWN_EVENT_ID
    tz = _default_tz(tz_name)
    now = datetime.now(tz)
    if source_phrase and not (pronoun and len(candidates) > 1):
        source_day = _resolve_day_phrase(source_phrase, now.date())
        if source_day is None:
            return None
        candidates = [event for event in candidates if event.start.astimezone(tz).date() == source_day]
    if not candidates:
        return _MSG_UNKNOWN_EVENT_ID
    if len(candidates) > 1:
        options = [f"{event.title!r} ({_format_when_range(event.start, event.end)})" for event in candidates]
        return f"Which event should I move? {', '.join(options[:-1])} or {options[-1]}"
    event = candidates[0]
    start = event.start.astimezone(tz)
    day = _resolve_day_phrase(day_phrase, now.date()) if day_phrase else start.date()
    if day is None:
        return None
    destination = datetime.combine(day, clock or start.time(), tzinfo=tz)
    if destination.timestamp() < now.timestamp() and day_phrase:
        slash_date = _RE_SLASH_DATE.fullmatch(day_phrase)
        if _RE_NAMED_MONTH_DAY.fullmatch(day_phrase) or (slash_date and slash_date[3] is None):
            try:
                destination = destination.replace(year=destination.year + 1)
            except ValueError:
                return None
    if destination.timestamp() < now.timestamp():
        return None
    return {"event_id": event.event_id, "start": destination.isoformat()}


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
        if ctx.registry is None:
            return False
        if ctx.registry.get("update_event") is not None and _parse_move_request(ctx.user_text) is not None:
            return True
        return (
            ctx.registry.get("create_event") is not None
            and parse_calendar_create_request(ctx.user_text, tz_name=default_user_timezone()) is not None
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.action_verify import classify_tool_result
        from hearth_nb.reminders.runtime import default_user_timezone

        if ctx.registry is None:
            return None
        tz_name = default_user_timezone()
        if (move := _parse_move_request(ctx.user_text)) is not None:
            tool_name = "update_event"
            request = _resolve_move_request(ctx, move, tz_name=tz_name)
        else:
            tool_name = "create_event"
            request = parse_calendar_create_request(ctx.user_text, tz_name=tz_name)
        tool = ctx.registry.get(tool_name)
        if request is None or tool is None:
            return None
        if isinstance(request, str):
            return HandlerResult(reply=request)
        content = str(await tool.execute(**request))
        ctx.state.tool_results.append(
            classify_tool_result(tool_name, content, source="deterministic_calendar")
        )
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(tool_name, result=content)
        reply = _approval_user_reply(content) if "APPROVAL_REQUIRED" in content else content
        return HandlerResult(reply=reply, run_finalize_reply=True, tools_invoked=[tool_name])
