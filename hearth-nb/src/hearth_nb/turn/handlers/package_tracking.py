"""HEA-100: deterministic package tracking before URL prefetch."""

from __future__ import annotations

from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class PackageTrackingHandler:
    name = "package_tracking_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.package_tracking import package_tracking_enabled

        if not package_tracking_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return True

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb import package_tracking

        package_reply = await package_tracking.handle_package_turn(
            ctx.user_text,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
        )
        if package_reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(package_tracking.TOOL_NAME)
        return HandlerResult(
            reply=package_reply,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )