"""Conservative place-abbreviation expansion for web search queries."""

from __future__ import annotations

import re


# Keep this deliberately small: these are common search shorthand forms whose
# intended US city or district is clear in ordinary web-search queries.
PLACE_ALIASES = {
    "SF": "San Francisco",
    "NYC": "New York City",
    "LA": "Los Angeles",
    "DC": "Washington DC",
}

_ALIASES = "|".join(re.escape(alias) for alias in PLACE_ALIASES)
_ALIAS_TOKEN = re.compile(rf"\b({_ALIASES})\b")
_PROTECTED_SPAN = re.compile(
    r"(?:https?://|www\.)[^\s\"']+"
    r"|\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b"
    r'|"(?:\\.|[^"\\])*"'
    r"|'(?:\\.|[^'\\])*'"
)


def _expand_unprotected(text: str) -> str:
    return _ALIAS_TOKEN.sub(lambda match: PLACE_ALIASES[match.group(1)], text)


def expand_search_query(q: str) -> str:
    """Expand uppercase place aliases outside URLs, emails, and quoted spans."""
    parts: list[str] = []
    cursor = 0
    for match in _PROTECTED_SPAN.finditer(q):
        parts.append(_expand_unprotected(q[cursor : match.start()]))
        parts.append(match.group(0))
        cursor = match.end()
    parts.append(_expand_unprotected(q[cursor:]))
    return "".join(parts)
