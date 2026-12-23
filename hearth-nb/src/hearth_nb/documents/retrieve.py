"""Lightweight in-process passage scoring for document Q&A and web fetch (stdlib only).

Uses a compact Okapi-style BM25 over segment texts — no third-party deps
(MIT/Apache-friendly; avoids GPL rank_bm25).
"""

from __future__ import annotations

import math
import re
from collections import Counter

_TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{2,}")
_SECTION_LABEL = r"section[ \t]+#?[ \t]*(?P<number>[0-9]+(?:\.[0-9]+)*|[ivxlc]+)(?!\w|\.[0-9])"
_SECTION_REFERENCE = re.compile(r"\b" + _SECTION_LABEL, re.IGNORECASE)
_SECTION_HEADING = re.compile(
    r"^[ \t]*(?P<markdown>#{1,6}[ \t]+)?" + _SECTION_LABEL + r"(?P<title>[^\r\n]*)",
    re.IGNORECASE | re.MULTILINE,
)
_TOC_LEADERS = re.compile(r"(?:\.[ \t]*){2,}(?:\d+[ \t]*)?$")
_PAGE_NUMBER_SUFFIX = re.compile(r"[ \t]+\d+[ \t]*$")
_CONTENTS_HEADER = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]*)?(?:table[ \t]+of[ \t]+)?contents[ \t]*:?[ \t]*$", re.IGNORECASE
)
# A title number followed by a page number, as in "Section 3: Phase 2 9".
_NUMBERED_TITLE_PAGE = re.compile(r"\d[ \t]+\d+[ \t]*$")
_TRAILING_PAGE = re.compile(r"(?:(?:\.[ \t]*){2,}\d*|[ \t]+\d+)[ \t]*$")
_WORD_BEFORE_NUMBER = re.compile(r"([A-Za-z]+)[ \t]+\d+[ \t]*$")


def _is_contents_entry(line: str) -> bool:
    heading = _SECTION_HEADING.match(line)
    return heading is not None and bool(
        _TOC_LEADERS.search(heading["title"]) or _PAGE_NUMBER_SUFFIX.search(heading["title"])
    )


def _contents_block_starts(document: str) -> set[int]:
    """Start offsets of lines inside a Contents block, found in one forward pass."""
    listed: set[int] = set()
    in_contents = False
    offset = 0
    for line in document.splitlines(keepends=True):
        text = line.rstrip("\r\n")
        if _CONTENTS_HEADER.match(text):
            in_contents = True
        elif in_contents and text.strip():
            if _is_contents_entry(text):
                listed.add(offset)
            else:
                in_contents = False
        offset += len(line)
    return listed


def _standalone_toc_starts(document: str, found: list[re.Match[str]]) -> set[int]:
    """Entries of a contents list that has no "Contents" header, found in one pass.

    A single "Section 3: Overview 12" is indistinguishable from a heading, so only a run
    of at least three adjacent section lines (blank lines between, no prose) whose trailing
    numbers strictly increase counts. A run whose trailing numbers all equal the section
    numbers ("Section 2: Phase 2") is an outline of numbered titles, not page numbers.
    """
    listed: set[int] = set()
    run: list[tuple[re.Match[str], int]] = []

    def flush() -> None:
        if len(run) >= 3 and any(int(page) != _section_ordinal(h) for h, page in run):
            listed.update(h.start() for h, _ in run)
        run.clear()

    previous_end = 0
    for heading in found:
        trailing = _PAGE_NUMBER_SUFFIX.search(heading["title"])
        page = int(trailing.group().strip()) if trailing else None
        adjacent = not document[previous_end : heading.start()].strip()
        if page is None or _TOC_LEADERS.search(heading["title"]):
            flush()
        elif run and adjacent and page > run[-1][1]:
            run.append((heading, page))
        else:
            flush()
            run.append((heading, page))
        previous_end = heading.end()
    flush()
    return listed


def _section_ordinal(heading: re.Match[str]) -> int:
    first = heading["number"].split(".", 1)[0]
    return int(first) if first.isdigit() else -1


def _names_page_number(heading: re.Match[str]) -> bool:
    """A plural word before a trailing number reads as a contents entry, as in "Facilities 14"."""
    word = _WORD_BEFORE_NUMBER.search(heading["title"])
    return word is not None and word[1].casefold().endswith("s") and not word[1].casefold().endswith("ss")


def _title_words(title: str) -> str:
    return " ".join(re.findall(r"\w+", title.casefold()))


def _looks_like_heading(heading: re.Match[str], *, toc_entry: bool = False) -> bool:
    suffix = heading["title"]
    # Dot leaders mark a contents entry. A bare trailing number is a page number when the
    # line is a contents entry; otherwise it is part of the title, as in "Section 3: Phase 2".
    if (
        _TOC_LEADERS.search(suffix)
        or _NUMBERED_TITLE_PAGE.search(suffix)
        or (_PAGE_NUMBER_SUFFIX.search(suffix) and toc_entry)
    ):
        return False
    title = suffix.strip()
    if not title or heading["markdown"] or re.match(r"^(?:[:–—-]|\.(?:\s|$))", title):
        return True
    return title[0].isupper() and not title.endswith((".", "?", "!"))


