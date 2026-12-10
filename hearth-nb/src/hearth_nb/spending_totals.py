"""Read-only merchant spending totals from Mail receipts or sent CSV (HEA-257)."""

from __future__ import annotations

import csv
import io
import logging
import re
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Literal

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.sheets import TableData, is_tabular_document_kind
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.runtime import MailMessageRow, list_recent_mail, read_mail_message
from hearth_nb.spending_totals_privacy import TOOL_SPENDING_TOTALS

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_SPENDING_TOTALS_ENABLED"

PeriodKind = Literal["this_year", "last_month", "this_month"]

_SPEND_ON = re.compile(
    r"(?is)"
    r"\b(?:what did i spend|how much did i spend|how much (?:was )?spent|how much (?:did )?i spend|"
    r"how much on|total (?:amount )?(?:i )?spent)\b"
    r".{0,80}?\b(?:on|at|with|from)\s+"
    r"(?P<merchant>[A-Za-z][A-Za-z0-9 .'\-&]{0,40}?)"
    r"(?:\s+(?P<period>this year|last month|this month|in\s+\d{4}))?\s*[?.!]*\s*$"
)
_SPEND_SIMPLE = re.compile(
    r"(?is)^\s*how much on\s+(?P<merchant>[A-Za-z][A-Za-z0-9 .'\-&]{0,40}?)\s+"
    r"(?P<period>this year|last month|this month)\s*\??\s*$",
)
_PERIOD_TAIL = re.compile(r"(?i)\s+(?:this year|last month|this month|in\s+\d{4})\s*$")
_PERIOD_INLINE = re.compile(r"(?i)\b(this year|last month|this month|in\s+(\d{4}))\b")
_RECEIPT_HINT = re.compile(
    r"(?i)\b(?:order|receipt|confirmation|purchase|invoice|shipped|delivered|"
    r"amount charged|your .{0,20} order|refund)\b",
)
_REFUND_SUBJECT = re.compile(
    r"(?i)\b(?:your refund|refund (?:issued|from|confirmation)|we refunded)\b",
)
_REFUND_LABEL = re.compile(
    r"(?i)(?:refund(?:\s+amount)?|amount refunded|refunded|refund\s*subtotal|refund\s*total|total\s+refund)"
    r"[:\s]*\$?\s*(\d{1,6}(?:,\d{3})*(?:\.\d{2})?)",
)
_CHARGE_LABEL = re.compile(
    r"(?i)(?:order total|total(?: due)?|amount charged|charged|subtotal)"
    r"[:\s]*\$?\s*(\d{1,6}(?:,\d{3})*(?:\.\d{2})?)",
)
_ANY_AMOUNT = re.compile(r"\$\s*(\d{1,6}(?:,\d{3})*(?:\.\d{2})?)")
_NONFINITE_AMOUNT = re.compile(r"(?i)\$\s*(NaN|Infinity|-Infinity|sNaN)\b")
_ORDER_ID = re.compile(
    r"(?i)\b(?:order\s*(?:#|number|no\.?)\s*|order:\s*)([A-Z0-9][A-Z0-9\-]{5,})",
)
MAIL_INBOX_SCAN_LIMIT = 120
_MERCHANT_COL = frozenset({"merchant", "vendor", "store", "payee", "seller", "description"})
_AMOUNT_COL = frozenset({"amount", "total", "price", "spend", "cost", "payment"})
_DATE_COL = frozenset({"date", "transaction date", "posted", "when"})


@dataclass(frozen=True, slots=True)
class SpendingRequest:
    merchant: str
    period: PeriodKind | None
    year: int | None = None


@dataclass(frozen=True, slots=True)
class ParsedReceipt:
    amount: Decimal
    on_date: date | None
    source: str
    label: str


@dataclass(frozen=True, slots=True)
class SpendingAggregate:
    merchant: str
    period_label: str
    start: date | None
    end: date | None
    total: Decimal
    receipts: tuple[ParsedReceipt, ...]
    skipped_unparsed: int
    matched_unreadable: int
    source_kind: Literal["mail", "csv"]


def spending_totals_enabled() -> bool:
    return flag_env_value(FLAG)


