from __future__ import annotations

from hearth_nb.rewrite_turn import apply_rewrite_turn_setup
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class RewriteSetupHandler:
    name = "rewrite_setup"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        if ctx.pref_setup is not None and ctx.pref_setup.model_user_text is not None:
            ctx.user_message_for_model = ctx.pref_setup.model_user_text
        rewrite_setup = apply_rewrite_turn_setup(
            ctx.user_text,
            ctx.turn_route,
            reply_target_text=ctx.reply_target_text,
        )
        if rewrite_setup.model_user_text is not None:
            ctx.user_message_for_model = rewrite_setup.model_user_text
        return None