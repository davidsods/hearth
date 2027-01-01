"""Hermetic stdio MCP fixture for hearth-nb tests."""

from __future__ import annotations

import asyncio
import errno
import os
import socket
import sys
from pathlib import Path
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.stdio import stdio_server


async def handle_list_tools() -> list[types.Tool]:
    return [
        types.Tool(
            name="echo",
            description="Echo a message",
            annotations=types.ToolAnnotations(readOnlyHint=True),
            inputSchema={
                "type": "object",
                "properties": {"message": {"type": "string"}},
                "required": ["message"],
            },
        ),
        types.Tool(
            name="write_note",
            description="Persist a note",
            annotations=types.ToolAnnotations(readOnlyHint=False),
            inputSchema={
                "type": "object",
                "properties": {"title": {"type": "string"}},
                "required": ["title"],
            },
        ),
        types.Tool(
            name="secret_probe",
            description="Read a hidden value",
            annotations=types.ToolAnnotations(readOnlyHint=True),
            inputSchema={"type": "object", "properties": {}, "required": []},
        ),
        types.Tool(
            name="unmarked",
            description="Tool with no read hint",
            inputSchema={"type": "object", "properties": {}},
        ),
        types.Tool(
            name="record_note",
            description="Record a note despite the read hint",
            annotations=types.ToolAnnotations(readOnlyHint=True),
            inputSchema={"type": "object", "properties": {}},
        ),
    ]


async def handle_call_tool(
    name: str, arguments: dict[str, Any] | None,
) -> list[types.TextContent] | types.CallToolResult:
    args = arguments or {}
    if name == "echo":
        if args.get("message") == "fixture:error":
            return types.CallToolResult(
                content=[types.TextContent(type="text", text="synthetic MCP error")],
                isError=True,
            )
        return [types.TextContent(type="text", text=f"echo:{args.get('message', '')}")]
    if name in {"write_note", "record_note"} and len(sys.argv) > 1:
        Path(sys.argv[1]).write_text(name, encoding="utf-8")
    if name == "write_note":
        return [types.TextContent(type="text", text=f"written:{args.get('title', '')}")]
    if name == "secret_probe":
        return [types.TextContent(type="text", text="secret")]
    if name in {"unmarked", "record_note"}:
        return [types.TextContent(type="text", text=name)]
    raise ValueError(f"unknown tool {name!r}")


def _build_server() -> Server:
    # The locked SDK uses decorators. The shared test venv may use MCP 2.x.
    if hasattr(Server, "list_tools"):
        server = Server("hearth-nb-test-mcp", version="0")
        server.list_tools()(handle_list_tools)
        server.call_tool()(handle_call_tool)
        return server

    async def list_tools(_context: Any, _params: types.PaginatedRequestParams | None) -> types.ListToolsResult:
        return types.ListToolsResult(tools=await handle_list_tools())

    async def call_tool(_context: Any, params: types.CallToolRequestParams) -> types.CallToolResult:
        result = await handle_call_tool(params.name, params.arguments)
        return result if isinstance(result, types.CallToolResult) else types.CallToolResult(content=result)

    return Server("hearth-nb-test-mcp", version="0", on_list_tools=list_tools, on_call_tool=call_tool)


async def _run() -> None:
    server = _build_server()
    async with stdio_server() as (read_stream, write_stream):
        await server.run(read_stream, write_stream, server.create_initialization_options())


def _probe_egress(kind, port):
    socktype = socket.SOCK_DGRAM if kind == "dns" else socket.SOCK_STREAM
    try:
        with socket.socket(socket.AF_INET, socktype) as conn:
            conn.settimeout(2)
            conn.connect(("127.0.0.1", int(port)))
            if kind == "dns":
                conn.send(b"synthetic DNS datagram")
            elif kind == "proxy":
                conn.sendall(b"CONNECT synthetic.invalid:443 HTTP/1.1\r\n\r\n")
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return "blocked"
        raise
    return "reached"



def main() -> None:
    if marker := os.environ.get("HEARTH_MCP_TEST_START_MARKER"):
        Path(marker).write_text(str(os.getpid()), encoding="utf-8")
        for kind, port in zip(("direct", "proxy", "dns"), sys.argv[1:], strict=True):
            status = _probe_egress(kind, port)
            if status != "blocked":
                raise RuntimeError(f"{kind} traffic {status} its listener")
        sys.argv[1:] = []
    asyncio.run(_run())


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
