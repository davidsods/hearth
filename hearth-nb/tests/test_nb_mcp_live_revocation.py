"""HEA-820 live revocation at the stdio MCP session boundary."""

from __future__ import annotations

import asyncio
import json
import sys
from contextlib import asynccontextmanager
from pathlib import Path

import pytest
from mcp import ClientSession
from mcp.client import stdio

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.mcp.client import connect_allowlisted_mcp_tools
from hearth_nb.mcp.config import load_mcp_config


def test_live_revocation_closes_one_server_and_refuses_stale_handles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_MCP_ENABLED", "1")
    fixture = Path(__file__).resolve().parent / "fixtures" / "mcp_test_server.py"
    config = tmp_path / "mcp.json"
    config.write_text(json.dumps({"servers": [
        {
            "name": name,
            "command": sys.executable,
            "args": [str(fixture), str(tmp_path / name)],
            "allowed_tools": ["echo"],
            "env": {"FIXTURE_SERVER": name},
        }
        for name in ("revoked", "retained")
    ]}), encoding="utf-8")

    closed: set[str] = set()
    requests: list[str] = []
    real_stdio = stdio.stdio_client
    real_call_tool = ClientSession.call_tool

    @asynccontextmanager
    async def observe_stdio(server, *args, **kwargs):
        async with real_stdio(server, *args, **kwargs) as streams:
            yield streams
        # Linux rewrites configured env keys, while both launchers preserve fixture args.
        closed.add(Path(server.args[-1]).name)

    async def observe_call_tool(client, name, arguments=None, **kwargs):
        requests.append(arguments["message"])
        return await real_call_tool(client, name, arguments, **kwargs)

    monkeypatch.setattr(stdio, "stdio_client", observe_stdio)
    monkeypatch.setattr(ClientSession, "call_tool", observe_call_tool)

    async def journey() -> None:
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
        async with await connect_allowlisted_mcp_tools(load_mcp_config(config)) as session:
            name = "mcp_revoked_echo"
            raw = session.registry.get(name)
            wrapped = session.wrap_for_gate(gate, chat_id="synthetic").get(name)
            assert raw is not None and wrapped is not None
            read = await wrapped.execute(message="before revoke")
            assert not read.is_error and "echo:before revoke" in read
            assert "before revoke" in requests
            assert {item.server for item in session.inventory} == {"revoked", "retained"}

            await session.revoke_server("revoked")

            assert closed == {"revoked"}
            assert {item.server for item in session.inventory} == {"retained"}
            assert set(session.registry.tool_names) == {"mcp_retained_echo"}
            raw_refusal = await raw.execute(message="raw stale call")
            assert raw_refusal.is_error and "connection has been revoked" in raw_refusal
            wrapped_refusal = await wrapped.execute(message="wrapped stale call")
            assert "connection has been revoked" in wrapped_refusal
            assert {"raw stale call", "wrapped stale call"}.isdisjoint(requests)

            retained = await session.registry.execute("mcp_retained_echo", {"message": "still connected"})
            assert not retained.is_error and "echo:still connected" in retained
        assert closed == {"revoked", "retained"}

    asyncio.run(asyncio.wait_for(journey(), timeout=40))
