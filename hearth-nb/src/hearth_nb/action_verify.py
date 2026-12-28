"""Post-turn check: a reply may confirm an action only when a tool result backs it.

PydanticAI (MIT, already pinned) is the source of tool results. ``ToolReturnPart``
outcomes and the returned text are read from the run's new messages. This module
does not call a model and does not start another tool loop. Where a write should
have landed in ``hearth.db``, the row is checked too. Stub adapter text does not
count as success.

Libraries considered and not added: Cruxial (MIT) owns a tool-execution loop and
does not treat failed lookups as claims; agent-claimcheck (Apache-2.0) falls
through to a classifier and an LLM judge; dispatch-fidelity (Apache-2.0) is an
offline canary audit; claimcheck-receipts' verdict engine is proprietary;
traceground (MIT) checks numbers and quotes, not action claims.

Stub Mail, Calendar, Reminders, and outbound messaging use fixed sentences copied
verbatim from ``hearth_daemon.stub_capability_reply.unavailable_reply_for`` (HEA-114).
Those run before delete/cancel claim checks below; delete rewrite applies only when
``reply_claims_delete_action`` matches (or bare-done on a delete-shaped user turn).
``claim_scope`` (HEA-589) decides whether such a match claims an action or describes the world.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal, Sequence

from hearth_nb.claim_scope import (
    asks_how_things_work,
    delete_match_is_claim,
    says_hearth_did_it,
)
from hearth_nb.fetch_relevance import FetchedPageToolResult
from hearth_nb.flags import nb_semantic_preference_routing_enabled
from hearth_nb.in_chat_reply import user_message_is_in_chat_reply_instruction
from hearth_nb.lists.runtime import LIST_TOOL_NAMES, user_message_requests_list_action
from hearth_nb.preference_reply import format_preference_saved_reply, preference_followup_clauses
from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS
from hearth_nb.turn_policy import (
    user_message_needs_mac_tools,
    user_message_requests_preference_save,
    user_message_requests_stub_capability,
    user_message_requests_web_research,
)
from hearth_nb.web_content_sanitize import PAGE_EMPTY_TOOL_ERROR, PAGE_FILTERED_TOOL_ERROR

if TYPE_CHECKING:
    from hearth_nb.browser.evidence import PageObservation

logger = logging.getLogger(__name__)

# Schema-invalid tool args get one automatic retry (pydantic-ai default), then stop.
TOOL_CALL_RETRIES = 1
# Model tool calls per turn. Code-run pre-search does not count.
MAX_TOOL_CALLS_PER_TURN = 7

ToolStatus = Literal["ok", "error", "skipped", "approval_required"]

_LOOKUP_TOOLS = BROWSER_READ_INTENT_TOOLS | frozenset(
    {
        "search_web",
        "research_web_page",
        "search_local_files",
        "list_preferences",
        "list_skills",
        "search_email",
        "list_calendar_events",
        "find_contact",
        "list_reminders",
    }
)
_SEND_TOOLS = frozenset({"send_outbound_message", "send_email"})
_REMINDER_SET_TOOLS = frozenset({"add_reminder"})
_REMINDER_COMPLETE_TOOLS = frozenset({"complete_reminder"})
_REMINDER_UPDATE_TOOLS = frozenset({"update_reminder"})
_CANCEL_TOOL_PREFIXES = ("cancel_", "delete_", "remove_")
_CALENDAR_TOOLS = frozenset({"create_event", "update_event"})
_LIST_WRITE_TOOLS = frozenset({"add_to_list", "remove_from_list", "clear_list"})

_SAVED_PREF = re.compile(r"^Saved preference\s+([^=\s]+)=(.*)$", re.IGNORECASE)

_NEG_PREFIX = re.compile(
    r"(?:not|never|cannot|can't|didn't|did not|wasn't|was not|without|no)\W*$",
    re.IGNORECASE,
)

_SAVE_CLAIM = re.compile(
    r"\b(?:saved(?:\s+your)?\s+preference|i['’]?ll remember|i will remember|"
    r"i['’]?ve saved|i have saved|preference was saved|saved that)\b",
    re.IGNORECASE,
)
# HEA-223: gpt-oss:20b answered "Add a note that…" with "Got it! I've added a
# note" while the notes tool was off (no tool call).
_NOTE_CLAIM = re.compile(
    r"\b(?:i['’]?(?:ve| have)?\s+(?:just\s+)?(?:added|saved|made|taken|stored|jotted(?:\s+down)?|"
    r"written(?:\s+down)?)\s+(?:(?:a|the|that|your|this)\s+)?note|"
    r"note\s+(?:has\s+been\s+|was\s+|is\s+)?(?:added|saved|taken|made|stored|created)|"
    r"i['’]?(?:ve| have)\s+noted|i['’]?ll\s+(?:add|make|save|take|jot)\s+(?:(?:a|the|that)\s+)?note|"
    r"noted\b|(?:has|have)\s+been\s+(?:added|saved|stored|noted)|"
    r"(?:was|is)\s+(?:now\s+)?(?:added|saved|stored))",
    re.IGNORECASE,
)
_NOTE_REQUEST = re.compile(
    r"(?i)\b(?:(?:add|take|make|save|write|jot)\s+(?:down\s+)?(?:a\s+|this\s+)?note\b|"
    r"note\s+(?:that|down)\b|jot\s+(?:this\s+|that\s+|it\s+)?down\b)"
)
_NOTE_SAVE_TOOLS = frozenset({"add_note"})
MSG_NOTE = "I didn't save that note — nothing was stored."
_SEND_CLAIM = re.compile(
    r"\b(?:i sent|i['’]?ve sent|i have sent|i emailed|"
    r"sent (?:the |an )?email|sent the message|message was sent|email was sent)\b",
    re.IGNORECASE,
)
_REMINDER_CLAIM = re.compile(
    r"\b(?:set a reminder|set the reminder|reminder is set|created a reminder|"
    r"added a reminder|i['’]?ll remind you)\b",
    re.IGNORECASE,
)
_REMINDER_DONE = re.compile(
    r"\b(?:reminder (?:has been|was) (?:set|created|added|scheduled)|"
    r"i(?:['’]?ve| have)? (?:just |now |also )?(?:set(?: up)?|created|added|scheduled) "
    r"(?:(?!for\b)[\w-]+ ){0,4}reminders?)\b",
    re.IGNORECASE,
)
_SET_THEM_CLAIM = re.compile(
    r"\bi(?:['’]?ve| have)? (?:just |now |also )?(?:set|created|added|scheduled) (?:it|them|both|that|those|these|one|two)\b",
    re.IGNORECASE,
)
_DELETE_CLAIM = re.compile(
    r"\b(?:i['’]?(?:ve| have)?\s+(?:cancell?ed|removed|deleted)|"
    r"(?:has|have)\s+been\s+(?:cancell?ed|removed|deleted)|"
    r"(?:is|was)\s+(?:cancell?ed|removed|deleted)|"
    r"(?:cancell?ed|removed|deleted)(?:\s+(?:the|that|your|it))?(?:\s+\w+){0,4})\b",
    re.IGNORECASE,
)
_REMINDER_COMPLETE_CLAIM = re.compile(
    r"\b(?:reminder (?:is |was )?completed?|completed (?:the |that |your )?reminder|"
    r"marked (?:the |that |your )?reminder (?:as )?complete)\b",
    re.IGNORECASE,
)
_REMINDER_UPDATE_CLAIM = re.compile(
    r"\b(?:updated (?:the |that |your )?reminder|reminder (?:is |was )?updated)\b",
    re.IGNORECASE,
)
_CALENDAR_CLAIM = re.compile(
    r"\b(?:added to (?:your|Google) calendar|created (?:the|a calendar) event|"
    r"event is on your calendar|i scheduled|"
    r"(?:is|are|'s|has been|have been) (?:now )?(?:on|in|added to) your calendar|"
    r"(?:put|placed) (?:it |that |this )?(?:on|in) your calendar)\b",
    re.IGNORECASE,
)
# Past-tense booking language without the word "calendar" (HEA-97: "I've got you
# booked for a haircut", "I've scheduled a 1:1"). Only counted on calendar-write turns.
_CALENDAR_ACTION_CLAIM = re.compile(
    r"\b(?:"
    r"i(?:['’]ve| have)? (?:just |now |already )?(?:scheduled|booked|added|created|put|"
    r"set up|moved|rescheduled|penciled|pencilled|blocked)|"
    r"(?:got|have) you (?:booked|scheduled|down)|"
    r"you['’]re (?:all )?(?:booked|scheduled|set for)|"
    r"(?:is|are|'s|has been|have been) (?:now |all )?(?:booked|scheduled|rescheduled|moved)"
    r")\b",
    re.IGNORECASE,
)
_LOOKUP_CLAIM = re.compile(
    r"\b(?:i found|i['’]?ve found|i have found|here['’]?s what i found|"
    r"search results show)\b",
    re.IGNORECASE,
)
_PAGE_CLAIM = re.compile(
    r"\b(?:according to (?:the |that )?page|the page says)\b",
    re.IGNORECASE,
)
_LIST_WRITE_CLAIM = re.compile(
    r"\b(?:"
    r"(?:added|saved)\b.{0,80}\blist\b|"
    r"\bremoved\b.{0,80}\bfrom\b.{0,60}\blist\b|"
    r"\b(?:cleared|emptied)\b.{0,60}\blist\b|"
    r"\bcreated\b.{0,60}\blist\b"
    r")",
    re.IGNORECASE | re.DOTALL,
)
_LIST_READ_CLAIM = re.compile(
    r"\blist\b.{0,80}\b(?:has|have|contains?|includes?|is\s+(?:currently\s+)?empty)\b",
    re.IGNORECASE | re.DOTALL,
)
_LIST_WRITE_VERB = re.compile(
    r"\b(?:add|added|remove|removed|delete|deleted|clear|cleared|put)\b", re.IGNORECASE
)
_BARE_DONE = re.compile(r"\s*(?:all\s+)?done[.!]?\s*", re.IGNORECASE)

_NEGATIVE_RESULT = (
    "tool_error",
    "no matching files",
    "no search results",
    "no preferences stored",
    "no skills in the registry",
    "no open reminders",
    "no upcoming events",
    "no messages matched",
    "could not find a reliable answer",
    "do not match the query",
    "do not contain the answer",
    "web research is disabled",
    "[stub]",
    "(stub",
)

MSG_SAVE = "I didn't save that — nothing new was stored."
MSG_SEND = "I didn't send that — nothing was sent."
MSG_MAIL_NOT_CHECKED = "I haven't looked in your mail, so I can't say."
MSG_REMINDER = "I didn't set a reminder — nothing was scheduled."
# HEA-199: with no time in the request, ask for it in plain words instead of only
# correcting the claim (never an internal field name).
MSG_REMINDER_ASK_TIME = "I didn't set a reminder yet — when should I remind you?"
_REMINDER_CREATE_REQUEST = re.compile(
    r"(?i)\b(?:remind\s+me|set\s+(?:a\s+|me\s+a\s+)?reminder|add\s+(?:a\s+)?reminder|reminder\s+to)\b"
)
_REMINDER_TIME_CUE = re.compile(
    r"(?ix)\b(?:"
    r"\d{1,2}(?::\d{2})?\s*(?:am|pm|a\.m\.|p\.m\.)?|"
    r"today|tonight|tomorrow|tmrw|noon|midnight|morning|afternoon|evening|night|"
    r"mon(?:day)?|tue(?:s(?:day)?)?|wed(?:nesday)?|thu(?:rs(?:day)?)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?|"
    r"weekend|week|month|year|"
    r"jan(?:uary)?|feb(?:ruary)?|mar(?:ch)?|apr(?:il)?|may|jun(?:e)?|jul(?:y)?|aug(?:ust)?|"
    r"sep(?:t(?:ember)?)?|oct(?:ober)?|nov(?:ember)?|dec(?:ember)?|"
    r"in\s+(?:a|an|one|two|three|few|\d+)\s+(?:min(?:ute)?s?|hours?|days?)|"
    r"later|soon|o'?clock"
    r")\b"
)
# HEA-664: for a reply that says reminders need setting up, while they are on.
MSG_REMINDER_HOW = "I can set reminders, but I haven't set one yet. Try \"Remind me tomorrow at 8 am to call Sam.\""
_REMINDERS_DENIED = re.compile(r"\bmcp-servers\.json\b|\bHEARTH_MCP_ENABLED\b|\bMCP server\b", re.IGNORECASE)
MSG_REMINDER_CANCEL = "I didn't cancel that reminder — it's still scheduled."
MSG_DELETE = "I didn't cancel or remove that — nothing changed."
MSG_REMINDER_COMPLETE = "I didn't complete that reminder — it's still open."
MSG_REMINDER_UPDATE = "I didn't update that reminder — nothing changed."
MSG_CALENDAR = "I didn't add that to your calendar — nothing was created."
MSG_LOOKUP = "I couldn't complete that lookup, so I don't have results to share."
MSG_WEB = (
    "I couldn't complete that web lookup right now, so I don't have "
    "reliable sources to share."
)
MSG_PAGE = "I couldn't read a page for that, so I don't have a summary to share."
MSG_FILES = "I didn't find matching files."
MSG_LIST = "I didn't update your list — nothing changed."
MSG_STUB_LISTS = (
    "I can't update your lists yet — named lists aren't wired up in this beta. "
    "I can remember things you tell me to save as preferences."
)
# Copied verbatim from hearth_daemon.stub_capability_reply.unavailable_reply_for
MSG_STUB_REMINDER = (
    "I can't set reminders yet — Reminders aren't wired up. "
    "I can remember things you tell me to save as preferences."
)
MSG_STUB_EMAIL = (
    "I can't send or search email yet — Mail isn't available in this beta. "
    "I can search files on your Mac or look things up on the web."
)
MSG_STUB_CALENDAR = (
    "I can't read your calendar yet — Calendar integration isn't wired up. "
    "I can remember preferences or search the web if that helps."
)
MSG_STUB_GENERIC = "I can't do that yet — that capability isn't available in this beta."
MSG_STUB_CALENDAR_WRITE = MSG_STUB_CALENDAR
MSG_STUB_SEND = MSG_STUB_GENERIC

_STUB_REPLY_SENTENCES = frozenset(
    {
        MSG_STUB_REMINDER,
        MSG_STUB_EMAIL,
        MSG_STUB_CALENDAR,
        MSG_STUB_CALENDAR_WRITE,
        MSG_STUB_SEND,
        MSG_STUB_GENERIC,
        MSG_STUB_LISTS,
    }
)

_APPROVAL_USER_PROMPT = re.compile(
    r"APPROVAL_REQUIRED\s*[—\-]\s*do not claim the action completed\.\s*"
    r"Tell the user:\s*(.*)\Z",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class ToolResultRecord:
    """One tool return taken from a PydanticAI message, or a code-run search."""

    name: str
    content: str
    status: ToolStatus
    outcome: str = "success"
    source: str = "pydantic"
    cause: str = ""
    research_url: str = ""
    page_truncated: bool = False


def _catalog_real(name: str) -> bool:
    from hearth_nb.tools.catalog import tool_name_offered_to_model

    return tool_name_offered_to_model(name)


def _email_request(text: str) -> bool:
    low = (text or "").lower()
    return "email" in low or "e-mail" in low or low.startswith("email ")


def _calendar_write_request(text: str) -> bool:
    low = (text or "").lower()
    return "calendar" in low and any(
        verb in low for verb in ("add", "create", "schedule", "put ", "book")
    )


def _outbound_message_request(text: str) -> bool:
    if user_message_is_in_chat_reply_instruction(text):
        return False
    if _email_request(text):
        return False
    low = (text or "").lower()
    return bool(re.search(r"\bsend\b", low) and re.search(r"\b(?:message|text)\b", low))


def stub_capability_template(
    user_text: str,
    *,
    tool_results: Sequence[ToolResultRecord] | None = None,
) -> str | None:
    """Fixed unavailable sentence for hidden Mail/Calendar/Reminder capabilities."""
    from hearth_nb.turn_policy import user_message_requests_preference_recall

    from hearth_nb.browser.request_words import request_words

    text = request_words(user_text or "")
    if user_message_is_in_chat_reply_instruction(text):
        return None
    if user_message_requests_preference_recall(text):
        return None
    invoked = {rec.name for rec in (tool_results or ())}
    from hearth_nb.directions.runtime import DIRECTIONS_TOOL_NAMES

    if invoked & DIRECTIONS_TOOL_NAMES:
        return None
    if user_message_requests_list_action(text):
        from hearth_nb.tools.shortcuts import SHORTCUT_TOOL_NAMES

        if invoked & LIST_TOOL_NAMES:
            return None
        if invoked & SHORTCUT_TOOL_NAMES:
            return None
        if any(_catalog_real(name) for name in LIST_TOOL_NAMES):
            return None
        return MSG_STUB_LISTS
    if user_message_requests_stub_capability(text):
        low = text.lower()
        if "remind" in low:
            # Cancel/list/complete turns are not "add reminder" stubs (HEA-179).
            if any(
                cue in low
                for cue in ("cancel", "delete", "remove", "complete", "list", "what reminders")
            ):
                return None
            if invoked & _REMINDER_SET_TOOLS or _catalog_real("add_reminder"):
                return None
            return MSG_STUB_REMINDER
        if _email_request(text):
            from hearth_nb.send.routing import user_message_is_nb_outbound_send_request

            if user_message_is_nb_outbound_send_request(text):
                if invoked & frozenset({"send_outbound_message"}):
                    return None
                if _catalog_real("send_outbound_message"):
                    return None
            from hearth_nb.mail.flags import nb_mail_read_enabled

            mail_read_names: frozenset[str] = frozenset()
            if nb_mail_read_enabled():
                from hearth_nb.mail.runtime import MAIL_READ_TOOL_NAMES, user_message_requests_mail_read

                mail_read_names = MAIL_READ_TOOL_NAMES
                if user_message_requests_mail_read(text) and any(
                    _catalog_real(name) for name in mail_read_names
                ):
                    if invoked & mail_read_names:
                        return None
                    return None
            searching = "search" in low
            email_tools = frozenset({"send_email", "search_email"})
            if invoked & email_tools:
                return None
            if searching and _catalog_real("search_email"):
                return None
            if not searching and _catalog_real("send_email"):
                return None
            if any(_catalog_real(name) for name in mail_read_names):
                return None
            return MSG_STUB_EMAIL
        if "calendar" in low or re.search(r"what(?:'s|s| is)\s+on\s+", low):
            cal_tools = _CALENDAR_TOOLS | frozenset({"list_calendar_events"})
            if invoked & cal_tools:
                return None
            if _calendar_write_request(text):
                if _catalog_real("create_event"):
                    return None
                return MSG_STUB_CALENDAR_WRITE
            if _catalog_real("list_calendar_events"):
                return None
            return MSG_STUB_CALENDAR
        return MSG_STUB_GENERIC
    if _outbound_message_request(text) and not _catalog_real("send_outbound_message"):
        if "send_outbound_message" in invoked:
            return None
        return MSG_STUB_SEND
    return None


def _unbacked_send_message(user_text: str) -> str:
    if _email_request(user_text) and not _catalog_real("send_email"):
        return MSG_STUB_EMAIL
    if not _email_request(user_text) and not _catalog_real("send_outbound_message"):
        return MSG_STUB_SEND
    return MSG_SEND


def reminder_text_has_time(text: str) -> bool:
    """True when a reminder request names a time or date (HEA-199)."""
    return _REMINDER_TIME_CUE.search(text or "") is not None


def _unbacked_reminder_message(user_text: str = "") -> str:
    if not _catalog_real("add_reminder"):
        return MSG_STUB_REMINDER
    if (
        _REMINDER_CREATE_REQUEST.search(user_text or "")
        and not _REMINDER_TIME_CUE.search(user_text)
    ):
        return MSG_REMINDER_ASK_TIME
    return MSG_REMINDER


def _unbacked_calendar_message() -> str:
    if not _catalog_real("create_event"):
        return MSG_STUB_CALENDAR_WRITE
    return MSG_CALENDAR


def _unbacked_list_message() -> str:
    if not _catalog_real("add_to_list"):
        return MSG_STUB_LISTS
    return MSG_LIST


def _catalogued_cancel_tool_names() -> frozenset[str]:
    """Side-effect tools that undo/remove state (cancel_*, delete_*, remove_*)."""
    from hearth_nb.tools.catalog import HEARTH_TOOL_CATALOG

    return frozenset(
        e.name for e in HEARTH_TOOL_CATALOG if e.name.startswith(_CANCEL_TOOL_PREFIXES)
    )


def _cancel_action_ok(records: Sequence[ToolResultRecord]) -> bool:
    cancel_tools = _catalogued_cancel_tool_names()
    return any(
        rec.name in cancel_tools and rec.status == "ok" and _catalog_real(rec.name)
        for rec in records
    )


def _negative_result(content: str) -> bool:
    """True when the tool return is an error or an empty/negative result.

    Successful search text includes an instruction not to invent an answer.
    Page excerpts or a Source line mean the lookup returned data.
    """
    low = (content or "").lower()
    if not low.strip():
        return True
    if _has_page_text(content):
        return False
    return any(marker in low for marker in _NEGATIVE_RESULT)


def _has_page_text(content: str) -> bool:
    low = (content or "").lower()
    return (
        "page excerpts" in low
        or low.startswith("content from ")
        or "content from http" in low
        or "hearth_untrusted_page_start" in low
        or "\nsource:" in low
        or low.startswith("source:")
    )


def _wrapped_research_page(text: str) -> bool:
    low = (text or "").lower()
    return low.startswith("content from ") and "hearth_untrusted_page_start" in low


_BROWSER_NO_TEXT_REPLIES = {
    PAGE_EMPTY_TOOL_ERROR: "The page had no readable text.",
    PAGE_FILTERED_TOOL_ERROR: "The page had no usable text after filtering.",
}


def browser_opened_without_text(text: str) -> bool:
    return text.startswith("Opened ") and text.partition("\n\n")[2] in _BROWSER_NO_TEXT_REPLIES


def classify_tool_result(
    name: str,
    content: str,
    *,
    outcome: str = "success",
    source: str = "tool",
    research_url: str = "",
) -> ToolResultRecord:
    """Map a tool return to ok / error / skipped / approval_required. Never raises."""
    page_truncated = isinstance(content, FetchedPageToolResult) and content.truncated
    text = (content or "").strip()
    low = text.lower()
    url = (research_url or "").strip()
    if outcome in {"failed", "retried", "interrupted"}:
        return ToolResultRecord(
            name,
            text,
            "error",
            outcome=outcome,
            source=source,
            cause=outcome,
            research_url=url,
        )
    if outcome == "denied":
        return ToolResultRecord(
            name,
            text,
            "skipped",
            outcome=outcome,
            source=source,
            cause="denied",
            research_url=url,
        )
    if name in BROWSER_READ_INTENT_TOOLS and (
        low.startswith(("browser_refused:", "browser tools are disabled"))
        or low == "links unavailable on this page"
    ):
        return ToolResultRecord(
            name, text, "error", outcome=outcome, source=source, cause="tool_error", research_url=url
        )
    if not _catalog_real(name):
        return ToolResultRecord(
            name,
            text,
            "skipped",
            outcome=outcome,
            source=source,
            cause="stub_or_disabled",
            research_url=url,
        )
    if _wrapped_research_page(text) or (
        name == "browser_open"
        and (
            browser_opened_without_text(text)
            or (low.startswith("opened ") and _wrapped_research_page(text.partition("\n\n")[2]))
        )
    ):
        return ToolResultRecord(
            name,
            text,
            "ok",
            outcome=outcome,
            source=source,
            research_url=url,
            page_truncated=page_truncated,
        )
    if name == "search_web" and low.startswith("search results:\n"):
        low = re.sub(
            r"^hearth_untrusted_page_start:([0-9a-f]+)\n.*?\nhearth_untrusted_page_end:\1$",
            "",
            low,
            flags=re.MULTILINE | re.DOTALL,
        )
    if "approval_required" in low:
        return ToolResultRecord(
            name,
            text,
            "approval_required",
            outcome=outcome,
            source=source,
            cause="approval_required",
            research_url=url,
        )
    if name == "search_web" and text.startswith("Search returned no URLs."):
        return ToolResultRecord(
            name,
            text,
            "error",
            outcome=outcome,
            source=source,
            cause="empty_search",
            research_url=url,
        )
    if low.startswith("web research is disabled"):
        return ToolResultRecord(
            name,
            text,
            "error",
            outcome=outcome,
            source=source,
            cause="disabled",
            research_url=url,
        )
    if (
        not text
        or low.startswith("tool_error")
        or low.startswith("error:")
        or "tool_skipped" in low
        or low.startswith("skipped")
    ):
        cause = "empty" if not text else "tool_error"
        status: ToolStatus = "skipped" if "skip" in low else "error"
        return ToolResultRecord(
            name,
            text,
            status,
            outcome=outcome,
            source=source,
            cause=cause,
            research_url=url,
        )
    return ToolResultRecord(
        name,
        text,
        "ok",
        outcome=outcome,
        source=source,
        research_url=url,
        page_truncated=page_truncated,
    )


def records_from_model_messages(messages: Sequence[Any]) -> list[ToolResultRecord]:
    """Read tool returns out of a PydanticAI run (``result.new_messages()``)."""
    records: list[ToolResultRecord] = []
    for msg in messages:
        for part in getattr(msg, "parts", ()) or ():
            kind = getattr(part, "part_kind", None)
            if kind not in {"tool-return", "builtin-tool-return", "retry-prompt"}:
                continue
            name = str(getattr(part, "tool_name", None) or "unknown")
            if kind == "retry-prompt":
                raw = getattr(part, "content", "")
                text = raw if isinstance(raw, str) else "validation error"
                records.append(
                    ToolResultRecord(
                        name,
                        text,
                        "error",
                        outcome="retried",
                        source="pydantic",
                        cause="validation",
                    )
                )
                continue
            outcome = str(getattr(part, "outcome", "success") or "success")
            try:
                text = part.model_response_str(wrap_if_error=False)
            except Exception:
                raw = getattr(part, "content", "")
                text = raw if isinstance(raw, str) else str(raw)
            records.append(
                classify_tool_result(name, text, outcome=outcome, source="pydantic")
            )
    return records


def _claim_present(text: str, pattern: re.Pattern[str]) -> bool:
    for match in pattern.finditer(text or ""):
        window = text[max(0, match.start() - 32) : match.start()]
        if _NEG_PREFIX.search(window):
            continue
        return True
    return False


def reply_claims_save(reply: str) -> bool:
    return _claim_present(reply, _SAVE_CLAIM)


def reply_claims_send(reply: str) -> bool:
    return _claim_present(reply, _SEND_CLAIM)


def reply_claims_reminder_set(reply: str) -> bool:
    return _claim_present(reply, _REMINDER_CLAIM) or _claim_present(reply, _REMINDER_DONE)


def reply_claims_delete_action(reply: str) -> bool:
    return _claim_present(reply, _DELETE_CLAIM)


def _delete_claimed(
    user_text: str, reply: str, tool_results: Sequence[ToolResultRecord]
) -> bool:
    """HEA-589: a delete phrase that says Hearth did it, not one that describes the world."""
    read = [rec.content for rec in tool_results if rec.status == "ok"]
    return any(
        delete_match_is_claim(user_text, reply, match, read_results=read)
        for match in _DELETE_CLAIM.finditer(reply or "")
        if not _NEG_PREFIX.search(reply[max(0, match.start() - 32) : match.start()])
    )


def _only_explains(user_text: str, reply: str, pattern: re.Pattern[str]) -> bool:
    """HEA-589: "How does email work?" may be answered with "the message was sent to …"."""
    return asks_how_things_work(user_text) and not any(
        says_hearth_did_it(reply, match) for match in pattern.finditer(reply or "")
    )


def reply_claims_reminder_complete(reply: str) -> bool:
    return _claim_present(reply, _REMINDER_COMPLETE_CLAIM)


def reply_claims_reminder_update(reply: str) -> bool:
    return _claim_present(reply, _REMINDER_UPDATE_CLAIM)


def reply_claims_calendar_write(reply: str) -> bool:
    for match in _CALENDAR_CLAIM.finditer(reply or ""):
        window = reply[max(0, match.start() - 32) : match.start()]
        if _NEG_PREFIX.search(window):
            continue
        # A directly embedded statement of uncertainty is not a booking
        # assertion. Keep this local to the matched event clause; a second,
        # affirmative calendar claim is still examined independently.
        prefix = window.casefold().replace("’", "'")
        if match.group(0).casefold() == "event is on your calendar" and any(
            prefix.endswith(f"i {modal} {verb} {article}")
            for modal in ("can't", "cannot")
            for verb in ("confirm", "verify")
            for article in ("the ", "that the ", "whether the ")
        ):
            continue
        return True
    return False


def reply_claims_lookup_success(reply: str) -> bool:
    return _claim_present(reply, _LOOKUP_CLAIM) or _claim_present(reply, _PAGE_CLAIM)


def reply_claims_list_write(reply: str) -> bool:
    return _claim_present(reply, _LIST_WRITE_CLAIM)


def reply_claims_list_read(reply: str) -> bool:
    return _claim_present(reply, _LIST_READ_CLAIM)


def _actual_list_read_reply(user_text: str) -> str | None:
    """Return the stored named-list content for an unbacked read claim."""
    from hearth_nb.turn.handlers.list_read import list_name_from_read_request, read_list_reply

    list_name = list_name_from_read_request(user_text)
    if not list_name:
        return None
    try:
        from hearth_nb.tools.lists import _cid

        return read_list_reply(chat_id=_cid(), list_name=list_name)
    except Exception:
        logger.debug("could not read named list for verification", exc_info=True)
        return None


def _without_pending_prompts(reply: str, records: Sequence[ToolResultRecord]) -> str:
    """HEA-343: mask the gate prompts this turn's pending approval records created.

    Only a pending approval record makes a reply a confirm request; approval
    wording in model text ("Reply yes to confirm") never exempts a claim. A claim
    with no successful record is replaced by the pending record's own prompt (or
    the honest correction), and that prompt is not scanned again as a claim.
    Only trusted gated tools count, and the placeholder keeps a negation on one
    side from reaching a claim on the other. Folded and redacted variants match
    the prompt after finalize_turn_reply has already rewritten it once.
    """
    from hearth_nb.approvals_store import BROWSER_APPROVAL_TOOLS, PERSISTED_ONLY_APPROVAL_TOOLS
    from hearth_nb.reply_sanitize import fold_typographic_apostrophes as fold
    from hearth_nb.secret_redaction import redact_reply
    from hearth_nb.tools.tool_impact import TOOL_IMPACT_BY_NAME

    gated = TOOL_IMPACT_BY_NAME.keys() | BROWSER_APPROVAL_TOOLS | PERSISTED_ONLY_APPROVAL_TOOLS
    text = reply or ""
    for rec in records:
        if rec.status != "approval_required" or rec.name not in gated:
            continue
        if not _catalog_real(rec.name):
            continue
        match = _APPROVAL_USER_PROMPT.match((rec.content or "").strip())
        prompt = match.group(1).strip() if match else ""
        variants = {prompt, redact_reply(prompt), fold(prompt)}
        variants |= {redact_reply(fold(prompt)), fold(redact_reply(prompt))}
        for variant in sorted(variants - {""}, key=len, reverse=True):
            text = text.replace(variant, "\n[approval prompt]\n")
    return text


def _bare_done(reply: str) -> bool:
    return bool(_BARE_DONE.fullmatch(reply or ""))


def _honest(reply: str, kind: str) -> bool:
    low = (reply or "").lower()
    if reply in _STUB_REPLY_SENTENCES:
        return True
    if kind == "send":
        markers = (
            "nothing was sent",
            "didn't send",
            "did not send",
            "cannot send",
            "can't send",
            "wasn't sent",
            "was not sent",
            "denied approval",
            "approval was denied",
            "you denied",
        )
    elif kind == "save":
        markers = (
            "didn't save",
            "did not save",
            "nothing new was stored",
            "nothing was stored",
            "nothing was saved",
            "not saved",
            "wasn't saved",
        )
    elif kind == "reminder":
        markers = (
            "didn't set a reminder",
            "can't set reminder",
            "cannot set reminder",
            "isn't wired",
            "nothing was scheduled",
        )
    elif kind in {"reminder_cancel", "delete"}:
        markers = (
            "didn't cancel",
            "did not cancel",
            "didn't remove",
            "did not remove",
            "didn't delete",
            "did not delete",
            "still scheduled",
            "nothing changed",
            "nothing was canceled",
            "nothing was cancelled",
        )
    elif kind == "reminder_complete":
        markers = (
            "didn't complete",
            "did not complete",
            "still open",
            "nothing was completed",
        )
    elif kind == "reminder_update":
        markers = (
            "didn't update",
            "did not update",
            "nothing changed",
        )
    elif kind == "list":
        markers = (
            "didn't update",
            "did not update",
            "can't update your lists",
            "cannot update your lists",
            "isn't wired",
            "nothing changed",
            "named lists aren't",
        )
    else:
        markers = (
            "couldn't complete",
            "could not complete",
            "couldn't find",
            "could not find",
            "couldn't fetch",
            "could not fetch",
            "couldn't read",
            "could not read",
            "don't have",
            "do not have",
            "no reliable",
            "didn't find",
            "did not find",
            "no matching",
        )
    return any(marker in low for marker in markers)


def _verified_note_save(user_text: str, memory: Any | None) -> bool:
    from hearth_nb.notebook.flags import nb_notes_enabled

    if not nb_notes_enabled() or memory is None:
        return False
    low = (user_text or "").lower()
    if "note that" not in low and "take a note" not in low:
        return False
    match = re.search(
        r"(?:note\s+that|take\s+a\s+note\s+that|take\s+a\s+note\s*[:\-])\s+(.+)",
        user_text or "",
        re.IGNORECASE,
    )
    if not match:
        return False
    frag = " ".join(match.group(1).strip().split()).lower().rstrip(".")
    if not frag:
        return False
    try:
        from hearth_nb.notebook.backend import HearthDbNotebookBackend
        from hearth_nb.notebook.store import list_active_notes

        notes = list_active_notes(HearthDbNotebookBackend(memory))
    except Exception:
        return False
    return any(frag in note.body.lower() for note in notes)


def _verified_saves(
    records: Sequence[ToolResultRecord],
    memory: Any | None,
    pattern_saved: tuple[str, str] | None,
) -> list[tuple[str, str]]:
    """Preference writes this turn that match a row in hearth.db."""
    found: list[tuple[str, str]] = []
    if memory is None or not hasattr(memory, "get_preference"):
        return found
    if pattern_saved is not None:
        key, value = pattern_saved
        fact = memory.get_preference(key)
        if fact is not None and fact.value == value:
            found.append((key, value))
    for rec in records:
        if rec.name != "save_preference" or rec.status != "ok":
            continue
        match = _SAVED_PREF.match(rec.content.strip())
        if not match:
            continue
        key, value = match.group(1), match.group(2).strip()
        fact = memory.get_preference(key)
        if fact is not None and fact.value == value:
            pair = (key, value)
            if pair not in found:
                found.append(pair)
    return found


def _lookup_records(records: Sequence[ToolResultRecord]) -> list[ToolResultRecord]:
    return [
        rec
        for rec in records
        if rec.name in _LOOKUP_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
    ]


def _tells_what_was_received(user_text: str, reply: str, tool_results: Sequence[ToolResultRecord]) -> bool:
    """HEA-625: "Dana sent an email about dinner", after reading the mailbox, isn't a claim that Hearth sent one."""
    from hearth_nb.mail import MAIL_READ_TOOL_NAMES
    from hearth_nb.mail.runtime import user_message_requests_mail_read

    return (
        user_message_requests_mail_read(user_text)
        and any(rec.name in MAIL_READ_TOOL_NAMES and rec.status == "ok" for rec in tool_results)
        and not re.search(r"\b(?:i|i['’]?ve|i have)(?: just)? (?:sent|emailed)\b|\b(?:message|email) was sent\b", reply, re.IGNORECASE)
        and not _bare_done(reply)
    )


