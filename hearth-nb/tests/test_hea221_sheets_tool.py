"""HEA-221: spreadsheet answers must use query_spreadsheet, not inlined cells."""

from __future__ import annotations

import asyncio
import csv
import json
from pathlib import Path

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.document_memory import HearthDbStore, document_memory_store
from hearth_nb.documents.ingest import ingest_inbound_document
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.prompt import prepare_document_view
from hearth_nb.documents.sheets import (
    SHEET_MAX_ROWS,
    SpreadsheetStoreError,
    TableData,
    build_spreadsheet_handle_summary,
    spreadsheet_prompt_has_cell_values,
    table_from_payload,
    table_to_payload,
    validate_table_for_storage,
)
from hearth_nb.documents.types import InboundDocument
from hearth_nb.intent_router import (
    TurnIntent,
    build_turn_route,
    classify_turn_intent,
    resolve_turn_route,
)
from hearth_nb.tool_prepare import SPREADSHEET_INTENT_TOOLS, offered_tools_for_user_turn
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.sheets_tool import QUERY_SPREADSHEET_TOOL_NAME
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


@pytest.fixture
def fake_ollama() -> FakeOllamaServer:
    server = FakeOllamaServer(model_name="llama3.2")
    server.start()
    try:
        yield server
    finally:
        server.stop()


def _settings_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, base_url: str) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")


def _write_csv(path: Path, rows: list[list[str]]) -> None:
    with path.open("w", newline="", encoding="utf-8") as handle:
        writer = csv.writer(handle)
        writer.writerows(rows)


def _combined_user_prompt(fake_ollama: FakeOllamaServer) -> str:
    body = fake_ollama.state.chat_requests[-1]
    messages = body.get("messages") or []
    return "\n".join(str(m.get("content") or "") for m in messages if m.get("role") == "user")


def test_resolve_turn_route_offers_spreadsheet_tool_gpt_oss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "gpt-oss:20b")
    fake_ollama.state.model_name = "gpt-oss:20b"
    settings = load_settings()
    route = asyncio.run(
        resolve_turn_route("What is the total of the sales column?", settings)
    )
    assert route.tool_allowlist is not None
    assert QUERY_SPREADSHEET_TOOL_NAME in route.tool_allowlist


def test_intent_router_offers_spreadsheet_tool_llama_and_gpt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    text = "What is the total of the sales column?"
    assert classify_turn_intent(text) == TurnIntent.SPREADSHEET
    route = build_turn_route(text, TurnIntent.SPREADSHEET)
    assert route.tool_allowlist == SPREADSHEET_INTENT_TOOLS
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "gpt-oss:20b")
    offered = offered_tools_for_user_turn(
        text, [t.name for t in build_hearth_tool_pool()]
    )
    assert QUERY_SPREADSHEET_TOOL_NAME in offered


def test_stored_csv_prompt_has_no_cell_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    table = table_from_payload(
        table_to_payload(
            TableData(
                headers=("Month", "Sales"),
                rows=(("Jan", "100"), ("Feb", "200")),
            )
        )
    )
    excerpt = build_spreadsheet_handle_summary(filename="sales.csv", table=table)
    assert "100" not in excerpt
    assert "200" not in excerpt
    assert "Sales" in excerpt
    assert not spreadsheet_prompt_has_cell_values(excerpt, table)


def test_deliver_csv_sum_invokes_query_spreadsheet(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    path = tmp_path / "sales.csv"
    _write_csv(
        path,
        [
            ["Month", "Sales"],
            ["Jan", "10"],
            ["Feb", "20"],
            ["Mar", "30"],
        ],
    )
    fake_ollama.state.set_chat_script(
        ChatScript(
            replies=[
                {
                    "tool_calls": [
                        {
                            "id": "call_sheet",
                            "type": "function",
                            "function": {
                                "name": QUERY_SPREADSHEET_TOOL_NAME,
                                "arguments": json.dumps(
                                    {"question": "total of the sales column"}
                                ),
                            },
                        }
                    ]
                },
                {"content": "The total of the Sales column is 60."},
            ]
        )
    )
    inbound = InboundDocument(
        filename="sales.csv",
        file_key="csv-sum",
        path=path,
        mime_type="text/csv",
    )
    reply = asyncio.run(
        deliver_inbound_document_turn(
            load_settings(),
            "chat-csv-tool",
            "What is the total of the sales column?",
            inbound,
        )
    )
    assert "60" in reply
    tools = fake_ollama.state.chat_requests[0].get("tools") or []
    names = {t.get("function", {}).get("name") for t in tools if isinstance(t, dict)}
    assert QUERY_SPREADSHEET_TOOL_NAME in names
    prompt = _combined_user_prompt(fake_ollama)
    assert "Jan" not in prompt
    assert ",10," not in prompt
    assert ",20," not in prompt
    assert ",30," not in prompt


def test_followup_sum_uses_spreadsheet_tool(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "sales.csv"
    _write_csv(path, [["Month", "Sales"], ["Jan", "10"], ["Feb", "20"], ["Mar", "30"]])
    inbound = InboundDocument(
        filename="sales.csv",
        file_key="csv-follow",
        path=path,
        mime_type="text/csv",
    )
    asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-follow",
            "Here is the spreadsheet.",
            inbound,
        )
    )
    stored = document_memory_store(settings.data_dir).get_thread_document("chat-follow")
    assert stored is not None
    assert stored.table is not None

    fake_ollama.state.set_chat_script(
        ChatScript(
            replies=[
                {
                    "tool_calls": [
                        {
                            "id": "call_sheet2",
                            "type": "function",
                            "function": {
                                "name": QUERY_SPREADSHEET_TOOL_NAME,
                                "arguments": json.dumps(
                                    {"question": "total of the sales column"}
                                ),
                            },
                        }
                    ]
                },
                {"content": "The total is 60."},
            ]
        )
    )
    reply = asyncio.run(
        chat(
            "total of the sales column",
            settings=settings,
            chat_id="chat-follow",
            trace_channel="telegram",
        )
    )
    assert "60" in reply
    names = {
        t.get("function", {}).get("name")
        for t in (fake_ollama.state.chat_requests[-1].get("tools") or [])
        if isinstance(t, dict)
    }
    assert QUERY_SPREADSHEET_TOOL_NAME in names


