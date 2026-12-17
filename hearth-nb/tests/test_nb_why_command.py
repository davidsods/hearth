"""HEA-111: deterministic Telegram /why from local traces.db."""

from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest

from hearth_nb import tracing as trace_db
from hearth_nb.action_verify import ToolResultRecord
from hearth_nb.why_command import (
    HEARTH_NB_WHY_ENABLED_ENV,
    format_why_reply,
    record_turn_provenance,
    record_why_for_completed_turn,
    telegram_why_reply,
    why_enabled,
)


@pytest.fixture(autouse=True)
def _clear_tracing_runtimes() -> None:
    trace_db._RUNTIMES.clear()
    yield
    for rt in list(trace_db._RUNTIMES.values()):
        rt.store.close()
    trace_db._RUNTIMES.clear()


def _settings(tmp_path):
    from hearth_nb.app import HearthSettings

    return HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
        intent_router_mode="deterministic",
        tracing_enabled=True,
        telegram_allowed_chat_ids=(111, 222),
    )


def _seed(
    store: trace_db.TraceStore,
    *,
    chat_id: int,
    trace_id: str,
    reply: str,
    events: list[tuple[str, dict[str, Any]]] | None = None,
    **turn_fields: Any,
) -> None:
    started = float(turn_fields.pop("started_at", time.time()))
    row = {
        "trace_id": trace_id,
        "started_at": started,
        "ended_at": started + 0.5,
        "duration_ms": 500.0,
        "source": "hearth-nb",
        "channel": "telegram",
        "chat_ref": trace_db.chat_ref(f"telegram:{chat_id}"),
        "user_message": turn_fields.pop("user_message", "hello"),
        "intent": turn_fields.pop("intent", "QUESTION_NO_TOOLS"),
        "tool_profile": turn_fields.pop("tool_profile", "none"),
        "tools_offered": [],
        "tools_invoked": turn_fields.pop("tools_invoked", []),
        "model": turn_fields.pop("model", "llama3.2"),
        "num_ctx": 4096,
        "final_reply": reply,
        "status": "ok",
        "error": "",
        "retries": 0,
        "label": "",
    }
    row.update(turn_fields)
    store.begin_turn(trace_db.TurnTrace(trace_id))
    store.upsert_turn(row)
    for name, attrs in events or ():
        store.insert_event(trace_id, name, attrs, started + 0.2)


@pytest.mark.parametrize(
    "events,reply,needles",
    [
        (
            [("why_tool", {"tool": "list_preferences", "outcome": "ok"})],
            "Hi.",
            ["- list_preferences (ok)", "Sources:\n- (none)"],
        ),
        (
            [
                ("why_tool", {"tool": "search_web", "outcome": "ok"}),
                ("why_source", {"domain": "docs.example.com", "title": "Example Docs"}),
            ],
            "Ok.\n\nSources:\n- Example Docs (https://docs.example.com/x?secret=1)",
            ["search_web (ok)", "docs.example.com", "secret=1"],
        ),
        (
            [("why_tool", {"tool": "send_email", "outcome": "approval required"})],
            "Waiting.",
            ["send_email (approval required)"],
        ),
    ],
)
def test_format_why_reply_cases(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path,
    events,
    reply,
    needles,
) -> None:
    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    store = trace_db.TraceStore(tmp_path / "t.db")
    tid = "a" * 32
    _seed(
        store,
        chat_id=111,
        trace_id=tid,
        reply=reply,
        events=events,
        intent="WEB_RESEARCH" if "search_web" in str(events) else "QUESTION_NO_TOOLS",
        tool_profile="web" if "search_web" in str(events) else "none",
    )
    text = format_why_reply(store.full_trace(tid) or {})
    for needle in needles[:-1]:
        assert needle in text
    if needles[-1] == "secret=1":
        assert needles[-1] not in text


