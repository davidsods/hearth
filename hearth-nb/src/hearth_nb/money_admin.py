"""Read-only subscription and unused-credit scans over Mail and Apple Notes (HEA-232)."""

from __future__ import annotations

import asyncio
import logging
import re
import time
from dataclasses import dataclass
from datetime import datetime

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.runtime import MailListResult, MailMessageRow, list_recent_mail, read_mail_message
from hearth_nb.money_admin_privacy import TOOL_CREDITS, TOOL_SUBSCRIPTIONS

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MONEY_ADMIN_ENABLED"

_SUBSCRIPTIONS = re.compile(
    r"(?i)\b(?:find|list|show)(?: me)?(?: every)? subscriptions?\b.*\b(?:paying for|i(?:'m| am) paying)\b"
    r"|(?:what|which) subscriptions? am i paying for\b"
    r"|find every subscription i(?:'m| am) paying for\b",
)
_CREDITS = re.compile(
    r"(?i)\b(?:any )?unused (?:travel )?credits?\b"
    r"|\bunused credits? or gift cards?\b"
    r"|\b(?:any )?gift cards?(?: in (?:my )?(?:email|mail|notes))?\b",
)
_MARKETING = re.compile(r"(?i)\b(?:\d{1,2}%\s*off|shop now|limited time offer|don't miss out)\b")
_ONEOFF = re.compile(r"(?i)\b(?:order confirmation|one[- ]time purchase|thanks for your order)\b")
_RECURRING = re.compile(
    r"(?i)\b(?:subscription|membership|auto[- ]?renew|renewed|recurring|your .{0,40} plan)\b",
)
_BILLING_HEADER = re.compile(r"(?i)\b(?:renew|receipt|membership|subscription|billing|invoice|plan)\b")
_AMOUNT = re.compile(r"\$(\d+(?:\.\d{2})?)")
_CADENCE_MONTH = re.compile(r"(?i)\b(?:per month|/month|monthly|each month|/mo\b)")
_CADENCE_YEAR = re.compile(r"(?i)\b(?:per year|/year|yearly|annual|each year|/yr\b)")
_CREDIT_HINT = re.compile(
    r"(?i)\b(?:travel credit|gift card|store credit|account credit|e?-?gift card|unused credit)\b",
)
_BALANCE = re.compile(r"(?i)(?:balance|worth|value|amount)[:\s]*\$(\d+(?:\.\d{2})?)")
_INLINE_AMOUNT = re.compile(r"\$(\d+(?:\.\d{2})?)")
_EXPIRY = re.compile(
    r"(?i)\b(?:expires?|expiry|valid until|use by)\s*[:.]?\s*"
    r"([A-Za-z]{3,9}\s+\d{1,2},?\s+\d{4}|\d{4}-\d{2}-\d{2})",
)
_AMOUNT_UNAVAILABLE = "amount not available"


def money_admin_enabled() -> bool:
    return flag_env_value(FLAG)


def parse_money_admin_intent(text: str) -> str | None:
    text = text.strip()
    if len(text) > 200 or "\n" in text:
        return None
    if _SUBSCRIPTIONS.search(text):
        return "subscriptions"
    if _CREDITS.search(text):
        return "credits"
    return None


def _safe_text(text: str, *, limit: int = 120) -> str | None:
    cleaned = sanitize_document_text(text or "")
    if not cleaned:
        return None
    return cleaned[:limit]


def _service_name(row: MailMessageRow) -> str | None:
    sender = row.sender.strip()
    if "<" in sender:
        name_part = sender.split("<", 1)[0].strip()
        safe = _safe_text(name_part, limit=80)
        if safe:
            return safe
    subject = row.subject.strip()
    if subject:
        head = re.split(r"[-:|]", subject, maxsplit=1)[0].strip()
        safe = _safe_text(head, limit=80)
        if safe:
            return safe
    if "@" in sender:
        local = sender.split("<", 1)[0].strip() or sender.split("@", 1)[0]
        safe = _safe_text(local, limit=80)
        if safe:
            return safe
    return None


def _cadence(text: str) -> str:
    if _CADENCE_YEAR.search(text):
        return "yearly"
    if _CADENCE_MONTH.search(text):
        return "monthly"
    return "recurring"


