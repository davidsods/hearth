"""Allowed URL research with search fallback on block / 404."""

from __future__ import annotations

import logging
from typing import Any
from urllib.parse import urlsplit

import httpx

from hearth_daemon.research_url_policy import (
    normalize_research_url,
    research_url_allowed,
    urls_from_user_text,
    web_search_query_from_user_text,
)
from hearth_daemon.context_budget import cap_fetched_page_text, fetched_page_was_truncated
from hearth_daemon.tools import web_research as web_research_mod
from hearth_daemon.tools import web_search as web_search_mod
from hearth_daemon.tools.web_research import WebResearchError
from hearth_daemon.web_citations import split_displayed_page
from hearth_daemon.web_content_sanitize import sanitize_fetched_page_body

logger = logging.getLogger(__name__)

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
    page_token_budget: int | None = None,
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
        page_token_budget=page_token_budget,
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
        text = await _fetch_text_once_with_retry(fetch_url, max_bytes=max_bytes)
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
            f"TOOL_ERROR: Could not fetch page ({type(exc).__name__}). Do not invent content.",
            allowed,
        )


_TRANSIENT_FETCH = (httpx.TimeoutException, httpx.TransportError)


async def _fetch_text_once_with_retry(url: str, *, max_bytes: int) -> str:
    """Fetch once, and once more on a transport timeout. 404 is not retried."""
    try:
        return await web_research_mod.fetch_page_text(url, max_bytes=max_bytes)
    except _TRANSIENT_FETCH as exc:
        logger.warning(
            "web fetch transient host=%s err=%s; retrying once",
            urlsplit(url).netloc,
            type(exc).__name__,
        )
        return await web_research_mod.fetch_page_text(url, max_bytes=max_bytes)


def _plain_is_empty(text: str) -> bool:
    plain = (text or "").strip()
    return plain in {"", "(empty page)", "… [truncated]", "[truncated]"}


def adopt_fetch_body(deps: Any, url: str, body: str) -> str:
    """Record a fetch result on the turn and return the tool text. No extra network."""
    try:
        norm = normalize_research_url(url)
    except ValueError:
        norm = (url or "").strip()
    cache = getattr(deps, "web_fetch_cache", None)
    if body.strip().upper().startswith("TOOL_ERROR"):
        deps.research_tool_error = True
        if not getattr(deps, "research_failure", ""):
            deps.research_failure = "empty" if "empty" in body.lower() else "fetch"
        if cache is not None:
            cache[norm] = body
        return body

    sanitized = sanitize_fetched_page_body(body)
    plain = page_body_plaintext(sanitized)
    if _plain_is_empty(plain):
        err = (
            "TOOL_ERROR: The page was empty (no readable text). "
            "Tell the user the page was empty. Do not invent content."
        )
        deps.research_tool_error = True
        deps.research_failure = "empty"
        if cache is not None:
            cache[norm] = err
        return err

    title, shown = split_displayed_page(norm, plain)
    if fetched_page_was_truncated(shown) or fetched_page_was_truncated(sanitized):
        try:
            deps.web_page_truncated = True
        except AttributeError:
            pass
    titles = getattr(deps, "web_source_titles", None)
    if titles is not None:
        titles[norm] = title
    sources = getattr(deps, "web_search_sources", None)
    if sources is not None and norm not in sources:
        sources.append(norm)
    if not getattr(deps, "research_fetched_plaintext", ""):
        deps.research_fetched_plaintext = shown
    out = f"Content from {norm}:\n\nTitle: {title}\n\n{shown}"
    if cache is not None:
        cache[norm] = out
    return out


async def read_pasted_url_for_turn(
    user_text: str,
    *,
    deps: Any,
    max_bytes: int,
    page_token_budget: int,
) -> str:
    """Fetch the first user URL once per turn. Never raises."""
    urls = sorted(urls_from_user_text(user_text))
    if not urls:
        return ""
    target = urls[0]
    tools = getattr(deps, "tools_invoked", None)
    if tools is not None and "research_web_page" not in tools:
        tools.append("research_web_page")
    norm = normalize_research_url(target)
    cache = getattr(deps, "web_fetch_cache", None)
    if cache is not None and norm in cache:
        return cache[norm]
    final_url, body, allowed = await fetch_research_page_with_fallback(
        target,
        user_text=user_text,
        allowed_urls=getattr(deps, "allowed_research_urls", set()),
        max_bytes=max_bytes,
        page_token_budget=page_token_budget,
    )
    try:
        deps.allowed_research_urls = allowed
    except AttributeError:
        pass
    return adopt_fetch_body(deps, final_url or norm, body)