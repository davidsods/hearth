from __future__ import annotations

from hearth_nb.send_turn import apply_send_turn_before_agent
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class SendHandler:
    name = "send_early"

    def match(self, ctx: TurnContext) -> bool:
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        send_setup = await apply_send_turn_before_agent(
            ctx.user_text,
            turn_route=ctx.turn_route,
            registry=ctx.registry,
            state=ctx.state,
            tracing_hook=ctx.tracing_hook,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
        )
        if send_setup.early_reply is None:
            return None
        return HandlerResult(
            reply=send_setup.early_reply,
            run_finalize_reply=True,
            reset_pref_memory=True,
            record_why=False,
        )
