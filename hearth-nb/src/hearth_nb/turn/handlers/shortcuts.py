"""HEA-86: deterministic shortcut run requests before the agent loop."""

from __future__ import annotations

from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.tools.shortcuts import user_message_requests_shortcut_run
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class ShortcutsRunHandler:
    name = "shortcuts_run_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

        if not nb_shortcuts_enabled():
            return False
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return user_message_requests_shortcut_run(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.egress_policy import to_thread_with_context
        from hearth_nb.shortcuts.turn import handle_shortcut_run_turn

        reply = await to_thread_with_context(
            handle_shortcut_run_turn,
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
            ctx.tracing_hook.record_deterministic_tool("run_shortcut", result=reply)
        return HandlerResult(
            reply=reply,
            reset_fetch=True,
            reset_briefing=True,
            record_why=False,
        )