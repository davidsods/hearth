"""Deterministic approval copy from gated tool args (HEA-224 / HEA-86)."""

from __future__ import annotations

import json
from typing import Any

_PAYLOAD_META_KEYS = frozenset({"impact", "summary", "_hearth_chat_id"})


def _format_arg_value(value: Any) -> str:
    if isinstance(value, (dict, list)):
        return json.dumps(value, sort_keys=True, separators=(",", ":"))
    return str(value).strip()


def format_pending_tool_args(payload: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in sorted(payload):
        if key in _PAYLOAD_META_KEYS:
            continue
        val = payload[key]
        if val is None or val == "":
            continue
        parts.append(f"{key}={_format_arg_value(val)}")
    return ", ".join(parts)


def approval_summary_for_gated_tool(tool_name: str, kwargs: dict[str, Any]) -> str:
    """Build approval summary from tool call args only — never model ``summary`` text."""
    if tool_name == "run_shortcut":
        name = str(kwargs.get("name") or "").strip()
        if name:
            return f"Run Apple Shortcut {name!r}"
        return "Run Apple Shortcut"
    args_text = format_pending_tool_args(kwargs)
    if args_text:
        return f"Run {tool_name}: {args_text}"
    return f"Run {tool_name}"


def confirm_button_labels_for_tool(tool_name: str, payload: dict[str, Any]) -> tuple[str, str]:
    """Yes/No inline button labels (same arg source as the approval prompt)."""
    summary = approval_summary_for_gated_tool(tool_name, payload)
    return f"Yes — {summary}", "No — cancel"