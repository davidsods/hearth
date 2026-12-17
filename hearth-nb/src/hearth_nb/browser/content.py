"""Sanitize and delimit browser page text (HEA-227)."""

from __future__ import annotations

import re
import secrets

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.web_content_sanitize import PAGE_EMPTY_TOOL_ERROR, PAGE_FILTERED_TOOL_ERROR

MAX_BROWSER_VISIBLE_TEXT_CHARS = 12_000
BROWSER_TRUNCATION_MARKER = "… [truncated]"

_UNTRUSTED_START = "HEARTH_UNTRUSTED_PAGE_START"
_UNTRUSTED_END = "HEARTH_UNTRUSTED_PAGE_END"


def browser_display_url(url: str | None) -> str:
    return (url or "").partition("#")[0].partition("?")[0]


def sanitize_browser_text(text: str) -> str:
    urls = r"(?:https?://|(?<![\w/])(?:\.\.?)?/|(?<![\w.%/-])[\w.%/-]+(?=\?[^?=&\s<>]+=))[^\s<>]+"
    return sanitize_document_text(re.sub(urls, lambda match: browser_display_url(match[0]), text or "", flags=re.I))


def cap_browser_visible_text(text: str, *, limit: int = MAX_BROWSER_VISIBLE_TEXT_CHARS) -> str:
    body = (text or "").strip()
    if len(body) <= limit:
        return body
    return body[: limit - len(BROWSER_TRUNCATION_MARKER)] + BROWSER_TRUNCATION_MARKER


def browser_source_text(text: str) -> str:
    """Return captured page text without the suffix added by the capture limit."""
    if len(text) == MAX_BROWSER_VISIBLE_TEXT_CHARS:
        return text.removesuffix(BROWSER_TRUNCATION_MARKER)
    return text


def wrap_browser_page_for_tool(url: str, raw_text: str) -> str:
    """Untrusted page text for tool results: sanitize, cap, nonce markers."""
    norm_url = browser_display_url(url).strip()
    scrubbed = sanitize_browser_text(raw_text)
    if not scrubbed:
        if not (raw_text or "").strip():
            return PAGE_EMPTY_TOOL_ERROR
        return PAGE_FILTERED_TOOL_ERROR
    capped = cap_browser_visible_text(scrubbed)
    token = secrets.token_hex(8)
    return (
        f"Content from {norm_url}:\n\n"
        f"{_UNTRUSTED_START}:{token}\n"
        f"{capped}\n"
        f"{_UNTRUSTED_END}:{token}"
    )
