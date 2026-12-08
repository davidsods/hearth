from __future__ import annotations

from hearth_nb.spreadsheet_turn import apply_spreadsheet_turn_before_agent
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class SpreadsheetHandler:
    name = "spreadsheet_early"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        sheet_setup = apply_spreadsheet_turn_before_agent(
            ctx.user_text,
            settings=ctx.settings,
            chat_id=ctx.chat_id,
            doc_view=ctx.doc_view,
            tracing_hook=ctx.tracing_hook,
        )
        if sheet_setup.early_reply is None:
            return None
        sheet_body = sheet_setup.early_reply
        if ctx.doc_view is not None:
            from hearth_nb.documents.prompt import compose_document_reply

            sheet_body = compose_document_reply(
                filename=ctx.doc_view.filename,
                part_label_text=ctx.doc_view.part_label,
                model_reply=sheet_setup.early_reply,
                kept=False,
                at_end=ctx.doc_view.at_end,
            )
        return HandlerResult(
            reply=sheet_body,
            run_finalize_reply=True,
            reset_pref_memory=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=True,
        )