def _user_wants_send(text: str) -> bool:
    if user_message_is_in_chat_reply_instruction(text):
        return False
    low = (text or "").lower()
    if user_message_requests_web_research(text) or user_message_requests_preference_save(text):
        return False
    if re.search(r"\b(send|text)\b", low):
        return True
    return "message to" in low


def _asks_about_reminder(rec: ToolResultRecord) -> bool:
    """HEA-664: the reminder tool saved nothing and answered with a question, such as the missing time."""
    return rec.name in _REMINDER_SET_TOOLS and rec.status == "ok" and rec.content.rstrip().endswith("?")


def _reminder_verify_turn(user_text: str, invoked_names: set[str]) -> bool:
    """True when a false reminder-set claim should be corrected (HEA-179)."""
    from hearth_nb.reminders.routing import user_message_requests_reminder_action
    from hearth_nb.turn.handlers.list_read import turn_has_document_or_file_context

    _ = invoked_names  # cancel path scopes on tools; set claims scope on user intent
    if turn_has_document_or_file_context():
        return False
    if not user_message_requests_reminder_action(user_text):
        return False
    low = (user_text or "").lower()
    if re.search(r"\bcalendar\b", low) and "remind" not in low:
        return False
    return _catalog_real("add_reminder") or _catalog_real("cancel_reminder")


