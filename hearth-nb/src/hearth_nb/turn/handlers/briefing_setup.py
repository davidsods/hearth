from __future__ import annotations

from hearth_nb.briefing.runtime import BriefingTurnContext, nb_briefing_enabled, set_briefing_turn_context
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class BriefingSetupHandler:
    name = "briefing_setup"

    def match(self, ctx: TurnContext) -> bool:
        return nb_briefing_enabled()

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        set_briefing_turn_context(
            BriefingTurnContext(chat_id=ctx.chat_id, user_turn_text=ctx.user_text)
        )
        return None