def _last_charge(date_raw: str) -> str:
    raw = (date_raw or "").strip()
    if not raw:
        return "unknown date"
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        when = datetime.fromisoformat(raw)
        return when.date().isoformat()
    except ValueError:
        safe = _safe_text(raw, limit=32)
        return safe or "unknown date"


def _header_blob(row: MailMessageRow) -> str:
    parts = [row.subject, row.sender, row.snippet]
    return "\n".join(p for p in parts if p)


def _looks_billable_header(row: MailMessageRow) -> bool:
    blob = _header_blob(row)
    if _CREDIT_HINT.search(blob):
        return True
    return bool(_BILLING_HEADER.search(blob) or _RECURRING.search(blob))


def _is_subscription_message(blob: str) -> bool:
    if _MARKETING.search(blob) and not _AMOUNT.search(blob):
        return False
    if _ONEOFF.search(blob) and not _RECURRING.search(blob):
        return False
    if not _RECURRING.search(blob):
        return False
    return True


def _format_amount(blob: str) -> str:
    amount_match = _AMOUNT.search(blob)
    if not amount_match:
        return _AMOUNT_UNAVAILABLE
    return f"${amount_match.group(1)}"


def _where_mail(message_id: str, subject: str) -> str | None:
    safe_subject = _safe_text(subject, limit=100)
    if not safe_subject:
        safe_id = _safe_text(message_id, limit=40)
        if not safe_id:
            return None
        return f"Mail message {safe_id}"
    return f'Mail: "{safe_subject}"'


@dataclass(frozen=True, slots=True)
class SubscriptionRow:
    service: str
    amount: str
    cadence: str
    last_charge: str
    where: str


@dataclass(frozen=True, slots=True)
class CreditRow:
    label: str
    amount: str
    expiry: str | None
    where: str


async def _read_mail_body(row: MailMessageRow) -> MailMessageRow | None:
    started = time.perf_counter()
    result = await to_thread_with_context(read_mail_message, message_id=row.message_id)
    duration_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "money_admin tool=mail_read status=%s count=%d duration_ms=%d",
        result.permission,
        len(result.messages),
        duration_ms,
    )
    if result.permission != "granted" or not result.messages:
        return None
    return result.messages[0]


async def _hydrate_candidates(
    rows: tuple[MailMessageRow, ...],
    *,
    intent: str,
) -> list[MailMessageRow]:
    hydrated: list[MailMessageRow] = []
    for row in rows:
        if not _looks_billable_header(row):
            continue
        if intent == "subscriptions" and not (
            _RECURRING.search(_header_blob(row)) or _BILLING_HEADER.search(_header_blob(row))
        ):
            continue
        if intent == "credits" and not _CREDIT_HINT.search(_header_blob(row)):
            continue
        full = await _read_mail_body(row)
        if full is not None:
            hydrated.append(full)
    return hydrated


def _scan_mail_subscriptions(rows: list[MailMessageRow]) -> list[SubscriptionRow]:
    latest: dict[str, SubscriptionRow] = {}
    for row in rows:
        blob = f"{row.subject}\n{row.body}"
        if not _is_subscription_message(blob):
            continue
        service = _service_name(row)
        if not service:
            continue
        where = _where_mail(row.message_id, row.subject)
        if not where:
            continue
        sub = SubscriptionRow(
            service=service,
            amount=_format_amount(blob),
            cadence=_cadence(blob),
            last_charge=_last_charge(row.date),
            where=where,
        )
        prev = latest.get(service.casefold())
        if prev is None or sub.last_charge >= prev.last_charge:
            latest[service.casefold()] = sub
    return sorted(latest.values(), key=lambda s: s.service.casefold())


def _credit_from_text(title: str, text: str, *, where: str) -> CreditRow | None:
    safe_title = _safe_text(title, limit=100)
    safe_text = sanitize_document_text(text or "")
    if not safe_text:
        return None
    blob = f"{safe_title or ''}\n{safe_text}"
    if not _CREDIT_HINT.search(blob):
        return None
    amount_match = _BALANCE.search(blob) or _INLINE_AMOUNT.search(blob)
    if not amount_match:
        return None
    expiry_match = _EXPIRY.search(blob)
    expiry = None
    if expiry_match:
        expiry = _safe_text(expiry_match.group(1).strip(), limit=40)
    label = safe_title or "Credit"
    return CreditRow(
        label=label,
        amount=f"${amount_match.group(1)}",
        expiry=expiry,
        where=where,
    )


