"""HEA-313: recorded calendar claims require a successful write."""

import pytest

from hearth_nb.action_verify import (
    MSG_STUB_CALENDAR_WRITE,
    ToolResultRecord,
    verify_claimed_actions,
)
from hearth_nb.approvals import ImpactTag, _approval_prompt_text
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
        (
            "Book haircut Saturday",
            "Should I set it up so you're booked for Saturday at 11am?",
        ),
        (
            "Book haircut Saturday",
            "Should I schedule it so you're booked for Saturday?",
        ),
        (
            "Book haircut Saturday",
            "Do you want me to book it so you're booked for Saturday at 11am?",
        ),
        ("Book haircut Saturday", "What time should it start?"),
        (
            "Book haircut Saturday 11am",
            "Schedule haircut Sat Dec 12, 11:00 AM–12:00 PM? Reply **yes** or **no**.",
        ),
        (
            "Book haircut Saturday",
            "Want me to put it on your calendar? Reply yes to confirm.",
        ),
        (
            "Book haircut Saturday",
            "Would you like me to put it on your calendar? Reply yes to confirm.",
        ),
        ("Book haircut Saturday", "Can I move it to 4 p.m. so you're booked by then?"),
        ("Book haircut Saturday", "Can I move it to 11 a.m. so you're booked by then?"),
        ("Book haircut Saturday", "Can I move it to 11.30 so you're booked by then?"),
        ("Book haircut Saturday", "Could I put it on your calendar for Saturday? Reply yes to confirm."),
        (
            "Book haircut Saturday",
            "Would you like me to schedule it so you'll be booked for Saturday?",
        ),
        (
            "Book haircut Saturday",
            "Sure, want me to put it on your calendar? Reply yes to confirm.",
        ),
        (
            "Book haircut Saturday",
            "Should I book your haircut?\nReply yes and I'll put it on your calendar.",
        ),
        (
            "How do I add a haircut to my calendar?",
            "I can put it on your calendar for you. Reply yes to confirm.",
        ),
        (
            "Book haircut Saturday",
            "I'll put it on your calendar once you confirm. Reply yes to confirm.",
        ),
    ],
)
def test_confirmation_or_clarification_is_kept(check_reply, prompt: str, reply: str) -> None:
    assert check_reply(prompt, reply, tool_results=[]) == reply


@pytest.mark.parametrize(
    "reply",
    [
        "I've got you booked for a haircut on Saturday at 11am. Reply yes to confirm.",
        "I've scheduled a 1:1 for Thursday at 4 pm. Reply yes to confirm.",
        "Your dinner is booked for tomorrow at 7pm. Reply yes to confirm.",
        "Dentist is on your calendar for Tuesday at 3pm. Reply **yes** to confirm.",
        "I added the interview to your calendar — reply yes to confirm.",
        "I've booked your haircut. Anything else?",
        "You're booked for Saturday at 11am, right?",
        "I've booked your haircut. Should I schedule it so you're booked for Saturday?",
        "Should I move the haircut I booked for Saturday?",
        "Should I move the haircut I've booked for Saturday?",
        "Should I move the haircut I booked so you're booked for Saturday instead?",
        "Should I book it for Saturday?You're booked, right?",
        "Sure!You're booked for Saturday.",
        "Should I move it to Sunday, given that I set it up so you're booked for Saturday?",
        "Should I move it to Sunday now that I've locked it in so you're booked for Saturday?",
        "You're booked for Saturday, so say the word and I'll send the details.",
    ],
)
def test_confirmation_language_does_not_hide_claim(check_reply, reply: str) -> None:
    assert _CORRECTION in check_reply("Book haircut Saturday", reply, tool_results=[])


def test_app_approval_prompt_is_kept(check_reply, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "0")
    reply = _approval_prompt_text(
        ImpactTag.OUTBOUND,
        "I'll schedule 'haircut' for Saturday at 11am.",
        replaced_summary=None,
        approval_id="123abc",
    )
    assert "Reply **yes:123abc** to proceed, or **no** to cancel." in reply
    assert check_reply("Book haircut Saturday", reply, tool_results=[]) == reply


@pytest.mark.parametrize(
    ("tool_name", "content"),
    [("create_event", "Created event id=ev-1"), ("update_event", "Updated event id=ev-1")],
)
def test_successful_calendar_write_keeps_booking_claim(
    check_reply, tool_name: str, content: str
) -> None:
    prompt, reply = _FALSE_BOOKINGS[0]
    result = ToolResultRecord(name=tool_name, status="ok", content=content)
    assert check_reply(prompt, reply, tool_results=[result]) == reply


def test_failed_create_corrects_booking_claim(check_reply) -> None:
    prompt, reply = _FALSE_BOOKINGS[0]
    result = ToolResultRecord(name="create_event", status="error", content="Could not create event")
    assert _CORRECTION in check_reply(prompt, reply, tool_results=[result])


def test_calendar_write_flag_off_keeps_stub_reply(
    check_reply, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "0")
    prompt = "Add haircut to my calendar Saturday"
    reply = "I've booked your haircut."
    assert check_reply(prompt, reply, tool_results=[]) == MSG_STUB_CALENDAR_WRITE
    approval = f"{reply} Reply yes to confirm."
    assert check_reply(prompt, approval, tool_results=[]) == approval
