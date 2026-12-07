"""Hermetic add_to_list / remove_from_list item vs items parsing."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.lists.runtime import reset_lists_store_for_tests
from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
from hearth_nb.tools.lists import named_list_tools


@pytest.fixture(autouse=True)
def _env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    reset_lists_store_for_tests()
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    set_reminder_turn_context(ReminderTurnContext(chat_id="7", user_turn_text="", source_message_id="m1"))
    yield
    reset_lists_store_for_tests()


def _tool(name: str):
    return next(t for t in named_list_tools() if t.name == name)


def test_add_item_only_and_natural_split() -> None:
    add = _tool("add_to_list")
    out = asyncio.run(add.execute(list_name="groceries", item="milk and eggs", items=[]))
    assert "TOOL_ERROR" not in str(out)
    assert "Added 2 item(s)" in str(out)
    read = asyncio.run(_tool("read_list").execute(list_name="groceries"))
    assert "milk" in str(read) and "eggs" in str(read)


def test_add_items_only() -> None:
    add = _tool("add_to_list")
    asyncio.run(add.execute(list_name="todo", items=["a", "b"], item=""))
    read = asyncio.run(_tool("read_list").execute(list_name="todo"))
    body = str(read)
    assert "a" in body and "b" in body


def test_add_item_and_items_merged_deduped() -> None:
    add = _tool("add_to_list")
    asyncio.run(add.execute(list_name="groceries", item="milk", items=["Milk", "bread"]))
    read = asyncio.run(_tool("read_list").execute(list_name="groceries"))
    body = str(read)
    assert body.lower().count("milk") == 1
    assert "bread" in body


def test_add_comma_and_phrase() -> None:
    add = _tool("add_to_list")
    asyncio.run(add.execute(list_name="groceries", item="milk, eggs and bread", items=[]))
    read = asyncio.run(_tool("read_list").execute(list_name="groceries"))
    body = str(read)
    for word in ("milk", "eggs", "bread"):
        assert word in body


def test_add_empty_is_error() -> None:
    add = _tool("add_to_list")
    err = asyncio.run(add.execute(list_name="groceries", items=[], item="   "))
    assert "TOOL_ERROR" in str(err) and "No items" in str(err)


def test_remove_item_only() -> None:
    add, remove = _tool("add_to_list"), _tool("remove_from_list")
    asyncio.run(add.execute(list_name="groceries", items=["milk", "eggs"]))
    asyncio.run(remove.execute(list_name="groceries", item="milk and eggs", items=[]))
    read = asyncio.run(_tool("read_list").execute(list_name="groceries"))
    body = str(read).lower()
    assert "milk" not in body and "eggs" not in body


def test_remove_empty_is_error() -> None:
    remove = _tool("remove_from_list")
    err = asyncio.run(remove.execute(list_name="groceries", items=[]))
    assert "TOOL_ERROR" in str(err)