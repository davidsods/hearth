"""HEA-304: refuse Mail write requests on a fixed path (after draft + send)."""

from __future__ import annotations

from hearth_nb.mail.flags import nb_mail_read_enabled
from hearth_nb.mail.write_refusal import mail_write_refusal_reply, user_message_requests_mail_write_refusal
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MailWriteRefusalHandler:
    name = "mail_write_refusal_early"

    def match(self, ctx: TurnContext) -> bool:
        if not nb_mail_read_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_requests_mail_write_refusal(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        del ctx
        return HandlerResult(
            reply=mail_write_refusal_reply(),
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
            remember_history_plain=True,
        )