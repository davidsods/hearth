"""nb engine hook for the shared eval harness (live Ollama via hearth_nb.app.chat)."""

from __future__ import annotations

import asyncio
import os
from typing import TYPE_CHECKING, Any

from hearth_daemon.eval.models import HearthEvalOutput

# system_v1 + nanobot context governance (max_tokens reserve) needs >4k ctx (HEA-38).
_MIN_NB_OLLAMA_NUM_CTX = 8192

if TYPE_CHECKING:
    from hearth_daemon.eval.runner import EvalRuntime


async def run_nb_full_agent_turn(
    runtime: EvalRuntime,
    chat_id: str,
    prompt: str,
    *,
    case_timeout_sec: float,
    trace_ctx: Any | None = None,
) -> HearthEvalOutput:
    """Single-turn nb chat; mock/TestModel and documents stay on the old engine path."""
    from hearth_nb.app import chat, load_settings

    del chat_id
    daemon_settings = runtime.config.settings
    prev: dict[str, str | None] = {}
    num_ctx = max(int(daemon_settings.ollama_num_ctx), _MIN_NB_OLLAMA_NUM_CTX)
    env_keys = {
        "HEARTH_OLLAMA_BASE_URL": getattr(daemon_settings, "ollama_base_url", None)
        or os.environ.get("HEARTH_OLLAMA_BASE_URL"),
        "HEARTH_OLLAMA_MODEL": daemon_settings.ollama_model,
        "HEARTH_OLLAMA_NUM_CTX": str(num_ctx),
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
    except asyncio.TimeoutError:
        if trace_ctx is not None:
            trace_ctx.status = "timeout"
        raise
    finally:
        for key, old in prev.items():
            if old is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = old

    if trace_ctx is not None and reply:
        trace_ctx.final_reply = reply
        trace_ctx.tools_invoked = []
    return HearthEvalOutput(
        reply=reply or "",
        tools_invoked=[],
        trace_id=getattr(trace_ctx, "trace_id", "") if trace_ctx is not None else "",
    )
