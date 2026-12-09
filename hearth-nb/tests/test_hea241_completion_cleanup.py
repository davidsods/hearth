"""Completion teardown: provider close vs ContextVar cleanup ordering."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from hearth_nb.turn.completion import complete_handler_path
from hearth_nb.turn.protocol import HandlerResult


def test_complete_handler_resets_context_when_provider_close_raises(tracing_settings) -> None:
    from hearth_nb.turn.context import TurnContext

    ctx = _ctx(tracing_settings)
    reset_calls: list[str] = []

    async def _boom():
        raise RuntimeError("provider close failed")

    ctx.provider.aclose = _boom

    with patch(
        "hearth_nb.turn.completion.reset_turn_context_vars",
        new_callable=AsyncMock,
        side_effect=lambda *a, **k: reset_calls.append("reset"),
    ):
        with pytest.raises(RuntimeError, match="provider close failed"):
            asyncio.run(
                complete_handler_path(
                    ctx,
                    HandlerResult(
                        reply="hi",
                        close_provider=True,
                        reset_pref_memory=True,
                    ),
                )
            )
    assert reset_calls == ["reset"]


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


@pytest.fixture
def tracing_settings(monkeypatch: pytest.MonkeyPatch, tmp_path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    from hearth_nb.app import load_settings

    return load_settings()