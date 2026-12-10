"""Backend routing: reminder create vs lifecycle command shapes."""

from __future__ import annotations

import pytest

from hearth_nb.apple_reminders import classify_reminder_backend_route
from hearth_nb.apple_reminders_turn import apple_reminder_turn_should_run
from hearth_nb.reminders.routing import (
    user_message_explicit_reminder_create,
    user_message_requests_reminder_create,
    user_message_requests_reminder_lifecycle_command,
)

_LIST_PHRASES = [
    "show reminders",
    "show my reminders",
    "list all reminders",
    "what are my reminders?",
    "what reminders do I have",
    "display my reminders",
    "view reminders",
    "do I have any reminders",
]

_LIFECYCLE_CANCEL = [
    "Cancel the reminder about the dentist",
    "delete the dentist reminder",
    "remove my reminder about taxes",
]

_LIFECYCLE_COMPLETE = [
    "Complete the reminder about mom",
    "mark the dentist reminder as done",
    "mark the reminder complete",
]

_LIFECYCLE_UPDATE = [
    "Change the mom reminder to 5pm",
    "reschedule the dentist reminder to tomorrow",
    "move the reminder to next week",
    "snooze the dentist reminder",
]

_APPLE_NAMED_ADD = [
    "remind me in Apple Reminders to update my resume at 5pm",
    "remind me in apple reminders to complete the quarterly review",
    "remind me in Apple Reminders to change the oil tomorrow",
    "remind me in Apple Reminders to cancel my gym membership on Friday",
]


@pytest.mark.parametrize("prompt", _LIST_PHRASES)
def test_list_phrases_are_lifecycle_not_create(prompt: str) -> None:
    assert user_message_requests_reminder_lifecycle_command(prompt)
    assert not user_message_explicit_reminder_create(prompt)
    assert not user_message_requests_reminder_create(prompt)


@pytest.mark.parametrize("prompt", _LIST_PHRASES)
def test_list_phrases_route_hearth_when_both_backends_on(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert classify_reminder_backend_route(prompt) == "hearth"
    assert apple_reminder_turn_should_run(prompt) is False


@pytest.mark.parametrize("prompt", _LIFECYCLE_CANCEL + _LIFECYCLE_COMPLETE + _LIFECYCLE_UPDATE)
def test_other_lifecycle_verbs_not_create(prompt: str) -> None:
    assert user_message_requests_reminder_lifecycle_command(prompt)
    assert not user_message_requests_reminder_create(prompt)


@pytest.mark.parametrize("prompt", _APPLE_NAMED_ADD)
def test_apple_named_add_with_lifecycle_words_in_title_is_create(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    assert user_message_explicit_reminder_create(prompt)
    assert not user_message_requests_reminder_lifecycle_command(prompt)
    assert classify_reminder_backend_route(prompt) == "apple"
    assert apple_reminder_turn_should_run(prompt) is True