def _safe_line(text: str, *, limit: int = 120) -> str | None:
    cleaned = sanitize_document_text(text or "")
    if not cleaned:
        return None
    return cleaned[:limit]


def _parse_period_phrase(text: str) -> tuple[PeriodKind | None, int | None]:
    match = _PERIOD_INLINE.search(text or "")
    if not match:
        return None, None
    phrase = match.group(1).lower()
    if phrase == "this year":
        return "this_year", None
    if phrase == "last month":
        return "last_month", None
    if phrase == "this month":
        return "this_month", None
    year_raw = match.group(2)
    if year_raw:
        try:
            return None, int(year_raw)
        except ValueError:
            return None, None
    return None, None


def parse_spending_intent(text: str) -> SpendingRequest | None:
    stripped = (text or "").strip()
    if not stripped or len(stripped) > 240 or "\n" in stripped:
        return None
    match = _SPEND_SIMPLE.match(stripped) or _SPEND_ON.search(stripped)
    if not match:
        return None
    merchant = (match.groupdict().get("merchant") or "").strip(" .?!,")
    merchant = _PERIOD_TAIL.sub("", merchant).strip(" .?!,")
    if not merchant or len(merchant) < 2:
        return None
    period_raw = match.groupdict().get("period")
    period_kind: PeriodKind | None = None
    year: int | None = None
    if period_raw:
        pl = period_raw.strip().lower()
        if pl == "this year":
            period_kind = "this_year"
        elif pl == "last month":
            period_kind = "last_month"
        elif pl == "this month":
            period_kind = "this_month"
        elif pl.startswith("in "):
            try:
                year = int(pl.split()[-1])
            except ValueError:
                year = None
    else:
        period_kind, year = _parse_period_phrase(stripped)
    return SpendingRequest(merchant=merchant, period=period_kind, year=year)


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


def period_window(request: SpendingRequest, *, today: date | None = None) -> tuple[date | None, date | None, str]:
    today = today or _today_utc()
    if request.year is not None:
        start = date(request.year, 1, 1)
        end = date(request.year, 12, 31)
        return start, end, f"calendar year {request.year}"
    if request.period == "this_year":
        start = date(today.year, 1, 1)
        return start, today, f"calendar year {today.year}"
    if request.period == "this_month":
        start = today.replace(day=1)
        return start, today, f"{today.strftime('%B %Y')}"
    if request.period == "last_month":
        first_this = today.replace(day=1)
        end = first_this - timedelta(days=1)
        start = end.replace(day=1)
        return start, end, f"{start.strftime('%B %Y')}"
    return None, None, "all available receipts"


def _parse_iso_date(raw: str) -> date | None:
    text = (raw or "").strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        when = datetime.fromisoformat(text)
        return when.date()
    except ValueError:
        return None


def _money_from_match(token: str) -> Decimal | None:
    try:
        normalized = token.replace(",", "")
        value = Decimal(normalized)
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite():
        return None
    return value


def _refund_labeled_amounts(blob: str) -> list[Decimal]:
    found: list[Decimal] = []
    for match in _REFUND_LABEL.finditer(blob):
        amount = _money_from_match(match.group(1))
        if amount is not None:
            found.append(-abs(amount))
    return found


def _is_refund_notice(subject: str, body: str) -> bool:
    if _REFUND_SUBJECT.search(subject or ""):
        return True
    return bool(_REFUND_LABEL.search(body or ""))


def _is_refund_subject(subject: str) -> bool:
    return bool(_REFUND_SUBJECT.search(subject or ""))


def _dedupe_refund_amounts(amounts: list[Decimal]) -> list[Decimal]:
    seen: set[Decimal] = set()
    deduped: list[Decimal] = []
    for amount in amounts:
        key = abs(amount)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(amount)
    return deduped


def _charge_labeled_amounts(blob: str) -> list[Decimal]:
    found: list[Decimal] = []
    for match in _CHARGE_LABEL.finditer(blob):
        amount = _money_from_match(match.group(1))
        if amount is not None:
            found.append(amount)
    return found


