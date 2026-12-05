"""Ollama keep_alive parsing (shared by Settings and runtime)."""

from __future__ import annotations

import re

DEFAULT_KEEP_ALIVE = "30m"

_KEEP_ALIVE_RE = re.compile(r"^-?\d+$|^\d+[smh]$", re.IGNORECASE)


def validate_keep_alive(value: str) -> str:
    """Return a normalized keep_alive string or raise ValueError."""
    text = (value or "").strip()
    if not text:
        raise ValueError("keep_alive must not be empty (use HEARTH_OLLAMA_KEEP_ALIVE)")
    if not _KEEP_ALIVE_RE.match(text):
        raise ValueError(
            f"Invalid Ollama keep_alive {value!r}. "
            "Use -1, 0, or a duration such as 30m, 1h, or 300s."
        )
    if text.isdigit() or (text.startswith("-") and text[1:].isdigit()):
        return text
    m = re.match(r"^(\d+)([smh])$", text, re.IGNORECASE)
    if m:
        return f"{m.group(1)}{m.group(2).lower()}"
    return text