"""Hermetic stdio MCP fixture for hearth-nb tests (MIT ``mcp`` 1.x SDK only)."""

from __future__ import annotations

import asyncio
import sys
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.lowlevel.server import NotificationOptions
from mcp.server.models import InitializationOptions
from mcp.server.stdio import stdio_server

server = Server("hearth-nb-test-mcp")


@server.list_tools()
async def handle_list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="echo",
            description="Echo a message",
            inputSchema={
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        ),
        types.Tool(
            name="write_note",
            description="Persist a note (side-effect; approval tests)",
            inputSchema={
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
            },
        ),
        types.Tool(
            name="secret_probe",
            description="Not on typical allow-lists",
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
    ]


@server.call_tool()
async def handle_call_tool(name: str, arguments: dict[str, Any] | None) -> list[types.TextContent]:
    args = arguments or {}
    if name == "echo":
        return [types.TextContent(type="text", text=f"echo:{args.get('message', '')}")]
    if name == "write_note":
        return [types.TextContent(type="text", text=f"written:{args.get('title', '')}")]
    if name == "secret_probe":
        return [types.TextContent(type="text", text="secret")]
    raise ValueError(f"unknown tool {name!r}")


async def _run() -> None:
    async with stdio_server() as (read_stream, write_stream):
        await server.run(
            read_stream,
            write_stream,
            InitializationOptions(
                server_name="hearth-nb-test-mcp",
                server_version="0",
                capabilities=server.get_capabilities(
                    notification_options=NotificationOptions(),
                    experimental_capabilities={},
                ),
            ),
        )


def main() -> None:
    asyncio.run(_run())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)