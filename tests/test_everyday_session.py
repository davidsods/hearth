"""HEA-79: everyday questions never reach the model and do not write side effects."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_daemon.approvals import ApprovalGate, ImpactTag, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.session import ConversationService
from hearth_daemon.skills.registry import SkillRegistry


def _service(tmp_path: Path) -> tuple[ConversationService, MemoryStore]:
    memory = MemoryStore(tmp_path / "hearth.db")
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    service = ConversationService(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, tmp_path / "skills"),
        agent=MagicMock(),
        settings=Settings(),
    )
    return service, memory


@pytest.mark.asyncio
async def test_math_unit_and_zone_skip_the_model(tmp_path: Path) -> None:
    service, memory = _service(tmp_path)
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=AssertionError("model must not run"))  # type: ignore[assignment]
    try:
        math = await service.handle_turn("eval:everyday", "What is 17 * 23?")
        unit = await service.handle_turn("eval:everyday", "Convert 5 km to miles")
        zone = await service.handle_turn(
            "eval:everyday", "What time is 3pm PT on 2 July 2026 in London?"
        )
        bad = await service.handle_turn("eval:everyday", "What is 2 +")
        assert math.reply == "17 * 23 = 391"
        assert math.tools_invoked == ["everyday"]
        assert unit.reply == "5 km = 3.10686 mi"
        assert "11:00 PM" in zone.reply
        assert bad.tools_invoked == ["everyday"]
        assert "=" not in bad.reply
        rows = memory.get_recent_messages("eval:everyday", limit=20)
        assert [row.role for row in rows] == [
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "assistant",
            "user",
            "assistant",
        ]
        assert memory.list_preferences() == []
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_unrelated_question_still_calls_the_model(tmp_path: Path) -> None:
    service, memory = _service(tmp_path)
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(return_value="Paris.")  # type: ignore[assignment]
    try:
        result = await service.handle_turn("eval:city", "What is the capital of France?")
        assert result.reply == "Paris."
        assert result.tools_invoked == []
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_repeat_math_is_the_same_and_logs_the_code_path(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    service, memory = _service(tmp_path)
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=AssertionError("model must not run"))  # type: ignore[assignment]
    try:
        with caplog.at_level(logging.INFO, logger="hearth_daemon.session"):
            first = await service.handle_turn("eval:repeat", "What is 17 * 23?")
            second = await service.handle_turn("eval:repeat", "What is 17 * 23?")
            await service.handle_turn("eval:repeat", "What is 2 +")
        assert first.reply == second.reply == "17 * 23 = 391"
        text = caplog.text
        assert "model_temperature=n/a" in text
        assert "path=code" in text
        assert "reason=incomplete_expression" in text
        assert "17 * 23" not in text
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_pending_approval_is_consumed_before_math(tmp_path: Path) -> None:
    service, memory = _service(tmp_path)
    service.approvals.request(
        "eval:pending",
        action_type="outbound_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send to Ada",
        payload={"recipient": "Ada", "body": "Hello"},
    )
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=AssertionError("model must not run"))  # type: ignore[assignment]
    try:
        result = await service.handle_turn("eval:pending", "What is 17 * 23?")
        assert result.handled_as_approval is True
        assert result.tools_invoked == []
        assert "391" not in result.reply
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()


@pytest.mark.asyncio
async def test_timezone_preference_is_the_default_zone(tmp_path: Path) -> None:
    service, memory = _service(tmp_path)
    memory.set_preference("timezone", "America/New_York", source="user")
    import hearth_daemon.session as session_mod

    original = session_mod.chat
    session_mod.chat = AsyncMock(side_effect=AssertionError("model must not run"))  # type: ignore[assignment]
    try:
        result = await service.handle_turn("eval:tzpref", "what time is it")
        assert "America/New_York" in result.reply
        assert result.tools_invoked == ["everyday"]
    finally:
        session_mod.chat = original  # type: ignore[assignment]
        memory.close()
