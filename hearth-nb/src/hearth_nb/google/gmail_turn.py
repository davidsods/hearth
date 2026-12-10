"""Deterministic Gmail summary when Google is connected."""

from __future__ import annotations

import re

from hearth_nb.google.api import GmailMessage, list_gmail_recent
from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.mail.runtime import _SUMMARIZE

_IMPORTANCE = re.compile(r"\bimportant\b", re.I)


def user_message_requests_google_mail_summary(text: str) -> bool:
    if not _SUMMARIZE.search(text or ""):
        return False
    return True


def _score(msg: GmailMessage) -> int:
    score = 0
    blob = f"{msg.subject} {msg.snippet}".lower()
    if _IMPORTANCE.search(blob):
        score += 2
    if "urgent" in blob or "action required" in blob:
        score += 2
    if "invoice" in blob or "security alert" in blob:
        score += 1
    return score


def format_gmail_summary(messages: tuple[GmailMessage, ...]) -> str:
    if not messages:
        return "I did not find any recent Gmail messages in your inbox."
    ranked = sorted(messages, key=_score, reverse=True)
    picked = [m for m in ranked if _score(m) > 0] or ranked[:3]
    lines = [f"{len(picked)} recent Gmail message(s) that look worth a glance:"]
    for msg in picked:
        subject = sanitize_document_text(msg.subject) or "(no subject)"
        raw_sender = msg.sender.split("<", 1)[0].strip() or msg.sender
        sender = sanitize_document_text(raw_sender) or "unknown"
        lines.append(f"- From {sender}: {subject}")
        # Subjects only in the deterministic summary (bodies stay in tool payloads).
    return "\n".join(lines)


def handle_google_mail_turn(user_text: str) -> str | None:
    if not nb_google_connect_enabled():
        return None
    if not user_message_requests_google_mail_summary(user_text):
        return None
    result = list_gmail_recent(limit=12)
    if isinstance(result, str):
        return result
    return format_gmail_summary(result)