"""Bind per-turn hooks and prefetch inside an open trace."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager

from hearth_nb import tracing as trace_db
from hearth_nb.fetch_relevance import bind_fetch_turn_context
from hearth_nb.flags import BROWSER_ACTION_TOOLS, nb_browser_actions_enabled
from hearth_nb.integrity_hook import HearthIntegrityHook
from hearth_nb.tracing_hook import TracingHook
from hearth_nb.turn.context import TurnContext


@contextmanager
def trace_chat_turn(ctx: TurnContext) -> Iterator[trace_db.TurnTrace]:
    from hearth_nb.send.privacy import (
        SEND_TRACE_USER_MESSAGE,
        mark_send_trace_user_message_redacted,
        trace_user_message_for_privacy,
    )

    trace_user_line = trace_user_message_for_privacy(ctx.user_text)
    private = nb_browser_actions_enabled() and not BROWSER_ACTION_TOOLS.isdisjoint(ctx.registry.tool_names)
    with trace_db.browser_trace_privacy(private), trace_db.turn_trace(
        ctx.settings,
        source="hearth-nb",
        channel=ctx.trace_channel,
        chat_id=ctx.chat_id,
        user_message=trace_user_line,
    ) as traced:
        ctx.traced = traced
        if traced.enabled and trace_user_line == SEND_TRACE_USER_MESSAGE:
            mark_send_trace_user_message_redacted(traced)
        yield traced


async def bind_trace_hooks(ctx: TurnContext) -> None:
    """Bind fetch context and tracing hook before prefetch or mail-draft shortcuts."""
    ctx.fetch_ctx = bind_fetch_turn_context(
        user_query=ctx.user_text,
        num_ctx=ctx.settings.ollama_num_ctx,
    )
    integrity = HearthIntegrityHook(
        ctx.registry,
        ctx.state,
        channel_deliveries=ctx.channel_deliveries,
        goal_save_tool=ctx.handler_notes.get("goal_save_tool"),
    )
    ctx.handler_notes["integrity_hook"] = integrity
    intent = ctx.turn_route.turn_intent
    intent_label = intent.value if intent is not None else ""
    assert ctx.traced is not None
    ctx.tracing_hook = TracingHook(
        ctx.traced,
        model_name=ctx.settings.ollama_model,
        num_ctx=ctx.settings.ollama_num_ctx,
        registry=ctx.registry,
        tool_profile=ctx.turn_route.tool_profile,
        intent=intent_label,
    )
    from hearth_nb.send.privacy import SEND_TRACE_USER_MESSAGE, trace_user_message_for_privacy

    if trace_user_message_for_privacy(ctx.user_text) == SEND_TRACE_USER_MESSAGE:
        ctx.tracing_hook.note_misrouted_outbound_send_redaction()
    ctx.user_message_for_model = (
        ctx.model_user_text if ctx.model_user_text is not None else ctx.user_text
    )


async def prefetch_urls_for_turn(ctx: TurnContext) -> None:
    if ctx.model_user_text is None and ctx.doc_view is None:
        if "browser_open" in (ctx.turn_route.tool_allowlist or ()):
            from hearth_nb.browser.prefetch import prefetch_browser_for_turn

            if browser_text := await prefetch_browser_for_turn(ctx):
                ctx.user_message_for_model = browser_text
                return

        from hearth_nb.prompts.loader import web_research_enabled_from_env
        from hearth_nb.url_prefetch import url_prefetch_enabled, url_prefetch_user_message

        if url_prefetch_enabled():
            research_tool = (
                ctx.registry.get("research_web_page")
                if ctx.registry is not None and "research_web_page" in ctx.registry.tool_names
                else None
            )
            prefetch = await url_prefetch_user_message(
                ctx.user_text,
                tool_profile=ctx.turn_route.tool_profile,
                web_research_enabled=web_research_enabled_from_env(),
                tracing_hook=ctx.tracing_hook,
                integrity_state=ctx.state,
                research_tool=research_tool,
                num_ctx=ctx.settings.ollama_num_ctx,
            )
            if prefetch is not None:
                ctx.user_message_for_model = prefetch.model_user_text


async def open_trace_scope(ctx: TurnContext) -> None:
    await bind_trace_hooks(ctx)
    await prefetch_urls_for_turn(ctx)
