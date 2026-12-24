"""HEA-99: Mail.app draft replies before URL prefetch."""

from __future__ import annotations

from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.mail.flags import nb_mail_draft_enabled
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MailDraftHandler:
    name = "mail_draft_early"

    def match(self, ctx: TurnContext) -> bool:
        if in_media_caption_turn():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        from hearth_nb.mail.flags import nb_mail_read_enabled
        from hearth_nb.send.contact_draft import enabled

        return nb_mail_draft_enabled() or enabled() or nb_mail_read_enabled()

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.send.contact_draft import draft_contact_message

        reply = await draft_contact_message(ctx)
        if reply is not None:
            return HandlerResult(reply=reply, redact_send_history=True, reset_fetch=True, reset_briefing=True)
        from hearth_nb.mail.flags import nb_mail_read_enabled
        from hearth_nb.mail.needs_reply import handle_needs_reply_turn

        waiting = await to_thread_with_context(
            handle_needs_reply_turn,
            ctx.user_text,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
            read_enabled=nb_mail_read_enabled(),
            draft_enabled=nb_mail_draft_enabled(),
        )
        if waiting is not None:
            return HandlerResult(
                reply=redact_secrets(waiting),
                reset_fetch=True,
                reset_briefing=True,
                record_why=False,
                remember_history_plain=True,
            )
        if not nb_mail_draft_enabled():
            return None

        from hearth_nb.mail.drafts import DRAFT_TOOL_NAME, handle_draft_turn

        draft_reply = await to_thread_with_context(
            handle_draft_turn,
            ctx.user_text,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
        )
        if draft_reply is None:
            return None
        draft_reply = redact_secrets(draft_reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(DRAFT_TOOL_NAME)
        return HandlerResult(
            reply=draft_reply,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
            remember_history_plain=True,
        )