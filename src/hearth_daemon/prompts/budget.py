"""System + tool schema size estimates for context budget checks."""

from __future__ import annotations

import json
from typing import Any

from hearth_daemon.prompts.loader import estimate_token_count


def estimate_tool_schema_chars(agent: Any, *, tool_profile: str = "all") -> int:
    """
    Rough JSON size of tool definitions that could be sent on the wire.

    Uses registered tool schemas only (not a live PrepareTools filter).
    """
    from hearth_daemon.model_observability import registered_function_tool_names
    from hearth_daemon.tool_prepare import advertised_tool_names_for_profile

    all_names = registered_function_tool_names(agent)
    wire_names = advertised_tool_names_for_profile(all_names, tool_profile)  # type: ignore[arg-type]
    total = 0
    for toolset in agent.toolsets:
        tools = getattr(toolset, "tools", None)
        if not isinstance(tools, dict):
            continue
        for name, tool in tools.items():
            if name not in wire_names:
                continue
            td = getattr(tool, "tool_def", None) or getattr(tool, "definition", None)
            schema = getattr(td, "parameters_json_schema", None) if td else None
            if schema is None:
                total += 200
                continue
            total += len(json.dumps(schema, separators=(",", ":")))
            desc = getattr(td, "description", "") or ""
            total += len(desc)
            total += len(name)
    return total


def combined_prompt_and_tools_token_est(
    system_prompt_chars: int,
    tool_schema_chars: int,
) -> int:
    return estimate_token_count(system_prompt_chars + tool_schema_chars)