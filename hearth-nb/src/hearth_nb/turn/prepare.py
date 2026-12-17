"""Build ``TurnContext`` before the traced handler pipeline runs."""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from typing import Any

from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import ApprovalGate, current_approval_user_id
from hearth_nb.flags import BROWSER_ACTION_TOOLS, nb_browser_actions_enabled
from hearth_nb.integrity_hook import TurnIntegrityState
from hearth_nb.reminders.runtime import (
    ReminderTurnContext,
    nb_reminders_enabled,
    reset_reminder_turn_source_anchor,
    resolve_reminder_source_message_id,
    set_reminder_turn_context,
)
from hearth_nb.skill_turn import augment_turn_route_for_enabled_skill
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tools.gated import dispatch_approval_reply
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn_policy import TurnRoute


async def prepare_turn_context(
    user_text: str,
    *,
    settings: Any,
    config: Any,
    system_prompt: str | None,
    registry: ToolRegistry | None,
    tool_pool: Iterable[Tool] | None,
    approval_gate: ApprovalGate | None,
    chat_id: str,
    prior_messages: list[tuple[str, str]] | None,
    integrity_state: TurnIntegrityState | None,
    channel_deliveries: list[str] | None,
    trace_channel: str,
    model_user_text: str | None,
    inbound_document_view: object | None,
    uploaded_file_context: str | None,
    turn_route: TurnRoute | None,
    source_message_id: str | None,
    reply_target_text: str | None,
    user_id: str | None,
    provider: Any | None = None,
    prefetch_eligible: bool = False,
) -> tuple[TurnContext, str | None, bool, str | None]:
    """Return context and an optional approval-pending reply (handled outside main trace)."""
    from hearth_nb.turn.handlers.list_read import set_turn_document_or_file_context

    set_turn_document_or_file_context(False)  # early returns below have no document/file context
    from hearth_nb.skills import loader as skill_loader

    history = (
        ThreadHistory(config.workspace_path, chat_id, settings.ollama_num_ctx)
        if settings.thread_history_enabled
        else None
    )
    if approval_gate is None:
        from hearth_nb.apple_reminders import nb_apple_reminders_enabled
        from hearth_nb.approvals import persisted_approvals_enabled
        from hearth_nb.calendar_write import nb_calendar_write_enabled
        from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

        if (
            skill_loader.skills_enabled_from_env()
            or nb_shortcuts_enabled()
            or nb_apple_reminders_enabled()
            or nb_calendar_write_enabled()
            or persisted_approvals_enabled()
            or nb_browser_actions_enabled()
        ):
            from hearth_nb.channels.telegram_approvals import approval_gate_for

            approval_gate = approval_gate_for(settings)
    if approval_gate is not None:
        from hearth_nb.approvals import parse_bound_confirmation

        parsed_bound = parse_bound_confirmation(user_text)
        if parsed_bound is not None and parsed_bound[1] is not None:
            pending = approval_gate.get_pending(chat_id)
            redact_send_history = (
                pending is not None and pending.action_type == "send_outbound_message"
            )
            if not redact_send_history:
                bound_row = approval_gate._approval_row_by_id(parsed_bound[1])
                redact_send_history = (
                    bound_row is not None
                    and bound_row.chat_id == chat_id
                    and bound_row.tool == "send_outbound_message"
                )
            from hearth_nb.send_turn import in_media_caption_turn

            if parsed_bound[0] and redact_send_history and in_media_caption_turn():
                # Captions carry no validated reply target: never approve a send.
                from hearth_nb.approvals import _FORGED_MESSAGE, _shortcut_confirm_reply

                bound_reply = (
                    _shortcut_confirm_reply(pending) if pending is not None else _FORGED_MESSAGE
                )
            else:
                bound_reply = await dispatch_approval_reply(approval_gate.handle_user_reply,
                    chat_id,
                    user_text,
                    user_id=str(user_id or current_approval_user_id(chat_id)),
                )
            if bound_reply is not None:
                ctx = TurnContext(
                    user_text=user_text,
                    settings=settings,
                    config=config,
                    chat_id=chat_id,
                    trace_channel=trace_channel,
                    history=history,
                    turn_route=turn_route or TurnRoute(),
                    provider=provider,
                    registry=registry or ToolRegistry(),
                    approval_gate=approval_gate,
                    state=integrity_state or TurnIntegrityState(user_text=user_text),
                    prior_messages=prior_messages,
                    channel_deliveries=channel_deliveries,
                    system_prompt=system_prompt,
                    model_user_text=model_user_text,
                    doc_view=None,
                    file_context=None,
                    source_message_id=source_message_id,
                    reply_target_text=reply_target_text,
                    user_id=user_id,
                )
                return ctx, bound_reply, redact_send_history, None
    if approval_gate is not None and approval_gate.has_pending(chat_id):
        pending_before = approval_gate.get_pending(chat_id)
        send_approval_turn = (
            pending_before is not None
            and pending_before.action_type == "send_outbound_message"
        )
        approval_user = str(user_id or current_approval_user_id(chat_id))
        if send_approval_turn and pending_before is not None:
            from hearth_nb.send_turn import redraft_pending_send_from_edit

            edit_reply = await redraft_pending_send_from_edit(
                user_text,
                pending=pending_before,
                approval_gate=approval_gate,
                chat_id=chat_id,
                acting_user_id=approval_user,
            )
            if edit_reply is not None:
                ctx = TurnContext(
                    user_text=user_text,
                    settings=settings,
                    config=config,
                    chat_id=chat_id,
                    trace_channel=trace_channel,
                    history=history,
                    turn_route=turn_route or TurnRoute(),
                    provider=provider,
                    registry=registry or ToolRegistry(),
                    approval_gate=approval_gate,
                    state=integrity_state or TurnIntegrityState(user_text=user_text),
                    prior_messages=prior_messages,
                    channel_deliveries=channel_deliveries,
                    system_prompt=system_prompt,
                    model_user_text=model_user_text,
                    doc_view=None,
                    file_context=None,
                    source_message_id=source_message_id,
                    reply_target_text=reply_target_text,
                    user_id=user_id,
                )
                return ctx, edit_reply, send_approval_turn, None
            from hearth_nb.send_turn import in_media_caption_turn, stale_send_confirm_reask

            reask = (
                stale_send_confirm_reask(user_text=user_text, pending=pending_before)
                if trace_channel == "telegram"
                else None
            )
            if reask is None and in_media_caption_turn():
                from hearth_nb.approvals import _shortcut_confirm_reply, parse_bound_confirmation

                caption_decision = parse_bound_confirmation(user_text)
                if caption_decision is not None and caption_decision[0]:
                    reask = _shortcut_confirm_reply(pending_before)
            if reask is not None:
                ctx = TurnContext(
                    user_text=user_text,
                    settings=settings,
                    config=config,
                    chat_id=chat_id,
                    trace_channel=trace_channel,
                    history=history,
                    turn_route=turn_route or TurnRoute(),
                    provider=provider,
                    registry=registry or ToolRegistry(),
                    approval_gate=approval_gate,
                    state=integrity_state or TurnIntegrityState(user_text=user_text),
                    prior_messages=prior_messages,
                    channel_deliveries=channel_deliveries,
                    system_prompt=system_prompt,
                    model_user_text=model_user_text,
                    doc_view=None,
                    file_context=None,
                    source_message_id=source_message_id,
                    reply_target_text=reply_target_text,
                    user_id=user_id,
                )
                return ctx, reask, send_approval_turn, None
        pending_reply = await dispatch_approval_reply(approval_gate.handle_user_reply,
            chat_id, user_text, user_id=approval_user
        )
        if pending_reply is not None:
            ctx = TurnContext(
                user_text=user_text,
                settings=settings,
                config=config,
                chat_id=chat_id,
                trace_channel=trace_channel,
                history=history,
                turn_route=turn_route or TurnRoute(),
                provider=provider,
                registry=registry or ToolRegistry(),
                approval_gate=approval_gate,
                state=integrity_state or TurnIntegrityState(user_text=user_text),
                prior_messages=prior_messages,
                channel_deliveries=channel_deliveries,
                system_prompt=system_prompt,
                model_user_text=model_user_text,
                doc_view=None,
                file_context=None,
                source_message_id=source_message_id,
                reply_target_text=reply_target_text,
                user_id=user_id,
            )
            return ctx, pending_reply, send_approval_turn, None

    from hearth_nb import important_dates

    if (
        important_dates.enabled()
        and model_user_text is None
        and inbound_document_view is None
        and not uploaded_file_context
    ):
        dates_reply = await important_dates.reply(user_text, settings.data_dir, chat_id)
        if dates_reply is not None:
            from hearth_nb.app import _remember_turn
            from hearth_nb.secret_redaction import redact_secrets

            sanitized_dates = redact_secrets(dates_reply)
            _remember_turn(history, user_text, sanitized_dates)
            ctx = TurnContext(
                user_text=user_text,
                settings=settings,
                config=config,
                chat_id=chat_id,
                trace_channel=trace_channel,
                history=history,
                turn_route=turn_route or TurnRoute(),
                provider=provider,
                registry=registry or ToolRegistry(),
                approval_gate=approval_gate,
                state=integrity_state or TurnIntegrityState(user_text=user_text),
                prior_messages=prior_messages,
                channel_deliveries=channel_deliveries,
                system_prompt=system_prompt,
                model_user_text=model_user_text,
                doc_view=None,
                file_context=None,
                source_message_id=source_message_id,
                reply_target_text=reply_target_text,
                user_id=user_id,
            )
            return ctx, None, False, sanitized_dates

    from hearth_nb.flags import goals_enabled

    if (
        goals_enabled()
        and model_user_text is None
        and inbound_document_view is None
        and not uploaded_file_context
    ):
        from hearth_nb.goals import GoalSaveTool, parse_goal_request, run_goal_request

        request = parse_goal_request(user_text, reply_target_text)
        save_tool = None if request else GoalSaveTool.for_request(
            settings.data_dir, chat_id, user_text, source_message_id,
        )
        if request is not None or save_tool is not None:
            ctx = TurnContext(
                user_text=user_text,
                settings=settings,
                config=config,
                chat_id=chat_id,
                trace_channel=trace_channel,
                history=history,
                turn_route=TurnRoute(tool_profile="none"),
                provider=provider,
                registry=ToolRegistry(),
                approval_gate=approval_gate,
                state=integrity_state or TurnIntegrityState(user_text=user_text),
                prior_messages=prior_messages,
                channel_deliveries=channel_deliveries,
                system_prompt=system_prompt,
                model_user_text=model_user_text,
                doc_view=None,
                file_context=None,
                source_message_id=source_message_id,
                reply_target_text=reply_target_text,
                user_id=user_id,
            )
            if save_tool is not None:
                ctx.registry.register(save_tool)
                ctx.handler_notes["goal_save_tool"] = save_tool
                return ctx, None, False, None

            from hearth_nb.reply_sanitize import sanitize_assistant_reply
            from hearth_nb.secret_redaction import redact_secrets
            from hearth_nb.turn.completion import complete_handler_path
            from hearth_nb.turn.protocol import HandlerResult
            from hearth_nb.turn.trace_scope import trace_chat_turn
            from hearth_nb.turn_trace import start_turn

            start_turn()
            with trace_chat_turn(ctx) as traced:
                result = run_goal_request(
                    settings.data_dir, chat_id, request, source_message_id,
                    can_schedule=trace_channel == "telegram",
                )
                if result.is_error:
                    traced.status = "error"
                reply = await complete_handler_path(
                    ctx,
                    HandlerResult(
                        reply=redact_secrets(sanitize_assistant_reply(str(result))),
                        remember_history_plain=True,
                        close_provider=False,
                    ),
                    handler_name="goal_request",
                )
            return ctx, None, False, reply

    from hearth_nb import app as hearth_app
    from hearth_nb.meal_planning import meal_request
    from hearth_nb.watch.turn import user_message_might_be_watch_turn

    meal = meal_request(user_text)
    watch_request = (
        model_user_text is None
        and inbound_document_view is None
        and not uploaded_file_context
        and user_message_might_be_watch_turn(user_text)
    )
    if meal is not None and not meal.urls:
        turn_route = TurnRoute(tool_profile="none")
    elif not watch_request:
        route_text = (
            re.sub(r"\s*\n\s*", ": ", user_text.strip(), count=1) if meal is not None else user_text
        )
        turn_route = turn_route or await hearth_app.resolve_turn_route(
            route_text, settings, reply_target_text=reply_target_text
        )
    from hearth_nb.documents.prompt import (
        prepare_uploaded_file_context_message,
        user_message_needs_uploaded_file_context,
    )
    from hearth_nb.document_memory import document_memory_store
    from hearth_nb.document_turn import document_view_for_chat_turn

    doc_view: Any | None = None
    file_read_turn: Any | None = None
    if model_user_text is None and inbound_document_view is None:
        from hearth_nb.file_read_turn import try_file_read_turn

        file_read_turn = await try_file_read_turn(
            user_text, settings=settings, chat_id=chat_id
        )
        if file_read_turn is not None and file_read_turn.view is not None:
            inbound_document_view = file_read_turn.view
    if inbound_document_view is not None:
        doc_view = inbound_document_view
    elif model_user_text is None and file_read_turn is None:
        doc_view, _ = document_view_for_chat_turn(
            user_text,
            settings=settings,
            chat_id=chat_id,
            turn_route=turn_route or TurnRoute(),
        )
    memory_store = document_memory_store(settings.data_dir)
    file_context = uploaded_file_context
    if file_context is None and doc_view is None and settings.document_qa_enabled:
        if user_message_needs_uploaded_file_context(user_text):
            file_context = prepare_uploaded_file_context_message(
                memory_store,
                chat_id,
                user_text,
                num_ctx=settings.ollama_num_ctx,
            )
    if file_context is None and doc_view is None:
        from hearth_nb.photos.followup import prepare_photo_context_message

        file_context = prepare_photo_context_message(memory_store, chat_id, user_text)
    if turn_route is None:
        if doc_view is None and not file_context and file_read_turn is None:
            turn_route = TurnRoute(tool_profile="none")
        else:
            turn_route = await hearth_app.resolve_turn_route(
                user_text, settings, reply_target_text=reply_target_text
            )
    if nb_browser_actions_enabled() and not (doc_view or file_context):
        pending = approval_gate.get_pending(chat_id) if approval_gate else None
        if (pending and pending.action_type in BROWSER_ACTION_TOOLS
                or re.search(r"\bbrowser_(?:click|fill|submit)\b|\bbrowser\b.*\b(?:click|fill|submit)\b"
                             r"|\b(?:click|fill|submit)\b.*\bbrowser\b", user_text, re.I)):
            from hearth_nb.tool_prepare import BROWSER_READ_INTENT_TOOLS

            turn_route = TurnRoute(tool_allowlist=BROWSER_READ_INTENT_TOOLS | BROWSER_ACTION_TOOLS)
    from hearth_nb.documents.pipeline import (
        document_text_tool_route,
        document_turn_route,
        spreadsheet_document_tool_route,
    )

    if doc_view is not None:
        sheet_route = spreadsheet_document_tool_route(settings, chat_id, user_text, turn_route)
        turn_route = (
            sheet_route if sheet_route is not None else document_turn_route(turn_route, user_text)
        )
    elif file_context:
        turn_route = document_text_tool_route(turn_route, user_text)
    if skill_loader.skills_enabled_from_env():
        skill_rt = skill_loader.skill_runtime_for_data_dir(settings.data_dir)
        turn_route = augment_turn_route_for_enabled_skill(user_text, turn_route, skill_rt.registry)
    from hearth_nb.documents.prompt import untrusted_document_text_for_preference_save

    untrusted_document_text = untrusted_document_text_for_preference_save(
        user_text=user_text,
        doc_view=doc_view,
        file_context=file_context,
        memory=memory_store,
        chat_id=chat_id,
        num_ctx=settings.ollama_num_ctx,
    )
    reset_reminder_turn_source_anchor()
    turn_source_id = (
        resolve_reminder_source_message_id(source_message_id)
        if nb_reminders_enabled()
        else source_message_id
    )
    set_turn_document_or_file_context(doc_view is not None or bool(file_context))
    set_reminder_turn_context(
        ReminderTurnContext(
            chat_id=chat_id,
            user_turn_text=user_text,
            untrusted_document_text=untrusted_document_text,
            source_message_id=turn_source_id,
        )
    )
    state = integrity_state or TurnIntegrityState(user_text=user_text)
    if not state.user_text:
        state.user_text = user_text
    if (os.environ.get("HEARTH_NB_BROWSER_ENABLED") or "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }:
        from hearth_nb.browser.runtime import begin_browser_turn
        begin_browser_turn(user_text, page_observations=state.page_observations,
                           approval_key=(approval_gate, chat_id, user_id or current_approval_user_id(chat_id)))
    from hearth_nb.turn.undo_shortcut import complete_undo_immediate_reply

    undo_immediate = complete_undo_immediate_reply(
        user_text,
        settings=settings,
        history=history,
        chat_id=chat_id,
        source_message_id=source_message_id,
    )
    if undo_immediate is not None:
        ctx = TurnContext(
            user_text=user_text,
            settings=settings,
            config=config,
            chat_id=chat_id,
            trace_channel=trace_channel,
            history=history,
            turn_route=turn_route,
            provider=provider,
            registry=registry or ToolRegistry(),
            approval_gate=approval_gate,
            state=state,
            prior_messages=prior_messages,
            channel_deliveries=channel_deliveries,
            system_prompt=system_prompt,
            model_user_text=model_user_text,
            doc_view=doc_view,
            file_context=file_context,
            source_message_id=source_message_id,
            reply_target_text=reply_target_text,
            user_id=user_id,
        )
        return ctx, None, False, undo_immediate

    from hearth_nb import app as hearth_app

    if registry is None:
        pool = list(tool_pool if tool_pool is not None else hearth_app.build_hearth_tool_pool(settings))
        if approval_gate is None and (pool or skill_loader.skills_enabled_from_env()):
            from hearth_nb.channels.telegram_approvals import approval_gate_for

            approval_gate = approval_gate_for(settings)
        if skill_loader.skills_enabled_from_env():
            if approval_gate is None:
                raise ValueError("HEARTH_NB_SKILLS_ENABLED requires approval_gate for skill tools")
            skill_loader.register_skill_enable_executor(approval_gate, settings.data_dir)
            rt = skill_loader.skill_runtime_for_data_dir(settings.data_dir)
            pool.extend(
                skill_loader.build_wrapped_skill_tools(
                    rt.registry, gate=approval_gate, chat_id=chat_id
                )
            )
        if pool:
            if approval_gate is None:
                from hearth_nb.channels.telegram_approvals import approval_gate_for

                approval_gate = approval_gate_for(settings)
            registry = hearth_app.build_routed_tool_registry(
                pool,
                user_text=user_text,
                route=turn_route,
                gate=approval_gate,
                chat_id=chat_id,
            )
        else:
            registry = ToolRegistry()
    ctx = TurnContext(
        user_text=user_text,
        settings=settings,
        config=config,
        chat_id=chat_id,
        trace_channel=trace_channel,
        history=history,
        turn_route=turn_route,
        provider=provider,
        registry=registry,
        approval_gate=approval_gate,
        state=state,
        prior_messages=prior_messages,
        channel_deliveries=channel_deliveries,
        system_prompt=system_prompt,
        model_user_text=model_user_text,
        doc_view=doc_view,
        file_context=file_context,
        source_message_id=source_message_id,
        reply_target_text=reply_target_text,
        user_id=user_id,
        prefetch_eligible=prefetch_eligible,
    )
    if file_read_turn is not None:
        ctx.handler_notes["file_read_turn"] = file_read_turn
    if meal is not None:
        ctx.handler_notes["meal_request"] = meal
    return ctx, None, False, None
