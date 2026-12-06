"""Derive web-finalizer inputs from hearth_nb tool result records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.research_url_policy import normalize_research_url, urls_from_user_text
from hearth_nb.web_citations import split_displayed_page
from hearth_nb.web_content_sanitize import (
    _UNTRUSTED_END,
    _UNTRUSTED_START,
    page_plaintext_from_tool_payload,
)

_WEB_TOOLS = frozenset({"search_web", "research_web_page"})
_TOOL_ERROR = re.compile(r"^tool_error\b", re.IGNORECASE)
_CONTENT_FROM = re.compile(r"^Content from (https?://.+?):\s*$", re.IGNORECASE | re.MULTILINE)
_SOURCE_URL = re.compile(r"^Source:\s*(https?://\S+)", re.IGNORECASE | re.MULTILINE)
_NOT_GROUNDED_MARKERS = (
    "did not contain a reliable answer",
    "do not invent an answer",
    "pages found were not about",
)
_SOURCE_BLOCK = re.compile(
    r"^Source:\s*.+\n(.+)",
    re.MULTILINE | re.DOTALL,
)


@dataclass(frozen=True)
class WebTurnContext:
    tools_invoked: tuple[str, ...]
    research_tool_error: bool
    web_search_grounding_failed: bool
    research_failure: str
    research_fetched_plaintext: str
    source_urls: tuple[str, ...]
    source_titles: dict[str, str]
    page_truncated: bool
    user_fetch_failed_urls: tuple[str, ...]


def _tool_failed(rec: ToolResultRecord) -> bool:
    text = (rec.content or "").strip()
    low = text.lower()
    if low.startswith("content from ") and "hearth_untrusted_page_start" in low:
        return False
    if rec.status in {"error", "skipped"}:
        return True
    if text.startswith("Search returned no URLs."):
        return True
    if low.startswith("web research is disabled"):
        return True
    if _TOOL_ERROR.match(text):
        return True
    return False


def _note_page_source(
    *,
    url: str,
    content: str,
    sources: list[str],
    titles: dict[str, str],
) -> None:
    try:
        norm = normalize_research_url(url)
    except ValueError:
        norm = url.strip()
    if not norm:
        return
    header = _CONTENT_FROM.search(content)
    body = content
    if header:
        body = content[header.end() :].lstrip(":\n ")
    title, _shown = split_displayed_page(norm, body)
    if norm not in sources:
        sources.append(norm)
    titles.setdefault(norm, title)


def _leading_content_from_url(content: str) -> str | None:
    text = (content or "").strip()
    if not text:
        return None
    first = text.split("\n", 1)[0].strip()
    match = re.match(r"^Content from (https?://\S+?):\s*$", first, re.IGNORECASE)
    if not match:
        return None
    return match.group(1).rstrip(".,);]")


def _source_urls_outside_nonce(content: str) -> list[str]:
    urls: list[str] = []
    in_block = False
    for line in (content or "").splitlines():
        stripped = line.strip()
        if _UNTRUSTED_START.match(stripped):
            in_block = True
            continue
        if _UNTRUSTED_END.match(stripped):
            in_block = False
            continue
        if in_block:
            continue
        match = re.match(r"^Source:\s*(https?://\S+)", stripped, re.IGNORECASE)
        if match:
            urls.append(match.group(1).rstrip(".,);]"))
    return urls


def _content_from_urls_outside_nonce(content: str) -> list[str]:
    urls: list[str] = []
    in_block = False
    for line in (content or "").splitlines():
        stripped = line.strip()
        if _UNTRUSTED_START.match(stripped):
            in_block = True
            continue
        if _UNTRUSTED_END.match(stripped):
            in_block = False
            continue
        if in_block:
            continue
        match = re.match(r"^Content from (https?://.+?):\s*$", stripped, re.IGNORECASE)
        if match:
            urls.append(match.group(1).rstrip(".,);]"))
    return urls


def _sources_from_successful_tool(
    name: str,
    content: str,
    sources: list[str],
    titles: dict[str, str],
) -> bool:
    """Record URLs for pages that were read. Returns True when the page was truncated."""
    truncated = "[content shortened" in content.lower() or len(content) >= 31_500
    if name == "research_web_page":
        url = _leading_content_from_url(content)
        if url:
            _note_page_source(url=url, content=content, sources=sources, titles=titles)
        return truncated
    if name == "search_web":
        for url in _content_from_urls_outside_nonce(content):
            _note_page_source(url=url, content=content, sources=sources, titles=titles)
        for url in _source_urls_outside_nonce(content):
            _note_page_source(url=url, content=content, sources=sources, titles=titles)
        return truncated
    for match in _SOURCE_URL.finditer(content):
        _note_page_source(url=match.group(1).rstrip(".,);]"), content=content, sources=sources, titles=titles)
    return truncated


def _page_plaintext_from_tool_content(content: str) -> str:
    text = (content or "").strip()
    if not text or _TOOL_ERROR.match(text):
        return ""
    low = text.lower()
    if "search results:" in low and "content from " not in low and "page excerpts" not in low:
        # Bare URL list — no text to ground on until research_web_page runs.
        if not _SOURCE_BLOCK.search(text):
            return ""
    if "content from " in low or "hearth_untrusted_page_start" in low:
        plain = page_plaintext_from_tool_payload(text)
        if plain:
            return plain
    if "page excerpts" in low or "\nsource:" in low or low.startswith("source:"):
        blocks = _SOURCE_BLOCK.findall(text)
        if blocks:
            joined = "\n".join(block.strip() for block in blocks if block.strip())
            return page_plaintext_from_tool_payload(joined) or _scrub_fallback(joined)
        return page_plaintext_from_tool_payload(text)
    if "\n\n" in text and text.split("\n", 1)[0].lower().startswith("http"):
        tail = text.split("\n", 1)[1].strip()
        if "content from " in tail.lower():
            return _page_plaintext_from_tool_content(tail)
    return page_plaintext_from_tool_payload(text)


def _scrub_fallback(text: str) -> str:
    from hearth_nb.web_content_sanitize import sanitize_fetched_page_body

    return sanitize_fetched_page_body(text).strip()


def web_turn_context_from_tool_results(
    tool_results: Sequence[ToolResultRecord],
    *,
    user_text: str = "",
) -> WebTurnContext:
    tools: list[str] = []
    research_tool_error = False
    web_search_grounding_failed = False
    research_failure = ""
    plaintext_parts: list[str] = []
    source_urls: list[str] = []
    source_titles: dict[str, str] = {}
    page_truncated = False
    user_urls = urls_from_user_text(user_text or "")
    user_research_failed = False
    user_fetch_failed_urls: list[str] = []

    for rec in tool_results:
        if rec.name not in _WEB_TOOLS:
            continue
        if rec.name not in tools:
            tools.append(rec.name)
        content = rec.content or ""
        low = content.lower()
        if any(marker in low for marker in _NOT_GROUNDED_MARKERS):
            web_search_grounding_failed = True
        if _tool_failed(rec):
            research_tool_error = True
            if rec.name == "research_web_page" and user_urls:
                user_research_failed = True
                for url in user_urls:
                    if url not in user_fetch_failed_urls:
                        user_fetch_failed_urls.append(url)
            if "(empty page)" in low:
                research_failure = "empty"
            continue
        if _sources_from_successful_tool(rec.name, content, source_urls, source_titles):
            page_truncated = True
        plain = _page_plaintext_from_tool_content(content)
        if plain and plain != "(empty page)":
            plaintext_parts.append(plain)
        elif plain == "(empty page)":
            research_tool_error = True
            research_failure = "empty"

    # Prefer the last successful page fetch (matches typical search -> research chain).
    research_fetched_plaintext = plaintext_parts[-1] if plaintext_parts else ""
    if research_fetched_plaintext and research_tool_error and not user_research_failed:
        # A failed follow-up fetch must not void search, unless the user linked a URL we could not read.
        research_tool_error = False
    return WebTurnContext(
        tools_invoked=tuple(tools),
        research_tool_error=research_tool_error,
        web_search_grounding_failed=web_search_grounding_failed,
        research_failure=research_failure,
        research_fetched_plaintext=research_fetched_plaintext,
        source_urls=tuple(source_urls),
        source_titles=source_titles,
        page_truncated=page_truncated,
        user_fetch_failed_urls=tuple(user_fetch_failed_urls),
    )