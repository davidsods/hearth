"""Exact spreadsheet math in code: read a CSV or XLSX, filter, group, total and compare (HEA-531).

No model runs here. Numbers are ``Decimal`` from the text in the file, so 0.10 + 0.20 is 0.30. Anything that
can't be read as asked is reported in ``notes`` or raised as ``SheetError``, never guessed.
Libraries: stdlib ``csv`` and ``openpyxl`` (MIT).
"""

from __future__ import annotations

import csv
import io
import re
import zipfile
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import date
from decimal import ROUND_HALF_UP, Context, Decimal, InvalidOperation, localcontext
from pathlib import Path
from typing import Literal

from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.sheets import _count_term_pattern

MAX_ROWS, MAX_COLUMNS, MAX_CELL = 50_000, 64, 2_000
MAX_UNPACKED = 200_000_000
NO_SAVED_VALUE = "(formula with no saved value)"
_NUMBER = re.compile(r"(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?|\.\d+")
_SYMBOLS = "$€£¥₹"
_TOTAL_LABEL = re.compile(r"(?:grand |sub[- ]?|running )?totals?:?", re.I)
_ISO = re.compile(r"(\d{4})-(\d{1,2})-(\d{1,2})(?:[T ].*)?")
_NUMERIC_DATE = re.compile(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4}|\d{2})")
_MONTHS = ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec")
_WORD_DATE = re.compile(
    r"(?:(?P<d1>\d{1,2})[ -])?(?P<m>jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?[ -](?:(?P<d2>\d{1,2}),? )?(?P<y>\d{4})", re.I)
_ID_HEADER = re.compile(r"\b(?:id|key|code|sku|number|no|ref|reference)\b", re.I)

Op = Literal["sum", "average", "count", "min", "max", "rows"]
Test = Literal["is", "is_not", "above", "below", "at_least", "at_most", "in_period"]
Group = Literal["value", "month", "year"]


class SheetError(Exception):
    """A plain sentence for the user."""


@dataclass(frozen=True)
class SheetTable:
    filename: str
    sheet: str  # "" for a CSV
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]
    numbers: tuple[int, ...]  # row number of each row in the file, for messages
    notes: tuple[str, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.filename} (sheet {self.sheet})" if self.sheet else self.filename


@dataclass(frozen=True)
class Filter:
    column: int
    test: Test
    values: tuple[str, ...]


@dataclass(frozen=True)
class Query:
    op: Op
    column: int | None = None
    group: int | None = None
    group_as: Group = "value"
    filters: tuple[Filter, ...] = ()
    change: bool = False
    limit: int | None = None


@dataclass
class Answer:
    title: str
    lines: list[str]
    source: str
    notes: list[str]
    table: list[list[object]] = field(default_factory=list)  # header row first, for export


def names(items: Iterable[str], limit: int = 8) -> str:
    items = list(items)
    more = f" and {len(items) - limit} more" if len(items) > limit else ""
    return ", ".join(items[:limit]) + more


# ---------------------------------------------------------------- reading


def _clean(value: object) -> str:
    if isinstance(value, float):
        value = format(value, ".15g")  # what Excel itself shows; drops binary noise such as 0.30000000000000004
    return re.sub(r"\s+", " ", sanitize_document_text("" if value is None else str(value))).strip()[:MAX_CELL]


