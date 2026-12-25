"""Run one saved request unattended (HEA-336 slice 3a). Cron wiring and delivery are slice 3b."""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

from nanobot.agent.tools.base import Tool

from hearth_nb.scheduled_tasks.guard import (
    READ_ONLY_TOOLS,
    ScheduledRunGate,
    build_scheduled_registry,
    preflight_refusal,
    scheduled_run,
)
from hearth_nb.scheduled_tasks.schedule import UNSAFE_REQUEST
from hearth_nb.scheduled_tasks.store import ScheduledJob


@dataclass(frozen=True)
class ScheduledRunResult:
    reply: str
    held_approval: bool  # the reply carries one approval prompt the caller must deliver


async def run_scheduled_request(
    job: ScheduledJob,
    *,
    settings: Any,
    tool_pool: Iterable[Tool],
    approval_gate: Any,
) -> ScheduledRunResult:
    if not job.has_safe_text():
        return ScheduledRunResult(UNSAFE_REQUEST, False)
    refusal = preflight_refusal(job.request_text)
    if refusal is not None:
        return ScheduledRunResult(refusal, False)
    from hearth_nb.app import chat

    gate = ScheduledRunGate(approval_gate)
    pool = (tool for tool in tool_pool if tool.name in READ_ONLY_TOOLS) if job.read_only else tool_pool
    registry = build_scheduled_registry(pool, gate, job.chat_id)
    with scheduled_run():
        reply = await chat(
            job.request_text,
            settings=settings,
            registry=registry,
            approval_gate=gate,
            chat_id=job.chat_id,
            trace_channel="scheduled",
            # Private-chat assumption: the chat's own user owns any approval this run holds.
            user_id=job.chat_id,
        )
    if gate.held_prompt is not None and gate.held_prompt not in reply:
        reply = f"{reply}\n\n{gate.held_prompt}".strip()
    return ScheduledRunResult(reply, gate.held_prompt is not None)
