"""Fixed code path for "make a spreadsheet" and sheet edits, flag-gated (HEA-113)."""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.make_sheet import (
    Column,
    Edit,
    Formula,
    Operation,
    Sheet,
    Spec,
    apply_edit,
    spec_from_table,
    write_csv,
    write_xlsx,
)
from hearth_nb.documents.sheets import TableData, is_tabular_document_kind
from hearth_nb.file_delivery import send_telegram_file
from hearth_nb.flags import flag_env_value
from hearth_nb.intent_router_ollama import (
    _format_schema_request_failed,
    _ollama_native_base,
)
from hearth_nb.ollama_defaults import should_disable_thinking

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MAKE_SPREADSHEET_ENABLED"
XLSX_FROM_CHAT_FLAG = "HEARTH_NB_XLSX_FROM_CHAT_ENABLED"
TOOL_NAME = "make_spreadsheet"
FAILED = "I couldn't make that spreadsheet, so no new file was created."

_LEAD = r"^\s*(?:(?:hey|ok|please|pls|can you|could you|will you)[\s,]+)*"
_SHEET = r"(?:spread\s?sheet|excel(?: file| sheet)?|xlsx|csv|(?:budget|expense|tracking|tracker) sheet)\b"
_CREATE = re.compile(
    _LEAD + r"(?:(?:make|create|build|generate|draft)\b(?:\s+me)?(?:\s+(?!(?:how|from|of|in|on|to|with|about|sense|this|that|the)\b)[\w'-]+){0,5}?\s+"
    r"|(?:turn|convert|put)\b.{0,200}?\b(?:into|in)\s+(?:a|an)\s+(?:[\w'-]+\s+){0,2}?|(?:i need|give me)\s+(?:a|an)\s+)" + _SHEET,
    re.IGNORECASE | re.DOTALL,
)
_EDIT = re.compile(
    _LEAD + r"(?:add|append|insert|rename)\b.{0,80}?\b(?:column|row|totals?)s?\b",
    re.IGNORECASE | re.DOTALL,
)
_NOT_A_SHEET = re.compile(r"\b(?:list|note|reminder|calendar|database|table in)\b", re.IGNORECASE)
_RENAME = re.compile(_LEAD + r"rename (?:the )?(?:column )?(.+?)(?: column)? to (.+?)[.!]?\s*$", re.IGNORECASE)
_TOTALS_ROW = re.compile(_LEAD + r"add (?:a |the )?totals?(?: row)?(?: at the bottom)?[.!]?\s*$", re.IGNORECASE)
_TOTAL_COLUMN = re.compile(
    _LEAD + r"add (?:a |the )?(?:totals? column|column (?:for|with) (?:the )?totals?)[.!]?\s*$", re.IGNORECASE
)
_REFERS_BACK = re.compile(
    r"(?i:\b(?:this|these|that|those)\b)|\b(?i:of|from|about|turn|convert|put)\s+it\b"
    # Match an anaphoric "with it", but not "with it support costs" or "with IT expenses".
    r"|\b(?i:with)\s+it\b(?:[ \t]+(?i:as the only data source)\b)?"
    r"(?=\s*(?:$|[.!?,;:]|(?i:please|pls|thanks|thank you)\b))"
)
_TRAILING_COMMA_COURTESY = re.compile(r",[ \t]*(?:please|pls|thanks|thank you)[.!?]*$", re.IGNORECASE)

_LOCAL_SAVE = re.compile(
    r"\bsave\s+(?:(?:it|the file|the spreadsheet)\s+)?"
    r"(?:locally|(?:in|to)\s+(?:my\s+|the\s+)?Documents(?: folder)?|on\s+(?:my|this)\s+Mac)\b",
    re.IGNORECASE,
)
_TRAILING_LOCAL_SAVE = re.compile(r"[,;]\s*(?:and\s+)?" + _LOCAL_SAVE.pattern + r"[.!]?\s*$", re.IGNORECASE)
_LOCAL_ROW = re.compile(r"([^\n:$;]{1,100}?)\s+(-?\$?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d{1,2})?)")
_LOCAL_DECISION = re.compile(r"(confirm|yes|cancel) spreadsheet(?:\s+(.*))?$", re.IGNORECASE)
_LOCAL_TTL_SECONDS = 15 * 60
_LOCAL_IDENTITY_REQUIRED = "Local spreadsheet saves require a verified private Telegram message."
_LOCAL_NO_MATCH = "That code does not match a pending spreadsheet save. Request a new preview if needed."
_LOCAL_DOCUMENTS_REQUIRED = "I couldn't save the spreadsheet. The Documents folder must already exist."


