"""HEA-93: deterministic travel time and nearby search before the agent loop."""

from __future__ import annotations

from hearth_nb.directions.runtime import user_message_requests_travel_directions
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class DirectionsHandler:
    name = "directions_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.directions.runtime import nb_directions_enabled

        if not nb_directions_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_requests_travel_directions(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.directions.turn import handle_directions_turn

        directions_reply, tool_name = await to_thread_with_context(
            handle_directions_turn,
            ctx.user_text,
            data_dir=ctx.settings.data_dir,
        )
        if directions_reply is None or not tool_name:
            return None
        directions_reply = redact_secrets(directions_reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(tool_name, result=directions_reply)
        return HandlerResult(
            reply=directions_reply,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )