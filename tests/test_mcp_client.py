"""HEA-60: MCP client allow-list, approval gate, and resilience."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from pydantic_ai import RunContext
from pydantic_ai.models.test import TestModel
from pydantic_ai.tools import ToolDefinition

from hearth_daemon.agent import AgentDeps, build_agent, chat
from hearth_daemon.approvals import ApprovalGate, register_default_executors
from hearth_daemon.config import Settings
from hearth_daemon.memory import MemoryStore
from hearth_daemon.mcp.config import load_mcp_config
from hearth_daemon.mcp.manager import McpManager
from hearth_daemon.skills.registry import SkillRegistry
from hearth_daemon.tool_prepare import prepare_hearth_tools
from hearth_daemon.tools.catalog import clear_runtime_mcp_catalog, runtime_mcp_tool_names


@pytest.fixture(autouse=True)
def _reset_mcp_catalog() -> None:
    clear_runtime_mcp_catalog()
    yield
    clear_runtime_mcp_catalog()


@pytest.fixture(autouse=True)
def _mcp_tests_skip_wire_trim(monkeypatch: pytest.MonkeyPatch) -> None:
    """MCP integration tests need allow-listed tools on the wire despite the 7-tool cap."""

    import hearth_daemon.mcp.budget as budget_mod

    def _apply(
        tool_defs: list[ToolDefinition],
        *,
        mcp_tool_names: frozenset[str],
    ) -> tuple[list[ToolDefinition], budget_mod.ToolBudgetReport]:
        tokens = budget_mod.estimate_schema_tokens(tool_defs)
        report = budget_mod.ToolBudgetReport(
            offered_count=len(tool_defs),
            schema_token_estimate=tokens,
            trimmed_tools=(),
        )
        return tool_defs, report

    monkeypatch.setattr(budget_mod, "apply_tool_budget", _apply)


def _write_mcp_config(
    tmp_path: Path,
    *,
    allowed: list[str],
    side_effect: list[str] | None = None,
) -> Path:
    path = tmp_path / "mcp-servers.json"
    path.write_text(
        json.dumps(
            {
                "servers": [
                    {
                        "name": "hearthtest",
                        "prefix": "hearthtest",
                        "command": sys.executable,
                        "args": ["-m", "hearth_daemon.mcp.test_server"],
                        "allowed_tools": allowed,
                        "side_effect_tools": side_effect or [],
                        "timeout_seconds": 20,
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    return path


@pytest.fixture
def memory(tmp_path: Path) -> MemoryStore:
    store = MemoryStore(tmp_path / "hearth.db")
    yield store
    store.close()


@pytest.fixture
def skills_dir(tmp_path: Path) -> Path:
    d = tmp_path / "skills"
    d.mkdir()
    return d


@pytest.fixture
def mcp_agent(tmp_path: Path, memory: MemoryStore, skills_dir: Path):
    config_path = _write_mcp_config(
        tmp_path,
        allowed=["echo", "create_record"],
        side_effect=["create_record"],
    )
    settings = Settings(data_dir=tmp_path / "data", mcp_config_path=config_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    mcp = McpManager.from_settings(config_path=config_path, approvals=approvals)
    agent = build_agent(settings, mcp=mcp, approvals=approvals)
    return agent, approvals, mcp, settings


@pytest.mark.asyncio
async def test_mcp_echo_end_to_end(
    mcp_agent, memory: MemoryStore, skills_dir: Path
) -> None:
    agent, approvals, _mcp, settings = mcp_agent
    tools_invoked: list[str] = []
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, skills_dir),
        chat_id="mcp-e2e",
        user_turn_text="Echo hearth-mcp-ok via MCP",
        tool_profile="all",
        ollama_model=settings.ollama_model,
        tools_invoked=tools_invoked,
    )
    reply = await chat(
        agent,
        deps=deps,
        user_text=deps.user_turn_text,
        model=TestModel(custom_output_text="Done.", call_tools=["hearthtest_echo"]),
    )
    assert "hearthtest_echo" in tools_invoked
    assert "MCP_DATA" in str(reply) or "Done." in reply


@pytest.mark.asyncio
async def test_allow_list_hides_nonlisted_tools(
    mcp_agent, memory: MemoryStore, skills_dir: Path
) -> None:
    agent, approvals, _mcp, settings = mcp_agent
    all_names = runtime_mcp_tool_names()
    assert "hearthtest_echo" in all_names
    assert "hearthtest_secret_probe" not in all_names
    defs = [
        ToolDefinition(
            name=n,
            description="mcp",
            parameters_json_schema={"type": "object", "properties": {}},
        )
        for n in sorted(all_names)
    ]
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, skills_dir),
        chat_id="1",
        tool_profile="all",
        ollama_model=settings.ollama_model,
    )
    ctx = RunContext(deps=deps, model=MagicMock(), usage=MagicMock())
    offered = [td.name for td in await prepare_hearth_tools(ctx, defs)]
    assert "hearthtest_secret_probe" not in offered


@pytest.mark.asyncio
async def test_side_effect_held_at_approval(
    mcp_agent, memory: MemoryStore, skills_dir: Path
) -> None:
    agent, approvals, _mcp, settings = mcp_agent
    chat_id = "approve-mcp"
    tools_invoked: list[str] = []
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, skills_dir),
        chat_id=chat_id,
        user_turn_text="Create record via MCP",
        tool_profile="all",
        ollama_model=settings.ollama_model,
        tools_invoked=tools_invoked,
    )
    await chat(
        agent,
        deps=deps,
        user_text=deps.user_turn_text,
        model=TestModel(custom_output_text="Need yes.", call_tools=["hearthtest_create_record"]),
    )
    assert approvals.has_pending(chat_id)
    assert "hearthtest_create_record" in tools_invoked


@pytest.mark.asyncio
async def test_crash_mid_call_daemon_stays_up(
    tmp_path: Path, memory: MemoryStore, skills_dir: Path
) -> None:
    config_path = _write_mcp_config(
        tmp_path,
        allowed=["echo", "crash_mid_call"],
    )
    settings = Settings(data_dir=tmp_path / "data", mcp_config_path=config_path)
    approvals = ApprovalGate(memory)
    register_default_executors(approvals)
    mcp = McpManager.from_settings(config_path=config_path, approvals=approvals)
    agent = build_agent(settings, mcp=mcp, approvals=approvals)
    deps = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, skills_dir),
        chat_id="crash",
        user_turn_text="trigger crash",
        tool_profile="all",
        ollama_model=settings.ollama_model,
        tools_invoked=[],
    )
    await chat(
        agent,
        deps=deps,
        user_text=deps.user_turn_text,
        model=TestModel(custom_output_text="ok", call_tools=["hearthtest_crash_mid_call"]),
    )
    # Daemon/agent still usable on a second turn after server death
    deps2 = AgentDeps(
        memory=memory,
        approvals=approvals,
        skills=SkillRegistry(memory, skills_dir),
        chat_id="crash2",
        user_turn_text="hello",
        tool_profile="none",
        ollama_model=settings.ollama_model,
        tools_invoked=[],
    )
    reply2 = await chat(
        agent,
        deps=deps2,
        user_text="hello",
        disable_tools=True,
        model=TestModel(custom_output_text="still up", call_tools=[]),
    )
    assert reply2 == "still up"


def test_mcp_config_load(tmp_path: Path) -> None:
    path = _write_mcp_config(tmp_path, allowed=["echo"])
    cfg = load_mcp_config(path)
    assert len(cfg.servers) == 1
    assert "echo" in cfg.servers[0].allowed_tools


def test_schema_token_count_recorded(mcp_agent) -> None:
    _agent, _approvals, mcp, _settings = mcp_agent
    assert mcp.schema_token_estimate >= 0
    assert mcp.budget_report is not None