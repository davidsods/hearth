"""Deterministic search retries when the first query yields weak URLs or excerpts."""

from __future__ import annotations

from urllib.parse import urlsplit

import re

from hearth_daemon.research_url_policy import search_query_keywords, web_search_query_from_user_text
from hearth_daemon.tools.search_excerpts import excerpts_ground_search, search_key_terms

MAX_SEARCH_ATTEMPTS = 3
_MAX_QUERY_CHARS = 200
_WS = re.compile(r"\s+")


def _bound_query(query: str) -> str:
    return _WS.sub(" ", (query or "").strip()).strip(" \"'")[:_MAX_QUERY_CHARS].strip()


def is_homepage_url(url: str) -> bool:
    path = (urlsplit(url).path or "/").rstrip("/")
    return path in ("", "/")


def urls_are_only_homepages(urls: list[str]) -> bool:
    return bool(urls) and all(is_homepage_url(u) for u in urls)


def prioritize_search_urls(urls: list[str], query: str) -> list[str]:
    """Prefer deep links whose host or path mention distinctive query terms; deprioritize homepages."""
    keys = search_key_terms(query)
    scored: list[tuple[int, int, str]] = []
    for idx, url in enumerate(urls):
        lower_url = url.lower()
        host = urlsplit(url).netloc.lower().removeprefix("www.")
        hits = sum(1 for term in keys if term in host or term in lower_url)
        home_penalty = 10 if is_homepage_url(url) else 0
        scored.append((home_penalty, -hits, -idx, url))
    scored.sort()
    return [url for _hp, _h, _i, url in scored]


def _answer_type_variant(user_text: str, primary: str) -> str:
    lower = user_text.lower()
    if "who won" in lower or re.search(r"\bwinner\b", lower):
        return _bound_query(f"{primary} results winner")
    if "weather" in lower or "forecast" in lower:
        base = primary if "weather" in primary.lower() else f"{primary} weather"
        return _bound_query(f"{base} forecast")
    if "macos" in lower or "mac os" in lower:
        return _bound_query("macOS release version Apple")
    if "release" in lower or "version" in lower:
        return _bound_query(f"{primary} release version")
    verbatim = web_search_query_from_user_text(user_text)
    if verbatim and verbatim.lower() != primary.lower():
        return _bound_query(verbatim)
    return _bound_query(f"{primary} latest")


def search_attempt_queries(user_text: str, primary: str | None = None) -> list[str]:
    """Up to three bounded, deterministic queries: keywords, verbatim, then answer-type variant."""
    first = _bound_query(primary or search_query_keywords(user_text))
    verbatim = _bound_query(web_search_query_from_user_text(user_text))
    third = _answer_type_variant(user_text, first)
    seen: set[str] = set()
    out: list[str] = []
    for q in (first, verbatim, third):
        key = q.lower()
        if not q or key in seen:
            continue
        seen.add(key)
        out.append(q)
    return out[:MAX_SEARCH_ATTEMPTS]


def search_needs_retry(
    urls: list[str],
    excerpts: list[tuple[str, str]],
    *,
    query: str,
    user_text: str = "",
) -> bool:
    """True when another query variant might yield better excerpts."""
    if not urls:
        return False
    if urls_are_only_homepages(urls):
        return True
    if not excerpts:
        return True
    if all(is_homepage_url(u) for u, _ in excerpts):
        return True
    ground_q = search_query_keywords(user_text) if user_text else query
    if ground_q and not excerpts_ground_search(ground_q, excerpts):
        return True
    return False