def _nonfinite_labeled_hits(blob: str) -> int:
    hits = len(_NONFINITE_AMOUNT.findall(blob))
    for pattern in (_REFUND_LABEL, _CHARGE_LABEL):
        for match in pattern.finditer(blob):
            token = (match.group(1) or "").strip()
            if token and _money_from_match(token) is None:
                hits += 1
    return hits


def _unique_unlabeled_amounts(blob: str) -> list[Decimal]:
    seen: set[Decimal] = set()
    ordered: list[Decimal] = []
    for match in _ANY_AMOUNT.finditer(blob):
        amount = _money_from_match(match.group(1))
        if amount is None or amount in seen:
            continue
        seen.add(amount)
        ordered.append(amount)
    return ordered


def extract_amount_line_items(subject: str, body: str) -> tuple[list[Decimal] | None, int]:
    """Parse charge/refund amounts. ``None`` means an ambiguous refund notice; second value is bad-token skips."""
    blob = f"{subject}\n{body}"
    nonfinite_skips = _nonfinite_labeled_hits(blob)
    refund_items = _refund_labeled_amounts(blob)
    charge_items = _charge_labeled_amounts(blob)
    if _is_refund_subject(subject):
        items: list[Decimal] = list(refund_items)
        for amount in charge_items:
            items.append(-abs(amount))
        if items:
            return _dedupe_refund_amounts(items), nonfinite_skips
    items = refund_items
    items.extend(charge_items)
    if items:
        return items, nonfinite_skips
    if _is_refund_notice(subject, body):
        unlabeled = _unique_unlabeled_amounts(blob)
        if len(unlabeled) == 1:
            return [-abs(unlabeled[0])], nonfinite_skips
        if len(unlabeled) > 1:
            return None, nonfinite_skips
        return [], nonfinite_skips
    unlabeled = _unique_unlabeled_amounts(blob)
    if not unlabeled:
        return [], nonfinite_skips
    return [unlabeled[0]], nonfinite_skips


def _order_id_from_blob(subject: str, body: str) -> str | None:
    blob = f"{subject}\n{body}"
    match = _ORDER_ID.search(blob)
    if not match:
        return None
    return match.group(1).strip().upper()


def _mail_subject_priority(subject: str) -> int:
    lowered = (subject or "").casefold()
    if "confirmation" in lowered or "receipt" in lowered:
        return 4
    if "your order" in lowered and "shipped" not in lowered and "delivered" not in lowered:
        return 3
    if "refund" in lowered:
        return 3
    if "shipped" in lowered or "delivered" in lowered:
        return 1
    return 2


@dataclass(frozen=True, slots=True)
class _MailLineCandidate:
    on_date: date | None
    amounts: tuple[Decimal, ...]
    order_id: str | None
    priority: int
    source: str
    label: str
    message_id: str


def _dedupe_mail_candidates(rows: list[_MailLineCandidate]) -> tuple[list[ParsedReceipt], int]:
    """Collapse duplicate order emails; fallback dedupe on amount+date within 3 days."""
    skipped = 0
    with_order: dict[str, list[_MailLineCandidate]] = {}
    without_order: list[_MailLineCandidate] = []
    for row in rows:
        if not row.amounts:
            skipped += 1
            continue
        if row.order_id:
            with_order.setdefault(row.order_id, []).append(row)
        else:
            without_order.append(row)

    parsed: list[ParsedReceipt] = []
    for group in with_order.values():
        group_sorted = sorted(group, key=lambda r: r.priority, reverse=True)
        canonical = group_sorted[0]
        refunds = [amt for row in group for amt in row.amounts if amt < 0]
        charges = [amt for amt in canonical.amounts if amt > 0]
        if not charges:
            for row in group_sorted[1:]:
                charges = [amt for amt in row.amounts if amt > 0]
                if charges:
                    canonical = row
                    break
        for amount in charges:
            parsed.append(
                ParsedReceipt(amount=amount, on_date=canonical.on_date, source=canonical.source, label=canonical.label)
            )
        for amount in refunds:
            label = canonical.label if amount in canonical.amounts else "Refund"
            parsed.append(
                ParsedReceipt(amount=amount, on_date=canonical.on_date, source=canonical.source, label=label)
            )

    without_order_receipts: list[ParsedReceipt] = []
    for row in without_order:
        for amount in row.amounts:
            without_order_receipts.append(
                ParsedReceipt(amount=amount, on_date=row.on_date, source=row.source, label=row.label)
            )

    parsed.extend(_dedupe_fallback_by_amount_date(without_order_receipts))
    return parsed, skipped


