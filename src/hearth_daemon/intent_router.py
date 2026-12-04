"""Deterministic per-turn intent classification (HEA-47).

Classifies inbound user text before the main model run. Routing only selects
``tool_profile`` and the tool allow-list; the model always answers the turn.
"""

from __future__ import annotations

import logging
import os
import re
from enum import Enum
from typing import Any

from hearth_daemon.tool_prepare import (
    FILE_INTENT_TOOLS,
    PREFERENCE_INCOMPLETE_TOOLS,
    PREFERENCE_INTENT_TOOLS,
    PREFERENCE_LIST_TOOLS,
    REMINDER_INTENT_TOOLS,
    SKILL_INTENT_TOOLS,
    WEB_FETCH_ONLY_TOOLS,
    WEB_INTENT_TOOLS,
    ToolProfile,
)
from hearth_daemon.capabilities_help import user_message_requests_capabilities_help
from hearth_daemon.research_url_policy import urls_from_user_text
from hearth_daemon.turn_policy import (
    TurnRoute,
    _EXACT_REPLY,
    _GREETING_ONLY,
    _LOOKS_LIKE_FILE_REQUEST,
    _LOOKS_LIKE_SKILL_REQUEST,
    _MODEL_IDENTITY,
    user_message_contains_https_url,
    user_message_explicit_url_fetch_only,
    user_message_preference_incomplete,
    user_message_requests_preference_list,
    user_message_requests_preference_recall,
    user_message_requests_preference_save,
    user_message_implies_web_research,
    user_message_reminder_cancel,
    user_message_reminder_edit,
    user_message_reminder_list,
    user_message_requests_reminder_action,
    user_message_requests_stub_capability,
    user_message_requests_web_research,
)

logger = logging.getLogger(__name__)


class TurnIntent(str, Enum):
    """Fixed intent labels for turn routing (deterministic, no model classifier)."""

    EMPTY = "empty"
    EXACT_REPLY = "exact_reply"
    IDENTITY = "identity"
    GREETING = "greeting"
    CHITCHAT_NO_TOOLS = "chitchat_no_tools"
    QUESTION_NO_TOOLS = "question_no_tools"
    WEB_RESEARCH = "web_research"
    FILE_LOCAL = "file_local"
    SKILL = "skill"
    PREFERENCE_SAVE = "preference_save"
    PREFERENCE_INCOMPLETE = "preference_incomplete"
    PREFERENCE_LIST = "preference_list"
    PREFERENCE_RECALL = "preference_recall"
    STUB_CAPABILITY = "stub_capability"
    REMINDER = "reminder"
    CAPABILITIES_HELP = "capabilities_help"


def _reminders_enabled_default() -> bool:
    return os.environ.get("HEARTH_REMINDERS_ENABLED", "").lower() in ("1", "true", "yes")


def classify_turn_intent(user_text: str, *, reminders_enabled: bool | None = None) -> TurnIntent:
    """Classify one inbound user message (keyword and pattern router)."""
    reminders_on = (
        reminders_enabled if reminders_enabled is not None else _reminders_enabled_default()
    )
    stripped = user_text.strip()
    if not stripped:
        return TurnIntent.EMPTY

    if _EXACT_REPLY.match(stripped):
        return TurnIntent.EXACT_REPLY
    if _MODEL_IDENTITY.match(stripped):
        return TurnIntent.IDENTITY
    if _GREETING_ONLY.match(stripped):
        return TurnIntent.GREETING

    if user_message_requests_capabilities_help(stripped):
        return TurnIntent.CAPABILITIES_HELP

    if user_message_preference_incomplete(stripped):
        return TurnIntent.PREFERENCE_INCOMPLETE
    if reminders_on and user_message_requests_reminder_action(stripped):
        return TurnIntent.REMINDER
    if user_message_requests_stub_capability(stripped) or (
        not reminders_on and user_message_requests_reminder_action(stripped)
    ):
        return TurnIntent.STUB_CAPABILITY
    if user_message_contains_https_url(stripped):
        return TurnIntent.WEB_RESEARCH
    if user_message_requests_web_research(stripped) or user_message_implies_web_research(
        stripped
    ):
        return TurnIntent.WEB_RESEARCH
    if user_message_requests_preference_save(stripped):
        return TurnIntent.PREFERENCE_SAVE
    if user_message_requests_preference_list(stripped):
        return TurnIntent.PREFERENCE_LIST
    if _LOOKS_LIKE_SKILL_REQUEST(stripped):
        return TurnIntent.SKILL
    if _LOOKS_LIKE_FILE_REQUEST(stripped):
        return TurnIntent.FILE_LOCAL
    if user_message_requests_preference_recall(stripped):
        return TurnIntent.PREFERENCE_RECALL

    # Plain factual / chit-chat: model only, no tools.
    return TurnIntent.QUESTION_NO_TOOLS


