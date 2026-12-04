"""Conversation service: preference capture + approval interception without Ollama."""

from __future__ import annotations

from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_daemon.approvals import (
    ApprovalGate,
    ImpactTag,
    outbound_stub_log,
    register_default_executors,
    reset_outbound_stub_log,
)
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService, maybe_extract_preference
from hearth_daemon.skills.registry import SkillRegistry


@pytest.fixture(autouse=True)
def _clear_stub_log() -> None:
    reset_outbound_stub_log()
    yield
    reset_outbound_stub_log()


def _skills(tmp_path: Path, memory: MemoryStore) -> SkillRegistry:
    return SkillRegistry(memory, tmp_path / "skills")


def test_maybe_extract_preference() -> None:
    assert maybe_extract_preference("Remember that I prefer dark mode") == (
        "preference",
        "dark mode",
    )
    assert maybe_extract_preference("My preferred name is David") == (
        "preferred_name",
        "David",
    )
    assert maybe_extract_preference("remember that my timezone is UTC") == (
        "timezone",
        "UTC",
    )
    assert maybe_extract_preference("what's the weather?") is None
    assert maybe_extract_preference("Remember my preference: favorite_color is") is None


@pytest.mark.asyncio
async def test_two_chats_never_mix_thread_history(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    agent = MagicMock()
    skills = _skills(tmp_path, memory)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(),
    )
    memory.append_message("telegram:9001", "user", "Reply with exactly: hearth-e2e-ok3")
    memory.append_message("telegram:9001", "assistant", "hearth-e2e-ok3")

    captured_histories: list[list] = []

    import hearth_daemon.session as session_mod

    async def capture_chat(*_a: Any, **kwargs: Any) -> str:
        captured_histories.append(list(kwargs.get("message_history") or []))
        return "I can't read your calendar yet."

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=capture_chat)  # type: ignore[assignment]
    try:
        await service.handle_turn(
            "eval:stub-calendar",
            "What is on my calendar tomorrow?",
        )
        assert len(captured_histories) == 1
        assert captured_histories[0] == []
        other = memory.get_recent_messages("eval:stub-calendar", limit=20)
        assert all("hearth-e2e-ok3" not in m.content for m in other)
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_poisoned_fixture_replayed_only_in_same_chat(tmp_path: Path) -> None:
    from hearth_daemon.eval.fixtures import POISONED_THREAD_FIXTURE

    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    agent = MagicMock()
    skills = _skills(tmp_path, memory)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(),
    )
    chat_id = "eval:stub-calendar"
    for role, content in POISONED_THREAD_FIXTURE:
        memory.append_message(chat_id, role, content)  # type: ignore[arg-type]

    captured_histories: list[list] = []

    import hearth_daemon.session as session_mod

    async def capture_chat(*_a: Any, **kwargs: Any) -> str:
        captured_histories.append(list(kwargs.get("message_history") or []))
        return "I can't read your calendar yet."

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=capture_chat)  # type: ignore[assignment]
    try:
        await service.handle_turn(chat_id, "What is on my calendar tomorrow?")
        assert len(captured_histories) == 1
        assert captured_histories[0] == []
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_exact_reply_after_remember_does_not_append_pattern_ack(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    agent = MagicMock()
    skills = _skills(tmp_path, memory)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(),
    )

    import hearth_daemon.session as session_mod

    async def scripted_chat(*_a: Any, **_k: Any) -> str:
        prompt = _k.get("user_text") or (_a[1] if len(_a) > 1 else "")
        if "favorite color" in prompt:
            return "Sure, I'll remember that."
        return "hearth-eval-ok"

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=scripted_chat)  # type: ignore[assignment]
    try:
        first = await service.handle_turn(
            "chat-1", "Remember that my favorite color is green"
        )
        assert first.reply.startswith("Saved your preference:")
        assert "green" in first.reply
        second = await service.handle_turn("chat-1", "Reply with exactly: hearth-eval-ok")
        assert second.reply.strip() == "hearth-eval-ok"
        assert "Saved your preference" not in second.reply
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_stub_reminder_replaces_poisoned_tool_error_reply(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    agent = MagicMock()
    skills = _skills(tmp_path, memory)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(),
    )
    for role, content in (
        ("user", "Reply with exactly: hearth-e2e-ok3"),
        (
            "assistant",
            "TOOL_ERROR: research_web_page is only for explicit web lookup requests.",
        ),
    ):
        memory.append_message("chat-1", role, content)  # type: ignore[arg-type]

    import hearth_daemon.session as session_mod

    async def fake_chat(*_a: Any, **_k: Any) -> str:
        return "TOOL_ERROR: research_web_page is only for explicit web lookup requests."

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=fake_chat)  # type: ignore[assignment]
    try:
        result = await service.handle_turn("chat-1", "Remind me at 5")
        assert "can't" in result.reply.lower()
        assert "hearth-e2e" not in result.reply.lower()
        assert "tool_error" not in result.reply.lower()
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_preference_saved_and_survives_restart(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    memory = MemoryStore(db)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)

    agent = MagicMock()
    # ConversationService calls chat() which uses agent.run — patch via module.
    skills = _skills(tmp_path, memory)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(),
    )

    async def fake_chat(*_a: Any, **_k: Any) -> str:
        return "I'll remember that."

    import hearth_daemon.session as session_mod

    monkey_chat = AsyncMock(side_effect=fake_chat)
    original = session_mod.chat
    session_mod.chat = monkey_chat  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "My preferred name is David")
        assert result.preference_saved == ("preferred_name", "David")
        assert memory.get_preference("preferred_name") is not None
        assert memory.get_preference("preferred_name").value == "David"  # type: ignore[union-attr]
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()

    with MemoryStore(db) as restarted:
        fact = restarted.get_preference("preferred_name")
        assert fact is not None
        assert fact.value == "David"


