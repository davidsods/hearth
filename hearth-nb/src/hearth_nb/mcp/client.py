"""Connect allow-listed stdio MCP servers through nanobot's ``connect_mcp_servers``."""

from __future__ import annotations

import os
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.mcp import MCPToolWrapper, MCPConnection, connect_mcp_servers
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.config.network import NetworkConfig
from nanobot.config.schema import MCPServerConfig

from hearth_nb.approvals import ApprovalGate, ImpactTag
from hearth_nb.egress_policy import tool_call_id_context
from hearth_nb.mcp.config import HearthMcpConfig, HearthMcpServerConfig, load_mcp_config
from hearth_nb.tools.registry import wrap_tool

_DEFAULT_MAC_PATHS = (
    Path("Library/Application Support/Hearth/mcp-servers.json"),
    Path("Library/Application Support/Hearth/mcp-servers.toml"),
)


def _parse_bool_env(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or not str(raw).strip():
        return default
    return str(raw).strip().lower() not in {"0", "false", "no", "off"}


def mcp_enabled_from_env() -> bool:
    from hearth_nb.flags import flag_env_value

    return flag_env_value("HEARTH_MCP_ENABLED")


def resolve_mcp_config_path(
    *,
    explicit: Path | str | None = None,
    home: Path | None = None,
) -> Path | None:
    if explicit is not None and str(explicit).strip():
        path = Path(explicit).expanduser()
        return path if path.is_file() else None
    env = os.environ.get("HEARTH_MCP_CONFIG_PATH", "").strip()
    if env:
        path = Path(env).expanduser()
        return path if path.is_file() else None
    root = home if home is not None else Path.home()
    for rel in _DEFAULT_MAC_PATHS:
        path = root / rel
        if path.is_file():
            return path
    return None


def _to_nanobot_server(entry: HearthMcpServerConfig) -> MCPServerConfig:
    return MCPServerConfig.model_validate({
        "type": "stdio",
        "command": entry.command,
        "args": list(entry.args),
        "env": dict(entry.env),
        "cwd": entry.cwd or "",
        "tool_timeout": int(entry.timeout_seconds),
        "enabled_tools": sorted(entry.allowed_tools),
        "use_proxy": False,
        "auth": None,
        "url": "",
    })


def _nanobot_servers(config: HearthMcpConfig) -> dict[str, MCPServerConfig]:
    return {entry.name: _to_nanobot_server(entry) for entry in config.servers}


def _impact_map(
    config: HearthMcpConfig,
    raw_registry: ToolRegistry,
) -> dict[str, ImpactTag | None]:
    side_by_server: dict[str, frozenset[str]] = {
        entry.name: entry.side_effect_tools for entry in config.servers
    }
    impacts: dict[str, ImpactTag | None] = {}
    for name in raw_registry.tool_names:
        tool = raw_registry.get(name)
        if not isinstance(tool, MCPToolWrapper):
            continue
        server = getattr(tool, "_server_name", "")
        original = getattr(tool, "_original_name", "")
        if original in side_by_server.get(server, frozenset()):
            impacts[name] = ImpactTag.OUTBOUND
        else:
            impacts[name] = None
    return impacts


class _ContextPreservingMcpTool(Tool):
    """Propagate ``tool_call_id`` while delegating to nanobot's MCP wrapper."""

    def __init__(self, inner: Tool) -> None:
        self._inner = inner

    @property
    def inner(self) -> Tool:
        return self._inner

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def description(self) -> str:
        return self._inner.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._inner.parameters

    async def execute(self, **kwargs: Any) -> Any:
        with tool_call_id_context():
            return await self._inner.execute(**kwargs)


@dataclass
class McpToolSession(AbstractAsyncContextManager["McpToolSession"]):
    """Live MCP stdio connections plus approval-wrapped tools."""

    registry: ToolRegistry
    connections: dict[str, MCPConnection] = field(default_factory=dict)
    impact_by_tool: dict[str, ImpactTag | None] = field(default_factory=dict)

    async def __aenter__(self) -> McpToolSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        from nanobot.agent.tools.mcp import _close_mcp_connections

        await _close_mcp_connections(self.connections)
        self.connections.clear()

    def wrap_for_gate(self, gate: ApprovalGate, chat_id: str) -> ToolRegistry:
        from hearth_nb.tools.registry import assert_registry_wrapped

        out = ToolRegistry()
        for name in self.registry.tool_names:
            raw = self.registry.get(name)
            if raw is None:
                continue
            wrapped = _ContextPreservingMcpTool(raw)
            out.register(
                wrap_tool(
                    wrapped,
                    gate=gate,
                    chat_id=chat_id,
                    tool_impacts=self.impact_by_tool,
                )
            )
        assert_registry_wrapped(out)
        return out


async def connect_allowlisted_mcp_tools(
    config: HearthMcpConfig,
) -> McpToolSession:
    """Spawn only servers listed in ``config`` and register their MCP tools."""
    raw = ToolRegistry()
    connections = await connect_mcp_servers(
        _nanobot_servers(config),
        raw,
        network=NetworkConfig(),
    )
    return McpToolSession(
        registry=raw,
        connections=dict(connections),
        impact_by_tool=_impact_map(config, raw),
    )


def load_mcp_config_from_settings(
    *,
    config_path: Path | str | None = None,
    home: Path | None = None,
) -> HearthMcpConfig | None:
    path = resolve_mcp_config_path(explicit=config_path, home=home)
    if path is None:
        return None
    return load_mcp_config(path)

