"""Completion teardown: browser-before-provider order and cleanup on failure."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_nb.briefing.runtime import (
    BriefingTurnContext,
    get_briefing_turn_context,
    set_briefing_turn_context,
)
from hearth_nb.fetch_relevance import bind_fetch_turn_context
from hearth_nb.reminders.runtime import ReminderTurnContext, get_reminder_turn_context, set_reminder_turn_context
from hearth_nb.turn.completion import complete_handler_path, teardown_browser_then_provider
from hearth_nb.turn.protocol import HandlerResult


@pytest.fixture
def tracing_settings(monkeypatch: pytest.MonkeyPatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    from hearth_nb.app import load_settings

    return load_settings()


def test_teardown_closes_browser_before_provider(tracing_settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    order: list[str] = []

    async def _exercise() -> None:
        async def _browser():
            order.append("browser")

        async def _provider():
            order.append("provider")

        ctx = _ctx(tracing_settings)
        ctx.provider.aclose = _provider
        ctx.fetch_ctx = bind_fetch_turn_context(user_query="q", num_ctx=4096)
        monkeypatch.setattr(
            "hearth_nb.turn.completion._close_browser_turn_session_if_enabled",
            _browser,
        )
        await teardown_browser_then_provider(
            ctx,
            close_provider=True,
            reset_pref_memory=False,
            reset_fetch=True,
            reset_briefing=False,
        )
        assert ctx.fetch_ctx is None

    asyncio.run(_exercise())
    assert order == ["browser", "provider"]


def test_complete_handler_resets_context_when_provider_close_raises(
    tracing_settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    order: list[str] = []

    async def _exercise() -> None:
        ctx = _ctx(tracing_settings)
        ctx.fetch_ctx = bind_fetch_turn_context(user_query="q", num_ctx=4096)
        set_reminder_turn_context(
            ReminderTurnContext(chat_id="c", user_turn_text="q", untrusted_document_text=None)
        )

        async def _browser():
            order.append("browser")

        async def _boom():
            order.append("provider")
            raise RuntimeError("provider close failed")

        ctx.provider.aclose = _boom
        monkeypatch.setattr(
            "hearth_nb.turn.completion._close_browser_turn_session_if_enabled",
            _browser,
        )

        with pytest.raises(RuntimeError, match="provider close failed"):
            await complete_handler_path(
                ctx,
                HandlerResult(
                    reply="hi",
                    close_provider=True,
                    reset_fetch=True,
                ),
            )
        assert ctx.fetch_ctx is None
        assert get_reminder_turn_context() is None

    asyncio.run(_exercise())
    assert order == ["browser", "provider"]


def test_teardown_resets_briefing_when_browser_raises(tracing_settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")

    async def _exercise() -> None:
        async def _browser():
            raise RuntimeError("browser shutdown failed")

        ctx = _ctx(tracing_settings)
        ctx.fetch_ctx = bind_fetch_turn_context(user_query="q", num_ctx=4096)
        set_briefing_turn_context(BriefingTurnContext(chat_id="c", user_turn_text="q"))
        monkeypatch.setattr(
            "hearth_nb.turn.completion._close_browser_turn_session_if_enabled",
            _browser,
        )

        with pytest.raises(RuntimeError, match="browser shutdown failed"):
            await teardown_browser_then_provider(
                ctx,
                close_provider=True,
                reset_pref_memory=False,
                reset_fetch=True,
                reset_briefing=True,
            )
        assert ctx.fetch_ctx is None
        assert get_briefing_turn_context() is None

    asyncio.run(_exercise())


def _ctx(settings):
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn_policy import TurnRoute

    provider = MagicMock()
    provider.aclose = AsyncMock()
    config = MagicMock()
    config.workspace_path = settings.data_dir / "nb"
    return TurnContext(
        user_text="hello",
        settings=settings,
        config=config,
        chat_id="hearth-nb",
        trace_channel="test",
        history=None,
        turn_route=TurnRoute(),
        provider=provider,
        registry=ToolRegistry(),
        approval_gate=None,
        state=TurnIntegrityState(user_text="hello"),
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