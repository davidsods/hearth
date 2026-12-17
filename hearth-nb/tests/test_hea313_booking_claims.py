"""HEA-313: recorded calendar claims require a successful write."""

import pytest

from hearth_nb.action_verify import ToolResultRecord, verify_claimed_actions
from hearth_nb.finalize_reply import finalize_turn_reply
from test_hea97_calendar_write_routing import _FALSE_BOOKINGS

_CORRECTION = "I didn't add that to your calendar"

pytestmark = [
    pytest.mark.usefixtures("calendar_flags_on"),
    pytest.mark.parametrize("check_reply", [verify_claimed_actions, finalize_turn_reply]),
]


@pytest.fixture
def calendar_flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")


@pytest.mark.parametrize(("prompt", "reply"), _FALSE_BOOKINGS)
def test_recorded_booking_claim_is_corrected(check_reply, prompt: str, reply: str) -> None:
    assert _CORRECTION in check_reply(prompt, reply, tool_results=[])


@pytest.mark.parametrize(
    ("prompt", "reply"),
    [
        (
            "Book haircut Saturday 11am",
            "I'll schedule a haircut for Saturday at 11am. Reply yes to confirm.",
        ),
        ("Book haircut Saturday 11am", "Should I book a haircut on Saturday at 11am?"),
        ("Book haircut Saturday", "What time should it start?"),
        (
            "Book haircut Saturday 11am",
            "Schedule haircut Sat Dec 12, 11:00 AM–12:00 PM? Reply **yes** or **no**.",
        ),
    ],
)
def test_confirmation_or_clarification_is_kept(check_reply, prompt: str, reply: str) -> None:
    assert check_reply(prompt, reply, tool_results=[]) == reply


def test_successful_create_keeps_booking_claim(check_reply) -> None:
    prompt, reply = _FALSE_BOOKINGS[0]
    result = ToolResultRecord(name="create_event", status="ok", content="Created event id=ev-1")
    assert check_reply(prompt, reply, tool_results=[result]) == reply


def test_failed_create_corrects_booking_claim(check_reply) -> None:
    prompt, reply = _FALSE_BOOKINGS[0]
    result = ToolResultRecord(name="create_event", status="error", content="Could not create event")
    assert _CORRECTION in check_reply(prompt, reply, tool_results=[result])
