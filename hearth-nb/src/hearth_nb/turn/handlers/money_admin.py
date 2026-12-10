"""HEA-232: read-only subscription and credit scans before URL prefetch."""

from __future__ import annotations

from hearth_nb.money_admin import handle_money_admin_turn, money_admin_enabled, parse_money_admin_intent
from hearth_nb.money_admin_privacy import TOOL_CREDITS, TOOL_SUBSCRIPTIONS
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MoneyAdminHandler:
    name = "money_admin_early"

    def match(self, ctx: TurnContext) -> bool:
        if not money_admin_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return parse_money_admin_intent(ctx.user_text) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await handle_money_admin_turn(ctx.user_text, chat_id=ctx.chat_id)
        if reply is None:
            return None
        reply = redact_secrets(reply)
        tool_name = (
            TOOL_SUBSCRIPTIONS
            if parse_money_admin_intent(ctx.user_text) == "subscriptions"
            else TOOL_CREDITS
        )
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(tool_name, text_len=len(reply))
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
            carry_untrusted=True,
        )