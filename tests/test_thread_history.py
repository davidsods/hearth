"""Thread history hygiene for small models."""

from __future__ import annotations

from hearth_daemon.memory import ThreadMessage
from hearth_daemon.thread_history import (
    build_model_message_history,
    filter_thread_messages_for_model,
    is_poisoned_assistant_turn,
)


def _msg(role: str, content: str, mid: int) -> ThreadMessage:
    return ThreadMessage(id=mid, role=role, content=content, created_at="2026-01-01T00:00:00Z")  # type: ignore[arg-type]


def test_poisoned_tool_error_assistant() -> None:
    assert is_poisoned_assistant_turn(
        "TOOL_ERROR: research_web_page is only for explicit web lookup requests."
    )


def test_poisoned_narration_assistant() -> None:
    assert is_poisoned_assistant_turn(
        "It seems that the research_web_page tool can only be used for explicit web lookup."
    )


def test_fixture_exact_reply_not_stripped_from_user_history() -> None:
    thread = [
        _msg("user", "Reply with exactly: hearth-e2e-ok3", 1),
        _msg("assistant", "hearth-e2e-ok3", 2),
        _msg("user", "What is on my calendar tomorrow?", 3),
    ]
    kept = filter_thread_messages_for_model(thread, limit=12)
    assert len(kept) == 3
    history = build_model_message_history(
        thread[:-1],
        tool_profile="none",
        omit_history=False,
        limit=12,
    )
    assert len(history) == 2


def test_stub_calendar_route_replays_poisoned_fixture_when_not_omitted() -> None:
    from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE

    thread = [
        _msg(role, content, i + 1)
        for i, (role, content) in enumerate(POISONED_THREAD_FIXTURE)
    ]
    thread.append(_msg("user", "What is on my calendar tomorrow?", 99))
    history = build_model_message_history(
        thread[:-1],
        tool_profile="none",
        omit_history=False,
        limit=12,
    )
    assert len(history) >= 2
    flattened = " ".join(
        getattr(p, "content", "") or ""
        for m in history
        for p in getattr(m, "parts", []) or []
    )
    assert "hearth-e2e-ok3" in flattened


def test_filter_drops_poisoned_assistant() -> None:
    thread = [
        _msg("user", "hello", 1),
        _msg("assistant", "TOOL_ERROR: research_web_page blocked", 2),
        _msg("user", "What model are you running?", 3),
    ]
    kept = filter_thread_messages_for_model(thread, limit=12)
    assert [m.role for m in kept] == ["user", "user"]
    assert kept[-1].content == "What model are you running?"


def test_exact_reply_turn_omits_history_on_wire() -> None:
    thread = [
        _msg("user", "Reply with exactly: hearth-e2e-ok3", 1),
        _msg("assistant", "hearth-e2e-ok3", 2),
        _msg("user", "Reply with exactly: hearth-e2e-ok4", 3),
    ]
    history = build_model_message_history(
        thread[:-1],
        tool_profile="none",
        omit_history=True,
        limit=12,
    )
    assert history == []


def test_no_web_turn_keeps_clean_history() -> None:
    thread = [
        _msg("user", "Hi", 1),
        _msg("assistant", "Hello!", 2),
        _msg("user", "What is the capital of France?", 3),
    ]
    history = build_model_message_history(
        thread[:-1],
        tool_profile="no_web",
        omit_history=False,
        limit=12,
    )
    assert len(history) == 2