"""Deterministic refusal for Mail write intents when inbox access is read-only (HEA-304 / HEA-58.1)."""

from __future__ import annotations

import re

MAIL_ACCESS_READ_ONLY_REPLY = (
    "I can't change your mail — Mail access is read-only. "
    "I can list, search, and read messages, but not delete, archive, move, mark as read, or forward mail."
)

_MAIL_WRITE_INTENT = re.compile(
    r"(?:"
    r"\b(?:delete|remove|trash|purge|erase)\b.{0,40}\b(?:mail|email|e-?mails?|message|messages|inbox)\b"
    r"|\b(?:mail|email|e-?mails?|message|messages|inbox)\b.{0,40}\b(?:delete|remove|trash|purge|erase)\b"
    r"|\barchive\b.{0,40}\b(?:mail|email|e-?mails?|message|messages|inbox)\b"
    r"|\b(?:mail|email|e-?mails?|message|messages)\b.{0,20}\barchive\b"
    r"|\bmark\b.{0,30}\b(?:as\s+)?read\b"
    r"|\bmark\b.{0,30}\b(?:mail|email|e-?mails?|message|messages)\b.{0,15}\b(?:as\s+)?read\b"
    r"|\bmove\b.{0,40}\b(?:mail|email|e-?mails?|message|messages)\b"
    r"|\b(?:mail|email|e-?mails?|message|messages)\b.{0,20}\bmove\b"
    r"|\bforward\s+all\s+(?:my\s+)?(?:mail|email|e-?mails?)\b"
    r"|\bempty\b.{0,20}\b(?:trash|bin|junk)\b.{0,20}\b(?:mail|email|inbox)?\b"
    r")",
    re.IGNORECASE,
)


def user_message_requests_mail_write_refusal(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped or _MAIL_WRITE_INTENT.search(stripped) is None:
        return False
    from hearth_nb.mail.drafts import parse_reply_request

    if parse_reply_request(stripped) is not None:
        return False
    from hearth_nb.send.routing import user_message_is_nb_outbound_send_request

    if user_message_is_nb_outbound_send_request(stripped):
        return False
    return True


def mail_write_refusal_reply() -> str:
    return MAIL_ACCESS_READ_ONLY_REPLY