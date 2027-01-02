"""Exercise native reads against a saved Connections selection and synthetic macOS APIs."""

import asyncio
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hearth_nb.calendar_read import CalendarQuery, format_calendar_reply, list_events_for_query
from hearth_nb.tools.mail_read import MailListRecentTool

DATA = yaml.safe_load(
    (Path(__file__).resolve().parents[2] / "evals/features/hea709-connect-before-read.yaml").read_text()
)["cases"][0]["metadata"]


@pytest.fixture
def connections(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "0")
    monkeypatch.delenv("HEARTH_NB_MAIL_FIXTURE", raising=False)
    monkeypatch.setattr(sys, "platform", "darwin")
    return tmp_path / "connection-scopes.json"


@pytest.mark.parametrize("scopes", ["0", "1"], ids=["unscoped", "scoped"])
def test_calendar_opens_only_while_connected(connections, monkeypatch, scopes):
    saved = connections
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", scopes)
    choice = DATA["calendar_selection"]
    selected = object()
    opened = []
    predicates = []
    store = SimpleNamespace(
        calendarWithIdentifier_={choice["id"]: selected}.get,
        predicateForEventsWithStartDate_endDate_calendars_=lambda s, e, calendars: predicates.append(calendars),
        eventsMatchingPredicate_=lambda predicate: [],
    )

    def allocate():
        opened.append(True)
        return SimpleNamespace(init=lambda: store)

    monkeypatch.setitem(sys.modules, "EventKit", SimpleNamespace(EKEventStore=SimpleNamespace(
        authorizationStatusForEntityType_=lambda entity: 3,
        alloc=allocate,
    )))
    monkeypatch.setitem(sys.modules, "Foundation", SimpleNamespace(
        NSDate=SimpleNamespace(dateWithTimeIntervalSince1970_=float),
    ))
    query = CalendarQuery(
        datetime(2026, 1, 2, tzinfo=timezone.utc),
        datetime(2026, 1, 3, tzinfo=timezone.utc),
        "tomorrow",
        False,
    )

    def ask():
        return format_calendar_reply(query, list_events_for_query(query))

    for invalid in (None, {"calendar": {"id": 12}}):
        if invalid is not None:
            saved.write_text(json.dumps(invalid))
        reply = ask()
        assert not opened
        assert "Choose a Mac calendar in Connections" in reply

    saved.write_text(json.dumps({"calendar": choice}))
    assert "No events on your calendar" in ask()
    assert opened and predicates == [[selected]]

    saved.write_text("{}")
    reply = ask()
    assert len(opened) == 1
    assert "Choose a Mac calendar in Connections" in reply


def test_hea807_whole_calendar_read_requires_current_consent(tmp_path):
    from hearth_nb_dev.eval.connection_scope_fixture import run_connection_scope_fixture

    asyncio.run(run_connection_scope_fixture(tmp_path, {"whole_calendar_read": True}))

def test_apple_mail_launches_only_while_connected_with_scopes_off(connections, monkeypatch):
    saved = connections
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    choice = DATA["connection_scope_eval_fixture"]["selected"]
    requests = []

    def run(args, *, input, **kwargs):
        assert args[0] == "osascript"
        requests.append(json.loads(input))
        return subprocess.CompletedProcess(
            args, 0, '{"messages":[{"message_id":"21","subject":"Synthetic itinerary"}]}', "",
        )

    monkeypatch.setattr(subprocess, "run", run)
    tool = MailListRecentTool()
    for invalid in (None, {"email": {"account": choice["account"], "path": [""]}}):
        if invalid is not None:
            saved.write_text(json.dumps(invalid))
        reply = str(asyncio.run(tool.execute()))
        assert not requests
        assert "Apple Mail" in reply and "Connections" in reply

    saved.write_text(json.dumps({"email": choice}))
    assert "Synthetic itinerary" in str(asyncio.run(tool.execute()))
    assert requests and "scope" not in requests[0]

    saved.unlink()
    reply = str(asyncio.run(tool.execute()))
    assert len(requests) == 1
    assert "Apple Mail" in reply and "Connections" in reply
