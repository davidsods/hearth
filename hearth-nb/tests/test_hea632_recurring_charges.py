from dataclasses import replace
from datetime import date
from decimal import Decimal as D, localcontext

from hearth_nb.recurring_charges import MerchantMatch, Occurrence, Transaction, charge_exceptions

from pathlib import Path

import pytest
import yaml

CASE = Path(__file__).resolve().parents[2] / "evals/features/hea632-recurring-charges.yaml"
EXPECTED = yaml.safe_load(CASE.read_text())["cases"][0]["metadata"]["mock_reply"]

START = date(2026, 3, 1)
END = date(2026, 3, 31)
BILL = Occurrence(2, "subscription", START, "CAD", D("12.00"))
TX = Transaction(9, "private-id", "private-alias", END, "CAD", D("15"), "charge", "posted")
SAME = replace(TX, amount=D("12"))
MATCHES = {TX.merchant: MerchantMatch(BILL.bill_id, True),
           "maybe": MerchantMatch(BILL.bill_id, False)}


def report(*rows, bills=(BILL,)):
    return charge_exceptions(bills, rows, MATCHES, start=START, end=END)


def test_march_change_and_no_sensitive_output(capsys, caplog):
    extra = replace(TX, transaction_id="other", merchant="123456789", row=10)
    assert report(extra, TX) == EXPECTED
    captured = capsys.readouterr()
    assert not captured.out and not captured.err and not caplog.text
    assert "private" not in EXPECTED and "123456789" not in EXPECTED


def test_duplicate_id_and_pending():
    assert report(SAME, replace(SAME, row=10), replace(TX, status="pending")).startswith("No exceptions")
    other = replace(SAME, transaction_id="second", row=12)
    assert "possible duplicate CAD charges on statement rows 9, 12" in report(other, SAME, SAME)
    assert "no matching posted" in report(replace(TX, status="pending"))


def test_distinct_currencies():
    usd = replace(TX, currency="USD", transaction_id="usd", row=11)
    assert report(SAME, usd).startswith("No exceptions")
    result = report(SAME, usd, bills=[BILL, replace(BILL, currency="USD", row=3)])
    assert "Bill row 3" in result and "+USD 3" in result and "CAD" not in result


def test_credits_and_uncertainty():
    result = report(replace(TX, kind="credit"))
    assert "credit CAD 15" in result and "no matching posted" in result
    uncertain = report(replace(TX, merchant="maybe"))
    assert "review uncertain" in uncertain and "no matching" not in uncertain and "+" not in uncertain


def test_coverage():
    april = date(2026, 4, 1)
    assert report(TX, bills=[replace(BILL, due=april)]) == "No supplied due dates within statement coverage."
    assert "no matching posted" in report(replace(TX, posted_on=april))
    result = report(TX, bills=[BILL, replace(BILL, due=END, row=4)])
    assert "review allocation" in result and "duplicate" not in result


def test_exact_under_low_precision():
    with localcontext() as context:
        context.prec = 2
        assert "-CAD 1.89" in report(replace(TX, amount=D("10.11")))


def test_conflicting_and_malformed_records():
    with pytest.raises(ValueError):
        report(TX, SAME)
    for amount in [D("NaN"), D("-3"), 1.1]:
        with pytest.raises(ValueError):
            report(replace(TX, amount=amount))


def test_two_unchanged_renewals_on_distinct_dates():
    bills = [BILL, replace(BILL, due=END, row=3)]
    first = replace(SAME, posted_on=START, row=4, transaction_id="first")
    assert report(first, SAME, bills=bills).startswith("No exceptions")
    assert "review allocation" in report(first, TX, bills=bills)


@pytest.mark.parametrize("change", [{"merchant": "unmapped"}, {"currency": "USD"}])
@pytest.mark.parametrize("row", [5, 12])
def test_posted_id_conflict_before_matching(change, row):
    conflicting = replace(TX, row=row, **change)
    with pytest.raises(ValueError, match="Conflicting records for one transaction"):
        report(TX, conflicting)
    assert report(TX, replace(conflicting, status="pending")) == EXPECTED
    assert report(TX, replace(conflicting, posted_on=date(2026, 4, 1))) == EXPECTED
