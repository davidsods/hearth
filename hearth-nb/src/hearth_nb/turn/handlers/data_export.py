"""HEA-543: save a readable copy of everything the person has stored."""

from __future__ import annotations

from hearth_nb import data_export
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class DataExportHandler:
    name = "data_export_early"

    def match(self, ctx: TurnContext) -> bool:
        return data_export.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await data_export.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(data_export.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