def _build(filename: str, sheet: str, raw: list[tuple[int, list[str]]], *, strict: bool) -> SheetTable:
    raw = [(n, row) for n, row in raw if any(row)]
    if not raw:
        raise SheetError(f"{filename} is empty.")
    widths = Counter(len(row) if strict else max(i + 1 for i, c in enumerate(row) if c) for _, row in raw[:200])
    width = max(widths, key=lambda w: (widths[w], w))
    # Bank exports often start with a few account lines before the real header.
    start = next((i for i, (_, row) in enumerate(raw) if sum(map(bool, row)) == width), None)
    if start is None:
        start = next(i for i, (_, row) in enumerate(raw) if len(row) >= width)
    header = raw[start][1][:width]
    if width > MAX_COLUMNS:
        raise SheetError(f"{filename} has more than {MAX_COLUMNS} columns, which is more than I can read.")
    if any(cell and (parse_number(cell) is not None or _date(cell, True)) for cell in header):
        raise SheetError(f"{filename} doesn't have a row of column names at the top, so I can't tell the columns apart.")
    headers: list[str] = []
    for i, cell in enumerate(header):
        name = cell or f"Column {i + 1}"
        headers.append(name if name.casefold() not in {h.casefold() for h in headers} else f"{name} (column {i + 1})")
    rows, numbers, bad, totals = [], [], [], []
    for number, row in raw[start + 1:]:
        if any(row[width:]) or (strict and len(row) < width):
            bad.append(number)
            continue
        row = (row + [""] * width)[:width]
        first = next(c for c in row if c)
        if _TOTAL_LABEL.fullmatch(first) and any(parse_number(c) is not None for c in row):
            totals.append(number)
            continue
        rows.append(tuple(row))
        numbers.append(number)
    notes = []
    if bad:
        notes.append(f"{_rows(bad)} didn't line up with the {width} columns, so I left {_them(bad)} out.")
    if totals:
        notes.append(f"{_rows(totals)} already held a total, so I left {_them(totals)} out to avoid counting twice.")
    return SheetTable(filename, sheet, tuple(headers), tuple(rows), tuple(numbers), tuple(notes))


def _rows(numbers: list[int]) -> str:
    return f"Row {numbers[0]}" if len(numbers) == 1 else f"{len(numbers)} rows ({names(map(str, numbers), 5)})"


def _them(numbers: list[int]) -> str:
    return "it" if len(numbers) == 1 else "them"


def table_from_cells(filename: str, headers: Iterable[str], rows: Iterable[Iterable[str]]) -> SheetTable:
    """A file already read from the chat. Its rows are padded, so uneven rows can't be reported."""
    raw = [(1, [_clean(h) for h in headers])]
    raw += [(n, [_clean(_undo_noise(c)) for c in row]) for n, row in enumerate(rows, 2)]
    return _build(filename, "", raw, strict=False)


def _undo_noise(cell: str) -> object:
    return float(cell) if re.fullmatch(r"-?\d+\.\d{12,}", cell) else cell


def read_tables(path: Path, filename: str) -> list[SheetTable]:
    """Every sheet that has data. Raises SheetError with a plain reason."""
    suffix = Path(filename).suffix.lower()
    try:
        if suffix == ".csv":
            return [_read_csv(path, filename)]
        if suffix == ".xlsx":
            return _read_xlsx(path, filename)
    except SheetError:
        raise
    except Exception as exc:  # openpyxl raises many types on damaged files
        raise SheetError(f"I couldn't read {filename}. It may be damaged or password-protected.") from exc
    raise SheetError("I can only work with .csv and .xlsx files.")


def _read_csv(path: Path, filename: str) -> SheetTable:
    data = path.read_bytes()
    if b"\x00" in data:
        raise SheetError(f"{filename} isn't a plain text CSV, so I couldn't read it.")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = data.decode("cp1252", errors="replace")
    sample = text[:20_000].splitlines()[:20]
    delimiter = max(",;\t", key=lambda d: sum(line.count(d) for line in sample))
    raw = []
    for number, row in enumerate(csv.reader(io.StringIO(text), delimiter=delimiter), 1):
        if number > MAX_ROWS + 1:
            raise SheetError(f"{filename} has more than {MAX_ROWS:,} rows, which is more than I can read.")
        raw.append((number, [_clean(c) for c in row]))
    return _build(filename, "", raw, strict=True)


