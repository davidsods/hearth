#!/usr/bin/env python3
"""Estimate OpenAI-wire JSON schema token cost for offered tools (HEA-44)."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from hearth_daemon.agent import build_agent
from hearth_daemon.config import Settings
from hearth_daemon.context_budget import chars_to_estimated_tokens
from hearth_daemon.model_observability import registered_function_tool_names
from hearth_daemon.tool_prepare import MAX_OFFERED_TOOLS_PER_TURN, offered_tools_for_user_turn
from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets.function import FunctionToolset


def _tool_defs_for_names(agent, names: list[str]) -> list[ToolDefinition]:
    out: list[ToolDefinition] = []
    for toolset in agent.toolsets:
        if isinstance(toolset, FunctionToolset):
            for name in names:
                tool = toolset.tools.get(name)
                if tool is None:
                    continue
                out.append(
                    ToolDefinition(
                        name=name,
                        description=getattr(tool, "description", "") or "",
                        parameters_json_schema=getattr(tool, "parameters_json_schema", {})
                        or {"type": "object", "properties": {}},
                    )
                )
    return out


def schema_bytes_for_tools(defs: list[ToolDefinition]) -> int:
    payload = [
        {
            "type": "function",
            "function": {
                "name": d.name,
                "description": d.description,
                "parameters": d.parameters_json_schema,
            },
        }
        for d in defs
    ]
    return len(json.dumps(payload, sort_keys=True).encode("utf-8"))


def main() -> None:
    settings = Settings()
    agent = build_agent(settings)
    all_names = registered_function_tool_names(agent)
    scenarios = [
        ("plain_question", "What is the capital of France?"),
        ("web_research", "Please look up weather on the web"),
        ("file_search", "Find my tax PDF on this Mac"),
        ("skills", "List skills"),
        ("preference", "Remember that my favorite color is blue"),
    ]
    print(f"MAX_OFFERED_TOOLS_PER_TURN={MAX_OFFERED_TOOLS_PER_TURN}")
    print("scenario\toff.tools\test_tokens\tschema_bytes")
    for label, prompt in scenarios:
        offered = offered_tools_for_user_turn(prompt, all_names)
        defs = _tool_defs_for_names(agent, offered)
        schema_bytes = schema_bytes_for_tools(defs)
        est = chars_to_estimated_tokens(schema_bytes)
        print(f"{label}\t{len(offered)}\t{est}\t{schema_bytes}")
        for name in offered:
            one = _tool_defs_for_names(agent, [name])
            one_bytes = schema_bytes_for_tools(one)
            print(f"  - {name}: ~{chars_to_estimated_tokens(one_bytes)} est tokens ({one_bytes} bytes)")


if __name__ == "__main__":
    main()