"""PrepareTools wiring: tools on the wire match turn policy."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from hearth_daemon.agent import AgentDeps
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.memory import MemoryStore
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tool_prepare import RESEARCH_WEB_TOOL_NAME, prepare_hearth_tools


def _defs() -> list[ToolDefinition]:
    return [
        ToolDefinition(
            name=RESEARCH_WEB_TOOL_NAME,
            description="web",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
        ToolDefinition(
            name="save_preference",
            description="mem",
            parameters_json_schema={"type": "object", "properties": {}},
        ),
    ]


async def _run_prepare(profile: str, tmp_path) -> list[str]:
    memory = MemoryStore(tmp_path / "db.sqlite")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="hello",
        tool_profile=profile,  # type: ignore[arg-type]
    )
    ctx = RunContext(deps=deps, model=MagicMock(), usage=MagicMock())
    result = await prepare_hearth_tools(ctx, _defs())
    memory.close()
    return [td.name for td in result]


@pytest.mark.asyncio
async def test_prepare_tools_none_omits_all_tools(tmp_path) -> None:
    assert await _run_prepare("none", tmp_path) == []


@pytest.mark.asyncio
async def test_prepare_tools_no_web_omits_research_web_page(tmp_path) -> None:
    names = await _run_prepare("no_web", tmp_path)
    assert RESEARCH_WEB_TOOL_NAME not in names
    assert "save_preference" in names


@pytest.mark.asyncio
async def test_prepare_tools_all_keeps_research_web_page(tmp_path) -> None:
    memory = MemoryStore(tmp_path / "db.sqlite")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="look up weather on the web",
        tool_profile="all",
        tool_allowlist=__import__(
            "hearth_daemon.tool_prepare", fromlist=["WEB_INTENT_TOOLS"]
        ).WEB_INTENT_TOOLS,
    )
    ctx = RunContext(deps=deps, model=MagicMock(), usage=MagicMock())
    result = await prepare_hearth_tools(ctx, _defs())
    memory.close()
    names = [td.name for td in result]
    assert RESEARCH_WEB_TOOL_NAME in names