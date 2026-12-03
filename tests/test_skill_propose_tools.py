"""propose_skill must not crash turns on duplicate drafts (ToolFailed / message)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic_ai import RunContext
from pydantic_ai.exceptions import ToolFailed

from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry, SkillStatus
from hearth_daemon.tool_prepare import PROPOSE_SKILL_TOOL_NAME, prepare_hearth_tools
from pydantic_ai.tools import ToolDefinition


def _propose_tool():
    agent = build_agent(Settings())
    return agent._function_toolset.tools["propose_skill"]


def _ctx(tmp_path: Path, skills: SkillRegistry, memory: MemoryStore) -> RunContext:
    return RunContext(
        deps=AgentDeps(
            memory=memory,
            approvals=ApprovalGate(memory),
            skills=skills,
            chat_id="t1",
            user_turn_text="",
        ),
        model=MagicMock(),
        usage=MagicMock(),
    )


def test_propose_skill_existing_draft_returns_message(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    skills = SkillRegistry(memory, tmp_path / "skills")
    skills.create_draft(
        name="Favorite Color",
        description="Color pref",
        instructions_md="Remember color.",
        skill_id="favorite-color",
    )
    tool = _propose_tool()
    result = tool.function(
        _ctx(tmp_path, skills, memory),
        name="Favorite Color",
        description="Color pref",
        instructions="Remember color.",
    )
    assert "already exists" in result
    assert "waiting for approval" in result
    memory.close()


def test_propose_skill_existing_enabled_raises_tool_failed(tmp_path: Path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    skills = SkillRegistry(memory, tmp_path / "skills")
    draft = skills.create_draft(
        name="Ping",
        description="Ping",
        instructions_md="Ping.",
        skill_id="ping",
    )
    skills.enable(draft.skill_id)
    tool = _propose_tool()
    with pytest.raises(ToolFailed, match="already exists"):
        tool.function(
            _ctx(tmp_path, skills, memory),
            name="Ping",
            description="Ping",
            instructions="Ping.",
        )
    assert skills.get("ping").status == SkillStatus.ENABLED
    memory.close()


@pytest.mark.asyncio
async def test_prepare_tools_omits_propose_skill_on_remember_turn(tmp_path: Path) -> None:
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
            name=PROPOSE_SKILL_TOOL_NAME,
            description="propose",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="save_preference",
            description="save",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
    ]
    names = [td.name for td in await prepare_hearth_tools(ctx, defs)]
    memory.close()
    assert PROPOSE_SKILL_TOOL_NAME not in names
    assert "save_preference" not in names