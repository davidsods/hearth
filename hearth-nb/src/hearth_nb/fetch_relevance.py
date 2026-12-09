"""Relevance-based excerpting for long fetched pages (HEA-219; stdlib BM25 only)."""

from __future__ import annotations

import contextvars
import os
from contextvars import Token
from typing import Tuple

from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE, page_fetch_char_budget
from hearth_nb.documents.extract import split_segments
from hearth_nb.documents.retrieve import bm25_top_segment_indices
from hearth_nb.web_content_sanitize import (
    PAGE_EMPTY_TOOL_ERROR,
    PAGE_FILTERED_TOOL_ERROR,
    adopt_research_page_for_tool,
    page_plaintext_from_tool_payload,
)

HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV = "HEARTH_NB_FETCH_RELEVANCE_ENABLED"

_FETCH_HEAD_CHARS = 480
_FETCH_CHUNK_TOP_K = 6
_OMIT_MARKER = "\n\n[… portions of the page omitted …]\n\n"

# Set by meal planning while it prefetches a recipe page: it needs every ingredient line,
# so the relevance excerpt (sized for the model context) is skipped. Sanitizing still runs.
_FULL_PAGE_REQUESTED: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "hearth_nb_fetch_full_page",
    default=False,
)


def request_full_fetched_page() -> Token[bool]:
    return _FULL_PAGE_REQUESTED.set(True)


def reset_full_fetched_page(token: Token[bool]) -> None:
    _FULL_PAGE_REQUESTED.reset(token)


_TURN_USER_QUERY: contextvars.ContextVar[str] = contextvars.ContextVar(
    "hearth_nb_fetch_user_query",
    default="",
)
_TURN_NUM_CTX: contextvars.ContextVar[int] = contextvars.ContextVar(
    "hearth_nb_fetch_num_ctx",
    default=8192,
)


def fetch_relevance_enabled() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV)


def bind_fetch_turn_context(*, user_query: str, num_ctx: int) -> Tuple[Token[str], Token[int]]:
    return _TURN_USER_QUERY.set(user_query), _TURN_NUM_CTX.set(num_ctx)


def reset_fetch_turn_context(tokens: Tuple[Token[str], Token[int]]) -> None:
    _TURN_USER_QUERY.reset(tokens[0])
    _TURN_NUM_CTX.reset(tokens[1])


def turn_user_query_for_fetch() -> str:
    return _TURN_USER_QUERY.get()


def turn_num_ctx_for_fetch() -> int:
    return _TURN_NUM_CTX.get()


def select_relevant_fetch_excerpt(
    plain: str,
    user_query: str,
    *,
    max_chars: int,
) -> tuple[str, bool]:
    """Pick a short head plus BM25-ranked chunks that fit ``max_chars``."""
    text = (plain or "").strip()
    if max_chars < 128:
        max_chars = 128
    if len(text) <= max_chars:
        return text, False

    budget = max(64, max_chars - len(FETCH_TRUNCATION_NOTE))
    segments = split_segments(text)
    top = bm25_top_segment_indices(user_query, segments, top_k=_FETCH_CHUNK_TOP_K)
    head_limit = min(_FETCH_HEAD_CHARS, max(120, budget // 6)) if top else _FETCH_HEAD_CHARS
    head = text[:head_limit].rstrip()

    ranked_chunks: list[str] = []
    for idx in top:
        chunk = segments[idx].strip()
        if chunk and chunk not in ranked_chunks:
            ranked_chunks.append(chunk)
    for idx in sorted(set(top)):
        chunk = segments[idx].strip()
        if chunk and chunk not in ranked_chunks:
            ranked_chunks.append(chunk)

    pick_order: list[str] = list(ranked_chunks)
    if head:
        pick_order.append(head)

    picked: list[str] = []
    used = 0
    for block in pick_order:
        sep = len(_OMIT_MARKER) if picked else 0
        room = budget - used - sep
        if room <= 0:
            break
        if len(block) <= room:
            if sep:
                used += sep
            picked.append(block)
            used += len(block)
            continue
        if not picked:
            if block in ranked_chunks:
                picked.append(block[-room:].strip())
            else:
                picked.append(block[:room].rstrip())
        break

    if not picked:
        return text[:budget].rstrip() + FETCH_TRUNCATION_NOTE, True

    show_head_first = bool(head and head in picked)
    body_chunks = [chunk for chunk in picked if chunk != head]
    if show_head_first and body_chunks:
        ordered = [head, *body_chunks]
    elif body_chunks:
        ordered = body_chunks
    else:
        ordered = picked
    merged = _OMIT_MARKER.join(ordered)
    if len(merged) > budget:
        merged = merged[:budget].rstrip()
    return merged + FETCH_TRUNCATION_NOTE, True


def prepare_fetched_page_tool_payload(
    url: str,
    body: str,
    *,
    user_query: str | None = None,
    num_ctx: int | None = None,
) -> str:
    """Sanitize like ``adopt_research_page_for_tool``; optionally relevance-cap long pages."""
    if not fetch_relevance_enabled() or _FULL_PAGE_REQUESTED.get():
        return adopt_research_page_for_tool(url, body)

    wrapped = adopt_research_page_for_tool(url, body)
    if wrapped in (PAGE_EMPTY_TOOL_ERROR, PAGE_FILTERED_TOOL_ERROR):
        return wrapped

    plain = page_plaintext_from_tool_payload(wrapped)
    query = user_query if user_query is not None else turn_user_query_for_fetch()
    ctx = num_ctx if num_ctx is not None else turn_num_ctx_for_fetch()
    max_chars = page_fetch_char_budget(ctx)
    if len(plain) <= max_chars:
        return wrapped

    excerpt, _partial = select_relevant_fetch_excerpt(plain, query, max_chars=max_chars)
    if excerpt.strip() == plain.strip():
        return wrapped

    return adopt_research_page_for_tool(url, excerpt)