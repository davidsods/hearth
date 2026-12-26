"""Relevance-based excerpting for long fetched pages (HEA-219; stdlib BM25 only)."""

from __future__ import annotations

import contextvars
from contextvars import Token
from typing import Self, Tuple, cast

from nanobot.agent.tools.base import ToolResult

from hearth_nb.context_budget import FETCH_TRUNCATION_NOTE, page_fetch_char_budget
from hearth_nb.documents.extract import split_segments
from hearth_nb.documents.retrieve import bm25_top_segment_indices
from hearth_nb.flags import flag_env_value
from hearth_nb.web_content_sanitize import (
    PAGE_EMPTY_TOOL_ERROR,
    PAGE_FILTERED_TOOL_ERROR,
    adopt_research_page_for_tool,
    page_plaintext_from_tool_payload,
)

HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV = "HEARTH_NB_FETCH_RELEVANCE_ENABLED"
HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV = "HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED"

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
    return flag_env_value(HEARTH_NB_FETCH_RELEVANCE_ENABLED_ENV)


def page_context_truncation_enabled() -> bool:
    return flag_env_value(HEARTH_NB_PAGE_CONTEXT_TRUNCATION_ENABLED_ENV)


class FetchedPageToolResult(ToolResult):
    """Model-visible text with a truncation bit set only by the page cutter."""

    truncated: bool

    def __new__(cls, content: str, *, truncated: bool = False) -> Self:
        result = cast(Self, super().__new__(cls, content))
        result.truncated = truncated
        return result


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
    keep_ranked_opening: bool = False,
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
            # Keep the opening when the highest-ranked block is itself the page head.
            if block in ranked_chunks and not (keep_ranked_opening and block.startswith(head)):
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
    fetch_truncated: bool = False,
) -> FetchedPageToolResult:
    """Sanitize and cap a model-facing page, optionally selecting relevant excerpts."""
    wrapped = adopt_research_page_for_tool(url, body)
    if wrapped in (PAGE_EMPTY_TOOL_ERROR, PAGE_FILTERED_TOOL_ERROR):
        return FetchedPageToolResult(wrapped)
    relevance = fetch_relevance_enabled()
    context_truncation = page_context_truncation_enabled()
    if _FULL_PAGE_REQUESTED.get() or not (relevance or context_truncation):
        return FetchedPageToolResult(wrapped, truncated=fetch_truncated)

    plain = page_plaintext_from_tool_payload(wrapped)
    ctx = num_ctx if num_ctx is not None else turn_num_ctx_for_fetch()
    max_chars = page_fetch_char_budget(ctx)
    if len(plain) <= max_chars:
        return FetchedPageToolResult(wrapped, truncated=fetch_truncated)

    if relevance:
        query = user_query if user_query is not None else turn_user_query_for_fetch()
        excerpt, truncated = select_relevant_fetch_excerpt(
            plain, query, max_chars=max_chars, keep_ranked_opening=context_truncation,
        )
    else:
        room = max_chars - len(FETCH_TRUNCATION_NOTE)
        excerpt = plain[:room].rstrip() + FETCH_TRUNCATION_NOTE
        truncated = True

    return FetchedPageToolResult(adopt_research_page_for_tool(url, excerpt), truncated=truncated or fetch_truncated)
