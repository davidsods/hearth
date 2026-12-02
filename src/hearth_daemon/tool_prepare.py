"""Per-turn function tool visibility via pydantic-ai PrepareTools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

ToolProfile = Literal["all", "none", "no_web"]

RESEARCH_WEB_TOOL_NAME = "research_web_page"


def advertised_tool_names_for_profile(
    all_tool_names: list[str],
    profile: ToolProfile,
) -> list[str]:
    """Tool names that will be sent to Ollama for this profile (mirrors prepare_hearth_tools)."""
    if profile == "none":
        return []
    if profile == "no_web":
        return [n for n in all_tool_names if n != RESEARCH_WEB_TOOL_NAME]
    return list(all_tool_names)


async def prepare_hearth_tools(
    ctx: RunContext[Any], tool_defs: list[ToolDefinition]
) -> list[ToolDefinition]:
    """Strip tools from the model request unless this turn's profile allows them."""
    profile: ToolProfile = getattr(ctx.deps, "tool_profile", "all")
    if profile == "none":
        return []
    if profile == "no_web":
        return [td for td in tool_defs if td.name != RESEARCH_WEB_TOOL_NAME]
    return tool_defs