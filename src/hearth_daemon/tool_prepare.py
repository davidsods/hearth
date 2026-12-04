"""Per-turn function tool visibility via pydantic-ai PrepareTools."""

from __future__ import annotations

from typing import Any, Literal

from pydantic_ai import RunContext
from pydantic_ai.tools import ToolDefinition

ToolProfile = Literal["all", "none", "no_web"]

MAX_OFFERED_TOOLS_PER_TURN = 7

RESEARCH_WEB_TOOL_NAME = "research_web_page"
SEARCH_WEB_TOOL_NAME = "search_web"
WEB_PRESEARCH_TOOL_NAMES = frozenset({SEARCH_WEB_TOOL_NAME, RESEARCH_WEB_TOOL_NAME})
WEB_INTENT_TOOLS = frozenset(WEB_PRESEARCH_TOOL_NAMES)
WEB_FETCH_ONLY_TOOLS = frozenset({RESEARCH_WEB_TOOL_NAME})
SAVE_PREFERENCE_TOOL_NAME = "save_preference"
PROPOSE_SKILL_TOOL_NAME = "propose_skill"
SEARCH_LOCAL_FILES_TOOL_NAME = "search_local_files"

PREFERENCE_INTENT_TOOLS = frozenset({SAVE_PREFERENCE_TOOL_NAME, "list_preferences"})
PREFERENCE_INCOMPLETE_TOOLS = frozenset({"list_preferences"})
PREFERENCE_LIST_TOOLS = frozenset({"list_preferences"})
FILE_INTENT_TOOLS = frozenset({SEARCH_LOCAL_FILES_TOOL_NAME})
SKILL_INTENT_TOOLS = frozenset(
    {PROPOSE_SKILL_TOOL_NAME, "list_skills", "invoke_skill"}
)
REMINDER_INTENT_TOOLS = frozenset(
    {
        "add_reminder",
        "list_reminders",
        "update_reminder",
        "cancel_reminder",
        "complete_reminder",
    }
)


def _catalog_tool_priority(names: list[str]) -> list[str]:
    from hearth_daemon.tools.catalog import HEARTH_TOOL_CATALOG

    order = {e.name: i for i, e in enumerate(HEARTH_TOOL_CATALOG)}
    return sorted(names, key=lambda n: order.get(n, len(order)))


def cap_offered_tools(names: list[str], limit: int = MAX_OFFERED_TOOLS_PER_TURN) -> list[str]:
    """Keep at most ``limit`` tools, preferring catalog order (HEA-44)."""
    if len(names) <= limit:
        return names
    return _catalog_tool_priority(names)[:limit]


def resolve_offered_tool_names(
    all_tool_names: list[str],
    *,
    profile: ToolProfile,
    user_turn_text: str = "",
    tool_allowlist: frozenset[str] | None = None,
    web_presearch_done: bool = False,
    reminders_enabled: bool = False,
) -> list[str]:
    """Tool names that will be sent to Ollama after profile, intent, and stub filters."""
    if profile == "none":
        return []
    names = list(all_tool_names)
    if profile == "no_web":
        names = [n for n in names if n != RESEARCH_WEB_TOOL_NAME]
    from hearth_daemon.tools.catalog import tool_name_offered_to_model
    from hearth_daemon.turn_policy import (
        user_message_preference_incomplete,
        user_message_requests_preference_save,
        user_message_requests_stub_capability,
    )

    names = [
        n
        for n in names
        if tool_name_offered_to_model(n, reminders_enabled=reminders_enabled)
    ]

    if tool_allowlist is not None:
        names = [n for n in names if n in tool_allowlist]
    elif profile == "all":
        from hearth_daemon.tools.catalog import runtime_mcp_tool_names

        mcp_names = runtime_mcp_tool_names()
        if mcp_names:
            names = [n for n in names if n in WEB_INTENT_TOOLS or n in mcp_names]
        else:
            names = [n for n in names if n in WEB_INTENT_TOOLS]

    if web_presearch_done:
        names = [n for n in names if n in WEB_PRESEARCH_TOOL_NAMES]

    user_text = user_turn_text or ""
    if user_message_requests_preference_save(user_text):
        names = [n for n in names if n != PROPOSE_SKILL_TOOL_NAME]
    if user_message_preference_incomplete(user_text):
        names = [n for n in names if n != SAVE_PREFERENCE_TOOL_NAME]
    if user_message_preference_incomplete(user_text) or user_message_requests_stub_capability(
        user_text
    ):
        names = [n for n in names if n != SEARCH_LOCAL_FILES_TOOL_NAME]

    return cap_offered_tools(names)


def advertised_tool_names_for_profile(
    all_tool_names: list[str],
    profile: ToolProfile,
    *,
    user_turn_text: str = "",
    tool_allowlist: frozenset[str] | None = None,
    web_presearch_done: bool = False,
    reminders_enabled: bool = False,
) -> list[str]:
    """Tool names that will be sent to Ollama for this profile (mirrors prepare_hearth_tools)."""
    return resolve_offered_tool_names(
        all_tool_names,
        profile=profile,
        user_turn_text=user_turn_text,
        tool_allowlist=tool_allowlist,
        web_presearch_done=web_presearch_done,
        reminders_enabled=reminders_enabled,
    )


async def prepare_hearth_tools(
    ctx: RunContext[Any], tool_defs: list[ToolDefinition]
) -> list[ToolDefinition]:
    """Strip tools from the model request unless this turn's profile allows them."""
    profile: ToolProfile = getattr(ctx.deps, "tool_profile", "all")
    user_text = getattr(ctx.deps, "user_turn_text", "") or ""
    allowlist = getattr(ctx.deps, "tool_allowlist", None)
    presearch = bool(getattr(ctx.deps, "web_presearch_done", False))
    reminders_on = bool(getattr(ctx.deps, "reminders_enabled", False))
    allowed_names = set(
        resolve_offered_tool_names(
            [td.name for td in tool_defs],
            profile=profile,
            user_turn_text=user_text,
            tool_allowlist=allowlist,
            web_presearch_done=presearch,
            reminders_enabled=reminders_on,
        )
    )
    filtered = [td for td in tool_defs if td.name in allowed_names]

    from hearth_daemon.mcp.budget import apply_tool_budget
    from hearth_daemon.tools.catalog import runtime_mcp_tool_names

    mcp_names = runtime_mcp_tool_names()
    if mcp_names:
        filtered, _report = apply_tool_budget(filtered, mcp_tool_names=mcp_names)
    return filtered


def offered_tools_for_user_turn(
    user_text: str,
    all_tool_names: list[str],
    *,
    reminders_enabled: bool = False,
) -> list[str]:
    """Resolve advertised tools for a user message (routing evals and unit tests)."""
    from hearth_daemon.intent_router import route_from_intent

    route = route_from_intent(user_text, reminders_enabled=reminders_enabled)
    return resolve_offered_tool_names(
        all_tool_names,
        profile=route.tool_profile,
        user_turn_text=user_text,
        tool_allowlist=route.tool_allowlist,
        reminders_enabled=reminders_enabled,
    )