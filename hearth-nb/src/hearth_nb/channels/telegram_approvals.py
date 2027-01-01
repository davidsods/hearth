"""Per-data-dir approval gate for Telegram turns."""

from __future__ import annotations

import re
from pathlib import Path
from typing import Awaitable

from hearth_nb.approvals import (
    ApprovalGate,
    PendingAction,
    PendingApprovalStore,
    _approval_prompt_text,
    parse_bound_confirmation,
    persisted_approvals_enabled,
    uses_bound_approval_id,
)
from hearth_nb.approvals_store import (
    BROWSER_ARCHIVE_ACTION,
    BROWSER_TABLE_SAVE_ACTION,
    ApprovalRow,
    ApprovalStatus,
)
from hearth_nb.app import HearthSettings
from hearth_nb.store.db import resolve_hearth_db_path

_GATES: dict[str, ApprovalGate] = {}


class _BrowserApprovalGate(ApprovalGate):
    def handle_user_reply(
        self,
        chat_id: str,
        text: str,
        *,
        user_id: str | None = None,
        expected_approval_id: str | None = None,
        telegram_message_ids: tuple[int | None, int | None] | None = None,
        telegram_callback: bool = False,
    ) -> str | Awaitable[str] | None:
        decision = parse_bound_confirmation(text)
        if decision and decision[1]:
            row = self._approval_row_by_id(decision[1])
            if row and row.tool in {BROWSER_ARCHIVE_ACTION, BROWSER_TABLE_SAVE_ACTION}:
                if (row.chat_id, row.user_id) != (chat_id, user_id):
                    return "That confirmation must come from the original requester in the original chat."
                if row.tool == BROWSER_TABLE_SAVE_ACTION and row.status != ApprovalStatus.PENDING.value:
                    return "That spreadsheet approval has already ended. Request a new preview to save again."
        if decision:
            pending = self.get_pending(chat_id)
            if pending and pending.action_type == BROWSER_TABLE_SAVE_ACTION:
                if not user_id or pending.user_id != user_id:
                    return "That confirmation must come from the original requester in the original chat."
                if decision[0] and not re.fullmatch(r"\s*yes(?:\s*:\s*[\w-]+)?\s*[.!]?\s*", text, re.I):
                    return "Reply Yes to save the previewed spreadsheet."
        return super().handle_user_reply(
            chat_id, text, user_id=user_id, expected_approval_id=expected_approval_id,
            telegram_message_ids=telegram_message_ids, telegram_callback=telegram_callback,
        )

    def get_pending_by_id(self, chat_id: str, approval_id: str) -> PendingAction | None:
        pending = super().get_pending_by_id(chat_id, approval_id)
        if pending and pending.action_type == BROWSER_TABLE_SAVE_ACTION:
            from hearth_nb.turn.handlers.browser_table_csv import table_save_preview

            # Match delivery against the complete preview. Normal approval
            # replies and the database see only the cell-free prompt.
            preview = table_save_preview(pending.payload["destination"], pending.payload["confirm_prompt"])
            if preview is None:
                return None
            pending.payload["confirm_prompt"] = preview
        return pending

    def _confirm_delivery_block_reply(
        self, pending: PendingAction, *, user_id: str, chat_id: str, approval_chat_id: str | None = None,
    ) -> str | None:
        reply = super()._confirm_delivery_block_reply(
            pending, user_id=user_id, chat_id=chat_id, approval_chat_id=approval_chat_id,
        )
        if reply is not None and pending.action_type == BROWSER_TABLE_SAVE_ACTION:
            return "Wait until the spreadsheet preview is delivered, then reply Yes."
        return reply

    def handle_approval_callback(
        self, *, chat_id: str, user_id: str, approved: bool, approval_id: str,
        message_id: int | None, telegram_forwarded: bool = False,
    ) -> str | Awaitable[str]:
        row = self._approval_row_by_id(approval_id)
        if row and row.tool == BROWSER_TABLE_SAVE_ACTION and approved and not row.extra.get("confirm_delivered_at"):
            return "Wait until the spreadsheet preview is delivered, then try again."
        return super().handle_approval_callback(
            chat_id=chat_id, user_id=user_id, approved=approved, approval_id=approval_id,
            message_id=message_id, telegram_forwarded=telegram_forwarded,
        )

    def _pending_from_row(self, row: ApprovalRow) -> PendingAction:
        pending = super()._pending_from_row(row)
        if row.tool == BROWSER_TABLE_SAVE_ACTION:
            pending.payload["confirm_prompt"] = _approval_prompt_text(
                pending.impact, f"Destination: {row.args['destination']}", replaced_summary=None,
            )
        if row.tool == BROWSER_ARCHIVE_ACTION:
            from hearth_nb.page_save import archive_source

            source = archive_source(row.args["capture_ref"])
            summary = f"Source: {source}\n{row.description}" if source else row.description
            pending.payload["confirm_prompt"] = _approval_prompt_text(
                pending.impact, summary, replaced_summary=None, approval_id=row.id,
            )
        return pending

    def _handle_bound_reply(self, chat_id: str, pending: PendingAction, text: str, *, user_id: str) -> str:
        if pending.action_type == BROWSER_ARCHIVE_ACTION and parse_bound_confirmation(text) == (True, None):
            from hearth_nb.approvals import ApprovalReshow

            return ApprovalReshow(pending.payload["confirm_prompt"], pending.action_id)
        return super()._handle_bound_reply(chat_id, pending, text, user_id=user_id)


