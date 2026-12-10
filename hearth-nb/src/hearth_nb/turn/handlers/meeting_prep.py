"""HEA-233: deterministic meeting prep before the agent loop."""

from __future__ import annotations

from hearth_nb.meeting_prep import TOOL_NAME, handle_meeting_prep_turn, nb_meeting_prep_enabled
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MeetingPrepHandler:
    name = "meeting_prep_early"

    def match(self, ctx: TurnContext) -> bool:
        if not nb_meeting_prep_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        from hearth_nb.meeting_prep import user_message_requests_meeting_prep

        return user_message_requests_meeting_prep(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = handle_meeting_prep_turn(
            ctx.user_text,
            data_dir=ctx.settings.data_dir,
        )
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(TOOL_NAME, result=reply)
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )