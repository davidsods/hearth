"""Preference reply helpers (subset ported for action_verify and eval capture)."""

from __future__ import annotations

import re

from hearth_nb.turn_policy import user_message_preference_incomplete

# Narrow patterns aligned with hearth_daemon.session (no model call required).
_PREF_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(
            r"^\s*(?:please\s+)?remember(?:\s+that)?\s+i\s+prefer\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "preference",
    ),
    (
        re.compile(
            r"^\s*(?:please\s+)?remember(?:\s+that)?\s+my\s+(.+?)\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "keyed",
    ),
    (
        re.compile(
            r"^\s*my\s+preferred\s+name\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "preferred_name",
    ),
]


def maybe_extract_preference(text: str) -> tuple[str, str] | None:
    """Return (key, value) if the user message clearly states a durable preference."""
    if user_message_preference_incomplete(text):
        return None
    stripped = text.strip()
    for pattern, kind in _PREF_PATTERNS:
        match = pattern.match(stripped)
        if not match:
            continue
        if kind == "preference":
            value = match.group(1).strip().rstrip(".")
            if not value:
                continue
            return "preference", value
        if kind == "keyed":
            key = match.group(1).strip().lower().replace(" ", "_")
            value = match.group(2).strip().rstrip(".")
            if not value:
                continue
            return key, value
        if kind == "preferred_name":
            value = match.group(1).strip().rstrip(".")
            if not value:
                continue
            return "preferred_name", value
    return None


_ASK_PREFERENCE_VALUE = "What value should I save for that preference?"


def incomplete_preference_reply() -> str:
    """Same sentence the old engine returns when a remember request has no value."""
    return _ASK_PREFERENCE_VALUE


def format_preference_saved_reply(key: str, value: str) -> str:
    label = key.replace("_", " ")
    return f"Saved your preference: {label} is {value}."