def _read_xlsx(path: Path, filename: str) -> list[SheetTable]:
    from openpyxl import load_workbook

    with zipfile.ZipFile(path) as archive:
        if sum(item.file_size for item in archive.infolist()) > MAX_UNPACKED:
            raise SheetError(f"{filename} is too large to read.")
    values = load_workbook(path, read_only=True, data_only=True)
    formulas = load_workbook(path, read_only=True)
    try:
        tables, problem = [], None
        for sheet in values.worksheets:
            raw = []
            pairs = zip(sheet.iter_rows(values_only=True), formulas[sheet.title].iter_rows(values_only=True), strict=False)
            for number, (row, source) in enumerate(pairs, 1):
                if number > MAX_ROWS + 1:
                    raise SheetError(f"{filename} has more than {MAX_ROWS:,} rows, which is more than I can read.")
                raw.append((number, [
                    NO_SAVED_VALUE if value is None and isinstance(formula, str) and formula.startswith("=") else _clean(value)
                    for value, formula in zip(row, source, strict=False)
                ]))
            if any(any(row) for _, row in raw):
                try:
                    tables.append(_build(filename, sheet.title, raw, strict=False))
                except SheetError as exc:
                    problem = exc  # a cover or notes sheet; only matters if no sheet can be read
    finally:
        values.close()
        formulas.close()
    if not tables:
        raise problem or SheetError(f"{filename} is empty.")
    return tables


# ---------------------------------------------------------------- cells


def parse_number(cell: str) -> Decimal | None:
    """1,234.50, $5, -5, (5.00) and 5%. None for anything that could be read two ways, such as 12,50."""
    text = cell.strip()
    negative = text.startswith("(") and text.endswith(")")
    if negative:
        text = text[1:-1].strip()
    for _ in range(2):  # the sign can come before or after the currency symbol
        if text[:1] in ("-", "−", "+") and not negative:
            negative, text = text[0] != "+", text[1:].strip()
        text = text.strip(_SYMBOLS).strip()
    text = text.removesuffix("%").strip()
    if not _NUMBER.fullmatch(text):
        # openpyxl gives very small or large numbers as 1e-05.
        if not re.fullmatch(r"\d+(?:\.\d+)?e[+-]?\d{1,2}", text, re.I):
            return None
    try:
        value = Decimal(text.replace(",", ""))
    except InvalidOperation:
        return None
    return -value if negative else value


def show(value: Decimal, unit: str = "") -> str:
    """Exact, with thousands separators; at least two decimals once there are any."""
    text = format(value, "f")
    if "." in text:
        whole, part = text.split(".")
        part = part.rstrip("0")
        value = Decimal(f"{whole}.{part.ljust(2, '0')}") if part else Decimal(whole)
    if unit and unit != "%" and value == value.to_integral_value():
        value = value.quantize(Decimal("0.01"))
    body = f"{abs(value):,f}"
    sign = "-" if value < 0 else ""
    return f"{sign}{body}%" if unit == "%" else f"{sign}{unit}{body}"


def _date(cell: str, month_first: bool) -> date | None:
    try:
        if m := _ISO.fullmatch(cell):
            return date(int(m[1]), int(m[2]), int(m[3]))
        if m := _NUMERIC_DATE.fullmatch(cell):
            month, day = (int(m[1]), int(m[2])) if month_first else (int(m[2]), int(m[1]))
            return date(int(m[3]) + (2000 if len(m[3]) == 2 else 0), month, day)
        if (m := _WORD_DATE.fullmatch(cell)) and not (m["d1"] and m["d2"]):
            return date(int(m["y"]), _MONTHS.index(m["m"][:3].lower()) + 1, int(m["d1"] or m["d2"] or 1))
    except ValueError:
        pass
    return None


