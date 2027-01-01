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
_LOOKUP_NEGATED = re.compile(
    r"\b(?:don['\u2019]?t|do\s+not|never(?:\s+mind)?|no\s+need\s+to|stop)\s+"
    r"(?:(?:even|actually|just|really|bother\s+to)\s+)*"
    r"(?:look(?:ing)?|search(?:ing)?|google|googling|brows(?:e|ing))",
    re.IGNORECASE,
)


def _chat_redirect(text: str) -> bool:
    return bool(_CHAT_REDIRECT.search(_unquoted_lookup(text)) and _LOOKUP_NEGATED.search(_unquoted_lookup(text)))


def _unquoted_lookup(text: str) -> str:
    from hearth_nb.reply_sanitize import fold_typographic_quotes
    from hearth_nb.turn_policy import _mask_lookup_quotes

    return _mask_lookup_quotes(fold_typographic_quotes(text))


_CHAT_REDIRECT = re.compile(
    r"\b(?:search|check|look\w*|find)\s+(?:in\s+|through\s+)?(?:our|the|this)\s+(?:chat|conversation)\b",
    re.IGNORECASE,
)


_LOOKUP_REQUEST_CUE = re.compile(r"\b(?:look|search|google|brows|check|find)\w*", re.IGNORECASE)


def _negated_lookup_left_to_model(text: str) -> bool:
    from hearth_nb.turn_policy import _LOOK_UP_PRIVATE_TARGET, _LOOKUP_CANCEL, _LOOKUP_CLAUSE_BREAK


    from hearth_nb.reply_sanitize import fold_typographic_quotes

    folded = fold_typographic_quotes(text)
    if web_lookup_override(text) is not False or _LOOK_UP_PRIVATE_TARGET.search(text) or _chat_redirect(text):
        return False
    clauses = [c.strip() for c in _LOOKUP_CLAUSE_BREAK.split(folded) if c.strip()]
    cancels = [i for i, c in enumerate(clauses) if _LOOKUP_CANCEL.match(c)]
    if len(clauses) < 2 or not cancels or cancels[0] == 0:
        return False
    return any(_LOOKUP_REQUEST_CUE.search(c) for c in clauses[: cancels[0]])


# HEA-380: a private/internal place the user wants looked in (quoted spans are masked).
_PRIVATE_SOURCE_REF = re.compile(
    r"\b(?:internal|company|intranet)\s+(?:wiki|docs?|documents?|portal|site|intranet)\b"
    r"|\b(?:employee|staff|company)\s+handbook\b"
    r"|\b(?:in|on|from|through)\s+(?:our|the|my|this)\s+(?:chat|conversation)\b"
    r"|\b(?:search|check|look\w*|find)\s+(?:in\s+|through\s+)?(?:our|the|this|my)\s+(?:chat|conversation)\b"
    r"|\b(?:in|on|from|through)\s+(?:my|our)\s+(?:[\w-]+\s+){0,2}"
    r"(?:notes?|files?|e-?mails?|inbox|drive|desktop|downloads?|folders?|documents?|calendar|wiki)\b",
    re.IGNORECASE,
)
# HEA-380: a private place named as the lookup location ("in the internal wiki"), as
# opposed to a private-sounding topic ("internal wiki software").
_PRIVATE_SOURCE_LOCATION = re.compile(
    r"\b(?:in|on|from|through|inside|within)\s+(?:"
    r"(?:the|our|my|your|this)\s+(?:(?:internal|company|employee|staff|team)\s+)?(?:wiki|intranet|handbook)"
    r"|(?:internal|company|employee|staff|team)\s+(?:wiki|intranet|handbook))\b"
    r"|\b(?:in|on|from|through|inside|within)\s+(?:(?:the|our|my|your)\s+)?"
    r"(?:internal|company)\s+(?:docs?|documents?|portal|site)\b"
    r"|\b(?:search|check|look\w*|find)\s+(?:in\s+|through\s+)?(?:our|the|this|my)\s+(?:chat|conversation)\b"
    r"|\b(?:in|on|from|through)\s+(?:our|the|my|this)\s+(?:chat|conversation)\b"
    r"|\b(?:in|on|from|through)\s+(?:my|our)\s+(?:[\w-]+\s+){0,2}"
    r"(?:notes?|files?|e-?mails?|inbox|drive|desktop|downloads?|folders?|documents?|calendar)\b",
    re.IGNORECASE,
)
_PUBLIC_WEB_PHRASE = re.compile(
    r"\bon\s+the\s+(?:web|internet)\b|\b(?:search|check|look\w*|browse)\s+(?:on\s+)?the\s+(?:web|internet)\b"
    r"|\bgoogle\b",
    re.IGNORECASE,
)


