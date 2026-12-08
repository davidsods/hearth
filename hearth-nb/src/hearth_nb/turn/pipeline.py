"""Run the ordered handler pipeline inside a single turn trace."""

from __future__ import annotations

from hearth_nb import tracing as trace_db
from hearth_nb.turn.completion import complete_approval_pending_path, complete_handler_path
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.registry import registered_handlers
from hearth_nb.turn.trace_scope import open_trace_scope
from hearth_nb.turn_trace import start_turn, update_turn


async def run_handler_pipeline(ctx: TurnContext) -> str:
    start_turn()
    intent = ctx.turn_route.turn_intent
    update_turn(
        tool_profile=ctx.turn_route.tool_profile,
        turn_intent=intent.value if intent is not None else None,
    )
    with trace_db.turn_trace(
        ctx.settings,
        source="hearth-nb",
        channel=ctx.trace_channel,
        chat_id=ctx.chat_id,
        user_message=ctx.user_text,
    ) as traced:
        ctx.traced = traced
        await open_trace_scope(ctx)
        for handler in registered_handlers():
            if not handler.match(ctx):
                continue
            outcome = await handler.handle(ctx)
            if outcome is None:
                continue
            if outcome.skip_turn_completion:
                return outcome.reply
            return await complete_handler_path(ctx, outcome)
    return ""


async def run_chat_handler_pipeline(
    ctx: TurnContext,
    *,
    approval_pending_reply: str | None = None,
) -> str:
    if approval_pending_reply is not None:
        return await complete_approval_pending_path(ctx, approval_pending_reply)
    return await run_handler_pipeline(ctx)