def build_turn_route(user_text: str, intent: TurnIntent) -> TurnRoute:
    """Map a classified intent to tool profile + bounded tool allow-list."""
    stripped = user_text.strip()

    if intent == TurnIntent.EMPTY:
        return TurnRoute(tool_profile="none", turn_intent=intent)

    no_tools_history_omit = TurnRoute(
        tool_profile="none",
        omit_model_history=True,
        turn_intent=intent,
    )
    no_tools_keep_history = TurnRoute(
        tool_profile="none",
        omit_model_history=False,
        turn_intent=intent,
    )

    if intent in (
        TurnIntent.EXACT_REPLY,
        TurnIntent.IDENTITY,
        TurnIntent.GREETING,
        TurnIntent.CAPABILITIES_HELP,
        TurnIntent.QUESTION_NO_TOOLS,
        TurnIntent.CHITCHAT_NO_TOOLS,
    ):
        return no_tools_history_omit

    # Recall must see the earlier remember turn; general factual chat still drops
    # history so poisoned threads cannot steer "what is the capital" turns (HEA-81).
    if intent in (TurnIntent.STUB_CAPABILITY, TurnIntent.PREFERENCE_RECALL):
        return no_tools_keep_history

    if intent == TurnIntent.REMINDER:
        allow = set(REMINDER_INTENT_TOOLS)
        if user_message_reminder_list(stripped):
            allow = {"list_reminders"}
        elif user_message_reminder_cancel(stripped):
            allow = {"cancel_reminder", "list_reminders"}
        elif user_message_reminder_edit(stripped):
            allow = {"update_reminder", "list_reminders"}
        else:
            allow = {"add_reminder", "list_reminders"}
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=frozenset(allow),
            turn_intent=intent,
        )

    if intent == TurnIntent.PREFERENCE_INCOMPLETE:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=PREFERENCE_INCOMPLETE_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.PREFERENCE_SAVE:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=PREFERENCE_INTENT_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.PREFERENCE_LIST:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=PREFERENCE_LIST_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.WEB_RESEARCH:
        allowlist = (
            WEB_FETCH_ONLY_TOOLS
            if user_message_contains_https_url(stripped)
            or user_message_explicit_url_fetch_only(stripped)
            else WEB_INTENT_TOOLS
        )
        return TurnRoute(
            tool_profile="all",
            omit_model_history=False,
            tool_allowlist=allowlist,
            turn_intent=intent,
        )

    if intent == TurnIntent.FILE_LOCAL:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=FILE_INTENT_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.SKILL:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=SKILL_INTENT_TOOLS,
            turn_intent=intent,
        )

    logger.warning("Unknown turn intent %r for message; falling back to no tools", intent)
    _ = stripped
    return no_tools_history_omit


def route_from_intent(user_text: str, *, reminders_enabled: bool | None = None) -> TurnRoute:
    """Classify and build the turn route, falling back to no tools on failure."""
    try:
        intent = classify_turn_intent(user_text, reminders_enabled=reminders_enabled)
        return build_turn_route(user_text, intent)
    except Exception:
        logger.exception("intent routing failed; falling back to no tools")
        return TurnRoute(
            tool_profile="none",
            omit_model_history=True,
            turn_intent=TurnIntent.QUESTION_NO_TOOLS,
        )


def _ambiguous_no_tools_route() -> TurnRoute:
    return TurnRoute(
        tool_profile="none",
        omit_model_history=True,
        turn_intent=TurnIntent.QUESTION_NO_TOOLS,
    )


async def resolve_turn_route(user_text: str, settings: Any) -> TurnRoute:
    """Deterministic-first routing with optional Ollama JSON schema (HEA-47)."""
    stripped = user_text.strip()
    reminders_on = bool(getattr(settings, "reminders_enabled", False))
    if urls_from_user_text(stripped):
        return route_from_intent(user_text, reminders_enabled=reminders_on)
    mode = (getattr(settings, "intent_router_mode", "hybrid") or "hybrid").lower()
    if mode == "deterministic":
        return route_from_intent(user_text, reminders_enabled=reminders_on)
    try:
        det = classify_turn_intent(user_text, reminders_enabled=reminders_on)
        if mode == "hybrid" and det != TurnIntent.QUESTION_NO_TOOLS:
            return build_turn_route(user_text, det)
        if mode in ("ollama", "hybrid"):
            from hearth_daemon.intent_router_ollama import classify_turn_intent_ollama

            ollama_intent = await classify_turn_intent_ollama(user_text, settings)
            if ollama_intent is not None:
                if (
                    not reminders_on
                    and ollama_intent == TurnIntent.REMINDER
                ):
                    ollama_intent = TurnIntent.STUB_CAPABILITY
                return build_turn_route(user_text, ollama_intent)
        if mode == "hybrid":
            return build_turn_route(user_text, det)
        if mode == "ollama":
            return route_from_intent(user_text, reminders_enabled=reminders_on)
        return _ambiguous_no_tools_route()
    except Exception:
        logger.exception("resolve_turn_route failed; falling back to no tools")
        return _ambiguous_no_tools_route()