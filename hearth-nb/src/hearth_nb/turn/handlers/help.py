from __future__ import annotations

from hearth_nb.capabilities_help import capabilities_help_turn_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class HelpHandler:
    name = "capabilities_help"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return capabilities_help_turn_reply(ctx.user_text) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        help_reply = capabilities_help_turn_reply(ctx.user_text)
        if help_reply is None:
            return None
        return HandlerResult(
            reply=help_reply,
            reset_briefing=True,
            record_why=True,
        )