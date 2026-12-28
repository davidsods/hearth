"""Per-turn function tool visibility (nanobot registry; ported from hearth_daemon)."""

from __future__ import annotations

import re
from typing import Literal

from hearth_nb.reminders.routing import REMINDER_TOOL_NAMES as REMINDER_INTENT_TOOLS

ToolProfile = Literal["all", "none", "no_web"]

MAX_OFFERED_TOOLS_PER_TURN = 7

RESEARCH_WEB_TOOL_NAME = "research_web_page"
SEARCH_WEB_TOOL_NAME = "search_web"
WEB_PRESEARCH_TOOL_NAMES = frozenset({SEARCH_WEB_TOOL_NAME, RESEARCH_WEB_TOOL_NAME})
WEB_INTENT_TOOLS = frozenset(WEB_PRESEARCH_TOOL_NAMES)
WEB_FETCH_ONLY_TOOLS = frozenset({RESEARCH_WEB_TOOL_NAME})
BROWSER_READ_INTENT_TOOLS = frozenset({
    "browser_open",
    "browser_read",
    "browser_extract",
    "browser_find_links",
})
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
EVERYDAY_INTENT_TOOLS = frozenset({"everyday_compute"})
SPREADSHEET_INTENT_TOOLS = frozenset({"query_spreadsheet"})


def web_research_tool_allowlist(user_text: str) -> frozenset[str]:
    """Tool names for ``TurnIntent.WEB_RESEARCH`` after URL vs search routing."""
    from hearth_nb.browser.flags import nb_browser_enabled
    from hearth_nb.browser.scope import browser_form_request, page_actions_requested
    from hearth_nb.flags import nb_browser_actions_enabled
    from hearth_nb.turn_policy import (
        user_message_contains_https_url,
        user_message_wants_browser_read_turn,
    )

    stripped = (user_text or "").strip()
    if browser_form_request(stripped) and user_message_wants_browser_read_turn(stripped):
        return BROWSER_READ_INTENT_TOOLS | {"browser_fill", "browser_click", "browser_submit"}
    if nb_browser_actions_enabled() and (action := re.match(r"(?:browser_)?(fill(?! (?:me|us) in\b)|click|submit)\b", stripped, re.I)):
        return BROWSER_READ_INTENT_TOOLS | {f"browser_{action[1].lower()}"}
    if nb_browser_enabled() and user_message_wants_browser_read_turn(stripped):
        commands = re.sub(r"https?://\S+", "", stripped.lower())
        actions = re.findall(r"(?:^|[.!?,;]\s*|\b(?:and|then|to)\s+)(?:browser_)?(click|fill|submit)\b", commands)
        actions = {*actions, *page_actions_requested(stripped)}
        if nb_browser_actions_enabled() and actions and "read-only" not in stripped.lower():
            return BROWSER_READ_INTENT_TOOLS | {f"browser_{action}" for action in actions}
        return BROWSER_READ_INTENT_TOOLS
    fetch_only = user_message_contains_https_url(stripped)
    if fetch_only and nb_browser_enabled():
        from hearth_nb.browser.site_links import site_links_requested

        if site_links_requested(stripped):
            return BROWSER_READ_INTENT_TOOLS
    return WEB_FETCH_ONLY_TOOLS if fetch_only else WEB_INTENT_TOOLS


def _catalog_tool_priority(names: list[str]) -> list[str]:
    from hearth_nb.tools.catalog import hearth_tool_catalog

    order = {e.name: i for i, e in enumerate(hearth_tool_catalog())}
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
) -> list[str]:
    """Tool names that will be sent to Ollama after profile, intent, and stub filters."""
    if profile == "none":
        return []
    names = list(all_tool_names)
    if profile == "no_web":
        names = [n for n in names if n != RESEARCH_WEB_TOOL_NAME]
    from hearth_nb.tools.catalog import tool_name_offered_to_model
    from hearth_nb.turn_policy import (
        user_message_preference_incomplete,
        user_message_requests_preference_save,
        user_message_requests_stub_capability,
    )

    names = [
        n
        for n in names
        if tool_name_offered_to_model(n) or n.startswith("mcp_")
    ]

    if tool_allowlist is not None:
        names = [n for n in names if n in tool_allowlist]
    elif profile == "all":
        names = [n for n in names if n in WEB_INTENT_TOOLS or n.startswith("mcp_")]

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
) -> list[str]:
    """Tool names that will be sent to Ollama for this profile (mirrors prepare_hearth_tools)."""
    return resolve_offered_tool_names(
        all_tool_names,
        profile=profile,
        user_turn_text=user_turn_text,
        tool_allowlist=tool_allowlist,
        web_presearch_done=web_presearch_done,
    )


def offered_tools_for_user_turn(
    user_text: str, all_tool_names: list[str]
) -> list[str]:
    """Resolve advertised tools for a user message (routing evals and unit tests)."""
    from hearth_nb.intent_router import route_from_intent

    route = route_from_intent(user_text)
    return resolve_offered_tool_names(
        all_tool_names,
        profile=route.tool_profile,
        user_turn_text=user_text,
        tool_allowlist=route.tool_allowlist,
    )
