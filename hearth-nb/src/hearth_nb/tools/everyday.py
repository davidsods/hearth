"""Everyday compute tool (math, units, dates, time zones) when the nb flag is on."""

from __future__ import annotations

from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb.everyday import EVERYDAY_PATH_MARKER
from hearth_nb.everyday_runtime import nb_everyday_enabled, try_resolve_everyday

_OFF = "Everyday helpers are disabled (HEARTH_NB_EVERYDAY_ENABLED=false)."


class EverydayComputeTool(Tool):
    @property
    def name(self) -> str:
        return "everyday_compute"

    @property
    def description(self) -> str:
        return (
            "Deterministic math, unit conversion, calendar dates, and civil time zones. "
            "Pass the user's full question verbatim."
        )

    @property
    def parameters(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "The math, conversion, date, or time-zone question to answer.",
                },
            },
            "required": ["query"],
        }

    async def execute(self, *, query: str = "", **_: Any) -> ToolResult:
        if not nb_everyday_enabled():
            return ToolResult(_OFF)
        data_dir = None
        from pathlib import Path
        import os

        raw = (os.environ.get("HEARTH_DATA_DIR") or "").strip()
        if raw:
            data_dir = Path(raw).expanduser()
        resolved = try_resolve_everyday(query, data_dir=data_dir)
        if resolved is None:
            return ToolResult(
                "TOOL_ERROR: I can't compute that from the text provided. "
                "Try a clear arithmetic expression, unit conversion, date, or time-zone question."
            )
        return ToolResult(resolved.reply)


EVERYDAY_TOOL_NAME = "everyday_compute"
EVERYDAY_TRACE_MARKER = EVERYDAY_PATH_MARKER


def everyday_tools() -> list[Tool]:
    return [EverydayComputeTool()]