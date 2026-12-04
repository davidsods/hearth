"""Allowed URL research with search fallback on block / 404."""

from __future__ import annotations

import httpx

from hearth_daemon.research_url_policy import (
    normalize_research_url,
    research_url_allowed,
    urls_from_user_text,
    web_search_query_from_user_text,
)
from hearth_daemon.context_budget import cap_fetched_page_text
from hearth_daemon.tools import web_research as web_research_mod
from hearth_daemon.tools import web_search as web_search_mod
from hearth_daemon.tools.web_research import WebResearchError
from hearth_daemon.web_content_sanitize import sanitize_fetched_page_body

HTTP_NOT_FOUND = {404, 410}


def page_body_plaintext(body: str) -> str:
    sanitized = sanitize_fetched_page_body(body)
    header, sep, rest = sanitized.partition("\n\n")
    if sep and header.lower().startswith("content from "):
        return rest.strip()
    return sanitized.strip()


async def fetch_deterministic_user_url_plaintext(
    user_text: str,
    *,
    tools_invoked: list[str],
    allowed_urls: set[str],
    max_bytes: int,
    existing_plaintext: str = "",
) -> tuple[str, bool, set[str]]:
    """If the user supplied a URL but the model only searched, fetch that URL once."""
    if existing_plaintext.strip():
        return existing_plaintext, False, allowed_urls
    if "research_web_page" in tools_invoked:
        return existing_plaintext, False, allowed_urls
    user_urls = urls_from_user_text(user_text)
    if not user_urls or "search_web" not in tools_invoked:
        return existing_plaintext, False, allowed_urls
    target = sorted(user_urls)[0]
    _final, body, allowed = await fetch_research_page_with_fallback(
        target,
        user_text=user_text,
        allowed_urls=allowed_urls,
        max_bytes=max_bytes,
    )
    if body.strip().upper().startswith("TOOL_ERROR"):
        return "", True, allowed
    return page_body_plaintext(body), False, allowed


async def fetch_research_page_with_fallback(
    url: str,
    *,
    user_text: str,
    allowed_urls: set[str],
    max_bytes: int,
    page_token_budget: int | None = None,
) -> tuple[str, str, set[str]]:
    """
    Fetch page text when URL is allowed; otherwise search and retry.

    Returns (final_url, body_text_or_TOOL_ERROR, updated_allowed_urls).
    """
    allowed = set(allowed_urls)
    query = web_search_query_from_user_text(user_text)

    async def _search_more() -> list[str]:
        try:
            found = await web_search_mod.search_web_urls(query, max_results=5)
        except WebResearchError:
            return []
        for item in found:
            allowed.add(item)
        return found

    target = url.strip()
    if not research_url_allowed(target, user_text=user_text, allowed_urls=allowed):
        found = await _search_more()
        if not found:
            return (
                target,
                "TOOL_ERROR: URL not allowed (not from the user or search_web). "
                "Call search_web, then fetch a URL from those results.",
                allowed,
            )
        target = found[0]

    normalized = normalize_research_url(target)

    async def _try_fetch(fetch_url: str) -> str:
        text = await web_research_mod.fetch_page_text(fetch_url, max_bytes=max_bytes)
        if page_token_budget is not None:
            text = cap_fetched_page_text(text, max_tokens=page_token_budget)
        return f"Content from {fetch_url}:\n\n{text}"

    try:
        body = await _try_fetch(normalized)
        return normalized, body, allowed
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code not in HTTP_NOT_FOUND:
            return (
                normalized,
                f"TOOL_ERROR: HTTP {exc.response.status_code} fetching {normalized}. "
                "Do not invent page content.",
                allowed,
            )
        if normalized in urls_from_user_text(user_text):
            return (
                normalized,
                f"TOOL_ERROR: Could not fetch {normalized} (HTTP {exc.response.status_code}). "
                "Tell the user you could not load the page. Do not invent content.",
                allowed,
            )
        found = await _search_more()
        for candidate in found:
            if candidate == normalized:
                continue
            try:
                body = await _try_fetch(candidate)
                return candidate, body, allowed
            except (httpx.HTTPStatusError, WebResearchError, Exception):
                continue
        return (
            normalized,
            "TOOL_ERROR: Page not found and search did not return a working URL. "
            "Tell the user you could not load the page.",
            allowed,
        )
    except WebResearchError as exc:
        return normalized, f"TOOL_ERROR: {exc}", allowed
    except Exception as exc:
        return (
            normalized,
            f"TOOL_ERROR: Could not fetch page ({exc}). Do not invent content.",
            allowed,
        )