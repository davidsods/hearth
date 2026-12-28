"""Owner-typed travel estimates for two local times or selected calendar boundaries."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from hearth_nb import calendar_read, connection_scopes
from hearth_nb.everyday import _localize
from hearth_nb.flags import flag_env_value
from hearth_nb.travel_fit import travel_fit, travel_margin

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext

_CUE = re.compile(r"\bcan I make it (?:(?:today|tomorrow) )?from [0-9]{1,2}:[0-9]{2} to ", re.I)
_CLOCK = r"([0-9]{1,2}:[0-9]{2})"
_QUESTION = re.compile(
    rf"(?:check my calendar (today|tomorrow)[:,] can I make it|can I make it (today|tomorrow)) "
    rf"from {_CLOCK} to {_CLOCK} with ([0-9]{{1,4}}) min(?:ute)?s? travel "
    r"and ([0-9]{1,4}) min(?:ute)?s? (?:buffer|to park|parking)[?.]?", re.I,
)
_FORMAT = ("Give the end and start in local 24-hour time, plus travel and buffer minutes. "
           "For example, ‘Can I make it today from 10:00 to 10:20 with 25 min travel and 10 min buffer?’")
_UNAVAILABLE = "I couldn't verify both appointments on your selected calendar."


def travel_question(text: str) -> bool:
    return bool(_CUE.search(text) and flag_env_value("HEARTH_NB_CALENDAR_FREE_TIME_ENABLED"))


def requests_calendar(text: str) -> bool:
    match = _QUESTION.fullmatch(text.strip())
    return bool(match and match[1])


def _today(zone: ZoneInfo) -> date:
    return datetime.now(zone).date()


def _boundary(instant: datetime, *, finish: bool) -> list[calendar_read.CalendarEvent] | None:
    # Query a one-second interval inside the indicated event, even across a DST change.
    point = instant.astimezone(UTC)
    start = point - timedelta(seconds=int(finish))
    query = calendar_read.CalendarQuery(start.astimezone(instant.tzinfo),
                                        (start + timedelta(seconds=1)).astimezone(instant.tzinfo),
                                        "that appointment", False)
    result = calendar_read.list_events_for_query(query, require_complete=True, include_google=False)
    if result.permission != "granted":
        return None
    return [event for event in result.events if event.busy and not event.all_day and not event.declined
            and (event.end_local if finish else event.start_local).astimezone(UTC) == point]


def travel_answer(ctx: TurnContext) -> str:
    from hearth_nb.settings import get_settings
    from hearth_nb.turn.prepare import _owner_typed_private_turn

    if (ctx.trace_channel != "telegram" or not ctx.prefetch_eligible or ctx.prior_messages
            or ctx.reply_target_text is not None or ctx.reply_target_message_id is not None
            or ctx.system_prompt is not None or ctx.model_user_text is not None
            or ctx.doc_view is not None or ctx.file_context is not None
            or not _owner_typed_private_turn(ctx.settings, ctx.trace_channel, ctx.chat_id,
                                             ctx.user_id, text_turn=True)):
        return "Please ask directly in your private owner chat."
    match = _QUESTION.fullmatch(ctx.user_text.strip())
    if not match:
        return _FORMAT
    calendar_day, supplied_day, finish, start, travel, buffer = match.groups()
    try:
        settings = get_settings()
        if "user_timezone" not in settings.model_fields_set or not settings.user_timezone.strip():
            return "Which time zone should I use? Set your local time zone first."
        zone = ZoneInfo(settings.user_timezone.strip())
        day = _today(zone) + timedelta(days=int((calendar_day or supplied_day).lower() == "tomorrow"))
        first, second = [_localize(datetime.combine(day, time(*map(int, value.split(":")))), zone)
                         for value in (finish, start)]
    except ZoneInfoNotFoundError:
        return "Which time zone should I use? Check your local time zone first."
    except ValueError:
        return _FORMAT
    if not isinstance(first, datetime) or not isinstance(second, datetime):
        return "That local clock time is ambiguous or does not exist. Please clarify the time and zone."
    if second <= first:
        return "Please give the two times in order on the same day."
    if supplied_day:
        return travel_margin(first, second, int(travel), int(buffer))

    if (ctx.settings.data_dir != settings.data_dir or not calendar_read.nb_calendar_read_enabled() or not connection_scopes.enabled()
            or ctx.turn_route.tool_allowlist != calendar_read.CALENDAR_READ_TOOL_NAMES
            or not ctx.registry.has("list_calendar_events")):
        return _UNAVAILABLE
    choice = connection_scopes.selection("calendar")
    if not isinstance(choice, dict) or not isinstance(choice.get("id"), str) or not choice["id"].strip():
        return _UNAVAILABLE
    if ctx.tracing_hook:
        ctx.tracing_hook.record_deterministic_tool("list_calendar_events")
    previous = _boundary(first, finish=True)
    if previous is None or not connection_scopes.enabled() or connection_scopes.selection("calendar") != choice:
        return _UNAVAILABLE
    clarify = "I need one busy appointment ending at the first time and one starting at the second. Check both times."
    if len(previous) != 1:
        return clarify
    following = _boundary(second, finish=False)
    if following is None or connection_scopes.selection("calendar") != choice:
        return _UNAVAILABLE
    if len(following) != 1:
        return clarify
    return travel_fit(previous[0], following[0], travel_minutes=int(travel), buffer_minutes=int(buffer))
