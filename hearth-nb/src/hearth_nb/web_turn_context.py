"""Derive web-finalizer inputs from hearth_nb tool result records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.research_url_policy import normalize_research_url, urls_from_user_text
from hearth_nb.web_citations import split_displayed_page
from hearth_nb.web_content_sanitize import PAGE_EMPTY_TOOL_ERROR, page_plaintext_from_tool_payload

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


def _tool_failed(rec: ToolResultRecord) -> bool:
    text = (rec.content or "").strip()
    low = text.lower()
    if rec.status in {"error", "skipped"}:
        return True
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
    title, _shown = split_displayed_page(norm, body)
    if norm not in sources:
        sources.append(norm)
    titles.setdefault(norm, title)


def _sources_from_successful_tool(
    name: str,
    content: str,
    sources: list[str],
    titles: dict[str, str],
) -> bool:
    """Record URLs for pages that were read. Returns True when the page was truncated."""
    truncated = "[content shortened" in content.lower() or len(content) >= 31_500
    if name == "research_web_page":
        match = _CONTENT_FROM.search(content)
        if match:
            _note_page_source(url=match.group(1).rstrip(".,);]"), content=content, sources=sources, titles=titles)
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


def last_fetch_outcome_by_url(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> dict[str, str]:
    """Last research_web_page outcome keyed on the user-requested URL (not redirect target)."""
    user_urls = [_canonical_url(u) for u in sorted(urls_from_user_text(user_text))]
    outcomes: dict[str, str] = {}
    pending = list(user_urls)
    for rec in tool_results:
        if rec.name != "research_web_page":
            continue
        failed = _tool_failed(rec)
        if failed:
            keys = _urls_mentioned_in_tool_content(rec.content or "", failed=True)
            if keys:
                for key in keys:
                    outcomes[key] = "error"
                    if key in pending:
                        pending.remove(key)
            elif pending:
                outcomes[pending.pop(0)] = "error"
        elif pending:
            outcomes[pending.pop(0)] = "ok"
        else:
            for key in _urls_mentioned_in_tool_content(rec.content or "", failed=False):
                outcomes[key] = "ok"
    return outcomes


def failed_user_url_keys(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> list[str]:
    user_urls = urls_from_user_text(user_text)
    if not user_urls:
        return []
    outcomes = last_fetch_outcome_by_url(user_text, tool_results)
    keys = [_canonical_url(u) for u in user_urls]
    return [url for url in keys if outcomes.get(url) == "error"]


def succeeded_user_url_keys(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> list[str]:
    user_urls = urls_from_user_text(user_text)
    if not user_urls:
        return []
    outcomes = last_fetch_outcome_by_url(user_text, tool_results)
    keys = [_canonical_url(u) for u in user_urls]
    return [url for url in keys if outcomes.get(url) == "ok"]


def search_web_succeeded(tool_results: Sequence[ToolResultRecord]) -> bool:
    for rec in tool_results:
        if rec.name != "search_web" or _tool_failed(rec):
            continue
        body = (rec.content or "").strip()
        if body and not body.startswith("Search returned no URLs."):
            return True
    return False


def research_fetch_blocked_by_approval(tool_results: Sequence[ToolResultRecord]) -> bool:
    for rec in tool_results:
        if rec.name != "research_web_page":
            continue
        if rec.status == "approval_required" or rec.cause == "approval_required":
            return True
        if rec.status == "skipped" and rec.cause in {"denied", "approval_denied"}:
            return True
        text = (rec.content or "").strip()
        upper = text.upper()
        if upper.startswith("APPROVAL_REQUIRED"):
            return True
        if upper.startswith("TOOL_ERROR:") and "denied approval" in text.lower():
            return True
    return False


def live_fetched_plaintext(
    user_text: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    outcomes = last_fetch_outcome_by_url(user_text, tool_results)
    ok_keys = {k for k, v in outcomes.items() if v == "ok"}
    plain_by_url: dict[str, str] = {}
    pending = [_canonical_url(u) for u in sorted(urls_from_user_text(user_text))]
    for rec in tool_results:
        if rec.name != "research_web_page":
            continue
        failed = _tool_failed(rec)
        if failed:
            keys = _urls_mentioned_in_tool_content(rec.content or "", failed=True)
            if keys:
                for key in keys:
                    if key in pending:
                        pending.remove(key)
            elif pending:
                pending.pop(0)
            continue
        key = pending.pop(0) if pending else ""
        if not key:
            mentioned = _urls_mentioned_in_tool_content(rec.content or "", failed=False)
            key = next(iter(mentioned), "")
        if key not in ok_keys:
            continue
        plain = _page_plaintext_from_tool_content(rec.content or "")
        if plain and plain != "(empty page)":
            plain_by_url[key] = plain
    user_order = [_canonical_url(u) for u in sorted(urls_from_user_text(user_text))]
    parts = [plain_by_url[u] for u in user_order if u in plain_by_url]
    return "\n".join(parts) if parts else ""


def web_turn_context_from_tool_results(
    tool_results: Sequence[ToolResultRecord],
) -> WebTurnContext:
    tools: list[str] = []
    research_tool_error = False
    web_search_grounding_failed = False
    research_failure = ""
    plaintext_parts: list[str] = []
    source_urls: list[str] = []
    source_titles: dict[str, str] = {}
    page_truncated = False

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
    return WebTurnContext(
        tools_invoked=tuple(tools),
        research_tool_error=research_tool_error,
        web_search_grounding_failed=web_search_grounding_failed,
        research_failure=research_failure,
        research_fetched_plaintext=research_fetched_plaintext,
        source_urls=tuple(source_urls),
        source_titles=source_titles,
        page_truncated=page_truncated,
    )