"""Deterministic Apple Shortcuts run turns before the agent loop (HEA-86)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.approvals import ImpactTag, current_approval_user_id
from hearth_nb.tools.shortcuts import (
    MSG_APPROVALS_STORE_UNAVAILABLE,
    extract_shortcut_run_name,
    nb_shortcuts_enabled,
    register_shortcut_gate_executor,
    resolve_shortcut_name,
    try_open_shortcuts_approvals_store,
)

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate


def handle_shortcut_run_turn(
    user_text: str,
    *,
    chat_id: str,
    data_dir: Path,
    approval_gate: "ApprovalGate | None" = None,
    user_id: str | None = None,
) -> str | None:
    """Return a confirm prompt when the user asked to run a shortcut by name."""
    if not nb_shortcuts_enabled():
        return None
    name = extract_shortcut_run_name(user_text)
    if not name:
        return None
    gate = approval_gate
    if gate is None:
        store = try_open_shortcuts_approvals_store(data_dir)
        if store is None:
            return MSG_APPROVALS_STORE_UNAVAILABLE
        from hearth_nb.approvals import ApprovalGate

        gate = ApprovalGate(store)
        register_shortcut_gate_executor(gate)
    if getattr(gate, "_shortcuts_store_unavailable", False):
        return MSG_APPROVALS_STORE_UNAVAILABLE
    if gate._approval_store_for("run_shortcut") is None:  # type: ignore[attr-defined]
        return MSG_APPROVALS_STORE_UNAVAILABLE
    record, err = resolve_shortcut_name(name)
    if err:
        return err
    assert record is not None
    from hearth_nb.approval_prompt import approval_summary_for_gated_tool

    uid = str(user_id or current_approval_user_id(chat_id))
    payload = {"name": record.name, "shortcut_uuid": record.identifier}
    summary = approval_summary_for_gated_tool("run_shortcut", payload)
    register_shortcut_gate_executor(gate)
    prompt = gate.request(
        str(chat_id),
        action_type="run_shortcut",
        impact=ImpactTag.OUTBOUND,
        summary=summary,
        payload=payload,
        user_id=uid,
    )
    return prompt