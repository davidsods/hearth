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


def relevant_excerpt(text: str, query: str, *, max_chars: int = DEFAULT_EXCERPT_CHARS) -> str:
    """Pick the lines that best match the query, kept in page order, within max_chars."""
    lines = [ln.strip() for ln in text.splitlines()]
    lines = [ln for ln in lines if len(ln) >= 3]
    if not lines:
        return ""
    terms = _query_terms(query)
    if not terms:
        return " ".join(lines)[:max_chars].strip()
    scored: list[tuple[int, int]] = []
    for idx, line in enumerate(lines):
        lower = line.lower()
        hits = sum(1 for t in terms if t in lower)
        has_digit = any(ch.isdigit() for ch in line)
        if hits:
            scored.append((hits * 2 + (1 if has_digit else 0), idx))
    if not scored:
        return " ".join(lines)[:max_chars].strip()
    scored.sort(key=lambda item: (-item[0], item[1]))
    chosen: list[int] = []
    budget = max_chars
    for _score, idx in scored:
        cost = len(lines[idx]) + 1
        if cost > budget:
            if not chosen:
                chosen.append(idx)
            continue
        chosen.append(idx)
        budget -= cost
        if budget <= 40:
            break
    text_out = " ".join(lines[i] for i in sorted(chosen))
    return text_out[:max_chars].strip()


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
    targets = urls[: max(0, max_pages) + 1]  # one spare in case a page fails
    results = await asyncio.gather(
        *(
            _one_excerpt(u, query, max_bytes=max_bytes, timeout=timeout, max_chars=max_chars)
            for u in targets
        )
    )
    out: list[tuple[str, str]] = []
    for url, excerpt in zip(targets, results):
        if excerpt:
            out.append((url, excerpt))
        if len(out) >= max_pages:
            break
    return out