@dataclass(frozen=True)
class _LocalSave:
    token: str
    path: Path
    spec: Spec
    expires_at: float
    exact_destination: bool = False


_LOCAL_PENDING: dict[tuple[Path, str, str], _LocalSave] = {}
_LOCAL_LOCK = threading.Lock()


def _local_budget_spec(rows_text: str) -> Spec:
    rows = []
    for item in re.split(r",\s+|[;\n]+", rows_text.strip().rstrip(".")):
        match = _LOCAL_ROW.fullmatch(item.strip())
        if not match:
            raise ValueError("expected an item and its amount")
        rows.append([match[1].strip(), match[2]])
    return Spec(sheets=[Sheet(
        name="Budget", columns=[Column(name="Item"), Column(name="Amount", type="currency")],
        rows=rows, totals=["Amount"],
    )], title="Budget")


def _publish_local_budget(pending: _LocalSave) -> tuple[str, bool]:
    destination = pending.path
    try:
        documents = destination.parent
        if not documents.is_dir():
            return _LOCAL_DOCUMENTS_REQUIRED, False
        if documents.resolve(strict=True) != documents:
            return "The Documents folder moved. Request a new spreadsheet preview.", False
        with TemporaryDirectory(
            prefix=".spreadsheet-", dir=documents if pending.exact_destination else None,
        ) as staging_dir:
            staged = Path(staging_dir) / destination.name
            write_xlsx(pending.spec, staged)
            # A hard link publishes the complete workbook and fails if the name is taken.
            os.link(staged, destination)
    except FileExistsError:
        if pending.exact_destination:
            raise
        return f"{destination.as_posix()} already exists. I left it unchanged.", False
    except FileNotFoundError:
        return _LOCAL_DOCUMENTS_REQUIRED, False
    except (OSError, ValueError) as exc:
        logger.warning("local spreadsheet save failed error_type=%s", type(exc).__name__)
        return FAILED, False
    return f"Saved {destination.as_posix()}.", True


def _exact_budget_preview(
    key: tuple[Path, str, str], documents: Path, spec: Spec, *, collision: Path | None = None,
) -> tuple[str, bool]:
    try:
        if documents.resolve(strict=True) != documents or not documents.is_dir():
            return _LOCAL_DOCUMENTS_REQUIRED, False
    except (OSError, RuntimeError):
        return _LOCAL_DOCUMENTS_REQUIRED, False

    path = documents / ("Budget-2.xlsx" if collision else "Budget.xlsx")
    number = 3 if collision else 2
    while path == collision or os.path.lexists(path):
        path = documents / f"Budget-{number}.xlsx"
        number += 1
    pending = _LocalSave(
        secrets.token_hex(8), path, spec, time.monotonic() + _LOCAL_TTL_SECONDS, exact_destination=True,
    )
    _LOCAL_PENDING[key] = pending
    return (
        f"Columns: Item and Amount. {len(spec.sheets[0].rows)} budget rows. "
        f"Totals row: sum of Amount.\nSave to {path.as_posix()}\n"
        f"Reply “Yes spreadsheet {pending.token}” to save or "
        f"“cancel spreadsheet {pending.token}” to cancel. The code expires in 15 minutes.",
        True,
    )


