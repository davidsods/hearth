"""Fetch short, query-relevant excerpts for top search results (PIP-54).

Small local models rarely chain search_web -> research_web_page on their own, so a bare
URL list left them with nothing to answer from ("I'll search the web..."). search_web now
returns a few sanitized excerpts with their source URLs; the model still writes the answer.
"""

from __future__ import annotations

import asyncio
import logging
import re

from hearth_daemon.tools import web_research as web_research_mod
from hearth_daemon.web_content_sanitize import sanitize_fetched_page_body

logger = logging.getLogger(__name__)

DEFAULT_EXCERPT_PAGES = 2
DEFAULT_EXCERPT_CHARS = 1200
DEFAULT_FETCH_TIMEOUT_SEC = 8.0

_WORD = re.compile(r"[a-z0-9][a-z0-9'.-]*", re.IGNORECASE)
_STOPWORDS = frozenset(
    "a an the and or of to in on for with is are was were be can you me my i "
    "find search web what whats what's who how when where which tell show please "
    "about latest today get give".split()
)


def _query_terms(query: str) -> set[str]:
    return {
        w.lower().strip(".'")
        for w in _WORD.findall(query)
        if w.lower().strip(".'") not in _STOPWORDS and len(w) > 1
    }


def _line_score(line: str, terms: set[str]) -> float:
    lower = line.lower()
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


async def _one_excerpt(url: str, query: str, *, max_bytes: int, timeout: float, max_chars: int) -> str:
    try:
        raw = await asyncio.wait_for(
            web_research_mod.fetch_page_text(url, max_bytes=max_bytes), timeout=timeout
        )
    except Exception as exc:  # network, policy, timeout: skip this source
        logger.info("search excerpt fetch skipped url=%s err=%s", url, type(exc).__name__)
        return ""
    clean = sanitize_fetched_page_body(raw or "")
    return relevant_excerpt(clean, query, max_chars=max_chars)


async def fetch_search_excerpts(
    urls: list[str],
    query: str,
    *,
    max_pages: int = DEFAULT_EXCERPT_PAGES,
    max_bytes: int = 1_000_000,
    timeout: float = DEFAULT_FETCH_TIMEOUT_SEC,
    max_chars: int = DEFAULT_EXCERPT_CHARS,
) -> list[tuple[str, str]]:
    """Return (url, excerpt) for up to max_pages of the first URLs that yield text."""
    targets = urls[: max(0, max_pages) + 2]  # spares: news sites often block fetches
    results = await asyncio.gather(
        *(
            _one_excerpt(u, query, max_bytes=max_bytes, timeout=timeout, max_chars=max_chars)
            for u in targets
        )
    )
    terms = _query_terms(query)
    found = [(u, e) for u, e in zip(targets, results) if e]

    def coverage(item: tuple[str, str]) -> int:
        hay = f"{item[0]} {item[1]}".lower()
        return sum(1 for t in terms if t in hay)

    # Most on-topic pages first (search order breaks ties): drops off-topic results
    # such as IP-localized weather pages for another city.
    found.sort(key=coverage, reverse=True)
    return found[:max_pages]
