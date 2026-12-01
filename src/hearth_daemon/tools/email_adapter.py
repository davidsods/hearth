"""Thin Mail / email adapter — read/search stubs; send behind approval on macOS path."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from hearth_daemon.tools.platform import is_macos

logger = logging.getLogger(__name__)

_EMAIL_STUB_LOG: list[dict[str, Any]] = []


def reset_email_stub_log() -> None:
    _EMAIL_STUB_LOG.clear()


def email_stub_log() -> list[dict[str, Any]]:
    return list(_EMAIL_STUB_LOG)


@dataclass(frozen=True)
class EmailSummary:
    subject: str
    sender: str
    snippet: str


def search_mailbox(query: str, *, limit: int = 10) -> list[EmailSummary]:
    """
    Search local mail (Mail.app). On non-macOS or until EventKit/Mail bridge lands,
    returns a documented stub so smoke paths and tests stay green.
    """
    _ = limit
    q = query.strip()
    if not q:
        return []
    if not is_macos():
        logger.info("email search stub (non-macOS) query=%r", q)
        return [
            EmailSummary(
                subject=f"[stub] Results for {q}",
                sender="hearth-stub@local",
                snippet="Real Mail.app search requires macOS + Automation/Mail permissions.",
            )
        ]
    # M3: native Mail search deferred — same stub message on Mac until M4/M5 app shell.
    logger.info("email search stub (macOS) query=%r", q)
    return [
        EmailSummary(
            subject=f"[stub] Mail search for {q}",
            sender="hearth-stub@local",
            snippet=(
                "Grant Mail automation in System Settings when the Mac app wires Mail. "
                "On-device only; no cloud mail API."
            ),
        )
    ]


def format_email_results(rows: list[EmailSummary]) -> str:
    if not rows:
        return "No messages matched."
    lines = [
        f"- From {r.sender}: {r.subject!r} — {r.snippet}" for r in rows
    ]
    return f"{len(rows)} message(s):\n" + "\n".join(lines)


def execute_email_send(payload: dict[str, Any]) -> str:
    """Approval executor: record intent; real Mail send comes with Mac app integration."""
    to_addr = str(payload.get("to", "")).strip()
    subject = str(payload.get("subject", "")).strip()
    body = str(payload.get("body", "")).strip()
    if not to_addr or not subject:
        raise ValueError("Email send requires to and subject")
    record = {"to": to_addr, "subject": subject, "body": body}
    _EMAIL_STUB_LOG.append(record)
    logger.info("Email stub send → %s subj=%r", to_addr, subject)
    return f"Sent email to {to_addr} with subject {subject!r} (stub; check logs on Mac integration)."