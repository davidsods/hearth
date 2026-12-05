"""Load Hearth MCP allow-list config (JSON or TOML; stdio servers only)."""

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
class HearthMcpServerConfig:
    name: str
    command: str
    args: tuple[str, ...]
    allowed_tools: frozenset[str]
    side_effect_tools: frozenset[str]
    timeout_seconds: float
    env: dict[str, str] = field(default_factory=dict)
    cwd: str | None = None


@dataclass(frozen=True)
class HearthMcpConfig:
    servers: tuple[HearthMcpServerConfig, ...]


def _parse_server(raw: dict[str, Any]) -> HearthMcpServerConfig:
    name = str(raw.get("name", "")).strip()
    if not name:
        raise ValueError("MCP server entry requires non-empty name")
    if raw.get("url") or raw.get("type") in {"sse", "streamableHttp"}:
        raise ValueError(
            f"MCP server {name!r}: remote HTTP/SSE MCP is disabled in hearth-nb"
        )
    if raw.get("auth") == "oauth":
        raise ValueError(f"MCP server {name!r}: MCP OAuth is disabled in hearth-nb")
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
    timeout = float(raw.get("timeout_seconds") or 30.0)
    env_raw = raw.get("env") or {}
    env = {str(k): str(v) for k, v in env_raw.items()} if isinstance(env_raw, dict) else {}
    cwd = raw.get("cwd")
    cwd_str = str(cwd) if cwd else None
    return HearthMcpServerConfig(
        name=name,
        command=command,
        args=args,
        allowed_tools=allowed_tools,
        side_effect_tools=side_effect_tools,
        timeout_seconds=timeout,
        env=env,
        cwd=cwd_str,
    )


def _normalize_document(data: dict[str, Any]) -> HearthMcpConfig:
    servers_raw = data.get("servers")
    if servers_raw is None and "mcpServers" in data:
        raise ValueError(
            "Hearth MCP config must use a top-level servers list with allowed_tools"
        )
    if not isinstance(servers_raw, list) or not servers_raw:
        raise ValueError("MCP config requires non-empty servers list")
    servers = tuple(_parse_server(entry) for entry in servers_raw if isinstance(entry, dict))
    if not servers:
        raise ValueError("MCP config servers list contained no valid entries")
    return HearthMcpConfig(servers=servers)


def load_mcp_config(path: Path) -> HearthMcpConfig:
    text = path.read_bytes()
    if path.suffix.lower() == ".toml":
        data = tomllib.loads(text.decode("utf-8"))
    else:
        data = json.loads(text.decode("utf-8"))
    if not isinstance(data, dict):
        raise ValueError("MCP config root must be an object")
    return _normalize_document(data)