def _local_budget_turn(
    text: str, *, data_dir: Path, channel: str, chat_id: str, sender_id: str | None, verified: bool,
    legacy_enabled: bool, exact_enabled: bool,
) -> tuple[str, bool] | None:
    decision = _LOCAL_DECISION.fullmatch(text)
    header, _, rows_text = text.partition(":")
    save = _LOCAL_SAVE.search(header)
    if not save and (trailing := _TRAILING_LOCAL_SAVE.search(rows_text)):
        rows_text = rows_text[:trailing.start()]
        save = trailing
    action = decision[1].lower() if decision else ""
    if action == "yes" and not exact_enabled:
        return None
    create = _CREATE.match(header)
    budget = create is not None and re.search(r"\bbudget\b", header, re.IGNORECASE)
    excel = create is not None and re.search(r"\b(?:excel|xlsx)\b", create[0], re.IGNORECASE)
    exact_request = exact_enabled and budget and (save or (excel and rows_text))
    if not decision and not exact_request and not (legacy_enabled and save and budget):
        return None
    if channel != "telegram" or not verified or not sender_id or sender_id != chat_id:
        return _LOCAL_IDENTITY_REQUIRED, False

    key = (data_dir, chat_id, sender_id)
    with _LOCAL_LOCK:
        now = time.monotonic()
        for expired in [k for k, pending in _LOCAL_PENDING.items() if pending.expires_at <= now]:
            del _LOCAL_PENDING[expired]
        if decision:
            pending = _LOCAL_PENDING.get(key)
            if pending is None or decision[2] != pending.token:
                return _LOCAL_NO_MATCH, False
            if pending.exact_destination:
                if not exact_enabled or action == "confirm":
                    return _LOCAL_NO_MATCH, False
            elif not legacy_enabled or action == "yes":
                return _LOCAL_NO_MATCH, False
            del _LOCAL_PENDING[key]
            if action == "cancel":
                return "Cancelled. I did not save the spreadsheet.", True
            if pending.exact_destination:
                try:
                    return _publish_local_budget(pending)
                except FileExistsError:
                    preview, ok = _exact_budget_preview(
                        key, pending.path.parent, pending.spec, collision=pending.path,
                    )
                    return f"{pending.path.as_posix()} already exists. I left it unchanged.\n{preview}", ok
        else:
            try:
                spec = _local_budget_spec(rows_text)
                home = Path.home()
                documents = home.resolve() / "Documents" if exact_request else (home / "Documents").resolve()
            except ValueError:
                guidance = (
                    "Type each budget item and its dollar amount in the request. "
                    "For example, make a budget XLSX and save it locally: Rent $1200, Groceries $85.50."
                )
                return guidance, False
            except (OSError, RuntimeError):
                return "I couldn't locate the Documents folder.", False
            if exact_request:
                return _exact_budget_preview(key, documents, spec)
            path = documents / "Budget.xlsx"
            pending = _LocalSave(secrets.token_hex(8), path, spec, now + _LOCAL_TTL_SECONDS)
            _LOCAL_PENDING[key] = pending
            preview = (
                f"I can save {path.as_posix()} on this Mac if the Documents folder exists when you confirm. "
                f"Send “confirm spreadsheet {pending.token}” to save it or "
                f"“cancel spreadsheet {pending.token}” to cancel. The code expires in 15 minutes."
            )
            return preview, True
    return _publish_local_budget(pending)


def try_local_budget_turn(
    user_text: str, *, settings: HearthSettings, channel: str, chat_id: str, sender_id: str | None,
    verified: bool, state: Any, tracing_hook: Any,
) -> str | None:
    legacy_enabled = flag_env_value(FLAG)
    exact_enabled = flag_env_value(XLSX_FROM_CHAT_FLAG)
    if not (legacy_enabled or exact_enabled):
        return None
    result = _local_budget_turn(
        user_text.strip(), data_dir=Path(settings.data_dir), channel=channel, chat_id=chat_id,
        sender_id=sender_id, verified=verified, legacy_enabled=legacy_enabled, exact_enabled=exact_enabled,
    )
    if result is None:
        return None
    reply, ok = result
    return _finish(state, tracing_hook, reply, ok=ok)


def _has_inline_data_marker(text: str) -> bool:
    # A terminal courtesy comma isn't a row delimiter. Keep all other markers
    # so actual inline data continues to reach the spreadsheet generator.
    return bool(re.search(r"[\n:,]", _TRAILING_COMMA_COURTESY.sub("", text)))


_PROMPT = (
    "You fill a JSON schema for a spreadsheet. Use only data from the user's message; "
    "when they ask for a template, use short sensible row labels and null amounts. "
    "Each row has one value per column. Dates are YYYY-MM-DD. For computed columns set "
    "formula and put null in that cell. Put number columns to be summed in totals. "
    "Never write a totals row yourself. Respond with JSON only."
)
_SPEC_CORRECTION = (
    'Use exact number or currency column names in "totals" (for example, ["Amount"] '
    'when the column is named Amount). Use [] if no sum was requested. The writer adds '
    'the totals row. Omit it from "rows". Only include columns needed for the request. '
    'Put a formula on the computed column itself. Each row needs one cell per column.'
)
_EDIT_CORRECTION = (
    'For add_rows, "rows" must be an array of row arrays, for example [["Insurance", null]] '
    'for a two-column sheet. Match the existing column count and order, and use null '
    'for unspecified cells. Use "values" only for add_column.'
)