def column_dates(table: SheetTable, column: int) -> tuple[list[date | None], str]:
    """Dates for each row, and a note when 03/04/2026 could be read either way."""
    pairs = [(int(m[1]), int(m[2])) for row in table.rows if (m := _NUMERIC_DATE.fullmatch(row[column]))]
    day_first, month_first = any(a > 12 for a, _ in pairs), any(b > 12 for _, b in pairs)
    if day_first and month_first:
        raise SheetError(f"{table.headers[column]} mixes day-first and month-first dates, so I can't tell the months apart.")
    note = ""
    if any(a != b for a, b in pairs) and not (day_first or month_first):
        note = f"I read dates in {table.headers[column]} as month first, so 03/04 is March 4."
    return [_date(row[column], not day_first) for row in table.rows], note


def column_kind(table: SheetTable, column: int) -> str:
    cells = [row[column] for row in table.rows if row[column]]
    if not cells:
        return "empty"
    if sum(parse_number(c) is not None for c in cells) * 2 > len(cells):
        return "number"
    if sum(_date(c, True) is not None or _date(c, False) is not None for c in cells) * 2 > len(cells):
        return "date"
    return "text"


# ---------------------------------------------------------------- answering


def _filter_rows(table: SheetTable, item: Filter, notes: list[str]) -> set[int]:
    header, cells = table.headers[item.column], [row[item.column] for row in table.rows]
    if item.test in ("is", "is_not"):
        found: set[int] = set()
        for value in item.values:
            exact = {i for i, c in enumerate(cells) if c.casefold() == value.casefold()}
            if not exact and (number := parse_number(value)) is not None:
                exact = {i for i, c in enumerate(cells) if parse_number(c) == number}
            if not exact and value.strip():
                pattern = _count_term_pattern(value)
                exact = {i for i, c in enumerate(cells) if pattern.search(c.casefold())}
            if not exact:
                seen = [v for v, _ in Counter(c for c in cells if c).most_common()]
                raise SheetError(f"I don't see \"{value}\" in the {header} column of {table.label}. It has: {names(seen)}.")
            found |= exact
        return found if item.test == "is" else set(range(len(cells))) - found
    if item.test == "in_period":
        days, note = column_dates(table, item.column)
        if note:
            notes.append(note)
        _report_unread(table, item.column, [i for i, d in enumerate(days) if d is None and cells[i]], "a date", notes)
        kept = {i for i, d in enumerate(days) if d and any(_in_period(d, v) for v in item.values)}
        years = sorted({days[i].year for i in kept})
        if len(years) > 1 and any(len(v) == 2 for v in item.values):
            notes.append(f"That covers {names(map(_say_period, item.values))} of {names(map(str, years))}.")
        return kept
    limit = parse_number(item.values[0])
    if limit is None:
        raise SheetError(f"I couldn't read \"{item.values[0]}\" as a number.")
    numbers = [parse_number(c) for c in cells]
    _report_unread(table, item.column, [i for i, n in enumerate(numbers) if n is None and cells[i]], "a number", notes)
    checks = {"above": lambda n: n > limit, "below": lambda n: n < limit,
              "at_least": lambda n: n >= limit, "at_most": lambda n: n <= limit}
    return {i for i, n in enumerate(numbers) if n is not None and checks[item.test](n)}


def _in_period(day: date, period: str) -> bool:
    """2026, 2026-01, 2026-01-15, 01 (any year), or start..end."""
    if ".." in period:
        start, end = period.split("..", 1)
        return start <= day.isoformat()[:len(start)] and day.isoformat()[:len(end)] <= end
    if len(period) == 2:
        return f"{day.month:02d}" == period
    return day.isoformat().startswith(period)


def valid_period(period: str) -> bool:
    one = r"\d{4}(?:-(?:0[1-9]|1[0-2])(?:-(?:0[1-9]|[12]\d|3[01]))?)?"
    return bool(re.fullmatch(rf"{one}(?:\.\.{one})?|0[1-9]|1[0-2]", period))


