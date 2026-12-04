"""Fetch short, query-relevant excerpts for top search results (PIP-54).

Small local models rarely chain search_web -> research_web_page on their own, so a bare
URL list left them with nothing to answer from ("I'll search the web..."). search_web now
returns a few sanitized excerpts with their source URLs; the model still writes the answer.
"""

from __future__ import annotations

import asyncio
import logging
import re
from urllib.parse import urlsplit

from hearth_daemon.tools import web_research as web_research_mod
from hearth_daemon.web_citations import split_displayed_page
from hearth_daemon.web_content_sanitize import sanitize_fetched_page_body

logger = logging.getLogger(__name__)

DEFAULT_EXCERPT_PAGES = 4
DEFAULT_EXCERPT_CHARS = 1200
DEFAULT_FETCH_TIMEOUT_SEC = 8.0

_WORD = re.compile(r"[a-z0-9][a-z0-9'.-]*", re.IGNORECASE)
_STOPWORDS = frozenset(
    "a an the and or of to in on for with is are was were be can you me my i "
    "find search web what whats what's who how when where which tell show please "
    "about latest today get give most top best new".split()
)


def _query_terms(query: str) -> set[str]:
    return {
        w.lower().strip(".'")
        for w in _WORD.findall(query)
        if w.lower().strip(".'") not in _STOPWORDS and len(w) > 1
    }


def search_key_terms(query: str) -> set[str]:
    """Distinctive terms used to judge whether fetched excerpts match the query."""
    terms = _query_terms(query)
    keys: set[str] = set()
    for term in terms:
        if len(term) >= 4:
            keys.add(term)
        elif term in ("f1", "f2", "nba", "nfl", "mlb", "nhl", "ai", "ios", "macos"):
            keys.add(term)
    return keys or terms


# Generic words show up on every news or product homepage. They must not
# count as "this excerpt answers the question" or a NASA query stops on
# foxnews.com and the model never sees NASA (HEA-101).
# Only words that appear on almost every news homepage. "race" and "weather"
# stay: an F1 results page may not repeat the token "f1".
_GENERIC_GROUNDING_TERMS = frozenset(
    {
        "news",
        "headline",
        "headlines",
        "breaking",
        "latest",
        "recent",
        "current",
        "today",
        "update",
        "updates",
    }
)


def grounding_terms(query: str) -> set[str]:
    """Key terms that have to show up before an excerpt counts as on-topic."""
    keys = search_key_terms(query)
    distinctive = {term for term in keys if term not in _GENERIC_GROUNDING_TERMS}
    return distinctive or keys


def excerpts_ground_search(query: str, excerpts: list[tuple[str, str]]) -> bool:
    """True when at least one excerpt shares a distinctive query term (URL or body)."""
    keys = grounding_terms(query)
    if not keys or not excerpts:
        return False
    for url, body in excerpts:
        hay = f"{url} {body}".lower()
        if any(term in hay for term in keys):
            return True
    return False


_BOILERPLATE = re.compile(
    r"©|copyright|do not sell|privacy|cookie|terms of (?:use|service)|sign (?:in|up)|"
    r"subscribe|newsletter|advertis|all rights reserved|chevron",
    re.IGNORECASE,
)


def _line_score(line: str, terms: set[str]) -> float:
    lower = line.lower()
    if _BOILERPLATE.search(line):
        return -5.0
    words = line.split()
    hits = sum(1 for t in terms if t in lower)
    score = hits * 2.0
    if any(ch.isdigit() for ch in line):
        score += 1.0
    # Prefer sentence/headline-like lines over short navigation labels.
    score += min(len(words), 16) / 4.0
    if len(words) < 4:
        score -= 3.0
    if line.rstrip().endswith((".", "!", "?")):
        score += 1.0
    return score


def relevant_excerpt(text: str, query: str, *, max_chars: int = DEFAULT_EXCERPT_CHARS) -> str:
    """Pick the most query-relevant, content-like lines (deduped, in page order)."""
    seen: set[str] = set()
    lines: list[str] = []
    for raw in text.splitlines():
        ln = " ".join(raw.split())
        if len(ln) < 3 or ln.lower() in seen:
            continue
        seen.add(ln.lower())
        lines.append(ln)
    if not lines:
        return ""
    terms = _query_terms(query)
    scored = sorted(
        ((_line_score(ln, terms), idx) for idx, ln in enumerate(lines)),
        key=lambda item: (-item[0], item[1]),
    )
    chosen: list[int] = []
    budget = max_chars
    for score, idx in scored:
        if score <= 0 and chosen:
            break
        cost = len(lines[idx]) + 3
        if cost > budget:
            if not chosen:
                chosen.append(idx)
            continue
        chosen.append(idx)
        budget -= cost
        if budget <= 40:
            break
    return " | ".join(lines[i] for i in sorted(chosen))[:max_chars].strip()


async def _one_excerpt(
    url: str, query: str, *, max_bytes: int, timeout: float, max_chars: int
) -> tuple[str, str]:
    try:
        raw = await asyncio.wait_for(
            web_research_mod.fetch_page_text(url, max_bytes=max_bytes), timeout=timeout
        )
    except Exception as exc:  # network, policy, timeout: skip this source
        logger.info("search excerpt fetch skipped url=%s err=%s", url, type(exc).__name__)
        return "", ""
    clean = sanitize_fetched_page_body(raw or "")
    title, body = split_displayed_page(url, clean)
    return relevant_excerpt(body or clean, query, max_chars=max_chars), title


def _is_homepage(url: str) -> bool:
    path = (urlsplit(url).path or "/").rstrip("/")
    return path in ("", "/")


async def fetch_search_excerpts(
    urls: list[str],
    query: str,
    *,
    max_pages: int = DEFAULT_EXCERPT_PAGES,
    max_bytes: int = 1_000_000,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    max_chars: int = DEFAULT_EXCERPT_CHARS,
    titles_out: dict[str, str] | None = None,
) -> list[tuple[str, str]]:
    """Return (url, excerpt) for up to max_pages of the first URLs that yield text."""
    non_home = [u for u in urls if not _is_homepage(u)]
    ordered = non_home if non_home else list(urls)
    targets = ordered[: max(0, max_pages) + 4]  # spares: many sites block fetches or are JS-only
    results = await asyncio.gather(
        *(
            _one_excerpt(u, query, max_bytes=max_bytes, timeout=timeout, max_chars=max_chars)
            for u in targets
        )
    )
    terms = _query_terms(query)
    found: list[tuple[str, str]] = []
    for url, (excerpt, title) in zip(targets, results):
        if not excerpt:
            continue
        found.append((url, excerpt))
        if titles_out is not None and title:
            titles_out[url] = title

    def usefulness(item: tuple[str, str]) -> int:
        hay = f"{item[0]} {item[1]}".lower()
        coverage = sum(1 for t in terms if t in hay)
        # Pages whose excerpt carries facts (numbers in real sentences) beat JS shells
        # that only expose navigation (weather.com, many score pages).
        facts = sum(
            1
            for part in item[1].split(" | ")
            if any(ch.isdigit() for ch in part) and len(part.split()) >= 5
        )
        return coverage * 2 + min(facts, 6)

    # Most on-topic, fact-bearing pages first (search order breaks ties): drops
    # off-topic results such as IP-localized weather pages for another city.
    found.sort(key=lambda item: (usefulness(item), 0 if _is_homepage(item[0]) else 1), reverse=True)
    if non_home:
        with_depth = [item for item in found if not _is_homepage(item[0])]
        if with_depth:
            found = with_depth + [item for item in found if _is_homepage(item[0])]
    return found[:max_pages]
