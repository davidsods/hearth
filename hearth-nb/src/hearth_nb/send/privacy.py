"""Hash identifiers for logs — never log bodies or raw addresses."""

from __future__ import annotations

import hashlib
from typing import Any

from hearth_nb.send.trace_match import (
    SEND_TRACE_MATCH_EVENT,
    SEND_TRACE_USER_MESSAGE,
    send_trace_match,
)
SEND_TRACE_REPLY = "[send approval prompt redacted]"
SEND_TOOL_TRACE_ARGS = "[send tool arguments redacted]"
SEND_TOOL_TRACE_RESULT = "[send tool result redacted]"


def hash_recipient(value: str) -> str:
    digest = hashlib.sha256(value.strip().lower().encode("utf-8")).hexdigest()
    return digest[:16]


def redact_send_trace_user_message(user_message: str, *, is_send_turn: bool) -> str:
    return SEND_TRACE_USER_MESSAGE if is_send_turn else user_message


def redact_send_trace_final_reply(final_reply: str, *, is_send_turn: bool) -> str:
    return SEND_TRACE_REPLY if is_send_turn else final_reply


def redact_send_tool_trace_value(tool_name: str, value: Any) -> Any:
    if str(tool_name) != "send_outbound_message":
        return value
    if isinstance(value, str):
        return SEND_TOOL_TRACE_ARGS if "recipient" in value or "channel" in value else SEND_TOOL_TRACE_RESULT
    return SEND_TOOL_TRACE_ARGS


def redact_send_tool_trace_text(tool_name: str, text: str) -> str:
    if str(tool_name) != "send_outbound_message":
        return text
    return SEND_TOOL_TRACE_ARGS


def send_privacy_redaction_needed(
    *,
    tools_invoked: list[str] | tuple[str, ...],
    send_approval_in_turn: bool = False,
) -> bool:
    from hearth_nb.send.flags import nb_send_enabled

    if not nb_send_enabled():
        return False
    if "send_outbound_message" in tools_invoked:
        return True
    return send_approval_in_turn


def user_message_contains_outbound_send_phrase(text: str) -> bool:
    """True when user text embeds a parseable HEA-53 outbound send phrase."""
    from hearth_nb.send.routing import parse_user_send_phrase

    return parse_user_send_phrase(text.strip()) is not None


def outbound_send_user_storage_redaction_enabled(user_text: str) -> bool:
    """Redact stored user lines for misrouted sends only while HEA-53 send is enabled."""
    from hearth_nb.send.flags import nb_send_enabled

    return nb_send_enabled() and user_message_contains_outbound_send_phrase(user_text)


def trace_user_message_for_privacy(user_text: str) -> str:
    """Stored turns.user_message value: redact outbound send phrases on stub routes when send is on."""
    if outbound_send_user_storage_redaction_enabled(user_text):
        return SEND_TRACE_USER_MESSAGE
    return user_text


def should_redact_send_approval_chat_message(
    user_text: str,
    *,
    pending_send: bool = False,
) -> bool:
    """True for yes/no/edit lines on a pending send draft (not ordinary chat)."""
    from hearth_nb.approvals import parse_confirmation
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.send.routing import parse_send_edit_phrase

    is_confirm = parse_confirmation(user_text) is not None
    is_edit = parse_send_edit_phrase(user_text) is not None
    if not is_confirm and not is_edit:
        return False
    if pending_send:
        return True
    return nb_send_enabled()


def mark_send_trace_user_message_redacted(
    turn: Any, *, original_message: str | None = None
) -> None:
    """Persist redacted user line on the open turn (SQLite turns.user_message)."""
    if turn is None or not getattr(turn, "enabled", False):
        return
    message = turn.user_message if original_message is None else original_message
    turn.user_message = SEND_TRACE_USER_MESSAGE
    from hearth_nb import tracing

    tracing.update_turn(user_message=SEND_TRACE_USER_MESSAGE)
    if turn.channel == "telegram" and message != SEND_TRACE_USER_MESSAGE:
        digest = send_trace_match(turn.runtime.db_path, turn.trace_id, message, create=True)
        if digest is not None:
            turn.event(SEND_TRACE_MATCH_EVENT, digest=digest)
