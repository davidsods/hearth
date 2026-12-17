"""Preference reply helpers (subset ported for action_verify and eval capture)."""

from __future__ import annotations

import re

from hearth_nb.turn_policy import (
    user_message_preference_incomplete,
    user_message_requests_preference_save,
)

_ASK_PREFERENCE_VALUE = "What value should I save for that preference?"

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
    (
        re.compile(
            r"^\s*my\s+(favorite\s+.+?)\s+is\s+(.+?)\s*$",
            re.IGNORECASE,
        ),
        "keyed",
    ),
]


_SAVE_UNITS = re.compile(
    r"(?i)^\s*(?:please\s+)?save\s+my\s+preference\s*:\s*(metric|imperial)\s+units\s*[.!]?\s*$"
)
_REMEMBER_FROM_FILE = re.compile(
    r"(?i)^\s*(?:please\s+)?(?:remember|save)\s+my\s+([a-z]+)\s+from\s+"
    r"(?:this|the|that)\s+(?:file|document|pdf|attachment)\s*[.!]?\s*$"
)


def extract_document_preference(text: str, document_text: str | None) -> tuple[str, str] | None:
    """(key, value) for "remember my X from this file" with one "Preferred X: value" line."""
    asked = _REMEMBER_FROM_FILE.match(text or "")
    if asked is None:
        return None
    subject = asked.group(1).lower()
    values = set(
        re.findall(
            rf"(?im)^[ \t]*preferred[ \t]+{subject}[ \t]*:[ \t]*"
            r"([a-z0-9][a-z0-9 _-]{0,39}?)[ \t]*\.?[ \t]*$",
            document_text or "",
        )
    )
    return (subject, values.pop()) if len(values) == 1 else None


def maybe_extract_preference(text: str) -> tuple[str, str] | None:
    """Return (key, value) if the user message clearly states a durable preference."""
    if user_message_preference_incomplete(text):
        return None
    stripped = text.strip()
    units = _SAVE_UNITS.match(stripped)
    if units:
        return "units", units.group(1).lower()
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


def format_preference_saved_reply(key: str, value: str) -> str:
    label = key.replace("_", " ")
    return f"Saved your preference: {label} is {value}."


def format_preference_recall_reply(key: str, value: str) -> str:
    """Deterministic answer for a stored preference (aligned with hearth_daemon)."""
    label = key.replace("_", " ")
    return f"Your {label} is {value}."


def incomplete_preference_reply() -> str:
    return _ASK_PREFERENCE_VALUE


def finalize_preference_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    pattern_saved: tuple[str, str] | None,
    save_preference_succeeded: bool,
) -> str:
    """Replace model prose for remember-intent turns (poisoned history safe)."""
    if user_message_preference_incomplete(user_text):
        return _ASK_PREFERENCE_VALUE
    if pattern_saved is not None:
        return format_preference_saved_reply(*pattern_saved)
    if not user_message_requests_preference_save(user_text):
        return model_reply
    if save_preference_succeeded:
        return model_reply
    return model_reply