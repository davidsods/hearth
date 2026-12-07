"""Named list tools (HEA-106)."""

from __future__ import annotations

import re
from typing import Any, Callable, Coroutine

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.lists.runtime import format_list_for_model, get_lists_store, nb_lists_enabled
from hearth_nb.reminders.runtime import get_reminder_turn_context

_OFF = "Lists are disabled (HEARTH_NB_LISTS_ENABLED=false)."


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
        if not nb_lists_enabled():
            return ToolResult(_OFF)
        return ToolResult(await self._fn(**kw))


def _cid() -> str:
    ctx = get_reminder_turn_context()
    return str(ctx.chat_id) if ctx else ""


_AND = re.compile(r"\s+and\s+", re.IGNORECASE)


def _expand_item_phrase(text: str) -> list[str]:
    parts: list[str] = []
    for chunk in text.split(","):
        for piece in _AND.split(chunk):
            s = piece.strip()
            if s:
                parts.append(s)
    return parts


def _items(kw: dict[str, Any]) -> list[str]:
    phrases: list[str] = []
    raw = kw.get("items")
    if isinstance(raw, list):
        phrases.extend(str(x) for x in raw)
    item = kw.get("item")
    if isinstance(item, str):
        phrases.append(item)
    seen: set[str] = set()
    out: list[str] = []
    for phrase in phrases:
        for piece in _expand_item_phrase(phrase):
            key = piece.casefold()
            if key not in seen:
                seen.add(key)
                out.append(piece)
    return out


async def _add(list_name: str, **kw: Any) -> str:
    items = _items(kw)
    if not items:
        return "TOOL_ERROR: No items to add."
    n, label = get_lists_store().add_items(chat_id=_cid(), list_name=list_name, items=items)
    return f"Added {n} item(s) to {label}." if n else f"Nothing new added to {label}."


async def _remove(list_name: str, **kw: Any) -> str:
    items = _items(kw)
    if not items:
        return "TOOL_ERROR: No items to remove."
    n, label = get_lists_store().remove_items(chat_id=_cid(), list_name=list_name, items=items)
    return f"Removed {n} item(s) from {label}." if n else f"No matching items removed from {label}."


async def _read(list_name: str, **_kw: Any) -> str:
    items, label = get_lists_store().items_for_list(chat_id=_cid(), list_name=list_name)
    return format_list_for_model(items, list_label=label)


async def _clear(list_name: str, **_kw: Any) -> str:
    n, label = get_lists_store().clear_list(chat_id=_cid(), list_name=list_name)
    return f"{label} was already empty." if not n else f"Cleared {n} item(s) from {label}."


def named_list_tools() -> list[Tool]:
    base = {"type": "object", "properties": {"list_name": {"type": "string"}}, "required": ["list_name"]}
    ops = {**base, "properties": {**base["properties"], "items": {"type": "array", "items": {"type": "string"}}, "item": {"type": "string"}}}
    return [
        _T("add_to_list", "Add item(s) to a named list.", ops, _add),
        _T("remove_from_list", "Remove item(s) from a named list.", ops, _remove),
        _T("read_list", "Read a named list.", base, _read),
        _T("clear_list", "Clear all items from a named list (needs approval).", base, _clear),
    ]