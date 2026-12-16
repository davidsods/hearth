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
_SEND_DRAFT = re.compile(
    r"send\s+(?:that|the|this)\s+(?:reply|draft)(?:\s+now)?(?:,?\s+please)?[.!?]*",
    re.IGNORECASE,
)


def user_message_requests_draft_send(text: str) -> bool:
    from hearth_nb.mail.flags import nb_mail_draft_enabled
    from hearth_nb.send.flags import nb_send_enabled

    return bool(_SEND_DRAFT.fullmatch(text.strip()) and nb_send_enabled() and nb_mail_draft_enabled())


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


def parse_send_edit_phrase(text: str) -> str | None:
    """Extract a new outbound body after the user edits a send draft (no model)."""
    stripped = text.strip()
    if not stripped:
        return None
    patterns = (
        re.compile(r"^\s*change\s+it\s+to\s*:\s*(.+)\s*$", re.IGNORECASE | re.DOTALL),
        re.compile(r"^\s*make\s+it\s+say\s*:\s*(.+)\s*$", re.IGNORECASE | re.DOTALL),
        re.compile(r"^\s*make\s+it\s+say\s+(.+)\s*$", re.IGNORECASE | re.DOTALL),
        re.compile(r"^\s*edit\s*:\s*(.+)\s*$", re.IGNORECASE | re.DOTALL),
    )
    for pattern in patterns:
        m = pattern.match(stripped)
        if m:
            body = m.group(1).strip()
            return body if body else None
    return None


def user_message_is_nb_outbound_send_request(text: str) -> bool:
    """True when HEA-53 send should handle this text instead of Mail stubs."""
    from hearth_nb.send.flags import nb_send_enabled
    from hearth_nb.tools.catalog import tool_name_offered_to_model

    if not nb_send_enabled() or not tool_name_offered_to_model("send_outbound_message"):
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if parse_user_send_phrase(stripped) is not None:
        return True
    return user_message_requests_nb_send(stripped)


def user_message_requests_nb_send(text: str) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    low = stripped.lower()
    if _TEXT_SAM.match(stripped):
        return True
    if _EMAIL_THAT.match(stripped):
        return True
    if _SEND_TO.match(stripped) or user_message_requests_draft_send(stripped):
        return True
    if "send a message" in low or "send message" in low:
        return True
    if low.startswith("email ") and " that " in low:
        return True
    return low.startswith("text ") and " that " in low