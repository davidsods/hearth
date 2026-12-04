"""Load Hearth MCP server allow-list config (JSON or TOML)."""

from __future__ import annotations

import json
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SIDE_EFFECT_VERBS = frozenset({"create", "update", "delete", "send"})


def _infer_side_effects(tool_names: list[str], declared: list[str]) -> frozenset[str]:
    explicit = {t.strip() for t in declared if t.strip()}
    for name in tool_names:
        lower = name.lower()
        for verb in _SIDE_EFFECT_VERBS:
            if lower.startswith(verb) or f"_{verb}" in lower or verb in lower:
                explicit.add(name)
    return frozenset(explicit)


@dataclass(frozen=True)
class McpServerConfig:
    """One stdio MCP server entry from the allow-list file."""

    name: str
    command: str
    args: tuple[str, ...]
    allowed_tools: frozenset[str]
    side_effect_tools: frozenset[str]
    prefix: str
    timeout_seconds: float
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None


@dataclass(frozen=True)
class McpConfig:
    servers: tuple[McpServerConfig, ...]


def _parse_server(raw: dict[str, Any]) -> McpServerConfig:
    name = str(raw.get("name", "")).strip()
    if not name:
        raise ValueError("MCP server entry requires non-empty name")
    command = str(raw.get("command", "")).strip()
    if not command:
        raise ValueError(f"MCP server {name!r} requires command")
    args_raw = raw.get("args") or []
    if not isinstance(args_raw, list):
        raise ValueError(f"MCP server {name!r} args must be a list")
    args = tuple(str(a) for a in args_raw)
    allowed_raw = raw.get("allowed_tools") or []
    if not isinstance(allowed_raw, list) or not allowed_raw:
        raise ValueError(f"MCP server {name!r} requires non-empty allowed_tools")
    allowed_tools = frozenset(str(t).strip() for t in allowed_raw if str(t).strip())
    side_declared = list(raw.get("side_effect_tools") or [])
    side_effect_tools = _infer_side_effects(sorted(allowed_tools), side_declared)
    prefix = str(raw.get("prefix") or name).strip()
    timeout = float(raw.get("timeout_seconds") or 20.0)
    env_raw = raw.get("env") or {}
    env = {str(k): str(v) for k, v in env_raw.items()} if isinstance(env_raw, dict) else {}
    cwd = raw.get("cwd")
    cwd_str = str(cwd) if cwd else None
    return McpServerConfig(
        name=name,
        command=command,
        args=args,
        allowed_tools=allowed_tools,
        side_effect_tools=side_effect_tools,
        prefix=prefix,
        timeout_seconds=timeout,
        env=env,
        cwd=cwd_str,
    )


def _normalize_document(data: dict[str, Any]) -> McpConfig:
    servers_raw = data.get("servers")
    if servers_raw is None and "mcpServers" in data:
        # Claude/Cursor shape is not the Hearth allow-list — require explicit allowed_tools.
        raise ValueError(
            "Hearth MCP config must use a top-level servers list with allowed_tools "
            "(see docs/mcp-servers.md)"
        )
    if not isinstance(servers_raw, list) or not servers_raw:
        raise ValueError("MCP config requires non-empty servers list")
    servers = tuple(_parse_server(entry) for entry in servers_raw if isinstance(entry, dict))
    if not servers:
        raise ValueError("MCP config servers list contained no valid entries")
    return McpConfig(servers=servers)


def load_mcp_config(path: Path) -> McpConfig:
    """Load and validate the MCP allow-list from JSON or TOML."""
    text = path.read_bytes()
    if path.suffix.lower() == ".toml":
        data = tomllib.loads(text.decode("utf-8"))
    else:
        data = json.loads(text.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("MCP config root must be an object")
    return _normalize_document(data)