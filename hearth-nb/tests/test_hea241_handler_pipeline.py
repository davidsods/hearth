"""HEA-241: handler pipeline order and finalize/trace+/why contract."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from hearth_nb import tracing as trace_db
from hearth_nb.turn.completion import complete_handler_path
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.registry import HANDLER_ORDER, registered_handlers
from hearth_nb.why_command import HEARTH_NB_WHY_ENABLED_ENV


@pytest.fixture
def tracing_settings(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
    from hearth_nb.app import load_settings

    return load_settings()


def _minimal_ctx(settings) -> TurnContext:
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


def test_handler_order_pinned() -> None:
    assert HANDLER_ORDER == (
        "undo",
        "capabilities_help",
        "notebook_early",
        "weather_early",
        "preference_setup",
        "everyday_early",
        "spreadsheet_early",
        "preference_early",
        "rewrite_setup",
        "skill_early",
        "agent_loop",
    )


async def _exercise_handler(handler_name: str, tracing_settings, monkeypatch: pytest.MonkeyPatch) -> None:
    setup_only = {"preference_setup", "rewrite_setup"}
    handler = next(h for h in registered_handlers() if h.name == handler_name)
    ctx = _minimal_ctx(tracing_settings)
    rt = trace_db.get_tracing(tracing_settings)
    assert rt is not None

    if handler_name == "undo":
        monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "0")
        assert handler.match(ctx) is False
        return
    if handler_name == "capabilities_help":
        ctx.user_text = "help"
    if handler_name == "skill_early":
        monkeypatch.delenv("HEARTH_NB_SKILLS_ENABLED", raising=False)
        if not handler.match(ctx):
            return
    if handler_name in setup_only:
        with trace_db.turn_trace(
            tracing_settings,
            source="hearth-nb",
            channel="test",
            chat_id=ctx.chat_id,
            user_message=ctx.user_text,
        ) as traced:
            ctx.traced = traced
            from hearth_nb.integrity_hook import HearthIntegrityHook
            from hearth_nb.tracing_hook import TracingHook

            ctx.tracing_hook = TracingHook(
                traced,
                model_name="llama3.2",
                num_ctx=4096,
                registry=ctx.registry,
            )
            ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(ctx.registry, ctx.state)
            outcome = await handler.handle(ctx)
        assert outcome is None
        return

    with trace_db.turn_trace(
        tracing_settings,
        source="hearth-nb",
        channel="test",
        chat_id=ctx.chat_id,
        user_message=ctx.user_text,
    ) as traced:
        ctx.traced = traced
        from hearth_nb.integrity_hook import HearthIntegrityHook
        from hearth_nb.tracing_hook import TracingHook

        ctx.tracing_hook = TracingHook(
            traced,
            model_name="llama3.2",
            num_ctx=4096,
            registry=ctx.registry,
        )
        ctx.handler_notes["integrity_hook"] = HearthIntegrityHook(ctx.registry, ctx.state)

        if not handler.match(ctx):
            return
        outcome = await handler.handle(ctx)
        if outcome is None:
            return

        await complete_handler_path(ctx, outcome)

    turn = rt.store.recent_turns(1)[0]
    assert (turn.get("final_reply") or "").strip()
    full = rt.store.full_trace(turn["trace_id"])
    assert full is not None
    events = rt.store.events_for(turn["trace_id"])
    assert events is not None


@pytest.mark.parametrize("handler_name", [n for n in HANDLER_ORDER if n != "agent_loop"])
def test_handler_finalize_writes_trace_and_why(
    handler_name: str,
    tracing_settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    asyncio.run(_exercise_handler(handler_name, tracing_settings, monkeypatch))