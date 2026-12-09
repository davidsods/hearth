"""Deterministic greeting replies for standalone hi/hello turns (roundtrip smoke)."""

from __future__ import annotations

import re

from hearth_nb.turn_policy import user_message_is_greeting_only

_THANKS = re.compile(r"^\s*(?:thanks|thank\s+you)\b", re.IGNORECASE)
_GOOD_PART = re.compile(r"good\s+(morning|afternoon|evening)", re.IGNORECASE)


def greeting_turn_reply(user_text: str) -> str | None:
    """Short natural greeting without calling the model; else ``None``."""
    stripped = user_text.strip()
    if not user_message_is_greeting_only(stripped):
        return None
    if _THANKS.match(stripped):
        return "You're welcome! Happy to help."
    good = _GOOD_PART.search(stripped)
    if good:
        part = good.group(1).lower()
        return f"Good {part}! How can I help?"
    low = stripped.lower().rstrip("!?. ")
    if low.startswith("hey"):
        return "Hey! How can I help?"
    if low.startswith("hi"):
        return "Hi! How can I help?"
    if low.startswith("hello"):
        return "Hello! How can I help?"
    return "Hi! How can I help?"