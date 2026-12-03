"""HEA-39: stub/disabled tools must not be advertised to the model."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest
from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

from hearth_daemon.agent import AgentDeps, build_agent
from hearth_daemon.approvals import ApprovalGate
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.model_observability import registered_function_tool_names
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tool_prepare import (
    RESEARCH_WEB_TOOL_NAME,
    advertised_tool_names_for_profile,
    prepare_hearth_tools,
)
from hearth_daemon.tools.catalog import (
    HEARTH_TOOL_CATALOG,
    stub_or_disabled_tool_names,
    tool_name_offered_to_model,
)


def test_every_registered_tool_is_catalogued() -> None:
    settings = Settings()
    agent = build_agent(settings)
    all_names = registered_function_tool_names(agent)
    catalog_names = {e.name for e in HEARTH_TOOL_CATALOG}
    missing = sorted(set(all_names) - catalog_names)
    assert not missing, f"Add catalog entries for: {missing}"


def test_stub_tools_not_offered_to_model() -> None:
    blocked = stub_or_disabled_tool_names()
    for name in blocked:
        assert not tool_name_offered_to_model(name), name


@pytest.mark.asyncio
async def test_prepare_tools_all_omits_stub_tools(tmp_path) -> None:
    settings = Settings()
    agent = build_agent(settings)
    all_names = registered_function_tool_names(agent)
    blocked = stub_or_disabled_tool_names()
    defs = [
        ToolDefinition(
            name=n,
            description="x",
            parameters_json_schema={"type": "object", "properties": {}},
        )
        for n in all_names
    ]
    memory = MemoryStore(tmp_path / "db.sqlite")
    deps = AgentDeps(
        memory=memory,
        approvals=ApprovalGate(memory),
        skills=SkillRegistry(memory, tmp_path / "skills"),
        chat_id="1",
        user_turn_text="look up capital on the web",
        tool_profile="all",
        tool_allowlist=__import__(
            "hearth_daemon.tool_prepare", fromlist=["WEB_INTENT_TOOLS"]
        ).WEB_INTENT_TOOLS,
    )
    ctx = RunContext(deps=deps, model=MagicMock(), usage=MagicMock())
    offered = [td.name for td in await prepare_hearth_tools(ctx, defs)]
    memory.close()
    assert blocked.isdisjoint(offered)
    assert "search_web" in offered or RESEARCH_WEB_TOOL_NAME in offered


def test_advertised_names_for_all_profile_filters_stubs() -> None:
    all_names = [e.name for e in HEARTH_TOOL_CATALOG]
    wire = advertised_tool_names_for_profile(all_names, "all")
    blocked = stub_or_disabled_tool_names()
    assert blocked.isdisjoint(wire)
    assert wire == ["research_web_page", "search_web"] or wire == [
        "search_web",
        "research_web_page",
    ]