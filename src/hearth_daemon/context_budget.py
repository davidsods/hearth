"""Turn token budget: history trim and fetched-page caps (no message logging)."""

from __future__ import annotations

from hearth_daemon.memory import ThreadMessage
from hearth_daemon.thread_history import filter_thread_messages_for_model

TURN_BUDGET_FRACTION = 0.80

# Reserves in tokens (see docs/context-budget.md). Rough planning estimates unless noted.
SYSTEM_PROMPT_RESERVE_TOKENS = 1200
TOOL_SCHEMA_TOKENS_PER_TOOL = 180
MEMORY_RESERVE_TOKENS = 300
HEADROOM_RESERVE_TOKENS = 200
USER_TURN_RESERVE_TOKENS = 150
PAGE_FETCH_RESERVE_TOKENS = 2500

_CHARS_PER_TOKEN_ESTIMATE = 4

_TRUNCATION_NOTE = (
    "\n\n[Content shortened to fit the context budget for this turn.]"
)


def effective_turn_budget_tokens(num_ctx: int) -> int:
    """Max prompt tokens Hearth allows before trimming (80% of context)."""
    if num_ctx < 1:
        return 0
    return int(num_ctx * TURN_BUDGET_FRACTION)


def chars_to_estimated_tokens(chars: int) -> int:
    if chars <= 0:
        return 0
    return (chars + _CHARS_PER_TOKEN_ESTIMATE - 1) // _CHARS_PER_TOKEN_ESTIMATE


def estimated_tokens_to_chars(tokens: int) -> int:
    return max(0, tokens * _CHARS_PER_TOKEN_ESTIMATE)


def history_token_budget(
    num_ctx: int,
    *,
    tool_count: int,
    memory_tokens: int = MEMORY_RESERVE_TOKENS,
    page_fetch_reserve: int | None = None,
) -> int:
    """Tokens remaining for thread history after fixed per-turn reserves."""
    page_reserve = (
        PAGE_FETCH_RESERVE_TOKENS
        if page_fetch_reserve is None
        else max(0, page_fetch_reserve)
    )
    turn_budget = effective_turn_budget_tokens(num_ctx)
    fixed = (
        SYSTEM_PROMPT_RESERVE_TOKENS
        + tool_count * TOOL_SCHEMA_TOKENS_PER_TOOL
        + memory_tokens
        + HEADROOM_RESERVE_TOKENS
        + USER_TURN_RESERVE_TOKENS
        + page_reserve
    )
    return max(0, turn_budget - fixed)


def page_fetch_token_budget(num_ctx: int) -> int:
    """Max tokens for research_web_page body text on one turn."""
    turn_budget = effective_turn_budget_tokens(num_ctx)
    without_page = (
        SYSTEM_PROMPT_RESERVE_TOKENS
        + 15 * TOOL_SCHEMA_TOKENS_PER_TOOL
        + MEMORY_RESERVE_TOKENS
        + HEADROOM_RESERVE_TOKENS
        + USER_TURN_RESERVE_TOKENS
    )
    return max(512, min(PAGE_FETCH_RESERVE_TOKENS, turn_budget - without_page))


def fetched_page_was_truncated(text: str) -> bool:
    lower = (text or "").lower()
    return (
        "content shortened to fit the context budget" in lower
        or "… [truncated]" in (text or "")
        or lower.rstrip().endswith("[truncated]")
    )


def cap_fetched_page_text(text: str, *, max_tokens: int) -> str:
    """Truncate page text to a token budget and append a short note."""
    if max_tokens < 32:
        max_tokens = 32
    max_chars = estimated_tokens_to_chars(max_tokens)
    note_len = len(_TRUNCATION_NOTE)
    if len(text) <= max_chars:
        return text
    keep = max(0, max_chars - note_len)
    return text[:keep].rstrip() + _TRUNCATION_NOTE


def trim_thread_messages_to_budget(
    messages: list[ThreadMessage],
    *,
    token_budget: int,
    poison_filter_limit: int,
    current_user_text: str = "",
) -> tuple[list[ThreadMessage], int, int]:
    """
    Drop oldest turns until estimated history tokens fit the budget.

    Returns (messages, estimated_tokens, dropped_turns).
    """
    if token_budget <= 0:
        return [], 0, len(messages)

    filtered = filter_thread_messages_for_model(
        messages,
        limit=poison_filter_limit,
        current_user_text=current_user_text,
    )
    est = _estimate_thread_tokens(filtered)
    dropped = 0
    working = list(filtered)
    while est > token_budget and len(working) > 0:
        working.pop(0)
        dropped += 1
        est = _estimate_thread_tokens(working)
    return working, est, dropped


def _estimate_thread_tokens(messages: list[ThreadMessage]) -> int:
    return sum(chars_to_estimated_tokens(len(m.content)) for m in messages)


def max_tool_count_for_profile(tool_profile: str) -> int:
    from hearth_daemon.tool_prepare import MAX_OFFERED_TOOLS_PER_TURN

    if tool_profile == "none":
        return 0
    return MAX_OFFERED_TOOLS_PER_TURN


# Document turns advertise no tools, so this reserve does not include tool schemas.
DOCUMENT_EXCERPT_MAX_TOKENS = 1500


def document_excerpt_token_budget(num_ctx: int) -> int:
    """Max tokens for one inbound-document excerpt on a tool-free turn."""
    turn_budget = effective_turn_budget_tokens(num_ctx)
    fixed = (
        SYSTEM_PROMPT_RESERVE_TOKENS
        + MEMORY_RESERVE_TOKENS
        + HEADROOM_RESERVE_TOKENS
        + USER_TURN_RESERVE_TOKENS
    )
    room = max(256, turn_budget - fixed)
    return min(DOCUMENT_EXCERPT_MAX_TOKENS, room)


def document_excerpt_char_budget(num_ctx: int) -> int:
    return estimated_tokens_to_chars(document_excerpt_token_budget(num_ctx))
