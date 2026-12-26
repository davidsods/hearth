"""Visible title + URL sources for web answers (HEA-72 / HEA-178).

Citation libraries considered and rejected for this path: ragcite, piragi, awresearch,
and rag-citation either cite document ids, need embeddings or a second agent, or are
not on PyPI under MIT/Apache/BSD. This module uses stdlib url parsing only.
"""

from __future__ import annotations

import html as html_module
import re
from urllib.parse import urlsplit

from hearth_nb.research_url_policy import normalize_research_url

PAGE_READ_NOTE = (
    "I only read the beginning of this page (shortened to fit the context budget)."
)

_SOURCES_TAIL_RE = re.compile(r"\n+Sources:\s*.+\Z", re.IGNORECASE | re.DOTALL)
_PAGE = r"(?:the|this) (?:page|article|report|document|page content|page text)"
_PART = r"(?:(?:the )?(?:beginning|opening|first part)|(?:a )?(?:part|portion|partial excerpt))"
_PAGE_READ_DISCLOSURE = re.compile(
    rf"(?:{_PAGE} (?:was|is|has been) (?:shortened|truncated|cut off|only partially (?:read|available))"
    rf"|(?:the rest|(?:a )?part|some) of {_PAGE} (?:was|is) (?:omitted|cut off|unread)"
    rf"|only {_PART} of {_PAGE} (?:was|is) (?:read|available)"
    rf"|(?:i|we) (?:only read|read only|could only read|have only read) {_PART} of {_PAGE}"
    rf"|(?:this is|i had) a partial read of {_PAGE}"
    rf"|(?:i|we) (?:shortened|truncated|cut off) {_PAGE}"
    rf"|(?:i|we) omitted (?:the rest|part|some) of {_PAGE})"
    r"(?: (?:to fit|due to|because of) (?:the |my |our )?(?:context budget|length limits?))?",
    re.IGNORECASE,
)

_NOT_FOUND_REPLY_MARKERS = (
    "could not find",
    "couldn't find",
    "couldn\u2019t find",
    "no reliable answer",
    "do not contain the answer",
    "don't have a summary",
    "do not have a summary",
    "couldn't complete that web lookup",
    "could not fetch",
    "couldn't fetch",
    "couldn\u2019t fetch",
)

_TITLE_LINE = re.compile(r"^title:\s*(.+)$", re.IGNORECASE)
_HTML_TITLE = re.compile(r"<title[^>]*>(.*?)</title>", re.IGNORECASE | re.DOTALL)


def host_title(url: str) -> str:
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    return host or url


def split_displayed_page(url: str, raw: str) -> tuple[str, str]:
    """Split fetched body into a short title and the text shown to the model."""
    text = (raw or "").strip()
    title = ""
    html_title = _HTML_TITLE.search(text)
    if html_title:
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


def _reply_denies_reliable_answer(reply: str) -> bool:
    lower = (reply or "").lower()
    return any(m in lower for m in _NOT_FOUND_REPLY_MARKERS)


def _strip_sources_line(reply: str) -> str:
    return _SOURCES_TAIL_RE.sub("", (reply or "").rstrip()).rstrip()


def is_page_read_disclosure(sentence: str) -> bool:
    """Recognize a statement that the page read was incomplete."""
    sentence = sentence.strip(" \t*_").rstrip(".!")
    return sentence.casefold() == PAGE_READ_NOTE.rstrip(".").casefold() or bool(
        _PAGE_READ_DISCLOSURE.fullmatch(sentence)
    )


def ensure_web_sources_cited(
    reply: str,
    *,
    sources: list[str],
    research_tool_error: bool,
    titles: dict[str, str] | None = None,
    page_truncated: bool = False,
    partial_user_url_failures: bool = False,
) -> str:
    """Web answers name a title and URL for each page that was actually read."""
    if not (reply or "").strip():
        return reply
    if (
        not page_truncated
        and not partial_user_url_failures
        and _reply_denies_reliable_answer(reply)
    ):
        return _strip_sources_line(reply)
    if not sources and not page_truncated:
        return reply
    text = reply.rstrip()
    if page_truncated and not any(
        is_page_read_disclosure(sentence)
        for sentence in re.split(r"(?<=[.!?])\s+|[;\n]+", _strip_sources_line(text))
    ):
        text = _strip_sources_line(text).rstrip() + "\n\n" + PAGE_READ_NOTE
    if not citations_visible(text, sources, titles):
        block = format_sources_block(sources, titles)
        if block:
            text = _strip_sources_line(text).rstrip() + "\n\n" + block
    return text
