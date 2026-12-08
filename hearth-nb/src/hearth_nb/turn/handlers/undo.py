from __future__ import annotations

from hearth_nb.action_journal import undo_enabled
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.undo_turn import try_undo_turn_reply, user_message_requests_undo

_UNDO_REPLY_KEY = "undo_cached_reply"


def _undo_reply(ctx: TurnContext) -> str | None:
    if _UNDO_REPLY_KEY not in ctx.handler_notes:
        ctx.handler_notes[_UNDO_REPLY_KEY] = try_undo_turn_reply(
            ctx.user_text,
            chat_id=ctx.chat_id,
            source_message_id=ctx.source_message_id,
        )
    return ctx.handler_notes[_UNDO_REPLY_KEY]


class UndoHandler:
    name = "undo"

    def match(self, ctx: TurnContext) -> bool:
        if not undo_enabled() or not user_message_requests_undo(ctx.user_text):
            return False
        return _undo_reply(ctx) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        undo_reply = _undo_reply(ctx)
        if undo_reply is None:
            return None
        finalized = finalize_turn_reply(
            ctx.user_text,
            undo_reply,
            tool_results=[],
            memory=hearth_db_store(ctx.settings.data_dir),
        )
        return HandlerResult(
            reply=finalized,
            already_finalized=True,
            record_why=False,
            close_provider=False,
            reset_pref_memory=False,
            reset_fetch=False,
            reset_briefing=False,
        )