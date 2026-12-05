"""Validation helpers for save_preference tool calls (ported from hearth_daemon)."""

from __future__ import annotations

from hearth_nb.memory_store import PreferenceMemoryStore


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


def save_preference_tool_result(
    memory: PreferenceMemoryStore,
    *,
    key: str,
    value: str,
    source: str = "agent",
    user_turn_text: str | None = None,
) -> str:
    """Persist a preference or return a tool error string (never raises)."""
    cleaned_key = key.strip().lower().replace(" ", "_")
    if not cleaned_key:
        return (
            "TOOL_ERROR: preference key must not be empty. "
            "Do not claim the preference was saved."
        )
    if not (value or "").strip():
        return (
            "TOOL_ERROR: preference value must not be empty. "
            "Ask the user what to remember or skip save_preference. "
            "Do not claim the preference was saved."
        )
    if user_turn_text is not None and user_turn_text.strip():
        if not preference_value_in_user_message(value, user_turn_text):
            return (
                "TOOL_ERROR: preference value must appear in the user's message. "
                "Do not invent values. Do not claim the preference was saved."
            )
    try:
        fact = memory.set_preference(key, value, source=source)
    except ValueError as exc:
        return f"TOOL_ERROR: {exc} Do not claim the preference was saved."
    return f"Saved preference {fact.key}={fact.value}"