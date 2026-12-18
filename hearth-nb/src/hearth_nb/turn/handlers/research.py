from __future__ import annotations

from hearth_nb.research_turn import (
    apply_research_turn_early_reply,
    user_message_requests_research_turn,
)
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb.trip_planning import _TRAVEL, trip_research_requested


class ResearchHandler:
    name = "research_early"

    def match(self, ctx: TurnContext) -> bool:
        if (getattr(ctx, "doc_view", None) is not None or getattr(ctx, "file_context", None)) and _TRAVEL.search(ctx.user_text):
            return False
        return user_message_requests_research_turn(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        assert ctx.tracing_hook is not None
        research_early = await apply_research_turn_early_reply(
            ctx.user_text,
            settings=ctx.settings,
            chat_id=ctx.chat_id,
            source_message_id=ctx.source_message_id,
            tracing_hook=ctx.tracing_hook,
        )
        if research_early is None:
            return None
        ctx.tracing_hook.record_deterministic_tool("research_report", result=research_early.reply)
        return HandlerResult(
            reply=research_early.reply,
            run_finalize_reply=True,
            carry_untrusted=trip_research_requested(ctx.user_text),
            tools_invoked=["research_report"],
        )
