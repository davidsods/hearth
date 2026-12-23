from __future__ import annotations

from hearth_nb.pdf_form_turn import try_fill_pdf_form_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class PdfFormHandler:
    name = "pdf_form_early"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        reply = await try_fill_pdf_form_turn(
            ctx.user_text,
            settings=ctx.settings,
            chat_id=ctx.chat_id,
            state=ctx.state,
            tracing_hook=ctx.tracing_hook,
            channel=ctx.trace_channel,
        )
        if reply is None:
            return None
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_pref_memory=True,
            reset_fetch=True,
            reset_briefing=True,
        )
