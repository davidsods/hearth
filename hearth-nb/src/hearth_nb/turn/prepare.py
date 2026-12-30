"""Build ``TurnContext`` before the traced handler pipeline runs."""

from __future__ import annotations

import asyncio
import re
from collections.abc import Iterable
from typing import Any

from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import (
    _APPROVAL_CHANGED_MESSAGE,
    ApprovalGate,
    approval_appeared_mid_turn,
    resolve_approval_reply,
)
from hearth_nb.flags import flag_env_value, nb_browser_actions_enabled, nb_browser_enabled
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
    telegram_message_ids: tuple[int | None, int | None] | None = None,
) -> tuple[TurnContext, str | None, bool, str | None]:
    """Return context and an optional approval-pending reply (handled outside main trace)."""
    from hearth_nb.turn.handlers.list_read import set_turn_document_or_file_context

    set_turn_document_or_file_context(False)  # early returns below have no document/file context
    from hearth_nb import decision_matrix
    from hearth_nb.approvals import _FORGED_MESSAGE, _shortcut_confirm_reply, parse_bound_confirmation
    from hearth_nb.skills import loader as skill_loader
    from hearth_nb.tools.apple_notes_write import FLAG as NOTES_WRITE_FLAG, notes_write_request, request_notes_write

    text_turn = model_user_text is None and inbound_document_view is None and not uploaded_file_context
    write_request = notes_write_request(user_text) if text_turn else None
    parsed_bound = parse_bound_confirmation(user_text)
    bound_id = parsed_bound and parsed_bound[1]

    history = (
        ThreadHistory(config.workspace_path, chat_id, settings.ollama_num_ctx)
        if settings.thread_history_enabled
        else None
    )
    if text_turn and flag_env_value("HEARTH_NB_BROWSER_PAYMENT_REFUSAL_ENABLED"):
        from hearth_nb.browser.handoff import CANNOT_PAY_REPLY, explicit_payment_request, payment_confirmation

        refuse_payment = explicit_payment_request(user_text)
        if not refuse_payment and payment_confirmation(user_text):
            # History replay downgrades tool-derived replies to user data. A
            # bare confirmation can only refer to the immediately preceding reply.
            recent = history.messages(10**12, system_prompt=system_prompt) if history is not None else []
            if recent:
                refuse_payment = recent[-1] == {"role": "assistant", "content": CANNOT_PAY_REPLY}
            elif prior_messages:
                refuse_payment = prior_messages[-1] == ("assistant", CANNOT_PAY_REPLY)
        if refuse_payment:
            from hearth_nb.app import _remember_turn

            _remember_turn(history, user_text, CANNOT_PAY_REPLY)
            ctx = TurnContext(
                user_text=user_text, settings=settings, config=config, chat_id=chat_id,
                trace_channel=trace_channel, history=history, turn_route=TurnRoute(tool_profile="none"),
                provider=None, registry=ToolRegistry(), approval_gate=approval_gate,
                state=integrity_state or TurnIntegrityState(user_text=user_text),
                prior_messages=prior_messages, channel_deliveries=channel_deliveries, system_prompt=system_prompt,
                model_user_text=None, doc_view=None, file_context=None, source_message_id=source_message_id,
                reply_target_text=reply_target_text, user_id=user_id,
            )
            return ctx, None, False, CANNOT_PAY_REPLY

    caller_gate = approval_gate is not None  # Without one, a plain "yes" with nothing pending is ordinary chat.
    if approval_gate is None:
        from hearth_nb.apple_reminders import nb_apple_reminders_enabled
        from hearth_nb.approvals import persisted_approvals_enabled
        from hearth_nb.calendar_write import nb_calendar_write_enabled
        from hearth_nb.send.flags import nb_send_enabled
        from hearth_nb.tools.shortcuts import nb_shortcuts_enabled

        if (
            skill_loader.skills_enabled_from_env()
            or nb_shortcuts_enabled()
            or nb_apple_reminders_enabled()
            or nb_calendar_write_enabled()
            or persisted_approvals_enabled()
            or nb_send_enabled()
            or flag_env_value("HEARTH_NB_SCHEDULED_TASKS_ENABLED")
            or nb_browser_actions_enabled()
            or flag_env_value(decision_matrix.FLAG)
            or flag_env_value(NOTES_WRITE_FLAG) or bound_id is not None
        ):
            from hearth_nb.channels.telegram_approvals import approval_gate_for

            approval_gate = approval_gate_for(settings)
    if approval_gate is not None:
        from hearth_nb.send_turn import in_media_caption_turn

        caption_turn = in_media_caption_turn()
        pending = getattr(approval_gate, "get_pending", lambda _: None)(chat_id)
        browser_reply = getattr(approval_gate, "browser_reply_id", lambda *_: None)(chat_id, user_text, pending, (telegram_message_ids or (None, None))[1])
        can_decide = bool(user_id) and not caption_turn
        blocked_reply = None
        if not can_decide:
            if browser_reply:
                blocked_reply = "Browser approval requires a text reply from the requesting sender."
            elif caption_turn and parsed_bound is not None:
                blocked_reply = _shortcut_confirm_reply(pending) if pending is not None else _FORGED_MESSAGE
            elif not caption_turn:
                blocked_reply = "Approval requires a verified sender. I did not change the approval."
        if write_request is not None or browser_reply or bound_id is not None or (not user_id and (pending is not None or caller_gate) and parsed_bound is not None):
            redact_send_history = (
                pending is not None and pending.action_type == "send_outbound_message"
            )
            if not redact_send_history and not browser_reply and bound_id is not None:
                bound_row = approval_gate._approval_row_by_id(bound_id)
                redact_send_history = (
                    bound_row is not None
                    and bound_row.chat_id == chat_id
                    and bound_row.tool == "send_outbound_message"
                )
            bound_reply = blocked_reply
            if write_request is not None:
                bound_reply = await request_notes_write(
                    write_request, gate=approval_gate, chat_id=chat_id, user_id=user_id, data_dir=settings.data_dir,
                )
            elif can_decide:
                bound_reply = approval_gate.handle_user_reply(
                    chat_id,
                    user_text,
                    user_id=user_id,
                    telegram_message_ids=telegram_message_ids,
                )
                bound_reply = await resolve_approval_reply(bound_reply)
            if bound_reply is not None:
                ctx = TurnContext(
                    user_text=user_text,
                    settings=settings,
                    config=config,
                    chat_id=chat_id,
                    trace_channel=trace_channel,
                    history=history if write_request is None else None,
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
                return ctx, bound_reply, write_request is None and (redact_send_history or bool(browser_reply)), None
    has_pending = approval_gate is not None and approval_gate.has_pending(chat_id)
    pending_before = approval_gate.get_pending(chat_id) if has_pending else None
    # HEA-465: an approval another request wrote mid-turn was never shown to this
    # one. Never quote or decide it: unrelated text runs as a normal turn.
    unseen = pending_before is not None and approval_appeared_mid_turn(pending_before.action_id)
    if unseen and parse_bound_confirmation(user_text) is None:
        has_pending = False
    if has_pending:
        send_approval_turn = (
            pending_before is not None
            and pending_before.action_type == "send_outbound_message"
        )
        if send_approval_turn and pending_before is not None and can_decide and not unseen:
            from hearth_nb.send_turn import redraft_pending_send_from_edit

            edit_reply = await redraft_pending_send_from_edit(
                user_text,
                pending=pending_before,
                approval_gate=approval_gate,
                chat_id=chat_id,
                acting_user_id=str(user_id),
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
            from hearth_nb.send_turn import stale_send_confirm_reask

            reask = (
                stale_send_confirm_reask(user_text=user_text, pending=pending_before)
                if trace_channel == "telegram" and not unseen
                else None
            )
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
        pending_reply = _APPROVAL_CHANGED_MESSAGE if unseen else blocked_reply
        if can_decide and not unseen:
            pending_reply = approval_gate.handle_user_reply(
                chat_id, user_text, user_id=user_id, telegram_message_ids=telegram_message_ids,
            )
            pending_reply = await resolve_approval_reply(pending_reply)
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

    if text_turn and decision_matrix.requested(user_text):
        from hearth_nb.turn.completion import complete_handler_path
        from hearth_nb.turn.protocol import HandlerResult
        from hearth_nb.turn.trace_scope import trace_chat_turn
        from hearth_nb.turn_trace import start_turn

        ctx = TurnContext(
            user_text=user_text, settings=settings, config=config, chat_id=chat_id,
            trace_channel=trace_channel, history=history, turn_route=TurnRoute(tool_profile="none"),
            provider=None, registry=ToolRegistry(), approval_gate=approval_gate,
            state=integrity_state or TurnIntegrityState(user_text=user_text),
            prior_messages=prior_messages, channel_deliveries=channel_deliveries, system_prompt=system_prompt,
            model_user_text=None, doc_view=None, file_context=None, source_message_id=source_message_id,
            reply_target_text=reply_target_text, user_id=user_id,
        )
        start_turn()
        with trace_chat_turn(ctx):
            reply = await complete_handler_path(
                ctx, HandlerResult(reply=await decision_matrix.handle_turn(ctx), remember_history=False,
                                   tools_invoked=["decision_matrix"]), handler_name="decision_matrix",
            )
        return ctx, None, False, reply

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
            from hearth_nb.secret_redaction import redact_reply

            sanitized_dates = redact_reply(dates_reply)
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
            from hearth_nb.secret_redaction import redact_reply
            from hearth_nb.turn.completion import complete_handler_path
            from hearth_nb.turn.protocol import HandlerResult
            from hearth_nb.turn.trace_scope import trace_chat_turn
            from hearth_nb.turn_trace import start_turn

            from hearth_nb.turn.completion import teardown_turn

            # HEA-331: this path finishes inside prepare_turn_context, before app.chat
            # creates the turn provider and before the pipeline's cleanup owner exists.
            cancellation: asyncio.CancelledError | None = None
            try:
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
                            reply=redact_reply(sanitize_assistant_reply(str(result))),
                            remember_history_plain=True,
                            close_provider=False,
                        ),
                        handler_name="goal_request",
                    )
            except asyncio.CancelledError as exc:
                cancellation = exc
                raise
            finally:
                if not ctx.turn_torn_down:
                    # Run in this task so ContextVar resets apply to the task that ran chat.
                    # teardown_turn already drains the browser and provider closes under cancellation.
                    await teardown_turn(ctx, cancellation=cancellation)
            return ctx, None, False, reply

    from hearth_nb import app as hearth_app
    from hearth_nb.meal_planning import meal_request
    from hearth_nb.turn.handlers.orders import local_order_request
    from hearth_nb.watch.turn import user_message_might_be_watch_turn

    meal = meal_request(user_text)
    watch_request = (
        model_user_text is None
        and inbound_document_view is None
        and not uploaded_file_context
        and user_message_might_be_watch_turn(user_text)
    )
    if (meal is not None and not meal.urls) or (
        model_user_text is None and inbound_document_view is None and not uploaded_file_context
        and local_order_request(user_text) is not None
    ):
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
    if nb_browser_enabled():
        from hearth_nb.browser.runtime import begin_browser_turn, set_browser_session, take_browser_session

        begin_browser_turn(
            user_text, page_observations=state.page_observations,
            owner_typed_private_turn=_owner_typed_private_turn(
                settings, trace_channel, chat_id, user_id, text_turn=text_turn,
            ),
        )
        if nb_browser_actions_enabled() and telegram_message_ids and user_id:
            set_browser_session(take_browser_session((chat_id, str(user_id))))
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


def _owner_typed_private_turn(
    settings: Any, trace_channel: str, chat_id: str, user_id: str | None, *, text_turn: bool,
) -> bool:
    """HEA-292: mirror memory bootstrap private_owner_turn for the signed-in browser gate."""
    from hearth_nb.approvals import _TELEGRAM_VOICE_REPLY
    from hearth_nb.memory_learn import _is_chat_text
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active
    from hearth_nb.send_turn import in_media_caption_turn
    from hearth_nb.traces_cli import telegram_owner_chat_id

    if (
        not text_turn or in_media_caption_turn() or scheduled_run_active() or _TELEGRAM_VOICE_REPLY.get()
        or not _is_chat_text(_reminder_turn_text())
    ):
        return False
    if trace_channel == "hearth-nb":
        return True
    owner = telegram_owner_chat_id(settings) if trace_channel == "telegram" else None
    return owner is not None and owner > 0 and bool(user_id) and str(user_id) == str(chat_id) == str(owner)


def _reminder_turn_text() -> str:
    from hearth_nb.reminders.runtime import get_reminder_turn_context

    turn = get_reminder_turn_context()
    return turn.user_turn_text if turn is not None else ""
