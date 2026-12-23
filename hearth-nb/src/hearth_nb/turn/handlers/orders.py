"""HEA-237: finish order turns before URL prefetch or the agent loop."""

from __future__ import annotations

from typing import TYPE_CHECKING

from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.flags import flag_env_value
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

if TYPE_CHECKING:
    from hearth_nb.mail.orders import OrderRequest


def local_order_request(text: str) -> OrderRequest | None:
    if not flag_env_value("HEARTH_NB_ORDERS_RETURNS_ENABLED") or scheduled_run_active() or in_media_caption_turn():
        return None
    from hearth_nb.mail.orders import order_request

    return order_request(text)


class OrdersHandler:
    name = "orders_early"

    def match(self, ctx: TurnContext) -> bool:
        return ctx.model_user_text is None and ctx.doc_view is None and not ctx.file_context

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        request = local_order_request(ctx.user_text)
        if request is None:
            return None
        from hearth_nb.mail.orders import handle_order_request

        tools: list[str] = []
        reply = await to_thread_with_context(
            handle_order_request, request, chat_id=ctx.chat_id, data_dir=ctx.settings.data_dir, tools=tools,
        )
        if ctx.tracing_hook is not None:
            for tool in tools:
                ctx.tracing_hook.record_deterministic_tool(tool)
        return HandlerResult(
            reply=redact_secrets(reply),
            reset_fetch=True,
            reset_briefing=True,
            carry_untrusted=True,
        )
