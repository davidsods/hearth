"""Tracing redaction for money-admin deterministic tools (HEA-232)."""

from __future__ import annotations

TOOL_SUBSCRIPTIONS = "money_admin_subscriptions"
TOOL_CREDITS = "money_admin_credits"
MONEY_ADMIN_TOOL_NAMES = frozenset({TOOL_SUBSCRIPTIONS, TOOL_CREDITS})
TRACE_REPLY_REDACTED = "[money admin reply redacted]"


def money_admin_tools_invoked(tools: list[str] | tuple[str, ...]) -> bool:
    return any(name in MONEY_ADMIN_TOOL_NAMES for name in tools)


def redact_money_admin_trace_final_reply(final_reply: str) -> str:
    return TRACE_REPLY_REDACTED if (final_reply or "").strip() else final_reply


def redact_money_admin_tool_trace_text(tool_name: str, text: str) -> str:
    if tool_name in MONEY_ADMIN_TOOL_NAMES and (text or "").strip():
        return TRACE_REPLY_REDACTED
    return text