def _reminder_cancel_verify_turn(
    user_text: str, reply: str, invoked_names: set[str]
) -> bool:
    """True when a false reminder-cancel claim should be corrected (HEA-179)."""
    from hearth_nb.reminders.routing import REMINDER_TOOL_NAMES, user_message_requests_reminder_action
    from hearth_nb.turn.handlers.list_read import turn_has_document_or_file_context

    if turn_has_document_or_file_context():
        return False
    if invoked_names - REMINDER_TOOL_NAMES:
        return False
    low_u = (user_text or "").lower()
    low_r = (reply or "").lower()
    if user_message_requests_reminder_action(user_text):
        if re.search(r"\bcalendar\b", low_u) and "remind" not in low_u:
            return False
        return True
    return "cancel" in low_u and "remind" in low_r


def _user_wants_reminder(text: str) -> bool:
    low = (text or "").lower()
    if "remind" not in low:
        return False
    if any(
        cue in low
        for cue in ("cancel", "delete", "remove", "complete", "list", "what reminders")
    ):
        return False
    return True


def _user_wants_delete_action(text: str) -> bool:
    low = (text or "").lower()
    if user_message_requests_web_research(text) or user_message_requests_preference_save(text):
        return False
    return any(w in low for w in ("cancel", "delete", "remove"))


