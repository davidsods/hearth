"""HEA-648: when one connected calendar can't be read, the reply says which one, and never that the time is free."""

from __future__ import annotations

from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import calendar_read, meeting_prep
from hearth_nb.google import api, oauth_flow
from hearth_nb.google.constants import RECONNECT_MSG

TZ = ZoneInfo("America/Los_Angeles")
START = datetime(2030, 1, 7, tzinfo=TZ)
QUERY = calendar_read.CalendarQuery(START, START + timedelta(days=1), "tomorrow", True)
MAC = calendar_read.CalendarEvent("Clover workshop", START + timedelta(hours=15), START + timedelta(hours=16))
GOOGLE = calendar_read.CalendarEvent("Marble rehearsal", START + timedelta(hours=10), START + timedelta(hours=11))


class BrokenMac:
    def list_events(self, **_):
        return calendar_read.CalendarListResult((), "unavailable", calendar_read._MAC_FAILED)


@pytest.fixture
def setup(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "1")
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", str(TZ))

    def run(mac, google, *, connected=True):
        def read(**_):
            if isinstance(google, Exception):
                raise google
            return google

        monkeypatch.setattr(oauth_flow, "is_google_connected", lambda: connected)
        monkeypatch.setattr(api, "list_google_calendar_events", read)
        monkeypatch.setattr(calendar_read, "_TEST_BACKEND", BrokenMac() if mac is None else calendar_read.FakeCalendarBackend(mac))

    return run


def _ask(**kwargs):
    result = calendar_read.list_events_for_query(QUERY, **kwargs)
    return result, calendar_read.format_calendar_reply(QUERY, result)


@pytest.mark.parametrize("google", [OSError("secret-token"), RECONNECT_MSG])
def test_google_failing_is_named_next_to_the_mac_events(setup, caplog, google):
    setup([MAC], google)
    reply = _ask()[1]
    assert "Clover workshop" in reply and "This is only your Mac calendar, so you may have other events." in reply and "Google" in reply
    assert "secret-token" not in reply + caplog.text


@pytest.mark.parametrize("google", [OSError("x"), RECONNECT_MSG])
def test_an_empty_mac_calendar_is_not_called_free_when_google_failed(setup, google):
    setup([], google)
    result, reply = _ask()
    assert result.permission == "unavailable" and "Google" in reply
    assert "You look free" not in reply and "No events" not in reply


def test_mac_failing_is_named_next_to_the_google_events(setup):
    setup(None, (GOOGLE,))
    reply = _ask()[1]
    assert "Marble rehearsal" in reply and "This is only your Google Calendar, so you may have other events." in reply and "your Mac calendar" in reply


def test_both_failing_names_both(setup):
    setup(None, OSError("x"))
    reply = _ask()[1]
    assert "your Mac calendar" in reply and "your Google Calendar" in reply


@pytest.mark.parametrize("mac", [[], [MAC]])
def test_a_google_account_never_connected_is_not_a_failure(setup, mac):
    setup(mac, RECONNECT_MSG, connected=False)
    result, reply = _ask()
    assert result.permission == "granted" and "Google" not in reply


def test_a_failure_that_signs_the_user_out_is_still_told(setup, monkeypatch):
    setup([MAC], ())
    state = {"connected": True}

    def read(**_):
        state["connected"] = False
        return RECONNECT_MSG

    monkeypatch.setattr(oauth_flow, "is_google_connected", lambda: state["connected"])
    monkeypatch.setattr(api, "list_google_calendar_events", read)
    assert RECONNECT_MSG in _ask()[1]


@pytest.mark.parametrize("google", [OSError("x"), RECONNECT_MSG])
def test_free_time_needs_both_calendars(setup, google):
    setup([MAC], google)
    result = _ask(require_complete=True)[0]
    assert result.permission == "unavailable" and not result.events and "Google" in result.detail


@pytest.mark.parametrize("text", ["prep me for the Clover workshop", "prep me for the Zebra review", "prep me for my next meeting"])
def test_meeting_prep_says_which_calendar_is_missing(setup, tmp_path, text):
    setup([MAC], OSError("x"))
    brief = meeting_prep.build_meeting_prep_brief(text, data_dir=tmp_path, reference_utc=START + timedelta(hours=8))
    assert "only your Mac calendar" in brief and "Google Calendar" in brief