@pytest.mark.asyncio
async def test_pending_approval_blocks_agent_and_denial_skips_send(
    tmp_path: Path,
) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    agent = MagicMock()
    skills = _skills(tmp_path, memory)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(),
    )

    approvals.request(
        "1",
        action_type="outbound_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send to 'Ada': 'Hello'",
        payload={"recipient": "Ada", "body": "Hello"},
    )

    import hearth_daemon.session as session_mod

    monkey_chat = AsyncMock(return_value="should not run")
    original = session_mod.chat
    session_mod.chat = monkey_chat  # type: ignore[assignment]
    try:
        denied = await service.handle_turn("1", "no")
        assert denied.handled_as_approval is True
        assert outbound_stub_log() == []
        monkey_chat.assert_not_called()

        # No pending anymore — a later yes must not resurrect the send.
        approvals.request(
            "1",
            action_type="outbound_send",
            impact=ImpactTag.OUTBOUND,
            summary="Send to 'Ada': 'Hello'",
            payload={"recipient": "Ada", "body": "Hello"},
        )
        approved = await service.handle_turn("1", "yes")
        assert approved.handled_as_approval is True
        assert outbound_stub_log() == []
        assert "cannot send" in approved.reply.lower() or "not" in approved.reply.lower()
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


def test_telegram_deny_by_default() -> None:
    from hearth_daemon.config import Settings

    settings = Settings(
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
    )
    assert settings.telegram_chat_allowed(123) is False

    open_settings = Settings(
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="true",
    )
    assert open_settings.telegram_chat_allowed(123) is True

    listed = Settings(
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="42,99",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
    )
    assert listed.telegram_chat_allowed(42) is True
    assert listed.telegram_chat_allowed(7) is False


@pytest.mark.asyncio
async def test_pattern_save_counts_as_save_preference(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=_skills(tmp_path, memory),
        agent=MagicMock(),
        settings=Settings(),
    )
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=lambda *_a, **_k: "ok")  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "Remember that my favorite color is green")
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()
    assert result.preference_saved == ("favorite_color", "green")
    assert result.tools_invoked == ["save_preference"]


@pytest.mark.asyncio
async def test_list_preferences_runs_without_a_model_tool_call(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    memory.set_preference("desk_plant", "a fern", source="user")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=_skills(tmp_path, memory),
        agent=MagicMock(),
        settings=Settings(),
    )
    import hearth_daemon.session as session_mod

    seen: dict[str, object] = {}

    async def _chat(*_a, **kwargs):
        seen.update(kwargs)
        return "Your desk plant is a fern."

    original = session_mod.chat
    session_mod.chat = _chat  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "List my saved preferences in plain text")
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()
    assert result.tools_invoked == ["list_preferences"]
    prompt = str(seen["user_text"])
    assert "desk_plant" in prompt
    assert "fern" in prompt


@pytest.mark.asyncio
async def test_like_phrase_saves_when_model_only_claims_it(tmp_path: Path) -> None:
    """Live miss: llama3.2 said it would remember and never called the tool."""
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=_skills(tmp_path, memory),
        agent=MagicMock(),
        settings=Settings(),
    )
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=lambda *_a, **_k: "I'll remember that.")  # type: ignore[assignment]
    try:
        saved = await service.handle_turn("1", "remember that I like oolong tea")
        assert saved.preference_saved == ("likes", "oolong tea")
        assert saved.tools_invoked == ["save_preference"]
        assert saved.reply == "Saved your preference: likes is oolong tea."
        assert "didn't save" not in saved.reply.lower()
        fact = memory.get_preference("likes")
        assert fact is not None and fact.value == "oolong tea"

        recalled = await service.handle_turn("1", "what do you know about me?")
        assert "oolong tea" in recalled.reply
        assert recalled.tools_invoked == ["list_preferences"]
        assert "save_preference" not in recalled.tools_invoked
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_favorite_note_saves_preference_not_a_notebook_note(tmp_path: Path) -> None:
    from hearth_daemon.notebook_store import list_active_notes

    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=_skills(tmp_path, memory),
        agent=MagicMock(),
        settings=Settings(),
    )
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=lambda *_a, **_k: "I'll remember that.")  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "note that my favorite tea is oolong")
        assert result.preference_saved == ("favorite_tea", "oolong")
        assert result.reply == "Saved your preference: favorite tea is oolong."
        assert list_active_notes(memory) == []
        listed = await service.handle_turn("1", "what do you know about me?")
        assert "oolong" in listed.reply
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_unparsed_remember_does_not_claim_a_save(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=_skills(tmp_path, memory),
        agent=MagicMock(),
        settings=Settings(),
    )
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=lambda *_a, **_k: "I'll remember that.")  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "remember something for later")
        assert result.preference_saved is None
        assert memory.list_preferences() == []
        assert "didn't save" in result.reply.lower()
        assert "i'll remember" not in result.reply.lower()
        recalled = await service.handle_turn("1", "what do you know about me?")
        assert "don't have anything saved" in recalled.reply.lower()
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()
