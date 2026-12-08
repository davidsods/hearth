from __future__ import annotations

from hearth_nb.notebook.chat_hook import try_notebook_early_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class NotebookHandler:
    name = "notebook_early"

    def match(self, ctx: TurnContext) -> bool:
        return (
            try_notebook_early_reply(
                ctx.user_text,
                data_dir=ctx.settings.data_dir,
                chat_id=ctx.chat_id,
                source_message_id=ctx.source_message_id,
            )
            is not None
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        notebook_reply = try_notebook_early_reply(
            ctx.user_text,
            data_dir=ctx.settings.data_dir,
            chat_id=ctx.chat_id,
            source_message_id=ctx.source_message_id,
        )
        if notebook_reply is None:
            return None
        return HandlerResult(
            reply=notebook_reply,
            run_finalize_reply=True,
            record_why=True,
        )