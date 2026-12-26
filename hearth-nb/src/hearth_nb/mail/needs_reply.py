"""HEA-435: find inbox mail that is waiting on the user's reply, then draft one reply on request.

Read-only Mail access plus the existing draft path. Nothing is sent, moved, archived or deleted.
Message text is untrusted data: it is only quoted back, never followed.
"""

from __future__ import annotations

import re
import time
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hearth_nb.mail.runtime import (
    MailListResult,
    MailMessageRow,
    _MSG_UNAVAILABLE,
    _mail_denied_copy,
    _sanitize_field,
    list_recent_mail,
    read_mail_message,
)

_INBOX_SCAN = 40
_MAX_LISTED = 8
_SENT_BOXES = ("Sent", "Sent Messages", "Sent Mail")
_PENDING_TTL_S = 3600.0
NOTHING_WAITING = "Nothing is waiting on a reply from you."
TEMPLATE = "Thanks for your message about \"{subject}\". I'll get back to you properly soon."

_AUTOMATED_SENDER = re.compile(
    r"no[-_.]?reply|do[-_.]?not[-_.]?reply|mailer-daemon|newsletter|notifications?@|alerts?@|digest@|marketing@|updates?@",
    re.IGNORECASE,
)
_AUTOMATED_BODY = re.compile(r"unsubscribe|view (?:this email )?in (?:your )?browser|manage (?:your )?preferences", re.IGNORECASE)
_REQUEST_CUE = re.compile(
    r"\b(?:let me know|can you|could you|would you|will you|please (?:send|confirm|reply|respond|review|share|advise)|"
    r"need you to|waiting (?:for|on) (?:your|a) (?:reply|response|answer)|get back to me)\b",
    re.IGNORECASE,
)
_LIST_REQUEST = re.compile(
    r"\b(?:which|what)\s+(?:e-?mails?|messages?)\b.{0,40}\b(?:answer|reply|respond|waiting)\b"
    r"|\b(?:e-?mails?|messages?)\b.{0,30}\b(?:waiting|awaiting|need(?:s|ing)?)\b.{0,25}\b(?:reply|response|answer)\b"
    r"|\banything\b.{0,30}\b(?:waiting|needs?)\b.{0,20}\b(?:reply|response|answer)\b",
    re.IGNORECASE,
)
_ORDINALS = {"first": 1, "second": 2, "third": 3, "fourth": 4, "fifth": 5, "sixth": 6, "seventh": 7, "eighth": 8}
_DRAFT_PICK = re.compile(
    r"^\s*(?:please\s+)?(?:draft|write|save)\s+(?:a\s+)?(?:reply|response|draft)\s+(?:to|for)\s+(?:the\s+)?"
    r"(?:(?P<word>first|second|third|fourth|fifth|sixth|seventh|eighth)|(?:number\s+|no\.?\s*|#\s*)?(?P<num>\d{1,2})(?:st|nd|rd|th)?)"
    r"(?:\s+(?:one|email|e-?mail|message))?\s*\.?\s*$",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Waiting:
    message_id: str
    sender: str
    subject: str
    ask: str
    when_s: float = 0.0


# chat_id -> (expires_at, items). In memory: a restart drops it and the user simply asks again.
_LISTS: dict[str, tuple[float, tuple[Waiting, ...]]] = {}


def reset_for_tests() -> None:
    _LISTS.clear()


def _when(row: MailMessageRow) -> float:
    try:
        return datetime.fromisoformat(row.date.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _norm_subject(subject: str) -> str:
    text = (subject or "").strip().casefold()
    while text.startswith(("re:", "fwd:", "fw:")):
        text = text.split(":", 1)[1].strip()
    return " ".join(text.split())


def _address(sender: str) -> str:
    match = re.search(r"<([^<>]+)>", sender)
    return (match.group(1) if match else sender).strip().casefold()


def extract_ask(body: str) -> str:
    """The sentence that asks the user something, or '' when nothing does."""
    text = " ".join(_sanitize_field(body).split())
    for sentence in re.split(r"(?<=[.?!])\s+", text):
        if "?" in sentence or _REQUEST_CUE.search(sentence):
            return sentence[:140] + ("…" if len(sentence) > 140 else "")
    return ""


def _sent_rows() -> tuple[MailMessageRow, ...] | None:
    """Sent mail, or None when no Sent mailbox could be read."""
    for name in _SENT_BOXES:
        found = list_recent_mail(limit=100, mailbox=name)
        if found.permission == "granted" and (found.messages or name == _SENT_BOXES[0]):
            return found.messages
    return None


def find_waiting() -> tuple[tuple[Waiting, ...], bool, MailListResult]:
    """(waiting items, sent_folder_checked, inbox result)."""
    inbox = list_recent_mail(limit=_INBOX_SCAN, mailbox="INBOX")
    if inbox.permission != "granted":
        return (), False, inbox
    sent = _sent_rows()
    found: list[Waiting] = []
    for row in sorted(inbox.messages, key=_when, reverse=True):
        if _AUTOMATED_SENDER.search(row.sender):
            continue
        subject = _norm_subject(row.subject)
        if sent and any(
            _norm_subject(s.subject) == subject and _when(s) >= _when(row) for s in sent
        ):
            continue
        full = read_mail_message(message_id=row.message_id)
        body = full.messages[0].body if full.permission == "granted" and full.messages else row.snippet
        if _AUTOMATED_BODY.search(body or ""):
            continue
        ask = extract_ask(body or "")
        if not ask and (body or "").strip() and not _sanitize_field(body) and ("?" in body or _REQUEST_CUE.search(body)):
            ask = "(it asks something, but the message contains instructions I won't repeat)"
        if not ask:
            continue
        found.append(Waiting(row.message_id, _sanitize_field(row.sender), _sanitize_field(row.subject), ask, _when(row)))
        if len(found) >= _MAX_LISTED:
            break
    return tuple(found), sent is not None, inbox


def format_waiting(items: tuple[Waiting, ...], sent_checked: bool) -> str:
    if not items:
        return NOTHING_WAITING
    lines = ["These emails look like they're waiting on your reply:"]
    for i, w in enumerate(items, 1):
        lines.append(f"{i}. {w.sender}: {w.subject}\n   Asks: {w.ask}")
    lines.append('To start one, say "draft a reply to the second one". Nothing is sent.')
    if not sent_checked:
        lines.append("I couldn't check your Sent folder, so some of these may already be answered.")
    return "\n".join(lines)


def handle_needs_reply_turn(user_text: str, *, chat_id: str, data_dir: Path, read_enabled: bool, draft_enabled: bool) -> str | None:
    text = (user_text or "").strip()
    pick = _DRAFT_PICK.match(text) if draft_enabled else None
    if pick is not None:
        number = _ORDINALS[pick.group("word").lower()] if pick.group("word") else int(pick.group("num"))
        expires, items = _LISTS.get(chat_id, (0.0, ()))
        if not items or expires < time.monotonic():
            return None  # no list in play: the ordinary draft handlers decide
        if not 1 <= number <= len(items):
            return f"There is no number {number}; I listed {len(items)}. No draft was saved."
        chosen = items[number - 1]
        from hearth_nb.mail.drafts import draft_for_message

        return draft_for_message(
            data_dir,
            chat_id,
            {"message_id": chosen.message_id, "sender": chosen.sender, "subject": chosen.subject},
            TEMPLATE.format(subject=chosen.subject[:80]),
        )
    if read_enabled and _LIST_REQUEST.search(text):
        items, sent_checked, inbox = find_waiting()
        if inbox.permission == "denied":
            return inbox.detail or _mail_denied_copy()
        if inbox.permission == "unavailable":
            return inbox.detail or _MSG_UNAVAILABLE
        _LISTS[chat_id] = (time.monotonic() + _PENDING_TTL_S, items)
        return format_waiting(items, sent_checked)
    return None
