"""Deterministic per-turn intent classification (HEA-47).

Classifies inbound user text before the main model run. Routing only selects
``tool_profile`` and the tool allow-list; the model always answers the turn.
"""

from __future__ import annotations

import logging
import re

_EXPLICIT_WEB_LOOKUP = re.compile(
    r"\blook\s+(?:it|that|this|them)\s+up\s+on\s+the\s+(?:web|internet)\b", re.IGNORECASE
)
# HEA-376: clause boundaries and a later negated lookup clause ("Don't search for X").
_LOOKUP_CLAUSE_SPLIT = re.compile(r"[.;!?\n]|—|–|,\s+but\s+", re.IGNORECASE)
_LOOKUP_CLAUSE_SEP = re.compile(r"([.;!?\n]|—|–|,\s+but\s+)", re.IGNORECASE)
_NEGATED_LOOKUP_CLAUSE = re.compile(
    r"^(?:(?:please|just|actually|and|so|but|you),?\s+)*"
    r"(?:don'?t|do\s+not|never|no\s+need\s+to|stop)\s+"
    r"(?:(?:even|actually|just|really|bother\s+to)\s+)*"
    r"(?:look(?:ing)?(?:\s+(?:(?:it|that|this|them)\s+)?up)?|search(?:ing)?|googl(?:e|ing)|brows(?:e|ing))\b"
    r"(?:\s+(?:the\s+)?(?:web|internet|online))?"
    r"(?:\s+(?:for|up|into))?\s*(.*)$",
    re.IGNORECASE,
)
_LOOKUP_OBJECT_STOPWORDS = frozenset(
    "a an the for of to in on at and or with my our your it that this them up please any all some "
    "web internet online look search google browse check find".split()
)
_WEB_MENTION = re.compile(r"\b(?:web|internet|online|google)", re.IGNORECASE)
_PRIVATE_REDIRECT = re.compile(
    r"\b(?:chat|notes?|files?|folders?|e-?mails?|inbox|calendar|messages?|documents?|"
    r"handbook|wiki|drive|desktop|downloads|computer|mac)\b",
    re.IGNORECASE,
)
from enum import Enum
from typing import Any