_REASONING_OPEN = re.compile(r"<\s*(think|redacted_thinking)\s*>", re.IGNORECASE)
_REASONING_CLOSE = re.compile(r"</\s*(?:think|redacted_thinking)\s*>", re.IGNORECASE)
_REASONING_TAG = re.compile(r"<\s*(/?)\s*(think|redacted_thinking)\s*>", re.IGNORECASE)
_LEADING_FENCE = re.compile(r"```(?:json)?", re.IGNORECASE)


_JSON_CONTAINER_OPEN = re.compile(r"[{\[]")


def _json_container_spanning(content: str, pos: int, target: int) -> int:
    """Return the end of a valid object or array enclosing target; otherwise return 0.

    Braces and brackets in prose do not count as JSON.
    """
    decoder = json.JSONDecoder()
    for opener in _JSON_CONTAINER_OPEN.finditer(content, pos, target):
        try:
            container, end = decoder.raw_decode(content, opener.start())
        except (ValueError, RecursionError):
            continue
        if isinstance(container, (dict, list)) and end > target:
            return end
    return 0


def _strip_leading_reasoning(content: str) -> str | None:
    """Drop leading fences and reasoning blocks (nested ones included); None if a block never closes."""
    while True:
        content = content.lstrip()
        if fence := _LEADING_FENCE.match(content):
            content = content[fence.end():]
        elif opening := _REASONING_OPEN.match(content):
            stack, pos = [opening.group(1).lower()], opening.end()
            while stack:
                tag = _REASONING_TAG.search(content, pos)
                if tag is None:
                    return None
                # Tags inside a JSON container in reasoning text are data, not nesting.
                if (skipped := _json_container_spanning(content, pos, tag.start())):
                    pos = skipped
                    continue
                if not tag.group(1):
                    stack.append(tag.group(2).lower())
                elif len(stack) > 1 and stack[-1] != tag.group(2).lower():
                    return None  # Mismatched nesting: do not guess where reasoning ends.
                else:
                    stack.pop()
                pos = tag.end()
            content = content[pos:]
        else:
            return content


def _reasoning_step(stack: list[str], tag: re.Match[str]) -> bool:
    """Apply one reasoning tag to the open-tag stack; False if it closes no open block."""
    name = tag.group(2).lower()
    if not tag.group(1):
        stack.append(name)
    elif stack and stack[-1] == name:
        stack.pop()
    else:
        return False
    return True


def _stray_reasoning_close(rest: str) -> tuple[int, list[str]] | None:
    """End offset of a closing tag that closes no block opened after the object, plus blocks still open."""
    stack: list[str] = []
    pos = 0
    while tag := _REASONING_TAG.search(rest, pos):
        if (skipped := _json_container_spanning(rest, pos, tag.start())):
            pos = skipped
            continue
        if not _reasoning_step(stack, tag):
            # A mismatched close ends a single open block, but nested blocks stay open.
            if len(stack) == 1:
                stack.pop()
            return tag.end(), stack
        pos = tag.end()
    return None


def _skip_open_reasoning(content: str, stack: list[str]) -> str | None:
    """Drop text until every block in stack is closed; None if they never close."""
    pos = 0
    while stack:
        tag = _REASONING_TAG.search(content, pos)
        if tag is None:
            return None
        if (skipped := _json_container_spanning(content, pos, tag.start())):
            pos = skipped
            continue
        if not tag.group(1):
            stack.append(tag.group(2).lower())
        elif stack[-1] == tag.group(2).lower() or len(stack) == 1:
            stack.pop()
        else:
            return None  # Mismatched nesting: do not guess where reasoning ends.
        pos = tag.end()
    return content[pos:]


