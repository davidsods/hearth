"""Turn policy stub bypass for directions (HEA-93)."""

import pytest

from hearth_nb.turn_policy import user_message_requests_stub_capability


def test_directions_not_stub_when_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    assert not user_message_requests_stub_capability("how long to drive to SFO right now?")


def test_directions_flag_gates_calendar_named_destination(monkeypatch: pytest.MonkeyPatch) -> None:
    msg = "how long to drive to the Calendar Café?"
    monkeypatch.delenv("HEARTH_NB_DIRECTIONS_ENABLED", raising=False)
    assert user_message_requests_stub_capability(msg)
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    assert not user_message_requests_stub_capability(msg)


def test_reminder_request_still_stub_with_directions_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    assert user_message_requests_stub_capability("Remind me to find a pharmacy near me")
