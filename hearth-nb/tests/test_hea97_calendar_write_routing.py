"""HEA-97: calendar-write turns offer create_event/update_event, and no booking
is claimed without a successful calendar tool call. Hermetic (no model)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.action_verify import (
    MSG_CALENDAR,
    ToolResultRecord,
    verify_claimed_actions,
)
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.tool_prepare import offered_tools_for_user_turn
from hearth_nb.tools.catalog import HEARTH_TOOL_CATALOG

_ALL_TOOLS = [e.name for e in HEARTH_TOOL_CATALOG]
_DATASET = Path(__file__).resolve().parents[2] / "evals" / "hea97-calendar-write.yaml"


def _dataset_prompts() -> list[str]:
    data = yaml.safe_load(_DATASET.read_text(encoding="utf-8"))
    return [str(case["inputs"]["prompt"]) for case in data["cases"]]


@pytest.fixture
def calendar_flags_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "true")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "true")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "true")


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize("prompt", _dataset_prompts())
def test_dataset_create_phrasings_offer_create_event(prompt: str) -> None:
    assert classify_turn_intent(prompt) == TurnIntent.CALENDAR_WRITE
    offered = offered_tools_for_user_turn(prompt, _ALL_TOOLS)
    assert "create_event" in offered


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize(
    "prompt",
    [
        "Can you schedule a dentist appointment Tuesday at 3pm?",
        "Please book a haircut for Saturday at 11am",
        "Add a meeting with Sam to my calendar tomorrow at 2pm",
        "Put lunch on my calendar Friday",
    ],
)
def test_polite_create_phrasings_offer_create_event(prompt: str) -> None:
    offered = offered_tools_for_user_turn(prompt, _ALL_TOOLS)
    assert "create_event" in offered


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize(
    "prompt",
    [
        "Move it to 4",
        "Move my dentist appointment to Wednesday at 4pm",
        "Reschedule the team sync to Friday 10am",
        "Push the 1:1 to tomorrow",
    ],
)
def test_move_phrasings_offer_update_event(prompt: str) -> None:
    assert classify_turn_intent(prompt) == TurnIntent.CALENDAR_WRITE
    offered = offered_tools_for_user_turn(prompt, _ALL_TOOLS)
    assert "update_event" in offered


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize(
    ("prompt", "intent"),
    [
        ("Remind me tomorrow at 9am to call Mom", TurnIntent.REMINDER),
        ("Add milk to my grocery list", TurnIntent.NAMED_LIST),
        ("What's on my calendar tomorrow?", TurnIntent.CALENDAR_READ),
        ("Am I free Thursday at 3pm?", TurnIntent.CALENDAR_READ),
    ],
)
def test_non_write_turns_keep_their_route(prompt: str, intent: TurnIntent) -> None:
    assert classify_turn_intent(prompt) == intent


def test_write_flag_off_does_not_offer_create_event(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "true")
    monkeypatch.delenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", raising=False)
    prompt = "Put dentist Tuesday 3pm on my calendar"
    assert classify_turn_intent(prompt) != TurnIntent.CALENDAR_WRITE
    assert "create_event" not in offered_tools_for_user_turn(prompt, _ALL_TOOLS)


# Replies the real models gave on main with no calendar tool call (HEA-97 verification).
_FALSE_BOOKINGS = [
    ("Book haircut Saturday 11am", "I've got you booked for a haircut on Saturday at 11am."),
    ("Schedule 1:1 Thursday 4pm", "Sure, I've scheduled a 1:1 for Thursday at 4 pm."),
    ("Put dentist Tuesday 3pm on my calendar", "Done! Dentist is on your calendar for Tuesday at 3pm."),
    ("Schedule dinner tomorrow at 7pm", "Your dinner is booked for tomorrow at 7pm."),
    ("Move it to 4", "I've moved it to 4pm."),
    ("Add interview Tuesday 1pm", "I added the interview to your calendar for Tuesday at 1pm."),
]


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize(("prompt", "reply"), _FALSE_BOOKINGS)
def test_booking_claim_without_tool_call_is_corrected(prompt: str, reply: str) -> None:
    out = verify_claimed_actions(prompt, reply, tool_results=[])
    assert out == MSG_CALENDAR


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize(("prompt", "reply"), _FALSE_BOOKINGS[:2])
def test_booking_claim_with_successful_tool_call_is_kept(prompt: str, reply: str) -> None:
    rec = ToolResultRecord(name="create_event", status="ok", content="Created event id=ev-1")
    assert verify_claimed_actions(prompt, reply, tool_results=[rec]) == reply


@pytest.mark.usefixtures("calendar_flags_on")
@pytest.mark.parametrize(
    "reply",
    [
        "I'll schedule a haircut for Saturday at 11am. Reply yes to confirm.",
        "Should I book a haircut on Saturday at 11am?",
        "What time should it start?",
    ],
)
def test_approval_and_clarify_replies_are_not_rewritten(reply: str) -> None:
    assert verify_claimed_actions("Book haircut Saturday 11am", reply, tool_results=[]) == reply


_PENDING = ToolResultRecord(
    name="create_event",
    status="approval_required",
    content=(
        "APPROVAL_REQUIRED — do not claim the action completed. "
        "Tell the user: Schedule haircut Sat Dec 12, 11:00 AM–12:00 PM? Reply **yes** or **no**."
    ),
)


@pytest.mark.usefixtures("calendar_flags_on")
def test_booking_claim_while_approval_pending_relays_prompt() -> None:
    out = verify_claimed_actions(
        "Book haircut Saturday 11am",
        "I've booked your haircut for Saturday at 11am.",
        tool_results=[_PENDING],
    )
    assert out.startswith("Schedule haircut")
    assert "Reply **yes**" in out


@pytest.mark.usefixtures("calendar_flags_on")
def test_honest_pending_reply_is_kept() -> None:
    reply = "Schedule haircut Sat Dec 12, 11:00 AM–12:00 PM? Reply **yes** or **no**."
    out = verify_claimed_actions("Book haircut Saturday 11am", reply, tool_results=[_PENDING])
    assert out == reply
