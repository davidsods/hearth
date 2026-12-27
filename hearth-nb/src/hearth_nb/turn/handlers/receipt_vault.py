"""HEA-540: purchases, warranties and return dates saved from receipts."""

from __future__ import annotations

from hearth_nb import receipt_vault
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class ReceiptVaultHandler:
    name = "receipt_vault_early"

    def match(self, ctx: TurnContext) -> bool:
        return receipt_vault.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await receipt_vault.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(receipt_vault.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
