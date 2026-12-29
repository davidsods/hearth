"""HEA-527: a Mac calendar Hearth can't read never hides the Google events it can."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import calendar_read
from hearth_nb.google import api, oauth_flow

START = datetime(2030, 1, 7, tzinfo=ZoneInfo("America/Los_Angeles"))
QUERY = calendar_read.CalendarQuery(START, START + timedelta(days=1), "tomorrow", False)
EVENT = calendar_read.CalendarEvent("Synthetic dentist", START + timedelta(hours=15), START + timedelta(hours=16))


@pytest.fixture
def read(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")

    monkeypatch.setattr(oauth_flow, "is_google_connected", lambda: True)

    def run(permission, google, **kwargs):
        monkeypatch.setattr(api, "list_google_calendar_events", lambda **_: google)
        monkeypatch.setattr(calendar_read, "_TEST_BACKEND", calendar_read.FakeCalendarBackend([], permission=permission))
        result = calendar_read.list_events_for_query(QUERY, **kwargs)
        return result, calendar_read.format_calendar_reply(QUERY, result)

    return run


def test_denied_mac_calendar_still_shows_google_and_says_what_is_missing(read):
    result, reply = read("denied", (EVENT,))
    assert result.permission == "granted"
    assert "Synthetic dentist" in reply and "This is only your Google Calendar, so you may have other events." in reply


@pytest.mark.parametrize("permission", ["granted", "unavailable"])
def test_no_note_when_the_mac_calendar_is_read_or_absent(read, permission):
    assert read(permission, (EVENT,))[1] == "1 event(s) for tomorrow:\n- 'Synthetic dentist': 3:00 PM – 4:00 PM"


def test_denied_with_nothing_from_google_never_claims_a_free_day(read):
    result, reply = read("denied", ())
    assert result.permission == "denied" and "isn't granted yet" in reply


def test_free_time_still_refuses_an_incomplete_calendar(read):
    # Booking around half a calendar could double-book, so this path must keep the refusal.
    assert read("denied", (EVENT,), require_complete=True)[0].permission == "denied"
