"""Full-agent eval turn entry (HEA-158): routes through hearth_nb for live Ollama runs."""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any

from pydantic_ai.models.test import TestModel


@dataclass
class EvalTurnResult:
    """Minimal handle_turn-shaped result for eval grading."""

    reply: str
    tools_invoked: list[str]
    preference_saved: tuple[str, str] | None = None
    trace_id: str = ""


async def run_full_agent_turn(
    runtime: Any,
    chat_id: str,
    prompt: str,
    *,
    model: TestModel | None,
    inbound_document: Any | None = None,
    case_timeout_sec: float,
    trace_ctx: Any | None = None,
) -> EvalTurnResult:
    """Run one eval turn: mock/TestModel via daemon ConversationService; live via hearth_nb."""
    kwargs: dict[str, Any] = {}
    if model is not None:
        kwargs["model_override"] = model
    if inbound_document is not None:
        kwargs["inbound_document"] = inbound_document

    if model is not None or inbound_document is not None:
        turn_task = asyncio.create_task(
            runtime.service.handle_turn(chat_id, prompt, **kwargs)
        )
        try:
            turn = await asyncio.wait_for(turn_task, timeout=case_timeout_sec)
        except asyncio.TimeoutError:
            turn_task.cancel()
            try:
                await turn_task
            except asyncio.CancelledError:
                pass
            if trace_ctx is not None:
                trace_ctx.status = "timeout"
            raise
        pref = turn.preference_saved if turn.preference_saved else None
        return EvalTurnResult(
            reply=turn.reply,
            tools_invoked=list(turn.tools_invoked),
            preference_saved=pref,
            trace_id=getattr(turn, "trace_id", "") or "",
        )

    # Live full-agent: single-turn hearth_nb (tools/policy port follows in later tickets).
    from hearth_nb.app import chat, load_settings

    daemon_settings = runtime.config.settings
    prev: dict[str, str | None] = {}
    env_keys = {
        "HEARTH_OLLAMA_BASE_URL": getattr(daemon_settings, "ollama_base_url", None)
        or os.environ.get("HEARTH_OLLAMA_BASE_URL"),
        "HEARTH_OLLAMA_MODEL": daemon_settings.ollama_model,
        "HEARTH_OLLAMA_NUM_CTX": str(daemon_settings.ollama_num_ctx),
    }
    for key, value in env_keys.items():
        if value is None:
            continue
        prev[key] = os.environ.get(key)
        os.environ[key] = str(value)
    try:
        nb_settings = load_settings()
        reply = await asyncio.wait_for(
            chat(prompt, settings=nb_settings),
            timeout=case_timeout_sec,
        )
    finally:
        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    return EvalTurnResult(
        reply=reply or "",
        tools_invoked=[],
        trace_id=getattr(trace_ctx, "trace_id", "") if trace_ctx is not None else "",
    )