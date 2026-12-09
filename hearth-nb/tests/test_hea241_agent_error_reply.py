"""Agent loop returns partial reply when nanobot reports error + content (main contract)."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


def test_agent_loop_returns_reply_when_error_and_content_both_set(
    monkeypatch: pytest.MonkeyPatch, tmp_path,
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    from nanobot.agent.runner import AgentRunResult

    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn.handlers.agent_loop import AgentLoopHandler
    from hearth_nb.turn.protocol import HandlerResult

    provider = MagicMock()
    provider.aclose = AsyncMock()
    config = MagicMock()
    config.workspace_path = MagicMock()
    config.agents.defaults.model = "m"
    config.agents.defaults.context_window_tokens = 4096

    from hearth_nb.integrity_hook import HearthIntegrityHook, TurnIntegrityState
    from hearth_nb.turn_policy import TurnRoute
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.app import load_settings

    settings = load_settings()
    ctx = TurnContext(
        user_text="hi",
        settings=settings,
        config=config,
        chat_id="t",
        trace_channel="test",
        history=None,
        turn_route=TurnRoute(),
        provider=provider,
        registry=ToolRegistry(),
        approval_gate=None,
        state=TurnIntegrityState(user_text="hi"),
        prior_messages=None,
        channel_deliveries=None,
        system_prompt="sys",
        model_user_text=None,
        doc_view=None,
        file_context=None,
        source_message_id=None,
        reply_target_text=None,
        user_id=None,
    )
    ctx.traced = MagicMock()
    ctx.traced.enabled = False
    hook = MagicMock()
    hook.tools_invoked = []
    ctx.tracing_hook = hook
    ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(ctx.registry, ctx.state)

    async def _fake_run(spec):
        return MagicMock(final_content="partial ok", error="tool timeout")

    with (
        patch("hearth_nb.turn.handlers.agent_loop.estimate_turn_prompt_tokens", return_value=1),
        patch("hearth_nb.turn.handlers.agent_loop.compose_hearth_system_prompt", return_value="sys"),
        patch("hearth_nb.turn.handlers.agent_loop.AgentRunner") as Runner,
    ):
        Runner.return_value.run = _fake_run
        outcome = asyncio.run(AgentLoopHandler().handle(ctx))

    assert isinstance(outcome, HandlerResult)
    assert outcome.skip_turn_completion is True
    assert outcome.reply == "partial ok"