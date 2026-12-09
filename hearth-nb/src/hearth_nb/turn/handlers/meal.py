from __future__ import annotations

from hearth_nb.meal_planning import run_meal_turn
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult


class MealHandler:
    name = "meal_early"

    def match(self, ctx: TurnContext) -> bool:
        return ctx.handler_notes.get("meal_request") is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        meal = ctx.handler_notes.get("meal_request")
        if meal is None:
            return None
        assert ctx.provider is not None
        assert ctx.tracing_hook is not None
        from hearth_nb.document_memory import document_memory_store

        memory_store = document_memory_store(ctx.settings.data_dir)
        research_tool = None
        if (
            meal.urls
            and ctx.model_user_text is None
            and ctx.doc_view is None
            and ctx.registry is not None
            and "research_web_page" in ctx.registry.tool_names
            and (
                ctx.turn_route.tool_allowlist is None
                or "research_web_page" in ctx.turn_route.tool_allowlist
            )
        ):
            research_tool = ctx.registry.get("research_web_page")
        reply = await run_meal_turn(
            meal,
            ctx.user_text,
            provider=ctx.provider,
            settings=ctx.settings,
            memory=memory_store,
            chat_id=ctx.chat_id,
            source_message_id=ctx.source_message_id,
            file_context=ctx.file_context,
            document_excerpt=ctx.doc_view.excerpt if ctx.doc_view is not None else None,
            reply_target_text=ctx.reply_target_text,
            state=ctx.state,
            tracing_hook=ctx.tracing_hook,
            tool_profile=ctx.turn_route.tool_profile,
            research_tool=research_tool,
        )
        return HandlerResult(
            reply=reply,
            already_finalized=True,
            reset_fetch=True,
            reset_briefing=True,
        )