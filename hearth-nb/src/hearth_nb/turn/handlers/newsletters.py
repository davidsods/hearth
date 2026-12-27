"""HEA-536: digest of newsletters and marketing mail, with what could be unsubscribed from."""

from __future__ import annotations

from hearth_nb.mail import newsletters
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class NewslettersHandler:
    name = "newsletters_early"

    def match(self, ctx: TurnContext) -> bool:
        return newsletters.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await newsletters.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(newsletters.TOOL_NAME, status="ok")
        # Kept out of the chat history: later answers copy "I checked" from replies like this one without checking anything.
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True, remember_history=False)
