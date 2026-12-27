"""HEA-545: strip, convert, resize and crop named pictures."""

from __future__ import annotations

from hearth_nb import image_toolkit
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class ImageToolkitHandler:
    name = "image_toolkit_early"

    def match(self, ctx: TurnContext) -> bool:
        return image_toolkit.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await image_toolkit.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(image_toolkit.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
