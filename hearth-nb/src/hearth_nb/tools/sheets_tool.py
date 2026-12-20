"""Spreadsheet Q&A tool when HEARTH_NB_SHEETS_ENABLED (HEA-221)."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.sanitize import sanitize_document_text
from hearth_nb.documents.sheets import (
    SheetQuery,
    TableData,
    execute_sheet_query,
    filtered_count_relevant_to_table,
    infer_sheet_query,
    is_tabular_document_kind,
    resolve_column_index,
    sheets_enabled_from_env,
)
from hearth_nb.documents.sheets_flag import HEARTH_NB_SHEETS_ENABLED_ENV
from hearth_nb.reminders.runtime import get_reminder_turn_context

QUERY_SPREADSHEET_TOOL_NAME = "query_spreadsheet"

_OFF = f"Spreadsheet Q&A is disabled ({HEARTH_NB_SHEETS_ENABLED_ENV}=false)."


def _data_dir() -> Path | None:
    raw = (os.environ.get("HEARTH_DATA_DIR") or "").strip()
    if not raw:
        return None
    return Path(raw).expanduser()


def _thread_table(chat_id: str) -> tuple[TableData, str] | None:
    data_dir = _data_dir()
    if data_dir is None:
        return None
    stored = document_memory_store(data_dir).get_thread_document(chat_id)
    if stored is None or not is_tabular_document_kind(stored.kind):
        return None
    table = getattr(stored, "table", None)
    if not isinstance(table, TableData):
        return None
    return table, stored.filename


def _query_from_args(
    table: TableData,
    *,
    question: str,
    op: str,
    column: str,
    group_column: str,
) -> SheetQuery | None:
    if question.strip():
        return infer_sheet_query(question, table)
    op_token = (op or "").strip().lower()
    if op_token not in {"sum", "mean", "min", "max", "count", "group_max"}:
        return None
    col_index = resolve_column_index(table, column)
    if col_index is None:
        return None
    group_index: int | None = None
    if op_token == "group_max":
        group_index = resolve_column_index(table, group_column)
        if group_index is None:
            return None
    return SheetQuery(
        op=op_token,  # type: ignore[arg-type]
        column_index=col_index,
        group_column_index=group_index,
    )


class QuerySpreadsheetTool(Tool):
    @property
    def name(self) -> str:
        return QUERY_SPREADSHEET_TOOL_NAME

    @property
    def description(self) -> str:
        return (
            "Answer questions about the user's uploaded spreadsheet (CSV or XLSX) on this thread. "
            "Always use this for totals, sums, averages, min, max, row counts, and which row had "
            "the highest value in a column. Pass the user's full question in question, or op "
            "plus column when obvious."
        )

    @property
    def parameters(self) -> dict[str, Any]:
        return {
            "type": "object",
            "properties": {
                "question": {
                    "type": "string",
                    "description": "The user's spreadsheet question verbatim.",
                },
                "op": {
                    "type": "string",
                    "description": "sum, mean, min, max, count, or group_max when not using question.",
                },
                "column": {
                    "type": "string",
                    "description": "Column header name or letter (A, B, ...).",
                },
                "group_column": {
                    "type": "string",
                    "description": "Group-by column for group_max only.",
                },
            },
        }

    async def execute(
        self,
        *,
        question: str = "",
        op: str = "",
        column: str = "",
        group_column: str = "",
        **_: Any,
    ) -> ToolResult:
        if not sheets_enabled_from_env():
            return ToolResult(_OFF)
        ctx = get_reminder_turn_context()
        chat_id = (ctx.chat_id if ctx else "") or ""
        if not chat_id:
            return ToolResult(
                "TOOL_ERROR: No chat context for spreadsheet lookup. "
                "Ask the user to resend the file."
            )
        loaded = _thread_table(chat_id)
        if loaded is None:
            return ToolResult(
                "TOOL_ERROR: No spreadsheet is stored on this chat. "
                "Ask the user to upload the CSV or XLSX again."
            )
        table, filename = loaded
        if ctx is not None and not filtered_count_relevant_to_table(ctx.user_turn_text, table):
            return ToolResult("TOOL_ERROR: That filtered-count question does not match the active spreadsheet.")
        query = _query_from_args(
            table,
            question=question,
            op=op,
            column=column,
            group_column=group_column,
        )
        if query is None:
            return ToolResult(
                "TOOL_ERROR: I could not map that question to a column and operation. "
                "Name the column (header or letter) and whether you want total, average, min, or max."
            )
        computed = execute_sheet_query(table, query)
        if computed is None:
            return ToolResult(
                "TOOL_ERROR: I could not compute that from the spreadsheet "
                f"({filename}). Check the column has numeric values."
            )
        raw = (
            f"Computed from {Path(filename).name}: {computed.label} = {computed.value} "
            f"({computed.detail})."
        )
        return ToolResult(sanitize_document_text(raw))


def sheets_tools() -> list[Tool]:
    return [QuerySpreadsheetTool()]