# Require a request shape as well as a time-sensitive topic. The older freshness
# cue also matches timeless questions such as "How are credit scores calculated?"
_CURRENT_PUBLIC_REQUEST = re.compile(
    r"^(?:(?:can|could|would|will) you\s+)?(?:please\s+)?(?:"
    r"(?:search|look (?:it |that |this )?up|check)\s+(?:on\s+)?(?:the web|the internet|online)\b"
    r"|google\s+\S"
    r"|(?:will it (?:rain|snow)|is it (?:raining|snowing))\b"
    r"|(?:what(?:'s| is| will be)|how(?:'s| is| will))\s+[^.!?\n]*\b(?:weather|forecast)\b"
    r"[^.!?\n]*\b(?:in|for|today|tomorrow|tonight|now)\b"
    r"|(?:what(?:'s| is)\s+[^.!?\n]*\b(?:score|price)\b[^.!?\n]*"
    r"|(?:who won\s+[^.!?\n]+|did\s+[^.!?\n]+\bwin\b[^.!?\n]*))"
    r"\b(?:today|tonight|now|yesterday|last night|right now|so far)\b"
    r"|how much is\s+[^.!?\n]+\b(?:trading for|worth (?:now|today))\b"
    r"|(?P<release>when (?:does|will|is)\s+[^.!?\n]+\b(?:come out|be released|coming out|release[ds]?)\b"
    r"|what(?:'s| is)\s+[^.!?\n]*\b(?:latest|upcoming|next)\s+[^.!?\n]*\brelease(?: date)?\b)"
    r"|(?P<hours>what time (?:does|will)\s+[^.!?\n]+\b(?:open|close)\b"
    r"|is\s+[^.!?\n]+\bopen\s+(?:now|today|tomorrow|tonight)\b"
    r"|what(?:'s| is)\s+[^.!?\n]*\bopening hours\b)"
    r")",
    re.IGNORECASE,
)
_INTERNAL_RELEASE_OR_HOURS = re.compile(
    r"\b(?:services?|teams?|stand[- ]?ups?|sprints?|repo(?:s|sitory|sitories)?|builds?|deploy(?:s|ments?)?)\b",
    re.IGNORECASE,
)
_PUBLIC_RELEASE_SUBJECT = re.compile(
    r"\b(?:movies?|films?|tv shows?|video games?|albums?|novels?)\b"
    # A capitalized title with a sequel number and consumer release phrasing.
    r"|^when (?:does|will|is)\s+(?-i:[A-Z][\w'-]*(?:\s+[A-Z][\w'-]*)+)"
    r"\s+(?:[2-9]|[1-9][0-9]+)\s+(?:come out|coming out|be released)\b",
    re.IGNORECASE,
)
_PUBLIC_HOURS_SUBJECT = re.compile(
    r"\b(?:librar(?:y|ies)|markets?|museums?|stores?|shops?|restaurants?|caf[eé]s?|"
    r"supermarkets?|pharmacies|pharmacy|zoos?|airports?)\b",
    re.IGNORECASE,
)
_CURRENT_SEARCH_RESTRICTED = re.compile(
    r"\b(?:offline only|on-device only|local(?:ly)? only|use local sources? only|only use local sources?"
    r"|(?:after|once|until) I approve|(?:after|pending|until you (?:get|have)) (?:my )?(?:approval|permission)"
    r"|according to (?:my|our) notes?"
    r"|(?:not|no|without (?:searching|browsing|using|accessing|checking))"
    r" (?:on |using )?(?:the )?(?:web|internet|online))\b",
    re.IGNORECASE,
)
_CURRENT_SEARCH_UNCERTAIN = re.compile(
    r"\b(?:my|our|private|confidential|internal|intranet|offline|on-device|local sources?"
    r"|on (?:this|the) (?:mac|device|computer)|approval|approve|permission"
    r"|without (?:searching|browsing|using|accessing|checking)"
    r"|(?:and|then)\s+(?:send|post|buy|book|order|submit|fill|click|pay|delete))\b",
    re.IGNORECASE,
)


