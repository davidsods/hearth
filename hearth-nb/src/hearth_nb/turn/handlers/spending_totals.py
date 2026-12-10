"""HEA-257: deterministic spending totals before URL prefetch."""

from __future__ import annotations

from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.spending_totals import (
    handle_spending_totals_turn,
    parse_spending_intent,
    spending_totals_enabled,
    spending_totals_tool_name,
)
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


def _thread_has_stored_csv(*, data_dir: object, chat_id: str) -> bool:
    from hearth_nb.document_memory import document_memory_store
    from hearth_nb.documents.sheets import is_tabular_document_kind

    stored = document_memory_store(data_dir).get_thread_document(chat_id)
    return stored is not None and is_tabular_document_kind(stored.kind)


class SpendingTotalsHandler:
    name = "spending_totals_early"

    def match(self, ctx: TurnContext) -> bool:
        if not spending_totals_enabled():
            return False
        if ctx.model_user_text is not None:
            return False
        if parse_spending_intent(ctx.user_text) is None:
            return False
        if ctx.doc_view is not None or ctx.file_context:
            return True
        if _thread_has_stored_csv(data_dir=ctx.settings.data_dir, chat_id=ctx.chat_id):
            return True
        return ctx.model_user_text is None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        use_csv = (
            ctx.doc_view is not None
            or bool(ctx.file_context)
            or _thread_has_stored_csv(data_dir=ctx.settings.data_dir, chat_id=ctx.chat_id)
        )
        reply = await handle_spending_totals_turn(
            ctx.user_text,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
            doc_excerpt=ctx.doc_view.excerpt if ctx.doc_view is not None else None,
            doc_filename=ctx.doc_view.filename if ctx.doc_view is not None else None,
            use_uploaded_csv=use_csv,
        )
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(
                spending_totals_tool_name(),
                text_len=len(reply),
            )
        return HandlerResult(
            reply=reply,
            run_finalize_reply=True,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
            carry_untrusted=True,
        )