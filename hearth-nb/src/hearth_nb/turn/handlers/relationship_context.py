"""HEA-544: answer "when did I last talk to Maya" and "who do I know in Seattle" from local sources."""

from __future__ import annotations

from hearth_nb import relationship_context
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class RelationshipContextHandler:
    name = "relationship_context_early"

    def match(self, ctx: TurnContext) -> bool:
        return relationship_context.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await relationship_context.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(relationship_context.TOOL_NAME, status="ok")
        # Kept out of the chat history, as recall is: a later answer copied "I checked Calendar" from these replies without checking anything.
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True, remember_history=False)
