"""HEA-179: false reminder-cancel claims are replaced; real cancels are kept."""

from __future__ import annotations

import pytest

from hearth_nb.action_verify import (
    MSG_REMINDER_CANCEL,
    ToolResultRecord,
    verify_claimed_actions,
)
from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
from hearth_nb.tools.catalog import tool_name_offered_to_model
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.registry import assert_registry_wrapped, build_routed_tool_registry
from hearth_nb.tools.reminders import reminder_tools
from hearth_nb.turn_policy import route_turn

_USER_CANCEL = "Cancel the reminder about the dentist"
_FALSE_CANCEL = "Reminder cancelled."


def test_false_cancel_claim_corrected_when_reminders_flag_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("HEARTH_NB_REMINDERS_ENABLED", raising=False)
    records = [
        ToolResultRecord("list_reminders", "2 reminder(s):\n- dentist (id=abc12345)", "ok"),
    ]
    out = verify_claimed_actions(_USER_CANCEL, _FALSE_CANCEL, tool_results=records)
    assert out == MSG_REMINDER_CANCEL


def test_false_cancel_claim_with_only_list_reminders_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    records = [
        ToolResultRecord("list_reminders", "2 reminder(s):\n- dentist (id=abc12345)", "ok"),
    ]
    out = verify_claimed_actions(_USER_CANCEL, _FALSE_CANCEL, tool_results=records)
    assert out == MSG_REMINDER_CANCEL
    assert verify_claimed_actions(_USER_CANCEL, out, tool_results=records) == out


def test_general_delete_claim_without_cancel_tool_is_replaced(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    user = "Cancel the reminder about the dentist"
    reply = "Done — I've removed it from your list."
    records = [ToolResultRecord("list_reminders", "1 reminder(s):\n- dentist", "ok")]
    out = verify_claimed_actions(user, reply, tool_results=records)
    assert out == MSG_REMINDER_CANCEL


def test_cancel_claim_with_successful_cancel_tool_is_kept(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    from hearth_nb.reminders.runtime import reset_reminder_service_for_tests

    reset_reminder_service_for_tests()
    records = [
        ToolResultRecord("list_reminders", "1 reminder(s):\n- dentist (id=abc12345)", "ok"),
        ToolResultRecord("cancel_reminder", "Canceled reminder: dentist.", "ok"),
    ]
    original = "Reminder cancelled."
    out = verify_claimed_actions(_USER_CANCEL, original, tool_results=records)
    assert out == original


def test_cancel_reminder_catalog_and_routing_when_enabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    from hearth_nb.reminders.runtime import reset_reminder_service_for_tests

    reset_reminder_service_for_tests()
    assert tool_name_offered_to_model("cancel_reminder") is True
    names = offered_tools_for_user_turn(
        _USER_CANCEL,
        [t.name for t in reminder_tools()],
    )
    assert "cancel_reminder" in names
    assert "list_reminders" in names


def test_cancel_reminder_is_approval_wrapped_in_routed_registry(
    tmp_path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    from hearth_nb.reminders.runtime import reset_reminder_service_for_tests

    reset_reminder_service_for_tests()
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    route = route_turn(_USER_CANCEL)
    registry = build_routed_tool_registry(
        reminder_tools(),
        user_text=_USER_CANCEL,
        route=route,
        gate=gate,
        chat_id="chat-cancel",
    )
    assert_registry_wrapped(registry)
    assert "cancel_reminder" in registry.tool_names