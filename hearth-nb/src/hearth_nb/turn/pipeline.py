"""Run the ordered handler pipeline inside a single turn trace."""

from __future__ import annotations

import asyncio

from hearth_nb import meeting_notes, page_save, routine_offers, saved_articles, sheet_analysis, starter_routines
from hearth_nb.browser.takeover import bind_takeover_turn, reset_takeover_turn
from hearth_nb.memory_learn import remember_offer
from hearth_nb.memory import bootstrap
from hearth_nb.memory.knowledge_crawl import contacts_memory_access
from hearth_nb.reminders.runtime import get_reminder_turn_context
from hearth_nb.turn.completion import (
    complete_approval_pending_path,
    complete_handler_path,
    teardown_turn,
)
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.registry import registered_handlers
from hearth_nb.turn.trace_scope import bind_trace_hooks, prefetch_urls_for_turn, trace_chat_turn
from hearth_nb.turn_trace import start_turn, update_turn

_PRE_TRACE_HANDLER_NAMES = frozenset({"briefing_setup"})
_BEFORE_FETCH_HANDLER_NAMES = frozenset(
    {
        "capabilities_help",
        "permission_check",
        "greeting",
        "nudges",
        "starter_routines",
        "routine_offers",
        "routine_manager",
        "sheet_analysis_early",
        "pdf_toolkit_early",
        "image_toolkit_early",
        "data_export_early",
        "bills_ledger_early",
        "upkeep_log_early",
        "receipt_vault_early",
        "clipboard_early",
        "relationship_context_early",
        "newsletters_early",
        "mail_questions_early",
        "saved_articles_early",
        "meeting_notes_early",
        "quiet_hours",
        "scheduled_tasks",
        "event_triggers",
        "watch_early",
        "orders_early",
        "meal_early",
        "list_add_early",
        "list_read_early",
        "reminder_early",
        "mail_draft_early",
        "package_tracking_early",
        "spending_totals_early",
        "money_admin_early",
        "google_connect_early",
        "google_mail_early",
        "calendar_read_early",
        "organize_files_early",
    }
)


def _skipped_in_scheduled_run(handler) -> bool:
    """A scheduled run (HEA-336) may only use the agent loop, never early direct-write handlers."""
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active

    return scheduled_run_active() and handler.name != "agent_loop"


async def _run_matched_handler(ctx: TurnContext, handler) -> str | None:
    if _skipped_in_scheduled_run(handler) or not handler.match(ctx):
        return None
    outcome = await handler.handle(ctx)
    if outcome is None:
        return None
    if outcome.skip_turn_completion:
        return outcome.reply
    return await complete_handler_path(ctx, outcome, handler_name=handler.name)


