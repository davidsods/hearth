"""Allowlist for research_web_page — user URLs and search_web results only."""

from __future__ import annotations

import re
from urllib.parse import urlsplit, urlunsplit

from hearth_daemon.place_names import expand_place_abbreviations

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


_QUERY_LEADIN = re.compile(
    r"^(?:(?:hey|hi|ok|okay)[,!\s]+)?(?:hearth[,:\s]+)?"
    r"(?:(?:can|could|would|will)\s+you\s+(?:please\s+)?|please\s+)?"
    r"(?:what(?:'s|\s+is|\s+are)\s+(?:the\s+)?)?"
    r"(?:search\s+(?:the\s+web|online|the\s+internet)\s+(?:for\s+|and\s+(?:tell\s+me|find)\s+)?"
    r"|use\s+the\s+(?:web|internet)\s+to\s+(?:find\s+(?:out\s+)?|look\s+up\s+)?"
    r"|search\s+for\s+|look\s+up\s+|look\s+for\s+|find\s+out\s+|find\s+(?:me\s+)?|google\s+"
    r"|tell\s+me\s+|check\s+)?",
    re.IGNORECASE,
)


def web_search_query_from_user_text(text: str) -> str:
    """Derive a short search query from a web-research user message."""
    stripped = text.strip()
    if not urls_from_user_text(stripped):
        trimmed = _QUERY_LEADIN.sub("", stripped, count=1).strip(" .?!")
        trimmed = re.sub(r"\s+(?:on|from)\s+the\s+(?:web|internet)\b", "", trimmed, flags=re.IGNORECASE)
        trimmed = re.sub(r"\s+with\s+sources?\s*$", "", trimmed, flags=re.IGNORECASE).strip(" .?!")
        if len(trimmed) >= 3:
            return trimmed[:240]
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

# Strip conversational filler only; keep dates, locations, and intent words (weather, latest,
# recent, race, forecast). Reorder weak lead-ins (e.g. "recent F1") so engines don't match
# dictionary pages for "most" or "San".
_QUERY_FILLER = frozenset(
    "the a an about in on of for at to from is are was were be do does did what whats what's "
    "who whom how when where which tell me find show please can you could would will i my "
    "with sources source won win give get any some also just really very many much most top "
    "right now".split()
)
_QUERY_WEAK_LEAD = frozenset(
    {"recent", "latest", "new", "current", "top", "best", "last"}
)
_QUERY_INTENT_HEAD = ("weather", "forecast")


def _reorder_search_query(words: list[str]) -> list[str]:
    if not words:
        return words
    lower = [w.lower().strip(".'") for w in words]
    for head in _QUERY_INTENT_HEAD:
        if head in lower:
            idx = lower.index(head)
            return [words[idx]] + words[:idx] + words[idx + 1 :]
    if lower[0] in _QUERY_WEAK_LEAD:
        if len(words) >= 2 and lower[1] == "f1":
            return words[1:] + words[:1]
        if len(words) >= 2 and lower[1] in {"news", "race", "game", "price"}:
            return words
    if len(lower[0]) <= 3:
        for idx, word in enumerate(words):
            token = lower[idx]
            if token in _QUERY_WEAK_LEAD:
                continue
            if token == "f1" or len(word) >= 4 or (word[:1].isupper() and len(word) > 1):
                return words[idx:] + words[:idx]
    return words


def search_query_keywords(text: str) -> str:
    """Compact a natural request into a faithful keyword query for web search."""
    base = web_search_query_from_user_text(text)
    if urls_from_user_text(base):
        return base
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'&.+-]*", base)
    kept: list[str] = []
    for word in words:
        low = word.lower().strip(".'")
        if low in _QUERY_FILLER:
            continue
        kept.append(word.strip("."))
    kept = _reorder_search_query(kept)
    keywords = expand_place_abbreviations(" ".join(kept).strip())
    return keywords if len(keywords) >= 2 else base
