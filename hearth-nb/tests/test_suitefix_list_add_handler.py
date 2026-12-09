"""Deterministic simple list-add handler (SUITEFIX pr238-lists)."""

from __future__ import annotations

import pytest

from hearth_nb.turn.handlers.list_add import parse_simple_list_add
from hearth_nb.turn.registry import HANDLER_ORDER


@pytest.mark.parametrize(
    "text,name,items",
    [
        ("Add milk and eggs to my grocery list", "grocery", ["milk", "eggs"]),
        ("please add milk, eggs to the groceries list.", "groceries", ["milk", "eggs"]),
        ("add bananas to my shopping list", "shopping", ["bananas"]),
    ],
)
def test_parses_simple_add(text, name, items):
    assert parse_simple_list_add(text) == (name, items)


@pytest.mark.parametrize(
    "text",
    [
        "What's on my grocery list?",
        "add a meeting to my calendar",
        "don't add milk to my grocery list",
        "add milk to my grocery list and remind me tomorrow",
        "add call mom to do to my todo list",
        "hello",
    ],
)
def test_ignores_non_simple(text):
    assert parse_simple_list_add(text) is None


def test_handler_registered_before_agent_loop():
    assert HANDLER_ORDER.index("list_add_early") < HANDLER_ORDER.index("agent_loop")
