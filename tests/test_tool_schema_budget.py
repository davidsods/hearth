"""HEA-44 / HEA-79: everyday compute is not a model tool and does not grow the wire set."""

from __future__ import annotations

import json

from pydantic_ai.tools import ToolDefinition
from pydantic_ai.toolsets.function import FunctionToolset

from hearth_daemon.agent import build_agent
from hearth_daemon.config import Settings
from hearth_daemon.context_budget import chars_to_estimated_tokens
from hearth_daemon.model_observability import registered_function_tool_names
from hearth_daemon.tool_prepare import MAX_OFFERED_TOOLS_PER_TURN, offered_tools_for_user_turn

# HEA-44 planning cap. Everyday questions never reach this set.
SCHEMA_TOKEN_CAP = 1500
# Measured with scripts/measure_tool_schema_tokens.py on this branch (HEA-79 adds 0).
SCENARIOS = (
    "What is the capital of France?",
    "Please look up weather on the web",
    "Find my tax PDF on this Mac",
    "List skills",
    "Remember that my favorite color is blue",
    "What is 17 * 23?",
)


def _schema_tokens(agent, names: list[str]) -> int:
    defs: list[ToolDefinition] = []
    for toolset in agent.toolsets:
        if not isinstance(toolset, FunctionToolset):
            continue
        for name in names:
            tool = toolset.tools.get(name)
            if tool is None:
                continue
            defs.append(
                ToolDefinition(
                    name=name,
                    description=getattr(tool, "description", "") or "",
                    parameters_json_schema=getattr(tool, "parameters_json_schema", {})
                    or {"type": "object", "properties": {}},
                )
            )
    payload = [
        {
            "type": "function",
            "function": {
                "name": item.name,
                "description": item.description,
                "parameters": item.parameters_json_schema,
            },
        }
        for item in defs
    ]
    raw = json.dumps(payload, sort_keys=True).encode("utf-8")
    return chars_to_estimated_tokens(len(raw))


def test_everyday_is_not_offered_and_wire_set_stays_within_cap() -> None:
    agent = build_agent(Settings())
    registered = registered_function_tool_names(agent)
    assert "everyday" not in registered
    assert MAX_OFFERED_TOOLS_PER_TURN == 7
    for prompt in SCENARIOS:
        offered = offered_tools_for_user_turn(prompt, registered)
        assert "everyday" not in offered
        assert len(offered) <= MAX_OFFERED_TOOLS_PER_TURN
        assert _schema_tokens(agent, offered) <= SCHEMA_TOKEN_CAP