def approval_gate_for(settings: HearthSettings) -> ApprovalGate:
    key = str(settings.data_dir.resolve())
    gate = _GATES.get(key)
    if gate is None:
        db = resolve_hearth_db_path(settings.data_dir)
        from hearth_nb.apple_reminders import (
            nb_apple_reminders_enabled,
            try_open_apple_reminders_approvals_store,
        )
        from hearth_nb.apple_reminders_turn import register_apple_reminders_gate_executor
        from hearth_nb.calendar_write import nb_calendar_write_enabled
        from hearth_nb.photos.save import photo_save_enabled, register_photo_save_executor
        from hearth_nb.send.flags import nb_send_enabled
        from hearth_nb.tools.apple_notes_write import register_notes_write_executor
        from hearth_nb.tools.shortcuts import (
            nb_shortcuts_enabled,
            register_shortcut_gate_executor,
            try_open_shortcuts_approvals_store,
        )

        if persisted_approvals_enabled():
            gate = _BrowserApprovalGate(PendingApprovalStore(db))
        else:
            side_store = None
            if nb_shortcuts_enabled():
                side_store = try_open_shortcuts_approvals_store(settings.data_dir)
            if side_store is None and nb_apple_reminders_enabled():
                side_store = try_open_apple_reminders_approvals_store(settings.data_dir)
            if (nb_shortcuts_enabled() or nb_apple_reminders_enabled()) and side_store is None:
                gate = _BrowserApprovalGate(PendingApprovalStore(db))
                if nb_shortcuts_enabled():
                    gate._shortcuts_store_unavailable = True  # type: ignore[attr-defined]
                if nb_apple_reminders_enabled():
                    gate._apple_reminders_store_unavailable = True  # type: ignore[attr-defined]
            elif side_store is not None:
                gate = _BrowserApprovalGate(side_store)
            else:
                gate = _BrowserApprovalGate(PendingApprovalStore(db))
        if nb_shortcuts_enabled() and not getattr(gate, "_shortcuts_store_unavailable", False):
            register_shortcut_gate_executor(gate)
        if nb_apple_reminders_enabled() and not getattr(
            gate, "_apple_reminders_store_unavailable", False
        ):
            register_apple_reminders_gate_executor(gate)
        if nb_calendar_write_enabled():
            from hearth_nb.tools.calendar_write import calendar_write_tools
            from hearth_nb.tools.registry import wrap_tool

            # Approval replies can arrive before a turn builds its tool registry.
            for tool in calendar_write_tools():
                wrap_tool(tool, gate=gate, chat_id="")
        if nb_send_enabled() and gate._organize_store is not None:
            from hearth_nb.tools.outbound_send import SendOutboundMessageTool
            from hearth_nb.tools.registry import wrap_tool

            wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id="")
        if gate._organize_store is not None:
            from hearth_nb.decision_matrix import register_save_executor
            from hearth_nb.page_save import register_archive_executor
            from hearth_nb.scheduled_tasks.routines import register_routine_executor

            from hearth_nb.turn.handlers.browser_table_csv import register_table_save_executor

            register_table_save_executor(gate, Path(key))
            register_archive_executor(gate, Path(key))
            register_save_executor(gate, settings.data_dir)
            register_routine_executor(gate, settings.data_dir)
            from hearth_nb.sheet_analysis import register_export_executor
            register_export_executor(gate, settings.data_dir)
            from hearth_nb.pdf_toolkit import register_pdf_executor
            register_pdf_executor(gate, settings.data_dir)
            from hearth_nb.image_toolkit import register_image_executor
            register_image_executor(gate, settings.data_dir)
            from hearth_nb.data_export import register_export_all_executor
            register_export_all_executor(gate, Path(settings.data_dir))
            from hearth_nb.bills_ledger import register_bills_executor
            register_bills_executor(gate, settings)
            from hearth_nb.upkeep_log import register_upkeep_executor
            register_upkeep_executor(gate, settings)
            from hearth_nb.receipt_vault import register_receipt_executor
            register_receipt_executor(gate, Path(settings.data_dir))
            from hearth_nb.meeting_notes import register_follow_up_executor
            register_follow_up_executor(gate)
            from hearth_nb.saved_articles import register_delete_executor
            register_delete_executor(gate, Path(settings.data_dir))
        if gate._persisted:
            from hearth_nb.watch.scheduled import register_scheduled_watch_executor

            register_scheduled_watch_executor(gate, settings)
        register_notes_write_executor(gate, data_dir=settings.data_dir)
        if photo_save_enabled():
            register_photo_save_executor(gate)
        from hearth_nb.skills.loader import register_skill_enable_executor, skills_enabled_from_env

        if skills_enabled_from_env():
            register_skill_enable_executor(gate, Path(settings.data_dir))
        if gate._organize_store is not None or gate._memory is not None:
            _GATES[key] = gate
    return gate


def approval_reply_buttons(gate: ApprovalGate, chat_id: str) -> list[list[str]]:
    return approval_buttons_for_pending(gate.get_pending(str(chat_id)))


def approval_buttons_for_pending(pending: PendingAction | None) -> list[list[str]]:
    if pending is None:
        return []
    if uses_bound_approval_id(pending.action_type) and pending.action_id:
        return [[f"yes:{pending.action_id}"], [f"no:{pending.action_id}"]]
    return [["yes"], ["no"]]
