"""Deterministic approval copy from gated tool args (HEA-224 / HEA-86)."""

from __future__ import annotations

import json
from typing import Any

_PAYLOAD_META_KEYS = frozenset({
    "impact",
    "summary",
    "_hearth_chat_id",
    "action_id",
    "supersedes_action_id",
    "confirm_shown",
    "confirm_prompt",
    "_hearth_shortcut_approved",
})

# Long shortcut input is still passed through in full. The confirm shows a
# prefix plus an explicit omitted-character count so the cut is visible.
CONFIRM_INPUT_MAX_CHARS = 400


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


def shortcut_cli_input_text(value: Any) -> str:
    """Text the ``shortcuts`` CLI will receive. Empty means no input is passed."""
    if value is None:
        return ""
    return str(value).strip()


def render_shortcut_input_for_confirm(value: Any) -> str | None:
    """Exact input for the confirm line, or a visible truncation of a long value."""
    text = shortcut_cli_input_text(value)
    if not text:
        return None
    if len(text) <= CONFIRM_INPUT_MAX_CHARS:
        return repr(text)
    omitted = len(text) - CONFIRM_INPUT_MAX_CHARS
    preview = text[:CONFIRM_INPUT_MAX_CHARS]
    return f"{preview!r} [truncated, {omitted} characters not shown]"


def approval_summary_for_gated_tool(tool_name: str, kwargs: dict[str, Any]) -> str:
    """Build approval summary from tool call args only — never model ``summary`` text."""
    if tool_name == "run_shortcut":
        name = str(kwargs.get("name") or "").strip()
        rendered = render_shortcut_input_for_confirm(kwargs.get("input_text"))
        if name and rendered is not None:
            return f"Run Apple Shortcut {name!r} with input {rendered}"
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