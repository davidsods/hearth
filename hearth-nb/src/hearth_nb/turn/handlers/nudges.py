"""HEA-497: the answer to a nudge, and turning nudges off or on."""

from __future__ import annotations

from hearth_nb import nudges
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class NudgesHandler:
    name = "nudges"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
            return False
        return nudges.turn_should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await nudges.handle_turn(ctx)
        if reply is None:
            return None
        return HandlerResult(reply=redact_secrets(reply), reset_fetch=True, reset_briefing=True, tools_invoked=["nudges"])
