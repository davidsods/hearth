"""Document excerpt budget (subset of ``hearth_daemon.context_budget``)."""

from __future__ import annotations

TURN_BUDGET_FRACTION = 0.80

SYSTEM_PROMPT_RESERVE_TOKENS = 1200
MEMORY_RESERVE_TOKENS = 300
HEADROOM_RESERVE_TOKENS = 200
USER_TURN_RESERVE_TOKENS = 150

_CHARS_PER_TOKEN_ESTIMATE = 4

DOCUMENT_EXCERPT_MAX_TOKENS = 1500


def effective_turn_budget_tokens(num_ctx: int) -> int:
    if num_ctx < 1:
        return 0
    return int(num_ctx * TURN_BUDGET_FRACTION)


def estimated_tokens_to_chars(tokens: int) -> int:
    return max(0, tokens * _CHARS_PER_TOKEN_ESTIMATE)


def document_excerpt_token_budget(num_ctx: int) -> int:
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