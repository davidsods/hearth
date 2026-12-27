"""HEA-538: use what was just copied on this Mac, when the user asks for it."""

from __future__ import annotations

from hearth_nb import clipboard
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class ClipboardHandler:
    name = "clipboard_early"

    def match(self, ctx: TurnContext) -> bool:
        return clipboard.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await clipboard.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None and ctx.handler_notes.get("clipboard_read"):
            ctx.tracing_hook.record_deterministic_tool(clipboard.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True, carry_untrusted=True)
