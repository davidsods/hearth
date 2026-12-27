"""Per-data-dir approval gate for Telegram turns."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.approvals import (
    ApprovalGate,
    PendingAction,
    PendingApprovalStore,
    persisted_approvals_enabled,
    uses_bound_approval_id,
)
from hearth_nb.app import HearthSettings
from hearth_nb.store.db import resolve_hearth_db_path

_GATES: dict[str, ApprovalGate] = {}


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
            gate = ApprovalGate(PendingApprovalStore(db))
        else:
            side_store = None
            if nb_shortcuts_enabled():
                side_store = try_open_shortcuts_approvals_store(settings.data_dir)
            if side_store is None and nb_apple_reminders_enabled():
                side_store = try_open_apple_reminders_approvals_store(settings.data_dir)
            if (nb_shortcuts_enabled() or nb_apple_reminders_enabled()) and side_store is None:
                gate = ApprovalGate(PendingApprovalStore(db))
                if nb_shortcuts_enabled():
                    gate._shortcuts_store_unavailable = True  # type: ignore[attr-defined]
                if nb_apple_reminders_enabled():
                    gate._apple_reminders_store_unavailable = True  # type: ignore[attr-defined]
            elif side_store is not None:
                gate = ApprovalGate(side_store)
            else:
                gate = ApprovalGate(PendingApprovalStore(db))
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
            from hearth_nb.scheduled_tasks.routines import register_routine_executor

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
