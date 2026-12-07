"""Lightweight in-process passage scoring for document Q&A (stdlib only).

Uses a compact Okapi-style BM25 over segment texts — no third-party deps
(MIT/Apache-friendly; avoids GPL rank_bm25).
"""

from __future__ import annotations

import math
import re
from collections import Counter

_TOKEN_RE = re.compile(r"[a-zA-Z][a-zA-Z0-9_-]{2,}")


def tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall((text or "").lower())


def bm25_best_segment_index(
    query: str,
    segments: tuple[str, ...] | list[str],
    *,
    k1: float = 1.2,
    b: float = 0.75,
) -> int | None:
    """Return the segment index with highest BM25 score for the query, or None."""
    if not segments:
        return None
    q_tokens = tokenize(query)
    if not q_tokens:
        return None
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
    best = max(range(len(scores)), key=lambda i: scores[i])
    if scores[best] <= 0:
        return None
    return best