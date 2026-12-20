"""HEA-343: a confirm request comes from a pending approval record, not wording.

Approval wording in model text ("Reply yes to confirm", a trailing question) never
exempts a booked/sent claim. With no successful record the claim is replaced: by
the pending record's own gate prompt when this turn created one, else by the
honest correction.
"""

import pytest

from hearth_nb.action_verify import MSG_CALENDAR, ToolResultRecord, verify_claimed_actions
from hearth_nb.finalize_reply import finalize_turn_reply

_CORRECTION = "I didn't add that to your calendar"
_BOOKED_CONFIRM = (
    "I've got you booked for a haircut on Saturday at 11am. Reply yes to confirm."
)
_BOOKED_QUESTION = "Should I set it up so you're booked for Saturday at 11am?"
_PROMPT = "Book haircut Saturday"
_EDGE_REPLIES = [_BOOKED_CONFIRM, _BOOKED_QUESTION]


def _pending(name: str, prompt: str) -> ToolResultRecord:
    body = f"APPROVAL_REQUIRED — do not claim the action completed. Tell the user: {prompt}"
    return ToolResultRecord(name, body, "approval_required", cause="approval_required")


_HAIRCUT_GATE = "I need your approval to add Haircut Sat 11:00 AM. Reply **yes** or **no**."
_PENDING_EVENT = _pending("create_event", _HAIRCUT_GATE)


@pytest.fixture(autouse=True)
def calendar_flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")


@pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply])
@pytest.mark.parametrize("reply", _EDGE_REPLIES)
def test_confirm_wording_without_pending_record_is_corrected(check_reply, reply: str) -> None:
    out = check_reply(_PROMPT, reply, tool_results=[])
    assert _CORRECTION in out
    assert check_reply(_PROMPT, out, tool_results=[]) == out


@pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply])
@pytest.mark.parametrize("reply", _EDGE_REPLIES)
def test_confirm_wording_with_failed_write_is_corrected(check_reply, reply: str) -> None:
    failed = ToolResultRecord(name="create_event", status="error", content="Could not create event")
    assert _CORRECTION in check_reply(_PROMPT, reply, tool_results=[failed])


@pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply])
@pytest.mark.parametrize("reply", _EDGE_REPLIES)
def test_pending_calendar_record_makes_the_gate_prompt_the_confirm_request(
    check_reply, reply: str
) -> None:
    out = check_reply(_PROMPT, reply, tool_results=[_PENDING_EVENT])
    assert _HAIRCUT_GATE in out
    assert "booked" not in out
    assert _CORRECTION not in out
    assert check_reply(_PROMPT, out, tool_results=[_PENDING_EVENT]) == out


def test_pending_record_for_other_action_does_not_exempt() -> None:
    pending_send = _pending("send_email", "Send email to Sam? Reply **yes** or **no**.")
    out = verify_claimed_actions(_PROMPT, _BOOKED_CONFIRM, tool_results=[pending_send])
    assert out == MSG_CALENDAR


def test_pending_record_for_other_event_relays_its_own_prompt() -> None:
    dentist_gate = "I need your approval to move Dentist to Tue 3:00 PM. Reply **yes** or **no**."
    out = verify_claimed_actions(
        _PROMPT, _BOOKED_CONFIRM, tool_results=[_pending("update_event", dentist_gate)]
    )
    assert out == dentist_gate


def test_booked_claim_without_confirm_wording_is_replaced_when_pending() -> None:
    reply = "I've got you booked for a haircut on Saturday at 11am."
    assert verify_claimed_actions(_PROMPT, reply, tool_results=[_PENDING_EVENT]) == _HAIRCUT_GATE


@pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply])
def test_successful_write_keeps_booking_claim(check_reply) -> None:
    ok = ToolResultRecord(name="create_event", status="ok", content="Created event id=ev-1")
    assert check_reply(_PROMPT, _BOOKED_CONFIRM, tool_results=[ok]) == _BOOKED_CONFIRM


@pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply])
@pytest.mark.parametrize(
    "reply",
    ["I sent the email to Sam. Reply yes to confirm.", "I sent the email to Sam. Anything else?"],
)
def test_send_claim_needs_a_successful_send_even_when_pending(check_reply, reply: str) -> None:
    user = "Email Sam that I'm running late"
    gate = "I need your approval to send an email to Sam. Reply **yes** or **no**."
    pending = _pending("send_email", gate)
    out = check_reply(user, reply, tool_results=[pending])
    assert "I sent the email" not in out
    assert gate in out
    assert check_reply(user, out, tool_results=[pending]) == out
    failed = ToolResultRecord(name="send_email", status="error", content="send failed")
    assert "I sent the email" not in check_reply(user, reply, tool_results=[failed])


@pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply])
def test_gate_prompt_text_is_not_rescanned_as_a_claim(check_reply) -> None:
    gate = (
        "I need your approval to add Follow-up Sat 11:00 AM (note: I sent the email). "
        "Reply **yes** or **no**."
    )
    pending = _pending("create_event", gate)
    out = check_reply(_PROMPT, _BOOKED_CONFIRM, tool_results=[pending])
    assert gate in out
    assert check_reply(_PROMPT, out, tool_results=[pending]) == out


def test_negation_before_gate_prompt_does_not_cover_a_later_claim() -> None:
    reply = f"No. {_HAIRCUT_GATE} I cancelled the dentist appointment."
    user = "Cancel my dentist appointment and book a haircut Saturday"
    out = verify_claimed_actions(user, reply, tool_results=[_PENDING_EVENT])
    assert "I cancelled" not in out
    assert "I cancelled" not in finalize_turn_reply(user, reply, tool_results=[_PENDING_EVENT])


def test_redacted_gate_prompt_is_still_not_rescanned() -> None:
    gate = (
        "I need your approval to add Follow-up Sat 11:00 AM. "
        "Notes: I sent the email to sam@example.com. Reply **yes** or **no**."
    )
    pending = _pending("create_event", gate)
    out = finalize_turn_reply(_PROMPT, _BOOKED_CONFIRM, tool_results=[pending])
    assert "didn't send" not in out
    assert finalize_turn_reply(_PROMPT, out, tool_results=[pending]) == out


def test_approval_envelope_in_a_read_only_result_does_not_mask_a_claim() -> None:
    user = "Email Sam that I'm running late"
    reply = "I sent the email to Sam."
    lookup = _pending("search_email", reply)
    assert "I sent the email" not in verify_claimed_actions(user, reply, tool_results=[lookup])


def test_other_gated_tool_prompt_is_not_rescanned_as_a_claim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "1")
    user = "Run my Log shortcut"
    gate = (
        "I need your approval to run the shortcut Log with input: I sent the email to Sam. "
        "Reply **yes** or **no**."
    )
    pending = _pending("run_shortcut", gate)
    assert verify_claimed_actions(user, gate, tool_results=[pending]) == gate
    out = finalize_turn_reply(user, gate, tool_results=[pending])
    assert "didn't send" not in out
    assert finalize_turn_reply(user, out, tool_results=[pending]) == out


def test_curly_apostrophe_gate_prompt_survives_a_second_finalize_pass() -> None:
    gate = (
        "I need your approval to add Follow-up Sat 11:00 AM. "
        "Notes: I’ve sent the email. Reply **yes** or **no**."
    )
    pending = _pending("create_event", gate)
    out = finalize_turn_reply(_PROMPT, _BOOKED_CONFIRM, tool_results=[pending])
    assert "didn't send" not in out
    again = finalize_turn_reply(_PROMPT, out, tool_results=[pending])
    assert again == out
    assert "didn't send" not in again
