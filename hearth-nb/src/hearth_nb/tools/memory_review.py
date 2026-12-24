"""Memory review tools (HEA-429): list everything remembered, correct or forget one item."""

from __future__ import annotations

from typing import Any, Callable, Coroutine

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.memory_review import (
    collect_items,
    correct_item,
    forget_item,
    format_review,
    resolve,
)
from hearth_nb.notebook.flags import nb_notes_enabled

_OFF = "Memory review is disabled (HEARTH_NB_NOTES_ENABLED=false)."


class _T(Tool):
    def __init__(self, name: str, desc: str, schema: dict, fn: Callable[..., Coroutine[Any, Any, str]]):
        self._n, self._d, self._s, self._fn = name, desc, schema, fn

    @property
    def name(self) -> str:
        return self._n

    @property
    def description(self) -> str:
        return self._d

    @property
    def parameters(self) -> dict:
        return self._s

    async def execute(self, **kw: Any) -> ToolResult:
        return ToolResult(_OFF if not nb_notes_enabled() else await self._fn(**kw))


async def _review(**_: Any) -> str:
    return format_review(collect_items())


async def _forget(item: str = "", **_: Any) -> str:
    target, reply = resolve(collect_items(), item)
    return reply if target is None else forget_item(target)


async def _correct(item: str = "", new_value: str = "", field: str | None = None, **_: Any) -> str:
    target, reply = resolve(collect_items(), item)
    return reply if target is None else correct_item(target, new_value, field)


def memory_review_tools() -> list[Tool]:
    none = {"type": "object", "properties": {}, "required": []}
    one = {
        "type": "object",
        "properties": {"item": {"type": "string", "description": "Number from the memory list, or a name."}},
        "required": ["item"],
    }
    fix = {
        "type": "object",
        "properties": {
            "item": {"type": "string", "description": "Number from the memory list, or a name."},
            "new_value": {"type": "string"},
            "field": {"type": "string", "description": "For a person: relationship, how_you_know or preferences."},
        },
        "required": ["item", "new_value"],
    }
    return [
        _T("review_memory", "Show everything remembered about the user as one numbered list.", none, _review),
        _T("forget_memory", "Forget one remembered item by number or name (requires approval).", one, _forget),
        _T("correct_memory", "Change one remembered item by number or name (requires approval).", fix, _correct),
    ]