def _dedupe_fallback_by_amount_date(receipts: list[ParsedReceipt]) -> list[ParsedReceipt]:
    kept: list[ParsedReceipt] = []
    for receipt in receipts:
        duplicate = False
        for prior in kept:
            if prior.amount != receipt.amount:
                continue
            if prior.on_date is None or receipt.on_date is None:
                continue
            if abs((prior.on_date - receipt.on_date).days) <= 3:
                duplicate = True
                break
        if not duplicate:
            kept.append(receipt)
    return kept


def _merchant_matches(merchant: str, blob: str) -> bool:
    needle = merchant.casefold()
    return needle in blob.casefold()


def _looks_like_receipt(blob: str) -> bool:
    return bool(_RECEIPT_HINT.search(blob) or _ANY_AMOUNT.search(blob))


def _mail_source_label(row: MailMessageRow) -> str | None:
    subject = _safe_line(row.subject, limit=100)
    if subject:
        return f'Mail: "{subject}"'
    safe_id = _safe_line(row.message_id, limit=32)
    return f"Mail message {safe_id}" if safe_id else None


async def _read_mail_body(row: MailMessageRow) -> MailMessageRow | None:
    started = time.perf_counter()
    result = await to_thread_with_context(read_mail_message, message_id=row.message_id)
    duration_ms = int((time.perf_counter() - started) * 1000)
    logger.info(
        "spending_totals tool=mail_read status=%s count=%d duration_ms=%d",
        result.permission,
        len(result.messages),
        duration_ms,
    )
    if result.permission != "granted" or not result.messages:
        return None
    return result.messages[0]


def _date_in_range(on_date: date | None, start: date | None, end: date | None) -> bool:
    if start is None and end is None:
        return True
    if on_date is None:
        return False
    if start is not None and on_date < start:
        return False
    if end is not None and on_date > end:
        return False
    return True


async def _aggregate_from_mail(request: SpendingRequest, window: tuple[date | None, date | None, str]) -> SpendingAggregate:
    start, end, period_label = window
    started = time.perf_counter()
    mail_result = await to_thread_with_context(
        list_recent_mail, limit=MAIL_INBOX_SCAN_LIMIT, mailbox="INBOX", since_hours=0
    )
    logger.info(
        "spending_totals tool=mail_list_recent status=%s count=%d duration_ms=%d",
        mail_result.permission,
        len(mail_result.messages),
        int((time.perf_counter() - started) * 1000),
    )
    if mail_result.permission != "granted":
        raise PermissionError(mail_result.detail or "Mail permission missing.")

    candidates: list[_MailLineCandidate] = []
    matched_unreadable = 0
    skipped_nonfinite = 0
    for row in mail_result.messages:
        header_blob = f"{row.sender}\n{row.subject}\n{row.snippet}"
        if not _merchant_matches(request.merchant, header_blob):
            continue
        if not _looks_like_receipt(header_blob):
            continue
        on_date_header = _parse_iso_date(row.date)
        if not _date_in_range(on_date_header, start, end):
            continue
        full = await _read_mail_body(row)
        if full is None:
            matched_unreadable += 1
            continue
        body_blob = f"{full.subject}\n{full.body}"
        if not _merchant_matches(request.merchant, f"{header_blob}\n{body_blob}"):
            continue
        on_date = _parse_iso_date(full.date) or on_date_header
        if not _date_in_range(on_date, start, end):
            continue
        source = _mail_source_label(full)
        if source is None:
            matched_unreadable += 1
            continue
        amounts, bad_tokens = extract_amount_line_items(full.subject, full.body)
        skipped_nonfinite += bad_tokens
        if amounts is None:
            matched_unreadable += 1
            continue
        if not amounts:
            if bad_tokens == 0:
                matched_unreadable += 1
            continue
        label = _safe_line(full.subject, limit=80) or "Receipt"
        candidates.append(
            _MailLineCandidate(
                on_date=on_date,
                amounts=tuple(amounts),
                order_id=_order_id_from_blob(full.subject, full.body),
                priority=_mail_subject_priority(full.subject),
                source=source,
                label=label,
                message_id=full.message_id,
            )
        )

    parsed, skipped = _dedupe_mail_candidates(candidates)
    total = sum((r.amount for r in parsed), start=Decimal("0"))
    return SpendingAggregate(
        merchant=request.merchant,
        period_label=period_label,
        start=start,
        end=end,
        total=total,
        receipts=tuple(parsed),
        skipped_unparsed=skipped + skipped_nonfinite,
        matched_unreadable=matched_unreadable,
        source_kind="mail",
    )


