from __future__ import annotations

from hearth_nb import day_one_ideas
from hearth_nb.capabilities_help import capabilities_help_turn_reply, user_message_requests_capabilities_help
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class HelpHandler:
    name = "capabilities_help"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return day_one_ideas.requested(ctx.user_text) or user_message_requests_capabilities_help(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        help_reply = await day_one_ideas.reply(ctx) if day_one_ideas.requested(ctx.user_text) else None
        help_reply = help_reply or capabilities_help_turn_reply(ctx.user_text)
        if help_reply is None:
            return None
        return HandlerResult(
            reply=help_reply,
            reset_briefing=True,
            record_why=False,
            remember_history=False,
        )
