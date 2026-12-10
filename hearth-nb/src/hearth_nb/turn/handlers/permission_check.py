from __future__ import annotations

from hearth_nb.permission_check.flags import nb_permission_check_enabled
from hearth_nb.permission_check.turn import permission_check_turn_reply, user_message_requests_permission_check
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class PermissionCheckHandler:
    name = "permission_check"

    def match(self, ctx: TurnContext) -> bool:
        if not nb_permission_check_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_requests_permission_check(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = permission_check_turn_reply(ctx.user_text)
        if reply is None:
            return None
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_briefing=True,
            record_why=False,
            remember_history=True,
            remember_history_plain=True,
        )