def section_bounds(
    query: str, document: str, *, bounded: bool = True
) -> tuple[int, int] | None:
    """Find a requested heading and, when bounded, stop at a new top-level section."""
    requested = {match["number"].casefold() for match in _SECTION_REFERENCE.finditer(query)}
    if len(requested) != 1:
        return None
    (number,) = requested
    top_level = number.split(".", 1)[0]
    first_match = None
    found = list(_SECTION_HEADING.finditer(document))
    listed = _contents_block_starts(document) | _standalone_toc_starts(document, found)
    later_titles: set[tuple[str, str]] = set()
    repeated = [False] * len(found)
    for index in range(len(found) - 1, -1, -1):
        heading = found[index]
        # Compare against the later heading's full title, so "Phase 2" does not match "Phase 3".
        without_page = _title_words(_TRAILING_PAGE.sub("", heading["title"]))
        repeated[index] = (heading["number"].casefold(), without_page) in later_titles
        if _looks_like_heading(heading):
            key = (heading["number"].casefold(), _title_words(heading["title"]))
            later_titles.add(key)
    is_heading = [
        _looks_like_heading(
            heading,
            toc_entry=(
                heading.start() in listed or repeated[index] or _names_page_number(heading)
            ),
        )
        for index, heading in enumerate(found)
    ]
    numbers = [heading["number"].casefold() for heading in found]
    for index, heading in enumerate(found):
        if numbers[index] != number:
            continue
        if not bounded:
            return heading.start(), len(document)
        if first_match is None:
            first_match = heading.start()
        if is_heading[index]:
            for following_index in range(index + 1, len(found)):
                following_number = numbers[following_index]
                if (
                    following_number != top_level
                    and "." not in following_number
                    and is_heading[following_index]
                ):
                    return heading.start(), found[following_index].start()
            return heading.start(), len(document)
    if first_match is not None:
        return first_match, len(document)
    return None


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def _bm25_scores(
    query: str,
    segments: tuple[str, ...] | list[str],
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> list[float]:
    if not segments:
        return []
    q_tokens = tokenize(query)
    if not q_tokens:
        return [0.0] * len(segments)
    docs = [tokenize(seg) for seg in segments]
    lengths = [len(d) for d in docs]
    avgdl = sum(lengths) / max(1, len(lengths))
    df: Counter[str] = Counter()
    for doc in docs:
        df.update(set(doc))
    n_docs = len(docs)
    scores: list[float] = []
    for doc, doc_len in zip(docs, lengths, strict=True):
        tf = Counter(doc)
        score = 0.0
        for term in q_tokens:
            if term not in tf:
                continue
            freq = tf[term]
            idf = math.log(1.0 + (n_docs - df[term] + 0.5) / (df[term] + 0.5))
            denom = freq + k1 * (1.0 - b + b * doc_len / max(1.0, avgdl))
            score += idf * (freq * (k1 + 1.0)) / max(1.0, denom)
        scores.append(score)
    return scores


_DEFINITION_LINE = re.compile(
    r"^[ \t]*(?:[-*+][ \t]+)?(?:(?:the|a|an)[ \t]+)?"
    r"(?P<label>[^\r\n:;=,.!?]+?)(?:[ \t]+is[ \t]+|[ \t]*[:=][ \t]*)"
    r"(?P<value>[^\r\n]+)$",
    re.IGNORECASE,
)


def section_passage_rank_keys(query: str, passages: list[str]) -> list[tuple[bool, float]]:
    """Prefer a matching definition before comparing BM25 within a document section."""
    terms = set(tokenize(query))
    width = min(2, len(terms))
    result: list[tuple[bool, float]] = []
    for passage, score in zip(passages, _bm25_scores(query, passages), strict=True):
        definition = _DEFINITION_LINE.fullmatch(passage)
        label = tokenize(definition["label"]) if definition else []
        # Compare the subject, not the value or incidental mentions later in the label.
        # A single shared word isn't enough to boost a longer, unrelated label.
        subject = set(label[:width])
        preferred = bool(
            definition
            and width
            and len(subject) == width
            and subject <= terms
            and re.search(r"\w", definition["value"])
        )
        result.append((preferred, score))
    return result


def bm25_best_segment_index(
    query: str,
    segments: tuple[str, ...] | list[str],
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> int | None:
    """Return the segment index with highest BM25 score for the query, or None."""
    scores = _bm25_scores(query, segments, k1=k1, b=b)
    if not scores:
        return None
    best = max(range(len(scores)), key=lambda i: scores[i])
    if scores[best] <= 0:
        return None
    return best


def bm25_top_segment_indices(
    query: str,
    segments: tuple[str, ...] | list[str],
    *,
    top_k: int = 5,
    k1: float = 1.2,
    b: float = 0.75,
) -> list[int]:
    """Segment indices with highest BM25 scores (descending), omitting zero scores."""
    if top_k < 1 or not segments:
        return []
    scores = _bm25_scores(query, segments, k1=k1, b=b)
    ranked = sorted(
        ((idx, score) for idx, score in enumerate(scores) if score > 0),
        key=lambda pair: (-pair[1], pair[0]),
    )
    return [idx for idx, _ in ranked[:top_k]]
