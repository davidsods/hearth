"""Deterministic Apple Reminders add turns before the agent loop (HEA-256)."""

from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from hearth_nb.apple_reminders import (
    ResolvedAppleReminder,
    _HEARTH_NAMED,
    _MSG_ASK_BACKEND,
    _MSG_STORE_UNAVAILABLE,
    _RECALL_REMIND_ME,
    build_tool_payload,
    classify_reminder_backend_route,
    format_confirm_summary,
    mentions_apple_reminders,
    nb_apple_reminders_enabled,
    prepare_apple_reminder_from_user_text,
    try_open_apple_reminders_approvals_store,
)
from hearth_nb.approvals import ImpactTag, current_approval_user_id
from hearth_nb.reminders.routing import (
    user_message_requests_reminder_action,
    user_message_requests_reminder_create,
)
from hearth_nb.reminders.runtime import nb_reminders_enabled

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate


def _needs_backend_choice(user_text: str) -> bool:
    if not nb_apple_reminders_enabled() or not nb_reminders_enabled():
        return False
    if not user_message_requests_reminder_action(user_text):
        return False
    if not user_message_requests_reminder_create(user_text):
        return False
    if _RECALL_REMIND_ME.match((user_text or "").strip()):
        return False
    if mentions_apple_reminders(user_text) or _HEARTH_NAMED.search(user_text or ""):
        return False
    return True


def apple_reminder_turn_should_run(user_text: str) -> bool:
    if not nb_apple_reminders_enabled():
        return False
    if not user_message_requests_reminder_action(user_text):
        return False
    if _needs_backend_choice(user_text):
        return True
    route = classify_reminder_backend_route(user_text)
    return route in {"apple", "ask", "unavailable"}


def handle_apple_reminder_turn(
    user_text: str,
    *,
    chat_id: str,
    data_dir: Path,
    approval_gate: "ApprovalGate | None" = None,
    user_id: str | None = None,
) -> str | None:
    if not apple_reminder_turn_should_run(user_text):
        return None
    if _needs_backend_choice(user_text):
        return _MSG_ASK_BACKEND
    prepared = prepare_apple_reminder_from_user_text(user_text)
    if isinstance(prepared, str):
        return prepared
    assert isinstance(prepared, ResolvedAppleReminder)
    if not nb_apple_reminders_enabled():
        return None
    gate = approval_gate
    if gate is None:
        store = try_open_apple_reminders_approvals_store(data_dir)
        if store is None:
            return _MSG_STORE_UNAVAILABLE
        from hearth_nb.approvals import ApprovalGate

        gate = ApprovalGate(store)
        register_apple_reminders_gate_executor(gate)
    if getattr(gate, "_apple_reminders_store_unavailable", False):
        return _MSG_STORE_UNAVAILABLE
    if not gate._persisted:  # type: ignore[attr-defined]
        return _MSG_STORE_UNAVAILABLE
    payload = build_tool_payload(prepared)
    summary = format_confirm_summary(
        title=prepared.title,
        due_phrase=prepared.due_phrase,
        list_name=prepared.list_name,
    )
    uid = str(user_id or current_approval_user_id(chat_id))
    register_apple_reminders_gate_executor(gate)
    prompt = gate.request(
        str(chat_id),
        action_type="apple_reminders_add",
        impact=ImpactTag.OUTBOUND,
        summary=summary,
        payload=payload,
        user_id=uid,
    )
    return prompt


def register_apple_reminders_gate_executor(gate: object) -> None:
    from hearth_nb.apple_reminders import execute_apple_reminders_add

    def _execute(payload: dict[str, object]) -> str:
        return execute_apple_reminders_add(dict(payload), approval_id=str(payload.get("action_id") or ""))

    gate.register_executor("apple_reminders_add", _execute)  # type: ignore[attr-defined]