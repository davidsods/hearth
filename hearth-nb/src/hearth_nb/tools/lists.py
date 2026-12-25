"""Named list tools (HEA-106)."""

from __future__ import annotations

import re
from typing import Any, Callable, Coroutine

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.lists.deadlines import mask_list_quotes
from hearth_nb.lists.runtime import format_list_for_model, get_lists_store, list_deadlines_enabled, nb_lists_enabled
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.reply_sanitize import fold_typographic_apostrophes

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
        if self.name in {"remove_from_list", "clear_list"}:
            store = get_lists_store()
            with store._lock, store._c:
                store._c.execute("BEGIN IMMEDIATE")
                return ToolResult(await self._fn(**kw))
        return ToolResult(await self._fn(**kw))


def _cid() -> str:
    ctx = get_reminder_turn_context()
    return str(ctx.chat_id) if ctx else ""


_ITEM_SEPARATOR = re.compile(r",|\s+and\s+", re.IGNORECASE)


def _expand_item_phrase(text: str, *, syntax: str | None = None) -> list[str]:
    """Split items at visible separators, keeping the original text at each offset."""
    if syntax is None:
        syntax = mask_list_quotes(text) if list_deadlines_enabled() else text
    parts: list[str] = []
    start = 0
    for delimiter in _ITEM_SEPARATOR.finditer(syntax):
        parts.append(text[start:delimiter.start()].strip())
        start = delimiter.end()
    parts.append(text[start:].strip())
    return [part for part in parts if part]


def _items(kw: dict[str, Any], *, atomic_array: bool = False) -> list[str]:
    pieces: list[str] = []
    raw = kw.get("items")
    if isinstance(raw, list):
        for value in raw:
            if atomic_array:
                pieces.append(str(value).strip())
            else:
                pieces.extend(_expand_item_phrase(str(value)))
    item = kw.get("item")
    if isinstance(item, str):
        pieces.extend(_expand_item_phrase(item))
    seen: set[str] = set()
    out: list[str] = []
    for piece in pieces:
        key = piece.casefold()
        if piece and key not in seen:
            seen.add(key)
            out.append(piece)
    return out


def _sid() -> str | None:
    ctx = get_reminder_turn_context()
    return ctx.source_message_id if ctx else None


async def _add(list_name: str, **kw: Any) -> str:
    items = _items(kw, atomic_array=list_deadlines_enabled())
    if not items:
        return "TOOL_ERROR: No items to add."
    if list_deadlines_enabled():
        list_name = fold_typographic_apostrophes(list_name)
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
    snapshot = store.deletion_snapshot(cid, list_name, items)
    n, label = store.remove_items(chat_id=cid, list_name=list_name, items=items, commit=False)
    if n:
        from hearth_nb.action_journal import record_list_remove

        record_list_remove(
            chat_id=cid or "hearth-nb",
            list_name=list_name,
            items=[row["item_text"] for row in snapshot["rows"]],
            snapshot=snapshot,
            source_message_id=_sid(),
        )
    return f"Removed {n} item(s) from {label}." if n else f"No matching items removed from {label}."


async def _read(list_name: str, **_kw: Any) -> str:
    items, label = get_lists_store().items_for_list(chat_id=_cid(), list_name=list_name, show_details=True)
    return format_list_for_model(items, list_label=label)


async def _clear(list_name: str, **_kw: Any) -> str:
    cid = _cid()
    store = get_lists_store()
    snapshot = store.deletion_snapshot(cid, list_name)
    n, label = store.clear_list(chat_id=cid, list_name=list_name, commit=False)
    if n:
        from hearth_nb.action_journal import record_list_clear

        record_list_clear(
            chat_id=cid or "hearth-nb",
            list_name=list_name,
            list_label=label,
            items=[row["item_text"] for row in snapshot["rows"]],
            snapshot=snapshot,
            source_message_id=_sid(),
        )
    return f"{label} was already empty." if not n else f"Cleared {n} item(s) from {label}."


def named_list_tools() -> list[Tool]:
    base = {"type": "object", "properties": {"list_name": {"type": "string"}}, "required": ["list_name"]}
    ops = {**base, "properties": {**base["properties"], "items": {"type": "array", "items": {"type": "string"}}, "item": {"type": "string"}}}
    add_description = "Add item(s) to a named list."
    if list_deadlines_enabled():
        add_description += (
            " Use items with one string per distinct item. Keep quoted text including its original"
            " quotation marks, commas, 'and' and deadline words together in one string."
            " Apostrophes in possessives and abbreviated years are ordinary text."
        )
    return [
        _T("add_to_list", add_description, ops, _add),
        _T("remove_from_list", "Remove item(s) from a named list.", ops, _remove),
        _T("read_list", "Read a named list.", base, _read),
        _T("clear_list", "Clear all items from a named list (needs approval).", base, _clear),
    ]
