"""Constrained outbound send payload (recipient, channel, text)."""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

SendChannel = Literal["email", "telegram_contact", "imessage"]

_VALID_CHANNELS = frozenset({"email", "telegram_contact", "imessage"})


@dataclass(frozen=True)
class SendRequest:
    recipient: str
    channel: SendChannel
    text: str
    subject: str | None = None


class SendValidationError(Exception):
    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _normalize_channel(raw: Any) -> SendChannel:
    value = str(raw or "").strip().lower().replace("-", "_")
    if value in _VALID_CHANNELS:
        return value  # type: ignore[return-value]
    raise SendValidationError(
        "I need a valid send channel (email or telegram_contact). I did not send anything."
    )


def parse_send_request(
    *,
    recipient: Any = "",
    channel: Any = "",
    text: Any = "",
    subject: Any = None,
    body: Any = None,
) -> SendRequest:
    """Validate tool arguments into a fixed schema."""
    who = str(recipient or "").strip()
    if not who:
        raise SendValidationError("I need a recipient before I can send anything.")
    message = str(text or body or "").strip()
    if not message:
        raise SendValidationError("I need the message text before I can send anything.")
    if len(message) > 8000:
        raise SendValidationError("That message is too long to send.")
    ch = _normalize_channel(channel)
    subj: str | None = None
    if subject is not None and str(subject).strip():
        subj = str(subject).strip()
        if len(subj) > 500:
            raise SendValidationError("That subject line is too long.")
    if ch == "email" and subj is None:
        subj = "(no subject)"
    return SendRequest(recipient=who, channel=ch, text=message, subject=subj)


def request_fingerprint(req: SendRequest) -> str:
    parts = [req.channel, req.recipient.lower(), req.text, req.subject or ""]
    return "|".join(parts)