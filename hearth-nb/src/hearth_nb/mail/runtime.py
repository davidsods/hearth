"""Read-only Mail.app runtime: routing, subprocess bridge, fixtures (HEA-58)."""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import time
from contextvars import ContextVar
from dataclasses import dataclass, field
from email.utils import parseaddr
from typing import Any, Literal, Protocol

from hearth_nb import connection_scopes
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.mail import MAIL_READ_TOOL_NAMES
from hearth_nb.mail.jxa import (
    LIST_RECENT_JXA,
    LIST_RECENT_SOURCE_JXA,
    READ_MESSAGE_JXA,
    SEARCH_MAIL_JXA,
    SEARCH_MAIL_STDIN_JXA,
    STDIN_JXA_SCRIPTS,
    assert_jxa_scripts_readonly,
)
from hearth_nb.mail.sanitize import wrap_untrusted_email

assert_jxa_scripts_readonly()

logger = logging.getLogger(__name__)

MAIL_FORBIDDEN_TOOL_NAMES = frozenset(
    {
        "send_email",
        "search_email",
        "mail_send",
        "mail_reply",
        "mail_delete",
        "mail_move",
        "mail_flag",
        "mail_mark_read",
    }
)

# Fixed before bodies reach the model: limits context cost and prompt-injection surface.
MAIL_BODY_CHAR_CAP = 4000
MAIL_BODY_CAP_REASON = (
    "Bodies are truncated to 4000 characters to stay inside the turn context budget "
    "and to limit untrusted injection surface from Mail.app."
)

PermissionState = Literal["granted", "denied", "unavailable"]

_MSG_DENIED = (
    "Mail automation isn't allowed yet. Open System Settings → Privacy & Security → "
    "Automation and allow Hearth to control Mail, then ask again."
)


def _mail_denied_copy() -> str:
    from hearth_nb.permission_check.messages import tool_denied_message

    return tool_denied_message("automation_mail", legacy=_MSG_DENIED)
_MSG_UNAVAILABLE = (
    "I can't read Mail on this machine right now. Make sure Mail is set up, then try again."
)

