"""HEA-546: the private log of home, car and personal upkeep."""

from __future__ import annotations

from hearth_nb import upkeep_log
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class UpkeepLogHandler:
    name = "upkeep_log_early"

    def match(self, ctx: TurnContext) -> bool:
        return upkeep_log.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await upkeep_log.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(upkeep_log.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