def _spreadsheet_json(content: str) -> str:
    """Unwrap model output and preserve the JSON object's original text."""
    # Drop leading reasoning blocks only (including <redacted_thinking>) so a draft inside them is never used,
    # while markup inside a JSON string is preserved.
    stripped = _strip_leading_reasoning(content)
    if stripped is None:
        return ""
    content = stripped
    while True:
        start = content.find("{")
        if start < 0 or content.startswith("["):
            return content
        # A reasoning tag before the JSON means the first object may be a draft inside reasoning
        # (a preamble before the block, or an unclosed block). Do not use it.
        if re.search(r"<\s*/?\s*(?:think|redacted_thinking)\b", content[:start], re.IGNORECASE):
            return ""
        try:
            _, end = json.JSONDecoder().raw_decode(content, start)
        except (ValueError, RecursionError):
            # Let Pydantic report malformed JSON and handle its own accepted syntax.
            return content
        # A stray closing reasoning tag after the object means this object was a draft written
        # before reasoning ended. Skip it and look after the tag.
        stray = _stray_reasoning_close(content[end:])
        if stray is None:
            return content[start:end]
        close_end, still_open = stray
        content = content[end + close_end:]
        # Keep tracking blocks that were still open at the stray close, so a later
        # object inside them is not accepted.
        if still_open:
            content = _skip_open_reasoning(content, still_open)
        if content is not None:
            content = _strip_leading_reasoning(content)
        if content is None:
            return ""


def _json_object(content: str) -> dict | None:
    try:
        data = json.loads(content)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, dict) else None


def _same_cells(a: object, b: object) -> bool:
    """Compare JSON cells by value and type, so true and 1 are different."""
    return json.dumps(a, sort_keys=True) == json.dumps(b, sort_keys=True)


def _wrap_edit_rows(content: str) -> str:
    """Normalize model output for optional lists and row placement."""
    data = _json_object(content)
    operations = data.get("operations") if data is not None else None
    if not isinstance(operations, list):
        return content
    changed = False
    for op in operations:
        if not isinstance(op, dict):
            continue
        for field in ("values", "rows"):
            if field in op and op[field] is None:
                op[field] = []
                changed = True
        if op.get("op") != "add_rows":
            continue
        rows = op.get("rows", [])
        values = op.get("values")
        if isinstance(values, list) and any(isinstance(cell, (list, dict)) for cell in values):
            if rows == [] and all(isinstance(row, list) for row in values):
                op["rows"] = values
                op["values"] = []
                changed = True
            elif "rows" in op and _same_cells(values, rows):
                # Drop the duplicate only when it repeats rows; conflicting data stays and fails validation.
                op["values"] = []
                changed = True
        if isinstance(rows, list) and rows and all(
            cell is None or isinstance(cell, (bool, int, float, str)) for cell in rows
        ):
            # A flat scalar "values" that differs from "rows" is conflicting data; keep the flat
            # row so validation fails and the retry asks again, instead of silently dropping it.
            if isinstance(values, list) and values and not _same_cells(values, rows):
                continue
            op["rows"] = [rows]
            changed = True
    return json.dumps(data) if changed else content


_TOTAL_LABELS = frozenset({"total", "totals", "grand total", "grand totals"})


def _is_total_label(cell: object) -> bool:
    return isinstance(cell, str) and " ".join(cell.split()).lower().rstrip(":").strip() in _TOTAL_LABELS


def _is_populated_total_row(row: object, columns: list, numeric_index: int) -> bool:
    """A row labelled as a totals row (label in a text column) with a value in the numeric column.

    Grouping labels alone (for example ["FY26", "Grand Total", null]) do not make it populated.
    """
    if not isinstance(row, list) or numeric_index >= len(row):
        return False
    value = row[numeric_index]
    if value is None or not str(value).strip():
        return False

    def is_text_column(i: int) -> bool:
        col = columns[i] if i < len(columns) else None
        return not isinstance(col, dict) or (col.get("type", "text") == "text" and not col.get("formula"))

    labels = [
        cell for i, cell in enumerate(row)
        if i != numeric_index and cell is not None and str(cell).strip() and is_text_column(i)
    ]
    filled = [cell for i, cell in enumerate(row) if cell is not None and str(cell).strip()]
    return bool(labels) and (_is_total_label(filled[0]) or any(_is_total_label(cell) for cell in labels))