from hearth_nb.tool_prepare import (
    FILE_INTENT_TOOLS,
    SPREADSHEET_INTENT_TOOLS,
    PREFERENCE_INCOMPLETE_TOOLS,
    PREFERENCE_INTENT_TOOLS,
    PREFERENCE_LIST_TOOLS,
    EVERYDAY_INTENT_TOOLS,
    SKILL_INTENT_TOOLS,
    ToolProfile,
    web_research_tool_allowlist,
)
from hearth_nb.capabilities_help import user_message_requests_capabilities_help
from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.trip_planning import private_trip_lookup, trip_research_requested
from hearth_nb.turn_policy import (
    TurnRoute,
    _EXACT_REPLY,
    _GREETING_ONLY,
    _LOOKS_LIKE_FILE_REQUEST,
    _LOOKS_LIKE_SKILL_REQUEST,
    _MODEL_IDENTITY,
    user_message_asks_page_links,
    user_message_contains_https_url,
    user_message_preference_incomplete,
    user_message_requests_preference_list,
    user_message_requests_preference_recall,
    user_message_requests_preference_save,
    user_message_requests_stub_capability,
    user_message_requests_web_research,
    web_lookup_override,
    web_lookup_vetoed,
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
    CAPABILITIES_HELP = "capabilities_help"
    PERMISSION_CHECK = "permission_check"
    REMINDER = "reminder"
    CALENDAR_READ = "calendar_read"
    CALENDAR_WRITE = "calendar_write"
    CONTACT_LOOKUP = "contact_lookup"
    TRAVEL_DIRECTIONS = "travel_directions"
    MAIL_READ = "mail_read"
    BRIEFING = "briefing"
    NAMED_LIST = "named_list"
    GATED_SEND = "gated_send"
    SHORTCUT = "shortcut"
    UNDO = "undo"
    EVERYDAY = "everyday"
    REWRITE_TRANSLATE = "rewrite_translate"
    WEATHER_TIME = "weather_time"
    SPREADSHEET = "spreadsheet"
    MULTI_STEP_RESEARCH = "multi_step_research"


def classify_turn_intent(user_text: str, *, reply_target_text: str | None = None) -> TurnIntent:
    """Classify one inbound user message (keyword and pattern router)."""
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

    from hearth_nb.permission_check.flags import nb_permission_check_enabled
    from hearth_nb.permission_check.turn import user_message_requests_permission_check

    if nb_permission_check_enabled() and user_message_requests_permission_check(stripped):
        return TurnIntent.PERMISSION_CHECK

    from hearth_nb.undo_turn import undo_turn_enabled, user_message_requests_undo

    if undo_turn_enabled() and user_message_requests_undo(stripped):
        return TurnIntent.UNDO

    from hearth_nb.research_turn import user_message_requests_research_turn

    if user_message_requests_research_turn(stripped):
        return TurnIntent.MULTI_STEP_RESEARCH

    from hearth_nb.rewrite_turn import user_message_requests_rewrite

    if user_message_requests_rewrite(stripped, reply_target_text):
        return TurnIntent.REWRITE_TRANSLATE

    if user_message_preference_incomplete(stripped):
        return TurnIntent.PREFERENCE_INCOMPLETE
    if user_message_requests_preference_recall(stripped):
        return TurnIntent.PREFERENCE_RECALL

    from hearth_nb.apple_reminders import classify_reminder_backend_route
    from hearth_nb.reminders.runtime import nb_reminders_enabled
    from hearth_nb.reminders.routing import user_message_requests_reminder_action

    if user_message_requests_reminder_action(stripped):
        if classify_reminder_backend_route(stripped) == "hearth" and nb_reminders_enabled():
            return TurnIntent.REMINDER

    from hearth_nb.calendar_write import nb_calendar_write_enabled
    from hearth_nb.calendar_write_routing import user_message_requests_calendar_write

    # Before calendar_read: "Put dentist Tuesday 3pm on my calendar" also matches
    # the read cues, and a read-only route lets the model claim a booking (HEA-97).
    if nb_calendar_write_enabled() and user_message_requests_calendar_write(stripped):
        return TurnIntent.CALENDAR_WRITE

    from hearth_nb.calendar_read import nb_calendar_read_enabled, user_message_requests_calendar_read

    if nb_calendar_read_enabled() and user_message_requests_calendar_read(stripped):
        return TurnIntent.CALENDAR_READ

    from hearth_nb.contacts.runtime import nb_contacts_enabled, user_message_requests_contact_lookup

    if nb_contacts_enabled() and user_message_requests_contact_lookup(stripped):
        return TurnIntent.CONTACT_LOOKUP

    from hearth_nb.directions.runtime import nb_directions_enabled, user_message_requests_travel_directions

    if nb_directions_enabled() and user_message_requests_travel_directions(stripped):
        return TurnIntent.TRAVEL_DIRECTIONS

    from hearth_nb.mail.flags import nb_mail_read_enabled

    if nb_mail_read_enabled():
        from hearth_nb.mail.runtime import user_message_requests_mail_read

        if user_message_requests_mail_read(stripped):
            return TurnIntent.MAIL_READ

    from hearth_nb.briefing.runtime import nb_briefing_enabled, user_message_requests_briefing_action

    if nb_briefing_enabled() and user_message_requests_briefing_action(stripped):
        return TurnIntent.BRIEFING

    from hearth_nb.tools.shortcuts import nb_shortcuts_enabled, user_message_requests_shortcut

    if nb_shortcuts_enabled() and user_message_requests_shortcut(stripped):
        return TurnIntent.SHORTCUT

    from hearth_nb.browser.flags import nb_browser_enabled
    from hearth_nb.lists.runtime import nb_lists_enabled, user_message_requests_list_action

    if private_trip_lookup(stripped):
        return TurnIntent.FILE_LOCAL if _LOOKS_LIKE_FILE_REQUEST(stripped) else TurnIntent.QUESTION_NO_TOOLS
    if nb_browser_enabled() and user_message_asks_page_links(stripped):
        return TurnIntent.WEB_RESEARCH
    if nb_lists_enabled() and user_message_requests_list_action(stripped.replace("’", "'")):
        return TurnIntent.NAMED_LIST
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.send.routing import parse_user_send_phrase, user_message_requests_nb_send
    from hearth_nb.tools.gated_send import gated_send_enabled, user_message_requests_gated_send

    if nb_send_enabled() and parse_user_send_phrase(stripped) is not None:
        if user_message_requests_stub_capability(stripped):
            return TurnIntent.STUB_CAPABILITY
        return TurnIntent.GATED_SEND
    if user_message_requests_stub_capability(stripped):
        return TurnIntent.STUB_CAPABILITY
    if nb_send_enabled() and user_message_requests_nb_send(stripped):
        return TurnIntent.GATED_SEND
    if gated_send_enabled() and user_message_requests_gated_send(stripped):
        return TurnIntent.GATED_SEND
    from hearth_nb.weather_turn import nb_weather_enabled, user_message_requests_nb_weather_time

    if nb_weather_enabled() and user_message_requests_nb_weather_time(stripped):
        return TurnIntent.WEATHER_TIME
    if _LOOKS_LIKE_SKILL_REQUEST(stripped):
        return TurnIntent.SKILL
    if user_message_contains_https_url(stripped):
        return TurnIntent.WEB_RESEARCH
    lookup_override = web_lookup_override(stripped)
    if lookup_override is True or (
        lookup_override is None and user_message_requests_web_research(stripped)
    ):
        return TurnIntent.WEB_RESEARCH
    if user_message_requests_preference_save(stripped):
        return TurnIntent.PREFERENCE_SAVE
    if user_message_requests_preference_list(stripped):
        return TurnIntent.PREFERENCE_LIST
    from hearth_nb.file_organize import (
        nb_file_organize_enabled,
        user_message_requests_file_organize,
    )

    if nb_file_organize_enabled() and user_message_requests_file_organize(stripped):
        return TurnIntent.FILE_LOCAL
    if _LOOKS_LIKE_FILE_REQUEST(stripped):
        return TurnIntent.FILE_LOCAL

    from hearth_nb.documents.sheets import user_message_requests_sheet_aggregate
    from hearth_nb.documents.sheets_flag import sheets_enabled_from_env

    if sheets_enabled_from_env() and user_message_requests_sheet_aggregate(stripped):
        return TurnIntent.SPREADSHEET

    from hearth_nb.everyday_runtime import everyday_matches_user_text

    if everyday_matches_user_text(stripped, data_dir=None):
        return TurnIntent.EVERYDAY

    from hearth_nb.turn_policy import user_message_wants_browser_read_turn_no_url

    if nb_browser_enabled() and user_message_wants_browser_read_turn_no_url(stripped):
        return TurnIntent.WEB_RESEARCH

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
        TurnIntent.PERMISSION_CHECK,
        TurnIntent.QUESTION_NO_TOOLS,
        TurnIntent.CHITCHAT_NO_TOOLS,
        TurnIntent.UNDO,
        TurnIntent.REWRITE_TRANSLATE,
    ):
        return no_tools_history_omit

    # Recall must see the earlier remember turn; general factual chat still drops
    # history so poisoned threads cannot steer "what is the capital" turns (HEA-81).
    if intent in (TurnIntent.STUB_CAPABILITY, TurnIntent.PREFERENCE_RECALL):
        return no_tools_keep_history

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
        allowlist = web_research_tool_allowlist(stripped)
        return TurnRoute(
            tool_profile="all",
            omit_model_history=False,
            tool_allowlist=allowlist,
            turn_intent=intent,
        )

    if intent == TurnIntent.FILE_LOCAL:
        from hearth_nb.file_organize import (
            APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME,
            nb_file_organize_enabled,
            user_message_requests_file_organize,
        )

        allowlist = FILE_INTENT_TOOLS
        if nb_file_organize_enabled() and user_message_requests_file_organize(user_text):
            allowlist = allowlist | {APPLY_FILE_ORGANIZE_PLAN_TOOL_NAME}
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=allowlist,
            turn_intent=intent,
        )

    if intent == TurnIntent.SPREADSHEET:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=SPREADSHEET_INTENT_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.SKILL:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=SKILL_INTENT_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.REMINDER:
        from hearth_nb.reminders.routing import reminder_tool_allowlist

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=reminder_tool_allowlist(stripped),
            turn_intent=intent,
        )

    if intent == TurnIntent.CALENDAR_READ:
        from hearth_nb.calendar_read import CALENDAR_READ_TOOL_NAMES

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=CALENDAR_READ_TOOL_NAMES,
            turn_intent=intent,
        )

    if intent == TurnIntent.CALENDAR_WRITE:
        from hearth_nb.calendar_write_routing import calendar_write_tool_allowlist

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=calendar_write_tool_allowlist(stripped),
            turn_intent=intent,
        )

    if intent == TurnIntent.CONTACT_LOOKUP:
        from hearth_nb.contacts.runtime import CONTACT_LOOKUP_TOOL_NAMES

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=CONTACT_LOOKUP_TOOL_NAMES,
            turn_intent=intent,
        )

    if intent == TurnIntent.TRAVEL_DIRECTIONS:
        from hearth_nb.directions.runtime import (
            SEARCH_NEARBY_TOOL_NAME,
            TRAVEL_TIME_TOOL_NAME,
            parse_nearby_request,
        )

        if parse_nearby_request(stripped):
            allow: frozenset[str] = frozenset({SEARCH_NEARBY_TOOL_NAME})
        else:
            allow = frozenset({TRAVEL_TIME_TOOL_NAME})
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=allow,
            turn_intent=intent,
        )

    if intent == TurnIntent.MAIL_READ:
        from hearth_nb.mail.runtime import mail_tool_allowlist

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=mail_tool_allowlist(stripped),
            turn_intent=intent,
        )

    if intent == TurnIntent.BRIEFING:
        from hearth_nb.briefing.runtime import briefing_tool_allowlist

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=briefing_tool_allowlist(stripped),
            turn_intent=intent,
        )

    if intent == TurnIntent.NAMED_LIST:
        from hearth_nb.lists.runtime import list_tool_allowlist

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=list_tool_allowlist(stripped.replace("’", "'")),
            turn_intent=intent,
        )

    if intent == TurnIntent.GATED_SEND:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=frozenset({"send_outbound_message"}),
            turn_intent=intent,
        )

    if intent == TurnIntent.SHORTCUT:
        from hearth_nb.tools.shortcuts import shortcut_tool_allowlist

        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=shortcut_tool_allowlist(stripped),
            turn_intent=intent,
        )

    if intent == TurnIntent.EVERYDAY:
        return TurnRoute(
            tool_profile="no_web",
            omit_model_history=False,
            tool_allowlist=EVERYDAY_INTENT_TOOLS,
            turn_intent=intent,
        )

    if intent == TurnIntent.WEATHER_TIME:
        return no_tools_history_omit

    if intent == TurnIntent.MULTI_STEP_RESEARCH:
        return no_tools_history_omit

    logger.warning("Unknown turn intent %r for message; falling back to no tools", intent)
    _ = stripped
    return no_tools_history_omit


