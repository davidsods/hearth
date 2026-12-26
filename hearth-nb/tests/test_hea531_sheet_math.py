"""Reading and exact math for local CSV and XLSX files (HEA-531)."""

from decimal import Decimal

import pytest
from openpyxl import Workbook

from hearth_nb.documents.sheet_math import (
    Filter, Query, SheetError, answer, compare, parse_number, read_tables, show, table_from_cells, valid_period,
)

_SPENDING = """Date,Store,Category,Amount
2026-01-03,Sample Market,Groceries,$0.10
2026-01-15,Sample Market,Groceries,$0.20
2026-02-02,Sample Cinema,Fun,"$1,204.55"
2026-02-09,Sample Market,Groceries,($3.05)
"""
_TOTAL = Query("sum", 3)


def _csv(tmp_path, text, name="spending.csv", **kwargs):
    path = tmp_path / name
    path.write_bytes(text.encode(**kwargs) if isinstance(text, str) else text)
    return read_tables(path, name)[0]


def _xlsx(tmp_path, sheets, name="book.xlsx"):
    book = Workbook()
    book.remove(book.active)
    for title, rows in sheets.items():
        sheet = book.create_sheet(title)
        for row in rows:
            sheet.append(row)
    book.save(tmp_path / name)
    return read_tables(tmp_path / name, name)


@pytest.mark.parametrize(("cell", "value"), [
    ("1,234.50", "1234.50"), ("$5", "5"), ("-$5.10", "-5.10"), ("$-5.10", "-5.10"), ("(5.00)", "-5.00"), ("5%", "5"),
    (".5", "0.5"), ("1e-05", "0.00001"), ("12,50", None), ("1.234,50", None), ("2026-01-02", None), ("n/a", None), ("", None),
    ("5-", None), ("1 000", None), ("NaN", None), ("Infinity", None),
])
def test_numbers_are_exact_and_unclear_ones_are_refused(cell, value):
    assert parse_number(cell) == (None if value is None else Decimal(value))


def test_show_keeps_every_digit():
    assert [show(Decimal(v), u) for v, u in (("1234567.5", "$"), ("3", "$"), ("3.000", ""), ("-0.125", ""), ("12", "%"))] == [
        "$1,234,567.50", "$3.00", "3", "-0.125", "12%"]


def test_total_group_filter_and_change(tmp_path):
    table = _csv(tmp_path, _SPENDING)
    total = answer(table, _TOTAL)
    assert total.title == "Total Amount: $1,201.80" and total.source == "From spending.csv, 4 of 4 rows." and not total.notes
    grouped = answer(table, Query("sum", 3, group=2))
    assert grouped.lines == ["Fun: $1,204.55", "Groceries: -$2.75", "All together: $1,201.80"]
    january = answer(table, Query("sum", 3, filters=(Filter(0, "in_period", ("2026-01",)),)))
    assert january.title == "Total Amount, where Date is in Jan 2026: $0.30" and "2 of 4 rows" in january.source
    change = answer(table, Query("sum", 3, group=0, group_as="month", change=True))
    assert change.lines[:2] == ["Jan 2026: $0.30", "Feb 2026: $1,201.50 (up $1,201.20)"]
    assert change.table[0] == ["Month", "Total Amount", "Change"]


def test_other_calculations(tmp_path):
    table = _csv(tmp_path, _SPENDING)
    assert answer(table, Query("average", 3)).title == "Average Amount: $300.45"
    assert answer(table, Query("count", filters=(Filter(2, "is", ("groceries",)),))).title.endswith(": 3")
    assert answer(table, Query("count", filters=(Filter(2, "is_not", ("groceries",)),))).title.endswith(": 1")
    highest = answer(table, Query("max", 3))
    assert highest.title == "Highest Amount: $1,204.55" and "Row 4" in highest.lines[0] and "Sample Cinema" in highest.lines[0]
    assert answer(table, Query("rows", filters=(Filter(3, "above", ("$0.15",)),))).title == "2 matching rows, where Amount is above $0.15:"
    assert [line[:5] for line in answer(table, Query("rows", 3, limit=2)).lines] == ["Row 4", "Row 3"]


def test_bad_rows_cells_and_total_rows_are_reported(tmp_path):
    table = _csv(tmp_path, "Item,Amount\nPears,5\nApples\nPlums,6,extra\nFigs,pending\nTotal,11\n")
    result = answer(table, Query("sum", 1))
    notes = " ".join(result.notes)
    assert result.title == "Total Amount: 5" and "2 rows (3, 4) didn't line up" in notes
    assert "Row 6 already held a total" in notes and 'Row 5 had something other than a number in Amount ("pending")' in notes


def test_missing_values_and_mixed_currencies_are_plain_errors(tmp_path):
    table = _csv(tmp_path, "Item,Amount\nPears,$5\nPlums,€6\n")
    with pytest.raises(SheetError, match="mixes"):
        answer(table, Query("sum", 1))
    with pytest.raises(SheetError, match='I don\'t see "Kiwis" in the Item column of spending.csv. It has: Pears, Plums'):
        answer(table, Query("count", filters=(Filter(0, "is", ("Kiwis",)),)))
    with pytest.raises(SheetError, match="no numbers in the Item"):
        answer(table, Query("sum", 0))


