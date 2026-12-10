"""HEA-258: Gmail summaries when Google connect is on."""

from __future__ import annotations

from hearth_nb.google.flags import nb_google_connect_enabled
from hearth_nb.google.gmail_turn import handle_google_mail_turn, user_message_requests_google_mail_summary
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_TOOL = "gmail_read_recent"


class GoogleMailHandler:
    name = "google_mail_early"

    def match(self, ctx: TurnContext) -> bool:
        if not nb_google_connect_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_requests_google_mail_summary(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = handle_google_mail_turn(ctx.user_text)
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(_TOOL, text_len=len(reply))
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
            carry_untrusted=True,
        )