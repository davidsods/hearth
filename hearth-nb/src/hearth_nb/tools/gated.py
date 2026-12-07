"""Approval hold inside ``Tool.execute`` (nanobot hooks cannot veto — HEA-131)."""

from __future__ import annotations

import asyncio
import contextvars
import inspect
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.approvals import ApprovalGate, ImpactTag

_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="hearth-nb-approval")
_AGENT_LOOP: contextvars.ContextVar[asyncio.AbstractEventLoop | None] = contextvars.ContextVar(
    "hearth_nb_agent_loop",
    default=None,
)


def bind_agent_event_loop(loop: asyncio.AbstractEventLoop | None) -> contextvars.Token[asyncio.AbstractEventLoop | None]:
    return _AGENT_LOOP.set(loop)


class ApprovalGatedTool(Tool):
    def __init__(
        self,
        inner: Tool,
        *,
        gate: ApprovalGate,
        chat_id: str,
        impact: ImpactTag | None = None,
    ) -> None:
        self._inner = inner
        self._gate = gate
        self._chat_id = chat_id
        self._impact = impact
        if impact is not None:
            self._gate.register_executor(inner.name, self._run_after_yes)

    @property
    def inner(self) -> Tool:
        return self._inner

    @property
    def name(self) -> str:
        return self._inner.name

    @property
    def description(self) -> str:
        return self._inner.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._inner.parameters

    def _impact_for(self, kwargs: dict[str, Any]) -> ImpactTag | None:
        if self._impact is None:
            return None
        if self._inner.name == "create_calendar_event" and not (kwargs.get("attendees") or []):
            return None
        return self._impact

    async def _run_inner(self, **kwargs: Any) -> str:
        out = self._inner.execute(**kwargs)
        if inspect.isawaitable(out):
            out = await out
        return str(out)

    def _run_after_yes(self, payload: dict[str, Any]) -> str:
        args = {k: v for k, v in payload.items() if k not in {"impact", "summary"}}
        coro = self._run_inner(**args)
        agent_loop = _AGENT_LOOP.get()
        if agent_loop is not None:
            future = asyncio.run_coroutine_threadsafe(coro, agent_loop)
            return str(future.result(timeout=120))
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(coro)
        if loop.is_running():
            return _pool.submit(asyncio.run, coro).result()
        return loop.run_until_complete(coro)

    async def execute(self, **kwargs: Any) -> ToolResult:
        from hearth_nb.channels.telegram_progress import notify_telegram_tool_start

        await notify_telegram_tool_start(self._inner.name)
        impact = self._impact_for(kwargs)
        if impact is None:
            return ToolResult(await self._run_inner(**kwargs))
        summary = str(kwargs.get("summary") or f"Run {self._inner.name} ({impact.value})")
        prompt = self._gate.request(
            self._chat_id,
            action_type=self._inner.name,
            impact=impact,
            summary=summary,
            payload=dict(kwargs),
        )
        return ToolResult(
            "APPROVAL_REQUIRED — do not claim the action completed. "
            f"Tell the user: {prompt}"
        )