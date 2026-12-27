"""Deterministic actions available after reviewing a lookup-restricted voice note."""

from __future__ import annotations

import re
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
# Create and cancel parsers keep trailing words as part of the reminder text.
_TRAILING_QUALIFIER = re.compile(
    r"(?:^|\s)(?:(?:only\s+)?(?:on|onto)\s+(?:this|my)\s+(?:mac|macbook|device|computer|machine|laptop)"
    r"|locally|offline|local\s+only|stay\s+local|keep\s+(?:it|this|everything)\s+local)\s*[.!?]*\s*$",
    re.IGNORECASE,
)


def _local_handler(text: str) -> Handler | None:
    if parse_simple_list_add(text) is not None:
        return ListAddHandler()
    if parse_simple_list_read(text) is not None:
        return ListReadHandler()
    if parse_list_reminder_request(text):
        return ReminderEarlyHandler() if _LIST_REMINDERS_ONLY.fullmatch(text) else None
    if (
        parse_cancel_reminder_request(text)
        or parse_create_reminder(text) or parse_create_reminder_missing_time(text)
    ):
        return None if _TRAILING_QUALIFIER.search(text) else ReminderEarlyHandler()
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
) -> str:
    from hearth_nb.app import build_config
    from hearth_nb.finalize_reply import finalize_turn_reply
    from hearth_nb.reminders.runtime import (
        ReminderTurnContext,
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
    prior = get_reminder_turn_context()
    set_reminder_turn_context(ReminderTurnContext(chat_id, text, source_message_id=source_message_id))
    try:
        outcome = await handler.handle(ctx)
        if outcome is None:
            return unavailable
        return finalize_turn_reply(text, outcome.reply, tool_results=state.tool_results)
    finally:
        set_reminder_turn_context(prior)
