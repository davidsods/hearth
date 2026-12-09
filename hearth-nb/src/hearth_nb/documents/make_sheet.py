"""Constrained spreadsheet schema and deterministic .xlsx/.csv writer (HEA-113).

The model only fills these schemas; code decides cell types and formulas.
Libraries: ``openpyxl`` (MIT), stdlib ``csv``, ``pydantic`` (MIT).
"""

from __future__ import annotations

import csv
import math
import re
from datetime import date
from pathlib import Path
from typing import Literal

from openpyxl import Workbook
from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
from openpyxl.utils import get_column_letter
from pydantic import BaseModel, ConfigDict, Field, model_validator

from hearth_nb.documents.sheets import SHEET_MAX_COLUMNS, SHEET_MAX_ROWS, TableData

Cell = bool | int | float | str | date | None
_NUMERIC = ("number", "currency")
_PLAIN_NUMBER = re.compile(r"-?\$?(0|[1-9]\d{0,2}(,\d{3})+|[1-9]\d*)(\.\d+)?")
_ISO_DAY = re.compile(r"\d{4}-\d{2}-\d{2}( 00:00:00)?")
_FORMULA_TEXT = re.compile(r"[\s\x00-\x1f\x7f-\x9f]*[=+@-]")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Formula(_Strict):
    op: Literal["sum", "difference", "product", "average"]
    columns: list[str] = Field(min_length=1)


class Column(_Strict):
    name: str = Field(min_length=1, max_length=200)
    type: Literal["text", "number", "currency", "date", "boolean"] = "text"
    formula: Formula | None = None


def typed_value(value: Cell, kind: str) -> object:
    """Coerce one model/file value to the column type, or raise ValueError."""
    if value is None or value == "":
        return None
    if kind in _NUMERIC:
        if isinstance(value, str):
            value = float(value.replace(",", "").replace("$", "").strip())
        if isinstance(value, bool) or not math.isfinite(value):
            raise ValueError(f"not a number: {value!r}")
        return int(value) if value == int(value) else value
    if kind == "date":
        return date.fromisoformat(str(value)[:10])
    if kind == "boolean":
        if str(value).lower() not in ("true", "false"):
            raise ValueError(f"not true/false: {value!r}")
        return str(value).lower() == "true"
    return ILLEGAL_CHARACTERS_RE.sub("", str(value))


class Sheet(_Strict):
    name: str = Field(default="Sheet1", max_length=100)
    columns: list[Column] = Field(min_length=1, max_length=SHEET_MAX_COLUMNS)
    rows: list[list[Cell]] = Field(default_factory=list, max_length=SHEET_MAX_ROWS)
    totals: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def _check(self) -> Sheet:
        seen: dict[str, str] = {}
        for col in self.columns:
            if col.name in seen:
                raise ValueError(f"duplicate column {col.name!r}")
            for ref in col.formula.columns if col.formula else []:
                # Only earlier numeric columns, so formulas can never be circular.
                if seen.get(ref) not in _NUMERIC:
                    raise ValueError(f"formula needs an earlier number column, got {ref!r}")
            seen[col.name] = "number" if col.formula else col.type
            if col.formula and col.type not in _NUMERIC:
                col.type = "number"
        for name in self.totals:
            if seen.get(name) not in _NUMERIC:
                raise ValueError(f"cannot total {name!r}")
        for row in self.rows:
            if len(row) != len(self.columns):
                raise ValueError("every row needs one value per column (null for formulas)")
            for i, col in enumerate(self.columns):
                row[i] = None if col.formula else typed_value(row[i], col.type)  # type: ignore[call-overload]
        return self


class Spec(_Strict):
    title: str = Field(min_length=1, max_length=80)
    sheets: list[Sheet] = Field(min_length=1, max_length=5)


class Operation(_Strict):
    op: Literal["add_column", "rename_column", "add_rows", "add_totals"]
    name: str = ""
    new_name: str = ""
    type: Literal["text", "number", "currency", "date", "boolean"] = "text"
    formula: Formula | None = None
    values: list[Cell] = Field(default_factory=list)
    rows: list[list[Cell]] = Field(default_factory=list)


class Edit(_Strict):
    operations: list[Operation] = Field(min_length=1, max_length=10)


def apply_edit(spec: Spec, edit: Edit) -> Spec:
    """Return a new validated spec (first sheet edited); the input is not modified."""
    data = spec.model_dump(mode="json")
    sheet = data["sheets"][0]
    cols, rows = sheet["columns"], sheet["rows"]
    for op in edit.operations:
        names = [c["name"] for c in cols]
        if op.op == "add_column":
            if not op.name or len(op.values) > len(rows):
                raise ValueError("add_column needs a name and at most one value per row")
            formula = op.formula.model_dump() if op.formula else None
            cols.append({"name": op.name, "type": op.type, "formula": formula})
            for i, row in enumerate(rows):
                row.append(op.values[i] if i < len(op.values) else None)
        elif op.op == "rename_column":
            if op.name not in names or not op.new_name:
                raise ValueError(f"no column {op.name!r} to rename")
            for col in cols:
                if col["name"] == op.name:
                    col["name"] = op.new_name
                if col["formula"]:
                    refs = col["formula"]["columns"]
                    col["formula"]["columns"] = [op.new_name if r == op.name else r for r in refs]
            sheet["totals"] = [op.new_name if t == op.name else t for t in sheet["totals"]]
        elif op.op == "add_rows":
            if not op.rows:
                raise ValueError("add_rows needs rows")
            rows.extend(op.rows)
        else:
            if any(r and str(r[0]).strip().lower().startswith("total") for r in rows):
                raise ValueError("the sheet already has a totals row")
            numeric = [c["name"] for c in cols if c["type"] in _NUMERIC]
            sheet["totals"] = [op.name] if op.name else numeric
            if not sheet["totals"]:
                raise ValueError("there are no number columns to total")
    return Spec.model_validate(data)


