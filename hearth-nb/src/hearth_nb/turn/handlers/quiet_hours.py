"""HEA-493: set, show and clear quiet hours before routine and agent-loop handling."""

from __future__ import annotations

from hearth_nb.quiet_hours import handle_quiet_turn, quiet_turn_should_run
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class QuietHoursHandler:
    name = "quiet_hours"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
            return False
        return quiet_turn_should_run(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await handle_quiet_turn(ctx.user_text, chat_id=ctx.chat_id, settings=ctx.settings)
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("quiet_hours", result=reply)
        return HandlerResult(reply=reply, reset_fetch=True, reset_briefing=True, record_why=False)