def route_from_intent(
    user_text: str,
    *,
    reply_target_text: str | None = None,
) -> TurnRoute:
    """Classify and build the turn route, falling back to no tools on failure."""
    try:
        intent = classify_turn_intent(user_text, reply_target_text=reply_target_text)
        return build_turn_route(user_text, intent)
    except Exception:
        logger.exception("intent routing failed; falling back to no tools")
        return TurnRoute(
            tool_profile="none",
            omit_model_history=True,
            turn_intent=TurnIntent.QUESTION_NO_TOOLS,
        )


def _lookup_words(text: str) -> set[str]:
    return {
        w[:-1] if len(w) > 3 and w.endswith("s") else w
        for w in re.findall(r"[a-z0-9']+", text.lower())
        if w not in _LOOKUP_OBJECT_STOPWORDS
    }


def _lookup_clauses(text: str) -> list[str]:
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    folded = fold_typographic_quotes(text)
    return [c.strip() for c in _LOOKUP_CLAUSE_SPLIT.split(folded) if c.strip()]


def _negated_lookup_kind(clause: str, earlier: list[str]) -> str | None:
    """'narrow' if a negated lookup names something outside the earlier topic, else 'cancel'."""
    match = _NEGATED_LOOKUP_CLAUSE.match(clause)
    if match is None:
        return None
    obj = _lookup_words(match.group(1))
    if not obj:
        return "cancel"
    previous: set[str] = set()
    for prev in earlier:
        previous |= _lookup_words(prev)
    return "cancel" if obj <= previous else "narrow"


