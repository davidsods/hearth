"""Finalize memory contract per shortcut (notebook vs others)."""

from __future__ import annotations

import asyncio
from unittest.mock import MagicMock, patch

import pytest

from hearth_nb.turn.completion import complete_handler_path
from hearth_nb.turn.protocol import HandlerResult


@pytest.fixture
def tracing_settings(monkeypatch: pytest.MonkeyPatch, tmp_path):
    from pathlib import Path

    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    from hearth_nb.app import load_settings

    return load_settings()


def test_notebook_finalize_falls_back_to_document_store(tracing_settings) -> None:
    ctx = _ctx(tracing_settings)
    ctx.state.memory = None
    with patch("hearth_nb.turn.completion.document_memory_store") as doc_store:
        doc_store.return_value = MagicMock(name="doc_mem")
        with patch("hearth_nb.turn.completion.finalize_turn_reply", return_value="ok") as fin:
            asyncio.run(
                complete_handler_path(
                    ctx,
                    HandlerResult(
                        reply="nb",
                        run_finalize_reply=True,
                        finalize_fallback_document_store=True,
                        close_provider=False,
                    ),
                )
            )
        fin.assert_called_once()
        assert fin.call_args.kwargs["memory"] is doc_store.return_value


def test_weather_finalize_uses_state_memory_only(tracing_settings) -> None:
    ctx = _ctx(tracing_settings)
    ctx.state.memory = None
    with patch("hearth_nb.turn.completion.document_memory_store") as doc_store:
        with patch("hearth_nb.turn.completion.finalize_turn_reply", return_value="ok") as fin:
            asyncio.run(
                complete_handler_path(
                    ctx,
                    HandlerResult(reply="wx", run_finalize_reply=True, close_provider=False),
                )
            )
        doc_store.assert_not_called()
        assert fin.call_args.kwargs["memory"] is None


def _ctx(settings):
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn_policy import TurnRoute

    provider = MagicMock()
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