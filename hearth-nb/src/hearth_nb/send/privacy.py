"""Hash identifiers for logs — never log bodies or raw addresses."""

from __future__ import annotations

import hashlib
from typing import Any

SEND_TRACE_USER_MESSAGE = "[send request redacted]"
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


def send_trace_redaction_active(
    *,
    tools_invoked: list[str] | tuple[str, ...],
    tools_offered: list[str] | tuple[str, ...] | frozenset[str],
) -> bool:
    if "send_outbound_message" in tools_invoked:
        return True
    return "send_outbound_message" in tools_offered