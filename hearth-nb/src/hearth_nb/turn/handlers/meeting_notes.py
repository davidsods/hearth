"""HEA-534: structure pasted meeting notes or a local transcript, and offer follow-ups."""

from __future__ import annotations

from hearth_nb import meeting_notes
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MeetingNotesHandler:
    name = "meeting_notes_early"

    def match(self, ctx: TurnContext) -> bool:
        return meeting_notes.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await meeting_notes.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(meeting_notes.TOOL_NAME, status="ok")
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True, carry_untrusted=True)
