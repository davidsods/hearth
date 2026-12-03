"""Safe per-turn model call logging (no message bodies or secrets)."""

from __future__ import annotations

import logging
from typing import Any, Sequence

from pydantic_ai.messages import ModelMessage
from pydantic_ai.toolsets.function import FunctionToolset

from hearth_daemon.tool_prepare import ToolProfile, advertised_tool_names_for_profile

logger = logging.getLogger(__name__)


def registered_function_tool_names(agent: Any) -> list[str]:
    """Names of function tools registered on the agent (output tools excluded)."""
    names: list[str] = []
    for toolset in agent.toolsets:
        if isinstance(toolset, FunctionToolset):
            names.extend(sorted(toolset.tools.keys()))
    return sorted(set(names))


def log_ollama_turn_context(
    *,
    tool_profile: ToolProfile,
    model_name: str,
    history: Sequence[ModelMessage],
    user_prompt_chars: int,
    history_chars: int,
    agent: Any,
    user_turn_text: str = "",
    tool_allowlist: frozenset[str] | None = None,
    turn_intent: str | None = None,
) -> list[str]:
    """Emit one INFO line describing the outbound model request shape."""
    all_names = registered_function_tool_names(agent)
    wire_names = advertised_tool_names_for_profile(
        all_names,
        tool_profile,
        user_turn_text=user_turn_text,
        tool_allowlist=tool_allowlist,
    )
    intent_part = f" turn_intent={turn_intent}" if turn_intent else ""
    logger.info(
        "Ollama turn tool_profile=%s%s model=%s history_msgs=%d tools=%d "
        "tool_names=%s prompt_chars=%d history_chars=%d",
        tool_profile,
        intent_part,
        model_name,
        len(history),
        len(wire_names),
        ",".join(wire_names) if wire_names else "-",
        user_prompt_chars,
        history_chars,
    )
    return wire_names