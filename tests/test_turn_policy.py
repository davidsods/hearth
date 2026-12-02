"""Turn routing and tool policy for small local models."""

from __future__ import annotations

from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.secret_redaction import redact_secrets
from hearth_daemon.session import ConversationService
from hearth_daemon.turn_policy import identity_reply, route_turn, user_message_requests_web_research
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry


def test_exact_reply_route_skips_model() -> None:
    route = route_turn("Reply with exactly: hearth-e2e-ok2", Settings())
    assert route.fast_reply == "hearth-e2e-ok2"
    assert route.disable_tools is False


def test_model_question_identity_uses_configured_name() -> None:
    settings = Settings(HEARTH_OLLAMA_MODEL="llama3.2")
    route = route_turn("What model are you running?", settings)
    assert route.fast_reply is not None
    assert "llama3.2" in route.fast_reply
    assert "Hearth" in route.fast_reply
    assert route.fast_reply == identity_reply(settings)


def test_user_message_requests_web_research_negative() -> None:
    assert user_message_requests_web_research("What model are you running?") is False
    assert user_message_requests_web_research("Reply with exactly: hearth-e2e-ok2") is False


def test_user_message_requests_web_research_positive() -> None:
    assert user_message_requests_web_research("Please look up the weather on the web") is True
    assert user_message_requests_web_research("Fetch https://example.com/page") is True


@pytest.mark.asyncio
async def test_exact_reply_turn_does_not_invoke_agent(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    agent = MagicMock()
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=Settings(HEARTH_OLLAMA_MODEL="llama3.2"),
    )

    import hearth_daemon.session as session_mod

    chat_mock = AsyncMock(return_value="should not run")
    original = session_mod.chat
    session_mod.chat = chat_mock  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "Reply with exactly: hearth-e2e-ok2")
        assert result.reply == "hearth-e2e-ok2"
        chat_mock.assert_not_awaited()
        rows = memory.get_recent_messages("1")
        assert rows[-1].content == "hearth-e2e-ok2"
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_model_question_turn_does_not_invoke_agent(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    agent = MagicMock()
    settings = Settings(HEARTH_OLLAMA_MODEL="llama3.2")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=agent,
        settings=settings,
    )

    import hearth_daemon.session as session_mod

    chat_mock = AsyncMock()
    original = session_mod.chat
    session_mod.chat = chat_mock  # type: ignore[assignment]
    try:
        result = await service.handle_turn("1", "What model are you running?")
        assert "llama3.2" in result.reply
        chat_mock.assert_not_awaited()
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


def test_log_line_redaction_keeps_timestamp_and_sender() -> None:
    line = (
        "2026-12-02T17:25:30 inbound telegram sender=7123456789 chars=42 "
        f"GET https://api.telegram.org/bot123456789:AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx/getUpdates"
    )
    redacted = redact_secrets(line)
    assert "2026-12-02T17:25:30" in redacted
    assert "sender=7123456789" in redacted
    assert "AAFakeTestTokenForLoggingRedactionOnlyxxxxxxxx" not in redacted
    assert "bot<REDACTED>" in redacted