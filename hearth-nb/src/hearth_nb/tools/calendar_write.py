"""Approval-gated calendar create/move tools (HEA-97)."""

from __future__ import annotations

from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.calendar_write import (
    CalendarWriteClarify,
    CalendarWriteValidationError,
    execute_create_event,
    execute_update_event,
    nb_calendar_write_enabled,
    validate_create_request,
    validate_update_request,
    _approval_id_from_kwargs,
)
from hearth_nb.reminders.runtime import default_user_timezone

_OFF = "Calendar write is disabled (HEARTH_NB_CALENDAR_WRITE_ENABLED=false)."

_SCHEMA_END_FIELDS = {
    "end": {"type": "string", "description": "End time ISO-8601 in the user's time zone."},
    "duration_minutes": {
        "type": "integer",
        "description": "Length in minutes when end is omitted (default 60).",
        "minimum": 1,
    },
}


def _tz_name() -> str:
    return default_user_timezone()


class CreateEventTool(Tool):
    @property
    def name(self) -> str:
        return "create_event"

    @property
    def description(self) -> str:
        return (
            "Create a calendar event. Call it as soon as the user asks to add, book or "
            "schedule something; Hearth then asks the user to confirm and writes nothing "
            "until they say yes, so do not ask for confirmation yourself first. "
            "Provide title, start, and end or duration_minutes. Optional calendar name and location."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "start": {"type": "string", "description": "Start time ISO-8601."},
                **_SCHEMA_END_FIELDS,
                "calendar": {"type": "string"},
                "location": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["title", "start"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        title: str = "",
        start: str = "",
        end: str = "",
        duration_minutes: int | None = None,
        calendar: str | None = None,
        location: str | None = None,
        notes: str | None = None,
        **kwargs: Any,
    ) -> ToolResult:
        if not nb_calendar_write_enabled():
            return ToolResult(_OFF)
        try:
            req = validate_create_request(
                title=title,
                start=start,
                end=end,
                duration_minutes=duration_minutes,
                calendar=calendar,
                location=location,
                notes=notes,
                tz_name=_tz_name(),
            )
        except CalendarWriteClarify as exc:
            return ToolResult(exc.question)
        except CalendarWriteValidationError as exc:
            return ToolResult(exc.user_message)
        body = execute_create_event(
            req,
            approval_id=_approval_id_from_kwargs(kwargs),
            chat_id=str(kwargs.get("_hearth_chat_id") or ""),
        )
        return ToolResult(body)


class UpdateEventTool(Tool):
    @property
    def name(self) -> str:
        return "update_event"

    @property
    def description(self) -> str:
        return (
            "Move or update an existing calendar event. Call it as soon as the user asks; "
            "Hearth then asks the user to confirm and writes nothing until they say yes, so do "
            "not ask for confirmation yourself first. Requires event_id from a prior create."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "event_id": {"type": "string"},
                "title": {"type": "string"},
                "start": {"type": "string"},
                **_SCHEMA_END_FIELDS,
                "calendar": {"type": "string"},
                "location": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["event_id", "start"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        event_id: str = "",
        title: str | None = None,
        start: str | None = None,
        end: str | None = None,
        duration_minutes: int | None = None,
        calendar: str | None = None,
        location: str | None = None,
        notes: str | None = None,
        **kwargs: Any,
    ) -> ToolResult:
        if not nb_calendar_write_enabled():
            return ToolResult(_OFF)
        try:
            eid, req = validate_update_request(
                event_id=event_id,
                title=title,
                start=start,
                end=end,
                duration_minutes=duration_minutes,
                calendar=calendar,
                location=location,
                notes=notes,
                tz_name=_tz_name(),
            )
        except CalendarWriteClarify as exc:
            return ToolResult(exc.question)
        except CalendarWriteValidationError as exc:
            return ToolResult(exc.user_message)
        body = execute_update_event(
            eid,
            req,
            approval_id=_approval_id_from_kwargs(kwargs),
            chat_id=str(kwargs.get("_hearth_chat_id") or ""),
        )
        return ToolResult(body)


def calendar_write_tools() -> list[Tool]:
    return [CreateEventTool(), UpdateEventTool()]