def _say_period(period: str) -> str:
    if ".." in period:
        return " to ".join(map(_say_period, period.split("..", 1)))
    if len(period) == 2:
        return _MONTHS[int(period) - 1].title()
    if len(period) == 7:
        return f"{_MONTHS[int(period[5:]) - 1].title()} {period[:4]}"
    return period


def _report_unread(table: SheetTable, column: int, rows: list[int], what: str, notes: list[str]) -> None:
    if rows:
        shown = table.rows[rows[0]][column]
        shown = shown if len(shown) <= 40 else shown[:40] + "…"
        numbers = [table.numbers[i] for i in rows]
        notes.append(f"{_rows(numbers)} had something other than {what} in {table.headers[column]} "
                     f"(\"{shown}\"), so I left {_them(numbers)} out.")


def describe_filters(table: SheetTable, filters: tuple[Filter, ...]) -> str:
    words = {"is": "is", "is_not": "is not", "above": "is above", "below": "is below",
             "at_least": "is at least", "at_most": "is at most", "in_period": "is in"}
    parts = []
    for item in filters:
        values = [_say_period(v) if item.test == "in_period" else v for v in item.values]
        parts.append(f"{table.headers[item.column]} {words[item.test]} {' or '.join(values)}")
    return " and ".join(parts)


def _unit(table: SheetTable, column: int, rows: list[int]) -> str:
    cells = [table.rows[i][column] for i in rows]
    units = {next((s for s in _SYMBOLS + "%" if s in c), "") for c in cells if parse_number(c) is not None}
    if len(units - {""}) > 1:
        raise SheetError(f"{table.headers[column]} mixes {names(sorted(units - {''}))}, so I can't put those numbers together.")
    return next(iter(units - {""}), "")


def _calculate(op: Op, values: list[Decimal]) -> Decimal:
    if op == "average":
        # Division can go on forever, so an average is rounded to two decimals.
        return (sum(values, Decimal(0)) / len(values)).quantize(Decimal("0.01"), ROUND_HALF_UP)
    return sum(values, Decimal(0)) if op == "sum" else min(values) if op == "min" else max(values)


def answer(table: SheetTable, query: Query, *, max_lines: int = 15) -> Answer:
    with localcontext(Context(prec=60)):
        return _answer(table, query, max_lines)


