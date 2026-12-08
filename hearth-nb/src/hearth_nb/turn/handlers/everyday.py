from __future__ import annotations

from hearth_nb.everyday_turn import apply_everyday_turn_before_agent
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class EverydayHandler:
    name = "everyday_early"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        everyday_setup = apply_everyday_turn_before_agent(
            ctx.user_text,
            data_dir=ctx.settings.data_dir,
            tracing_hook=ctx.tracing_hook,
        )
        if everyday_setup.early_reply is None:
            return None
        return HandlerResult(
            reply=everyday_setup.early_reply,
            run_finalize_reply=True,
            reset_pref_memory=True,
            record_why=True,
        )