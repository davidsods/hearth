"""Detect preference-save claims and incomplete remember requests."""

from __future__ import annotations

import re

from hearth_daemon.turn_policy import (
    user_message_preference_incomplete,
    user_message_requests_preference_save,
)

_ASK_PREFERENCE_VALUE = "What value should I save for that preference?"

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


def reply_claims_preference_saved(reply: str) -> bool:
    lowered = reply.lower()
    return any(marker in lowered for marker in _FALSE_SAVE_MARKERS)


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