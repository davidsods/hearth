"""Deterministic spreadsheet aggregates before the nanobot loop (HEA-252 follow-up)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.sheets import (
    SheetComputeResult,
    TableData,
    column_clarification_reply,
    execute_sheet_query,
    infer_sheet_query,
    is_tabular_document_kind,
    user_message_requests_sheet_aggregate,
)
from hearth_nb.documents.sheets_flag import sheets_enabled_from_env
from hearth_nb.tools.sheets_tool import QUERY_SPREADSHEET_TOOL_NAME
from hearth_nb.tracing_hook import TracingHook

if TYPE_CHECKING:
    from hearth_nb.app import HearthSettings
    from hearth_nb.documents.prompt import DocumentView


@dataclass
class SpreadsheetTurnSetup:
    early_reply: str | None = None


def _format_sheet_reply(computed: SheetComputeResult) -> str | None:
    value = computed.value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        if value == int(value):
            value = int(value)
        else:
            value = round(value, 2)
    return f"The {computed.label} is {value}."


def try_resolve_stored_spreadsheet_aggregate(
    user_text: str,
    *,
    data_dir: Path,
    chat_id: str,
) -> str | None:
    if not sheets_enabled_from_env():
        return None
    if not user_message_requests_sheet_aggregate(user_text):
        return None
    stored = document_memory_store(data_dir).get_thread_document(chat_id)
    if stored is None or not is_tabular_document_kind(stored.kind):
        return None
    table = getattr(stored, "table", None)
    if not isinstance(table, TableData):
        return None
    clarify = column_clarification_reply(user_text, table)
    if clarify:
        return clarify
    query = infer_sheet_query(user_text, table)
    if query is None:
        return None
    computed = execute_sheet_query(table, query)
    if computed is None:
        return None
    formatted = _format_sheet_reply(computed)
    if formatted is None:
        return None
    return formatted


def apply_spreadsheet_turn_before_agent(
    user_text: str,
    *,
    settings: HearthSettings,
    chat_id: str,
    doc_view: DocumentView | None,
    tracing_hook: TracingHook,
) -> SpreadsheetTurnSetup:
    if not settings.sheets_enabled or not settings.document_qa_enabled:
        return SpreadsheetTurnSetup()
    body = try_resolve_stored_spreadsheet_aggregate(
        user_text,
        data_dir=settings.data_dir,
        chat_id=chat_id,
    )
    if body is None:
        return SpreadsheetTurnSetup()
    tracing_hook.record_deterministic_tool(QUERY_SPREADSHEET_TOOL_NAME, result=body)
    return SpreadsheetTurnSetup(early_reply=body)