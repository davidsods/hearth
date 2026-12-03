"""Shared, validated, idempotent web search for one turn (PIP-54 / HEA-65 / HEA-66).

Used by both the ``search_web`` tool and the session's deterministic pre-search for web
intents, so a "search the web" request always runs a real search in code instead of
depending on a small local model choosing to call the tool.
"""

from __future__ import annotations

import logging
import re
from typing import Any
from urllib.parse import urlsplit

from hearth_daemon.research_url_policy import search_query_keywords
from hearth_daemon.tools import web_search as web_search_mod
from hearth_daemon.tools.search_excerpts import (
    excerpts_ground_search,
    fetch_search_excerpts,
)
from hearth_daemon.tools.web_research import WebResearchError

logger = logging.getLogger(__name__)

MAX_QUERY_CHARS = 200
SEARCH_FAILED_PREFIX = "TOOL_ERROR: Web search failed"
NOT_GROUNDED_PREFIX = (
    "Web search returned pages that do not match the query. "
    "I could not find a reliable answer in the fetched excerpts."
)

_WS = re.compile(r"\s+")


def _excerpts_grounded(deps: Any, query: str, excerpts: list[tuple[str, str]]) -> bool:
    queries = [query]
    user = getattr(deps, "user_turn_text", "")
    if user:
        user_query = search_query_keywords(user)
        if user_query and user_query.lower() not in {q.lower() for q in queries}:
            queries.append(user_query)
    return any(excerpts_ground_search(q, excerpts) for q in queries)


def validate_search_query(query: str, fallback: str = "") -> str:
    """Normalize a model- or code-supplied query: trimmed, single-spaced, bounded length."""
    cleaned = _WS.sub(" ", (query or "").strip()).strip(" \"'")
    if not cleaned:
        cleaned = _WS.sub(" ", (fallback or "").strip())
    return cleaned[:MAX_QUERY_CHARS].strip()


def _cache(deps: Any) -> dict[str, str]:
    cache = getattr(deps, "web_search_cache", None)
    if cache is None:
        cache = {}
        try:
            deps.web_search_cache = cache
        except AttributeError:
            pass
    return cache


async def run_web_search(
    deps: Any,
    query: str,
    *,
    limit: int = 5,
    max_bytes: int = 1_000_000,
    with_excerpts: bool = True,
) -> str:
    """Search, fetch short excerpts, and return text for the model. Never raises.

    Idempotent per turn: the same normalized query returns the cached result without
    another network call (the model re-calling search_web after a pre-search is a no-op).
    """
    q = validate_search_query(query, fallback=getattr(deps, "user_turn_text", ""))
    tools_invoked = getattr(deps, "tools_invoked", None)
    if tools_invoked is not None and "search_web" not in tools_invoked:
        tools_invoked.append("search_web")
    if not q:
        return "TOOL_ERROR: Empty search query. Ask the user what to search for."
    key = q.lower()
    cache = _cache(deps)
    if key in cache:
        return cache[key]
    presearch = getattr(deps, "web_presearch_result", "")
    if presearch:
        # One real search per turn: the session already searched in code. Re-running with
        # the model's reworded query only burns rate limit (DDG 202/403, Brave 429).
        cache[key] = presearch
        return presearch

    capped = max(1, min(8, int(limit or 5)))
    try:
        urls = await web_search_mod.search_web_urls(q, max_results=capped)
    except (WebResearchError, Exception) as exc:  # backends are best-effort
        logger.warning("search_web failed query=%r err=%s", q, repr(exc))
        deps.research_tool_error = True
        result = f"{SEARCH_FAILED_PREFIX} ({type(exc).__name__}). Do not invent URLs or results."
        cache[key] = result
        return result
    if not urls:
        deps.research_tool_error = True
        result = "TOOL_ERROR: No search results. Do not invent URLs or results."
        cache[key] = result
        return result

    deps.allowed_research_urls.update(urls)
    lines = "\n".join(f"- {u}" for u in urls)
    excerpts = (
        await fetch_search_excerpts(urls, q, max_bytes=max_bytes) if with_excerpts else []
    )
    if not excerpts:
        result = f"Search results (use research_web_page with one of these URLs):\n{lines}"
    elif not _excerpts_grounded(deps, q, excerpts):
        try:
            deps.web_search_sources = []
            deps.web_search_grounding_failed = True  # type: ignore[attr-defined]
        except AttributeError:
            pass
        result = (
            f"{NOT_GROUNDED_PREFIX} Do not invent an answer and do not cite unrelated URLs."
        )
    else:
        try:
            deps.web_search_sources = [u for u, _text in excerpts]
        except AttributeError:
            pass
        if not getattr(deps, "research_fetched_plaintext", ""):
            deps.research_fetched_plaintext = excerpts[0][1]
        blocks = "\n\n".join(
            f"Source: {urlsplit(u).netloc.removeprefix('www.')} ({u})\n{text}"
            for u, text in excerpts
        )
        result = (
            "Web search results with page excerpts. Answer only using the text below; "
            "if it does not contain the answer, say plainly that you could not find a "
            "reliable answer — do not guess or cite pages you did not use:\n\n"
            f"{blocks}"
        )
    logger.info("search_web ok query_chars=%d urls=%d excerpts=%d", len(q), len(urls), len(excerpts))
    cache[key] = result
    return result
