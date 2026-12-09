"""HEA-91: organize-files eval stub before URL prefetch; production uses gated tool."""

from __future__ import annotations

from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class OrganizeFilesHandler:
    name = "organize_files_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.organize_turn import handle_organize_turn
        from hearth_nb.file_organize_config import organize_files_enabled

        if not organize_files_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return handle_organize_turn(ctx.user_text, chat_id=ctx.chat_id) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.organize_turn import ORGANIZE_TOOL_NAME, handle_organize_turn

        reply = handle_organize_turn(ctx.user_text, chat_id=ctx.chat_id)
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(ORGANIZE_TOOL_NAME, result=reply)
        return HandlerResult(
            reply=reply,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
            remember_history_plain=True,
        )