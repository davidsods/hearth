"""Deterministic actions available after reviewing a lookup-restricted voice note."""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING

from hearth_nb.explicit_web_search import web_lookup_restricted
from hearth_nb.reply_sanitize import fold_typographic_apostrophes
from hearth_nb.turn.handlers.list_add import ListAddHandler, parse_simple_list_add
from hearth_nb.turn.handlers.list_read import ListReadHandler, parse_simple_list_read
from hearth_nb.turn.handlers.reminder_early import (
    ReminderEarlyHandler,
    parse_cancel_reminder_request,
    parse_create_reminder,
    parse_create_reminder_missing_time,
    parse_list_reminder_request,
)

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.turn.protocol import Handler

_NO_WEB = r"(?:the (?:web|internet)|online)"
_WITHOUT_WEB = rf"without (?:searching|using|checking|browsing) {_NO_WEB}"
_VETO = rf"(?:don't|do not|never) (?:(?:search|use|check|browse) {_NO_WEB}|look (?:it|that|this) up)"
_PREFIX = re.compile(rf"^(?:please )?(?:{_VETO}|{_WITHOUT_WEB})\s*[.!?;,]\s*(?:just\s+)?", re.I)
_SUFFIX = re.compile(
    rf"(?:\s*[.!?;,]\s*(?:but\s+)?|\s+but\s+)(?:{_VETO})[.!?]*$"
    rf"|\s+{_WITHOUT_WEB}[.!?]*$",
    re.I,
)


# The shared reminder-list parser accepts any trailing text, so the restricted
# voice path requires the whole command and nothing after it.
_LIST_REMINDERS_ONLY = re.compile(
    r"^\s*(?:what\s+reminders\s+do\s+i\s+have|"
    r"what(?:'s|s|\s+are)\s+(?:on\s+)?my\s+reminders|"
    r"(?:please\s+)?(?:list|show)(?:\s+me)?\s+(?:my\s+)?reminders)\s*[.!?]*\s*$",
    re.IGNORECASE,
)
# Telegram delivers the reply and the reminder, so "only on this Mac" can't be honored
# wherever it is said. The reminder parsers would keep it as part of the task.
_DEVICE_ONLY = re.compile(
    r"\b(?:locally|offline|local\s+only"
    r"|(?:stay|keep|kept|store|stored|save|saved)\s+(?:\w+\s+){0,2}?local"
    r"|this\s+(?:mac|imac|laptop|computer|device|machine|desktop)\w*"
    r"|(?:on|onto|to|in|inside|within)\s+(?:my|the|your|that)\s+(?:own\s+|local\s+|home\s+|work\s+)?"
    r"(?:mac|imac|laptop|computer|device|machine|desktop)\w*)\b",
    re.IGNORECASE,
)
# A condition or exception inside the task would be saved as text instead of being followed.
_CONDITION = re.compile(
    r"\b(?:only|just|but|except|unless|if|without|never|not|cannot|no|instead|rather)\b|n't\b", re.IGNORECASE,
)
# The one form of time that the reminder parser sets exactly as spoken: a whole hour, 0 to 23.
_WHEN = r"at\s+(?:[01]?\d|2[0-3])"
_CREATE_ONLY = re.compile(
    rf"\s*(?:please\s+)?remind\s+me\s+(?:{_WHEN}\s+(?:to|about)\s+(?:the\s+)?(?P<after>.+?)"
    rf"|to\s+(?P<before>.+?)\s+{_WHEN})\s*[.!?]*\s*",
    re.IGNORECASE,
)
_ANY_TIME = re.compile(
    r"\d|\b(?:today|tonight|tomorrow|noon|midnight|morning|afternoon|evening|o'clock|minutes?|hours?|days?|weeks?|months?"
    r"|(?:mon|tues|wednes|thurs|fri|satur|sun)days?)\b",
    re.IGNORECASE,
)


