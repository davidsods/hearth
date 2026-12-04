"""MCP stdio client integration (PydanticAI MCPToolset)."""

from hearth_daemon.mcp.manager import McpManager
from hearth_daemon.mcp.paths import default_mcp_config_paths, resolve_mcp_config_path

__all__ = [
    "McpManager",
    "default_mcp_config_paths",
    "resolve_mcp_config_path",
]