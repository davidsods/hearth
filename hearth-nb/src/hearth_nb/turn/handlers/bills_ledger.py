"""HEA-542: the private list of subscriptions and recurring bills."""

from __future__ import annotations

from hearth_nb import bills_ledger
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class BillsLedgerHandler:
    name = "bills_ledger_early"

    def match(self, ctx: TurnContext) -> bool:
        return bills_ledger.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = bills_ledger.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(bills_ledger.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