def _delete_honest_kind(user_text: str, reply: str) -> str:
    low_u = (user_text or "").lower()
    low_r = (reply or "").lower()
    if "remind" in low_u or "reminder" in low_r:
        return "reminder_cancel"
    return "delete"


def _unbacked_delete_reply(user_text: str, reply: str) -> tuple[str, str]:
    if _delete_honest_kind(user_text, reply) == "reminder_cancel":
        return MSG_REMINDER_CANCEL, "no_successful_reminder_cancel"
    return MSG_DELETE, "no_successful_cancel"


def _user_wants_reminder_complete(text: str) -> bool:
    low = (text or "").lower()
    return "remind" in low and "complete" in low


def _user_wants_reminder_update(text: str) -> bool:
    low = (text or "").lower()
    return "remind" in low and any(w in low for w in ("update", "change", "reschedule", "move"))


def _user_wants_calendar_write(text: str) -> bool:
    from hearth_nb.calendar_write_routing import user_message_requests_calendar_write

    if user_message_requests_calendar_write(text or ""):
        return True
    low = (text or "").lower()
    return "calendar" in low and any(
        verb in low for verb in ("add", "create", "schedule", "put ", "book")
    )


def _user_wants_list_write(text: str) -> bool:
    if not user_message_requests_list_action(text):
        return False
    low = (text or "").lower()
    if re.search(r"\bwhat(?:'s|s| is)\s+on\b", low):
        return False
    return True


def _user_wants_files(text: str) -> bool:
    low = (text or "").lower()
    return any(
        cue in low
        for cue in ("search my files", "find file", "find my file", ".xlsx", ".pdf", "on my mac")
    )


def _lookup_result_failed(record: ToolResultRecord) -> bool:
    return record.status in {"error", "skipped"} or (
        record.status == "ok" and _negative_result(record.content)
    )


def _send_tool_records(records: Sequence[ToolResultRecord]) -> list[ToolResultRecord]:
    return [rec for rec in records if rec.name in _SEND_TOOLS]


def _approval_prompt_from_tool_content(content: str) -> str | None:
    match = _APPROVAL_USER_PROMPT.match((content or "").strip())
    if match:
        return match.group(1).strip()
    # HEA-405: no raw-content fallback; a record without the gate's prompt has no usable prompt.
    return None


def msg_send_denied(tool_name: str) -> str:
    """User-facing line when approval was declined for an outbound tool."""
    return f"You denied approval for {tool_name} — nothing was sent."


