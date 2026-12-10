"""Tracing redaction for spending-totals deterministic tools (HEA-257)."""

from __future__ import annotations

TOOL_SPENDING_TOTALS = "spending_totals"
SPENDING_TOTALS_TOOL_NAMES = frozenset({TOOL_SPENDING_TOTALS})
TRACE_REPLY_REDACTED = "[spending totals reply redacted]"


def spending_totals_tools_invoked(tools: list[str] | tuple[str, ...]) -> bool:
    return any(name in SPENDING_TOTALS_TOOL_NAMES for name in tools)


def redact_spending_totals_trace_final_reply(final_reply: str) -> str:
    return TRACE_REPLY_REDACTED if (final_reply or "").strip() else final_reply


def redact_spending_totals_tool_trace_text(tool_name: str, text: str) -> str:
    if tool_name in SPENDING_TOTALS_TOOL_NAMES and (text or "").strip():
        return TRACE_REPLY_REDACTED
    return text