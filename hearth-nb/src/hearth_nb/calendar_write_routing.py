"""Route calendar create/move requests to create_event/update_event (HEA-97).

Deterministic phrase detection only; the tools still validate fields and ask
for an explicit yes before writing.
"""

from __future__ import annotations

import re

from hearth_nb.calendar_read import (
    _RE_CLOCK_AT,
    _RE_CLOCK_BARE,
    _RE_NAMED_MONTH_DAY,
    _RE_NEXT_WEEK,
    _RE_SLASH_DATE,
    _RE_THE_ORDINAL,
    _WD,
    _prepare_calendar_text,
)

CREATE_EVENT_TOOL_NAME = "create_event"
UPDATE_EVENT_TOOL_NAME = "update_event"
CALENDAR_WRITE_TOOL_NAMES = frozenset({CREATE_EVENT_TOOL_NAME, UPDATE_EVENT_TOOL_NAME})

_LEAD = (
    r"^\s*(?:(?:ok(?:ay)?|hey|hi|so|hearth)[,!\s]+)*"
    r"(?:please\s+)?"
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|"
    r"i\s+(?:want|need|would\s+like)\s+(?:you\s+)?to\s+|i'd\s+like\s+(?:you\s+)?to\s+|"
    r"let's\s+|help\s+me\s+)?"
    r"(?:please\s+)?"
)
_CREATE = re.compile(_LEAD + r"(?:put|add|schedule|book|set\s+up|create|pencil\s+in|block(?:\s+off)?)\b", re.I)
_MAKE = re.compile(_LEAD + r"make\b", re.I)
_MOVE = re.compile(_LEAD + r"(?:move|reschedule|push|shift|bump|change)\b", re.I)

_CALENDAR_NOUN = re.compile(r"\b(?:calendar|calender|cal)\b", re.I)
_EVENT_NOUN = re.compile(
    r"\b(?:event|appointment|appt|meeting|calendar|1:1|one[- ]on[- ]one|sync|standup|call)\b",
    re.I,
)
# Other features own these turns even when a time is present.
_OTHER_FEATURE = re.compile(
    r"\b(?:remind(?:er|ers)?|alarm|timer|briefing|digest|note|notes|preference|email|e-mail|"
    r"text|message|contact|shortcut|file|files|folder)\b",
    re.I,
)
_LIST_WORD = re.compile(r"\blist\b", re.I)
_DAY_WORD = re.compile(r"\b(?:today|tonight|tomorrow|noon|midnight)\b", re.I)
_WEEKDAY = re.compile(r"\b(?:" + "|".join(sorted(_WD, key=len, reverse=True)) + r")\b", re.I)
# "move it to 4", "push it to 10:30": bare hour after "to" only counts on moves.
_MOVE_TO_HOUR = re.compile(r"\bto\s+\d{1,2}(?::\d{2})?\b", re.I)


def _has_when(text: str) -> bool:
    return bool(
        _RE_CLOCK_AT.search(text)
        or _RE_CLOCK_BARE.search(text)
        or _DAY_WORD.search(text)
        or _WEEKDAY.search(text)
        or _RE_NEXT_WEEK.search(text)
        or _RE_NAMED_MONTH_DAY.search(text)
        or _RE_SLASH_DATE.search(text)
        or _RE_THE_ORDINAL.search(text)
    )


def _owned_elsewhere(text: str) -> bool:
    if _OTHER_FEATURE.search(text):
        return True
    return bool(_LIST_WORD.search(text)) and not _CALENDAR_NOUN.search(text)


def user_message_requests_calendar_move(text: str) -> bool:
    prepared = _prepare_calendar_text(text or "")
    if not _MOVE.search(prepared) or _owned_elsewhere(prepared):
        return False
    return _has_when(prepared) or bool(_MOVE_TO_HOUR.search(prepared))


def user_message_requests_calendar_create(text: str) -> bool:
    prepared = _prepare_calendar_text(text or "")
    if _owned_elsewhere(prepared):
        return False
    if _CREATE.search(prepared):
        # "Schedule a call with Sam" has no time yet; create_event asks for it.
        return (
            bool(_CALENDAR_NOUN.search(prepared))
            or _has_when(prepared)
            or bool(_EVENT_NOUN.search(prepared))
        )
    if _MAKE.search(prepared):
        return bool(_EVENT_NOUN.search(prepared)) and (
            _has_when(prepared) or bool(_CALENDAR_NOUN.search(prepared))
        )
    return False


def user_message_requests_calendar_write(text: str) -> bool:
    """True when the user asks to add or move a calendar event."""
    return user_message_requests_calendar_create(text) or user_message_requests_calendar_move(text)


def calendar_write_tool_allowlist(text: str) -> frozenset[str]:
    """Offer update_event for moves and create_event for new events."""
    if user_message_requests_calendar_move(text):
        return frozenset({UPDATE_EVENT_TOOL_NAME})
    return frozenset({CREATE_EVENT_TOOL_NAME})