def msg_send_approval_pending(tool_name: str, tool_content: str) -> str:
    """Relay the gate prompt or a short waiting line."""
    prompt = _approval_prompt_from_tool_content(tool_content)
    if prompt:
        return prompt
    return (
        f"I'm waiting for your approval before I can run {tool_name}. "
        "Reply yes to proceed or no to cancel."
    )


def send_failure_reply(records: Sequence[ToolResultRecord]) -> tuple[str, str]:
    """Pick a send correction message from tool outcomes (denied vs pending vs generic)."""
    from hearth_nb.approval_outcome_reply import denied_reply_enabled, send_failure_reply_flag_on

    if denied_reply_enabled():
        flagged = send_failure_reply_flag_on(records)
        if flagged is not None:
            return flagged
        return MSG_SEND, "no_successful_send"
    send_recs = _send_tool_records(records)
    denied = [
        rec
        for rec in send_recs
        if rec.cause == "denied" or str(rec.outcome).lower() == "denied"
    ]
    if denied:
        name = denied[-1].name
        return msg_send_denied(name), "approval_denied"
    from hearth_nb.approval_provenance import is_genuine_approval_record

    pending = [rec for rec in send_recs if is_genuine_approval_record(rec)]
    if pending:
        rec = pending[-1]
        return msg_send_approval_pending(rec.name, rec.content), "approval_pending"
    return MSG_SEND, "no_successful_send"


def calendar_failure_reply(records: Sequence[ToolResultRecord]) -> tuple[str, str]:
    """Relay a pending calendar approval prompt, else the honest not-created line."""
    from hearth_nb.approval_provenance import is_genuine_approval_record

    pending = [
        rec for rec in records if rec.name in _CALENDAR_TOOLS and is_genuine_approval_record(rec)
    ]
    if pending:
        rec = pending[-1]
        return msg_send_approval_pending(rec.name, rec.content), "approval_pending"
    return _unbacked_calendar_message(), "no_successful_calendar_write"


def _log_correction(kinds: list[str], cause: str, records: Sequence[ToolResultRecord]) -> None:
    tools = ",".join(f"{rec.name}:{rec.status}" for rec in records) or "-"
    logger.info(
        "action_verify corrected kinds=%s cause=%s tools=%s",
        ",".join(kinds),
        cause,
        tools,
    )



_LINK_START = "HEARTH_UNTRUSTED_PAGE_START:"
_LINK_END = "HEARTH_UNTRUSTED_PAGE_END:"
_HEX = frozenset("0123456789abcdef")
_URL_STOP = frozenset("<>\"'`")

_LINK_TOOLS = frozenset({"browser_find_links", "browser_read"})
# Words a reply may use besides the URLs and labels of links the page listing showed.
_LINK_ANSWER_WORDS = frozenset(
    "a an and are as at below by for found from here i in is it its link links list listed of on "
    "or page pages see that the there these this to with you your".split()
)
_PAGE_OPEN_TOOLS = frozenset({"browser_open", "browser_prefetch"})


def _is_hex(token: str) -> bool:
    return bool(token) and all(ch in _HEX for ch in token)


def _listed_link_block(content: str) -> tuple[str, str] | None:
    """Page and body of a complete link listing "Content from <page>:\n\n<nonce block>", else None."""
    lines = content.strip().split("\n")
    if len(lines) < 5 or lines[1] != "" or not lines[0].startswith("Content from "):
        return None
    if not lines[0].endswith(":"):
        return None
    page = lines[0][len("Content from ") : -1]
    if not page or any(ch.isspace() for ch in page):
        return None
    start, end = lines[2], lines[-1]
    if not start.startswith(_LINK_START) or not end.startswith(_LINK_END):
        return None
    nonce = start[len(_LINK_START) :]
    if not _is_hex(nonce) or end[len(_LINK_END) :] != nonce:
        return None
    return page, "\n".join(lines[3:-1])


def _listed_link_row(line: str) -> tuple[str, str] | None:
    """Label and href of a listing row "- <label>: <href>", else None."""
    if not line.startswith("- "):
        return None
    rest = line[2:]
    pos = rest.find(": ")
    while pos != -1:
        href = rest[pos + 2 :]
        if href.startswith(("http://", "https://")) and href not in {"http://", "https://"} \
                and not any(ch.isspace() for ch in href):
            return rest[:pos], href
        pos = rest.find(": ", pos + 1)
    return None


def _reply_url_spans(text: str) -> list[tuple[int, int]]:
    """Spans of http(s) URLs in a reply, ending at whitespace or <>"'` ."""
    spans: list[tuple[int, int]] = []
    low = text.lower()
    i = 0
    while (start := _next_url_start(low, i)) is not None:
        scheme = 8 if low.startswith("https://", start) else 7
        end = start + scheme
        while end < len(text) and not text[end].isspace() and text[end] not in _URL_STOP:
            end += 1
        if end > start + scheme:
            spans.append((start, end))
        i = max(end, start + 1)
    return spans


def _next_url_start(low: str, i: int) -> int | None:
    """Index of the next "http://" or "https://", scanning for "http" once per candidate."""
    while (p := low.find("http", i)) != -1:
        if low.startswith(("://", "s://"), p + 4):
            return p
        i = p + 1
    return None


def _words(text: str) -> list[str]:
    """Maximal runs of letters and digits (underscore separates words)."""
    words: list[str] = []
    current: list[str] = []
    for ch in text:
        if ch.isalnum():
            current.append(ch)
        elif current:
            words.append("".join(current))
            current = []
    if current:
        words.append("".join(current))
    return words


def _reply_url(token: str, text: str) -> str:
    """Normalize one URL token from a reply; "!" stays because it can belong to the URL.

    Sentence punctuation "." "," ";" ":" is dropped. A trailing ")" is dropped only for a
    Markdown link "[label](url)", never inside "<...>" or other delimiters.
    """
    if token.endswith(")") and f"]({token}" in text:
        token = token[:-1]
    return token.rstrip(".,;:")


def _reply_url_exact(text: str, a: int, b: int) -> str | None:
    """URL span bounded by its own delimiters, taken exactly: "<url>" or "[label](url)".

    HEA-397: inside delimiters the closing character ends the URL, so sentence punctuation
    before it ("url.)" or "url,>") belongs to the URL and is not stripped.
    """
    token = text[a:b]
    if a >= 1 and text[a - 1] == "<" and text[b : b + 1] == ">":
        return token
    if a >= 2 and text[a - 2 : a] == "](" and token.endswith(")"):
        return token[:-1]
    return None


def _markdown_targets_all_http(text: str) -> bool:
    """False when a Markdown link "[label](target)" points anywhere but an http(s) URL."""
    pos = text.find("](")
    while pos != -1:
        start = pos + 2
        end = start
        while end < len(text) and not text[end].isspace() and text[end] != ")":
            end += 1
        if not text[start:end].lower().startswith(("http://", "https://")):
            return False
        pos = text.find("](", end)
    return True


_URL_JOINERS = frozenset({"and", "or"})


def _url_gaps_are_joiners(text: str, spans: Sequence[tuple[int, int]], listed: dict[str, str]) -> bool:
    """Text between two reply URLs (after listed labels) may only join them, never relate them."""
    for (_a1, b1), (a2, _b2) in zip(spans, spans[1:]):
        gap = text[b1:a2].casefold()
        start = gap.rfind("[")
        if start != -1 and (close := gap.find("](", start)) != -1:
            gap = f"{gap[:start]} {gap[close + 2 :]}"  # the next link's own Markdown label
        for label in listed.values():
            if label and label != "(link)":
                gap = gap.replace(label.casefold(), " ")
        if any(word not in _URL_JOINERS for word in _words(gap)):
            return False
    return True


def _current_page_url(page_observations: Sequence[PageObservation]) -> str | None:
    """Page left open by the turn: a refused open keeps the captured page, a failed one drops it."""
    for obs in reversed(page_observations):
        if obs.tool not in _PAGE_OPEN_TOOLS or obs.outcome == "refused":
            continue
        return obs.final_url if obs.outcome in {"text", "no_text", "filtered", "not_shown"} else None
    return None


def _link_only_answer_backed(
    text: str,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation],
) -> bool:
    """HEA-329: a textless page may still list links; a reply that only cites listed links is honest.

    Design B3.4 link-only exception. All must hold:
    - some listing of the page left open showed link_count > 0, and no page was filtered;
    - the reply names at least one URL, and every URL it names is a link row shown in a
      successful listing of that same page;
    - apart from those URLs and their listed labels, the reply uses only linking words, so a
      content claim (a heading, a summary) next to a listed link is still corrected.
    """
    if any(obs.outcome == "filtered" for obs in page_observations):
        return False
    page = _current_page_url(page_observations)
    if page is None or not any(
        obs.tool in _LINK_TOOLS
        and obs.link_count > 0
        and obs.outcome not in {"failed", "refused", "filtered"}
        and page in {obs.requested_url, obs.final_url}
        for obs in page_observations
    ):
        return False
    from hearth_nb.browser.content import browser_display_url

    # Listing headers show the display form of the page URL (no query or fragment).
    shown_page = browser_display_url(page).strip()
    # Only listings made since the last open count: reopening the same URL captures it anew.
    # HEA-397: a refused (or failed) later open did not replace the page left open.
    last_open = max(
        (i for i, rec in enumerate(tool_results) if rec.name == "browser_open" and rec.status == "ok"),
        default=-1,
    )
    listed: dict[str, str] = {}
    for rec in tool_results[last_open + 1 :]:
        if rec.name not in _LINK_TOOLS or rec.status != "ok":
            continue
        block = _listed_link_block(rec.content or "")
        if block is None or block[0] != shown_page:
            continue
        for line in block[1].splitlines():
            if (row := _listed_link_row(line)) is not None:
                listed[row[1]] = row[0]
    if not listed:
        return False
    spans = _reply_url_spans(text)
    if not spans or not _markdown_targets_all_http(text):
        return False
    urls: list[str] = []
    for a, b in spans:
        exact = _reply_url_exact(text, a, b)
        if exact is None:
            exact = text[a:b] if text[a:b] in listed else _reply_url(text[a:b], text)
        urls.append(exact)
    if not all(url in listed for url in urls) or not _url_gaps_are_joiners(text, spans, listed):
        return False
    parts: list[str] = []
    cursor = 0
    for a, b in spans:
        parts.extend((text[cursor:a], " "))
        cursor = b
    parts.append(text[cursor:])
    rest = "".join(parts).casefold()
    for url in urls:
        label = listed[url].casefold()
        if label and label != "(link)":
            rest = rest.replace(label, " ")
    return all(word in _LINK_ANSWER_WORDS for word in _words(rest))


