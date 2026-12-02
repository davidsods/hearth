"""Validation helpers for save_preference tool calls."""

from __future__ import annotations


def preference_value_in_user_message(value: str, user_text: str) -> bool:
    """True when value appears in the user's current message (no invented values)."""
    cleaned = (value or "").strip().lower()
    if not cleaned:
        return False
    lowered = user_text.lower()
    if cleaned in lowered:
        return True
    compact_val = cleaned.replace(" ", "").replace("_", "")
    compact_user = lowered.replace(" ", "").replace("_", "")
    return compact_val in compact_user