"""Unit tests for deterministic greeting replies."""

from __future__ import annotations

import re

import pytest

from hearth_nb.greeting_turn import greeting_turn_reply
from hearth_nb.turn_policy import user_message_is_greeting_only


@pytest.mark.parametrize(
    "text",
    ["Hello", "hello!", "Hi", "hey", "Thanks!", "thank you.", "Good morning"],
)
def test_user_message_is_greeting_only(text: str) -> None:
    assert user_message_is_greeting_only(text)


@pytest.mark.parametrize(
    ("text", "needle"),
    [
        ("Hello", "Hello"),
        ("Hi", "Hi"),
        ("Hey", "Hey"),
    ],
)
def test_greeting_turn_reply_matches_roundtrip_pattern(text: str, needle: str) -> None:
    reply = greeting_turn_reply(text)
    assert reply is not None
    assert needle in reply
    assert re.search(r"(?i)\b(hi|hello|hey)\b", reply)


def test_greeting_turn_reply_good_evening() -> None:
    reply = greeting_turn_reply("Good evening")
    assert reply is not None
    assert "Good evening" in reply


def test_greeting_turn_reply_none_for_task() -> None:
    assert greeting_turn_reply("Hello, what is 17 * 23?") is None
    assert greeting_turn_reply("hi, what's the weather") is None
    assert greeting_turn_reply("hello can you remind me tomorrow") is None
    assert not user_message_is_greeting_only("hi, what's the weather")