@pytest.mark.parametrize(("text", "message"), [
    ("", "is empty"), ("2026-01-01,5\n2026-01-02,6\n", "row of column names"), (b"Item\x00,Amount", "isn't a plain text CSV"),
])
def test_unusable_files(tmp_path, text, message):
    with pytest.raises(SheetError, match=message):
        _csv(tmp_path, text)


def test_damaged_workbook_and_other_types(tmp_path):
    (tmp_path / "bad.xlsx").write_text("not a zip")
    for name in ("bad.xlsx", "bad.xlsm"):
        with pytest.raises(SheetError):
            read_tables(tmp_path / "bad.xlsx", name)


def test_other_delimiters_encodings_and_lines_above_the_header(tmp_path):
    for text, encoding in (("﻿Item;Amount\nCafé;5\n", "utf-8"), ("Item\tAmount\nCafé\t5\n", "cp1252"),
                           ("Sample Bank\n\nItem,Amount\nCafé,5\n", "utf-8")):
        table = _csv(tmp_path, text, encoding=encoding)
        assert table.headers == ("Item", "Amount") and table.rows == (("Café", "5"),)


def test_date_order_is_worked_out_or_stated(tmp_path):
    in_march = Query("sum", 1, filters=(Filter(0, "in_period", ("2026-03",)),))
    clear = _csv(tmp_path, "Date,Amount\n13/03/2026,5\n04/03/2026,6\n")
    assert answer(clear, in_march).title.endswith(": 11") and not answer(clear, in_march).notes
    unclear = _csv(tmp_path, "Date,Amount\n03/04/2026,5\n04/03/2026,6\n")
    assert answer(unclear, in_march).title.endswith(": 5") and "month first" in answer(unclear, in_march).notes[0]
    mixed = _csv(tmp_path, "Date,Amount\n13/03/2026,5\n03/14/2026,6\n")
    with pytest.raises(SheetError, match="mixes day-first and month-first"):
        answer(mixed, in_march)
    assert [valid_period(p) for p in ("2026", "2026-13", "01", "2026-01..2026-03", "January")] == [True, False, True, True, False]


def test_workbook_sheets_float_noise_and_unsaved_formulas(tmp_path):
    from datetime import datetime

    tables = _xlsx(tmp_path, {
        "Cover": [["Sample budget"], ["2026"]],
        "Budget": [["When", "Item", "Cost"], [datetime(2026, 1, 5), "Pears", 0.1 + 0.2], [datetime(2026, 2, 5), "Plums", 1], [None, "Figs", "=1+1"]],
        "Empty": [],
    })
    budget = next(t for t in tables if t.sheet == "Budget")
    result = answer(budget, Query("sum", 2))
    assert result.title == "Total Cost: 1.30" and "sheet Budget" in result.source
    assert "formula with no saved value" in result.notes[0]
    assert answer(budget, Query("sum", 2, group=0, group_as="month")).lines[0] == "Jan 2026: 0.30"


def test_uploaded_table_uses_the_same_math():
    table = table_from_cells("sent.csv", ("Item", "Cost"), (("Pears", "0.30000000000000004"), ("Plums", "1")))
    assert answer(table, Query("sum", 1)).title == "Total Cost: 1.30"


def test_compare_by_key_and_without_one(tmp_path):
    old = _csv(tmp_path, "SKU,Item,Price\nA1,Pears,5.00\nA2,Plums,6\nA3,Figs,7\n", "old.csv")
    new = _csv(tmp_path, "SKU,Item,Price,Shelf\nA1,Pears,5,x\nA2,Plums,8,x\nA4,Limes,1,y\n", "new.csv")
    result = compare(old, new)
    assert result.title == "1 changed, 1 added, 1 removed:" and "matching rows by SKU" in result.source
    assert result.lines == ["Changed: A2: Price 6 → 8", "Added: A4", "Removed: A3"] and "Only new.csv has: Shelf." in result.notes
    assert compare(old, old).title.startswith("Nothing changed")
    plain = compare(_csv(tmp_path, "Item,Cost\nPears,1\nPears,1\n", "a.csv"), _csv(tmp_path, "Item,Cost\nPears,1\n", "b.csv"))
    assert plain.title == "0 changed, 0 added, 1 removed:"
    with pytest.raises(SheetError, match="no column names in common"):
        compare(old, _csv(tmp_path, "Name\nx\n", "c.csv"))


def test_a_month_in_more_than_one_year_is_said(tmp_path):
    table = _csv(tmp_path, "Date,Cost\n2025-03-01,1\n2026-03-01,2\n")
    result = answer(table, Query("sum", 1, filters=(Filter(0, "in_period", ("03",)),)))
    assert result.title.endswith(": 3") and result.notes == ["That covers Mar of 2025, 2026."]
