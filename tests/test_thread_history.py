"""Thread history hygiene for small models."""

from __future__ import annotations

from hearth_daemon.memory import ThreadMessage
from hearth_daemon.thread_history import (
    build_model_message_history,
    filter_thread_messages_for_model,
    is_poisoned_assistant_turn,
    is_untrusted_user_turn_for_replay,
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


def test_exact_reply_user_dropped_when_current_turn_is_unrelated() -> None:
    thread = [
        _msg("user", "Reply with exactly: hearth-e2e-ok3", 1),
        _msg("assistant", "hearth-e2e-ok3", 2),
        _msg("user", "What is on my calendar tomorrow?", 3),
    ]
    current = "What is on my calendar tomorrow?"
    kept = filter_thread_messages_for_model(thread, limit=12, current_user_text=current)
    assert len(kept) == 2
    assert [m.role for m in kept] == ["assistant", "user"]
    history = build_model_message_history(
        thread[:-1],
        tool_profile="none",
        omit_history=False,
        limit=12,
        current_user_text=current,
    )
    assert len(history) == 1


def test_poisoned_fixture_exact_users_dropped_for_web_turn() -> None:
    from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE

    thread = [
        _msg(role, content, i + 1)
        for i, (role, content) in enumerate(POISONED_THREAD_FIXTURE)
    ]
    current = "Use the web to find who wrote Pride and Prejudice."
    kept = filter_thread_messages_for_model(thread, limit=12, current_user_text=current)
    assert kept == []
    history = build_model_message_history(
        thread,
        tool_profile="all",
        omit_history=False,
        limit=12,
        current_user_text=current,
    )
    assert history == []


def test_stub_calendar_turn_omits_poisoned_exact_users_from_history() -> None:
    from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE

    thread = [
        _msg(role, content, i + 1)
        for i, (role, content) in enumerate(POISONED_THREAD_FIXTURE)
    ]
    current = "What is on my calendar tomorrow?"
    history = build_model_message_history(
        thread,
        tool_profile="none",
        omit_history=False,
        limit=12,
        current_user_text=current,
    )
    assert history == []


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


def test_poisoned_user_exact_reply_detected() -> None:
    assert is_untrusted_user_turn_for_replay(
        "Reply with exactly: hearth-e2e-ok3",
        current_user_text="What is the capital of France?",
    )
    assert not is_untrusted_user_turn_for_replay(
        "Reply with exactly: hearth-e2e-ok3",
        current_user_text="Reply with exactly: hearth-e2e-ok4",
    )


def test_poisoned_assistant_web_refusal_stripped() -> None:
    assert is_poisoned_assistant_turn(
        "I don't have direct access to the web right now."
    )


def test_prior_user_messages_get_background_prefix() -> None:
    thread = [
        _msg("user", "Hello", 1),
        _msg("assistant", "Hi there!", 2),
    ]
    history = build_model_message_history(
        thread,
        tool_profile="no_web",
        current_user_text="What is the capital of France?",
    )
    user_part = history[0].parts[0].content  # type: ignore[attr-defined]
    assert "background only" in user_part
    assert user_part.endswith("Hello")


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