def _current_public_search_decision(text: str) -> bool | None:
    """Allow clear recovery, veto explicit restrictions, or defer to normal routing."""
    from hearth_nb.turn_policy import _LOCAL_TARGET, _LOOK_UP_PRIVATE_TARGET, _LOOKUP_CANCEL, _LOOKUP_CLAUSE_BREAK

    unquoted = _unquoted_lookup(text)
    clauses = [clause.strip() for clause in _LOOKUP_CLAUSE_BREAK.split(unquoted)]
    if not any(_CURRENT_PUBLIC_REQUEST.match(clause) for clause in clauses):
        return None
    lookup_vetoed = web_lookup_vetoed(text)
    if (
        _CURRENT_SEARCH_RESTRICTED.search(unquoted)
        or _PRIVATE_SOURCE_LOCATION.search(unquoted)
        or (lookup_vetoed and not _negated_lookup_left_to_model(text))
    ):
        return False
    request = _CURRENT_PUBLIC_REQUEST.match(unquoted)
    if request is None:
        return None
    if request.lastgroup in ("release", "hours") and _INTERNAL_RELEASE_OR_HOURS.search(unquoted):
        return False
    # These cues may also describe a public topic, so defer to the existing router.
    if (
        lookup_vetoed
        or _private_source_referenced(text)
        or _LOOK_UP_PRIVATE_TARGET.search(text)
        or _LOCAL_TARGET.search(text)
        or _CURRENT_SEARCH_UNCERTAIN.search(text)
        or _LOOKUP_NEGATED.search(unquoted)
        or any(_LOOKUP_CANCEL.match(clause) for clause in clauses)
    ):
        return None
    # Require a public-facing subject for release dates and hours.
    if request.lastgroup in ("release", "hours"):
        public_subject = _PUBLIC_RELEASE_SUBJECT if request.lastgroup == "release" else _PUBLIC_HOURS_SUBJECT
        if not public_subject.search(clauses[0]):
            return None
    return True


def _public_freshness_question(text: str) -> bool:
    """HEA-144: news/score/price style question with nothing private or negated in it."""
    from hearth_nb.turn_policy import _IMPLICIT_WEB_FRESHNESS, _LOOK_UP_PRIVATE_TARGET

    unquoted = _unquoted_lookup(text)
    return bool(
        _IMPLICIT_WEB_FRESHNESS.search(unquoted)
        and not _LOOK_UP_PRIVATE_TARGET.search(unquoted)
        and not _private_source_referenced(text)
        and not _LOOKUP_NEGATED.search(unquoted)
        and not _chat_redirect(text)
        and not web_lookup_vetoed(text)
    )


def _private_source_referenced(text: str) -> bool:
    unquoted = _unquoted_lookup(text)
    return bool(_PRIVATE_SOURCE_REF.search(unquoted) or _PRIVATE_SOURCE_LOCATION.search(unquoted))


def _private_target_on_router_failure(text: str) -> bool:
    """HEA-380: fail closed when a private source is referenced without a clear public-web target."""
    unquoted = _unquoted_lookup(text)
    if _PRIVATE_SOURCE_LOCATION.search(unquoted):
        return True
    return _private_source_referenced(text) and not _PUBLIC_WEB_PHRASE.search(unquoted)


from enum import Enum
from typing import Any

