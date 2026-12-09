from __future__ import annotations

from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.watch.privacy import redact_watch_text
from hearth_nb.watch.turn import try_watch_turn_reply, user_message_might_be_watch_turn


class WatchHandler:
    name = "watch_early"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_might_be_watch_turn(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        watch_reply = await try_watch_turn_reply(
            ctx.user_text, settings=ctx.settings, chat_id=ctx.chat_id
        )
        if watch_reply is None:
            return None
        safe_user = redact_watch_text(ctx.user_text, omit_query=True)
        return HandlerResult(
            reply=watch_reply,
            run_finalize_reply=True,
            reset_briefing=True,
            tools_invoked=["watch_page"],
            trace_user_message=safe_user,
            history_user_text=safe_user,
        )