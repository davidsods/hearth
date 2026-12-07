"""Per-data-dir approval gate for Telegram turns."""

from __future__ import annotations

from pathlib import Path

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.app import HearthSettings
from hearth_nb.channels.telegram_confirm import confirm_buttons_enabled_from_env, issue_confirm_buttons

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


def approval_reply_buttons(
    gate: ApprovalGate, chat_id: str, user_id: str | None = None
) -> list[list[str]]:
    if not gate.has_pending(str(chat_id)):
        return []
    if confirm_buttons_enabled_from_env():
        if user_id is None:
            return []
        return issue_confirm_buttons(gate, str(chat_id), str(user_id))
    return [["yes"], ["no"]]


__all__ = ["approval_gate_for", "approval_reply_buttons"]