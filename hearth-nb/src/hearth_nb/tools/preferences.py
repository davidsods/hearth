"""save_preference and list_preferences (SQLite durable prefs)."""

from __future__ import annotations

from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.memory_store import (
    PreferenceMemoryStore,
    preference_memory_store,
    turn_preference_memory,
)
from hearth_nb.preference_save import save_preference_tool_result
from hearth_nb.reminders.runtime import get_reminder_turn_context


def _memory() -> PreferenceMemoryStore:
    bound = turn_preference_memory()
    if bound is not None:
        return bound
    from hearth_nb.app import load_settings

    return preference_memory_store(load_settings())


def _user_turn_text() -> str:
    ctx = get_reminder_turn_context()
    return ctx.user_turn_text if ctx is not None else ""


class SavePreferenceTool(Tool):
    @property
    def name(self) -> str:
        return "save_preference"

    @property
    def description(self) -> str:
        return "Save a durable user preference that should survive restarts."

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "key": {"type": "string", "description": "Short preference name."},
                "value": {"type": "string", "description": "Value to remember."},
            },
            "required": ["key", "value"],
        }

    async def execute(self, key: str, value: str) -> ToolResult:
        body = save_preference_tool_result(
            _memory(),
            key=key,
            value=value,
            source="agent",
            user_turn_text=_user_turn_text() or None,
        )
        return ToolResult(body)


class ListPreferencesTool(Tool):
    @property
    def name(self) -> str:
        return "list_preferences"

    @property
    def description(self) -> str:
        return "List all durable preferences currently stored for this user."

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self) -> ToolResult:
        prefs = _memory().list_preferences()
        if not prefs:
            return ToolResult("No preferences stored yet.")
        return ToolResult("\n".join(f"{p.key}: {p.value}" for p in prefs))


def preference_tools() -> list[Tool]:
    return [SavePreferenceTool(), ListPreferencesTool()]