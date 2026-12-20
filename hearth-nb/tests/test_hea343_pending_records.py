"""HEA-343: confirm-request exemption comes from pending approval records, not wording."""

import pytest

from hearth_nb.action_verify import ToolResultRecord, verify_claimed_actions
from hearth_nb.finalize_reply import finalize_turn_reply

_CORRECTION = "I didn't add that to your calendar"
_BOOKED_CONFIRM = (
    "I've got you booked for a haircut on Saturday at 11am. Reply yes to confirm."
)
_BOOKED_QUESTION = "Should I set it up so you're booked for Saturday at 11am?"
_PROMPT = "Book haircut Saturday"
_PENDING_EVENT = ToolResultRecord(
    name="create_event",
    status="approval_required",
    content="approval_required: Schedule haircut Sat 11:00 AM? Reply **yes** or **no**.",
)

pytestmark = [
    pytest.mark.usefixtures("calendar_flags_on"),
    pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply]),
]


@pytest.fixture
def calendar_flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")


@pytest.mark.parametrize("reply", [_BOOKED_CONFIRM, _BOOKED_QUESTION])
def test_confirm_wording_without_pending_record_is_corrected(check_reply, reply: str) -> None:
    assert _CORRECTION in check_reply(_PROMPT, reply, tool_results=[])


@pytest.mark.parametrize("reply", [_BOOKED_CONFIRM, _BOOKED_QUESTION])
def test_confirm_wording_with_failed_write_is_corrected(check_reply, reply: str) -> None:
    failed = ToolResultRecord(name="create_event", status="error", content="Could not create event")
    assert _CORRECTION in check_reply(_PROMPT, reply, tool_results=[failed])


@pytest.mark.parametrize("reply", [_BOOKED_CONFIRM, _BOOKED_QUESTION])
def test_confirm_request_with_pending_calendar_record_is_kept(reply: str, check_reply) -> None:
    out = verify_claimed_actions(_PROMPT, reply, tool_results=[_PENDING_EVENT])
    assert out == reply
    if check_reply is finalize_turn_reply:
        final = check_reply(_PROMPT, reply, tool_results=[_PENDING_EVENT])
        assert _CORRECTION not in final


def test_pending_record_for_other_action_does_not_exempt(check_reply) -> None:
    pending_send = ToolResultRecord(
        name="send_email",
        status="approval_required",
        content="approval_required: Send email to Sam? Reply **yes** or **no**.",
    )
    out = verify_claimed_actions(_PROMPT, _BOOKED_CONFIRM, tool_results=[pending_send])
    assert _CORRECTION in out


def test_booked_claim_without_confirm_shape_is_corrected_even_when_pending(check_reply) -> None:
    out = verify_claimed_actions(
        _PROMPT, "I've got you booked for a haircut on Saturday at 11am.", tool_results=[_PENDING_EVENT]
    )
    assert out != "I've got you booked for a haircut on Saturday at 11am."


def test_successful_write_keeps_booking_claim(check_reply) -> None:
    ok = ToolResultRecord(name="create_event", status="ok", content="Created event id=ev-1")
    assert check_reply(_PROMPT, _BOOKED_CONFIRM, tool_results=[ok]) == _BOOKED_CONFIRM


def test_send_claim_with_approval_wording_needs_pending_record(check_reply) -> None:
    user = "Email Sam that I'm running late"
    reply = "I sent the email to Sam. Reply yes to confirm."
    failed = ToolResultRecord(name="send_email", status="error", content="send failed")
    assert verify_claimed_actions(user, reply, tool_results=[failed]) != reply
    pending = ToolResultRecord(
        name="send_email",
        status="approval_required",
        content="approval_required: Send email to Sam? Reply **yes** or **no**.",
    )
    assert verify_claimed_actions(user, reply, tool_results=[pending]) == reply
