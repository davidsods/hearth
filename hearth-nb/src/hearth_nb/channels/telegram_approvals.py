"""Per-data-dir approval gate for Telegram turns."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings

_GATES: dict[str, ApprovalGate] = {}


def approval_gate_for(settings: HearthSettings) -> ApprovalGate:
    key = str(settings.data_dir.resolve())
    gate = _GATES.get(key)
    if gate is None:
        db = Path(settings.data_dir) / "nb" / "approvals.db"
        db.parent.mkdir(parents=True, exist_ok=True)
        gate = ApprovalGate(PendingApprovalStore(db))
        from hearth_nb.skills.loader import register_skill_enable_executor, skills_enabled_from_env

        if skills_enabled_from_env():
            register_skill_enable_executor(gate, Path(settings.data_dir))
        _GATES[key] = gate
    return gate


def approval_reply_buttons(gate: ApprovalGate, chat_id: str) -> list[list[str]]:
    if not gate.has_pending(str(chat_id)):
        return []
    return [["yes"], ["no"]]