def _scan_mail_credits(rows: list[MailMessageRow]) -> list[CreditRow]:
    found: list[CreditRow] = []
    for row in rows:
        where = _where_mail(row.message_id, row.subject)
        if not where:
            continue
        item = _credit_from_text(row.subject, row.body, where=where)
        if item is not None:
            found.append(item)
    return found


async def _apple_notes_credit_rows() -> tuple[list[CreditRow], str | None]:
    from hearth_nb.tools.apple_notes import apple_notes_enabled, read_apple_note_text, scan_apple_notes

    if not apple_notes_enabled():
        return [], None
    rows: list[CreditRow] = []
    seen: set[str] = set()
    try:
        payloads = await asyncio.gather(
            *[
                to_thread_with_context(scan_apple_notes, query, limit=25)
                for query in ("gift card", "travel credit", "store credit", "account credit")
            ]
        )
    except Exception:
        logger.info("money_admin tool=notes status=error count=0 duration_ms=0")
        return [], None
    errors = [str(p["error"]) for p in payloads if isinstance(p, dict) and p.get("error")]
    for payload in payloads:
        if not isinstance(payload, dict) or payload.get("error"):
            continue
        for item in payload.get("rows") or []:
            if not isinstance(item, dict):
                continue
            note_id = str(item.get("id") or "").strip()
            title = str(item.get("title") or "")
            snippet = str(item.get("snippet") or "")
            body_text = snippet
            if note_id and _CREDIT_HINT.search(f"{title}\n{snippet}") and not _INLINE_AMOUNT.search(snippet):
                read = await to_thread_with_context(read_apple_note_text, note_id)
                if read and not read.get("error"):
                    body_text = str(read.get("text") or snippet)
            safe_title = _safe_text(title, limit=100)
            if not safe_title and not sanitize_document_text(body_text):
                continue
            where_title = safe_title or "Untitled"
            where = _safe_text(f'Notes: "{where_title}"', limit=120)
            if not where:
                continue
            credit = _credit_from_text(title, body_text, where=where)
            if credit is None:
                continue
            key = f"{credit.label.casefold()}:{credit.amount}"
            if key in seen:
                continue
            seen.add(key)
            rows.append(credit)
    if errors and not rows:
        return [], errors[0]
    return rows, None


def _format_subscriptions(rows: list[SubscriptionRow]) -> str:
    if not rows:
        return "I didn't find any recurring subscriptions in your Mail."
    lines = ["Recurring subscriptions I found in Mail (read-only):"]
    for row in rows:
        lines.append(
            f"- {row.service} — {row.amount}/{row.cadence} — last charge {row.last_charge} ({row.where})"
        )
    return "\n".join(lines)


def _format_credits(rows: list[CreditRow]) -> str:
    if not rows:
        return "I didn't find any unused credits or gift card balances in Mail or Notes."
    lines = ["Unused credits and gift cards I found (read-only):"]
    for row in rows:
        extra = f", expires {row.expiry}" if row.expiry else ""
        lines.append(f"- {row.label} — {row.amount}{extra} ({row.where})")
    return "\n".join(lines)


async def handle_money_admin_turn(user_text: str, *, chat_id: str) -> str | None:
    del chat_id
    if not money_admin_enabled():
        return None
    intent = parse_money_admin_intent(user_text)
    if intent is None:
        return None
    if not nb_mail_read_enabled():
        return (
            "Mail read is disabled (HEARTH_NB_MAIL_READ_ENABLED=false). "
            "Turn it on to scan receipts in Mail."
        )

    started = time.perf_counter()
    mail_result = await to_thread_with_context(list_recent_mail, limit=100, mailbox="INBOX", since_hours=0)
    logger.info(
        "money_admin tool=mail_list_recent status=%s count=%d duration_ms=%d",
        mail_result.permission,
        len(mail_result.messages),
        int((time.perf_counter() - started) * 1000),
    )
    if mail_result.permission != "granted":
        return mail_result.detail or "Mail permission missing."

    hydrated = await _hydrate_candidates(mail_result.messages, intent=intent)
    if intent == "subscriptions":
        return _format_subscriptions(_scan_mail_subscriptions(hydrated))

    mail_rows = _scan_mail_credits(hydrated)
    note_rows, note_err = await _apple_notes_credit_rows()
    if note_err and not mail_rows:
        return note_err
    return _format_credits(mail_rows + note_rows)