def later_negation_narrows_lookup(text: str) -> bool:
    """HEA-376: a later "Don't search for X" narrows an earlier web lookup.

    Only an explicit earlier web request ("search the web ...") that is not aimed at a
    private source can be narrowed, and a later cancellation still wins.
    """
    clauses = _lookup_clauses(text)
    for i, clause in enumerate(clauses[1:], start=1):
        if _negated_lookup_kind(clause, clauses[:i]) != "narrow":
            continue
        earlier = clauses[:i]
        if not any(_WEB_MENTION.search(prev) for prev in earlier):
            return False
        if any(_PRIVATE_REDIRECT.search(prev) for prev in earlier):
            return False
        return not any(
            _negated_lookup_kind(later, clauses[:j]) == "cancel"
            for j, later in enumerate(clauses[i + 1 :], start=i + 1)
        )
    return False


def later_clause_revises_lookup(text: str) -> bool:
    """HEA-376: explicit web lookup is followed by a negated lookup or a private redirect."""
    clauses = _lookup_clauses(text)
    for clause in clauses[1:]:
        if _NEGATED_LOOKUP_CLAUSE.match(clause) or _PRIVATE_REDIRECT.search(clause):
            return True
    return False


def _sentence_parts(text: str) -> list[tuple[str, str]]:
    """Sentences paired with the separator that follows them."""
    from hearth_nb.reply_sanitize import fold_typographic_quotes

    pieces = _LOOKUP_CLAUSE_SEP.split(fold_typographic_quotes(text))
    parts = []
    for i in range(0, len(pieces), 2):
        sentence = pieces[i].strip()
        if sentence:
            parts.append((sentence, pieces[i + 1] if i + 1 < len(pieces) else ""))
    return parts


