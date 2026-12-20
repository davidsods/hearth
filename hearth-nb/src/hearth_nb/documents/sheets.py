"""Local CSV/XLSX parse and deterministic aggregate answers (HEA-89).

Libraries: stdlib ``csv`` and ``openpyxl`` (MIT) read-only with ``data_only=True``.
Formulas are never evaluated; macro-enabled ``.xlsm`` files are rejected.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Literal

from hearth_nb.documents.extract import classify_document
from hearth_nb.documents.limits import COULD_NOT_READ, user_message_for_reason
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.documents.types import InboundDocument

logger = logging.getLogger(__name__)

SHEET_MAX_ROWS = 5_000
SHEET_MAX_COLUMNS = 64
SHEET_SAMPLE_ROWS = 5
SHEET_MAX_CELL_CHARS = 32_768
# Keep stored JSON below get_thread_document's read cap (1.5M chars).
SHEET_MAX_STORED_JSON_CHARS = 1_200_000

SHEET_GRID_TOO_LARGE = "That spreadsheet is too large to read."

SheetOp = Literal["sum", "mean", "min", "max", "count", "group_max"]

_COL_LETTER = re.compile(r"\bcolumn\s+([A-Za-z]{1,3})\b", re.IGNORECASE)
_QUOTED = re.compile(r'"([^"]+)"|\'([^\']+)\'')
_SUM = re.compile(r"\b(?:total|sum)\b", re.IGNORECASE)
_MEAN = re.compile(r"\b(?:mean|average|avg)\b", re.IGNORECASE)
_MIN = re.compile(r"\b(?:min|minimum|lowest|least)\b", re.IGNORECASE)
_MAX = re.compile(r"\b(?:max|maximum|highest|most)\b", re.IGNORECASE)
_COUNT = re.compile(r"\b(?:how many|count|number of)\s+rows?\b", re.IGNORECASE)
# "how many gadgets are listed?" counts rows that mention the named item.
_FILTERED_COUNT = re.compile(
    r"(?:^|[.?!]\s+)(?:(?:please|kindly)\s+)?(?:(?:can|could|would)\s+you\s+)?(?:please\s+)?"
    r"(?:tell\s+me\s+)?(?:how\s+many|number\s+of|count(?:\s+the)?)\s+(?:of\s+the\s+)?(?:the\s+)?"
    r"(?P<item>(?!(?:are|were|is)\b)[\w-]+(?:\s+(?!(?:are|were|is)\b)[\w-]+)?)\s+"
    r"(?:(?:are|were|is)\s+)?(?:listed|shown|included)"
    r"(?:\s+(?:here|there))?(?:\s+(?:in|on)\s+(?:this|the|that)\s+"
    r"(?:spreadsheet|sheet|file|table|workbook|xlsx|csv))?"
    r"(?:\s+in\s+(?:the\s+)?(?P<column>\"[^\"]+\"|'[^']+'|\u201c[^\u201d]+\u201d|[^\"'\u201c\u201d?]+?)\s+column)?"
    r"\s*[?.!]*\s*$",
    re.IGNORECASE,
)
# Classify each clause independently so a skipped count cannot veto a later request,
# or leak an aggregate keyword (e.g. "Total") to the legacy matcher.
_COUNT_NEGATED = re.compile(
    r"\b(?:do\s+not|don['\u2019]?t|never|skip|stop|avoid)[\s,]+(?!forget\b)"
    r"(?:[\w,]+[\s,]+){0,8}?(?:count(?:ing)?|how\s+many|number\s+of)\b",
    re.IGNORECASE,
)
_COUNT_QUESTION = re.compile(
    r"(?:^|[.?!;]\s+)(?:(?:please|kindly)\s+)?(?:(?:can|could|would)\s+you\s+)?"
    r"(?:please\s+)?(?:tell\s+me\s+)?(?:how\s+many|number\s+of)\b",
    re.IGNORECASE,
)
_CLAUSE_BREAK = re.compile(r"(?<=[.?!;])\s+")
_USE_ARTICLE = re.compile(r"^use\s+(?:the|this|that)\s+article[.!?;]?$", re.IGNORECASE)
_FILTERED_COUNT_GENERIC = frozenset(
    {
        "row", "rows", "column", "columns", "item", "items", "entry", "entries",
        "record", "records", "thing", "things", "line", "lines", "people", "result", "results",
    }
)
_GROUP_MAX = re.compile(
    r"\bwhich\s+(.+?)\s+had\s+the\s+(?:most|highest|max(?:imum)?)\s+(.+?)\s*\??\s*$",
    re.IGNORECASE,
)
_JSON_OP = re.compile(r"\{[^{}]*\"op\"\s*:\s*\"[^\"]+\"[^{}]*\}", re.DOTALL)

_XLSM_SUFFIXES = frozenset({".xlsm", ".xlsb"})


@dataclass(frozen=True, slots=True)
class TableData:
    headers: tuple[str, ...]
    rows: tuple[tuple[str, ...], ...]

    @property
    def row_count(self) -> int:
        return len(self.rows)

    @property
    def column_count(self) -> int:
        if self.headers:
            return len(self.headers)
        if self.rows:
            return len(self.rows[0])
        return 0


@dataclass(frozen=True, slots=True)
class TabularParseResult:
    ok: bool
    kind: str
    table: TableData | None
    summary: str
    reason: str
    user_message: str


@dataclass(frozen=True, slots=True)
class SheetQuery:
    op: SheetOp
    column_index: int
    group_column_index: int | None = None
    match_text: str | None = None


@dataclass(frozen=True, slots=True)
class SheetComputeResult:
    label: str
    value: float | int | str
    detail: str


def is_macro_spreadsheet(filename: str) -> bool:
    return Path(filename or "").suffix.lower() in _XLSM_SUFFIXES


def _sheet_request_text(text: str) -> str:
    clauses = _CLAUSE_BREAK.split((text or "").strip())
    if any(_USE_ARTICLE.fullmatch(clause) for clause in clauses):
        return ""
    return " ".join(clause for clause in clauses if not _COUNT_NEGATED.search(clause))


def user_message_requests_sheet_aggregate(text: str) -> bool:
    stripped = _sheet_request_text(text)
    if not stripped:
        return False
    if _GROUP_MAX.search(stripped):
        return True
    if _COUNT.search(stripped) or _filtered_count_item(stripped) is not None:
        return True
    if _COUNT_QUESTION.search(stripped):
        return False
    lowered = stripped.lower()
    if "column" in lowered and any(
        token in lowered for token in ("total", "sum", "mean", "average", "min", "max", "count")
    ):
        return True
    return any(pat.search(stripped) for pat in (_SUM, _MEAN, _MIN, _MAX))


def column_letter_to_index(letter: str) -> int | None:
    token = (letter or "").strip().upper()
    if not token or not token.isalpha():
        return None
    index = 0
    for ch in token:
        index = index * 26 + (ord(ch) - ord("A") + 1)
    return index - 1


def _sanitize_cell(value: object) -> str:
    text = "" if value is None else str(value)
    return sanitize_document_text(text.replace("\x00", ""))


def parse_numeric_cell(value: str) -> float | None:
    raw = (value or "").strip()
    if not raw or raw.startswith("="):
        return None
    cleaned = raw.replace(",", "")
    for sym in ("$", "€", "£", "%"):
        cleaned = cleaned.replace(sym, "")
    cleaned = cleaned.strip()
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _pad_row(cells: list[str], width: int) -> tuple[str, ...]:
    if width < 1:
        width = len(cells)
    row = [_sanitize_cell(c) for c in cells[:width]]
    while len(row) < width:
        row.append("")
    return tuple(row)


def _headers_from_first_row(first: list[str], width: int) -> tuple[str, ...]:
    headers = _pad_row(first, width)
    if all(h.strip() for h in headers):
        return headers
    return tuple(chr(ord("A") + i) for i in range(width))


def _table_limits_ok(row_count: int, col_count: int) -> bool:
    return row_count <= SHEET_MAX_ROWS and col_count <= SHEET_MAX_COLUMNS


def parse_tabular_file(
    path: Path,
    *,
    filename: str,
    mime_type: str | None,
    max_bytes: int,
) -> TabularParseResult:
    display = Path(filename or path.name).name
    if is_macro_spreadsheet(display):
        return TabularParseResult(
            ok=False,
            kind="",
            table=None,
            summary="",
            reason="unsupported",
            user_message=COULD_NOT_READ,
        )
    kind = classify_document(filename, mime_type)
    if kind not in {"csv", "xlsx"}:
        return TabularParseResult(
            ok=False,
            kind=kind or "",
            table=None,
            summary="",
            reason="unsupported",
            user_message="",
        )
    try:
        size = path.stat().st_size
    except OSError:
        return TabularParseResult(
            ok=False,
            kind=kind,
            table=None,
            summary="",
            reason="corrupt",
            user_message=user_message_for_reason("corrupt", max_bytes=max_bytes),
        )
    if size > max_bytes:
        return TabularParseResult(
            ok=False,
            kind=kind,
            table=None,
            summary="",
            reason="oversize",
            user_message=user_message_for_reason("oversize", max_bytes=max_bytes),
        )
    try:
        if kind == "csv":
            table = _read_csv(path)
        else:
            table = _read_xlsx(path)
    except Exception as exc:
        logger.info("tabular parse failed error_type=%s", type(exc).__name__)
        return TabularParseResult(
            ok=False,
            kind=kind,
            table=None,
            summary="",
            reason="corrupt",
            user_message=user_message_for_reason("corrupt", max_bytes=max_bytes),
        )
    if table is None:
        return TabularParseResult(
            ok=False,
            kind=kind,
            table=None,
            summary="",
            reason="empty",
            user_message=COULD_NOT_READ,
        )
    if not _table_limits_ok(table.row_count, table.column_count):
        return TabularParseResult(
            ok=False,
            kind=kind,
            table=None,
            summary="",
            reason="oversize",
            user_message=SHEET_GRID_TOO_LARGE,
        )
    summary = build_table_summary(table)
    return TabularParseResult(
        ok=True,
        kind=kind,
        table=table,
        summary=summary,
        reason="ok",
        user_message="",
    )


def _csv_text_from_path(path: Path) -> str:
    raw = path.read_bytes()
    if b"\x00" in raw:
        raise OSError("binary csv")
    return raw.decode("utf-8", errors="replace")


def _non_empty_csv_rows(path: Path, *, max_rows: int | None = None) -> list[list[str]]:
    """RFC 4180 rows via one csv.reader over the whole decoded file."""
    limit = max_rows if max_rows is not None else SHEET_MAX_ROWS + 1
    rows_out: list[list[str]] = []
    for row in csv.reader(io.StringIO(_csv_text_from_path(path))):
        if not any(cell.strip() for cell in row):
            continue
        rows_out.append(row)
        if len(rows_out) > limit:
            break
    return rows_out


def csv_data_row_count(path: Path) -> int:
    """Count non-empty data rows after the header row (for sheets extract limits)."""
    rows_out = len(_non_empty_csv_rows(path, max_rows=SHEET_MAX_ROWS + 2))
    return max(0, rows_out - 1)


def _read_csv(path: Path) -> TableData | None:
    try:
        rows_raw = _non_empty_csv_rows(path)
    except OSError:
        return None
    rows_out: list[list[str]] = []
    for row in rows_raw:
        rows_out.append([_sanitize_cell(c) for c in row])
        if len(rows_out) > SHEET_MAX_ROWS + 1:
            break
    if not rows_out:
        return None
    width = max(len(r) for r in rows_out)
    headers = _headers_from_first_row(rows_out[0], width)
    body = tuple(_pad_row(r, width) for r in rows_out[1:])
    if not body and len(rows_out) == 1:
        body = ()
    return TableData(headers=headers, rows=body)


def _read_xlsx(path: Path) -> TableData | None:
    from openpyxl import load_workbook

    workbook = load_workbook(path, read_only=True, data_only=True)
    try:
        sheet = workbook.active
        if sheet is None:
            return None
        rows_out: list[list[str]] = []
        for row in sheet.iter_rows(values_only=True):
            cells = [c for c in row]
            if not any(c is not None and str(c).strip() for c in cells):
                continue
            rows_out.append([_sanitize_cell(c) for c in cells])
            if len(rows_out) > SHEET_MAX_ROWS + 1:
                break
    finally:
        workbook.close()
    if not rows_out:
        return None
    width = max(len(r) for r in rows_out)
    headers = _headers_from_first_row(rows_out[0], width)
    body = tuple(_pad_row(r, width) for r in rows_out[1:])
    return TableData(headers=headers, rows=body)


def build_table_summary(table: TableData) -> str:
    lines = [
        f"rows={table.row_count}",
        f"columns={table.column_count}",
        "headers: " + ", ".join(
            f"{chr(ord('A') + i)}={h}" for i, h in enumerate(table.headers)
        ),
    ]
    sample = table.rows[:SHEET_SAMPLE_ROWS]
    if sample:
        lines.append("sample:")
        lines.append(" | ".join(table.headers))
        for row in sample:
            lines.append(" | ".join(row))
    return sanitize_document_text("\n".join(lines))


def build_spreadsheet_handle_summary(
    *, filename: str, table: TableData, handle: str = "thread"
) -> str:
    """Metadata-only summary for prompts when SHEETS is on (no data rows)."""
    safe_name = Path(filename or "spreadsheet").name
    lines = [
        f"SPREADSHEET_HANDLE={handle}",
        f"filename={safe_name}",
        f"rows={table.row_count}",
        f"columns={table.column_count}",
        "headers: " + ", ".join(
            f"{chr(ord('A') + i)}={h}" for i, h in enumerate(table.headers)
        ),
        "Cell values are not inlined. Call query_spreadsheet for totals, averages, "
        "min/max, counts, and other answers from this file.",
    ]
    return sanitize_document_text("\n".join(lines))


class SpreadsheetStoreError(Exception):
    """Stored grid rejected (oversize payload or cell); carries a user-facing message."""

    def __init__(self, user_message: str) -> None:
        super().__init__(user_message)
        self.user_message = user_message


def validate_table_for_storage(table: TableData) -> None:
    """Reject tables that would exceed SQLite body_json limits at write time."""
    for row in table.rows:
        for cell in row:
            if len(cell) > SHEET_MAX_CELL_CHARS:
                raise SpreadsheetStoreError(SHEET_GRID_TOO_LARGE)
    payload = table_to_payload(table)
    serialized = json.dumps({"segments": ["x"], "table": payload}, ensure_ascii=False)
    if len(serialized) > SHEET_MAX_STORED_JSON_CHARS:
        raise SpreadsheetStoreError(SHEET_GRID_TOO_LARGE)


def table_to_payload(table: TableData) -> dict[str, object]:
    return {
        "headers": list(table.headers),
        "rows": [list(row) for row in table.rows],
    }


def table_from_payload(payload: dict[str, object]) -> TableData:
    raw_headers = payload.get("headers")
    raw_rows = payload.get("rows")
    if not isinstance(raw_headers, list) or not all(isinstance(h, str) for h in raw_headers):
        raise ValueError("invalid table headers")
    if not isinstance(raw_rows, list):
        raise ValueError("invalid table rows")
    rows: list[tuple[str, ...]] = []
    for item in raw_rows:
        if not isinstance(item, list) or not all(isinstance(c, str) for c in item):
            raise ValueError("invalid table row")
        rows.append(tuple(item))
    return TableData(headers=tuple(raw_headers), rows=tuple(rows))


def is_tabular_document_kind(kind: str) -> bool:
    return kind in {"csv", "xlsx"}


def spreadsheet_prompt_has_cell_values(text: str, table: TableData) -> bool:
    """True when prompt text includes a stored data cell (headers are allowed)."""
    hay = text or ""
    for row in table.rows:
        for cell in row:
            token = (cell or "").strip()
            if len(token) < 2:
                continue
            if token in hay:
                return True
    return False


def _normalize_column_header(name: str) -> str:
    return re.sub(r"\s+", " ", (name or "").strip()).lower()


_COLUMN_LETTER_STOP = frozenset(
    {
        "a",
        "an",
        "as",
        "at",
        "be",
        "by",
        "if",
        "in",
        "is",
        "it",
        "no",
        "of",
        "on",
        "or",
        "so",
        "to",
        "up",
    }
)


def _column_letter_token_valid(token: str) -> bool:
    text = (token or "").strip()
    if not text or not text.isalpha() or len(text) > 3:
        return False
    if len(text) == 1:
        return column_letter_to_index(text) is not None
    if text.lower() in _COLUMN_LETTER_STOP:
        return False
    return column_letter_to_index(text) is not None


def resolve_column_index(table: TableData, token: str) -> int | None:
    text = (token or "").strip()
    if not text:
        return None
    if _column_letter_token_valid(text):
        letter = column_letter_to_index(text)
        assert letter is not None
        if letter < table.column_count:
            return letter
    target = _normalize_column_header(text)
    for index, header in enumerate(table.headers):
        if _normalize_column_header(header) == target:
            return index
    return None


def _partial_header_matches(table: TableData, token: str) -> list[int]:
    norm = _normalize_column_header(token)
    if not norm:
        return []
    matches: list[int] = []
    for index, header in enumerate(table.headers):
        header_norm = _normalize_column_header(header)
        if not header_norm or header_norm == norm:
            continue
        if norm in header_norm or header_norm in norm:
            matches.append(index)
    return matches


def _extract_aggregate_column_token(text: str, table: TableData) -> str:
    letter_match = _COL_LETTER.search(text)
    if letter_match:
        token = letter_match.group(1)
        if _column_letter_token_valid(token):
            return token
    quoted = _QUOTED.search(text)
    if quoted:
        return (quoted.group(1) or quoted.group(2) or "").strip()
    of_column = re.search(
        r"\bof\s+(?:(?:the|my)\s+)?([\w ]+?)\s+column\b",
        text,
        re.IGNORECASE,
    )
    if of_column:
        return of_column.group(1).strip()
    aggregate_of = re.search(
        r"\b(?:total|sum|mean|average|avg|min|minimum|max|maximum)\s+of\s+(?:the\s+)?(.+?)\s*\??\s*$",
        text,
        re.IGNORECASE,
    )
    if aggregate_of:
        return aggregate_of.group(1).strip()
    for header in table.headers:
        if header and re.search(rf"\b{re.escape(header)}\b", text, re.IGNORECASE):
            return header
    return ""


def column_clarification_reply(user_text: str, table: TableData) -> str | None:
    """Ask which column to use when the request only partially matches headers."""
    text = _sheet_request_text(user_text)
    if not text or not user_message_requests_sheet_aggregate(text):
        return None
    spec = _filtered_count_item(text)
    if spec is not None:
        if not filtered_count_relevant_to_table(text, table):
            return None
        _, token = _split_count_item(spec)
    else:
        token = _extract_aggregate_column_token(text, table)
    if not token:
        return None
    if resolve_column_index(table, token) is not None:
        return None
    partial = _partial_header_matches(table, token)
    if not partial:
        return None
    names = ", ".join(f'"{table.headers[i]}"' for i in partial)
    return f"Which column should I use for that — {names}?"


def _filtered_count_item(text: str) -> str | None:
    text = text or ""
    match = _FILTERED_COUNT.search(text)
    if match is None:
        return None
    item = match.group("item").strip()
    words = item.lower().split()
    if not words or words[0] in {"the", "a", "an", "of", "many"}:
        return None
    if all(word in _FILTERED_COUNT_GENERIC for word in words):
        return None
    column = (match.group("column") or "").strip().strip("\"'“”")
    return f"{item} in {column}" if column else item


def _split_count_item(spec: str) -> tuple[str, str]:
    item, _, column = spec.partition(" in ")
    return item, column


_COUNT_PROSE_HEADERS = frozenset(
    "note notes description descriptions comment comments remark remarks detail details memo memos".split()
)
_COUNT_KEY_HEADERS = frozenset(
    "category categories type types group department departments status statuses kind item items name names "
    "title product products inventory".split()
)


def _count_term_variants(term: str) -> set[str]:
    variants = {term}
    if term.endswith("ies") and len(term) > 4:
        variants |= {term[:-1], term[:-3] + "y"}
    elif term.endswith("y") and len(term) > 2 and term[-2] not in "aeiou":
        variants.add(term[:-1] + "ies")
    elif (term == "coaches" or term.endswith("xes")) and len(term) > 4:
        variants.add(term[:-2])
    elif term.endswith("s") and not term.endswith(("ss", "us")) and len(term) > 3:
        variants.add(term[:-1])
        # Some endings legitimately allow both forms, e.g. cache/caches.
        if term.endswith(("sses", "ches", "shes", "tuses", "buses", "nses")) and len(term) > 4:
            variants.add(term[:-2])
    else:
        variants.add(term + "es" if term.endswith(("s", "x", "ch", "sh")) else term + "s")
    return variants


def _count_term_pattern(item: str) -> re.Pattern[str]:
    body = r"\s+".join(
        "(?:" + "|".join(re.escape(t) for t in sorted(_count_term_variants(w))) + ")"
        for w in item.strip().lower().split()
    )
    return re.compile(r"(?<!\w)" + body + r"(?!\w)")


def _count_columns(table: TableData, column: str) -> list[int]:
    headers = [_normalize_column_header(h) for h in table.headers]
    words = [
        set(re.findall(r"[a-z]+", re.sub(r"(?<=[a-z])(?=[A-Z])", " ", raw).lower()))
        for raw in table.headers
    ]
    named = [i for i, h in enumerate(headers) if column and h == _normalize_column_header(column)]
    if named:
        return named
    prose = {i for i, w in enumerate(words) if w & _COUNT_PROSE_HEADERS}
    columns = [i for i, w in enumerate(words) if i not in prose and w & _COUNT_KEY_HEADERS]
    if not columns:
        columns = [i for i in range(len(headers)) if i not in prose]
    return columns


def _filtered_count_relevant(table: TableData, item: str, columns: list[int]) -> bool:
    pattern = _count_term_pattern(item)
    if any(pattern.search(_normalize_column_header(table.headers[i])) for i in columns):
        return True
    return any(
        pattern.search((row[i] or "").lower())
        for row in table.rows
        for i in columns
        if i < len(row)
    )


def filtered_count_relevant_to_table(user_text: str, table: TableData) -> bool:
    """Allow other sheet operations; a filtered count must match eligible sheet cells or headers."""
    spec = _filtered_count_item(_sheet_request_text(user_text))
    if spec is None:
        return True
    item, column = _split_count_item(spec)
    if not column:
        return _filtered_count_relevant(table, item, _count_columns(table, ""))
    norm = _normalize_column_header(column)
    exact = [i for i, header in enumerate(table.headers) if _normalize_column_header(header) == norm]
    # A partial header can still be clarified, but only if one of those columns
    # actually relates to the item. Do not search unrelated columns as fallback.
    return _filtered_count_relevant(table, item, exact or _partial_header_matches(table, column))


def count_rows_matching_item(table: TableData, spec: str) -> int:
    """Rows listing the item (case-insensitive, singular or plural, whole word)."""
    item, column = _split_count_item(spec)
    pattern = _count_term_pattern(item)
    columns = _count_columns(table, column)
    return sum(
        1
        for row in table.rows
        if any(i < len(row) and pattern.search((row[i] or "").lower()) for i in columns)
    )


def infer_sheet_query(user_text: str, table: TableData) -> SheetQuery | None:
    text = _sheet_request_text(user_text)
    group = _GROUP_MAX.search(text)
    if group:
        group_col = resolve_column_index(table, group.group(1).strip())
        value_col = resolve_column_index(table, group.group(2).strip())
        if group_col is None or value_col is None:
            return None
        return SheetQuery(op="group_max", column_index=value_col, group_column_index=group_col)
    if _COUNT.search(text):
        return SheetQuery(op="count", column_index=0)
    spec = _filtered_count_item(text)
    if spec is not None:
        item, column = _split_count_item(spec)
        column = column.strip("\"'“”")
        headers = [_normalize_column_header(h) for h in table.headers]
        if (not column or _normalize_column_header(column) in headers) and _filtered_count_relevant(
            table, item, _count_columns(table, column)
        ):
            return SheetQuery(op="count", column_index=0, match_text=f"{item} in {column}" if column else item)
        return None
    if _COUNT_QUESTION.search(text):
        return None
    op: SheetOp | None = None
    if _SUM.search(text):
        op = "sum"
    elif _MEAN.search(text):
        op = "mean"
    elif _MIN.search(text):
        op = "min"
    elif _MAX.search(text):
        op = "max"
    else:
        return None
    col_token = _extract_aggregate_column_token(text, table)
    if not col_token:
        return None
    index = resolve_column_index(table, col_token)
    if index is not None:
        return SheetQuery(op=op, column_index=index)
    return None


def parse_model_sheet_query(raw: str, table: TableData) -> SheetQuery | None:
    text = (raw or "").strip()
    match = _JSON_OP.search(text)
    if not match:
        return None
    try:
        payload = json.loads(match.group(0))
    except json.JSONDecodeError:
        return None
    op = str(payload.get("op", "")).strip().lower()
    if op not in {"sum", "mean", "min", "max", "count", "group_max"}:
        return None
    col = payload.get("column")
    if col is None:
        return None
    index = resolve_column_index(table, str(col))
    if index is None:
        return None
    group_index = None
    if op == "group_max":
        group_col = payload.get("group_column")
        if group_col is None:
            return None
        group_index = resolve_column_index(table, str(group_col))
        if group_index is None:
            return None
    return SheetQuery(op=op, column_index=index, group_column_index=group_index)


def execute_sheet_query(table: TableData, query: SheetQuery) -> SheetComputeResult | None:
    if query.op == "count" and query.match_text:
        matched = count_rows_matching_item(table, query.match_text)
        return SheetComputeResult(
            label=f"count of {query.match_text}",
            value=matched,
            detail=f"rows={table.row_count} matching={matched}",
        )
    if query.op == "count":
        return SheetComputeResult(
            label="row count",
            value=table.row_count,
            detail=f"rows={table.row_count}",
        )
    if query.op == "group_max":
        group_i = query.group_column_index
        if group_i is None:
            return None
        best_key = ""
        best_val = float("-inf")
        for row in table.rows:
            if group_i >= len(row) or query.column_index >= len(row):
                continue
            num = parse_numeric_cell(row[query.column_index])
            if num is None:
                continue
            if num > best_val:
                best_val = num
                best_key = row[group_i]
        if best_val == float("-inf"):
            return None
        header = table.headers[query.column_index]
        group_header = table.headers[group_i]
        return SheetComputeResult(
            label=f"max {group_header} by {header}",
            value=best_key,
            detail=f"group={best_key} value={best_val}",
        )
    values: list[float] = []
    for row in table.rows:
        if query.column_index >= len(row):
            continue
        num = parse_numeric_cell(row[query.column_index])
        if num is not None:
            values.append(num)
    if not values and query.op != "count":
        return None
    header = table.headers[query.column_index]
    if query.op == "sum":
        total = sum(values)
        return SheetComputeResult(label=f"sum of {header}", value=total, detail=f"sum={total}")
    if query.op == "mean":
        avg = sum(values) / len(values)
        return SheetComputeResult(label=f"mean of {header}", value=avg, detail=f"mean={avg}")
    if query.op == "min":
        lo = min(values)
        return SheetComputeResult(label=f"min of {header}", value=lo, detail=f"min={lo}")
    if query.op == "max":
        hi = max(values)
        return SheetComputeResult(label=f"max of {header}", value=hi, detail=f"max={hi}")
    return None


def try_parse_before_ingest(
    document: InboundDocument,
    *,
    max_bytes: int,
) -> TabularParseResult | None:
    if not sheets_enabled_from_env():
        return None
    if document.path is None or not document.path.is_file():
        return None
    if is_macro_spreadsheet(document.filename):
        return None
    kind = classify_document(document.filename, document.mime_type)
    if kind not in {"csv", "xlsx"}:
        return None
    return parse_tabular_file(
        document.path,
        filename=document.filename,
        mime_type=document.mime_type,
        max_bytes=max_bytes,
    )
