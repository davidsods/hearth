"""HEA-336: scheduled-task create/list/remove turns before the agent loop."""

from __future__ import annotations

from hearth_nb.scheduled_tasks.turn import handle_scheduled_task_turn, scheduled_turn_should_run
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class ScheduledTasksHandler:
    name = "scheduled_tasks"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return "routine_choice" in ctx.handler_notes or scheduled_turn_should_run(ctx.user_text)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await handle_scheduled_task_turn(
            ctx.user_text,
            chat_id=ctx.chat_id,
            data_dir=ctx.settings.data_dir,
            approval_gate=ctx.approval_gate,
            user_id=ctx.user_id,
            settings=ctx.settings,
            trace_channel=ctx.trace_channel,
            choice=ctx.handler_notes.get("routine_choice"),
        )
        if reply is None:
            return None
        reply = redact_secrets(reply)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("scheduled_tasks", result=reply)
        return HandlerResult(reply=reply, reset_fetch=True, reset_briefing=True, record_why=False)