async def run_handler_pipeline(ctx: TurnContext) -> str:
    handlers = registered_handlers()
    by_name = {h.name: h for h in handlers}

    briefing = by_name["briefing_setup"]
    goal_save_tool = ctx.handler_notes.get("goal_save_tool")
    if goal_save_tool is None and "browser_resume_url" not in ctx.handler_notes and briefing.match(ctx):
        await briefing.handle(ctx)

    start_turn()
    intent = ctx.turn_route.turn_intent
    update_turn(
        tool_profile=ctx.turn_route.tool_profile,
        turn_intent=intent.value if intent is not None else None,
    )
    with trace_chat_turn(ctx):
        if goal_save_tool is not None or "browser_resume_url" in ctx.handler_notes:
            await bind_trace_hooks(ctx)
            reply = await _run_matched_handler(ctx, by_name["agent_loop"])
            assert reply is not None
            return reply

        file_read = ctx.handler_notes.get("file_read_turn")
        searched = getattr(file_read, "searched", False)
        if file_read is not None and getattr(file_read, "reply", None) is not None:
            from hearth_nb.turn.protocol import HandlerResult

            if searched:
                update_turn(tools_invoked=["search_local_files"])
                from hearth_nb import tracing

                tracing.update_turn(tools_invoked=["search_local_files"])

            return await complete_handler_path(
                ctx,
                HandlerResult(
                    reply=file_read.reply,
                    reset_briefing=True,
                    remember_history_plain=True,
                ),
                handler_name="file_read",
            )

        help_handler = by_name["capabilities_help"]
        early = await _run_matched_handler(ctx, help_handler)
        if early is not None:
            return early

        permission_handler = by_name["permission_check"]
        early = await _run_matched_handler(ctx, permission_handler)
        if early is not None:
            return early

        greeting_handler = by_name["greeting"]
        early = await _run_matched_handler(ctx, greeting_handler)
        if early is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["nudges"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["starter_routines"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["routine_offers"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["routine_manager"])) is not None:
            return early

        watch_handler = by_name["watch_early"]
        early = await _run_matched_handler(ctx, watch_handler)
        if early is not None:
            return early

        await bind_trace_hooks(ctx)
        if searched:
            ctx.tracing_hook.record_deterministic_tool("search_local_files", status="ok")

        # First, because the request is about the copied text, whatever else it names: "save the receipt I just copied to Notes".
        if (early := await _run_matched_handler(ctx, by_name["clipboard_early"])) is not None:
            return early

        # Before the file, picture and page handlers: "save the receipt monitor.pdf" names a file but isn't for them.
        if (early := await _run_matched_handler(ctx, by_name["receipt_vault_early"])) is not None:
            return early

        # Before the link in the message is read, because this handler reads it itself.
        if (early := await _run_matched_handler(ctx, by_name["saved_articles_early"])) is not None:
            return early

        # Before page_save, which also reads pasted text and "save it to Notes".
        if (early := await _run_matched_handler(ctx, by_name["meeting_notes_early"])) is not None:
            return early

        # A link in this message is read further down, and the handler runs again in the loop after it.
        if (early := await _run_matched_handler(ctx, by_name["page_save"])) is not None:
            return early

        # A question that names a spreadsheet is about that file, not about lists, orders or spending mail.
        if (early := await _run_matched_handler(ctx, by_name["sheet_analysis_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["pdf_toolkit_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["image_toolkit_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["data_export_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["bills_ledger_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["upkeep_log_early"])) is not None:
            return early

        # Before orders, meals and the calendar: "when am I next meeting Maya?" is about a person, not a day.
        if (early := await _run_matched_handler(ctx, by_name["relationship_context_early"])) is not None:
            return early

        # Before the general inbox summary and spending mail.
        if (early := await _run_matched_handler(ctx, by_name["newsletters_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["mail_questions_early"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["quiet_hours"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["scheduled_tasks"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["event_triggers"])) is not None:
            return early

        if (early := await _run_matched_handler(ctx, by_name["orders_early"])) is not None:
            return early

        meal_handler = by_name["meal_early"]
        early = await _run_matched_handler(ctx, meal_handler)
        if early is not None:
            return early

        list_add_handler = by_name["list_add_early"]
        early = await _run_matched_handler(ctx, list_add_handler)
        if early is not None:
            return early

        list_read_handler = by_name["list_read_early"]
        early = await _run_matched_handler(ctx, list_read_handler)
        if early is not None:
            return early

        reminder_handler = by_name["reminder_early"]
        early = await _run_matched_handler(ctx, reminder_handler)
        if early is not None:
            return early

        mail_handler = by_name["mail_draft_early"]
        early = await _run_matched_handler(ctx, mail_handler)
        if early is not None:
            return early

        package_handler = by_name["package_tracking_early"]
        early = await _run_matched_handler(ctx, package_handler)
        if early is not None:
            return early

        spending_handler = by_name["spending_totals_early"]
        early = await _run_matched_handler(ctx, spending_handler)
        if early is not None:
            return early

        money_admin_handler = by_name["money_admin_early"]
        early = await _run_matched_handler(ctx, money_admin_handler)
        if early is not None:
            return early

        google_connect_handler = by_name["google_connect_early"]
        early = await _run_matched_handler(ctx, google_connect_handler)
        if early is not None:
            return early

        google_mail_handler = by_name["google_mail_early"]
        early = await _run_matched_handler(ctx, google_mail_handler)
        if early is not None:
            return early

        calendar_read_handler = by_name["calendar_read_early"]
        early = await _run_matched_handler(ctx, calendar_read_handler)
        if early is not None:
            return early

        organize_handler = by_name["organize_files_early"]
        early = await _run_matched_handler(ctx, organize_handler)
        if early is not None:
            return early

        await prefetch_urls_for_turn(ctx)

        for handler in handlers:
            if handler.name in _PRE_TRACE_HANDLER_NAMES | _BEFORE_FETCH_HANDLER_NAMES:
                continue
            if _skipped_in_scheduled_run(handler) or not handler.match(ctx):
                continue
            outcome = await handler.handle(ctx)
            if outcome is None:
                continue
            if outcome.skip_turn_completion:
                return outcome.reply
            return await complete_handler_path(ctx, outcome, handler_name=handler.name)
    return ""


async def run_chat_handler_pipeline(
    ctx: TurnContext,
    *,
    approval_pending_reply: str | None = None,
    approval_redact_send_history: bool = False,
) -> str:
    if approval_pending_reply is not None:
        return await complete_approval_pending_path(
            ctx,
            approval_pending_reply,
            redact_send_history=approval_redact_send_history,
        )
    cancellation: asyncio.CancelledError | None = None
    contacts_token = contacts_memory_access.set(bootstrap.private_owner_turn(ctx))
    takeover_token = bind_takeover_turn(ctx)
    try:
        if "browser_resume_url" in ctx.handler_notes:
            return await run_handler_pipeline(ctx)
        bootstrap_allowed = bootstrap.eligible(ctx, scan=True)
        starter_allowed = starter_routines.eligible(ctx)  # checked here because the turn's context is gone afterwards
        offer_allowed = routine_offers.eligible(ctx)
        if bootstrap.eligible(ctx) and (answer := await bootstrap.reply(ctx)) is not None:
            return answer
        origin = get_reminder_turn_context()
        reply = await run_handler_pipeline(ctx)
        page_save.remember_turn(ctx)
        meeting_notes.remember_turn(ctx)
        saved_articles.remember_turn(ctx)
        sheet_analysis.remember_turn(ctx)
        setup = ctx.pref_setup
        if setup and setup.store and setup.offer and reply == ctx.handler_notes.get("memory_offer_reply"):
            remember_offer(
                setup.store, setup.offer, reply, channel=ctx.trace_channel,
                turn=origin, message_id=ctx.response_message_id,
            )
        if type(reply) is str and not (ctx.approval_gate and ctx.approval_gate.has_pending(ctx.chat_id)):
            if bootstrap_allowed and (added := await bootstrap.reply(ctx, prefix=reply)):
                return added
            if starter_allowed and (added := await starter_routines.offer(ctx, reply)) != reply:
                return added
            if offer_allowed:
                return await routine_offers.offer(ctx, reply)
        return reply
    except asyncio.CancelledError as exc:
        cancellation = exc
        raise
    finally:
        reset_takeover_turn(takeover_token)
        contacts_memory_access.reset(contacts_token)
        await teardown_turn(ctx, cancellation=cancellation)