_NO_LINKS_REPLY = "There are no links on this page."
_NOT_ON_PAGE_REPLY = "I couldn't find that on this page."
_TELLING_WORDS = frozenset(
    "say says mention mentions mentioned list lists listed show shows shown state states stated include includes "
    "included provide provides specify specifies specified give gives find see information details".split()
)
_NUMBER_WORDS = frozenset("two three four five six seven eight nine ten eleven twelve lifetime".split())
# Words that may introduce a title ("The page title is ..."); only a leading run is dropped.
_TITLE_LEAD_WORDS = frozenset("a called heading is its named page the title titles was".split())
_PAGE_TEXT_TOOLS = frozenset({"browser_open", "browser_read", "browser_prefetch", "browser_extract"})


_NO_LINKS_PHRASES = (("no", "link"), ("no", "links"), ("zero", "links"), ("without", "links"))
_NEGATORS = frozenset({"not", "no", "t", "never", "nor"})  # "t" is the tail of "doesn't"


def _claims_no_links(text: str) -> bool:
    """HEA-396: the reply says the page has no links (word matching, no regex)."""
    words = [w.casefold() for w in _words(text)]
    for i in range(len(words)):
        if any(tuple(words[i : i + len(p)]) == p for p in _NO_LINKS_PHRASES):
            return True
        # "doesn't have any links", "there isn't any link": a negator within 3 words before "any link(s)".
        if words[i] == "any" and words[i + 1 : i + 2] in (["links"], ["link"]):
            if any(w in _NEGATORS for w in words[max(0, i - 3) : i]):
                return True
    return False


def _asks_title_and_links(user_text: str) -> bool:
    """HEA-335: the user asked for both the page title and its links."""
    # HEA-335: URL tokens (e.g. a "/title" path) are not part of the ask.
    words = {
        word.casefold()
        for token in (user_text or "").split()
        if not token.lstrip("(<[\"'`").casefold().startswith(("http://", "https://", "www."))
        for word in _words(token)
    }
    return bool(words & {"title", "titles"}) and bool(words & {"link", "links"})


def _record_page_block(rec: ToolResultRecord) -> tuple[str, str] | None:
    block = _listed_link_block(rec.content or "")
    if block is None and rec.name == "browser_open":
        # browser_open prefixes its listing with "Opened <url>".
        head, _sep, rest = (rec.content or "").partition("\n\n")
        if head.startswith("Opened "):
            block = _listed_link_block(rest)
    return block


def _current_page_words(
    tool_results: Sequence[ToolResultRecord], page_observations: Sequence[PageObservation]
) -> list[str]:
    """Words (original case) of the last text shown from the page left open, else [].

    Only records since the last browser_open count, so an earlier page (even one with the
    same display URL) cannot supply a title, and the page left open must have shown text.
    """
    from hearth_nb.browser.content import browser_display_url

    page = _current_page_url(page_observations)
    if page is None or any(obs.outcome == "filtered" for obs in page_observations):
        return []
    last_open = max(
        (i for i, obs in enumerate(page_observations) if obs.tool == "browser_open"), default=0
    )
    if not any(
        obs.outcome == "text" and obs.text_chars > 0 for obs in page_observations[last_open:]
    ):
        return []
    shown_page = browser_display_url(page).strip()
    last_open_rec = max(
        (i for i, rec in enumerate(tool_results) if rec.name == "browser_open"), default=0
    )
    words: list[str] = []
    for rec in tool_results[last_open_rec:]:
        if rec.name not in _PAGE_TEXT_TOOLS or rec.status != "ok":
            continue
        block = _record_page_block(rec)
        if block is not None and block[0] == shown_page and _words(block[1]):
            words = _words(block[1])
    return words


def _current_page_title_words(page_observations: Sequence[PageObservation]) -> list[str] | None:
    """Words of the document title the backend reported for the page left open, else None."""
    if _current_page_url(page_observations) is None:
        return None
    last_open = max(
        (i for i, obs in enumerate(page_observations) if obs.tool == "browser_open"), default=0
    )
    title: str | None = None
    for obs in page_observations[last_open:]:
        if obs.outcome in {"text", "no_text", "not_shown"} and obs.page_title:
            title = obs.page_title
    words = _words(title or "")
    return words or None


def _lead_plus_exact_title(raw: Sequence[str], max_lead: int, title: Sequence[str]) -> bool:
    """raw is [lead-in words] + title (casefolded, in order); the lead-in has only lead words."""
    size = len(title)
    if size == 0 or size > len(raw):
        return False
    start = len(raw) - size
    if start > max_lead:
        return False
    if any(word.casefold() in {"link", "links"} for word in raw[:start]):
        return False
    return [w.casefold() for w in raw[start:]] == [w.casefold() for w in title]


def _title_prefix_ends_cleanly(title_words: Sequence[str], page_words: Sequence[str]) -> bool:
    """The title words are the start of the page text, in order."""
    size = len(title_words)
    if size == 0 or size > len(page_words):
        return False
    if [w.casefold() for w in page_words[:size]] != [w.casefold() for w in title_words]:
        return False
    return True


def _title_with_no_links_answer(
    text: str,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation],
) -> str | None:
    """HEA-335: keep a grounded title answer next to the zero-links answer, else None.

    The reply (minus a trailing no-links sentence) must name no URL, mention no links, and
    have the shape "[lead-in] <title>". The title must be the start of
    the text shown from the page left open. Anything else fails closed to the plain
    zero-links answer.
    """
    title_part = text.strip()
    low = title_part.casefold()
    said_no_links = False
    for tail in (_NO_LINKS_REPLY.casefold(), _NO_LINKS_REPLY.casefold().rstrip(".")):
        if low.endswith(tail):
            title_part = title_part[: len(title_part) - len(tail)].rstrip().rstrip(".;,:").rstrip()
            said_no_links = True
            break
    if not title_part or _reply_url_spans(title_part):
        return None
    raw = _words(title_part)
    lead = 0
    while lead < len(raw) and raw[lead].casefold() in _TITLE_LEAD_WORDS:
        lead += 1
    page_words = _current_page_words(tool_results, page_observations)
    structured = _current_page_title_words(page_observations)
    if structured is not None:
        # HEA-403: the claim must be a lead-in plus the document's own title, word for word. A title
        # may itself contain "Links" or lead-in words; only the lead-in must not mention links.
        if not page_words or not _lead_plus_exact_title(raw, lead, structured):
            return None
    else:
        if any(word.casefold() in {"link", "links"} for word in raw):
            return None
        title = raw[lead:]
        if not title or not page_words:
            return None
        if not _title_prefix_ends_cleanly(title, page_words):
            return None
    if said_no_links:
        return text.strip()
    result = title_part
    if result[-1] not in ".!?":
        result += "."
    return f"{result} {_NO_LINKS_REPLY}"


_FOLLOW_WORDS = frozenset("click clicked clicking follow followed following".split())
# A link mention past one of these is a new claim or request, not the object of "follow".
_FOLLOW_STOP_WORDS = frozenset(
    "and are contains has have is list listed lists or report show shows tell that then was were what "
    "which with".split()
)


def _mentions_links_beyond_following(words: Sequence[str]) -> bool:
    """True when casefolded words mention links other than to say they are followed."""
    for i, word in enumerate(words):
        if word not in {"link", "links"}:
            continue
        for prior in reversed(words[max(0, i - 4) : i]):
            if prior in _FOLLOW_WORDS:
                break
            if prior in _FOLLOW_STOP_WORDS:
                return True
        else:
            return True
    return False


def _leaf_page_answer_grounded(
    user_text: str,
    text: str,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation],
) -> bool:
    """HEA-416: a heading answer read from a leaf page survives a trailing empty link listing.

    Holds only when the user asked for the page heading, the reply names no URL and no
    links, and every reply word is a lead-in or comes from browser_open/browser_read text
    of the page left open. Word matching only (HEA-313: no new regexes).
    """
    asked_words = [word.casefold() for word in _words(user_text or "")]
    asked = set(asked_words)
    if not asked & {"heading", "headings"}:
        return False
    # Also asked for the links ("report the final heading and the links"): keep the no-links answer.
    # "Follow the links" only narrates navigation.
    if _mentions_links_beyond_following(asked_words):
        return False
    reply_words = [word.casefold() for word in _words(text)]
    if not reply_words or _reply_url_spans(text) or _claims_no_links(text):
        return False
    # "I followed the links" narrates navigation; any other mention of links is a link claim.
    if _mentions_links_beyond_following(reply_words):
        return False
    page_words = {word.casefold() for word in _current_page_words(tool_results, page_observations)}
    if not page_words or not any(word in page_words for word in reply_words):
        return False
    lead = _TITLE_LEAD_WORDS | {
        "final", "heading", "headings", "is", "was", "page", "pages", "the", "a", "an",
        "of", "on", "this", "that", "i", "followed", "follow", "read", "reached", "found",
        "and", "to", "through", "from", "it", "its", "last", "there", "links", "link",
    }
    # Heading content must come from the page. Navigation narration ("from the start page
    # through the collection index to the featured entry") may precede "heading".
    heading_at = max(
        (i for i, word in enumerate(reply_words) if word in {"heading", "headings"}), default=-1
    )
    narration = {"start", "index", "featured", "collection", "entry"} if heading_at >= 0 else set()
    return all(
        word in page_words or word in lead or (i < heading_at and word in narration)
        for i, word in enumerate(reply_words)
    )


def _reached_by_listed_link(
    tool_results: Sequence[ToolResultRecord], page_observations: Sequence[PageObservation]
) -> bool:
    """The page left open was a link row in a listing shown earlier in this turn."""
    page = _current_page_url(page_observations)
    opened = [obs for obs in page_observations if obs.tool == "browser_open"]
    if page is None or not opened or opened[-1].final_url != page:
        return False
    last_open = max(
        (i for i, rec in enumerate(tool_results) if rec.name == "browser_open"), default=0
    )
    for rec in tool_results[:last_open]:
        if rec.name not in _LINK_TOOLS or rec.status != "ok":
            continue
        block = _listed_link_block(rec.content or "")
        for line in block[1].splitlines() if block is not None else ():
            row = _listed_link_row(line)
            if row is not None and row[1] == opened[-1].requested_url:
                return True
    return False


