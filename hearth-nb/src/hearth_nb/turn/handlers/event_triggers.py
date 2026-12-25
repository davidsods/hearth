"""HEA-492: "let me know when ..." for new mail, upcoming meetings and folders."""

from __future__ import annotations

from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.triggers import handle_trigger_turn, trigger_turn_should_run
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class EventTriggersHandler:
    name = "event_triggers"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
            return False
        return trigger_turn_should_run(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await handle_trigger_turn(
            ctx.user_text, chat_id=str(ctx.chat_id), user_id=str(ctx.user_id or ""), settings=ctx.settings, gate=ctx.approval_gate)
        if reply is None:
            return None
        return HandlerResult(reply=redact_secrets(reply), reset_fetch=True, reset_briefing=True, tools_invoked=["event_triggers"])
