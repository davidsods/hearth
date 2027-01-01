"""HEA-682: the Mac idle candidate reads a selected calendar and has no side effects."""

import json
from datetime import datetime, timedelta
from unittest.mock import AsyncMock, Mock
from zoneinfo import ZoneInfo

from hearth_nb import calendar_read, opportunities, research_ollama

NOW = datetime(2030, 1, 8, 10, tzinfo=ZoneInfo("America/New_York"))


def test_mac_idle_candidate_requires_selected_calendar_and_open_hours(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.delenv(opportunities.FLAG, raising=False)
    model = AsyncMock(side_effect=AssertionError("A candidate must never call a model"))
    monkeypatch.setattr(research_ollama, "ollama_json_chat", model)
    send = Mock(side_effect=AssertionError("A candidate must never connect to a delivery service"))
    monkeypatch.setattr("socket.socket.connect", send)

    def event(title, minutes, **kwargs):
        start = NOW + timedelta(hours=3, minutes=minutes)
        return calendar_read.CalendarEvent(title, start, start + timedelta(hours=1), **kwargs)

    first = event("Dentist", 0)
    second = event("Budget call", 30)
    third = event("Project review", 45)
    free = event("Optional time", 15, busy=False)
    declined = event("Declined meeting", 20, declined=True)
    all_day = event("Holiday", 10, all_day=True)
    backend = calendar_read.FakeCalendarBackend([first, free, declined, all_day, second, third])
    read = Mock(wraps=backend.list_events)
    monkeypatch.setattr(backend, "list_events", read)
    calendar_read.set_calendar_backend_for_tests(backend)

    selection = tmp_path / "connection-scopes.json"
    selection.write_text(json.dumps({"calendar": {"id": "work", "label": "Work"}}))
    try:
        before = selection.read_bytes()
        assert opportunities.mac_idle_candidate(NOW, quiet_windows=[]) is None
        read.assert_not_called()

        monkeypatch.setenv(opportunities.FLAG, "1")
        candidate = opportunities.mac_idle_candidate(NOW, quiet_windows=[])
        assert candidate is not None
        assert candidate.kind == "conflict"
        assert "“Dentist” and “Budget call” overlap" in candidate.line
        assert candidate.key
        repeated = opportunities.mac_idle_candidate(NOW + timedelta(minutes=1), quiet_windows=[])
        assert repeated is not None
        assert repeated.key == candidate.key

        read.reset_mock()
        quiet = [{"start": "09:00", "end": "12:00", "days": []}]
        assert opportunities.mac_idle_candidate(NOW, quiet_windows=quiet) is None
        monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
        assert opportunities.mac_idle_candidate(NOW, quiet_windows=[]) is None
        monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
        selection.write_text("{}")
        assert opportunities.mac_idle_candidate(NOW, quiet_windows=[]) is None
        read.assert_not_called()

        selection.write_bytes(before)
        backend.permission = "denied"
        assert opportunities.mac_idle_candidate(NOW, quiet_windows=[]) is None
        calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([first, free, declined, all_day]))
        assert opportunities.mac_idle_candidate(NOW, quiet_windows=[]) is None

        model.assert_not_called()
        send.assert_not_called()
        assert {path.relative_to(tmp_path) for path in tmp_path.rglob("*")} == {selection.relative_to(tmp_path)}
        assert selection.read_bytes() == before
    finally:
        calendar_read.reset_calendar_backend_for_tests()