def _find_column(headers: tuple[str, ...], candidates: frozenset[str]) -> int | None:
    for index, header in enumerate(headers):
        key = header.strip().casefold()
        if key in candidates or any(part in key for part in candidates):
            return index
    return None


def _parse_table_date(cell: str) -> date | None:
    token = (cell or "").strip()
    if not token:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d"):
        try:
            return datetime.strptime(token, fmt).date()
        except ValueError:
            continue
    return _parse_iso_date(token)


def _table_from_text(text: str) -> TableData | None:
    cleaned = sanitize_document_text(text or "")
    if not cleaned.strip():
        return None
    reader = csv.reader(io.StringIO(cleaned))
    rows = [tuple(cell.strip() for cell in row) for row in reader if any(cell.strip() for cell in row)]
    if len(rows) < 2:
        return None
    headers = tuple(rows[0])
    body = tuple(rows[1:])
    return TableData(headers=headers, rows=body)


def _aggregate_from_table(
    table: TableData,
    request: SpendingRequest,
    window: tuple[date | None, date | None, str],
    *,
    source_label: str,
) -> SpendingAggregate:
    start, end, period_label = window
    merchant_col = _find_column(table.headers, _MERCHANT_COL)
    amount_col = _find_column(table.headers, _AMOUNT_COL)
    date_col = _find_column(table.headers, _DATE_COL)
    parsed: list[ParsedReceipt] = []
    skipped = 0
    matched_unreadable = 0
    if merchant_col is None or amount_col is None:
        return SpendingAggregate(
            merchant=request.merchant,
            period_label=period_label,
            start=start,
            end=end,
            total=Decimal("0"),
            receipts=(),
            skipped_unparsed=0,
            matched_unreadable=max(1, len(table.rows)),
            source_kind="csv",
        )
    for row in table.rows:
        if merchant_col >= len(row) or amount_col >= len(row):
            skipped += 1
            continue
        merchant_cell = row[merchant_col]
        if not _merchant_matches(request.merchant, merchant_cell):
            continue
        on_date = _parse_table_date(row[date_col]) if date_col is not None and date_col < len(row) else None
        if not _date_in_range(on_date, start, end):
            continue
        raw_amount = row[amount_col].replace("$", "").strip()
        amount = _money_from_match(raw_amount)
        if amount is None:
            if raw_amount:
                skipped += 1
            else:
                matched_unreadable += 1
            continue
        label = _safe_line(merchant_cell, limit=80) or "Row"
        parsed.append(
            ParsedReceipt(
                amount=amount,
                on_date=on_date,
                source=source_label,
                label=label,
            )
        )
    total = sum((r.amount for r in parsed), start=Decimal("0"))
    return SpendingAggregate(
        merchant=request.merchant,
        period_label=period_label,
        start=start,
        end=end,
        total=total,
        receipts=tuple(parsed),
        skipped_unparsed=skipped,
        matched_unreadable=matched_unreadable,
        source_kind="csv",
    )