def test_flag_off_unchanged_for_csv(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    monkeypatch.delenv("HEARTH_NB_SHEETS_ENABLED", raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    path = tmp_path / "nums.csv"
    _write_csv(path, [["A", "B"], ["1", "2"]])
    reply = asyncio.run(
        deliver_inbound_document_turn(
            load_settings(),
            "chat-off",
            "What's the total of column B?",
            InboundDocument(
                filename="nums.csv",
                file_key="off",
                path=path,
                mime_type="text/csv",
            ),
        )
    )
    assert "couldn't read" in reply.lower()
    assert not fake_ollama.state.chat_requests


def test_binary_csv_ingest_fail_closed_no_stored_or_prompt_cells(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fake_ollama: FakeOllamaServer
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    settings = load_settings()
    path = tmp_path / "binary.csv"
    path.write_bytes(b"Month,Sales\x00\xff\nJan,LEAKED_CELL\nFeb,200")
    memory = document_memory_store(settings.data_dir)
    chat_id = "chat-binary-csv"
    inbound = InboundDocument(
        filename="binary.csv",
        file_key="binary",
        path=path,
        mime_type="text/csv",
    )
    outcome = asyncio.run(
        ingest_inbound_document(
            settings,
            memory,
            chat_id,
            "What is the total of the sales column?",
            inbound,
        )
    )
    assert not outcome.ok
    assert memory.get_thread_document(chat_id) is None
    doc_view = prepare_document_view(
        memory,
        chat_id,
        "What is the total of the sales column?",
        num_ctx=settings.ollama_num_ctx,
        just_ingested=False,
    )
    assert doc_view is None

    reply = asyncio.run(
        deliver_inbound_document_turn(
            settings,
            chat_id,
            "What is the total of the sales column?",
            inbound,
        )
    )
    assert "couldn't read" in reply.lower()
    assert "LEAKED_CELL" not in reply
    assert not fake_ollama.state.chat_requests


def test_six_thousand_row_csv_stores_no_cell_values(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    path = tmp_path / "huge.csv"
    rows = [["Month", "Sales"]] + [[f"M{i}", f"CELL{i}"] for i in range(SHEET_MAX_ROWS + 1)]
    _write_csv(path, rows)
    settings = load_settings()
    memory = document_memory_store(settings.data_dir)
    outcome = asyncio.run(
        ingest_inbound_document(
            settings,
            memory,
            "chat-huge-csv",
            "Here is the sheet",
            InboundDocument(
                filename="huge.csv",
                file_key="huge",
                path=path,
                mime_type="text/csv",
            ),
        )
    )
    assert not outcome.ok
    assert "too large" in outcome.user_message.lower()
    stored = memory.get_thread_document("chat-huge-csv")
    assert stored is None


def test_validate_table_rejects_oversize_cell() -> None:
    table = TableData(headers=("A",), rows=(("x" * 40_000,),))
    with pytest.raises(SpreadsheetStoreError):
        validate_table_for_storage(table)


def test_validate_table_rejects_oversize_serialized_grid() -> None:
    wide = "z" * 400
    rows = tuple((wide,) for _ in range(SHEET_MAX_ROWS))
    table = TableData(headers=("Col",), rows=rows)
    with pytest.raises(SpreadsheetStoreError):
        validate_table_for_storage(table)


def test_malformed_stored_table_still_returns_document(tmp_path: Path) -> None:
    import json

    db = tmp_path / "hearth.db"
    store = HearthDbStore(db)
    body = json.dumps(
        {
            "segments": ["SPREADSHEET_HANDLE=thread"],
            "table": {"headers": "not-a-list", "rows": []},
        }
    )
    with store._conn:  # noqa: SLF001 — seed corrupt legacy row
        store._conn.execute(
            """
            INSERT INTO thread_documents (
                chat_id, file_key, filename, kind, body_json, chars_total,
                pages_total, last_segment_start, last_segment_end, updated_at
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, 0, 0, ?)
            """,
            (
                "chat-bad-table",
                "k",
                "data.csv",
                "csv",
                body,
                10,
                1,
                "2026-01-01T00:00:00+00:00",
            ),
        )
        store._conn.commit()
    stored = store.get_thread_document("chat-bad-table")
    assert stored is not None
    assert stored.table is None
    assert stored.segments == ("SPREADSHEET_HANDLE=thread",)