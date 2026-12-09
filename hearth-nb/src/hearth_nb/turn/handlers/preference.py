from __future__ import annotations

from hearth_nb.preference_turn import apply_preference_turn_before_agent
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class PreferenceSetupHandler:
    """Runs preference recall/enable setup; may set early reply on ctx."""

    name = "preference_setup"

    def match(self, ctx: TurnContext) -> bool:
        return ctx.pref_setup is None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        ctx.pref_setup = await apply_preference_turn_before_agent(
            ctx.user_text,
            settings=ctx.settings,
            registry=ctx.registry,
            state=ctx.state,
            tracing_hook=ctx.tracing_hook,
        )
        ctx.mem_token = ctx.pref_setup.memory_token
        return None


class PreferenceEarlyHandler:
    name = "preference_early"

    def match(self, ctx: TurnContext) -> bool:
        return ctx.pref_setup is not None and ctx.pref_setup.early_reply is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.pref_setup is not None
        early = ctx.pref_setup.early_reply
        if early is None:
            return None
        return HandlerResult(
            reply=early,
            run_finalize_reply=True,
            early_reply_for_why=True,
            reset_pref_memory=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=True,
        )