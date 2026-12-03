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

# Free HTML search (Bing scrape) weights the first words heavily and IP-localizes filler
# phrasing ("weather in Chicago today" returned Dewey, AZ). Keyword queries with the topic
# first ("Chicago weather", "NASA news") return the right pages (PIP-54).
_QUERY_FILLER = frozenset(
    "the a an about in on of for at to from is are was were be do does did what whats what's "
    "who whom how when where which tell me find show latest top current currently today "
    "tonight now right last night please can you could would will i my with sources source "
    "won win give get any some".split()
)
_QUERY_GENERIC = frozenset(
    "news headlines weather forecast score scores game games match price prices stock "
    "result results standings schedule best update updates".split()
)


def search_query_keywords(text: str) -> str:
    """Compact a natural request into a topic-first keyword query for web search."""
    base = web_search_query_from_user_text(text)
    if urls_from_user_text(base):
        return base
    words = re.findall(r"[A-Za-z0-9][A-Za-z0-9'&.+-]*", base)
    salient: list[str] = []
    generic: list[str] = []
    for word in words:
        low = word.lower().strip(".'")
        if low in _QUERY_FILLER:
            continue
        (generic if low in _QUERY_GENERIC else salient).append(word.strip("."))
    keywords = " ".join(salient + generic).strip()
    return keywords if len(keywords) >= 2 else base
