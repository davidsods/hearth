"""HEA-495: one list of routines, watches and briefings, managed by reply, before the per-feature handlers."""

from __future__ import annotations

from hearth_nb.routine_manager import Owner, handle_manager_turn, manager_turn_should_run
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class RoutineManagerHandler:
    name = "routine_manager"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context or in_media_caption_turn():
            return False
        return manager_turn_should_run(ctx.user_text, ctx.handler_notes.get("routine_manager_list", ()))

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await handle_manager_turn(
            ctx.user_text,
            owner=Owner(ctx.settings.data_dir, str(ctx.chat_id), str(ctx.user_id or "")),
            settings=ctx.settings,
            gate=ctx.approval_gate,
            shown=ctx.handler_notes.get("routine_manager_list", ()),
        )
        if reply is None:
            return None
        return HandlerResult(reply=redact_secrets(reply), reset_fetch=True, reset_briefing=True, tools_invoked=["routine_manager"])