def _load_csv_table(*, data_dir: Path, chat_id: str, excerpt: str | None, filename: str | None) -> tuple[TableData | None, str]:
    from hearth_nb.document_memory import document_memory_store

    stored = document_memory_store(data_dir).get_thread_document(chat_id)
    if stored is not None and is_tabular_document_kind(stored.kind):
        table = getattr(stored, "table", None)
        if isinstance(table, TableData):
            safe_name = _safe_line(stored.filename, limit=80) or "CSV"
            return table, f"CSV you sent ({safe_name})"
    if excerpt:
        table = _table_from_text(excerpt)
        if table is not None:
            safe_name = _safe_line(filename or "upload.csv", limit=80) or "CSV"
            return table, f"CSV you sent ({safe_name})"
    return None, ""


def _format_money(value: Decimal) -> str:
    quantized = value.quantize(Decimal("0.01"))
    return f"${quantized:,.2f}"


def format_spending_reply(agg: SpendingAggregate) -> str:
    merchant = _safe_line(agg.merchant, limit=60) or "that merchant"
    if not agg.receipts:
        unreadable = agg.matched_unreadable + agg.skipped_unparsed
        if unreadable > 0:
            noun = "row(s)" if agg.source_kind == "csv" else "receipt(s)"
            return (
                f"I found {unreadable} matching {noun} from {merchant} for {agg.period_label}, "
                "but couldn't read amounts from them."
            )
        return f"I didn't find any receipts from {merchant} for {agg.period_label}."

    count = len(agg.receipts)
    total_text = _format_money(agg.total)
    range_text = ""
    if agg.start and agg.end:
        range_text = f" ({agg.start.isoformat()} through {agg.end.isoformat()})"
    source_kind = "Mail" if agg.source_kind == "mail" else "CSV"
    lines = [
        f"Spending on {merchant} for {agg.period_label}{range_text}: {total_text} across {count} receipt(s) "
        f"(read-only, from {source_kind}).",
    ]
    unique_sources = []
    seen: set[str] = set()
    for receipt in agg.receipts:
        if receipt.source not in seen:
            seen.add(receipt.source)
            unique_sources.append(receipt.source)
    if unique_sources:
        lines.append("Sources: " + "; ".join(unique_sources[:6]))

    top = sorted(agg.receipts, key=lambda r: abs(r.amount), reverse=True)[:3]
    if top:
        lines.append("Largest items:")
        for item in top:
            when = f" on {item.on_date.isoformat()}" if item.on_date else ""
            lines.append(f"- {_format_money(item.amount)}{when} ({item.source})")

    if agg.skipped_unparsed:
        lines.append(
            f"{agg.skipped_unparsed} receipt(s) matched but had amounts I couldn't parse; "
            "those are not included in the total."
        )
    if agg.matched_unreadable:
        lines.append(
            f"{agg.matched_unreadable} matching receipt(s) had amounts I couldn't read; "
            "those are not included in the total."
        )
    if agg.source_kind == "mail":
        lines.append(
            f"Note: I only checked the most recent {MAIL_INBOX_SCAN_LIMIT} inbox messages."
        )
    return "\n".join(lines)


async def handle_spending_totals_turn(
    user_text: str,
    *,
    chat_id: str,
    data_dir: Path,
    doc_excerpt: str | None = None,
    doc_filename: str | None = None,
    use_uploaded_csv: bool = False,
) -> str | None:
    if not spending_totals_enabled():
        return None
    request = parse_spending_intent(user_text)
    if request is None:
        return None
    window = period_window(request)

    if use_uploaded_csv:
        table, source_label = _load_csv_table(
            data_dir=data_dir,
            chat_id=chat_id,
            excerpt=doc_excerpt,
            filename=doc_filename,
        )
        if table is None:
            return "I couldn't read a CSV table from what you sent. Try columns for date, merchant, and amount."
        agg = _aggregate_from_table(table, request, window, source_label=source_label or "CSV you sent")
        return format_spending_reply(agg)

    if not nb_mail_read_enabled():
        return (
            "Mail read is disabled (HEARTH_NB_MAIL_READ_ENABLED=false). "
            "Turn it on to total receipts from Mail."
        )
    try:
        agg = await _aggregate_from_mail(request, window)
    except PermissionError as exc:
        return str(exc)
    return format_spending_reply(agg)


def spending_totals_tool_name() -> str:
    return TOOL_SPENDING_TOTALS