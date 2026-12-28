"""HEA-611: everyday questions about the mailbox, answered by looking in it."""

from __future__ import annotations

from hearth_nb.mail import questions
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MailQuestionsHandler:
    name = "mail_questions_early"

    def match(self, ctx: TurnContext) -> bool:
        return questions.should_run(ctx)

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        reply = await questions.handle_turn(ctx)
        if reply is None:
            return None
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool(questions.TOOL_NAME, status="ok")
        # Kept out of the chat history: later answers copy "I checked" from replies like this one without checking anything.
        return HandlerResult(reply=reply, reset_pref_memory=True, reset_fetch=True, reset_briefing=True, remember_history=False)
