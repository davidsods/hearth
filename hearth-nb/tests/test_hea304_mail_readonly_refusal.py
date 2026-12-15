"""HEA-304: deterministic read-only refusal for Mail write requests."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, reset_mail_backend_for_tests, set_mail_backend_for_tests
from hearth_nb.mail.write_refusal import MAIL_ACCESS_READ_ONLY_REPLY, user_message_requests_mail_write_refusal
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
    "forward this email to John",
    "forward that message to backup@example.com",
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


_FALSE_POSITIVE_PHRASINGS = (
    "mark chapter 5 as read",
    "archive this slack message",
    "why did Apple delete my email feature",
    "what does archive mean in email clients",
    "why does Gmail archive old email",
    "empty the trash",
)


@pytest.mark.parametrize("phrase", _FALSE_POSITIVE_PHRASINGS)
def test_explain_and_non_mail_phrasings_not_refused(
    phrase: str, tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    assert user_message_requests_mail_write_refusal(phrase) is False
    ctx = _minimal_ctx(tracing_settings, phrase)
    assert not MailWriteRefusalHandler().match(ctx)


def test_send_that_reply_pending_send_not_readonly_refusal(
    tracing_settings, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore, bind_approval_user_id
    from hearth_nb.send.flags import HEARTH_NB_SEND_ENABLED_ENV
    from hearth_nb.tools.outbound_send import SendOutboundMessageTool
    from hearth_nb.tools.registry import wrap_tool
    from hearth_nb.turn import prepare as prepare_mod

    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    from hearth_nb.approvals import _APPROVAL_USER_ID

    owner_token = bind_approval_user_id("u1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea304-pending",
        impact=ImpactTag.OUTBOUND,
    )

    async def _setup_and_run() -> tuple[str | None, str]:
        out = await wrapped.execute(
            recipient="sam@example.com",
            channel="email",
            text="Thanks for the update",
        )
        assert "APPROVAL_REQUIRED" in str(out)
        assert gate.has_pending("hea304-pending")
        provider = MagicMock()
        provider.aclose = AsyncMock()
        config = MagicMock()
        config.workspace_path = tracing_settings.data_dir / "nb"
        registry = ToolRegistry()
        registry.register(wrapped)
        from hearth_nb.integrity_hook import TurnIntegrityState
        from hearth_nb.intent_router import TurnIntent, classify_turn_intent
        from hearth_nb.turn_policy import TurnRoute

        user_text = "send that reply"
        turn_route = TurnRoute(
            turn_intent=classify_turn_intent("Email sam@example.com that Thanks for the update"),
        )
        assert turn_route.turn_intent == TurnIntent.GATED_SEND
        ctx = TurnContext(
            user_text=user_text,
            settings=tracing_settings,
            config=config,
            chat_id="hea304-pending",
            trace_channel="test",
            history=None,
            turn_route=turn_route,
            provider=provider,
            registry=registry,
            approval_gate=gate,
            state=TurnIntegrityState(user_text=user_text),
            prior_messages=None,
            channel_deliveries=None,
            system_prompt=None,
            model_user_text=None,
            doc_view=None,
            file_context=None,
            source_message_id=None,
            reply_target_text=None,
            user_id="u1",
        )
        assert not MailWriteRefusalHandler().match(ctx)
        _, approval_reply, _, _ = await prepare_mod.prepare_turn_context(
            user_text,
            settings=tracing_settings,
            config=config,
            system_prompt=None,
            registry=registry,
            tool_pool=None,
            approval_gate=gate,
            chat_id="hea304-pending",
            prior_messages=None,
            integrity_state=TurnIntegrityState(user_text=user_text),
            channel_deliveries=None,
            trace_channel="test",
            model_user_text=None,
            inbound_document_view=None,
            uploaded_file_context=None,
            turn_route=turn_route,
            source_message_id=None,
            reply_target_text=None,
            user_id="u1",
            provider=provider,
        )
        monkeypatch.setattr("hearth_nb.turn.pipeline.prefetch_urls_for_turn", AsyncMock())
        from hearth_nb.turn.protocol import HandlerResult

        agent_loop = AsyncMock(return_value=HandlerResult(reply="agent fallback"))
        monkeypatch.setattr(
            "hearth_nb.turn.handlers.agent_loop.AgentLoopHandler.handle",
            agent_loop,
        )
        pipe_reply = await run_handler_pipeline(ctx)
        return approval_reply, pipe_reply

    try:
        approval_reply, pipe_reply = asyncio.run(_setup_and_run())
        assert approval_reply is not None
        assert "yes" in approval_reply.lower()
        assert "read-only" not in approval_reply.lower()
        assert MAIL_ACCESS_READ_ONLY_REPLY not in pipe_reply
        assert "read-only" not in (pipe_reply or "").lower()
    finally:
        _APPROVAL_USER_ID.reset(owner_token)