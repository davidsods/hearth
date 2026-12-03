"""Heuristics for when to confirm or refuse memory saves."""

from __future__ import annotations

import re

_JOKE_OR_HYPOTHETICAL = re.compile(
    r"(?i)\b("
    r"just kidding|joking|hypothetically|what if|imagine if|"
    r"my friend says|my friend thinks|someone said|"
    r"maybe i(?:'ll| will)|might go|thinking about"
    r")\b"
)

_SENSITIVE = re.compile(
    r"(?i)\b("
    r"allergic|allergy|diagnos|medication|prescription|"
    r"salary|income|debt|credit score|bank account|"
    r"ssn|social security|insurance id"
    r")\b"
)

_PASSWORD_OR_CARD = re.compile(
    r"(?i)\b("
    r"password\s*is|my password|pin\s*is|cvv|card number|"
    r"\b\d{4}[\s-]?\d{4}[\s-]?\d{4}[\s-]?\d{4}\b"
    r")\b"
)

_YES = re.compile(r"^\s*(yes|y|yeah|yep|sure|ok|okay)\s*[.!]?\s*$", re.IGNORECASE)
_NO = re.compile(r"^\s*(no|n|nope|nah|don't|do not)\s*[.!]?\s*$", re.IGNORECASE)


def is_affirmation(text: str) -> bool:
    return bool(_YES.match(text.strip()))


def is_denial(text: str) -> bool:
    return bool(_NO.match(text.strip()))


def must_refuse_memory_save(user_text: str) -> str | None:
    """Return a user-facing refusal reason, or None if save may proceed."""
    if _PASSWORD_OR_CARD.search(user_text):
        return "I can't store passwords or card numbers."
    return None


def memory_needs_confirmation(user_text: str, *, explicit_remember: bool) -> str | None:
    """
    Return confirmation reason (sensitive|uncertain) or None when auto-save is OK.

    Explicit \"remember that...\" skips uncertain check but not sensitive/password rules.
    """
    if _PASSWORD_OR_CARD.search(user_text):
        return None  # handled by refuse
    if _SENSITIVE.search(user_text) and not explicit_remember:
        return "sensitive"
    if not explicit_remember and _JOKE_OR_HYPOTHETICAL.search(user_text):
        return "uncertain"
    return None