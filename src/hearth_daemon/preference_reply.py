"""Detect preference-save claims and deterministic remember-turn replies."""

from __future__ import annotations

import re
from typing import Any

from hearth_daemon.turn_policy import (
    user_message_preference_incomplete,
    user_message_requests_preference_save,
)

_ASK_PREFERENCE_VALUE = "What value should I save for that preference?"


def incomplete_preference_reply() -> str:
    """Deterministic reply when a remember request has no value."""
    return _ASK_PREFERENCE_VALUE

_NO_SAVE_HONEST = (
    "I didn't save that yet — tell me clearly what to remember, "
    "or I'll call save_preference once I have a key and value."
)

_FALSE_SAVE_MARKERS = (
    "i'll remember",
    "ill remember",
    "i will remember",
    "saved as a preference",
    "saved your preference",
    "preference was saved",
    "i've saved",
    "i have saved",
    "got it — i'll remember",
    "got it - i'll remember",
    "i'll keep that in mind",
    "saved that preference",
    "remember that for you",
)

_FIXTURE_ECHO_MARKER = re.compile(r"hearth-(?:e2e|eval)-ok\d*", re.IGNORECASE)


def reply_claims_preference_saved(reply: str) -> bool:
    lowered = reply.lower()
    return any(marker in lowered for marker in _FALSE_SAVE_MARKERS)


def reply_echoes_fixture_markers(reply: str) -> bool:
    return bool(_FIXTURE_ECHO_MARKER.search(reply))


def format_preference_saved_reply(key: str, value: str) -> str:
    label = key.replace("_", " ")
    return f"Saved your preference: {label} is {value}."


def format_preference_recall_reply(key: str, value: str) -> str:
    """Deterministic answer for a stored preference (HEA-66 / HEA-81)."""
    label = key.replace("_", " ")
    return f"Your {label} is {value}."


def format_preferences_list_reply(prefs: list[Any]) -> str:
    """Deterministic "what do you remember about me?" answer (HEA-83).

    Reads whatever ``list_preferences`` returned. An empty store is an honest
    "nothing saved", never a guessed biography. Listing does not write.
    """
    if not prefs:
        return "I don't have anything saved about you yet."
    lines = []
    for pref in prefs:
        key = str(getattr(pref, "key", "") or "").replace("_", " ")
        value = str(getattr(pref, "value", "") or "")
        if key and value:
            lines.append(f"- {key} is {value}")
    if not lines:
        return "I don't have anything saved about you yet."
    return "Here's what I have saved about you:\n" + "\n".join(lines)


def finalize_preference_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    pattern_saved: tuple[str, str] | None,
    tool_saved: tuple[str, str] | None,
    save_preference_succeeded: bool,
) -> str:
    """Replace model prose for remember-intent turns (poisoned history safe)."""
    if user_message_preference_incomplete(user_text):
        return _ASK_PREFERENCE_VALUE
    if pattern_saved is not None:
        return format_preference_saved_reply(*pattern_saved)
    if tool_saved is not None:
        return format_preference_saved_reply(*tool_saved)
    if not user_message_requests_preference_save(user_text):
        return model_reply
    if save_preference_succeeded:
        return model_reply
    if reply_echoes_fixture_markers(model_reply) or reply_claims_preference_saved(model_reply):
        return _NO_SAVE_HONEST
    return sanitize_preference_reply(
        user_text,
        model_reply,
        save_preference_succeeded=False,
        pattern_preference_saved=False,
    )


def sanitize_preference_reply(
    user_text: str,
    reply: str,
    *,
    save_preference_succeeded: bool,
    pattern_preference_saved: bool,
) -> str:
    """Replace false save claims when nothing was persisted this turn."""
    if not user_message_requests_preference_save(user_text):
        return reply
    if pattern_preference_saved or save_preference_succeeded:
        return reply
    if user_message_preference_incomplete(user_text):
        if reply_claims_preference_saved(reply):
            return _ASK_PREFERENCE_VALUE
        return reply
    if reply_claims_preference_saved(reply):
        return _NO_SAVE_HONEST
    return reply