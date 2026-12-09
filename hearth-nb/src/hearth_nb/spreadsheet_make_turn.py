"""Fixed code path for "make a spreadsheet" and sheet edits, flag-gated (HEA-113)."""

from __future__ import annotations

import hashlib
import json
import logging
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

import httpx
from pydantic import BaseModel

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.files import safe_file_key
from hearth_nb.documents.make_sheet import (
    Edit,
    Formula,
    Operation,
    Spec,
    apply_edit,
    spec_from_table,
    write_csv,
    write_xlsx,
)
from hearth_nb.documents.sheets import TableData, is_tabular_document_kind
from hearth_nb.file_delivery import send_telegram_file
from hearth_nb.flags import flag_env_value
from hearth_nb.intent_router_ollama import _ollama_native_base

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings

logger = logging.getLogger(__name__)

FLAG = "HEARTH_NB_MAKE_SPREADSHEET_ENABLED"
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
_REFERS_BACK = re.compile(r"\b(?:this|these|that|those)\b", re.IGNORECASE)

_PROMPT = (
    "You fill a JSON schema for a spreadsheet. Use only data from the user's message; "
    "when they ask for a template, use short sensible row labels and null amounts. "
    "Each row has one value per column. Dates are YYYY-MM-DD. For computed columns set "
    "formula and put null in that cell. Put number columns to be summed in totals. "
    "Never write a totals row yourself. Respond with JSON only."
)


async def _fill(settings: Any, user: str, model: type[BaseModel], check, client: httpx.AsyncClient | None):
    """Ask the local model for schema JSON; retry once on invalid output, then raise."""
    messages = [{"role": "system", "content": _PROMPT}, {"role": "user", "content": user}]
    owned = client is None
    client = client or httpx.AsyncClient(timeout=120.0)
    try:
        for attempt in (1, 2):
            resp = await client.post(
                f"{_ollama_native_base(settings)}/api/chat",
                json={"model": settings.ollama_model, "messages": messages, "stream": False,
                      "format": model.model_json_schema(),
                      "options": {"num_ctx": settings.ollama_num_ctx, "temperature": 0}},
            )
            resp.raise_for_status()
            content = str((resp.json().get("message") or {}).get("content", ""))
            try:
                return check(model.model_validate_json(content))
            except (ValueError, TypeError) as exc:
                logger.info("make_spreadsheet invalid schema attempt=%d", attempt)
                if attempt == 2:
                    raise
                messages += [{"role": "assistant", "content": content},
                             {"role": "user", "content": f"That was invalid: {str(exc)[:600]}. Send corrected JSON."}]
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


def _save_files(spec: Spec, folder: Path, *, as_csv: bool) -> list[Path]:
    """Write a new version; an existing file is never overwritten."""
    stem = re.sub(r"[^\w-]+", "-", spec.title).strip("-_")[:60] or "spreadsheet"
    version = 1
    while list(folder.glob(f"{stem}-v{version}[.-]*")):
        version += 1
    base = f"{stem}-v{version}"
    paths = [folder / f"{base}.xlsx"]
    write_xlsx(spec, paths[0])
    if as_csv:
        for i, sheet in enumerate(spec.sheets, 1):
            paths.append(folder / (f"{base}.csv" if len(spec.sheets) == 1 else f"{base}-{i}.csv"))
            write_csv(sheet, paths[-1])
    return paths


async def _deliver(record: dict[str, Any], folder: Path, chat_id: str, channel: str) -> str:
    names = ", ".join(record["files"])
    if channel != "telegram":
        return f"{record['summary']} Saved {names} in {folder}."
    if not record.get("sent"):
        results = [await send_telegram_file(chat_id, folder / n) for n in record["files"]]
        record["sent"] = all(results)
    if record["sent"]:
        return f"{record['summary']} Sent {names}."
    return f"I saved {names} in {folder}, but sending it in Telegram failed."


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
    saved = _load_state(folder / "state.json")
    turns: dict[str, Any] = saved.get("turns", {})
    record = turns.get(source_message_id or "")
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
        elif _REFERS_BACK.search(text) and not reply_target_text and not re.search(r"[\n:,]", text):
            return _finish(state, tracing_hook, "Send me the items in the same message and I'll make the spreadsheet.", ok=False)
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
            folder.mkdir(parents=True, exist_ok=True, mode=0o700)
            paths = _save_files(spec, folder, as_csv=bool(re.search(r"\bcsv\b", text, re.IGNORECASE)))
        except Exception as exc:
            logger.warning("make_spreadsheet failed error_type=%s", type(exc).__name__)
            return _finish(state, tracing_hook, FAILED, ok=False)
        record = {"summary": summary, "files": [p.name for p in paths]}
        saved["spec"] = spec.model_dump(mode="json")
        saved["upload_seen"] = marker
    reply = await _deliver(record, folder, chat_id, channel)
    if source_message_id:
        turns[source_message_id] = record
    saved["turns"] = dict(list(turns.items())[-50:])
    (folder / "state.json").write_text(json.dumps(saved), encoding="utf-8")
    return _finish(state, tracing_hook, reply, ok=channel != "telegram" or record["sent"])


def _finish(state: Any, tracing_hook: Any, reply: str, *, ok: bool) -> str:
    state.tool_results.append(
        classify_tool_result(TOOL_NAME, reply, outcome="success" if ok else "error", source="deterministic_sheet")
    )
    tracing_hook.record_deterministic_tool(TOOL_NAME, result="ok" if ok else "error")
    return reply
