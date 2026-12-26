"""HEA-533: merge, split, inspect and redact named PDFs."""

from __future__ import annotations

from hearth_nb import pdf_toolkit
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class PdfToolkitHandler:
    name = "pdf_toolkit_early"

    def match(self, ctx: TurnContext) -> bool:
        return pdf_toolkit.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await pdf_toolkit.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(pdf_toolkit.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True)
