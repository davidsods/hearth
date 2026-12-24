"""Derive web-finalizer inputs from hearth_nb tool result records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from hearth_nb.action_verify import ToolResultRecord, browser_opened_without_text
from hearth_nb.research_url_policy import normalize_research_url, urls_from_user_text
from hearth_nb.web_citations import split_displayed_page
from hearth_nb.web_content_sanitize import (
    PAGE_EMPTY_TOOL_ERROR,
    _UNTRUSTED_END,
    _UNTRUSTED_START,
    page_plaintext_from_tool_payload,
)

_WEB_TOOLS = frozenset({"search_web", "research_web_page", "browser_open"})
_PAGE_FETCH_TOOLS = frozenset({"research_web_page", "browser_open"})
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
_TOOL_FETCH_ERROR = re.compile(
    r"^TOOL_ERROR:\s*Could not fetch\s+(https?://\S+)",
    re.IGNORECASE,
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
    if rec.status in {"error", "skipped", "approval_required"}:
        return True
    if rec.cause == "approval_required":
        return True
    if rec.name == "browser_open" and browser_opened_without_text(text):
        return False
    if _TOOL_ERROR.match(text):
        return True
    if text.startswith("Search returned no URLs."):
        return True
    if "tool_error:" in low and "content from " not in low and "hearth_untrusted" not in low:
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
    # HEA-454: the page title is the first line inside the untrusted-page fence.
    if _UNTRUSTED_START.match(body.split("\n", 1)[0].strip()):
        body = body.partition("\n")[2]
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
    if not text or _TOOL_ERROR.match(text) or browser_opened_without_text(text):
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


def _canonical_url(url: str) -> str:
    try:
        return normalize_research_url(url)
    except ValueError:
        return url.strip().rstrip(".,);]")


def _urls_mentioned_in_tool_content(content: str, *, failed: bool) -> set[str]:
    text = (content or "").strip()
    if not text:
        return set()
    if failed:
        match = _TOOL_FETCH_ERROR.match(text)
        if match:
            return {_canonical_url(match.group(1).rstrip(".,);]"))}
        return set()
    match = _CONTENT_FROM.search(text)
    if match:
        return {_canonical_url(match.group(1).rstrip(".,);]"))}
    first = text.split("\n", 1)[0].strip()
    header = re.match(r"^Content from (https?://\S+):", first, re.IGNORECASE)
    if header:
        return {_canonical_url(header.group(1).rstrip(".,);]"))}
    return set()


def _research_outcome_url(rec: ToolResultRecord) -> str:
    if rec.name not in _PAGE_FETCH_TOOLS:
        return ""
    if rec.research_url:
        return _canonical_url(rec.research_url)
    if _tool_failed(rec):
        keys = _urls_mentioned_in_tool_content(rec.content or "", failed=True)
        if keys:
            return next(iter(keys))
    return ""


def last_fetch_outcome_by_url(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> dict[str, str]:
    """Last page-fetch tool outcome keyed on the tool-call url argument."""
    del user_text
    outcomes: dict[str, str] = {}
    for rec in tool_results:
        if rec.name not in _PAGE_FETCH_TOOLS:
            continue
        key = _research_outcome_url(rec)
        if not key:
            continue
        outcomes[key] = "error" if _tool_failed(rec) else "ok"
    return outcomes


def _outcome_for_canonical(url: str, outcomes: dict[str, str]) -> str | None:
    key = _canonical_url(url)
    direct = outcomes.get(key)
    if direct is not None:
        return direct
    for outcome_key, value in outcomes.items():
        if _canonical_url(outcome_key) == key:
            return value
    return None


def failed_user_url_keys(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> list[str]:
    user_urls = urls_from_user_text(user_text)
    if not user_urls:
        return []
    ok_keys = set(succeeded_user_url_keys(user_text, tool_results))
    outcomes = last_fetch_outcome_by_url(user_text, tool_results)
    keys = [_canonical_url(u) for u in user_urls]
    return [
        url
        for url in keys
        if url not in ok_keys and _outcome_for_canonical(url, outcomes) == "error"
    ]


def succeeded_user_url_keys(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> list[str]:
    user_urls = urls_from_user_text(user_text)
    if not user_urls:
        return []
    ok_keys: set[str] = set()
    for rec in tool_results:
        if rec.name not in _PAGE_FETCH_TOOLS or rec.status != "ok":
            continue
        key = _research_outcome_url(rec)
        if key:
            ok_keys.add(_canonical_url(key))
    keys = [_canonical_url(u) for u in user_urls]
    return [url for url in keys if url in ok_keys]


def research_approval_blocked_urls(
    tool_results: Sequence[ToolResultRecord],
) -> set[str]:
    blocked: set[str] = set()
    for rec in tool_results:
        if rec.name not in _PAGE_FETCH_TOOLS:
            continue
        structured = rec.status == "approval_required" or rec.cause == "approval_required"
        structured = structured or (
            rec.status == "skipped" and rec.cause in {"denied", "approval_denied"}
        )
        if not structured:
            continue
        key = _research_outcome_url(rec)
        if key:
            blocked.add(_canonical_url(key))
    return blocked


def research_fetch_blocked_by_approval(tool_results: Sequence[ToolResultRecord]) -> bool:
    return bool(research_approval_blocked_urls(tool_results))


def live_fetched_plaintext(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    outcomes = last_fetch_outcome_by_url(user_text, tool_results)
    plain_by_url: dict[str, str] = {}
    for rec in tool_results:
        if rec.name not in _PAGE_FETCH_TOOLS or _tool_failed(rec):
            continue
        key = _research_outcome_url(rec)
        if not key or _outcome_for_canonical(key, outcomes) != "ok":
            continue
        plain = _page_plaintext_from_tool_content(rec.content or "")
        if plain and plain != "(empty page)":
            plain_by_url[key] = plain
    user_order = [_canonical_url(u) for u in sorted(urls_from_user_text(user_text))]
    parts = [plain_by_url[u] for u in user_order if u in plain_by_url]
    return "\n".join(parts) if parts else ""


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
    user_url_set = set(user_urls)
    user_fetch_failed_map: dict[str, None] = {}
    user_fetch_succeeded: set[str] = set()

    for rec in tool_results:
        if rec.name not in _WEB_TOOLS:
            continue
        if rec.name not in tools:
            tools.append(rec.name)
        content = rec.content or ""
        low = content.lower()
        if rec.name in _PAGE_FETCH_TOOLS:
            norm = (rec.research_url or "").strip()
            if norm:
                if rec.status == "ok":
                    user_fetch_succeeded.add(norm)
                    user_fetch_failed_map.pop(norm, None)
                elif (
                    rec.status in {"error", "skipped"}
                    and norm in user_url_set
                    and norm not in user_fetch_succeeded
                ):
                    user_fetch_failed_map[norm] = None
        if any(marker in low for marker in _NOT_GROUNDED_MARKERS):
            web_search_grounding_failed = True
        if _tool_failed(rec):
            research_tool_error = True
            if "(empty page)" in low or content.strip() == PAGE_EMPTY_TOOL_ERROR:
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

    research_fetched_plaintext = plaintext_parts[-1] if plaintext_parts else ""
    user_fetch_failed_urls = list(user_fetch_failed_map.keys())
    if research_fetched_plaintext:
        # Grounding succeeds whenever any tool returned readable page text.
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
