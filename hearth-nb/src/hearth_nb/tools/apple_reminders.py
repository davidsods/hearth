"""Approval-gated Apple Reminders write tool (HEA-256)."""

from __future__ import annotations

from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.apple_reminders import (
    AppleReminderClarify,
    ResolvedAppleReminder,
    build_tool_payload,
    execute_apple_reminders_add,
    format_confirm_summary,
    nb_apple_reminders_enabled,
    prepare_apple_reminder_from_user_text,
)

_OFF = "Apple Reminders are disabled (HEARTH_NB_APPLE_REMINDERS_ENABLED=false)."


class AppleRemindersAddTool(Tool):
    @property
    def name(self) -> str:
        return "apple_reminders_add"

    @property
    def description(self) -> str:
        return (
            "Add a reminder to the macOS Reminders app after explicit user confirmation. "
            "Does not write until the user approves."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "title": {"type": "string"},
                "due_at_iso": {"type": "string"},
                "due_phrase": {"type": "string"},
                "list": {"type": "string"},
                "list_calendar_id": {"type": "string"},
            },
            "required": ["title", "list_calendar_id"],
            "additionalProperties": False,
        }

    async def execute(
        self,
        title: str = "",
        due_at_iso: str = "",
        due_phrase: str = "",
        list: str = "",
        list_calendar_id: str = "",
        **kwargs: Any,
    ) -> ToolResult:
        if not nb_apple_reminders_enabled():
            return ToolResult(_OFF)
        aid = str(kwargs.get("action_id") or kwargs.get("_hearth_approval_id") or "")
        body = execute_apple_reminders_add(
            {
                "title": title,
                "due_at_iso": due_at_iso,
                "due_phrase": due_phrase,
                "list": list,
                "list_calendar_id": list_calendar_id,
                "action_id": aid,
            },
            approval_id=aid,
        )
        return ToolResult(body)


def apple_reminders_tools() -> list[Tool]:
    if not nb_apple_reminders_enabled():
        return []
    return [AppleRemindersAddTool()]


def approval_summary_for_apple_reminder(kwargs: dict[str, Any]) -> str:
    return format_confirm_summary(
        title=str(kwargs.get("title") or ""),
        due_phrase=str(kwargs.get("due_phrase") or "no due date"),
        list_name=str(kwargs.get("list") or ""),
        approval_id=str(kwargs.get("action_id") or "") or None,
    )


def prepare_apple_reminder_tool_from_user_text(user_text: str) -> str | dict[str, Any]:
    prepared = prepare_apple_reminder_from_user_text(user_text)
    if isinstance(prepared, str):
        return prepared
    if isinstance(prepared, ResolvedAppleReminder):
        return build_tool_payload(prepared)
    return "I couldn't prepare that reminder."