def _answer(table: SheetTable, query: Query, max_lines: int) -> Answer:
    notes = list(table.notes)
    keep = set(range(len(table.rows)))
    for item in query.filters:
        keep &= _filter_rows(table, item, notes)
    rows = sorted(keep)
    where = f", where {describe_filters(table, query.filters)}" if query.filters else ""
    source = f"From {table.label}, {len(rows):,} of {len(table.rows):,} rows."
    if not rows:
        return Answer(f"No rows match{where}.", [], source, _unique(notes))
    if query.op == "rows":
        return _list_rows(table, query, rows, where, source, notes, max_lines)

    values: dict[int, Decimal] = {}
    unit, header = "", "rows"
    if query.op != "count":
        assert query.column is not None
        header = table.headers[query.column]
        cells = {i: table.rows[i][query.column] for i in rows}
        values = {i: n for i, c in cells.items() if (n := parse_number(c)) is not None}
        _report_unread(table, query.column, [i for i, c in cells.items() if c and i not in values], "a number", notes)
        if blank := [table.numbers[i] for i, c in cells.items() if not c]:
            notes.append(f"{_rows(blank)} had nothing in {header}.")
        if not values:
            raise SheetError(f"There are no numbers in the {header} column of {table.label}{where}.")
        unit = _unit(table, query.column, rows)
        rows = [i for i in rows if i in values]
    word = {"sum": "Total", "average": "Average", "min": "Lowest", "max": "Highest", "count": "Number of"}[query.op]

    def value_of(members: list[int]) -> Decimal:
        return Decimal(len(members)) if query.op == "count" else _calculate(query.op, [values[i] for i in members])

    overall = value_of(rows)
    if query.group is None:
        lines = []
        if query.op in ("min", "max"):
            match = next(i for i in rows if values[i] == overall)
            lines = [f"Row {table.numbers[match]}: {_say_row(table, match)}"]
        return Answer(f"{word} {header}{where}: {show(overall, unit)}", lines, source, _unique(notes),
                      [[f"{word} {header}"], [overall]])

    group_header, groups, shortened = table.headers[query.group], {}, False
    if query.group_as == "value":
        for i in rows:
            cell = table.rows[i][query.group] or "(blank)"
            groups.setdefault(cell.casefold(), (cell, []))[1].append(i)
        found = [(label, value_of(members)) for label, members in groups.values()]
        found.sort(key=lambda pair: (pair[1] if query.op == "min" else -pair[1], pair[0].casefold()))
        shortened = bool(query.limit and query.limit < len(found))
        found = found[:query.limit or None]
    else:
        days, note = column_dates(table, query.group)
        if note:
            notes.append(note)
        if undated := [i for i in rows if days[i] is None]:
            _report_unread(table, query.group, undated, "a date", notes)
            rows = [i for i in rows if days[i]]
        if not rows:
            raise SheetError(f"There are no dates I can read in the {group_header} column of {table.label}.")
        for i in rows:
            groups.setdefault(days[i].isoformat()[:7 if query.group_as == "month" else 4], []).append(i)
        found = [(_say_period(key), value_of(groups[key])) for key in sorted(groups)]
        overall = value_of(rows)
        group_header = query.group_as
    out: list[list[object]] = [[group_header.capitalize() if query.group_as != "value" else group_header, f"{word} {header}"]]
    lines, previous = [], None
    for label, value in found:
        line, row = f"{label}: {show(value, unit)}", [label, value]
        if query.change:
            row.append("" if previous is None else value - previous)
            if previous is not None:
                line += f" ({_say_change(value - previous, unit)})"
            previous = value
        lines.append(line)
        out.append(row)
    if query.change:
        out[0].append("Change")
    if len(lines) > max_lines:
        lines = lines[:max_lines] + [f"and {len(found) - max_lines} more"]
    if query.op in ("sum", "count") and len(found) > 1 and not shortened:
        lines.append(f"All together: {show(overall, unit)}")
    top = f"Top {len(found)}: " if shortened else ""
    return Answer(f"{top}{word} {header} by {group_header}{where}:", lines, source, _unique(notes), out)


def _unique(notes: list[str]) -> list[str]:
    return list(dict.fromkeys(notes))


def _say_change(delta: Decimal, unit: str) -> str:
    return "no change" if not delta else f"{'up' if delta > 0 else 'down'} {show(abs(delta), unit)}"


def _say_row(table: SheetTable, index: int) -> str:
    return ", ".join(f"{h}: {c}" for h, c in list(zip(table.headers, table.rows[index], strict=True))[:8] if c)


def _list_rows(table: SheetTable, query: Query, rows: list[int], where: str, source: str, notes: list[str], max_lines: int) -> Answer:
    title = f"{len(rows):,} matching rows{where}:" if len(rows) != 1 else f"1 matching row{where}:"
    if query.column is not None and query.limit:
        numbers = {i: n for i in rows if (n := parse_number(table.rows[i][query.column])) is not None}
        _unit(table, query.column, rows)
        _report_unread(table, query.column, [i for i in rows if table.rows[i][query.column] and i not in numbers], "a number", notes)
        rows = sorted(numbers, key=lambda i: (-numbers[i], i))[:query.limit]
        title = f"Top {len(rows)} by {table.headers[query.column]}{where}:"
    lines = [f"Row {table.numbers[i]}: {_say_row(table, i)}" for i in rows[:max_lines]]
    if len(rows) > max_lines:
        lines.append(f"and {len(rows) - max_lines} more")
    out: list[list[object]] = [list(table.headers), *(list(table.rows[i]) for i in rows)]
    return Answer(title, lines, source, _unique(notes), out)


