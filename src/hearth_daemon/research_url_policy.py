"""Allowlist for research_web_page — user URLs and search_web results only."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

_URL_IN_TEXT = re.compile(r"https?://[^\s<>\"]+", re.IGNORECASE)


def normalize_research_url(url: str) -> str:
    parsed = urlsplit(url.strip())
    path = parsed.path.rstrip("/") or "/"
    return urlunsplit((parsed.scheme.lower(), parsed.netloc.lower(), path, parsed.query, ""))


def urls_from_user_text(text: str) -> set[str]:
    found: set[str] = set()
    for match in _URL_IN_TEXT.finditer(text):
        raw = match.group(0).rstrip(".,);]")
        try:
            found.add(normalize_research_url(raw))
        except ValueError:
            continue
    return found


def research_url_allowed(url: str, *, user_text: str, allowed_urls: set[str]) -> bool:
    normalized = normalize_research_url(url)
    if normalized in allowed_urls:
        return True
    if normalized in urls_from_user_text(user_text):
        return True
    return False


def web_search_query_from_user_text(text: str) -> str:
    """Derive a short search query from a web-research user message."""
    stripped = text.strip()
    lowered = stripped.lower()
    for prefix in (
        "please look up ",
        "look up ",
        "search the web for ",
        "search online for ",
        "find on the web ",
        "on the web for ",
    ):
        if lowered.startswith(prefix):
            return stripped[len(prefix) :].strip(" .?!")
    if " on the web" in lowered:
        return stripped[: lowered.index(" on the web")].strip(" .?!")
    return stripped[:240]