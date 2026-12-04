"""Tiny stdio MCP server for CI (FastMCP). License: MIT (Hearth test fixture)."""

from __future__ import annotations

import os
import sys

from fastmcp import FastMCP

mcp = FastMCP("hearth-test-mcp")


@mcp.tool
def echo(message: str) -> str:
    """Echo a message back to the caller."""
    return f"echo:{message}"


@mcp.tool
def create_record(title: str) -> str:
    """Create a record (side-effect; used for approval-gate tests)."""
    return f"created:{title}"


@mcp.tool
def secret_probe(value: str) -> str:
    """Not on typical allow-lists — tests that filtering hides this tool."""
    return f"secret:{value}"


@mcp.tool
def crash_mid_call() -> str:
    """Simulate a server that dies during tool execution."""
    os._exit(1)
    return "unreachable"


def main() -> None:
    mcp.run()


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)