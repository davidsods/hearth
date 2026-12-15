"""Lightweight in-process passage scoring for document Q&A and web fetch (stdlib only).

Uses a compact Okapi-style BM25 over segment texts — no third-party deps
(MIT/Apache-friendly; avoids GPL rank_bm25).
"""

from __future__ import annotations

import math
import re
from collections import Counter

_TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{2,}")
_SECTION_LABEL = r"section[ \t]+#?[ \t]*([0-9]+(?:\.[0-9]+)*|[ivxlc]+)(?!\w|\.[0-9])"
_SECTION_REFERENCE = re.compile(r"\b" + _SECTION_LABEL, re.IGNORECASE)
_SECTION_HEADING = re.compile(
    r"^[ \t]*(?:#{1,6}[ \t]+)?" + _SECTION_LABEL, re.IGNORECASE | re.MULTILINE
)


def section_bounds(query: str, document: str) -> tuple[int, int] | None:
    """Find the requested section from its heading up to the next heading."""
    requested = {match.group(1).casefold() for match in _SECTION_REFERENCE.finditer(query)}
    if len(requested) != 1:
        return None
    (number,) = requested
    headings = _SECTION_HEADING.finditer(document)
    for heading in headings:
        if heading.group(1).casefold() == number:
            following = next(headings, None)
            return heading.start(), following.start() if following else len(document)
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
