"""Context budget trimming and page caps."""

from __future__ import annotations

from hearth_daemon.context_budget import (
    cap_fetched_page_text,
    effective_turn_budget_tokens,
    history_token_budget,
    trim_thread_messages_to_budget,
)
from hearth_daemon.memory import ThreadMessage


def _msg(content: str, mid: int) -> ThreadMessage:
    return ThreadMessage(id=mid, role="user", content=content, created_at="2026-01-01T00:00:00Z")  # type: ignore[arg-type]


def test_eighty_percent_turn_budget() -> None:
    assert effective_turn_budget_tokens(8192) == 6553


def test_trim_drops_oldest_first() -> None:
    thread = [
        _msg("a" * 400, 1),
        _msg("b" * 400, 2),
        _msg("c" * 400, 3),
    ]
    trimmed, est, dropped = trim_thread_messages_to_budget(
        thread, token_budget=120, poison_filter_limit=12
    )
    assert dropped >= 1
    assert len(trimmed) >= 1
    assert trimmed[-1].content == "c" * 400
    assert est <= 120


def test_page_cap_appends_note() -> None:
    long_text = "word " * 5000
    capped = cap_fetched_page_text(long_text, max_tokens=100)
    assert len(capped) < len(long_text)
    assert "context budget" in capped.lower()


def test_fetch_truncation_marker_detected() -> None:
    from hearth_daemon.context_budget import fetched_page_was_truncated

    assert fetched_page_was_truncated("hello\n… [truncated]")
    assert fetched_page_was_truncated("tail [truncated]")


def test_history_budget_positive_on_48k() -> None:
    budget = history_token_budget(32768, tool_count=15)
    assert budget > 5000