def _supported_create(text: str) -> bool:
    """True when the whole command is one task and one time, and nothing in it would be dropped."""
    task = parse_create_reminder(text)
    if task is None:
        # No time was given. The handler only asks for one, so nothing is saved.
        return _ANY_TIME.search(text) is None and parse_create_reminder_missing_time(text) is not None
    match = _CREATE_ONLY.fullmatch(text)
    return match is not None and (match["after"] or match["before"]).strip(" .") == task and not _ANY_TIME.search(task)


def _local_handler(text: str) -> Handler | None:
    if _DEVICE_ONLY.search(text):
        return None
    if parse_simple_list_add(text) is not None:
        return ListAddHandler()
    if parse_simple_list_read(text) is not None:
        return ListReadHandler()
    if parse_list_reminder_request(text):
        return ReminderEarlyHandler() if _LIST_REMINDERS_ONLY.fullmatch(text) else None
    if _CONDITION.search(text):
        return None
    if parse_cancel_reminder_request(text) or _supported_create(text):
        return ReminderEarlyHandler()
    return None


def restricted_action_text(text: str) -> str | None:
    """Extract one supported action when only public lookup is restricted."""
    folded = fold_typographic_apostrophes(text)
    start = match.end() if (match := _PREFIX.match(folded)) else 0
    end = match.start() if (match := _SUFFIX.search(folded, start)) else len(text)
    action = text[start:end].strip()
    # Strip only lookup vetoes: Telegram delivery can't honor device-local restrictions.
    if (not start and end == len(text)) or web_lookup_restricted(action):
        return None
    if re.search(r"[.!?;\n]\s*\S", action) or _local_handler(action) is None:
        return None
    return action


async def run_local_voice_action(
    text: str,
    *,
    settings: HearthSettings,
    gate: ApprovalGate,
    chat_id: str,
    user_id: str,
    source_message_id: str | None,
    state: TurnIntegrityState,
    deliver: Callable[[str, str], Awaitable[None]],
) -> str:
    from hearth_nb.app import build_config
    from hearth_nb.finalize_reply import finalize_turn_reply
    from hearth_nb.reminders.runtime import (
        ReminderTurnContext,
        ensure_reminder_timers,
        get_reminder_turn_context,
        set_reminder_turn_context,
    )
    from hearth_nb.tools.registry import build_tool_registry
    from hearth_nb.tools.reminders import reminder_tools
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn_policy import TurnRoute

    if gate.has_pending(chat_id):
        return "Finish the pending action approval before confirming this voice request."
    handler = _local_handler(text)
    unavailable = "I couldn't complete that request locally."
    if handler is None:
        return unavailable
    tools = (
        [tool for tool in reminder_tools() if tool.name == "cancel_reminder"]
        if parse_cancel_reminder_request(text) else []
    )
    ctx = TurnContext(
        user_text=text, settings=settings, config=build_config(settings), chat_id=chat_id,
        trace_channel="telegram", history=None, turn_route=TurnRoute(tool_profile="none"), provider=None,
        registry=build_tool_registry(tools, gate=gate, chat_id=chat_id),
        approval_gate=gate, state=state, prior_messages=None, channel_deliveries=None, system_prompt=None,
        model_user_text=None, doc_view=None, file_context=None, source_message_id=source_message_id,
        reply_target_text=None, user_id=user_id,
    )
    if not handler.match(ctx):
        return unavailable
    if parse_create_reminder(text) is not None:
        # Never confirm a reminder that nothing would deliver.
        await ensure_reminder_timers(settings, deliver)
    prior = get_reminder_turn_context()
    set_reminder_turn_context(ReminderTurnContext(chat_id, text, source_message_id=source_message_id))
    try:
        outcome = await handler.handle(ctx)
        if outcome is None:
            return unavailable
        return finalize_turn_reply(text, outcome.reply, tool_results=state.tool_results)
    finally:
        set_reminder_turn_context(prior)
