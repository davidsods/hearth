"""Detect harness echo instructions vs outbound-send phrasing (HEA-117).

Stdlib ``re`` only; template-studio (MIT) does not classify user intent.
"""

from __future__ import annotations

import re

_EXACT_REPLY = re.compile(
    r"^\s*reply\s+with\s+exactly\s*:\s*(.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)

_IN_CHAT_REPLY_PREFIXES = (
    "reply with",
    "reply exactly",
    "respond with",
    "say",
)


def user_message_is_in_chat_reply_instruction(text: str) -> bool:
    """True when the user wants text back in this chat, not an outbound send."""
    stripped = (text or "").strip()
    if not stripped:
        return False
    if _EXACT_REPLY.match(stripped):
        return True
    low = stripped.lower()
    return any(low.startswith(prefix) for prefix in _IN_CHAT_REPLY_PREFIXES)


def user_message_exact_reply_payload(text: str) -> str | None:
    """Payload for a ``Reply with exactly:`` turn (case and punctuation preserved)."""
    match = _EXACT_REPLY.match((text or "").strip())
    if not match:
        return None
    return match.group(1)