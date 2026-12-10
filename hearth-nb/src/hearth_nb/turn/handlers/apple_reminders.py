"""HEA-256: Apple Reminders remind-me turns before the agent loop."""

from __future__ import annotations

from hearth_nb.apple_reminders_turn import apple_reminder_turn_should_run, handle_apple_reminder_turn
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class AppleRemindersEarlyHandler:
    name = "apple_reminders_early"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        from hearth_nb.document_memory import document_memory_store

        if document_memory_store(ctx.settings.data_dir).get_thread_document(ctx.chat_id):
            return False
        return apple_reminder_turn_should_run(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.egress_policy import to_thread_with_context

        reply = await to_thread_with_context(
            handle_apple_reminder_turn,
            ctx.user_text,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
            approval_gate=ctx.approval_gate,
            user_id=ctx.user_id,
        )
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("apple_reminders_add", result=reply)
        return HandlerResult(
            reply=reply,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )