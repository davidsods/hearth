"""Deterministic refusal for Mail write intents when inbox access is read-only (HEA-304 / HEA-58.1)."""

from __future__ import annotations

import re

MAIL_ACCESS_READ_ONLY_REPLY = (
    "I can't change your mail — Mail access is read-only. "
    "I can list, search, and read messages, but not delete, archive, move, mark as read, or forward mail."
)

_MAIL = r"(?:mail|email|e-?mails?|inbox)"

_EXPLAIN_TURN = re.compile(
    r"^\s*(?:why|what|how|when|where|who|"
    r"does|do|did|is|are|was|were|"
    r"mean|meaning|explain)\b",
    re.IGNORECASE,
)

_MAIL_DIRECTED_REQUEST = re.compile(
    r"(?:"
    r"^\s*(?:please\s+)?(?:(?:can|could|would)\s+you\s+)"
    r"|^\s*please\s+"
    r"|^\s*(?:delete|remove|trash|move|archive|erase|purge|empty|mark|forward)\b"
    r"|(?:^|\b)(?:my|this|that|these|those|the|all|every)\s+(?:\w+\s+){0,3}"
    rf"{_MAIL}\b"
    r")",
    re.IGNORECASE,
)

_MAIL_WRITE_INTENT = re.compile(
    r"(?:"
    rf"\b(?:delete|remove|trash|purge|erase)\b.{{0,22}}\b{_MAIL}\b"
    rf"|\b{_MAIL}\b.{{0,22}}\b(?:delete|remove|trash|purge|erase)\b"
    rf"|\barchive\b.{{0,22}}\b{_MAIL}\b"
    rf"|\b{_MAIL}\b.{{0,15}}\barchive\b"
    rf"|\bmark\b.{{0,30}}\b{_MAIL}\b.{{0,15}}\b(?:as\s+)?(?:un)?read\b"
    rf"|\bmark\b.{{0,15}}\b(?:as\s+)?(?:un)?read\b.{{0,30}}\b{_MAIL}\b"
    rf"|\bmove\b.{{0,22}}\b{_MAIL}\b"
    rf"|\b{_MAIL}\b.{{0,15}}\bmove\b"
    rf"|\bforward\s+all\s+(?:my\s+)?(?:mail|email|e-?mails?)\b"
    rf"|\bforward\b.{{0,22}}\b(?:this|that|the|my)\s+(?:mail|email|e-?mails?|message|messages)\b"
    rf"|\bforward\b.{{0,22}}\b(?:mail|email|e-?mails?|message|messages)\b.{{0,12}}\bto\b"
    rf"|\bempty\b.{{0,18}}\b(?:junk\s+mail|mail\s+trash|email\s+trash)\b"
    rf"|\bempty\b.{{0,18}}\b(?:trash|bin)\b.{{0,18}}\b(?:mail|email|inbox|junk\s+mail)\b"
    r")",
    re.IGNORECASE,
)


def user_message_requests_mail_write_refusal(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped or _EXPLAIN_TURN.match(stripped):
        return False
    if _MAIL_WRITE_INTENT.search(stripped) is None:
        return False
    if not _MAIL_DIRECTED_REQUEST.search(stripped):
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