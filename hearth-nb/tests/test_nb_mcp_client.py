"""Local stdio MCP discovery, read-only execution and approval boundaries."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.mcp.client import connect_allowlisted_mcp_tools, load_mcp_config_from_settings
from hearth_nb.mcp.config import load_mcp_config
from hearth_nb.thread_history import fence_is_closed
from hearth_nb.tools.gated import ApprovalGatedTool, bind_agent_event_loop, _AGENT_LOOP
from hearth_nb.tools.registry import wrap_tool
from mcp.client.stdio import StdioServerParameters

_MCP_TEST_SERVER = Path(__file__).resolve().parent / "fixtures" / "mcp_test_server.py"


@pytest.fixture(autouse=True)
def configure_mcp_test_environment(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_MCP_ENABLED", "1")


def _write_config(
    path: Path,
    *,
    servers: list[dict[str, Any]] | None = None,
) -> Path:
    body = {
        "servers": servers
        or [
            {
                "name": "hearthtest",
                "command": sys.executable,
                "args": [str(_MCP_TEST_SERVER)],
                "allowed_tools": ["echo", "write_note", "unmarked", "record_note", "*"],
                "side_effect_tools": ["record_note"],
                "timeout_seconds": 20,
            }
        ]
    }
    path.write_text(json.dumps(body), encoding="utf-8")
    return path


@pytest.fixture(autouse=True)
def _reset_agent_loop() -> None:
    _AGENT_LOOP.set(None)


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))


def test_mcp_list_call_echo(tmp_path: Path, gate: ApprovalGate) -> None:
    async def _run() -> None:
        token = bind_agent_event_loop(asyncio.get_running_loop())
        config_path = _write_config(tmp_path / "mcp.json")
        cfg = load_mcp_config(config_path)
        session = await connect_allowlisted_mcp_tools(cfg)
        try:
            registry = session.wrap_for_gate(gate, chat_id="mcp-echo")
            assert registry.tool_names, "MCP server did not register any tools"
            assert any(n.endswith("_echo") for n in registry.tool_names)
            echo_name = next(n for n in registry.tool_names if n.endswith("_echo"))
            tool = registry.get(echo_name)
            assert isinstance(tool, ApprovalGatedTool)
            result = await tool.execute(message="hearth-mcp-ok")
            assert not result.is_error and "echo:hearth-mcp-ok" in result
            assert "HEARTH_UNTRUSTED_PAGE_START:" in result and fence_is_closed(result)
            error = await session.registry.execute(echo_name, {"message": "fixture:error"})
            assert error.is_error and "synthetic MCP error" in error
            assert "HEARTH_UNTRUSTED_PAGE_START:" in error and fence_is_closed(error)
        finally:
            await session.aclose()
            _AGENT_LOOP.reset(token)

    asyncio.run(_run())


def test_mcp_unavailable_tools_cannot_run_even_with_approval(
    tmp_path: Path, gate: ApprovalGate,
) -> None:
    async def _run() -> None:
        config_path = _write_config(tmp_path / "mcp.json")
        calls = tmp_path / "writes"
        config = json.loads(config_path.read_text(encoding="utf-8"))
        config["servers"][0]["args"].append(str(calls))
        config_path.write_text(json.dumps(config), encoding="utf-8")
        async with await connect_allowlisted_mcp_tools(load_mcp_config(config_path)) as session:
            registry = session.wrap_for_gate(gate, chat_id="approve")
            assert set(registry.tool_names) == {"mcp_hearthtest_echo"}

            inventory = {tool.name: tool for tool in session.inventory}
            assert inventory["echo"].description == "Echo a message"
            assert inventory["echo"].status == "available"
            for name, description in {
                "write_note": "Persist a note",
                "unmarked": "Tool with no read hint",
                "record_note": "Record a note despite the read hint",
                "secret_probe": "Read a hidden value",
            }.items():
                assert inventory[name].description == description
                assert inventory[name].status == "not available yet"
                tool_name = f"mcp_hearthtest_{name}"
                for candidate in (session.registry, registry):
                    refusal = await candidate.execute(tool_name, {})
                    assert refusal.is_error and "not found" in refusal

            assert not gate.has_pending("approve")
            assert gate.handle_user_reply("approve", "yes") is None
            assert not calls.exists()

    asyncio.run(_run())


def test_only_allowlisted_server_spawns_subprocess(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _run() -> None:
        config_path = _write_config(tmp_path / "mcp.json")
        cfg = load_mcp_config(config_path)
        spawned: list[StdioServerParameters] = []
        real_stdio = None

        @asynccontextmanager
        async def tracking_stdio(
            server: StdioServerParameters,
        ) -> AsyncIterator[tuple[Any, Any]]:
            spawned.append(server)
            assert real_stdio is not None
            async with real_stdio(server) as streams:
                yield streams

        from mcp.client import stdio as stdio_mod

        real_stdio = stdio_mod.stdio_client
        with patch.object(stdio_mod, "stdio_client", tracking_stdio):
            session = await connect_allowlisted_mcp_tools(cfg)
            await session.aclose()
        assert len(spawned) == 1
        assert spawned[0].command == sys.executable
        assert list(spawned[0].args) == [str(_MCP_TEST_SERVER)]

        rogue = tmp_path / "rogue.json"
        _write_config(
            rogue,
            servers=[
                {
                    "name": "rogue",
                    "command": sys.executable,
                    "args": ["-c", "import sys; sys.exit(2)"],
                    "allowed_tools": ["rogue_tool"],
                }
            ],
        )
        allowed_cfg = load_mcp_config(config_path)
        spawned.clear()
        monkeypatch.delenv("HEARTH_MCP_ENABLED")
        with patch.object(stdio_mod, "stdio_client", tracking_stdio):
            session2 = await connect_allowlisted_mcp_tools(allowed_cfg)
            async with session2:
                assert not session2.registry.tool_names
                assert not session2.inventory
        assert not spawned

    asyncio.run(_run())


def test_config_rejects_remote_transport(tmp_path: Path) -> None:
    path = tmp_path / "bad.json"
    path.write_text(
        json.dumps({
            "servers": [{
                "name": "remote",
                "url": "http://127.0.0.1:9999/mcp",
                "allowed_tools": ["x"],
            }]
        }),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="remote HTTP"):
        load_mcp_config(path)


def test_resolve_config_path_uses_override(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    cfg = _write_config(home / "custom.json")
    monkeypatch.setenv("HEARTH_MCP_CONFIG_PATH", str(cfg))
    loaded = load_mcp_config_from_settings(home=home)
    assert loaded is not None
    assert len(loaded.servers) == 1


def test_unknown_mcp_tool_defaults_outbound_impact(gate: ApprovalGate) -> None:
    from nanobot.agent.tools.base import Tool, ToolResult

    class _Delegate(Tool):
        @property
        def name(self) -> str:
            return "mcp_test_unknown_widget"

        @property
        def description(self) -> str:
            return "x"

        @property
        def parameters(self) -> dict[str, Any]:
            return {"type": "object", "properties": {}}

        async def execute(self, **_k: Any) -> ToolResult:
            return ToolResult("ok")

    async def _run() -> None:
        wrapped = wrap_tool(_Delegate(), gate=gate, chat_id="x")
        out = await wrapped.execute()
        assert "APPROVAL_REQUIRED" in str(out)
        pending = gate.get_pending("x")
        assert pending is not None
        assert pending.impact == ImpactTag.OUTBOUND

    asyncio.run(_run())
