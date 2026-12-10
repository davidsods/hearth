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
_REFUND = re.compile(r"(?i)\brefund(?:ed| issued)?\b")
_LABELED_AMOUNT = re.compile(
    r"(?i)(?:order total|total(?: due)?|amount charged|charged|subtotal|refund(?: amount)?)"
    r"[:\s]*\$?\s*(\d{1,6}(?:,\d{3})*(?:\.\d{2})?)",
)
_ANY_AMOUNT = re.compile(r"\$\s*(\d{1,6}(?:,\d{3})*(?:\.\d{2})?)")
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
        return Decimal(normalized)
    except (InvalidOperation, ValueError):
        return None


def _extract_amount(blob: str) -> Decimal | None:
    labeled = list(_LABELED_AMOUNT.finditer(blob))
    if labeled:
        amount = _money_from_match(labeled[-1].group(1))
        if amount is not None:
            if _REFUND.search(blob):
                return -abs(amount)
            return amount
    amounts = [_money_from_match(m.group(1)) for m in _ANY_AMOUNT.finditer(blob)]
    amounts = [a for a in amounts if a is not None]
    if not amounts:
        return None
    chosen = amounts[0]
    if _REFUND.search(blob):
        return -abs(chosen)
    return chosen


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
    mail_result = await to_thread_with_context(list_recent_mail, limit=120, mailbox="INBOX", since_hours=0)
    logger.info(
        "spending_totals tool=mail_list_recent status=%s count=%d duration_ms=%d",
        mail_result.permission,
        len(mail_result.messages),
        int((time.perf_counter() - started) * 1000),
    )
    if mail_result.permission != "granted":
        raise PermissionError(mail_result.detail or "Mail permission missing.")

    parsed: list[ParsedReceipt] = []
    skipped = 0
    for row in mail_result.messages:
        header_blob = f"{row.sender}\n{row.subject}\n{row.snippet}"
        if not _merchant_matches(request.merchant, header_blob):
            continue
        if not _looks_like_receipt(header_blob):
            continue
        full = await _read_mail_body(row)
        if full is None:
            skipped += 1
            continue
        body_blob = f"{full.subject}\n{full.body}"
        if not _merchant_matches(request.merchant, f"{header_blob}\n{body_blob}"):
            continue
        on_date = _parse_iso_date(full.date)
        if not _date_in_range(on_date, start, end):
            continue
        amount = _extract_amount(body_blob)
        source = _mail_source_label(full)
        if amount is None or source is None:
            skipped += 1
            continue
        label = _safe_line(full.subject, limit=80) or "Receipt"
        parsed.append(ParsedReceipt(amount=amount, on_date=on_date, source=source, label=label))

    total = sum((r.amount for r in parsed), start=Decimal("0"))
    return SpendingAggregate(
        merchant=request.merchant,
        period_label=period_label,
        start=start,
        end=end,
        total=total,
        receipts=tuple(parsed),
        skipped_unparsed=skipped,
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
    for row in table.rows:
        if merchant_col is None or amount_col is None or merchant_col >= len(row) or amount_col >= len(row):
            skipped += 1
            continue
        merchant_cell = row[merchant_col]
        if not _merchant_matches(request.merchant, merchant_cell):
            continue
        on_date = _parse_table_date(row[date_col]) if date_col is not None and date_col < len(row) else None
        if not _date_in_range(on_date, start, end):
            continue
        amount = _money_from_match(row[amount_col].replace("$", "").strip())
        if amount is None:
            skipped += 1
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