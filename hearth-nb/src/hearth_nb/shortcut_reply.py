"""Deterministic user-visible replies for Apple Shortcuts list turns (HEA-86)."""

from __future__ import annotations

import re
from typing import Sequence

from hearth_nb.action_verify import ToolResultRecord, _NEG_PREFIX
from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

_SHORTCUT_LIST_CUES = (
    "list",
    "what shortcuts",
    "which shortcuts",
    "show",
    "do i have",
    "available",
)


def user_message_requests_shortcut_list(text: str) -> bool:
    """True when the user asked to enumerate shortcuts, not run one."""
    lowered = (text or "").strip().lower()
    if "shortcut" not in lowered:
        return False
    if re.search(r"\brun\b", lowered) and "list" not in lowered:
        return False
    return any(cue in lowered for cue in _SHORTCUT_LIST_CUES)


def format_list_shortcuts_reply(tool_content: str) -> str:
    """Turn ``list_shortcuts`` tool body into the Telegram-visible list."""
    body = (tool_content or "").strip()
    if not body:
        return "No shortcuts found."
    if _NEG_PREFIX.match(body) or body.startswith("Apple Shortcuts are disabled"):
        return body
    if body == "No shortcuts found.":
        return body
    names = [line.strip() for line in body.splitlines() if line.strip()]
    if not names:
        return body
    lines = ["Here are your shortcuts:"]
    lines.extend(f"• {name}" for name in names)
    return "\n".join(lines)


def finalize_shortcut_turn_reply_if_enabled(
    user_text: str,
    reply: str,
    *,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    if not nb_shortcuts_enabled():
        return reply
    if not user_message_requests_shortcut_list(user_text):
        return reply
    list_recs = [
        rec
        for rec in tool_results
        if rec.name == "list_shortcuts" and rec.status in {"ok", "success"}
    ]
    if not list_recs:
        return reply
    return format_list_shortcuts_reply(list_recs[-1].content)