def _repair_spec_totals(content: str) -> str | None:
    """Repair a totals placeholder only when its target is unambiguous."""
    data = _json_object(content)
    sheets = data.get("sheets") if data is not None else None
    if not isinstance(sheets, list):
        return None
    changed = False
    for sheet in sheets:
        if not isinstance(sheet, dict):
            continue
        totals, columns = sheet.get("totals"), sheet.get("columns")
        if not (isinstance(totals, list) and len(totals) == 1
                and isinstance(totals[0], str) and totals[0].lower() in ("total", "totals")):
            continue
        if not isinstance(columns, list) or not all(isinstance(col, dict) for col in columns):
            continue
        if any(col.get("name") == totals[0] for col in columns):
            continue
        numeric = [col for col in columns if col.get("type") in ("number", "currency") or col.get("formula")]
        if len(numeric) != 1 or not isinstance(numeric[0].get("name"), str):
            continue
        # Only rename the totals target. Do not delete rows or columns: a blank
        # trailing Total row or Formula column may be something the user asked for.
        # If the model already wrote a totals row with values, adding totals would count it twice.
        rows = sheet.get("rows", [])
        numeric_index = columns.index(numeric[0])
        if isinstance(rows, list) and any(_is_populated_total_row(row, columns, numeric_index) for row in rows):
            continue
        sheet["totals"] = [numeric[0]["name"]]
        changed = True
    return json.dumps(data) if changed else None


async def _fill(settings: Any, user: str, model: type[BaseModel], check, client: httpx.AsyncClient | None):
    """Ask the local model for schema JSON and retry once on invalid output."""
    messages = [{"role": "system", "content": _PROMPT}, {"role": "user", "content": user}]
    url = f"{_ollama_native_base(settings)}/api/chat"
    schema = model.model_json_schema()
    body = {
        "model": settings.ollama_model,
        "messages": messages,
        "stream": False,
        "format": schema,
        "options": {"num_ctx": settings.ollama_num_ctx, "temperature": 0},
    }
    if should_disable_thinking(settings.ollama_model, getattr(settings, "ollama_reasoning_effort", None)):
        body["think"] = False
    owned = client is None
    client = client or httpx.AsyncClient(timeout=120.0)
    try:
        for attempt in (1, 2):
            resp = await client.post(url, json=body)
            if "format" in body and _format_schema_request_failed(resp):
                del body["format"]
                body["think"] = False
                messages[0]["content"] = f"{_PROMPT}\n\nJSON schema (respond with JSON only): {json.dumps(schema)}"
                resp = await client.post(url, json=body)
            resp.raise_for_status()
            content = str((resp.json().get("message") or {}).get("content", ""))
            output = _spreadsheet_json(content)
            if model is Edit:
                output = _wrap_edit_rows(output)
            try:
                return check(model.model_validate_json(output))
            except (ValueError, TypeError) as exc:
                logger.info("make_spreadsheet invalid schema attempt=%d", attempt)
                if attempt == 2:
                    if model is Spec and (repaired := _repair_spec_totals(output)) is not None:
                        return check(model.model_validate_json(repaired))
                    raise
                guidance = _EDIT_CORRECTION if model is Edit else _SPEC_CORRECTION
                messages += [
                    {"role": "assistant", "content": content},
                    {"role": "user", "content": (
                        f"That was invalid: {str(exc)[:600]}\n{guidance}\n"
                        "Send only the corrected JSON object. Preserve the requested data."
                    )},
                ]
    finally:
        if owned:
            await client.aclose()


def _fixed_edit(text: str, spec: Spec) -> Edit | None:
    """Rename and totals need no model."""
    columns = spec.sheets[0].columns
    if m := _RENAME.match(text):
        old = next((c.name for c in columns if c.name.lower() == m[1].strip("\"' ").lower()), m[1])
        return Edit(operations=[Operation(op="rename_column", name=old, new_name=m[2].strip("\"' "))])
    if _TOTALS_ROW.match(text):
        return Edit(operations=[Operation(op="add_totals")])
    numeric = [c.name for c in columns if c.type in ("number", "currency")]
    if _TOTAL_COLUMN.match(text) and numeric:
        formula = Formula(op="sum", columns=numeric)
        return Edit(operations=[Operation(op="add_column", name="Total", type="number", formula=formula)])
    return None


