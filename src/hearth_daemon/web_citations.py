"""Visible title + URL sources for web and pasted-URL answers (HEA-72).

Citation libraries (ragcite, piragi, awresearch, rag-citation) do not fit: they
cite document ids, need embeddings or a second agent, or are not on PyPI.
Titles come from trafilatura metadata or the page; URLs are pages actually fetched.

The truncation note quotes the page opening. Sentence boundaries come from
lede (Apache-2.0); see docs/build-vs-buy.md. Only the first sentence is quoted,
so text past the context cap cannot leak into the reply.
"""

from __future__ import annotations

import contextvars
import html as html_module
import re
from urllib.parse import urlsplit

from lede.sentences import split_sentences

from hearth_daemon.research_url_policy import normalize_research_url
from hearth_daemon.web_content_sanitize import sanitize_fetched_page_body

PAGE_READ_NOTE = (
    "I only read the beginning of this page (shortened to fit the context budget)."
)

_OPENING_QUOTE_LIMIT = 240

_TRUNCATION_DISCLOSURE_MARKERS = (
    "shortened",
    "context budget",
    "only read the beginning",
    "truncated",
)

_TRUNCATION_TAILS = (
    "[Content shortened",
    "… [truncated]",
    "[truncated]",
)

_MD_HEADING = re.compile(r"^#{1,6}\s+(.+)$")
_HTML_HEADING = re.compile(r"^<h[1-3][^>]*>(.*?)</h[1-3]>$", re.IGNORECASE)
_TITLE_LINE = re.compile(r"^title:\s*(.+)$", re.IGNORECASE)


def reply_discloses_page_truncation(reply: str) -> bool:
    lower = (reply or "").lower()
    return any(marker in lower for marker in _TRUNCATION_DISCLOSURE_MARKERS)


def _without_truncation_tail(text: str) -> str:
    raw = text or ""
    cut = len(raw)
    for marker in _TRUNCATION_TAILS:
        idx = raw.find(marker)
        if idx != -1:
            cut = min(cut, idx)
    return raw[:cut].strip()


def _is_host_label(value: str) -> bool:
    text = (value or "").strip()
    return bool(text) and " " not in text and "." in text


def _split_opening_heading(raw: str) -> tuple[str, str]:
    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()]
    if not lines:
        return "", ""
    first = lines[0]
    rest = "\n".join(lines[1:]).strip()
    title = _TITLE_LINE.match(first)
    if title:
        return title.group(1).strip(), rest
    markdown = _MD_HEADING.match(first)
    if markdown:
        return markdown.group(1).strip(), rest
    html_heading = _HTML_HEADING.match(first)
    if html_heading:
        return " ".join(html_module.unescape(html_heading.group(1)).split()), rest
    return "", raw


def _first_sentence(text: str) -> str:
    if not (text or "").strip():
        return ""
    for sentence in split_sentences(text):
        cleaned = " ".join(sentence.split()).strip()
        if cleaned and not cleaned.lower().startswith("[content shortened"):
            return cleaned
    return ""


def page_opening_quote(text: str, *, limit: int = _OPENING_QUOTE_LIMIT) -> str:
    """First heading or opening sentence of a fetched page.

    Stops at the first sentence so a later unread tail is not quoted.
    """
    raw = _without_truncation_tail(text)
    if not raw:
        return ""
    heading, body = _split_opening_heading(raw)
    if _is_host_label(heading):
        heading = ""
    source = body if body else ("" if heading else raw)
    sentence = _first_sentence(source)
    if heading and sentence and heading.lower() not in sentence.lower():
        if heading.endswith((".", "!", "?")):
            quote = f"{heading} {sentence}"
        else:
            quote = f"{heading}. {sentence}"
    else:
        quote = sentence or heading
    quote = " ".join(quote.split()).strip()
    if len(quote) > limit:
        quote = quote[: limit - 1].rstrip() + "…"
    if not quote or not sanitize_fetched_page_body(quote).strip():
        return ""
    return quote


def _insert_before_sources(reply: str, note: str) -> str:
    text = reply.rstrip()
    sources_tail = re.search(r"\n+Sources:\s", text, re.IGNORECASE)
    if sources_tail is not None:
        idx = sources_tail.start()
        return text[:idx].rstrip() + "\n\n" + note + text[idx:]
    return text + "\n\n" + note


def ensure_truncation_disclosed(
    reply: str,
    *,
    page_truncated: bool,
    page_text: str = "",
) -> str:
    """Append a fixed note when a fetched page was cut to the turn budget.

    Called from code after the model runs so disclosure does not depend on the model.
    When page text is available, the note quotes the opening so a small model
    cannot summarize only the filler that follows it.
    """
    if not page_truncated or not (reply or "").strip():
        return reply
    opening = page_opening_quote(page_text)
    text = reply.rstrip()
    disclosed = reply_discloses_page_truncation(text)
    has_opening = bool(opening) and opening.lower() in text.lower()
    if disclosed and (not opening or has_opening):
        return reply
    if disclosed and opening and not has_opening:
        return _insert_before_sources(text, f"It opens with: {opening}")
    if has_opening or not opening:
        note = PAGE_READ_NOTE
    else:
        note = f"{PAGE_READ_NOTE} It opens with: {opening}"
    return _insert_before_sources(text, note)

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
