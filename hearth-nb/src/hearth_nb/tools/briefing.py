"""Daily briefing tools (HEA-50)."""

from __future__ import annotations

import os
from pathlib import Path

from typing import Any, Callable, Coroutine

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.briefing.runtime import (
    get_briefing_service,
    get_briefing_turn_context,
    nb_briefing_enabled,
    parse_briefing_local_time,
)
from hearth_nb.reminders.runtime import default_user_timezone

_OFF = "Daily briefing is disabled (HEARTH_NB_BRIEFING_ENABLED=false)."


class _T(Tool):
    def __init__(self, name: str, desc: str, schema: dict, fn: Callable[..., Coroutine[Any, Any, str]]):
        self._n, self._d, self._s, self._fn = name, desc, schema, fn

    @property
    def name(self) -> str:
        return self._n

    @property
    def description(self) -> str:
        return self._d

    @property
    def parameters(self) -> dict:
        return self._s

    async def execute(self, **kw: Any) -> ToolResult:
        return ToolResult(_OFF if not nb_briefing_enabled() else await self._fn(**kw))


def _svc():
    from hearth_nb.app import _parse_allowed_chat_ids

    class _S:
        data_dir = Path(os.environ["HEARTH_DATA_DIR"]).expanduser()
        telegram_allowed_chat_ids = _parse_allowed_chat_ids()

    service = get_briefing_service(_S())
    if service is None:
        raise RuntimeError("briefing off")
    return service


async def _configure(hour: int | None = None, minute: int | None = None, **_):
    turn = get_briefing_turn_context()
    if not turn or not turn.chat_id:
        return "TOOL_ERROR: Cannot configure briefing without chat context."
    parsed = parse_briefing_local_time(turn.user_turn_text)
    h = hour if hour is not None else (parsed[0] if parsed else None)
    m = minute if minute is not None else (parsed[1] if parsed else 0)
    if h is None:
        return "What time should I send your morning briefing? For example: 7:30 AM."
    return await _svc().configure(chat_id=turn.chat_id, hour=int(h), minute=int(m or 0), tz=default_user_timezone())


async def _stop(**_):
    turn = get_briefing_turn_context()
    if not turn or not turn.chat_id:
        return "TOOL_ERROR: Cannot stop briefing without chat context."
    return await _svc().stop_schedule(chat_id=turn.chat_id)


def briefing_tools() -> list[Tool]:
    cfg = {"type": "object", "properties": {"hour": {"type": "integer"}, "minute": {"type": "integer"}}, "required": []}
    return [
        _T("configure_daily_briefing", "Set or move the daily morning briefing.", cfg, _configure),
        _T("stop_daily_briefing", "Stop the daily morning briefing.", {"type": "object", "properties": {}, "required": []}, _stop),
    ]