def _load_state(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _folder_lock(folder: Path) -> threading.Lock:
    """One lock per chat folder so allocation, publish and state writes never interleave."""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(str(folder), threading.Lock())


def _save_version(
    spec: Spec,
    folder: Path,
    *,
    as_csv: bool,
    summary: str,
    marker: str | None,
    source_message_id: str | None,
) -> dict[str, Any]:
    """Stage a new version and its retry record before publishing either."""
    with _folder_lock(folder):
        return _save_version_locked(
            spec, folder, as_csv=as_csv, summary=summary, marker=marker, source_message_id=source_message_id
        )


def _save_version_locked(
    spec: Spec,
    folder: Path,
    *,
    as_csv: bool,
    summary: str,
    marker: str | None,
    source_message_id: str | None,
) -> dict[str, Any]:
    state_path = folder / "state.json"
    # Another turn may have saved a version while this turn waited for the model.
    saved = _load_state(state_path)
    turns = saved.get("turns", {})
    if source_message_id and source_message_id in turns:
        return turns[source_message_id]

    folder.mkdir(parents=True, exist_ok=True, mode=0o700)
    stem = re.sub(r"[^\w-]+", "-", spec.title).strip("-_")[:60] or "spreadsheet"
    version = 1
    while True:
        if not list(folder.glob(f"{stem}-v{version}[.-]*")):
            try:  # Exclusive create makes the claim atomic even across processes.
                (folder / f".reserve-{stem}-v{version}").mkdir(mode=0o700, exist_ok=False)
                break
            except FileExistsError:
                pass
        version += 1
    base = f"{stem}-v{version}"
    try:
        return _stage_and_publish(
            spec, folder, state_path, saved, turns, base,
            as_csv=as_csv, summary=summary, marker=marker, source_message_id=source_message_id,
        )
    finally:
        shutil.rmtree(folder / f".reserve-{base}", ignore_errors=True)


def _stage_and_publish(
    spec: Spec,
    folder: Path,
    state_path: Path,
    saved: dict[str, Any],
    turns: dict[str, Any],
    base: str,
    *,
    as_csv: bool,
    summary: str,
    marker: str | None,
    source_message_id: str | None,
) -> dict[str, Any]:
    names = [f"{base}.xlsx"]
    with TemporaryDirectory(prefix=".spreadsheet-", dir=folder) as staging_dir:
        staging = Path(staging_dir)  # TemporaryDirectory creates this with mode 0700.
        write_xlsx(spec, staging / names[0])
        if as_csv:
            for i, sheet in enumerate(spec.sheets, 1):
                name = f"{base}.csv" if len(spec.sheets) == 1 else f"{base}-{i}.csv"
                write_csv(sheet, staging / name)
                names.append(name)

        record = {"summary": summary, "files": names}
        if source_message_id:
            turns[source_message_id] = record
        saved.update(spec=spec.model_dump(mode="json"), upload_seen=marker, turns=dict(list(turns.items())[-50:]))
        staged_state = staging / state_path.name
        staged_state.write_text(json.dumps(saved), encoding="utf-8")

        published: list[Path] = []
        try:
            for name in names:
                published.append((staging / name).rename(folder / name))
            staged_state.replace(state_path)
        except Exception:
            for path in published:
                path.unlink(missing_ok=True)
            raise
    return record


def _mark_delivered(state_path: Path, source_message_id: str, name: str) -> None:
    with _folder_lock(state_path.parent):
        _mark_delivered_locked(state_path, source_message_id, name)


def _mark_delivered_locked(state_path: Path, source_message_id: str, name: str) -> None:
    # Reload after the upload so this update preserves any newer versions.
    saved = _load_state(state_path)
    record = saved.get("turns", {}).get(source_message_id)
    if record is None:
        return
    delivered = record.setdefault("delivered_files", [])
    if name in delivered:
        return
    delivered.append(name)
    with TemporaryDirectory(prefix=".spreadsheet-", dir=state_path.parent) as staging_dir:
        staged_state = Path(staging_dir) / state_path.name
        staged_state.write_text(json.dumps(saved), encoding="utf-8")
        staged_state.replace(state_path)


async def _deliver(
    record: dict[str, Any], folder: Path, chat_id: str, channel: str, source_message_id: str | None
) -> tuple[str, bool]:
    files = record["files"]
    names = ", ".join(files)
    if channel != "telegram":
        return f"{record['summary']} Saved {names} in {folder}.", True
    if record.get("sent"):  # Older records store completion for the entire batch.
        return f"{record['summary']} Sent {names}.", True
    delivered = set(record.get("delivered_files", []))
    for name in files:
        if name in delivered or not await send_telegram_file(chat_id, folder / name):
            continue
        delivered.add(name)
        if source_message_id:
            try:
                _mark_delivered(folder / "state.json", source_message_id, name)
            except OSError as exc:
                logger.warning("make_spreadsheet delivery state update failed error_type=%s", type(exc).__name__)
    if delivered.issuperset(files):
        return f"{record['summary']} Sent {names}.", True
    return f"I saved {names} in {folder}, but sending it in Telegram failed.", False


async def try_make_spreadsheet_turn(
    user_text: str,
    *,
    settings: HearthSettings,
    chat_id: str,
    state: Any,
    tracing_hook: Any,
    source_message_id: str | None = None,
    channel: str = "hearth-nb",
    just_sent: bool = False,
    reply_target_text: str | None = None,
    client: httpx.AsyncClient | None = None,
) -> str | None:
    """Return the final reply, or None when this is not a spreadsheet write turn."""
    if not flag_env_value(FLAG):
        return None
    text = (user_text or "").strip()
    creating = bool(_CREATE.match(text))
    if not creating and (not _EDIT.match(text) or _NOT_A_SHEET.search(text)):
        return None
    folder = Path(settings.data_dir) / "files" / safe_file_key(chat_id)
    state_path = folder / "state.json"
    saved = _load_state(state_path)
    record = saved.get("turns", {}).get(source_message_id or "")
    if record is None:
        base: Spec | None = None
        from_upload = False
        stored = document_memory_store(settings.data_dir).get_thread_document(chat_id)
        table = getattr(stored, "table", None)
        uploaded = stored is not None and is_tabular_document_kind(stored.kind) and isinstance(table, TableData)
        marker = hashlib.sha256(repr((stored.filename, table)).encode()).hexdigest() if uploaded else None
        if not creating:
            # A file sent now, or since Hearth's last sheet, wins over that sheet.
            newer_upload = uploaded and (just_sent or marker != saved.get("upload_seen"))
            try:
                if saved.get("spec") and not newer_upload:
                    base = Spec.model_validate(saved["spec"])
                elif uploaded:
                    base = spec_from_table(Path(stored.filename).stem, table)
                    from_upload = True
                else:
                    return None
            except ValueError:
                return _finish(state, tracing_hook, f"{FAILED} I couldn't load the sheet to edit.", ok=False)
        elif _REFERS_BACK.search(text) and not reply_target_text and not _has_inline_data_marker(text):
            return _finish(
                state, tracing_hook,
                "What should go in the spreadsheet? Send me the items in the same message "
                "or tell me the columns and rows, and I'll make it.",
                ok=False,
            )
        try:
            if base is None:
                prompt = text + (f"\n\nQuoted message:\n{reply_target_text}" if reply_target_text else "")
                spec = await _fill(settings, prompt, Spec, lambda s: s, client)
                summary = f"I made the spreadsheet “{spec.title}”."
            else:
                fixed = _fixed_edit(text, base)
                if fixed is not None:
                    spec = apply_edit(base, fixed)
                else:
                    first = base.sheets[0]
                    shown = json.dumps({"columns": [c.model_dump(mode="json") for c in first.columns],
                                        "row_count": len(first.rows),
                                        "sample_rows": first.model_dump(mode="json")["rows"][:5]})
                    spec = await _fill(settings, f"Current sheet: {shown}\n\nChange requested: {text}",
                                       Edit, lambda e: apply_edit(base, e), client)
                summary = "I made a new version and left the original unchanged."
                if from_upload:
                    summary += " It has the first sheet's values only, not your file's formulas or formatting."
            record = _save_version(
                spec,
                folder,
                as_csv=bool(re.search(r"\bcsv\b", text, re.IGNORECASE)),
                summary=summary,
                marker=marker,
                source_message_id=source_message_id,
            )
        except Exception as exc:
            logger.warning("make_spreadsheet failed error_type=%s", type(exc).__name__)
            return _finish(state, tracing_hook, FAILED, ok=False)
    reply, ok = await _deliver(record, folder, chat_id, channel, source_message_id)
    return _finish(state, tracing_hook, reply, ok=ok)


def _finish(state: Any, tracing_hook: Any, reply: str, *, ok: bool) -> str:
    state.tool_results.append(
        classify_tool_result(TOOL_NAME, reply, outcome="success" if ok else "error", source="deterministic_sheet")
    )
    tracing_hook.record_deterministic_tool(TOOL_NAME, result="ok" if ok else "error")
    return reply
