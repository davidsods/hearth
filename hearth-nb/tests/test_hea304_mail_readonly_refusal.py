"""HEA-304: deterministic read-only refusal for Mail write requests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, reset_mail_backend_for_tests, set_mail_backend_for_tests
from hearth_nb.mail.write_refusal import MAIL_ACCESS_READ_ONLY_REPLY
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.handlers.mail_write_refusal import MailWriteRefusalHandler
from hearth_nb.turn.pipeline import run_handler_pipeline
from hearth_nb.turn.registry import HANDLER_ORDER

_WRITE_PHRASINGS = (
    "delete my latest email",
    "please delete that email from my inbox",
    "remove all emails from billing@example.com",
    "trash this message in Mail",
    "archive my inbox please",
    "archive the email from Sam",
    "mark this email as read",
    "mark my emails as read in Mail",
    "mark as read the latest mail",
    "move this email to trash",
    "move email to Archive folder",
    "forward all my email",
    "forward all my emails to backup",
    "permanently delete messages in my mail",
    "erase every email in my inbox",
    "empty the junk mail bin",
)


@pytest.fixture
def tracing_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    from hearth_nb.app import load_settings

    return load_settings()


def _minimal_ctx(settings, user_text: str) -> TurnContext:
    provider = MagicMock()
    provider.aclose = AsyncMock()
    config = MagicMock()
    config.workspace_path = settings.data_dir / "nb"
    config.agents.defaults.model = "llama3.2"
    config.agents.defaults.context_window_tokens = 8192
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.turn_policy import TurnRoute

    return TurnContext(
        user_text=user_text,
        settings=settings,
        config=config,
        chat_id="hearth-nb",
        trace_channel="test",
        history=None,
        turn_route=TurnRoute(),
        provider=provider,
        registry=ToolRegistry(),
        approval_gate=None,
        state=TurnIntegrityState(user_text=user_text),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt=None,
        model_user_text=None,
        doc_view=None,
        file_context=None,
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
    )


@pytest.fixture(autouse=True)
def _reset_mail() -> None:
    yield
    reset_mail_backend_for_tests()


@pytest.mark.parametrize("phrase", _WRITE_PHRASINGS)
def test_write_phrasings_refused_without_tools(
    phrase: str, tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    ctx = _minimal_ctx(tracing_settings, phrase)
    from hearth_nb.integrity_hook import HearthIntegrityHook
    from hearth_nb.tracing_hook import TracingHook
    from hearth_nb import tracing as trace_db

    handler = MailWriteRefusalHandler()
    assert handler.match(ctx)

    with trace_db.turn_trace(
        tracing_settings,
        source="hearth-nb",
        channel="test",
        chat_id=ctx.chat_id,
        user_message=phrase,
    ) as traced:
        ctx.traced = traced
        ctx.tracing_hook = TracingHook(
            traced,
            model_name="llama3.2",
            num_ctx=4096,
            registry=ctx.registry,
        )
        ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(ctx.registry, ctx.state)
        outcome = asyncio.run(handler.handle(ctx))

    assert outcome is not None
    assert "read-only" in outcome.reply
    assert outcome.reply == MAIL_ACCESS_READ_ONLY_REPLY
    assert not ctx.state.tool_results
    rt = trace_db.get_tracing(tracing_settings)
    assert rt is not None
    turn = rt.store.recent_turns(1)[0]
    events = rt.store.events_for(turn["trace_id"]) or []
    assert not any(ev.get("name") == "why_tool" for ev in events)


@pytest.mark.parametrize(
    "phrase",
    (
        "summarize my latest email",
        "search my mail for invoice",
        "what's in my inbox",
    ),
)
def test_read_phrasings_not_refused(phrase: str, tracing_settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    ctx = _minimal_ctx(tracing_settings, phrase)
    handler = MailWriteRefusalHandler()
    assert not handler.match(ctx)


def test_flag_off_handler_does_not_match(tracing_settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_MAIL_READ_ENABLED", raising=False)
    ctx = _minimal_ctx(tracing_settings, "delete all my email")
    assert not MailWriteRefusalHandler().match(ctx)


def test_reply_to_sam_still_drafts_when_draft_flag_on(
    tracing_settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_DRAFT_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    fake = FakeMailBackend(
        (
            MailMessageRow("1", "Sam Chen <sam@example.com>", "Hi", "2026-12-01T10:00:00+00:00"),
        ),
    )
    set_mail_backend_for_tests(fake)
    monkeypatch.setattr(
        "hearth_nb.send_turn.apply_send_turn_before_agent",
        AsyncMock(return_value=MagicMock(early_reply=None)),
    )
    monkeypatch.setattr("hearth_nb.turn.pipeline.prefetch_urls_for_turn", AsyncMock())
    agent_loop = AsyncMock(return_value="agent should not run")
    monkeypatch.setattr(
        "hearth_nb.turn.handlers.agent_loop.AgentLoopHandler.handle",
        agent_loop,
    )

    ctx = _minimal_ctx(tracing_settings, "reply to Sam saying hi")
    reply = asyncio.run(run_handler_pipeline(ctx))
    assert "has not been sent" in reply
    assert "read-only" not in reply.lower()
    agent_loop.assert_not_awaited()


def test_handler_order_after_send_and_mail_draft() -> None:
    order = list(HANDLER_ORDER)
    assert order.index("mail_draft_early") < order.index("send_early")
    assert order.index("send_early") < order.index("mail_write_refusal_early")