"""HEA-237: finish order turns before URL prefetch or the agent loop."""

from typing import TYPE_CHECKING

from hearth_nb import egress_policy, flags, secret_redaction, send_turn
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

if TYPE_CHECKING:
    from hearth_nb.mail.orders import OrderRequest


def local_order_request(text: str) -> "OrderRequest | None":
    if (
        not flags.flag_env_value("HEARTH_NB_ORDERS_RETURNS_ENABLED")
        or scheduled_run_active()
        or send_turn.in_media_caption_turn()
    ):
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
        reply = await egress_policy.to_thread_with_context(handle_order_request, request, tools=tools)
        if ctx.tracing_hook is not None:
            for tool in tools:
                ctx.tracing_hook.record_deterministic_tool(tool)
        return HandlerResult(
            reply=secret_redaction.redact_secrets(reply), reset_fetch=True, reset_briefing=True, carry_untrusted=True,
        )
