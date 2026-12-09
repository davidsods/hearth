"""Stage approval for cancellation of a clearly identified reminder."""

from __future__ import annotations

import re

from hearth_nb.action_verify import classify_tool_result
from hearth_nb.approvals import ImpactTag
from hearth_nb.intent_router import TurnIntent
from hearth_nb.reminders.routing import named_reminder_cancel_target
from hearth_nb.reminders.runtime import get_reminder_service
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class ReminderCancellationHandler:
    name = "reminder_cancel_early"

    def match(self, ctx: TurnContext) -> bool:
        return (
            ctx.turn_route.turn_intent == TurnIntent.REMINDER
            and ctx.model_user_text is None
            and ctx.doc_view is None
            and not ctx.file_context
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        target = named_reminder_cancel_target(ctx.user_text)
        tool = ctx.registry.get("cancel_reminder")
        if (
            not target
            or not isinstance(tool, ApprovalGatedTool)
            or tool.impact != ImpactTag.DESTRUCTIVE
        ):
            return None
        service = get_reminder_service(ctx.settings)
        if service is None:
            return None

        pattern = re.compile(rf"(?<!\w){re.escape(target)}(?!\w)")
        candidates = [
            row
            for row in service.store.list_for_chat(ctx.chat_id)
            if pattern.search(row.text.casefold())
        ]
        if len(candidates) != 1:
            return None

        reminder = candidates[0]
        result = str(await tool.execute(reminder_id=reminder.id, text_match=reminder.text))
        record = classify_tool_result(tool.name, result)
        ctx.state.tool_results.append(record)
        assert ctx.tracing_hook is not None
        ctx.tracing_hook.record_deterministic_tool(tool.name, result=result, status=record.status)
        # The normal reply finalizer presents the canonical prompt from the tool result.
        return HandlerResult(
            reply="" if record.status == "approval_required" else result,
            run_finalize_reply=True,
            reset_pref_memory=True,
            reset_fetch=True,
            reset_briefing=True,
        )
