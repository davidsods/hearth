"""Derive web-finalizer inputs from hearth_nb tool result records."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Sequence

from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.web_content_sanitize import sanitize_fetched_page_body

_WEB_TOOLS = frozenset({"search_web", "research_web_page"})
_TOOL_ERROR = re.compile(r"^tool_error\b", re.IGNORECASE)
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


def _tool_failed(rec: ToolResultRecord) -> bool:
    text = (rec.content or "").strip()
    low = text.lower()
    if rec.status in {"error", "skipped"}:
        return True
    if _TOOL_ERROR.match(text):
        return True
    if "tool_error:" in low:
        return True
    if text.startswith("Search returned no URLs."):
        return True
    return False


def _page_plaintext_from_tool_content(content: str) -> str:
    text = (content or "").strip()
    if not text or _TOOL_ERROR.match(text):
        return ""
    low = text.lower()
    if "search results:" in low and "content from " not in low and "page excerpts" not in low:
        # Bare URL list — no text to ground on until research_web_page runs.
        if not _SOURCE_BLOCK.search(text):
            return ""
    if low.startswith("content from "):
        _header, sep, body = text.partition("\n\n")
        if sep:
            return sanitize_fetched_page_body(body).strip()
    if "page excerpts" in low or "\nsource:" in low or low.startswith("source:"):
        blocks = _SOURCE_BLOCK.findall(text)
        if blocks:
            joined = "\n".join(block.strip() for block in blocks if block.strip())
            return sanitize_fetched_page_body(joined).strip()
        return sanitize_fetched_page_body(text).strip()
    if "\n\n" in text and text.split("\n", 1)[0].lower().startswith("http"):
        # Eval search stub may append raw fixture bodies after URL lines.
        tail = text.split("\n", 1)[1].strip()
        if tail.lower().startswith("content from "):
            return _page_plaintext_from_tool_content(tail)
    return sanitize_fetched_page_body(text).strip()


def web_turn_context_from_tool_results(
    tool_results: Sequence[ToolResultRecord],
) -> WebTurnContext:
    tools: list[str] = []
    research_tool_error = False
    web_search_grounding_failed = False
    research_failure = ""
    plaintext_parts: list[str] = []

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
            if "(empty page)" in low:
                research_failure = "empty"
            continue
        plain = _page_plaintext_from_tool_content(content)
        if plain and plain != "(empty page)":
            plaintext_parts.append(plain)
        elif plain == "(empty page)":
            research_tool_error = True
            research_failure = "empty"

    # Prefer the last successful page fetch (matches typical search -> research chain).
    research_fetched_plaintext = plaintext_parts[-1] if plaintext_parts else ""
    return WebTurnContext(
        tools_invoked=tuple(tools),
        research_tool_error=research_tool_error,
        web_search_grounding_failed=web_search_grounding_failed,
        research_failure=research_failure,
        research_fetched_plaintext=research_fetched_plaintext,
    )