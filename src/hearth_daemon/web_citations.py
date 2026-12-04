"""Visible title + URL sources for web and pasted-URL answers (HEA-72).

Citation libraries (ragcite, piragi, awresearch, rag-citation) do not fit: they
cite document ids, need embeddings or a second agent, or are not on PyPI.
Titles come from trafilatura metadata or the page; URLs are pages actually fetched.
"""

from __future__ import annotations

import contextvars
import html as html_module
import re
from urllib.parse import urlsplit

from hearth_daemon.research_url_policy import normalize_research_url

PAGE_READ_NOTE = (
    "I only read the beginning of this page (shortened to fit the context budget)."
)

_TRUNCATION_DISCLOSURE_MARKERS = (
    "shortened",
    "context budget",
    "only read the beginning",
    "truncated",
)


def reply_discloses_page_truncation(reply: str) -> bool:
    lower = (reply or "").lower()
    return any(marker in lower for marker in _TRUNCATION_DISCLOSURE_MARKERS)


def ensure_truncation_disclosed(reply: str, *, page_truncated: bool) -> str:
    """Append a fixed note when a fetched page was cut to the turn budget.

    Called from code after the model runs so disclosure does not depend on the model.
    """
    if not page_truncated or not (reply or "").strip():
        return reply
    if reply_discloses_page_truncation(reply):
        return reply
    text = reply.rstrip()
    sources_tail = re.search(r"\n+Sources:\s", text, re.IGNORECASE)
    if sources_tail is not None:
        idx = sources_tail.start()
        return text[:idx].rstrip() + "\n\n" + PAGE_READ_NOTE + text[idx:]
    return text + "\n\n" + PAGE_READ_NOTE

_TITLE_LINE = re.compile(r"^title:\s*(.+)$", re.IGNORECASE)
_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_titles: contextvars.ContextVar[dict[str, str] | None] = contextvars.ContextVar(
    "hearth_fetched_titles",
    default=None,
)


def note_fetched_title(url: str, title: str) -> None:
    cleaned = " ".join((title or "").split()).strip()
    if not cleaned:
        return
    try:
        key = normalize_research_url(url)
    except ValueError:
        key = url.strip()
    store = _titles.get()
    if store is None:
        store = {}
        _titles.set(store)
    store[key] = cleaned


def fetched_title(url: str) -> str:
    store = _titles.get() or {}
    try:
        key = normalize_research_url(url)
    except ValueError:
        key = url.strip()
    return store.get(key, "")


def host_title(url: str) -> str:
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    return host or url


def split_displayed_page(url: str, raw: str) -> tuple[str, str]:
    """Split a fetched body into a short title and the text shown to the model."""
    text = (raw or "").strip()
    title = fetched_title(url)
    html_title = _HTML_TITLE.search(text)
    if html_title and not title:
        title = " ".join(html_module.unescape(html_title.group(1)).split())
    lines = text.splitlines()
    body_lines = lines
    if lines:
        match = _TITLE_LINE.match(lines[0].strip())
        if match:
            if not title:
                title = match.group(1).strip()
            body_lines = lines[1:]
    body = "\n".join(body_lines).strip()
    if not title:
        title = host_title(url)
    return title, body or text


def format_sources_block(sources: list[str], titles: dict[str, str] | None = None) -> str:
    known = titles or {}
    lines: list[str] = []
    seen: set[str] = set()
    for url in sources:
        try:
            key = normalize_research_url(url)
        except ValueError:
            key = url.strip()
        if not key or key in seen:
            continue
        seen.add(key)
        title = (known.get(url) or known.get(key) or host_title(key)).strip()
        lines.append(f"- {title} ({key})")
    if not lines:
        return ""
    return "Sources:\n" + "\n".join(lines)


def citations_visible(reply: str, sources: list[str], titles: dict[str, str] | None) -> bool:
    lower = (reply or "").lower()
    known = titles or {}
    for url in sources:
        try:
            key = normalize_research_url(url)
        except ValueError:
            key = url.strip()
        if key.lower() not in lower and url.lower() not in lower:
            return False
        title = (known.get(url) or known.get(key) or "").strip().lower()
        if title and title not in lower:
            return False
    return True
