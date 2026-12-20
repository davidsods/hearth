"""HEA-370: active-sheet relevance must gate filtered-count routing and execution."""

import asyncio
from types import SimpleNamespace

import pytest

import hearth_nb.document_memory as document_memory
from hearth_nb.documents.pipeline import spreadsheet_document_tool_route
from hearth_nb.documents.sheets import TableData, column_clarification_reply
from hearth_nb.tools import sheets_tool
from hearth_nb.turn_policy import TurnRoute

TABLE = TableData(
    ("Item", "Eastern Stock", "Western Stock", "Description"),
    (("Bolt", "Bolt", "Gadget", "senators"), ("Gadget", "Gadget", "Widget", "senators")),
)
UNRELATED = "How many senators are listed?"
UNRELATED_PARTIAL = 'How many senators are listed in the "Stock" column?'


@pytest.fixture
def active_sheet(monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    stored = SimpleNamespace(kind="csv", table=TABLE)
    memory = SimpleNamespace(get_thread_document=lambda _: stored)
    monkeypatch.setattr(document_memory, "document_memory_store", lambda _: memory)
    return SimpleNamespace(data_dir=tmp_path, sheets_enabled=True, document_qa_enabled=True)


@pytest.mark.parametrize("text", [UNRELATED, UNRELATED_PARTIAL, 'How many bolts are listed in the "Western Stock" column?'])
def test_no_tool_offer_for_a_count_not_supported_by_the_table(active_sheet, text):
    assert spreadsheet_document_tool_route(active_sheet, "synthetic", text, TurnRoute()) is None


@pytest.mark.parametrize("text", [
    "How many gadgets are listed?",
    "How many rows are there?",
    'How many gadgets are listed in the "Stock" column?',
    'How many bolts are listed in the "Eastern Stock" column?',
])
def test_tool_offer_keeps_grounded_counts(active_sheet, text):
    route = spreadsheet_document_tool_route(active_sheet, "synthetic", text, TurnRoute())
    assert route is not None and route.tool_allowlist == {"query_spreadsheet"}


def test_unrelated_count_does_not_suggest_partial_headers():
    assert column_clarification_reply(UNRELATED_PARTIAL, TABLE) is None


def test_relevant_partial_header_still_clarifies():
    text = 'How many gadgets are listed in the "Stock" column?'
    reply = column_clarification_reply(text, TABLE)
    assert reply and '"Eastern Stock"' in reply and '"Western Stock"' in reply


@pytest.mark.parametrize(("text", "expected"), [
    (UNRELATED, "TOOL_ERROR:"),
    ("How many rows are there?", "row count = 2"),
])
def test_explicit_row_count_call_respects_the_actual_turn(monkeypatch, text, expected):
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    monkeypatch.setattr(sheets_tool, "_thread_table", lambda _: (TABLE, "synthetic.csv"))
    monkeypatch.setattr(sheets_tool, "get_reminder_turn_context",
                        lambda: SimpleNamespace(chat_id="synthetic", user_turn_text=text))
    result = asyncio.run(sheets_tool.QuerySpreadsheetTool().execute(op="count", column="Item"))
    assert expected in result
