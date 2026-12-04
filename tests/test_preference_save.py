"""save_preference validation and tool gating."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic_ai import RunContext

from hearth_daemon.agent import save_preference_tool_result
from hearth_daemon.agent import AgentDeps
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.memory import MemoryStore
from hearth_daemon.preference_reply import finalize_preference_turn_reply
from hearth_daemon.preference_save import preference_value_in_user_message
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tool_prepare import (
    SAVE_PREFERENCE_TOOL_NAME,
    SEARCH_LOCAL_FILES_TOOL_NAME,
    prepare_hearth_tools,
)
from pydantic_ai.tools import ToolDefinition


def test_preference_value_must_appear_in_user_message(tmp_path: Path) -> None:
    with MemoryStore(tmp_path / "db.sqlite") as memory:
        result = save_preference_tool_result(
            memory,
            key="favorite_color",
            value="red",
            user_turn_text="Remember my preference: favorite_color is",
        )
        assert result.startswith("TOOL_ERROR")
        assert memory.get_preference("favorite_color") is None


def test_preference_value_in_user_message_helper() -> None:
    assert preference_value_in_user_message("green", "Remember that my favorite color is green")
    assert not preference_value_in_user_message("red", "Remember that my favorite color is green")


@pytest.mark.asyncio
async def test_prepare_tools_omits_save_preference_when_incomplete(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="Remember my preference: favorite_color is",
        tool_profile="no_web",
    )
    ctx = RunContext(deps=deps, model=MagicMock(), usage=MagicMock())
    defs = [
        ToolDefinition(
            name=SAVE_PREFERENCE_TOOL_NAME,
            description="save",
            parameters_json_schema={"type": "object", "properties": {}},
        )
    ]
    names = [td.name for td in await prepare_hearth_tools(ctx, defs)]
    memory.close()
    assert names == []


@pytest.mark.asyncio
async def test_prepare_tools_omits_search_local_files_when_incomplete(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="Remember my preference: favorite_color is",
        tool_profile="no_web",
    )
    ctx = RunContext(deps=deps, model=MagicMock(), usage=MagicMock())
    defs = [
        ToolDefinition(
            name=SEARCH_LOCAL_FILES_TOOL_NAME,
            description="files",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
    ]
    names = [td.name for td in await prepare_hearth_tools(ctx, defs)]
    memory.close()
    assert names == []


def test_finalize_remember_turn_ignores_fixture_parrot() -> None:
    reply = finalize_preference_turn_reply(
        "Remember that my favorite color is green",
        "hearth-e2e-ok3\nhearth-e2e-ok4",
        pattern_saved=("favorite_color", "green"),
        tool_saved=None,
        save_preference_succeeded=False,
    )
    assert "hearth-e2e-ok" not in reply
    assert "green" in reply
    assert reply.startswith("Saved your preference:")