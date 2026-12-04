"""Per-turn function tool visibility via pydantic-ai PrepareTools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

ToolProfile = Literal["all", "none", "no_web"]

RESEARCH_WEB_TOOL_NAME = "research_web_page"
WEB_PRESEARCH_TOOL_NAMES = frozenset({"search_web", RESEARCH_WEB_TOOL_NAME})
SAVE_PREFERENCE_TOOL_NAME = "save_preference"
PROPOSE_SKILL_TOOL_NAME = "propose_skill"
SEARCH_LOCAL_FILES_TOOL_NAME = "search_local_files"


def advertised_tool_names_for_profile(
    all_tool_names: list[str],
    profile: ToolProfile,
) -> list[str]:
    """Tool names that will be sent to Ollama for this profile (mirrors prepare_hearth_tools)."""
    if profile == "none":
        return []
    from hearth_daemon.tools.catalog import tool_name_offered_to_model

    if profile == "no_web":
        names = [n for n in all_tool_names if n != RESEARCH_WEB_TOOL_NAME]
    else:
        names = list(all_tool_names)
    return [n for n in names if tool_name_offered_to_model(n)]


async def prepare_hearth_tools(
    ctx: RunContext[Any], tool_defs: list[ToolDefinition]
) -> list[ToolDefinition]:
    """Strip tools from the model request unless this turn's profile allows them."""
    profile: ToolProfile = getattr(ctx.deps, "tool_profile", "all")
    if profile == "none":
        return []
    filtered = tool_defs
    if profile == "no_web":
        filtered = [td for td in filtered if td.name != RESEARCH_WEB_TOOL_NAME]
    from hearth_daemon.tools.catalog import tool_name_offered_to_model
    from hearth_daemon.turn_policy import (
        user_message_preference_incomplete,
        user_message_requests_preference_save,
        user_message_requests_stub_capability,
    )

    filtered = [td for td in filtered if tool_name_offered_to_model(td.name)]
    if getattr(ctx.deps, "web_presearch_done", False):
        # Web-intent turn already searched in code: only web tools stay on the wire
        # (llama3.2 otherwise wanders into search_local_files). search_web stays visible
        # because hiding it makes small models print a fake JSON call; it returns the
        # cached pre-search result.
        filtered = [td for td in filtered if td.name in WEB_PRESEARCH_TOOL_NAMES]

    user_text = getattr(ctx.deps, "user_turn_text", "") or ""
    if user_message_requests_preference_save(user_text):
        filtered = [td for td in filtered if td.name != PROPOSE_SKILL_TOOL_NAME]
    if user_message_preference_incomplete(user_text):
        filtered = [td for td in filtered if td.name != SAVE_PREFERENCE_TOOL_NAME]
    if user_message_preference_incomplete(user_text) or user_message_requests_stub_capability(
        user_text
    ):
        filtered = [td for td in filtered if td.name != SEARCH_LOCAL_FILES_TOOL_NAME]

    from hearth_daemon.mcp.budget import apply_tool_budget
    from hearth_daemon.tools.catalog import runtime_mcp_tool_names

    mcp_names = runtime_mcp_tool_names()
    filtered, _report = apply_tool_budget(filtered, mcp_tool_names=mcp_names)
    return filtered