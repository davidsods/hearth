"""Compare normalized recurring occurrences and statement rows without file access."""

import re
from dataclasses import dataclass, replace
from datetime import date
from decimal import Decimal, localcontext
from typing import Literal, Mapping, Sequence


@dataclass(frozen=True)
class Occurrence:
    row: int
    bill_id: str
    due: date
    currency: str
    amount: Decimal


@dataclass(frozen=True)
class Transaction:
    row: int
    transaction_id: str
    merchant: str
    posted_on: date
    currency: str
    amount: Decimal
    kind: Literal["charge", "credit"]
    status: Literal["pending", "posted"]


@dataclass(frozen=True)
class MerchantMatch:
    bill_id: str
    confirmed: bool


def _validate(row: Occurrence | Transaction) -> None:
    if type(row.row) is not int or not 0 < row.row <= 1_048_576:
        raise ValueError("Expected a source row number")
    if not re.fullmatch("[A-Z]{3}", row.currency):
        raise ValueError("Expected a currency code")
    value = row.amount
    if (not isinstance(value, Decimal) or not value.is_finite() or value < 0
            or value.adjusted() > 18 or value.as_tuple().exponent < -8):
        raise ValueError("Expected a normalized unsigned decimal amount")


def _money(code: str, amount: Decimal) -> str:
    whole, _, fraction = format(amount, "f").partition(".")
    return f"{code} {whole}" + ("." + fraction.rstrip("0") if fraction.rstrip("0") else "")


def charge_exceptions(
    expected: Sequence[Occurrence], transactions: Sequence[Transaction],
    merchants: Mapping[str, MerchantMatch], *, start: date, end: date,
) -> str:
    """Use an inclusive statement window. Never guess between multiple renewals.

    Merchant keys are exact supplied aliases. IDs are stable within this selection.
    Positive amounts use a separate credit/charge designation.
    """
    if end < start:
        raise ValueError("Statement window ends before it starts")
    groups: dict[tuple[str, str], list[Occurrence]] = {}
    for bill in expected:
        if start <= bill.due <= end:
            _validate(bill)
            if not bill.bill_id.strip():
                raise ValueError("Expected a bill identifier")
            groups.setdefault((bill.bill_id, bill.currency), []).append(bill)
    if not groups:
        return "No supplied due dates within statement coverage."

    # Select IDs, then check every in-window posting for those IDs. A conflicting
    # alias or currency must not disappear just because it fails the bill match.
    window = [tx for tx in transactions if tx.status == "posted" and start <= tx.posted_on <= end]
    relevant_ids = {
        tx.transaction_id for tx in window
        if (match := merchants.get(tx.merchant)) and (match.bill_id, tx.currency) in groups
    }
    posted: dict[str, Transaction] = {}
    for tx in sorted(window, key=lambda t: t.row):
        if tx.transaction_id not in relevant_ids:
            continue
        _validate(tx)
        if not tx.transaction_id.strip() or not tx.merchant.strip() or tx.kind not in ("charge", "credit"):
            raise ValueError("Incomplete posted transaction")
        original = posted.setdefault(tx.transaction_id, tx)
        if replace(tx, row=original.row) != original:
            raise ValueError("Conflicting records for one transaction")

    lines = []
    for (bill_id, currency), bills in sorted(groups.items()):
        refs = ", ".join(f"Bill row {b.row}" for b in sorted(bills, key=lambda b: b.row))
        charges = []
        uncertain = False
        for tx in posted.values():
            match = merchants[tx.merchant]
            if (match.bill_id, tx.currency) != (bill_id, currency):
                continue
            source = f"{refs} · statement row {tx.row}"
            if not match.confirmed:
                lines.append(f"{source} · review uncertain merchant match ({tx.kind}).")
                uncertain |= tx.kind == "charge"
            elif tx.kind == "credit":
                lines.append(f"{source} · credit {_money(currency, tx.amount)} excluded from charges.")
            else:
                charges.append(tx)
        if not charges:
            if not uncertain:
                lines.append(f"{refs} · no matching posted {currency} charge in this window.")
            continue
        rows = ", ".join(str(tx.row) for tx in charges)
        if len(bills) > 1:
            # Only accept a one-to-one reconciliation on distinct, exact dates.
            due = {bill.due: bill.amount for bill in bills}
            paid = {tx.posted_on: tx.amount for tx in charges}
            if len(due) == len(bills) == len(charges) and due == paid:
                continue
            lines.append(f"{refs} · review allocation of statement rows {rows} across renewals.")
            continue
        if len(charges) > 1:
            lines.append(f"{refs} · possible duplicate {currency} charges on statement rows {rows}.")
            continue
        bill, tx = bills[0], charges[0]
        with localcontext() as context:
            context.prec = 32
            delta = tx.amount - bill.amount
        if delta:
            sign = "+" if delta > 0 else "-"
            lines.append(f"{refs} · statement row {tx.row} · expected {_money(currency, bill.amount)}, "
                         f"posted {_money(currency, tx.amount)} ({sign}{_money(currency, delta.copy_abs())}).")
    return "\n".join(lines) or "No exceptions among supplied recurring charges in this window."