def spec_from_table(title: str, table: TableData) -> Spec:
    """Re-type the HEA-89 reader's string grid so edits keep numbers as numbers."""
    columns = []
    for i, header in enumerate(table.headers):
        values = [r[i].strip() for r in table.rows if r[i].strip()]
        kind = "text"
        if values and all(_PLAIN_NUMBER.fullmatch(v) for v in values):
            kind = "currency" if all("$" in v for v in values) else "number"
        elif values and all(_ISO_DAY.fullmatch(v) for v in values):
            kind = "date"
        name = header if header not in table.headers[:i] else f"{header} ({i + 1})"
        columns.append(Column(name=name[:200], type=kind))
    return Spec(title=title[:80] or "Spreadsheet", sheets=[Sheet(columns=columns, rows=[list(r) for r in table.rows])])


def _computed_rows(sheet: Sheet) -> list[list[object]]:
    """Rows with formula columns and the totals row evaluated (CSV has no formulas)."""
    index = {c.name: i for i, c in enumerate(sheet.columns)}
    out: list[list[object]] = []
    for source in sheet.rows:
        row: list[object] = list(source)
        for i, col in enumerate(sheet.columns):
            if col.formula:
                nums = [row[index[n]] or 0 for n in col.formula.columns]
                op = col.formula.op
                if op == "difference":
                    row[i] = nums[0] - sum(nums[1:])
                elif op == "product":
                    row[i] = math.prod(nums)
                else:
                    row[i] = sum(nums) / (len(nums) if op == "average" else 1)
        out.append(row)
    if sheet.totals and sheet.rows:
        total: list[object] = [sum(r[i] or 0 for r in out) if c.name in sheet.totals else None
                               for i, c in enumerate(sheet.columns)]
        total[0] = "Total" if total[0] is None else total[0]
        out.append(total)
    return out


def _safe_text(value: object, *, for_csv: bool = False) -> object:
    # Spreadsheet apps can trim leading whitespace and controls before reading a formula.
    if isinstance(value, str) and (_FORMULA_TEXT.match(value) or (for_csv and value.startswith(("\t", "\r")))):
        return "'" + value
    return value


def _put(ws, row: int, column: int, value: object) -> None:
    cell = ws.cell(row=row, column=column, value=_safe_text(value))
    if isinstance(value, str):
        cell.data_type = "s"  # text such as "=HYPERLINK(...)" is never a formula


def write_xlsx(spec: Spec, path: Path) -> None:
    book = Workbook()
    book.remove(book.active)
    for sheet in spec.sheets:
        ws = book.create_sheet(re.sub(r"[\[\]:*?/\\\x00-\x1f]", " ", sheet.name)[:31].strip() or "Sheet")
        letter = {c.name: get_column_letter(i) for i, c in enumerate(sheet.columns, 1)}
        for i, col in enumerate(sheet.columns, 1):
            _put(ws, 1, i, ILLEGAL_CHARACTERS_RE.sub("", col.name))
            ws.column_dimensions[get_column_letter(i)].width = max(12, min(40, len(col.name) + 2))
        for r, row in enumerate(sheet.rows, 2):
            for i, col in enumerate(sheet.columns, 1):
                if col.formula:
                    refs = [f"{letter[n]}{r}" for n in col.formula.columns]
                    joiner = {"difference": "-", "product": "*"}.get(col.formula.op)
                    func = "SUM" if col.formula.op == "sum" else "AVERAGE"
                    ws.cell(r, i, "=" + (joiner.join(refs) if joiner else f"{func}({','.join(refs)})"))
                else:
                    _put(ws, r, i, row[i - 1])
        last = len(sheet.rows) + 1
        if sheet.totals and sheet.rows:
            if sheet.columns[0].name not in sheet.totals:
                _put(ws, last + 1, 1, "Total")
            for name in sheet.totals:
                ws[f"{letter[name]}{last + 1}"] = f"=SUM({letter[name]}2:{letter[name]}{last})"
        formats = {"currency": '"$"#,##0.00', "date": "yyyy-mm-dd"}
        for col in sheet.columns:
            if col.type in formats:
                for cell in ws[letter[col.name]][1:]:
                    cell.number_format = formats[col.type]
    book.save(path)


def write_csv(sheet: Sheet, path: Path) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerow([_safe_text(c.name, for_csv=True) for c in sheet.columns])
        writer.writerows([[_safe_text(v, for_csv=True) for v in row] for row in _computed_rows(sheet)])
