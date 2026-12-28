"""Main-content text, diff excerpt and number reading for page watches (HEA-88).

Stdlib ``html.parser`` and ``difflib``, following changedetection.io's approach
(strip page chrome, compare normalized lines). trafilatura and changedetection.io
(both Apache-2.0) are not pinned, so they are not imported.
"""

from __future__ import annotations

import difflib
import re
from html.parser import HTMLParser

from hearth_nb.watch.privacy import redact_watch_text

_MAX_CHARS = 100_000
_DROP = frozenset({"script", "style", "noscript", "template", "svg", "head", "s", "del", "strike"})
_CHROME = frozenset({"nav", "header", "footer", "aside"})  # kept inside <main>/<article>
_VOID = frozenset("area base br col embed hr img input link meta source track wbr".split())
_INLINE = frozenset("a abbr b bdi code em font i mark small span strong sub sup u".split())
_NUM = r"\d+(?:,\d{3})*(?:\.\d+)?"
_PRICE = re.compile(rf"[$£€]\s?({_NUM})|({_NUM})\s?(?:USD|EUR|GBP)\b")
_SOLD_OUT = re.compile(r"out of stock|sold out|currently unavailable|not (?:in stock|available)|back in stock soon")
_BUYABLE = re.compile(r"\bin stock\b|\badd to (?:cart|bag|basket)\b|\bbuy now\b")


class _Text(HTMLParser):
    def __init__(self, excluded_tags: frozenset[str]) -> None:
        super().__init__()
        self.excluded_tags = _DROP | excluded_tags
        self.stack: list[str] = []
        self.parts: dict[str, list[str]] = {"all": [], "main": [], "article": []}

    def _emit(self, text: str) -> None:
        if any(t in self.excluded_tags for t in self.stack):
            return
        content = [t for t in ("main", "article") if t in self.stack]
        if not content and any(t in _CHROME for t in self.stack):
            return
        for key in ("all", *content):
            self.parts[key].append(text)

    def handle_starttag(self, tag: str, attrs: list) -> None:
        if tag not in _INLINE:
            self._emit("\n")
        if tag not in _VOID:
            self.stack.append(tag)
            if "blockquote" in self.excluded_tags and any(
                name == "class" and {"gmail_quote", "yahoo_quoted", "moz-cite-prefix"} & set((value or "").casefold().split())
                or name == "id" and (value or "").casefold() in {"divrplyfwdmsg", "appendonsend"}
                for name, value in attrs
            ):
                self.stack.append("blockquote")

    def handle_endtag(self, tag: str) -> None:
        if tag in self.stack:
            del self.stack[len(self.stack) - 1 - self.stack[::-1].index(tag) :]
        if tag not in _INLINE:
            self._emit("\n")

    def handle_data(self, data: str) -> None:
        self._emit(re.sub(r"\s+", " ", data))


def _clip(text: str, limit: int) -> str:
    """Cut at whitespace, so a token (or a redaction placeholder) is never split."""
    if len(text) <= limit:
        return text
    head = text[: limit + 1]
    return head[: max(head.rfind(" "), head.rfind("\n"), 0)]


def main_text(html: str, *, excluded_tags: frozenset[str] = frozenset(), min_share: float = 0.0) -> str:
    """Redacted readable lines of the page: ``<main>``, else ``<article>``, else the body.

    ``min_share`` skips a ``<main>`` or ``<article>`` that holds less than that share of the page's text.
    """
    if "<" in html:
        parser = _Text(excluded_tags)
        parser.feed(html)
        parser.close()
        texts = {key: "".join(parts) for key, parts in parser.parts.items()}
        least = min_share * len("".join(texts["all"].split()))
        for key in ("main", "article", "all"):
            html = texts[key]
            if html.strip() and len("".join(html.split())) >= least:
                break
    lines = (" ".join(line.split()) for line in html.splitlines())
    text = "\n".join(line for line in lines if line)
    # Redact before the final cut. The wider first cut only bounds regex time on huge pages.
    return _clip(redact_watch_text(_clip(text, 2 * _MAX_CHARS)), _MAX_CHARS)


def read_number(text: str, *, price: bool) -> float | None:
    """First price (currency amount) or first number in the main content."""
    match = (_PRICE if price else re.compile(f"({_NUM})")).search(text)
    if match is None:
        return None
    return float(next(g for g in match.groups() if g).replace(",", ""))


def has_phrase(text: str, phrase: str) -> bool:
    return " ".join(phrase.split()).casefold() in " ".join(text.split()).casefold()


def looks_in_stock(text: str) -> bool:
    low = " ".join(text.split()).casefold()
    return not _SOLD_OUT.search(low) and bool(_BUYABLE.search(low))


def diff_excerpt(old: str, new: str, *, limit: int = 6) -> str:
    out: list[str] = []
    for line in difflib.unified_diff(old.splitlines(), new.splitlines(), lineterm="", n=0):
        if line[:1] in "+-" and not line.startswith(("+++", "---")):
            label = "Added" if line[0] == "+" else "Removed"
            out.append(f"{label}: {line[1:161]}")
    return "\n".join(out[:limit])
