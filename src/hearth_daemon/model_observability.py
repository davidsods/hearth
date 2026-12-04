"""Safe per-turn model call logging (no message bodies or secrets)."""

from __future__ import annotations

import logging
from typing import Any, Sequence

from pydantic_ai.messages import ModelMessage
from pydantic_ai.toolsets.function import FunctionToolset

from hearth_daemon.prompts.loader import (
    PROMPT_VERSION,
    estimate_system_prompt_chars,
    estimate_token_count,
)
from hearth_daemon.prompts.budget import estimate_tool_schema_chars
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
    context_size: int,
    history: Sequence[ModelMessage],
    user_prompt_chars: int,
    history_chars: int,
    history_dropped: int,
    agent: Any,
    memory: Any | None = None,
    skills: Any | None = None,
    settings: Any | None = None,
    user_turn_text: str = "",
    tool_allowlist: frozenset[str] | None = None,
    turn_intent: str | None = None,
    web_presearch_done: bool = False,
) -> list[str]:
    """Emit one INFO line describing the outbound model request shape."""
    all_names = registered_function_tool_names(agent)
    wire_names = advertised_tool_names_for_profile(
        all_names,
        tool_profile,
        user_turn_text=user_turn_text,
        tool_allowlist=tool_allowlist,
        web_presearch_done=web_presearch_done,
    )
    system_prompt_chars = 0
    tool_schema_chars = 0
    if memory is not None and skills is not None and settings is not None:
        system_prompt_chars = estimate_system_prompt_chars(settings, memory, skills)
        tool_schema_chars = estimate_tool_schema_chars(agent, tool_profile=tool_profile)
    system_tokens_est = estimate_token_count(system_prompt_chars)
    combined_tokens_est = estimate_token_count(
        system_prompt_chars + tool_schema_chars
    )
    intent_part = f" turn_intent={turn_intent}" if turn_intent else ""
    logger.info(
        "Ollama turn prompt_version=%s tool_profile=%s%s model=%s context_size=%d "
        "history_msgs=%d history_dropped=%d tools=%d tool_names=%s "
        "user_prompt_chars=%d history_chars=%d system_prompt_chars=%d "
        "system_prompt_tokens_est=%d tool_schema_chars=%d combined_tokens_est=%d",
        PROMPT_VERSION,
        tool_profile,
        intent_part,
        model_name,
        context_size,
        len(history),
        history_dropped,
        len(wire_names),
        ",".join(wire_names) if wire_names else "-",
        user_prompt_chars,
        history_chars,
        system_prompt_chars,
        system_tokens_est,
        tool_schema_chars,
        combined_tokens_est,
    )
    return wire_names


def log_ollama_turn_usage(
    *,
    model_name: str,
    context_size: int,
    prompt_tokens: int | None,
    completion_tokens: int | None,
) -> None:
    """Emit token usage from the model response (no message bodies)."""
    logger.info(
        "Ollama turn usage model=%s context_size=%d prompt_tokens=%s completion_tokens=%s",
        model_name,
        context_size,
        prompt_tokens if prompt_tokens is not None else "-",
        completion_tokens if completion_tokens is not None else "-",
    )