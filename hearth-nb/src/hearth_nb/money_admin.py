"""Read-only subscription and unused-credit scans over Mail and Apple Notes (HEA-232)."""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass
from datetime import datetime

from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.runtime import MailListResult, MailMessageRow, list_recent_mail

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MONEY_ADMIN_ENABLED"
TOOL_SUBSCRIPTIONS = "money_admin_subscriptions"
TOOL_CREDITS = "money_admin_credits"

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


def _service_name(row: MailMessageRow) -> str:
    sender = row.sender.strip()
    if "<" in sender:
        name_part = sender.split("<", 1)[0].strip()
        if name_part and "@" not in name_part:
            return name_part[:80]
    subject = row.subject.strip()
    if subject:
        head = re.split(r"[-:|]", subject, maxsplit=1)[0].strip()
        if head:
            return head[:80]
    if "<" in sender:
        sender = sender.split("<", 1)[0].strip() or sender
    if "@" in sender:
        sender = sender.split("@", 1)[0]
    return (sender or "Unknown service")[:80]


def _cadence(text: str) -> str:
    if _CADENCE_YEAR.search(text):
        return "yearly"
    if _CADENCE_MONTH.search(text):
        return "monthly"
    return "recurring"


def _last_charge(date_raw: str) -> str:
    raw = date_raw.strip()
    if not raw:
        return "unknown date"
    try:
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        when = datetime.fromisoformat(raw)
        return when.date().isoformat()
    except ValueError:
        return raw[:32]


def _is_subscription_message(row: MailMessageRow) -> bool:
    blob = f"{row.subject}\n{row.body}"
    if _MARKETING.search(blob) and not _AMOUNT.search(blob):
        return False
    if _ONEOFF.search(blob) and not _RECURRING.search(blob):
        return False
    if not _RECURRING.search(blob):
        return False
    return bool(_AMOUNT.search(blob))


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


def _scan_mail_subscriptions(result: MailListResult) -> tuple[list[SubscriptionRow], str | None]:
    if result.permission != "granted":
        return [], result.detail or "Mail permission missing."
    latest: dict[str, SubscriptionRow] = {}
    for row in result.messages:
        if not _is_subscription_message(row):
            continue
        blob = f"{row.subject}\n{row.body}"
        amount_match = _AMOUNT.search(blob)
        if not amount_match:
            continue
        service = _service_name(row)
        key = service.casefold()
        sub = SubscriptionRow(
            service=service,
            amount=f"${amount_match.group(1)}",
            cadence=_cadence(blob),
            last_charge=_last_charge(row.date),
            where=f'Mail: "{row.subject.strip()[:100]}"',
        )
        prev = latest.get(key)
        if prev is None or sub.last_charge >= prev.last_charge:
            latest[key] = sub
    return sorted(latest.values(), key=lambda s: s.service.casefold()), None


def _credit_from_text(title: str, body: str, *, where: str) -> CreditRow | None:
    blob = f"{title}\n{body}"
    if not _CREDIT_HINT.search(blob):
        return None
    amount_match = _BALANCE.search(blob) or _INLINE_AMOUNT.search(blob)
    if not amount_match:
        return None
    expiry_match = _EXPIRY.search(blob)
    label = title.strip() or "Credit"
    return CreditRow(
        label=label[:100],
        amount=f"${amount_match.group(1)}",
        expiry=expiry_match.group(1).strip() if expiry_match else None,
        where=where,
    )


def _scan_mail_credits(result: MailListResult) -> tuple[list[CreditRow], str | None]:
    if result.permission != "granted":
        return [], result.detail or "Mail permission missing."
    found: list[CreditRow] = []
    for row in result.messages:
        item = _credit_from_text(row.subject, row.body, where=f'Mail: "{row.subject.strip()[:100]}"')
        if item is not None:
            found.append(item)
    return found, None


async def _apple_notes_credit_rows() -> tuple[list[CreditRow], str | None]:
    from hearth_nb.tools.apple_notes import scan_apple_notes, apple_notes_enabled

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
        logger.info("money_admin tool=notes status=error")
        return [], None
    errors = [str(p["error"]) for p in payloads if isinstance(p, dict) and p.get("error")]
    for payload in payloads:
        if not isinstance(payload, dict) or payload.get("error"):
            continue
        for item in payload.get("rows") or []:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title") or "")
            body = str(item.get("body") or "")
            credit = _credit_from_text(title, body, where=f'Notes: "{title[:100] or "Untitled"}"')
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

    mail_result = await to_thread_with_context(list_recent_mail, limit=100, mailbox="INBOX", since_hours=0)
    logger.info(
        "money_admin tool=mail_list_recent status=%s count=%d",
        mail_result.permission,
        len(mail_result.messages),
    )
    if intent == "subscriptions":
        rows, err = _scan_mail_subscriptions(mail_result)
        if err:
            return err
        return _format_subscriptions(rows)

    mail_rows, err = _scan_mail_credits(mail_result)
    if err:
        return err
    note_rows, note_err = await _apple_notes_credit_rows()
    if note_err and not mail_rows:
        return note_err
    return _format_credits(mail_rows + note_rows)