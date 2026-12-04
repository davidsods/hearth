"""MCP allow-list config locations (macOS Application Support)."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.launch_agent_sync import default_app_support


def default_mcp_config_paths() -> tuple[Path, Path]:
    """JSON and TOML paths under ~/Library/Application Support/Hearth/."""
    base = default_app_support()
    return base / "mcp-servers.json", base / "mcp-servers.toml"


def resolve_mcp_config_path(explicit: Path | None = None) -> Path | None:
    """Return the first existing MCP config file, or None when disabled."""
    if explicit is not None:
        return explicit if explicit.is_file() else None
    json_path, toml_path = default_mcp_config_paths()
    if json_path.is_file():
        return json_path
    if toml_path.is_file():
        return toml_path
    return None