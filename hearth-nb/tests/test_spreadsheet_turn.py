"""HEA-252: deterministic spreadsheet turn gating and formatting."""

from __future__ import annotations

import asyncio
import csv
import math
from pathlib import Path

import pytest
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb import tracing
from hearth_nb.app import chat, load_settings
from hearth_nb.briefing.runtime import get_briefing_turn_context
from hearth_nb.document_memory import document_memory_store
from hearth_nb.documents.pipeline import deliver_inbound_document_turn
from hearth_nb.documents.sheets import SheetComputeResult, TableData, table_to_payload
from hearth_nb.documents.types import InboundDocument
from hearth_nb.fetch_relevance import turn_user_query_for_fetch
from hearth_nb.spreadsheet_turn import (
    _format_sheet_reply,
    apply_spreadsheet_turn_before_agent,
)
from hearth_nb.tracing_hook import TracingHook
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


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf])
def test_format_sheet_reply_skips_non_finite_floats(value: float) -> None:
    computed = SheetComputeResult(label="sum of sales", value=value, detail=f"sum={value}")
    assert _format_sheet_reply(computed) is None


def test_format_sheet_reply_integer_like_float() -> None:
    computed = SheetComputeResult(label="sum of sales", value=60.0, detail="sum=60.0")
    assert _format_sheet_reply(computed) == "The sum of sales is 60."


def test_apply_spreadsheet_turn_requires_document_qa(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_DOCUMENT_QA_ENABLED", raising=False)
    settings = load_settings()
    assert settings.sheets_enabled
    assert not settings.document_qa_enabled
    turn = tracing.TurnTrace(trace_id="t" * 32, runtime=None)
    hook = TracingHook(
        turn,
        model_name="llama3.2",
        num_ctx=4096,
        registry=ToolRegistry(),
    )
    setup = apply_spreadsheet_turn_before_agent(
        "What is the total of the sales column?",
        settings=settings,
        chat_id="no-doc-qa",
        doc_view=None,
        tracing_hook=hook,
    )
    assert setup.early_reply is None


def test_spreadsheet_early_reply_resets_fetch_and_briefing_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    _settings_env(monkeypatch, tmp_path, fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")
    settings = load_settings()
    path = tmp_path / "sales.csv"
    _write_csv(path, [["Month", "Sales"], ["Jan", "10"], ["Feb", "20"], ["Mar", "30"]])
    inbound = InboundDocument(
        filename="sales.csv",
        file_key="ctx-reset",
        path=path,
        mime_type="text/csv",
    )
    asyncio.run(
        deliver_inbound_document_turn(
            settings,
            "chat-ctx",
            "Here is the spreadsheet.",
            inbound,
        )
    )
    assert document_memory_store(settings.data_dir).get_thread_document("chat-ctx") is not None
    prior_requests = len(fake_ollama.state.chat_requests)
    fake_ollama.state.set_chat_script(
        ChatScript(replies=[{"content": "Model must not run for deterministic sheet sum."}])
    )
    reply = asyncio.run(
        chat(
            "What is the total of the sales column?",
            settings=settings,
            chat_id="chat-ctx",
            trace_channel="telegram",
        )
    )
    assert "60" in reply
    assert len(fake_ollama.state.chat_requests) == prior_requests
    assert turn_user_query_for_fetch() == ""
    assert get_briefing_turn_context() is None


def test_stored_sheet_sum_skipped_when_document_qa_disabled(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake_ollama: FakeOllamaServer,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", fake_ollama.base_url)
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    monkeypatch.setenv("HEARTH_NB_SHEETS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_DOCUMENT_QA_ENABLED", raising=False)
    settings = load_settings()
    store = document_memory_store(settings.data_dir)
    table = TableData(headers=("Sales",), rows=(("10",), ("20",), ("30",)))
    store.upsert_thread_document(
        "chat-no-qa",
        file_key="no-qa",
        filename="sales.csv",
        kind="csv",
        segments=["sales data"],
        chars_total=10,
        pages_total=1,
        table_payload=table_to_payload(table),
    )
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "No deterministic sheet path."}]))
    prior = len(fake_ollama.state.chat_requests)
    reply = asyncio.run(
        chat(
            "What is the total of the sales column?",
            settings=settings,
            chat_id="chat-no-qa",
            trace_channel="telegram",
        )
    )
    assert "60" not in reply
    assert len(fake_ollama.state.chat_requests) > prior