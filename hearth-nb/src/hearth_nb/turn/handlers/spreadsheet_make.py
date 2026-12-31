from __future__ import annotations

from hearth_nb.spreadsheet_make_turn import (
    try_local_budget_turn,
    try_make_spreadsheet_turn,
)
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class SpreadsheetMakeHandler:
    name = "spreadsheet_make_early"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        local_reply = try_local_budget_turn(
            ctx.user_text,
            settings=ctx.settings,
            channel=ctx.trace_channel,
            chat_id=ctx.chat_id,
            sender_id=ctx.user_id,
            verified=ctx.prefetch_eligible,
            state=ctx.state,
            tracing_hook=ctx.tracing_hook,
        )
        if local_reply is not None:
            # The local flow reports its own outcome, including cancellation of a preview.
            return HandlerResult(
                reply=local_reply,
                remember_history=False,
                reset_pref_memory=True,
                reset_fetch=True,
                reset_briefing=True,
            )
        made_sheet = await try_make_spreadsheet_turn(
            ctx.user_text,
            settings=ctx.settings,
            chat_id=ctx.chat_id,
            state=ctx.state,
            tracing_hook=ctx.tracing_hook,
            source_message_id=ctx.source_message_id,
            channel=ctx.trace_channel,
            just_sent=ctx.doc_view is not None,
            reply_target_text=ctx.reply_target_text,
        )
        if made_sheet is None:
            return None
        return HandlerResult(
            reply=made_sheet,
            run_finalize_reply=True,
            reset_pref_memory=True,
            reset_fetch=True,
            reset_briefing=True,
        )
