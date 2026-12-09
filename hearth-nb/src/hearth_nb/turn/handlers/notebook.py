from __future__ import annotations

from hearth_nb.notebook.chat_hook import try_notebook_early_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_NOTEBOOK_REPLY_KEY = "notebook_early_cached_reply"


def _notebook_reply(ctx: TurnContext) -> str | None:
    if _NOTEBOOK_REPLY_KEY not in ctx.handler_notes:
        ctx.handler_notes[_NOTEBOOK_REPLY_KEY] = try_notebook_early_reply(
            ctx.user_text,
            data_dir=ctx.settings.data_dir,
            chat_id=ctx.chat_id,
            source_message_id=ctx.source_message_id,
        )
    return ctx.handler_notes[_NOTEBOOK_REPLY_KEY]


class NotebookHandler:
    name = "notebook_early"

    def match(self, ctx: TurnContext) -> bool:
        return _notebook_reply(ctx) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        notebook_reply = _notebook_reply(ctx)
        if notebook_reply is None:
            return None
        return HandlerResult(
            reply=notebook_reply,
            run_finalize_reply=True,
            finalize_fallback_document_store=True,
        )