def redirect_after_cancel_drops_web(user_text: str, reply_target_text: str | None = None) -> bool:
    """HEA-376: a lookup canceled mid-message, then redirected to a private place.

    A freshness cue in the redirect ("... for the score instead") can re-open the
    deterministic web route; judge the message without that redirect clause instead.
    """
    parts = _sentence_parts(user_text)
    if len(parts) < 3:
        return False
    last, _sep = parts[-1]
    if not _PRIVATE_REDIRECT.search(last) or _WEB_MENTION.search(last):
        return False
    earlier = [sentence for sentence, _ in parts[:-1]]
    if not any(
        _negated_lookup_kind(clause, earlier[:j]) == "cancel" for j, clause in enumerate(earlier)
    ):
        return False
    # Keep the original separators so the deterministic clause splitter still sees them.
    prefix = " ".join(f"{sentence}{sep.strip() or '.'}" for sentence, sep in parts[:-1])
    return classify_turn_intent(prefix, reply_target_text=reply_target_text) != TurnIntent.WEB_RESEARCH


def _ambiguous_no_tools_route() -> TurnRoute:
    return TurnRoute(
        tool_profile="none",
        omit_model_history=True,
        turn_intent=TurnIntent.QUESTION_NO_TOOLS,
    )


async def resolve_turn_route(
    user_text: str,
    settings: Any,
    *,
    reply_target_text: str | None = None,
) -> TurnRoute:
    """Deterministic-first routing with optional Ollama JSON schema (HEA-47)."""
    stripped = user_text.strip()
    if urls_from_user_text(stripped) or private_trip_lookup(stripped) or trip_research_requested(stripped):
        return route_from_intent(user_text, reply_target_text=reply_target_text)
    from hearth_nb.send.routing import user_message_requests_draft_send

    mode = (getattr(settings, "intent_router_mode", "hybrid") or "hybrid").lower()
    if mode == "deterministic" or user_message_requests_draft_send(stripped):
        return route_from_intent(user_text, reply_target_text=reply_target_text)
    try:
        det = classify_turn_intent(user_text, reply_target_text=reply_target_text)
        # HEA-376: a canceled lookup redirected to chat/notes/files stays off the web.
        redirected = redirect_after_cancel_drops_web(stripped, reply_target_text)
        if redirected:
            det = TurnIntent.QUESTION_NO_TOOLS
        # HEA-375: a deterministic web_research route is re-checked by the model so a
        # private/internal lookup target can be told apart from a public web topic.
        if mode == "hybrid" and det not in (TurnIntent.QUESTION_NO_TOOLS, TurnIntent.WEB_RESEARCH):
            return build_turn_route(user_text, det)
        if mode == "hybrid" and det == TurnIntent.WEB_RESEARCH:
            from hearth_nb.browser.flags import nb_browser_enabled
            from hearth_nb.turn_policy import user_message_wants_browser_read_turn_no_url

            # Browser-read routes keep origin/main behavior; the model re-check is for lookups.
            if nb_browser_enabled() and (
                user_message_asks_page_links(stripped)
                or user_message_wants_browser_read_turn_no_url(stripped)
            ):
                return build_turn_route(user_text, det)
        # HEA-375: hybrid keeps an explicit "look it up on the internet/web" on web_research,
        # but an override inferred from a negation is still re-checked by the model.
        if (
            mode == "hybrid"
            and det == TurnIntent.WEB_RESEARCH
            and web_lookup_override(stripped) is True
            and _EXPLICIT_WEB_LOOKUP.search(stripped)
            # HEA-376: a multi-clause message may cancel or redirect the lookup later.
            and not later_clause_revises_lookup(stripped)
        ):
            return build_turn_route(user_text, det)
        if (
            mode == "ollama"
            and det == TurnIntent.WEB_RESEARCH
            and web_lookup_override(stripped) is True
            and not later_clause_revises_lookup(stripped)
        ):
            return build_turn_route(user_text, det)
        if mode in ("ollama", "hybrid"):
            from hearth_nb.intent_router_ollama import classify_turn_intent_ollama

            ollama_intent = await classify_turn_intent_ollama(user_text, settings)
            if (
                ollama_intent == TurnIntent.WEB_RESEARCH
                and web_lookup_vetoed(stripped)
                # HEA-376: a narrowing "Don't search for X" is not a cancel; trust the model.
                and not later_negation_narrows_lookup(stripped)
            ):
                ollama_intent = det
            if redirected and ollama_intent == TurnIntent.WEB_RESEARCH:
                ollama_intent = TurnIntent.QUESTION_NO_TOOLS
            if ollama_intent is not None:
                return build_turn_route(user_text, ollama_intent)
        if mode == "hybrid":
            return build_turn_route(user_text, det)
        if mode == "ollama":
            if redirected:
                return build_turn_route(user_text, det)
            return route_from_intent(user_text, reply_target_text=reply_target_text)
        return _ambiguous_no_tools_route()
    except Exception:
        logger.exception("resolve_turn_route failed; falling back to no tools")
        return _ambiguous_no_tools_route()
