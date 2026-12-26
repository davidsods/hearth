"""HEA-531: exact answers from a named or recently sent spreadsheet."""

from __future__ import annotations

from hearth_nb import sheet_analysis
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class SheetAnalysisHandler:
    name = "sheet_analysis_early"

    def match(self, ctx: TurnContext) -> bool:
        return sheet_analysis.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await sheet_analysis.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(sheet_analysis.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