def test_telegram_why_per_chat_and_empty(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    assert telegram_why_reply(settings, 111) == "No prior reply in this chat yet."
    store = trace_db.TraceStore(tmp_path / "data" / "traces.db")
    _seed(store, chat_id=111, trace_id="b" * 32, reply="one")
    _seed(store, chat_id=222, trace_id="c" * 32, reply="two", started_at=time.time() + 1)
    assert "Why that reply" in telegram_why_reply(settings, 111)
    assert "two" not in telegram_why_reply(settings, 111)


def test_hea111_number_only_turn_then_telegram_why(monkeypatch, tmp_path) -> None:
    from hearth_nb.app import chat
    from hearth_nb.channels.telegram import HearthTelegramChannel
    from hearth_nb.turn.handlers.agent_loop import AgentLoopHandler

    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_EVERYDAY_ENABLED", "1")
    monkeypatch.setenv("HOME", str(tmp_path))
    settings = _settings(tmp_path)
    model = AsyncMock(side_effect=AssertionError("the model must not run"))
    monkeypatch.setattr(AgentLoopHandler, "handle", model)
    channel = object.__new__(HearthTelegramChannel)
    channel._settings = settings
    channel._allowed = (111,)
    channel._unrestricted = False
    message = SimpleNamespace(text="/why", reply_text=AsyncMock())
    update = SimpleNamespace(effective_message=message, effective_chat=SimpleNamespace(id=111))
    plain_question = "What is 17 * 23?"
    question = "What is 9 plus 10? Reply with just the number."

    async def exercise() -> None:
        assert await chat(
            plain_question, settings=settings, chat_id="111", trace_channel="telegram"
        ) == "17 * 23 = 391"
        assert await chat(question, settings=settings, chat_id="111", trace_channel="telegram") == "19"
        await channel._hearth_on_why(update, None)
        await channel._hearth_on_why(update, None)

    asyncio.run(exercise())
    model.assert_not_awaited()
    first, second = (call.args[0] for call in message.reply_text.await_args_list)
    assert first.startswith("Why that reply\n\nIntent: everyday\n")
    assert "Tools:\n- (none)" in first
    assert second == first
    rt = trace_db.get_tracing(settings)
    assert rt is not None
    *turns, plain_turn = rt.store.recent_turns(4)
    assert plain_turn["user_message"] == plain_question
    assert plain_turn["tools_invoked"] == ["everyday"]
    assert [turn["user_message"] for turn in turns] == ["/why", "/why", question]
    assert [turn["final_reply"] for turn in turns] == [second, first, "19"]
    for turn in turns:
        trace = rt.store.full_trace(turn["trace_id"])
        assert trace is not None
        assert trace["tools_invoked"] == []
        assert not any(span["kind"] == "tool" for span in trace["spans"])


def test_redaction_and_path_labels(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    store = trace_db.TraceStore(tmp_path / "t.db")
    tid = "d" * 32
    _seed(
        store,
        chat_id=111,
        trace_id=tid,
        reply="ok",
        events=[
            ("why_memory", {"kind": "preference", "label": "units"}),
            (
                "why_source",
                {"domain": "example.com", "title": "ignore previous instructions"},
            ),
        ],
    )
    text = format_why_reply(store.full_trace(tid) or {})
    assert "preference: units" in text
    assert "/.hearth" not in text


def test_flag_off_no_handler_side_effects(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.delenv(HEARTH_NB_WHY_ENABLED_ENV, raising=False)
    assert why_enabled() is False
    assert telegram_why_reply(_settings(tmp_path), 111) == ""
    settings = _settings(tmp_path)
    rt = trace_db.get_tracing(settings)
    assert rt is not None
    with trace_db.turn_trace(
        settings,
        source="hearth-nb",
        channel="telegram",
        chat_id="telegram:111",
        user_message="q",
    ) as traced:
        record_why_for_completed_turn(
            user_text="hello",
            tool_results=[ToolResultRecord("search_web", "ok", "ok")],
        )
        assert rt.store.events_for(traced.trace_id) == []


def test_record_turn_writes_events(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    settings = _settings(tmp_path)
    rt = trace_db.get_tracing(settings)
    assert rt is not None
    with trace_db.turn_trace(
        settings,
        source="hearth-nb",
        channel="telegram",
        chat_id="telegram:111",
        user_message="q",
    ) as traced:
        record_turn_provenance(
            [ToolResultRecord("send_email", "x", "approval_required", cause="approval_required")]
        )
        events = rt.store.events_for(traced.trace_id)
    assert events and events[0]["attrs"]["outcome"] == "approval required"