def _shown_page_words(tool_results: Sequence[ToolResultRecord]) -> set[str]:
    """Words of every page text shown this turn."""
    return {
        word.casefold()
        for rec in tool_results
        if rec.name in _PAGE_TEXT_TOOLS and rec.status == "ok"
        and (block := _record_page_block(rec)) is not None
        for word in _words(block[1])
    }


def _says_page_lacks_answer(reply_words: Sequence[str]) -> bool:
    """"The page doesn't say how long the warranty is": a negator just before a word for telling."""
    return any(
        word in _TELLING_WORDS and any(w in _NEGATORS for w in reply_words[max(0, i - 4) : i])
        for i, word in enumerate(reply_words)
    )


def _answer_beside_empty_listing(
    request_words_text: str,
    text: str,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation],
) -> bool | None:
    """HEA-639: judge the answer to a question that wasn't about links, after an empty link listing.

    None when this doesn't apply: the user mentioned links, no page text was shown, or they asked
    for a heading, which _leaf_page_answer_grounded and _followed_link_answer_grounded judge. True when
    the reply may stand: it says the page lacks the answer, or uses the page's words, and it has no
    number, address or link that wasn't shown.
    """
    asked = {word.casefold() for word in _words(request_words_text or "")}
    page_words = {w.casefold() for w in _current_page_words(tool_results, page_observations)}
    if asked & {"link", "links", "heading", "headings"} or not page_words:
        return None
    reply_words = [word.casefold() for word in _words(text)]
    opened = {url for obs in page_observations for url in (obs.requested_url, obs.final_url)}
    if any(_reply_url(text[a:b], text) not in opened for a, b in _reply_url_spans(text)):
        return False
    # The empty listing backs "there are no links"; any other mention of a link is unbacked.
    if {"link", "links"} & set(reply_words) and not _claims_no_links(text):
        return False
    shown = _shown_page_words(tool_results) | asked
    shown.update(word.casefold() for url in opened if url for word in _words(url))
    if any(
        word not in shown for word in reply_words
        if word in _NUMBER_WORDS or any(ch.isdigit() for ch in word)
    ):
        return False
    return _says_page_lacks_answer(reply_words) or bool(
        (page_words - _TITLE_LEAD_WORDS - asked) & set(reply_words)
    )


def _followed_link_answer_grounded(
    user_text: str,
    text: str,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation],
) -> bool:
    """HEA-525: an answer from a page reached by a followed link survives its empty link listing.

    The turn itself shows that links were found and followed, so how the reply narrates the
    route is free. What it reports is not: a heading must come from the page left open, any
    other answer must use that page's words and only numbers shown this turn, and a claim about
    links or a URL that was not opened is still corrected.
    """
    reply_words = [word.casefold() for word in _words(text)]
    asked_words = [word.casefold() for word in _words(user_text or "")]
    if (
        not _reached_by_listed_link(tool_results, page_observations)
        or _mentions_links_beyond_following(asked_words)
        or _mentions_links_beyond_following(reply_words)
        or _claims_no_links(text)
    ):
        return False
    opened = {url for obs in page_observations for url in (obs.requested_url, obs.final_url)}
    if any(_reply_url(text[a:b], text) not in opened for a, b in _reply_url_spans(text)):
        return False
    page_words = {w.casefold() for w in _current_page_words(tool_results, page_observations)}
    content_words = page_words - _TITLE_LEAD_WORDS
    heading_at = max(
        (i for i, word in enumerate(reply_words) if word in {"heading", "headings"}), default=-1
    )
    if heading_at >= 0:
        claim = reply_words[heading_at + 1 :]
        verb = next((i for i, word in enumerate(claim) if word in {"is", "was"}), -1)
        claim = claim[verb + 1 :]
        return bool(content_words & set(claim)) and set(claim) <= page_words | _TITLE_LEAD_WORDS
    if {"heading", "headings"} & set(asked_words):
        return False  # a bare heading answer is judged by _leaf_page_answer_grounded
    shown = _shown_page_words(tool_results)
    shown.update(word.casefold() for url in opened if url for word in _words(url))
    return bool(content_words & set(reply_words)) and all(
        word in shown for word in reply_words if any(ch.isdigit() for ch in word)
    )