# ---------------------------------------------------------------- comparing two files


def _same(a: str, b: str) -> bool:
    return a.casefold() == b.casefold() or ((n := parse_number(a)) is not None and n == parse_number(b))


def _key_column(old: SheetTable, new: SheetTable, shared: list[tuple[int, int]]) -> tuple[int, int] | None:
    """A column that names each row once in both files. A number only counts when its name says it is an ID."""
    def unique(table: SheetTable, column: int) -> bool:
        cells = [row[column].casefold() for row in table.rows]
        return all(cells) and len(set(cells)) == len(cells)

    usable = [pair for pair in shared if unique(old, pair[0]) and unique(new, pair[1])]
    ids = [pair for pair in usable if _ID_HEADER.search(old.headers[pair[0]])]
    plain = [pair for pair in usable if column_kind(old, pair[0]) != "number" and column_kind(new, pair[1]) != "number"]
    return next(iter(ids or plain), None)


def compare(old: SheetTable, new: SheetTable, *, max_lines: int = 8) -> Answer:
    by_name = {h.casefold(): i for i, h in enumerate(new.headers)}
    shared = [(i, by_name[h.casefold()]) for i, h in enumerate(old.headers) if h.casefold() in by_name]
    if not shared:
        raise SheetError(f"{old.label} and {new.label} have no column names in common, so I can't compare them.")
    notes = [f"{t.label}: {note}" for t in (old, new) for note in t.notes]
    for table, other in ((old, new), (new, old)):
        theirs = {h.casefold() for h in other.headers}
        if only := [h for h in table.headers if h.casefold() not in theirs]:
            notes.append(f"Only {table.label} has: {names(only)}.")
    source = f"Compared {old.label} ({len(old.rows):,} rows) with {new.label} ({len(new.rows):,} rows)"
    out: list[list[object]] = [["What", "Row", "Column", "Before", "After"]]
    changed: list[str] = []
    key = _key_column(old, new, shared)
    if key:
        source += f", matching rows by {old.headers[key[0]]}."
        before = {row[key[0]].casefold(): row for row in old.rows}
        after = {row[key[1]].casefold(): row for row in new.rows}
        added = [row[key[1]] for k, row in after.items() if k not in before]
        removed = [row[key[0]] for k, row in before.items() if k not in after]
        for k, row in before.items():
            if k not in after:
                continue
            cells = [(old.headers[i], row[i], after[k][j]) for i, j in shared if not _same(row[i], after[k][j])]
            if cells:
                changed.append(f"{row[key[0]]}: " + "; ".join(f"{h} {a or '(blank)'} → {b or '(blank)'}" for h, a, b in cells))
                out += [["changed", row[key[0]], h, a, b] for h, a, b in cells]
    else:
        source += "."
        notes.append("No column names each row only once, so an edited row shows up as one removed and one added.")
        a = Counter(tuple(row[i] for i, _ in shared) for row in old.rows)
        b = Counter(tuple(row[j] for _, j in shared) for row in new.rows)
        added = [", ".join(filter(None, row)) for row in (b - a).elements()]
        removed = [", ".join(filter(None, row)) for row in (a - b).elements()]
    out += [["added", row, "", "", ""] for row in added] + [["removed", row, "", "", ""] for row in removed]
    lines = []
    for word, items in (("changed", changed), ("added", added), ("removed", removed)):
        lines += [f"{word.capitalize()}: {item}" for item in items[:max_lines]]
        if len(items) > max_lines:
            lines.append(f"and {len(items) - max_lines} more {word}")
    if not lines:
        return Answer("Nothing changed in the columns both files share.", [], source, notes)
    return Answer(f"{len(changed):,} changed, {len(added):,} added, {len(removed):,} removed:", lines, source, notes, out)
