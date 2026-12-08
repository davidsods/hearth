"""Deterministic routing patterns for outbound send turns."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from hearth_nb.send.schema import SendRequest

_TEXT_SAM = re.compile(
    r"^\s*text\s+(.+?)\s+that\s+(.+)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_EMAIL_THAT = re.compile(
    r"^\s*email\s+(.+?)\s+that\s+(.+)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_SEND_TO = re.compile(
    r"^\s*send\s+(?:an?\s+)?(?:email|message)\s+to\s+(.+?)[:\s]+(.+)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def parse_user_send_phrase(text: str) -> SendRequest | None:
    from hearth_nb.send.schema import (
        SendValidationError,
        parse_send_request,
    )

    stripped = text.strip()
    m = _TEXT_SAM.match(stripped)
    if m:
        try:
            return parse_send_request(
                recipient=m.group(1).strip(),
                channel="telegram_contact",
                text=m.group(2).strip(),
            )
        except SendValidationError:
            return None
    m = _EMAIL_THAT.match(stripped)
    if m:
        recipient = m.group(1).strip()
        try:
            return parse_send_request(
                recipient=recipient,
                channel="email",
                text=m.group(2).strip(),
            )
        except SendValidationError:
            return None
    m = _SEND_TO.match(stripped)
    if m:
        target = m.group(1).strip()
        body = m.group(2).strip()
        low = stripped.lower()
        channel = "email" if "email" in low else "telegram_contact"
        try:
            return parse_send_request(recipient=target, channel=channel, text=body)
        except SendValidationError:
            return None
    return None


def user_message_requests_nb_send(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    low = stripped.lower()
    if _TEXT_SAM.match(stripped):
        return True
    if _EMAIL_THAT.match(stripped):
        return True
    if _SEND_TO.match(stripped):
        return True
    if "send a message" in low or "send message" in low:
        return True
    if low.startswith("email ") and " that " in low:
        return True
    return low.startswith("text ") and " that " in low