def verify_claimed_actions(
    user_text: str,
    reply: str,
    *,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation] = (),
    memory: Any | None = None,
    pattern_saved: tuple[str, str] | None = None,
) -> str:
    """Replace confirmation language that no successful tool result or DB row backs.

    Idempotent: an already-honest failure is returned unchanged. Does not write
    to the database or call tools again.

    Order: stub unavailable sentences (HEA-114) first; then send/delete/reminder
    claims. Exact-reply forcing runs later in ``finalize_turn_reply``.
    """
    from hearth_nb.browser.request_words import request_words

    # Words inside a web address never say what the user wants done (HEA-592).
    request, user_text = user_text, request_words(user_text)
    saves = _verified_saves(tool_results, memory, pattern_saved)
    verified_preference_turn = bool(saves) and nb_semantic_preference_routing_enabled()
    templated = None if verified_preference_turn else stub_capability_template(
        user_text, tool_results=tool_results
    )
    if templated is not None:
        if (reply or "") != templated:
            _log_correction(["stub"], "unavailable_capability", tool_results)
            return templated
        return reply

    text = _without_pending_prompts(reply, tool_results)
    save_ok = (
        bool(saves)
        or _verified_note_save(request, memory)
        or any(
            rec.name in _NOTE_SAVE_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
            for rec in tool_results
        )
    )
    send_ok = any(
        rec.name in _SEND_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
    )
    reminder_set_ok = any(
        rec.name in _REMINDER_SET_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
        if not _asks_about_reminder(rec)
    )
    cancel_action_ok = _cancel_action_ok(tool_results)
    reminder_complete_ok = any(
        rec.name in _REMINDER_COMPLETE_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
    )
    reminder_update_ok = any(
        rec.name in _REMINDER_UPDATE_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
    )
    calendar_ok = any(
        rec.name in _CALENDAR_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
    )
    list_write_ok = any(
        rec.name in _LIST_WRITE_TOOLS and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
    )
    list_read_ok = any(
        rec.name == "read_list" and rec.status == "ok" and _catalog_real(rec.name)
        for rec in tool_results
    )
    lookups = [rec for rec in _lookup_records(tool_results) if not _negative_result(rec.content)]
    last_browser = next(
        (rec for rec in reversed(tool_results) if rec.name in BROWSER_READ_INTENT_TOOLS), None
    )
    browser_failed = last_browser is not None and _lookup_result_failed(last_browser)
    lookup_ok = not browser_failed and bool(lookups)
    page_ok = not browser_failed and any(_has_page_text(rec.content) for rec in lookups)
    lookup_failed = any(
        rec.name in _LOOKUP_TOOLS and _lookup_result_failed(rec) for rec in tool_results
    )

    corrections: list[tuple[str, str, str]] = []

    send_claimed = reply_claims_send(text) or (_bare_done(text) and _user_wants_send(user_text))
    if (
        send_claimed
        and not send_ok
        and not _honest(text, "send")
        and not _only_explains(user_text, text, _SEND_CLAIM)
        and not _tells_what_was_received(user_text, text, tool_results)
    ):
        from hearth_nb.mail.questions import about_received_mail

        msg, cause = send_failure_reply(tool_results)
        if msg == MSG_SEND and about_received_mail(user_text):  # they asked what someone sent them (HEA-611)
            msg = MSG_MAIL_NOT_CHECKED
        corrections.append(("send", msg, cause))

    list_claimed = _user_wants_list_write(user_text) and (
        reply_claims_list_write(text) or _bare_done(text)
    )
    if list_claimed and not list_write_ok and not _honest(text, "list"):
        corrections.append(("list", _unbacked_list_message(), "no_successful_list_write"))

    from hearth_nb.turn.handlers.list_read import (
        list_name_from_read_request,
        mentions_other_domain,
        turn_has_document_or_file_context,
    )

    from hearth_nb.reminders.routing import user_message_asks_about_reminders

    invoked_names = {rec.name for rec in tool_results}
    reminder_verify_turn = _reminder_verify_turn(user_text, invoked_names)
    list_read_requested = (
        list_name_from_read_request(user_text) is not None
        and not _LIST_WRITE_VERB.search(user_text or "")
        and not mentions_other_domain(user_text)
        and not turn_has_document_or_file_context()
        and not (invoked_names - LIST_TOOL_NAMES)
    )
    if (
        list_read_requested
        and reply_claims_list_read(text)
        and not list_read_ok
        and _catalog_real("read_list")
    ):
        actual = _actual_list_read_reply(user_text)
        corrections.append(
            (
                "list_read",
                actual or "I couldn't read that list.",
                "no_successful_list_read" if actual else "list_read_unresolved",
            )
        )

    delete_claimed = _delete_claimed(user_text, text, tool_results) or (
        _bare_done(text) and _user_wants_delete_action(user_text)
    )
    if (
        delete_claimed
        and not cancel_action_ok
        and text not in _STUB_REPLY_SENTENCES
        and not (list_claimed and _user_wants_list_write(user_text))
    ):
        honest_kind = _delete_honest_kind(user_text, text)
        scoped = honest_kind != "reminder_cancel" or _reminder_cancel_verify_turn(
            user_text, text, invoked_names
        )
        if scoped and not _honest(text, honest_kind):
            msg, cause = _unbacked_delete_reply(user_text, text)
            corrections.append(("delete", msg, cause))

    reminder_complete_claimed = reply_claims_reminder_complete(text) or (
        _bare_done(text) and _user_wants_reminder_complete(user_text)
    )
    if (
        reminder_complete_claimed
        and not reminder_complete_ok
        and not _honest(text, "reminder_complete")
        and not _only_explains(user_text, text, _REMINDER_COMPLETE_CLAIM)
    ):
        corrections.append(
            ("reminder_complete", MSG_REMINDER_COMPLETE, "no_successful_reminder_complete")
        )

    reminder_update_claimed = reply_claims_reminder_update(text) or (
        _bare_done(text) and _user_wants_reminder_update(user_text)
    )
    if reminder_update_claimed and not reminder_update_ok and not _honest(text, "reminder_update"):
        corrections.append(("reminder_update", MSG_REMINDER_UPDATE, "no_successful_reminder_update"))

    reminder_question = next((rec.content for rec in reversed(tool_results) if _asks_about_reminder(rec)), "")
    reminder_claimed = (
        # "I can set a reminder" explains, when the question was whether Hearth can.
        (_claim_present(text, _REMINDER_DONE) if user_message_asks_about_reminders(user_text) else reply_claims_reminder_set(text))
        or (_bare_done(text) and _user_wants_reminder(user_text))
        or bool(reminder_question and _claim_present(text, _SET_THEM_CLAIM))
    )
    if (
        reminder_claimed
        and not reminder_set_ok
        and not _honest(text, "reminder")
        and not (_only_explains(user_text, text, _REMINDER_CLAIM) and _only_explains(user_text, text, _REMINDER_DONE))
        and (reminder_verify_turn or not _catalog_real("add_reminder"))
    ):
        corrections.append(
            ("reminder", reminder_question or _unbacked_reminder_message(user_text), "no_successful_reminder")
        )

    if (
        reminder_verify_turn
        and not (invoked_names & _REMINDER_SET_TOOLS)
        and _catalog_real("add_reminder")
        and _REMINDERS_DENIED.search(text)
    ):
        corrections.append(("reminder", MSG_REMINDER_HOW, "reminders_denied"))

    calendar_claimed = reply_claims_calendar_write(text) or (
        (_bare_done(text) or _claim_present(text, _CALENDAR_ACTION_CLAIM))
        and _user_wants_calendar_write(user_text)
    )
    # Claim matching already checks local negation. A separate refusal in the
    # reply cannot serve as evidence for an affirmative booking claim.
    if (
        calendar_claimed
        and not calendar_ok
        and not _only_explains(user_text, text, _CALENDAR_CLAIM)
    ):
        msg, cause = calendar_failure_reply(tool_results)
        # Keep the booking correction and avoid repeating unverified reminder details.
        if msg == MSG_CALENDAR and reminder_claimed and reminder_set_ok:
            msg = "I didn't add that to your calendar, but a reminder was created."
        corrections.append(("calendar", msg, cause))

    if _NOTE_REQUEST.search(user_text or ""):
        note_claimed = (
            _claim_present(text, _NOTE_CLAIM) or reply_claims_save(text) or _bare_done(text)
        )
        if note_claimed and not save_ok and not _honest(text, "save"):
            corrections.append(("save", MSG_NOTE, "no_successful_note_save"))

    save_claimed = reply_claims_save(text) or (
        _bare_done(text) and user_message_requests_preference_save(user_text)
    )
    if save_claimed and not save_ok and not _honest(text, "save"):
        cause = "no_successful_save"
        if any(
            rec.name == "save_preference" and rec.status == "ok" for rec in tool_results
        ):
            cause = "preference_row_mismatch"
        elif any(
            rec.name == "save_preference" and rec.status == "error" for rec in tool_results
        ):
            cause = "save_tool_failed"
        corrections.append(("save", MSG_SAVE, cause))
    elif (
        save_claimed
        and save_ok
        and saves
        and not any(value.lower() in text.lower() for _key, value in saves)
    ):
        key, value = saves[-1]
        corrected = format_preference_saved_reply(key, value)
        if corrected != text:
            corrections.append(("save", corrected, "save_value_mismatch"))

    web_lookup_turn = last_browser is not None or user_message_requests_web_research(request)
    beside_listing = _answer_beside_empty_listing(user_text, text, tool_results, page_observations)
    no_links_reply = _NO_LINKS_REPLY if beside_listing is None else _NOT_ON_PAGE_REPLY
    if (
        last_browser is not None
        and last_browser.name == "browser_find_links"
        and last_browser.status == "ok"
        and last_browser.content == "No links found on the page."
    ):
        # HEA-335: queue instead of returning, so corrections queued above are not dropped.
        message = no_links_reply
        if _asks_title_and_links(request):
            message = (
                _title_with_no_links_answer(text, tool_results, page_observations) or message
            )
        if not (
            message == no_links_reply
            and (
                beside_listing
                or _leaf_page_answer_grounded(request, text, tool_results, page_observations)
                or _followed_link_answer_grounded(request, text, tool_results, page_observations)
            )
        ):
            corrections.append(("lookup", message, "browser_zero_links"))
    else:
        # HEA-282: a failed/refused browser_find_links (or one whose links were unavailable)
        # records link_count 0 without listing the page, so only a find_links call that
        # actually returned "No links found on the page." counts as zero links.
        find_links_listed_zero = any(
            rec.name == "browser_find_links"
            and rec.status == "ok"
            and rec.content == "No links found on the page."
            for rec in tool_results
        )
        zero_links_observed = find_links_listed_zero and any(
            obs.tool == "browser_find_links"
            and obs.link_count == 0
            and obs.outcome not in {"failed", "refused"}
            for obs in page_observations
        )
        links_unavailable = any(
            rec.name == "browser_find_links" and _lookup_result_failed(rec) for rec in tool_results
        ) and not any(
            rec.name == "browser_find_links" and not _lookup_result_failed(rec) for rec in tool_results
        )
        if links_unavailable and not browser_failed:
            page_urls = {u for obs in page_observations for u in (obs.requested_url, obs.final_url)}
            if any(
                url.rstrip(".,);]") not in page_urls
                for url in re.findall(r"""https?://[^\s<>"'`]+""", text, re.IGNORECASE)
            ):
                # HEA-282: links were never listed, and a later successful browser_read does not
                # back a link the reply names, so fail closed instead of passing the invented link.
                corrections.append(("lookup", MSG_WEB, "browser_links_unavailable"))
            elif _claims_no_links(text):
                # HEA-396: links were never listed, so "there are no links" is unbacked even
                # when a later browser_read succeeded.
                corrections.append(("lookup", MSG_WEB, "browser_links_unavailable"))
        if zero_links_observed and not any(obs.link_count > 0 for obs in page_observations):
            page_urls = {url for obs in page_observations for url in (obs.requested_url, obs.final_url)}
            if any(
                url.rstrip(".,);]") not in page_urls
                for url in re.findall(r"""https?://[^\s<>"'`]+""", text, re.IGNORECASE)
            ):
                if browser_failed:
                    # HEA-396: the last browser action failed after the zero-links listing; fail closed.
                    corrections.append(("lookup", MSG_WEB, "browser_zero_links_then_failed_read"))
                else:
                    corrections.append(("lookup", no_links_reply, "browser_zero_links"))
    if page_observations and not any(
        obs.outcome == "text" and obs.text_chars > 0 for obs in page_observations
    ):
        from hearth_nb.web_turn_reply import _EMPTY_PAGE_REPLY, _PLAIN_FETCH_FAILURE

        canned = {
            MSG_WEB, MSG_PAGE, _EMPTY_PAGE_REPLY, _PLAIN_FETCH_FAILURE,
            *_BROWSER_NO_TEXT_REPLIES.values(),
        }
        if text.strip() not in canned and not _link_only_answer_backed(
            text, tool_results, page_observations
        ):
            if all(obs.outcome in {"refused", "failed"} for obs in page_observations):
                message = MSG_WEB
            elif any(obs.outcome == "filtered" for obs in page_observations):
                message = _BROWSER_NO_TEXT_REPLIES[PAGE_FILTERED_TOOL_ERROR]
            else:
                message = _BROWSER_NO_TEXT_REPLIES[PAGE_EMPTY_TOOL_ERROR]
            corrections.append(("lookup", message, "browser_page_without_text"))
    elif web_lookup_turn or _user_wants_files(user_text) or user_message_needs_mac_tools(user_text):
        page_claimed = _claim_present(text, _PAGE_CLAIM)
        found_claimed = _claim_present(text, _LOOKUP_CLAIM) or _bare_done(text)
        if page_claimed and lookup_ok and not page_ok and not _honest(text, "lookup"):
            corrections.append(("lookup", MSG_PAGE, "no_page_text"))
        elif (found_claimed or page_claimed) and not lookup_ok and not _honest(text, "lookup"):
            if web_lookup_turn:
                msg = MSG_WEB
            elif _user_wants_files(user_text):
                msg = MSG_FILES
            else:
                msg = MSG_LOOKUP
            corrections.append(("lookup", msg, "no_successful_lookup"))
        elif (
            lookup_failed
            and not lookup_ok
            and not _honest(text, "lookup")
            and web_lookup_turn
        ):
            corrections.append(("lookup", MSG_WEB, "lookup_failed"))
        elif (
            lookup_failed
            and not lookup_ok
            and not _honest(text, "lookup")
            and _user_wants_files(user_text)
        ):
            corrections.append(("lookup", MSG_FILES, "lookup_failed"))

    # One plain sentence. Send and delete-class claims outrank a lookup narration.
    if corrections:
        order = {
            "send": 0,
            "list": 0,
            "list_read": 0,
            "delete": 0,
            "reminder_complete": 0,
            "reminder_update": 0,
            "reminder": 1,
            "calendar": 2,
            "save": 3,
            "lookup": 4,
        }
        kind, reply, cause = min(corrections, key=lambda item: order[item[0]])
        _log_correction([kind], cause, tool_results)
    if verified_preference_turn:
        unavailable = dict.fromkeys(
            message for clause in preference_followup_clauses(user_text)
            if (message := stub_capability_template(clause, tool_results=tool_results)) is not None
        )
        if unavailable:
            key, value = saves[-1]
            if not reply_claims_save(reply) or value.lower() not in reply.lower():
                confirmation = format_preference_saved_reply(key, value)
                reply = f"{confirmation}\n\n{reply}" if corrections else confirmation
            feedback = [message for message in unavailable if message not in reply]
            reply = "\n\n".join([reply.rstrip(), *feedback])
    return reply


def honest_executor_reply(reply: str) -> str:
    """User-facing approval result: stub adapter text is not a completed send."""
    low = (reply or "").lower()
    if "[stub]" not in low and "(stub" not in low:
        return reply
    if "email" in low and "sent" in low:
        logger.info(
            "action_verify corrected kinds=send cause=stub_adapter tools=send_email:skipped"
        )
        return MSG_STUB_EMAIL
    if "calendar" in low:
        logger.info(
            "action_verify corrected kinds=calendar cause=stub_adapter "
            "tools=create_event:skipped"
        )
        return MSG_STUB_CALENDAR_WRITE
    if "reminder" in low:
        logger.info(
            "action_verify corrected kinds=reminder cause=stub_adapter tools=add_reminder:skipped"
        )
        return MSG_STUB_REMINDER
    return reply
