"""HEA-535: save web articles on this Mac, and list, search, summarize, ask about or delete them."""

from __future__ import annotations

from hearth_nb import saved_articles
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class SavedArticlesHandler:
    name = "saved_articles_early"

    def match(self, ctx: TurnContext) -> bool:
        return saved_articles.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await saved_articles.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(saved_articles.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True, carry_untrusted=True)
