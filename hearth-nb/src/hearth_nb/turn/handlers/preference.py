from __future__ import annotations

from nanobot.agent.hook import AgentHookContext

from hearth_nb.integrity_hook import HearthIntegrityHook
from hearth_nb.memory_learn import LearnedFact
from hearth_nb.preference_turn import apply_preference_turn_before_agent
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class _MemoryOfferHook(HearthIntegrityHook):
    """Pass the proposed offer through the same guards as the rest of the reply."""

    def __init__(self, ctx: TurnContext, fact: LearnedFact) -> None:
        super().__init__(ctx.registry, ctx.state, channel_deliveries=ctx.channel_deliveries)
        self.ctx = ctx
        self.fact = fact

    def finalize_content(self, context: AgentHookContext, content: str | None) -> str | None:
        append_offer = (
            content and content.strip() and not getattr(context.response, "should_execute_tools", False)
            and not any(rec.status == "approval_required" for rec in self._state.tool_results)
        )
        if append_offer:
            content = f"{content.rstrip()}\n\n{self.fact.offer()}"
        finalized = super().finalize_content(context, content)
        if append_offer and finalized:
            self.ctx.handler_notes["memory_offer_reply"] = finalized
        return finalized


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
            channel=ctx.trace_channel,
            reply_target=ctx.reply_target_text,
            reply_target_message_id=ctx.reply_target_message_id,
            allow_offer=(
                ctx.reply_target_text is None and ctx.reply_target_message_id is None and ctx.model_user_text is None
            ),
            transcript=ctx.prior_messages,
        )
        ctx.mem_token = ctx.pref_setup.memory_token
        if ctx.pref_setup.offer is not None and ctx.pref_setup.store is not None:
            ctx.handler_notes["integrity_hook"] = _MemoryOfferHook(ctx, ctx.pref_setup.offer)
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
