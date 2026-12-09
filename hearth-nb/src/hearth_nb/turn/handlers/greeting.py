from __future__ import annotations

from hearth_nb.greeting_turn import greeting_turn_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.turn_policy import user_message_is_greeting_only


class GreetingHandler:
    name = "greeting"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_is_greeting_only(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = greeting_turn_reply(ctx.user_text)
        if reply is None:
            return None
        return HandlerResult(
            reply=reply,
            reset_briefing=True,
            record_why=False,
            remember_history=True,
            remember_history_plain=True,
        )