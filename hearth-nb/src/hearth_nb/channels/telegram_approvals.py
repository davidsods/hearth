"""Per-data-dir approval gate for Telegram turns."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.approvals import (
    ApprovalGate,
    PendingApprovalStore,
    persisted_approvals_enabled,
    uses_bound_approval_id,
)
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.app import HearthSettings
from hearth_nb.store.db import get_hearth_db, resolve_hearth_db_path

_GATES: dict[str, ApprovalGate] = {}


def approval_gate_for(settings: HearthSettings) -> ApprovalGate:
    key = str(settings.data_dir.resolve())
    gate = _GATES.get(key)
    if gate is None:
        get_hearth_db(settings.data_dir)
        db = resolve_hearth_db_path(settings.data_dir)
        from hearth_nb.tools.shortcuts import (
            nb_shortcuts_enabled,
            register_shortcut_gate_executor,
            try_open_shortcuts_approvals_store,
        )

        if persisted_approvals_enabled():
            gate = ApprovalGate(ApprovalsStore.open(db_path=db))
        elif nb_shortcuts_enabled():
            store = try_open_shortcuts_approvals_store(settings.data_dir)
            if store is None:
                gate = ApprovalGate(PendingApprovalStore(db))
                gate._shortcuts_store_unavailable = True  # type: ignore[attr-defined]
            else:
                gate = ApprovalGate(store)
        else:
            gate = ApprovalGate(PendingApprovalStore(db))
        if nb_shortcuts_enabled() and not getattr(gate, "_shortcuts_store_unavailable", False):
            register_shortcut_gate_executor(gate)
        from hearth_nb.skills.loader import register_skill_enable_executor, skills_enabled_from_env

        if skills_enabled_from_env():
            register_skill_enable_executor(gate, Path(settings.data_dir))
        _GATES[key] = gate
    return gate


def approval_reply_buttons(gate: ApprovalGate, chat_id: str) -> list[list[str]]:
    pending = gate.get_pending(str(chat_id))
    if pending is None:
        return []
    if uses_bound_approval_id(pending.action_type) and pending.action_id:
        return [[f"yes:{pending.action_id}"], [f"no:{pending.action_id}"]]
    return [["yes"], ["no"]]