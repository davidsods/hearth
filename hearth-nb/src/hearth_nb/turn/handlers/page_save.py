"""HEA-428: save something from the page the chat just read."""

from __future__ import annotations

from hearth_nb import page_save
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class PageSaveHandler:
    name = "page_save"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
            return False
        return page_save.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await page_save.handle_turn(ctx)
        return None if reply is None else HandlerResult(reply=reply, reset_fetch=True, reset_briefing=True)
