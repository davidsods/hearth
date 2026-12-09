"""Turn policy stub bypass for directions (HEA-93)."""

import pytest

from hearth_nb.turn_policy import user_message_requests_stub_capability


def test_directions_not_stub_when_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_DIRECTIONS_ENABLED", "1")
    assert not user_message_requests_stub_capability("how long to drive to SFO right now?")
