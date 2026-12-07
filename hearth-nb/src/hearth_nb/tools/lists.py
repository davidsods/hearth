"""Named list tools (HEA-106)."""

from __future__ import annotations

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


def _items(kw: dict[str, Any]) -> list[str]:
    raw = kw.get("items")
    if isinstance(raw, list):
        return [str(x) for x in raw if str(x).strip()]
    item = kw.get("item")
    return [str(item)] if isinstance(item, str) and item.strip() else []


def _sid() -> str | None:
    ctx = get_reminder_turn_context()
    return ctx.source_message_id if ctx else None


async def _add(list_name: str, **kw: Any) -> str:
    items = _items(kw)
    if not items:
        return "TOOL_ERROR: No items to add."
    cid = _cid()
    n, label = get_lists_store().add_items(chat_id=cid, list_name=list_name, items=items)
    if n:
        from hearth_nb.action_journal import record_list_add

        record_list_add(
            chat_id=cid or "hearth-nb",
            list_name=list_name,
            items=items,
            source_message_id=_sid(),
        )
    return f"Added {n} item(s) to {label}." if n else f"Nothing new added to {label}."


async def _remove(list_name: str, **kw: Any) -> str:
    items = _items(kw)
    if not items:
        return "TOOL_ERROR: No items to remove."
    cid = _cid()
    store = get_lists_store()
    removed_items: list[str] = []
    for raw in items:
        text = raw.strip()
        if not text:
            continue
        rows, _ = store.items_for_list(chat_id=cid, list_name=list_name)
        if any(x.lower() == text.lower() for x in rows):
            removed_items.append(text)
    n, label = store.remove_items(chat_id=cid, list_name=list_name, items=items)
    if n:
        from hearth_nb.action_journal import record_list_remove

        record_list_remove(
            chat_id=cid or "hearth-nb",
            list_name=list_name,
            items=removed_items or items,
            source_message_id=_sid(),
        )
    return f"Removed {n} item(s) from {label}." if n else f"No matching items removed from {label}."


async def _read(list_name: str, **_kw: Any) -> str:
    items, label = get_lists_store().items_for_list(chat_id=_cid(), list_name=list_name)
    return format_list_for_model(items, list_label=label)


async def _clear(list_name: str, **_kw: Any) -> str:
    cid = _cid()
    store = get_lists_store()
    snapshot, list_label = store.items_for_list(chat_id=cid, list_name=list_name)
    n, label = store.clear_list(chat_id=cid, list_name=list_name)
    if n:
        from hearth_nb.action_journal import record_list_clear

        record_list_clear(
            chat_id=cid or "hearth-nb",
            list_name=list_name,
            list_label=list_label,
            items=snapshot,
            source_message_id=_sid(),
        )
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