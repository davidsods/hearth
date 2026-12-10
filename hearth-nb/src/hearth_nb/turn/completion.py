"""Unified finalize: sanitize path, trace, /why, history, ContextVar cleanup."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING

from hearth_nb.briefing.runtime import nb_briefing_enabled, set_briefing_turn_context
from hearth_nb.document_memory import document_memory_store
from hearth_nb.fetch_relevance import reset_fetch_turn_context
from hearth_nb.finalize_reply import finalize_turn_reply
from hearth_nb.preference_turn import reset_preference_turn_memory
from hearth_nb.reminders.runtime import set_reminder_turn_context
from hearth_nb.turn_trace import update_turn
from hearth_nb.why_command import record_why_for_completed_turn

if TYPE_CHECKING:
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn.protocol import HandlerResult


def _browser_turn_enabled() -> bool:
    return (os.environ.get("HEARTH_NB_BROWSER_ENABLED") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def _close_browser_turn_session_if_enabled() -> None:
    if _browser_turn_enabled():
        from hearth_nb.browser.runtime import close_browser_turn_session

        await close_browser_turn_session()


async def reset_prepare_turn_installations(ctx: TurnContext) -> None:
    """Clear side effects from ``prepare_turn_context`` when the pipeline never runs."""
    set_reminder_turn_context(None)
    try:
        await _close_browser_turn_session_if_enabled()
    finally:
        if nb_briefing_enabled():
            set_briefing_turn_context(None)


async def teardown_browser_then_provider(
    ctx: TurnContext,
    *,
    close_provider: bool,
    reset_pref_memory: bool,
    reset_fetch: bool,
    reset_briefing: bool,
) -> None:
    """Browser session always closes before the provider; fetch/briefing reset even on errors."""
    if reset_pref_memory:
        reset_preference_turn_memory(ctx.mem_token)
    if ctx.loop_token is not None:
        from hearth_nb.tools.gated import _AGENT_LOOP

        _AGENT_LOOP.reset(ctx.loop_token)
        ctx.loop_token = None
    set_reminder_turn_context(None)
    try:
        await _close_browser_turn_session_if_enabled()
    finally:
        try:
            if close_provider and ctx.provider is not None:
                await ctx.provider.aclose()
        finally:
            if reset_fetch and ctx.fetch_ctx is not None:
                reset_fetch_turn_context(ctx.fetch_ctx)
                ctx.fetch_ctx = None
            if reset_briefing and nb_briefing_enabled():
                set_briefing_turn_context(None)


async def reset_turn_context_vars(
    ctx: TurnContext,
    *,
    reset_pref_memory: bool,
    reset_fetch: bool,
    reset_briefing: bool,
) -> None:
    await teardown_browser_then_provider(
        ctx,
        close_provider=False,
        reset_pref_memory=reset_pref_memory,
        reset_fetch=reset_fetch,
        reset_briefing=reset_briefing,
    )


async def cleanup_agent_loop_turn(ctx: TurnContext) -> None:
    """Agent-loop teardown: browser before provider; errors must not skip fetch/briefing."""
    await teardown_browser_then_provider(
        ctx,
        close_provider=True,
        reset_pref_memory=True,
        reset_fetch=True,
        reset_briefing=True,
    )


async def complete_handler_path(ctx: TurnContext, result: HandlerResult) -> str:
    from hearth_nb.app import _remember_turn

    reply = result.reply
    if result.already_finalized:
        final = reply
    elif result.run_finalize_reply:
        memory = ctx.state.memory
        if memory is None and result.finalize_fallback_document_store:
            memory = document_memory_store(ctx.settings.data_dir)
        final = finalize_turn_reply(
            ctx.user_text,
            reply,
            tool_results=ctx.state.tool_results,
            memory=memory,
            pattern_saved=ctx.state.pattern_saved,
        )
    else:
        final = reply

    hook = ctx.tracing_hook
    send_redact = result.redact_send_history
    if not send_redact and hook is not None:
        from hearth_nb.app import _send_privacy_redaction_for_turn

        send_redact = _send_privacy_redaction_for_turn(ctx.state, hook)
    if ctx.traced is not None and ctx.traced.enabled:
        if result.trace_user_message is not None:
            ctx.traced.user_message = result.trace_user_message
        traced_final = final
        if send_redact:
            from hearth_nb.send.privacy import (
                mark_send_trace_user_message_redacted,
                redact_send_trace_final_reply,
            )

            mark_send_trace_user_message_redacted(ctx.traced)
            traced_final = redact_send_trace_final_reply(final, is_send_turn=True)
        ctx.traced.final_reply = traced_final
        if result.tools_invoked is not None:
            ctx.traced.tools_invoked = list(result.tools_invoked)
        elif hook is not None:
            ctx.traced.tools_invoked = list(hook.tools_invoked)
        update_turn(tools_invoked=list(ctx.traced.tools_invoked or []))

    if result.record_why and not send_redact:
        pref_store = ctx.pref_setup.store if ctx.pref_setup is not None else None
        record_why_for_completed_turn(
            user_text=ctx.user_text,
            tool_results=ctx.state.tool_results,
            pref_store=pref_store,
            early_reply=result.early_reply_for_why,
            doc_filename=ctx.doc_view.filename if ctx.doc_view is not None else None,
        )

    history_user = result.history_user_text if result.history_user_text is not None else ctx.user_text
    if result.remember_history and (final or "").strip():
        if result.remember_history_plain:
            _remember_turn(ctx.history, history_user, final)
        else:
            _remember_turn(
                ctx.history,
                history_user,
                final,
                state=ctx.state,
                doc_view=ctx.doc_view,
                file_context=ctx.file_context,
                carry_untrusted=result.carry_untrusted,
                redact_send_history=send_redact or result.redact_send_history,
            )

    await teardown_browser_then_provider(
        ctx,
        close_provider=result.close_provider,
        reset_pref_memory=result.reset_pref_memory,
        reset_fetch=result.reset_fetch,
        reset_briefing=result.reset_briefing,
    )
    if ctx.approval_gate is not None:
        from hearth_nb.approvals import current_approval_user_id
        from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply

        mark_confirm_delivered_for_outbound_reply(
            ctx.approval_gate,
            ctx.chat_id,
            final,
            user_id=str(ctx.user_id or current_approval_user_id(ctx.chat_id)),
        )
    return final


async def complete_approval_pending_path(
    ctx: TurnContext,
    reply: str,
    *,
    redact_send_history: bool = False,
) -> str:
    """Approval replies never enter the traced pipeline (history only on main)."""
    from hearth_nb.app import _log_redacted_send_approval_turn, _remember_turn

    if redact_send_history:
        _log_redacted_send_approval_turn(
            ctx.settings,
            chat_id=ctx.chat_id,
            trace_channel=ctx.trace_channel,
            user_text=ctx.user_text,
            reply=reply,
        )
    _remember_turn(
        ctx.history,
        ctx.user_text,
        reply,
        redact_send_history=redact_send_history,
    )
    if ctx.approval_gate is not None:
        from hearth_nb.approvals import current_approval_user_id
        from hearth_nb.shortcut_reply import mark_confirm_delivered_for_outbound_reply

        mark_confirm_delivered_for_outbound_reply(
            ctx.approval_gate,
            ctx.chat_id,
            reply,
            user_id=str(ctx.user_id or current_approval_user_id(ctx.chat_id)),
        )
    return reply