_SUMMARIZE = re.compile(
    r"\b(?:summarize|summary of|what(?:'s| is) in)\s+(?:my\s+)?(?:inbox|mail|email)\b"
    r"|\b(?:anything|something)\s+important\s+(?:in|from)\s+(?:my\s+)?(?:mail|email|inbox)\b",
    re.IGNORECASE,
)
_INBOX_RECENT = re.compile(
    r"\b(?:my\s+)?inbox\b|\brecent\s+(?:mail|email|messages?)\b",
    re.IGNORECASE,
)
_EMAIL_FROM = re.compile(
    r"\b(?:any|some|an?)\s+email(?:s)?\s+from\s+([\w][\w .'\-]{0,80})",
    re.IGNORECASE,
)
_WHAT_DID_SEND = re.compile(
    r"\bwhat\s+did\s+([\w][\w .'\-]{0,80})\s+send\b",
    re.IGNORECASE,
)
_SEARCH_MAIL = re.compile(r"\bsearch\s+(?:my\s+)?(?:mail|email|inbox)\b", re.IGNORECASE)
_READ_MAIL = re.compile(
    r"\b(?:read|open)\s+(?:(?:the|my|an?)\s+)?(?:email|message)s?\b"
    r"|\b(?:read|open)\s+(?:my\s+)?inbox\b",
    re.IGNORECASE,
)
_MAIL_APP_HELP = re.compile(r"\b(?:how\s+(?:do\s+i|to)|open)\b.{0,40}\bmail\s+app\b", re.IGNORECASE)
_SEND_OR_WRITE = re.compile(
    r"\b(?:send|reply|forward|delete|archive|mark\s+as\s+read|move)\b.{0,40}\b(?:mail|email)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class MailMessageRow:
    message_id: str
    sender: str
    subject: str
    date: str
    read: bool | None = None
    snippet: str = ""
    body: str = ""
    mailbox: str = ""  # fixtures only; "" means the inbox


_SENT_NAMES = frozenset({"sent", "sent messages", "sent mail"})


def row_in_mailbox(row: MailMessageRow, mailbox: str) -> bool:
    """Fixture backends hold several mailboxes; rows with no mailbox belong to the inbox."""
    want = (mailbox or "INBOX").strip().casefold()
    have = (row.mailbox or "INBOX").strip().casefold()
    if want in _SENT_NAMES:
        return have in _SENT_NAMES
    return have == want


@dataclass(frozen=True)
class MailListResult:
    messages: tuple[MailMessageRow, ...]
    permission: PermissionState
    detail: str | None = None


def reject_forbidden_mail_tool_name(name: str) -> str | None:
    """Return a user-visible error when a non-read mail tool is requested."""
    lowered = (name or "").strip().lower()
    if lowered in MAIL_FORBIDDEN_TOOL_NAMES:
        return f"TOOL_ERROR: {lowered} is not available; Mail access is read-only."
    if lowered.startswith("mail_") and lowered not in MAIL_READ_TOOL_NAMES:
        return f"TOOL_ERROR: {lowered} is not available; Mail access is read-only."
    return None


def user_message_requests_mail_read(text: str) -> bool:
    stripped = (text or "").strip()
    if not stripped or _SEND_OR_WRITE.search(stripped):
        return False
    if _SUMMARIZE.search(stripped):
        return True
    if _INBOX_RECENT.search(stripped):
        return True
    if _EMAIL_FROM.search(stripped) or _WHAT_DID_SEND.search(stripped):
        return True
    if _SEARCH_MAIL.search(stripped):
        return True
    if _MAIL_APP_HELP.search(stripped):
        return False
    return bool(_READ_MAIL.search(stripped))


def sender_asked_about(text: str) -> str:
    """"Dana" in "any emails from Dana about dinner?" and "what did Dana send?", else ""."""
    match = _EMAIL_FROM.search(text) or _WHAT_DID_SEND.search(text)
    name = re.split(r"\s+(?:about|regarding|and|or|with|that|which|in|on|this|last|today|yesterday|lately|recently)\b", match.group(1), maxsplit=1, flags=re.IGNORECASE)[0] if match else ""
    return re.sub(r"^(?:the|my)\s+", "", name.strip(" .'-"), flags=re.IGNORECASE)


def mail_tool_allowlist(user_text: str) -> frozenset[str]:
    """Narrow tools per mail phrasing (HEA-66 constrained schema)."""
    text = (user_text or "").strip()
    if _READ_MAIL.search(text) and re.search(r"\bmessage_id\b", text, re.IGNORECASE):
        return frozenset({"mail_read"})
    if _EMAIL_FROM.search(text) or _WHAT_DID_SEND.search(text) or _SEARCH_MAIL.search(text):
        return frozenset({"mail_search"})
    if _SUMMARIZE.search(text) or _INBOX_RECENT.search(text):
        return frozenset({"mail_list_recent"})
    return MAIL_READ_TOOL_NAMES


def _sanitize_field(text: str) -> str:
    return sanitize_document_text(text or "") or ""


def _truncate_body(body: str) -> str:
    cleaned = _sanitize_field(body)
    if len(cleaned) <= MAIL_BODY_CHAR_CAP:
        return cleaned
    return cleaned[: MAIL_BODY_CHAR_CAP - 1] + "…"


def _format_row(row: MailMessageRow, *, include_body: bool = False) -> str:
    sender = _sanitize_field(row.sender) or "[sender]"
    subject = _sanitize_field(row.subject) or "[subject]"
    date = _sanitize_field(row.date)
    header = f"From: {sender}\nSubject: {subject}\nDate: {date}\nID: {row.message_id}"
    if include_body:
        body = _truncate_body(row.body)
        payload = f"{header}\n\n{body}"
    else:
        read_label = (
            "yes"
            if row.read is True
            else ("no" if row.read is False else "unknown")
        )
        payload = f"{header}\nRead: {read_label}"
    return wrap_untrusted_email(payload)


def format_list_result(result: MailListResult) -> str:
    if result.permission == "denied":
        return result.detail or _mail_denied_copy()
    if result.permission == "unavailable":
        return result.detail or _MSG_UNAVAILABLE
    if not result.messages:
        return "No matching messages in Mail."
    lines = [f"{len(result.messages)} message(s):"]
    for row in result.messages:
        lines.append(_format_row(row))
    return "\n\n".join(lines)


def format_read_result(result: MailListResult, *, message_id: str) -> str:
    if result.permission == "denied":
        return result.detail or _mail_denied_copy()
    if result.permission == "unavailable":
        return result.detail or _MSG_UNAVAILABLE
    if not result.messages:
        return f"TOOL_ERROR: No message found for id {message_id!r}."
    return _format_row(result.messages[0], include_body=True)


class MailReadBackend(Protocol):
    def list_recent(
        self, *, limit: int, mailbox: str, since_hours: int
    ) -> MailListResult: ...

    def read_message(self, *, message_id: str) -> MailListResult: ...

    def search(
        self,
        *,
        sender: str,
        subject: str,
        query: str,
        since_hours: int,
        limit: int,
    ) -> MailListResult: ...


def _row_with_snippet(row: MailMessageRow) -> MailMessageRow:
    if row.snippet.strip() or not row.body.strip():
        return row
    compact = " ".join(row.body.split())
    snippet = compact[:240] + ("…" if len(compact) > 240 else "")
    return MailMessageRow(
        row.message_id,
        row.sender,
        row.subject,
        row.date,
        row.read,
        snippet,
        row.body,
        row.mailbox,
    )


def fixture_reply_headers(row: MailMessageRow) -> dict[str, Any]:
    subject = row.subject if row.subject.lower().startswith("re:") else f"Re: {row.subject}"
    return {"subject": subject, "to": [parseaddr(row.sender)[1]], "cc": [], "bcc": []}


def fixture_reply_matches(row: MailMessageRow, headers: dict[str, Any], expected: dict[str, str]) -> bool:
    return (
        row.sender == expected["sender"]
        and row.subject == expected["subject"]
        and [address.lower() for address in headers["to"]] == [expected["recipient"]]
        and not headers["cc"] and not headers["bcc"]
    )


@dataclass
class FakeMailBackend:
    messages: tuple[MailMessageRow, ...] = ()
    permission: PermissionState = "granted"
    drafts: dict[str, tuple[str, str]] = field(default_factory=dict)  # id -> (message_id, body)
    draft_headers: dict[str, dict[str, Any]] = field(default_factory=dict)
    draft_ledger: dict[str, Any] = field(default_factory=dict)

    def read_draft(self, draft_id: str) -> dict[str, Any]:
        if self.permission == "granted" and draft_id in self.drafts:
            return {**self.draft_headers.get(draft_id, {}), "body": self.drafts[draft_id][1]}
        return {}

    def order_draft_candidates(self, *, limit: int) -> tuple[MailMessageRow, ...] | None:
        if self.permission != "granted":
            return None
        return self.messages[:limit]

    def save_draft(
        self, *, message_id: str, draft_id: str | None, body: str, expected_reply: dict[str, str] | None = None,
    ) -> dict[str, Any]:
        if self.permission != "granted":
            return {"error": self.permission}
        if draft_id is not None and draft_id not in self.drafts:
            return {"error": "draft_gone"}
        new_id = draft_id or f"draft-{time.monotonic_ns()}"
        if draft_id is None:
            row = next((r for r in self.messages if r.message_id == message_id), None)
            if row is None:
                return {"error": "message_not_found"}
            headers = fixture_reply_headers(row)
            if expected_reply is not None and not fixture_reply_matches(row, headers, expected_reply):
                return {"error": "recipient_mismatch"}
            self.draft_headers[new_id] = headers
        self.drafts[new_id] = (message_id, body)
        return {"draft_id": new_id}

    def _rows(self) -> tuple[MailMessageRow, ...]:
        return tuple(_row_with_snippet(r) for r in self.messages)

    def _filter_since(self, rows: tuple[MailMessageRow, ...], since_hours: int) -> tuple[MailMessageRow, ...]:
        if since_hours <= 0:
            return rows
        return rows

    @staticmethod
    def _list_header_row(row: MailMessageRow) -> MailMessageRow:
        """List endpoints return metadata only; bodies come from ``read_message``."""
        snippet = row.snippet.strip()
        if not snippet and row.body.strip():
            compact = " ".join(row.body.split())
            snippet = compact[:240] + ("…" if len(compact) > 240 else "")
        return MailMessageRow(
            row.message_id,
            row.sender,
            row.subject,
            row.date,
            row.read,
            snippet,
            body="",
            mailbox=row.mailbox,
        )

    def list_recent(self, *, limit: int, mailbox: str, since_hours: int) -> MailListResult:
        if self.permission != "granted":
            return MailListResult((), self.permission, _mail_denied_copy())
        rows = tuple(r for r in self._rows() if row_in_mailbox(r, mailbox))
        rows = self._filter_since(rows, since_hours)[: max(1, limit)]
        return MailListResult(tuple(self._list_header_row(r) for r in rows), "granted")

    def list_recent_source(self, *, limit: int, since_hours: int) -> MailListResult:
        """Bodies stand in for the raw messages, headers included."""
        if self.permission != "granted":
            return MailListResult((), self.permission, _mail_denied_copy())
        return MailListResult(self.messages[: max(1, limit)], "granted")

    def read_message(self, *, message_id: str) -> MailListResult:
        if self.permission != "granted":
            return MailListResult((), self.permission, _mail_denied_copy())
        for row in self._rows():
            if row.message_id == message_id:
                return MailListResult((row,), "granted")
        return MailListResult((), "granted")

    def search(
        self,
        *,
        sender: str,
        subject: str,
        query: str,
        since_hours: int,
        limit: int,
    ) -> MailListResult:
        del since_hours
        if self.permission != "granted":
            return MailListResult((), self.permission, _mail_denied_copy())
        hits: list[MailMessageRow] = []
        sender_l = sender.lower()
        subject_l = subject.lower()
        query_l = query.lower()
        for row in self._rows():
            hay_sender = row.sender.lower()
            hay_subject = row.subject.lower()
            if sender_l and sender_l not in hay_sender:
                continue
            if subject_l and subject_l not in hay_subject:
                continue
            if query_l and query_l not in hay_sender and query_l not in hay_subject:
                continue
            hits.append(self._list_header_row(row))
            if len(hits) >= max(1, limit):
                break
        return MailListResult(tuple(hits), "granted")


# The mailbox the Mac chat tool checked. Set by that tool and carried to the worker thread
# by to_thread_with_context, so the backend reads the same account the tool approved.
checked_mail_scope: ContextVar[dict[str, Any] | None] = ContextVar("checked_mail_scope", default=None)


class OsascriptMailBackend:
    _TIMEOUT = 45.0
    _MAX_SEARCH_BYTES = 256 * 1024

    def _invoke(self, script: str, payload: dict[str, Any], *, tool: str) -> MailListResult:
        if sys.platform != "darwin":
            return MailListResult((), "unavailable", "Mail read requires macOS.")
        scoped = connection_scopes.enabled()
        checked = checked_mail_scope.get()
        if checked is not None:
            from hearth_nb.mail.flags import nb_mail_read_enabled

            # Refuse before Mail launches if access is off or the selection is no longer the checked one.
            if not (scoped and nb_mail_read_enabled()) or connection_scopes.selection("email") != checked:
                return MailListResult((), "denied", connection_scopes.denied(connection_scopes.MAIL_MISSING))
        choice = checked if checked is not None else connection_scopes.selection("email")
        path = choice.get("path") if isinstance(choice, dict) else None
        if not (isinstance(path, list) and path and all(isinstance(part, str) and part.strip() for part in path)
                and isinstance(choice.get("account"), str) and choice["account"].strip()):
            detail = connection_scopes.MAIL_MISSING if scoped else "Connect Apple Mail in Connections, then ask again."
            return MailListResult((), "denied", connection_scopes.denied(detail))
        if scoped:
            if payload.get("mailbox") not in (None, "", path[-1], " › ".join(path)):
                return MailListResult((), "denied", "That mailbox is outside the selection in Connections.")
            payload = {**payload, "scope": choice}
        command = ["osascript", "-l", "JavaScript", "-e", script]
        raw_source = script == LIST_RECENT_SOURCE_JXA or (
            script == SEARCH_MAIL_JXA and bool(payload.get("raw_source"))
        )
        stdin = None
        if script in STDIN_JXA_SCRIPTS:
            stdin = json.dumps({**payload, "scoped": scoped}, ensure_ascii=False)
            try:
                if len(stdin.encode("utf-8")) > self._MAX_SEARCH_BYTES:
                    return MailListResult((), "unavailable", _MSG_UNAVAILABLE)
            except UnicodeEncodeError:
                return MailListResult((), "unavailable", _MSG_UNAVAILABLE)
        else:
            command.append(json.dumps(payload, ensure_ascii=False))
        started = time.perf_counter()
        try:
            proc = subprocess.run(
                command,
                input=stdin,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=5 if raw_source and payload.get("since_hours") else self._TIMEOUT,
                shell=False,
            )
        except subprocess.TimeoutExpired:
            logger.info(
                "mail tool=%s status=timeout count=0 duration_ms=%d",
                tool,
                int((time.perf_counter() - started) * 1000),
            )
            return MailListResult((), "unavailable", _MSG_UNAVAILABLE)
        except OSError as exc:
            if stdin is None and not isinstance(exc, FileNotFoundError):
                raise
            return MailListResult((), "unavailable", _MSG_UNAVAILABLE)
        duration_ms = int((time.perf_counter() - started) * 1000)
        try:
            parsed = json.loads((proc.stdout or "").strip() or "{}")
        except json.JSONDecodeError:
            parsed = None
        merged_err = proc.stderr or ""
        if stdin is None:
            # Legacy scripts can report errors on stdout. A decoded raw-source
            # listing carries message content there instead.
            if scoped or (raw_source and isinstance(parsed, dict) and isinstance(parsed.get("messages"), list)):
                if isinstance(parsed, dict) and parsed.get("error") == "mail_unavailable":
                    merged_err += str(parsed.get("detail", ""))
            else:
                merged_err += proc.stdout or ""
        unauthorized = "-1743" in merged_err or "not authorized" in merged_err.lower()
        if proc.returncode != 0 or unauthorized:
            logger.info(
                "mail tool=%s status=denied count=0 duration_ms=%d",
                tool,
                duration_ms,
            )
            detail = _mail_denied_copy()
            return MailListResult((), "denied", connection_scopes.denied(detail) if unauthorized else detail)
        if not isinstance(parsed, dict):
            logger.info(
                "mail tool=%s status=error count=0 duration_ms=%d",
                tool,
                duration_ms,
            )
            return MailListResult((), "unavailable", _MSG_UNAVAILABLE)
        if parsed.get("error"):
            if scoped and parsed["error"] == "mailbox_not_found":
                return MailListResult((), "denied", connection_scopes.denied(connection_scopes.MAIL_MISSING))
            if scoped and parsed["error"] == "message_not_found":
                return MailListResult((), "denied", "That message is no longer in the mailbox selected in Connections.")
            logger.info(
                "mail tool=%s status=unavailable count=0 duration_ms=%d",
                tool,
                duration_ms,
            )
            return MailListResult((), "unavailable", _MSG_UNAVAILABLE)
        rows: list[MailMessageRow] = []
        for item in parsed.get("messages") or []:
            if not isinstance(item, dict):
                continue
            read_raw = item.get("read")
            read_val = (
                bool(read_raw)
                if isinstance(read_raw, bool)
                else (str(read_raw).lower() in {"1", "true", "yes"} if read_raw is not None else None)
            )
            rows.append(
                MailMessageRow(
                    str(item.get("message_id") or item.get("id") or ""),
                    str(item.get("sender") or ""),
                    str(item.get("subject") or ""),
                    str(item.get("date") or ""),
                    read_val,
                    str(item.get("snippet") or ""),
                    str(item.get("body") or ""),
                )
            )
        if parsed.get("message_id") and not rows:
            read_raw = parsed.get("read")
            read_val = (
                bool(read_raw)
                if isinstance(read_raw, bool)
                else (str(read_raw).lower() in {"1", "true", "yes"} if read_raw is not None else None)
            )
            rows.append(
                MailMessageRow(
                    str(parsed.get("message_id") or ""),
                    str(parsed.get("sender") or ""),
                    str(parsed.get("subject") or ""),
                    str(parsed.get("date") or ""),
                    read_val,
                    body=str(parsed.get("body") or ""),
                )
            )
        count = len(rows)
        logger.info(
            "mail tool=%s status=ok count=%d duration_ms=%d",
            tool,
            count,
            duration_ms,
        )
        return MailListResult(tuple(rows), "granted")

    def list_recent(self, *, limit: int, mailbox: str, since_hours: int) -> MailListResult:
        return self._invoke(
            LIST_RECENT_JXA,
            {
                "limit": int(limit),
                "mailbox": str(mailbox),
                "since_hours": int(since_hours or 0),
            },
            tool="mail_list_recent",
        )

    def list_recent_source(self, *, limit: int, since_hours: int) -> MailListResult:
        return self._invoke(
            LIST_RECENT_SOURCE_JXA,
            {"limit": limit, "since_hours": since_hours, "raw_source": True},
            tool="mail_recent_source",
        )

    def read_message(self, *, message_id: str) -> MailListResult:
        result = self._invoke(
            READ_MESSAGE_JXA,
            {"message_id": str(message_id)},
            tool="mail_read",
        )
        if result.permission == "granted" and not result.messages:
            return MailListResult((), "granted")
        return result

    def search(
        self,
        *,
        sender: str,
        subject: str,
        query: str,
        since_hours: int,
        limit: int,
    ) -> MailListResult:
        return self._invoke(
            SEARCH_MAIL_STDIN_JXA,
            {
                "sender": str(sender or ""),
                "subject": str(subject or ""),
                "query": str(query or ""),
                "since_hours": int(since_hours or 0),
                "limit": int(limit),
            },
            tool="mail_search",
        )


_TEST_BACKEND: MailReadBackend | None = None


def set_mail_backend_for_tests(backend: MailReadBackend | None) -> None:
    global _TEST_BACKEND
    _TEST_BACKEND = backend


def reset_mail_backend_for_tests() -> None:
    set_mail_backend_for_tests(None)


def _backend() -> MailReadBackend:
    if _TEST_BACKEND is not None:
        return _TEST_BACKEND
    from hearth_nb.mail.fixture import (
        FixtureMailBackend,
        fixture_without_lane_message,
        mail_fixture_active,
        mail_fixture_path_configured,
        resolve_mail_fixture_path,
    )
    from hearth_nb.settings import get_settings

    if mail_fixture_path_configured() and not mail_fixture_active():
        raise ValueError(fixture_without_lane_message())
    if mail_fixture_active():
        raw = (os.environ.get("HEARTH_NB_MAIL_FIXTURE") or "").strip()
        return FixtureMailBackend(
            mailbox_path=resolve_mail_fixture_path(raw),
            data_dir=get_settings().data_dir,
        )
    return OsascriptMailBackend()


def list_recent_mail(*, limit: int = 20, mailbox: str = "", since_hours: int = 0) -> MailListResult:
    return _backend().list_recent(limit=limit, mailbox=mailbox, since_hours=since_hours)


def read_mail_message(*, message_id: str) -> MailListResult:
    return _backend().read_message(message_id=message_id)


def search_mail(
    *,
    sender: str = "",
    subject: str = "",
    query: str = "",
    since_hours: int = 0,
    limit: int = 20,
) -> MailListResult:
    return _backend().search(
        sender=sender,
        subject=subject,
        query=query,
        since_hours=since_hours,
        limit=limit,
    )


def mail_app_available_for_eval() -> bool:
    """Best-effort probe for live Mail eval skips (never launches System Settings)."""
    if sys.platform != "darwin":
        return False
    # Hermetic CI and mock eval use fixtures instead of probing Mail.
    if os.environ.get("HEARTH_EVAL_MOCK", "").strip().lower() in {"1", "true", "yes"}:
        return True
    try:
        proc = subprocess.run(
            ["osascript", "-e", 'tell application "System Events" to return name of processes'],
            capture_output=True,
            text=True,
            timeout=8,
            shell=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False
    if proc.returncode != 0:
        return False
    return "Mail" in (proc.stdout or "")
