"""Discover local stdio MCP tools and register explicitly allowed reads."""

from __future__ import annotations

import asyncio
import os
from collections.abc import Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack
from dataclasses import dataclass, field
from datetime import timedelta
from importlib.metadata import version
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Literal

from loguru import logger
from mcp import ClientSession, StdioServerParameters, types
from mcp.client import stdio
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.mcp import MCPToolWrapper
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import ApprovalGate
from hearth_nb.egress_policy import tool_call_id_context
from hearth_nb.mcp.config import HearthMcpConfig, HearthMcpServerConfig, load_mcp_config
from hearth_nb.tools.registry import wrap_tool
from hearth_nb.web_content_sanitize import adopt_research_page_for_tool

_DEFAULT_MAC_PATHS = (
    Path("Library/Application Support/Hearth/mcp-servers.json"),
    Path("Library/Application Support/Hearth/mcp-servers.toml"),
)
_MCP_V1 = version("mcp").startswith("1.")


class _Mcp2ImageContent(types.ImageContent):
    @property
    def mimeType(self) -> str:
        return self.mime_type


class _Mcp2ToolWrapper(MCPToolWrapper):
    """Adapt MCP 2.x requests and results for nanobot's renderer."""

    async def _request_with_recovery(
        self, request: Callable[[ClientSession], Awaitable[Any]], timeout: float, capability_kind: str,
    ) -> Any:
        # The upstream request path imports McpError, which 2.x removed.
        # These local sessions have no reconnect handler.
        try:
            result = await asyncio.wait_for(request(self._session), timeout=timeout)
        except Exception as exc:
            return ToolResult.error(f"(MCP tool call failed: {type(exc).__name__})")
        return SimpleNamespace(
            isError=result.is_error,
            content=[
                _Mcp2ImageContent.model_validate(block.model_dump())
                if isinstance(block, types.ImageContent)
                else block
                for block in result.content
            ],
        )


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


@dataclass(frozen=True)
class McpToolInventoryEntry:
    """Server-provided name and description for the Connections inventory."""

    server: str
    name: str
    description: str | None
    status: Literal["available", "not available yet"]


class _ReadOnlyMcpTool(Tool):
    """Preserve egress attribution and fence external content before returning it."""

    def __init__(self, inner: MCPToolWrapper) -> None:
        self._inner = inner

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def description(self) -> str:
        return self._inner.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._inner.parameters

    async def execute(self, **kwargs: Any) -> ToolResult:
        with tool_call_id_context():
            result = await self._inner.execute(**kwargs)
        content = adopt_research_page_for_tool("local MCP server", result)
        if isinstance(result, ToolResult) and result.is_error:
            return ToolResult.error(content, error_code=result.error_code)
        return ToolResult(content)


@dataclass
class McpToolSession(AbstractAsyncContextManager["McpToolSession"]):
    """Live stdio connections and their inventory. Close from the opening task."""

    registry: ToolRegistry
    inventory: tuple[McpToolInventoryEntry, ...] = ()
    _connections: AsyncExitStack = field(default_factory=AsyncExitStack, repr=False)

    async def __aenter__(self) -> McpToolSession:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._connections.aclose()

    def wrap_for_gate(self, gate: ApprovalGate, chat_id: str) -> ToolRegistry:
        from hearth_nb.tools.registry import assert_registry_wrapped

        out = ToolRegistry()
        for name in self.registry.tool_names:
            raw = self.registry.get(name)
            if raw is None:
                continue
            out.register(
                wrap_tool(
                    raw,
                    gate=gate,
                    chat_id=chat_id,
                    tool_impacts={name: None},
                )
            )
        assert_registry_wrapped(out)
        return out


async def _discover_tools(
    entry: HearthMcpServerConfig, stack: AsyncExitStack,
) -> tuple[ClientSession, list[types.Tool]]:
    server = StdioServerParameters(
        command=entry.command, args=list(entry.args), env=entry.env or None, cwd=entry.cwd,
    )
    read, write = await stack.enter_async_context(stdio.stdio_client(server))
    # MCP 1.x expects a timedelta, while MCP 2.x takes seconds directly.
    read_timeout = (
        timedelta(seconds=entry.timeout_seconds)
        if _MCP_V1
        else entry.timeout_seconds
    )
    session = await stack.enter_async_context(ClientSession(read, write, read_timeout_seconds=read_timeout))
    initialized = await session.initialize()
    tools: list[types.Tool] = []
    if initialized.capabilities.tools is not None:
        seen_cursors: set[str] = set()
        page = await session.list_tools()
        tools.extend(page.tools)
        while (cursor := page.nextCursor if _MCP_V1 else page.next_cursor) is not None:
            if cursor in seen_cursors:
                raise ValueError("MCP tools/list returned a repeated cursor")
            seen_cursors.add(cursor)
            page = await session.list_tools(params=types.PaginatedRequestParams(cursor=cursor))
            tools.extend(page.tools)
    return session, tools


async def connect_allowlisted_mcp_tools(config: HearthMcpConfig) -> McpToolSession:
    """Discover configured stdio tools, independently of whether they can run."""
    registry = ToolRegistry()
    if not mcp_enabled_from_env():
        return McpToolSession(registry)

    inventory: list[McpToolInventoryEntry] = []
    async with AsyncExitStack() as connections:
        for entry in {entry.name: entry for entry in config.servers}.values():
            try:
                async with AsyncExitStack() as connection:
                    session, definitions = await _discover_tools(entry, connection)
                    connections.push_async_callback(connection.pop_all().aclose)
            except Exception as exc:
                logger.warning("Local MCP server failed discovery ({})", type(exc).__name__)
                continue

            for definition in definitions:
                annotations = definition.annotations
                read_only_hint = None if annotations is None else (
                    annotations.readOnlyHint if _MCP_V1 else annotations.read_only_hint
                )
                available = (
                    definition.name != "*"
                    and definition.name in entry.allowed_tools
                    and definition.name not in entry.side_effect_tools
                    and read_only_hint is True
                )
                inventory.append(McpToolInventoryEntry(
                    entry.name, definition.name, definition.description,
                    "available" if available else "not available yet",
                ))
                if available:
                    # Nanobot still consumes the MCP 1.x tool definition fields.
                    tool_definition = definition if _MCP_V1 else SimpleNamespace(
                        name=definition.name,
                        description=definition.description,
                        inputSchema=definition.input_schema,
                        annotations=SimpleNamespace(readOnlyHint=True),
                    )
                    wrapper_type = MCPToolWrapper if _MCP_V1 else _Mcp2ToolWrapper
                    wrapper = wrapper_type(
                        session, entry.name, tool_definition, tool_timeout=int(entry.timeout_seconds),
                    )
                    registry.register(_ReadOnlyMcpTool(wrapper))
        return McpToolSession(registry, tuple(inventory), connections.pop_all())


def load_mcp_config_from_settings(
    *,
    config_path: Path | str | None = None,
    home: Path | None = None,
) -> HearthMcpConfig | None:
    path = resolve_mcp_config_path(explicit=config_path, home=home)
    if path is None:
        return None
    return load_mcp_config(path)