from hearth_nb.flags import flag_env_value, nb_semantic_preference_routing_enabled
from hearth_nb.preference_reply import (
    has_memory_cue,
    has_turn_local_memory_cue,
    maybe_extract_preference,
    preference_save_request_clauses,
)
from hearth_nb.tool_prepare import (
    FILE_INTENT_TOOLS,
    SPREADSHEET_INTENT_TOOLS,
    PREFERENCE_INCOMPLETE_TOOLS,
    PREFERENCE_INTENT_TOOLS,
    PREFERENCE_LIST_TOOLS,
    EVERYDAY_INTENT_TOOLS,
    SKILL_INTENT_TOOLS,
    ToolProfile,
    WEB_INTENT_TOOLS,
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
    url_prefetch_vetoed,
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

    from hearth_nb.browser.request_words import request_words

    stripped = request_words(stripped)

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
        if url_prefetch_vetoed(stripped):
            return TurnIntent.QUESTION_NO_TOOLS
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
        if nb_semantic_preference_routing_enabled() and not preference_save_request_clauses(user_text):
            return _ambiguous_no_tools_route()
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
        from hearth_nb.flags import nb_browser_takeover_enabled
        from hearth_nb.research_turn import user_message_starts_research_prefix

        # A cancelled research turn can still be classified as web research by Ollama.
        if web_lookup_override(stripped) is False and (
            user_message_starts_research_prefix(stripped) or trip_research_requested(stripped)
        ):
            return _ambiguous_no_tools_route()
        allowlist = web_research_tool_allowlist(stripped)
        if "browser_open" in allowlist and nb_browser_takeover_enabled():
            allowlist |= {"browser_request_takeover"}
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


def _ambiguous_no_tools_route() -> TurnRoute:
    return TurnRoute(
        tool_profile="none",
        omit_model_history=True,
        turn_intent=TurnIntent.QUESTION_NO_TOOLS,
    )


# HEA-394: open-ended internal-document nouns near a URL. These only decide whether to ask
# the model; they never veto on their own (the deterministic veto stays narrow).
_URL_PRIVATE_HINT = re.compile(
    r"\b(?:employee|staff|company|internal|intranet|team|our)\s+"
    r"(?:handbook|wiki|docs?|documentation|policy|policies|portal|knowledge\s*base|notes)\b"
    r"|^[ \t]*>",
    re.IGNORECASE | re.MULTILINE,
)


async def _url_private_source_recheck(
    user_text: str, stripped: str, settings: Any, route: TurnRoute
) -> TurnRoute:
    """Let the hybrid model decide when a URL message may point at a private source."""
    mode = (getattr(settings, "intent_router_mode", "hybrid") or "hybrid").lower()
    if mode != "hybrid" or route.turn_intent != TurnIntent.WEB_RESEARCH:
        return route
    if not urls_from_user_text(stripped) or not _URL_PRIVATE_HINT.search(_unquoted_lookup(stripped)):
        return route
    try:
        from hearth_nb.intent_router_ollama import classify_turn_intent_ollama

        model_intent = await classify_turn_intent_ollama(user_text, settings)
    except Exception:
        logger.exception("URL private-source recheck failed; keeping the deterministic route")
        return route
    # Only a private/no-tools verdict changes the route; failures and web verdicts keep it.
    if model_intent == TurnIntent.QUESTION_NO_TOOLS:
        return build_turn_route(user_text, model_intent)
    return route


async def resolve_turn_route(
    user_text: str,
    settings: Any,
    *,
    reply_target_text: str | None = None,
) -> TurnRoute:
    """Deterministic-first routing with optional Ollama JSON schema (HEA-47)."""
    stripped = user_text.strip()
    mode = (getattr(settings, "intent_router_mode", "hybrid") or "hybrid").lower()
    semantic_preferences = nb_semantic_preference_routing_enabled()
    checked_preference = semantic_preferences and has_memory_cue(user_text)
    preference_intent = None
    if checked_preference:
        if mode in ("hybrid", "ollama"):
            from hearth_nb.intent_router_ollama import classify_turn_intent_ollama

            try:
                preference_intent = await classify_turn_intent_ollama(user_text, settings)
            except Exception:
                logger.exception("Preference intent check failed")
        if requests := preference_save_request_clauses(user_text):
            if any(user_message_preference_incomplete(clause) for clause in requests):
                return build_turn_route(user_text, TurnIntent.PREFERENCE_INCOMPLETE)
            # Explicit preferences survive router failures and competing clauses.
            if preference_intent in (None, TurnIntent.PREFERENCE_SAVE) or any(
                maybe_extract_preference(clause) is not None for clause in requests
            ):
                return build_turn_route(user_text, TurnIntent.PREFERENCE_SAVE)
            if preference_intent == TurnIntent.PREFERENCE_INCOMPLETE:
                return build_turn_route(user_text, preference_intent)
        elif preference_intent == TurnIntent.PREFERENCE_INCOMPLETE and has_turn_local_memory_cue(user_text):
            preference_intent = None
    if urls_from_user_text(stripped) or private_trip_lookup(stripped) or trip_research_requested(stripped):
        route = route_from_intent(user_text, reply_target_text=reply_target_text)
        return await _url_private_source_recheck(user_text, stripped, settings, route)
    from hearth_nb.calendar_availability import availability_request
    from hearth_nb.send.routing import user_message_requests_draft_send

    if availability_request(stripped) is not None:
        return build_turn_route(user_text, TurnIntent.CALENDAR_READ)

    if mode == "deterministic" or user_message_requests_draft_send(stripped):
        return route_from_intent(user_text, reply_target_text=reply_target_text)
    try:
        det = classify_turn_intent(user_text, reply_target_text=reply_target_text)
        # HEA-375: a deterministic web_research route is re-checked by the model so a
        # private/internal lookup target can be told apart from a public web topic.
        if mode == "hybrid" and det not in (TurnIntent.QUESTION_NO_TOOLS, TurnIntent.WEB_RESEARCH):
            return build_turn_route(user_text, det)
        public_search = None
        recover_public_search = False
        if mode == "hybrid" and flag_env_value("HEARTH_NB_CURRENT_QUESTION_SEARCH_ENABLED"):
            public_search = _current_public_search_decision(stripped)
            # Browser actions and URL fetches have their own routes and permissions.
            recover_public_search = (
                public_search is True and web_research_tool_allowlist(stripped) == WEB_INTENT_TOOLS
            )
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
            and public_search is not False
            and web_lookup_override(stripped) is True
            and _EXPLICIT_WEB_LOOKUP.search(stripped)
            and not _LOOKUP_NEGATED.search(_unquoted_lookup(stripped))
            # HEA-380: "Look it up on the web in the internal wiki" mixes web and a
            # private source; let the model resolve the contradiction.
            and not _private_source_referenced(stripped)
        ):
            return build_turn_route(user_text, det)
        if (
            mode == "ollama"
            and det == TurnIntent.WEB_RESEARCH
            and web_lookup_override(stripped) is True
            and not _LOOKUP_NEGATED.search(_unquoted_lookup(stripped))
            and not _private_source_referenced(stripped)
        ):
            return build_turn_route(user_text, det)
        if mode in ("ollama", "hybrid"):
            from hearth_nb.intent_router_ollama import classify_turn_intent_ollama

            ollama_intent = preference_intent if checked_preference else await classify_turn_intent_ollama(
                user_text, settings,
            )
            if semantic_preferences and ollama_intent == TurnIntent.PREFERENCE_SAVE:
                ollama_intent = None
            if ollama_intent == TurnIntent.WEB_RESEARCH and web_lookup_vetoed(stripped):
                if not _negated_lookup_left_to_model(stripped):
                    ollama_intent = det
            if (
                det == TurnIntent.WEB_RESEARCH
                and ollama_intent == TurnIntent.QUESTION_NO_TOOLS
                and _public_freshness_question(stripped)
            ):
                # HEA-144: a small router model answers "who won the most recent F1 race" from
                # memory. The recheck is for private lookups; a public freshness question with no
                # private hint stays on web_research.
                ollama_intent = det
            if (ollama_intent or det) == TurnIntent.WEB_RESEARCH:
                if public_search is False:
                    return _ambiguous_no_tools_route()
                from hearth_nb.turn_policy import _LOOK_UP_PRIVATE_TARGET

                if (web_lookup_vetoed(stripped) and _LOOK_UP_PRIVATE_TARGET.search(stripped)) or _chat_redirect(
                    stripped
                ):
                    ollama_intent = TurnIntent.QUESTION_NO_TOOLS
            if recover_public_search and (ollama_intent or det) in (
                TurnIntent.QUESTION_NO_TOOLS, TurnIntent.CHITCHAT_NO_TOOLS,
            ):
                return build_turn_route(user_text, TurnIntent.WEB_RESEARCH)
            if ollama_intent is not None:
                return build_turn_route(user_text, ollama_intent)
        # HEA-380: the model router timed out or returned invalid/low-confidence JSON.
        if det == TurnIntent.WEB_RESEARCH and _private_target_on_router_failure(stripped):
            return build_turn_route(user_text, TurnIntent.QUESTION_NO_TOOLS)
        if mode == "hybrid":
            return build_turn_route(user_text, det)
        if mode == "ollama":
            return route_from_intent(user_text, reply_target_text=reply_target_text)
        return _ambiguous_no_tools_route()
    except Exception:
        logger.exception("resolve_turn_route failed; falling back to no tools")
        return _ambiguous_no_tools_route()
