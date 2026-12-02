"""save_preference tool validation and turn persistence when the agent fails."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.agent import save_preference_tool_result
from hearth_daemon.memory import MemoryStore


def test_save_preference_tool_rejects_empty_key(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "hearth.db") as memory:
        result = save_preference_tool_result(
            memory, key="   ", value="dark mode", user_turn_text="Remember dark mode"
        )
        assert result.startswith("TOOL_ERROR")
        assert "key" in result.lower()
        assert memory.list_preferences() == []


def test_save_preference_tool_rejects_empty_value(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "hearth.db") as memory:
        result = save_preference_tool_result(
            memory, key="tone", value="  ", user_turn_text="tone"
        )
        assert result.startswith("TOOL_ERROR")
        assert "value" in result.lower()
        assert memory.list_preferences() == []


def test_save_preference_tool_persists_valid_value(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "hearth.db") as memory:
        result = save_preference_tool_result(
            memory,
            key="Tone",
            value=" concise ",
            user_turn_text="Remember concise tone",
        )
        assert result == "Saved preference tone=concise"
        fact = memory.get_preference("tone")
        assert fact is not None
        assert fact.value == "concise"


@pytest.mark.asyncio
async def test_agent_failure_still_persists_turn(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock, MagicMock

    from hearth_daemon.approvals import ApprovalGate, register_default_executors
    from hearth_daemon.config import Settings
    from hearth_daemon.session import ConversationService, _AGENT_TURN_FAILURE_REPLY
    from hearth_daemon.skills.registry import SkillRegistry

    db = tmp_path / "hearth.db"
    memory = MemoryStore(db)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    skills = SkillRegistry(memory, tmp_path / "skills")
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=skills,
        agent=MagicMock(),
        settings=Settings(),
    )

    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=RuntimeError("tool blew up"))  # type: ignore[assignment]
    try:
        result = await service.handle_turn(
            "chat-7", "What is the capital of France?"
        )
        assert result.reply == _AGENT_TURN_FAILURE_REPLY
        recent = memory.get_recent_messages("chat-7", limit=10)
        assert len(recent) == 2
        assert recent[0].role == "user"
        assert recent[0].content == "What is the capital of France?"
        assert recent[1].role == "assistant"
        assert recent[1].content == _AGENT_TURN_FAILURE_REPLY
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()