"""HEA-253: regression tests for review follow-ups from merged PRs #321, #342, #343."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest
from nanobot.providers.base import LLMResponse

from document_fixtures import build_text_pdf
from hearth_nb import tracing as trace_db
from hearth_nb.document_turn import document_view_for_chat_turn
from hearth_nb.documents.prompt import should_attach_stored_document
from hearth_nb.documents.sheets import (
    TableData,
    column_clarification_reply,
    infer_sheet_query,
)
from hearth_nb.turn_policy import route_turn, user_message_requests_stub_capability
from hearth_nb.why_command import WHY_TURN_LABEL


def test_badreply_skips_why_turn(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.eval_draft import telegram_badreply_reply

    chat_id = 4242
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS", str(chat_id))
    db = tmp_path / "traces.db"
    store = trace_db.TraceStore(db)
    now = time.time()
    try:
        store.begin_turn(trace_db.TurnTrace("w" * 32))
        store.upsert_turn(
            {
                "trace_id": "w" * 32,
                "started_at": now,
                "ended_at": now + 0.1,
                "duration_ms": 1.0,
                "source": "hearth-nb",
                "channel": "telegram",
                "chat_ref": trace_db.chat_ref(f"telegram:{chat_id}"),
                "user_message": "/why",
                "intent": "why",
                "tool_profile": "none",
                "tools_offered": [],
                "tools_invoked": [],
                "model": "",
                "num_ctx": 0,
                "final_reply": "Why that reply\n\nIntent: test",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": WHY_TURN_LABEL,
            }
        )
        store.begin_turn(trace_db.TurnTrace("r" * 32))
        store.upsert_turn(
            {
                "trace_id": "r" * 32,
                "started_at": now - 10,
                "ended_at": now - 9,
                "duration_ms": 1.0,
                "source": "hearth-nb",
                "channel": "telegram",
                "chat_ref": trace_db.chat_ref(f"telegram:{chat_id}"),
                "user_message": "What is 2+2?",
                "intent": "everyday",
                "tool_profile": "none",
                "tools_offered": [],
                "tools_invoked": [],
                "model": "m",
                "num_ctx": 4096,
                "final_reply": "4",
                "status": "ok",
                "error": "",
                "retries": 0,
                "label": "",
            }
        )
    finally:
        store.close()

    monkeypatch.setenv("HEARTH_EVAL_CAPTURE_DIR", str(tmp_path / "cap"))
    monkeypatch.setattr(trace_db, "get_tracing", lambda _s: None)

    from hearth_nb.app import load_settings

    settings = load_settings()
    reply = telegram_badreply_reply(settings, chat_id, "")
    assert reply is not None
    assert "What is 2+2?" in reply
    assert "/why" not in reply


def test_why_turn_does_not_trigger_prune_eviction(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb import tracing

    db = tmp_path / "t.db"
    monkeypatch.setenv("HEARTH_TRACING_MAX_TURNS", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    runtime = tracing.TracingRuntime(db, max_turns=1, max_mb=50)
    with runtime.turn(
        source="t",
        channel="telegram",
        chat_id="1",
        user_message="answered",
        label="",
    ) as turn:
        turn.final_reply = "real reply"
    with runtime.turn(
        source="t",
        channel="telegram",
        chat_id="1",
        user_message="/why",
        label="why",
    ) as turn:
        turn.final_reply = "Why that reply"

    store = tracing.TraceStore(db)
    try:
        assert store.latest_for_chat(
            [trace_db.chat_ref("telegram:1")], require_reply=True, exclude_label="why"
        )["user_message"] == "answered"
    finally:
        store.close()


def test_sales_partial_headers_ask_which_column() -> None:
    table = TableData(headers=("Gross Sales", "Net Sales"), rows=())
    assert infer_sheet_query("What is the total of Sales?", table) is None
    clarify = column_clarification_reply("What is the total of Sales?", table)
    assert clarify is not None
    assert "Which column" in clarify
    assert "Gross Sales" in clarify
    assert "Net Sales" in clarify


def test_column_in_stop_word_uses_sales_column() -> None:
    table = TableData(headers=("In", "Sales"), rows=(("1", "10"),))
    q = infer_sheet_query("What is the total of the sales column in this CSV?", table)
    assert q == infer_sheet_query("What is the total of the sales column?", table)
    assert q is not None and q.column_index == table.headers.index("Sales")


def test_curly_quoted_mail_subject_keeps_mail_stub(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    text = "Search my email for the subject \u201cHow long to drive to Yosemite?\u201d"
    assert user_message_requests_stub_capability(text)


def test_attached_pdf_drive_question_keeps_document_context(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import load_settings
    from hearth_nb.document_memory import document_memory_store

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    settings = load_settings()
    chat_id = "hea253-pdf"
    body = "Drive to Yosemite on highway 120 takes about four hours."
    document_memory_store(settings.data_dir).upsert_thread_document(
        chat_id,
        file_key="trip",
        filename="trip.pdf",
        kind="text",
        segments=[body],
        chars_total=len(body),
        pages_total=1,
    )
    prompt = "Using the attached PDF, how long to drive to Yosemite?"
    assert should_attach_stored_document(
        prompt, just_ingested=False, stored_segments=(body,)
    )
    view, route = document_view_for_chat_turn(
        prompt,
        settings=settings,
        chat_id=chat_id,
        turn_route=route_turn(prompt),
    )
    assert view is not None
    assert "highway 120" in view.excerpt


def test_pdf_travel_followup_requests_the_route_that_qualifies_the_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.app import HearthOllamaProvider, chat, load_settings
    from hearth_nb.documents.pipeline import deliver_inbound_document_turn
    from hearth_nb.documents.prompt import excerpt_from_rendered_document
    from hearth_nb.documents.types import InboundDocument

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_NB_DOCUMENT_QA_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    settings = load_settings()
    body = "Plan to drive to Lake Alder via County Road 17; allow about two hours."
    path = tmp_path / "trip.pdf"
    path.write_bytes(build_text_pdf([body]))
    caption = "Trip plan"
    question = "Using the attached PDF, how long to drive to Lake Alder?"
    expected = "The drive takes about two hours via County Road 17."
    prompts = []

    async def respond(self, messages, tools=None, **kwargs):
        assert not tools
        prompt = messages[-1]["content"]
        prompts.append(prompt)
        content = "The file describes a trip to Lake Alder."
        if question in prompt:
            assert excerpt_from_rendered_document(prompt) == body
            if "If the answer is a travel time, include the route it applies to" in prompt:
                content = expected
            else:
                content = "The drive takes about two hours."
        return LLMResponse(content=content, finish_reason="stop")

    monkeypatch.setattr(HearthOllamaProvider, "chat", respond)
    monkeypatch.setattr(HearthOllamaProvider, "chat_stream", respond)

    async def run() -> str:
        upload_reply = await deliver_inbound_document_turn(
            settings, "trip", caption, InboundDocument(filename=path.name, file_key="trip", path=path)
        )
        assert "I read trip.pdf" in upload_reply
        return await chat(question, settings=settings, chat_id="trip")

    reply = asyncio.run(run())
    assert len(prompts) == 2
    assert question in prompts[-1]
    assert expected in reply
