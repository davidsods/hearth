"""Return local recall directly to chat without exposing evidence to the agent loop."""

from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.recall import recall, recall_request
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class RecallHandler:
    name = "recall_early"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return recall_request(ctx.user_text) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        query = recall_request(ctx.user_text)
        if query is None:
            return None
        reply = await to_thread_with_context(
            recall, query, data_dir=ctx.settings.data_dir,
            chat_id=ctx.chat_id, source_id=ctx.source_message_id,
        )
        return HandlerResult(reply=reply, remember_history=False)
