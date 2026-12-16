"""``draft_reply``: save a Mail.app reply draft on a fixed code path (HEA-99).

The model is not involved: the words are the person's own, the thread is picked from
sender/subject matches, and nothing here can transmit mail. One draft per message:
asking again or "change it to ..." edits the draft already saved.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from datetime import datetime
from email.utils import parseaddr
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from hearth_nb.approvals import current_approval_user_id
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.mail.draft_jxa import SAVE_DRAFT_JXA, assert_draft_jxa_never_transmits
from hearth_nb.mail.jxa import SEARCH_MAIL_JXA
from hearth_nb.mail.runtime import (
    MailListResult,
    MailMessageRow,
    OsascriptMailBackend,
    _backend,
)
from hearth_nb.secret_redaction import redact_credentials

assert_draft_jxa_never_transmits()
logger = logging.getLogger(__name__)

DRAFT_TOOL_NAME = "draft_reply"
_IT_WINDOW_S = 15 * 60
_LOCK = threading.Lock()


class DraftReplyArgs(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    name: str = Field(min_length=1, max_length=80)
    subject: str = Field(default="", max_length=120)
    message: str = Field(min_length=1, max_length=2000)


_REPLY = re.compile(
    r"^\s*(?:(?:please|hey|ok|okay)[,\s]+)?(?:(?:can|could|would)\s+you\s+(?:please\s+)?)?"
    r"(?:(?:draft|write)\s+(?:a\s+)?(?:reply|response)\s+to|reply\s+to|respond\s+to|write\s+back\s+to)\s+"
    r"(?P<target>.+?)"
    r"(?:\s*:\s+|,?\s+(?:saying(?:\s+that)?|to\s+say(?:\s+that)?|that\s+says|"
    r"telling\s+(?:him|her|them)(?:\s+that)?|that)(?:\s*:)?\s+)"
    r"(?P<message>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_TARGET = re.compile(
    r"^(?:(?:the|that|this)\s+)?(?:(?:last|latest)\s+)?(?:(?:e-?mail|message)\s+from\s+)?"
    r"(?P<name>.+?)(?:['’]s\s+(?:last\s+|latest\s+)?(?:e-?mail|message|note))?"
    r"(?:\s+(?:about|re|regarding)\s+(?:the\s+)?(?P<subject>.+))?$",
    re.IGNORECASE,
)
_VAGUE = frozenset({"this", "that", "it", "him", "her", "them", "email", "message", "me", "all"})
_EDIT_IT = re.compile(
    r"^\s*(?:(?:actually|no|please)[,\s]+)?change\s+it\s+to(?:\s+say(?:ing)?)?\s*:?\s+(?P<message>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)
_EDIT_DRAFT = re.compile(
    r"^\s*(?:(?:actually|no|please)[,\s]+)?"
    r"(?:(?:change|edit|update)\s+the\s+(?:draft|reply)(?:\s+to(?:\s+say(?:ing)?)?)?|"
    r"make\s+the\s+(?:draft|reply)\s+say)\s*:?\s+(?P<message>.+?)\s*$",
    re.IGNORECASE | re.DOTALL,
)


def parse_reply_request(text: str) -> dict[str, str] | None:
    match = _REPLY.match(text or "")
    if not match:
        return None
    target = _TARGET.match(match.group("target").strip())
    if not target:
        return None
    name = target.group("name").strip()
    if name.lower() == "me":
        return None
    return {
        "name": name,
        "subject": (target.group("subject") or "").strip(),
        "message": match.group("message").strip().strip('"“”').strip(),
    }


def _clean(text: str, limit: int = 120) -> str:
    return " ".join((sanitize_document_text(text or "") or "").split())[:limit]


def _address(sender: str) -> str:
    match = re.search(r"<([^<>]+)>", sender)
    return (match.group(1) if match else sender).strip().lower()


def _reply_subject(subject: str) -> str:
    cleaned = _clean(subject)
    return cleaned if cleaned.lower().startswith("re:") else f"Re: {cleaned}"


def _compose(sender: str, message: str) -> str:
    display = _clean(sender.split("<", 1)[0]).strip(" \"'") if "<" in sender else ""
    if "," in display:  # "Chen, Sam"
        display = display.split(",", 1)[1].strip()
    first = display.split()[0] if display and "@" not in display else ""
    sentence = message[:1].upper() + message[1:]
    if sentence[-1] not in ".!?…":
        sentence += "."
    return f"Hi {first},\n\n{sentence}" if first else f"Hi,\n\n{sentence}"


def _run_jxa(script: str, payload: dict[str, Any]) -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"error": "unavailable"}
    try:
        proc = subprocess.run(
            ["osascript", "-l", "JavaScript", "-e", script, json.dumps(payload, ensure_ascii=False)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=45.0,
            shell=False,
        )
    except subprocess.TimeoutExpired:
        return {"error": "timeout"}
    except OSError:
        return {"error": "unavailable"}
    if proc.returncode != 0:
        err = (proc.stderr or "").lower()
        return {"error": "denied" if "-1743" in err or "not authorized" in err else "unavailable"}
    try:
        parsed = json.loads((proc.stdout or "").strip())
    except json.JSONDecodeError:
        return {"error": "unavailable"}
    return parsed if isinstance(parsed, dict) else {"error": "unavailable"}


def _search(name: str, subject: str) -> MailListResult:
    backend = _backend()
    terms = {"sender": name, "subject": subject, "query": "", "since_hours": 0, "limit": 100}
    if not isinstance(backend, OsascriptMailBackend):
        return backend.search(**terms)
    parsed = _run_jxa(SEARCH_MAIL_JXA, terms)
    if parsed.get("error"):
        return MailListResult((), "denied" if parsed["error"] == "denied" else "unavailable")
    rows = tuple(
        MailMessageRow(
            str(m.get("message_id") or ""),
            str(m.get("sender") or ""),
            str(m.get("subject") or ""),
            str(m.get("date") or ""),
        )
        for m in parsed.get("messages") or []
    )
    return MailListResult(rows, "granted")


def _save(message_id: str, draft_id: str | None, body: str) -> dict[str, Any]:
    payload = {"message_id": message_id, "draft_id": draft_id, "body": body}
    backend = _backend()
    if isinstance(backend, OsascriptMailBackend):
        result = _run_jxa(SAVE_DRAFT_JXA, payload)
    else:
        result = backend.save_draft(**payload)  # type: ignore[attr-defined]
    logger.info("mail tool=%s status=%s", DRAFT_TOOL_NAME, result.get("error") or "ok")
    return result


def _load(data_dir: Path) -> dict[str, Any]:
    # A fake Mail keeps its own ledger, so each eval/test mailbox starts clean.
    ledger = getattr(_backend(), "draft_ledger", None)
    if ledger is not None:
        return ledger
    try:
        return json.loads((Path(data_dir) / "mail_drafts.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _store(data_dir: Path, ledger: dict[str, Any]) -> None:
    if getattr(_backend(), "draft_ledger", None) is not None:
        return
    for chat in ledger.values():
        for draft in chat["drafts"].values():
            draft.pop("body", None)  # Scrub bodies from earlier ledger versions.
    path = Path(data_dir) / "mail_drafts.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.touch(mode=0o600)
    tmp.chmod(0o600)
    tmp.write_text(json.dumps(ledger), encoding="utf-8")
    os.replace(tmp, path)


@dataclass(frozen=True)
class ActiveDraft:
    recipient: str
    body: str
    subject: str


def active_draft_for_chat(chat_id: str, data_dir: Path) -> ActiveDraft | None:
    """Build an outbound request from the current draft after verifying its owner."""
    with _LOCK:
        chat = _load(data_dir).get(chat_id)
        if not chat or not chat.get("send_ready"):
            return None
        draft = chat["drafts"].get(chat["active"])
        if not draft or draft.get("owner_id") != current_approval_user_id(chat_id):
            return None
        _, recipient = parseaddr(draft["sender"])
        if "@" not in recipient or not draft["draft_id"]:
            return None
        backend = _backend()
        if isinstance(backend, OsascriptMailBackend):
            body = _run_jxa(SAVE_DRAFT_JXA, {"draft_id": draft["draft_id"]}).get("body")
        else:
            read = getattr(backend, "read_draft_body", None)
            body = read(draft["draft_id"]) if read is not None else None
        if not isinstance(body, str):
            return None
        body = "\n".join(body.splitlines()).strip()
        if not body or sanitize_document_text(body) != body or redact_credentials(body) != body:
            return None
        return ActiveDraft(recipient, body, _reply_subject(draft["subject"]))


_DENIED = (
    "Mail automation isn't allowed yet. Open System Settings → Privacy & Security → "
    "Automation and allow Hearth to control Mail, then ask again. No draft was saved."
)
_UNAVAILABLE = "I couldn't reach Mail just now, so no draft was saved."


def _failure(error: str) -> str:
    if error == "denied":
        return _DENIED
    if error == "timeout":
        return (
            "Mail didn't answer in time, so I can't confirm the draft was saved. "
            "Check Drafts in Mail before asking again. Nothing was sent."
        )
    if error == "draft_gone":
        return (
            "Mail no longer has that draft open for editing, so I didn't make a second copy. "
            "Check Drafts, delete the old one, then ask me again."
        )
    if error == "message_not_found":
        return "I couldn't find that message in Mail any more, so no draft was saved."
    return _UNAVAILABLE


def _write(data_dir: Path, ledger: dict, chat: dict, thread: dict, message: str, user_id: str) -> str:
    """Create or edit the one draft for ``thread`` and describe the outcome."""
    message_id = thread["message_id"]
    existing = chat["drafts"].get(message_id)
    body = _compose(thread["sender"], message)
    draft_id = existing["draft_id"] if existing else None
    owner_id = existing.get("owner_id") if existing else user_id
    if not existing:
        # Recorded before the call: after a timeout a retry must not create a second draft.
        chat["drafts"][message_id] = {**thread, "draft_id": "", "owner_id": owner_id}
    chat["send_ready"] = False
    _store(data_dir, ledger)
    result = _save(message_id, draft_id, body)
    error = result.get("error") or ("" if result.get("draft_id") else "unavailable")
    if error:
        if error == "draft_gone" or (not existing and error != "timeout"):
            chat["drafts"].pop(message_id, None)
        chat["it_until"] = 0
        _store(data_dir, ledger)
        return _failure(error)
    chat["drafts"][message_id] = {
        **thread, "draft_id": str(result["draft_id"]), "owner_id": owner_id,
    }
    chat["active"] = message_id
    chat["send_ready"] = owner_id == user_id
    chat["it_until"] = time.time() + _IT_WINDOW_S
    _store(data_dir, ledger)
    subject = _reply_subject(thread["subject"])
    verb = "Updated the draft" if existing else "Saved a draft"
    return (
        f"{verb} in Mail. It has not been sent.\n\n"
        f"To: {_clean(thread['sender'])}\nSubject: {subject}\n\n{body}\n\n"
        'To edit it, say "change it to ...".'
    )


def _when(row: MailMessageRow) -> float:
    try:
        return datetime.fromisoformat(row.date.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _draft_reply(data_dir: Path, ledger: dict, chat: dict, request: dict[str, str], user_id: str) -> str:
    try:
        args = DraftReplyArgs(**request)
    except ValidationError:
        return "That reply is empty or too long (2000 characters max), so no draft was saved."
    if args.name.lower() in _VAGUE:
        return 'Who should I reply to? Try "reply to Sam saying Thursday works".'
    found = _search(args.name, args.subject)
    if found.permission != "granted":
        return _failure("denied" if found.permission == "denied" else "unavailable")
    # Whole-word match, so "Sam" never lands on "Samantha".
    word = re.compile(rf"(?<![^\W_]){re.escape(args.name)}(?![^\W_])", re.IGNORECASE)
    rows = [r for r in found.messages if word.search(r.sender) and r.message_id]
    if not rows:
        about = f" about {args.subject}" if args.subject else ""
        return f"I couldn't find an email from {args.name}{about} in Mail, so no draft was saved."
    people = {_address(r.sender): _clean(r.sender) for r in rows}
    if len(people) > 1:
        listed = "\n".join(f"- {p}" for p in list(people.values())[:5])
        return (
            f"More than one sender matches {args.name}, so no draft was saved:\n{listed}\n"
            "Ask again with the full name or address."
        )
    newest = max(rows, key=_when)
    thread = {"message_id": newest.message_id, "sender": newest.sender, "subject": newest.subject}
    return _write(data_dir, ledger, chat, thread, args.message, user_id)


def handle_draft_turn(user_text: str, *, chat_id: str, data_dir: Path) -> str | None:
    """Reply text when this turn drafts or edits a reply; ``None`` to continue as usual."""
    with _LOCK:
        user_id = current_approval_user_id(chat_id)
        ledger = _load(data_dir)
        chat = ledger.get(chat_id) or {"drafts": {}, "active": "", "it_until": 0}
        request = parse_reply_request(user_text)
        if request is not None:
            ledger[chat_id] = chat
            return _draft_reply(data_dir, ledger, chat, request, user_id)
        active = chat["drafts"].get(chat["active"])
        edit = _EDIT_DRAFT.match(user_text or "")
        if edit is None and time.time() < chat["it_until"]:
            edit = _EDIT_IT.match(user_text or "")
        if edit is not None and active is not None:
            message = edit.group("message").strip().strip('"“”').strip()
            if not message or len(message) > 2000:
                return "That reply is empty or too long, so I left the draft as it was."
            return _write(data_dir, ledger, chat, active, message, user_id)
        if chat["it_until"]:  # "it" only means the draft right after a draft turn
            chat["it_until"] = 0
            _store(data_dir, ledger)
        return None
