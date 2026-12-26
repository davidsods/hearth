"""HEA-496: the answer to an offered routine, and turning offers off or on."""

from __future__ import annotations

from hearth_nb import routine_offers
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class RoutineOffersHandler:
    name = "routine_offers"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
            return False
        return routine_offers.turn_should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await routine_offers.handle_turn(ctx)
        if reply is None:
            return None
        return HandlerResult(reply=redact_secrets(reply), reset_fetch=True, reset_briefing=True, tools_invoked=["routine_offers"])
