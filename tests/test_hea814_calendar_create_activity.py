"""Drive the calendar writer and the native Activity view with the same saves."""

import json
import shutil
import sqlite3
import subprocess
from contextlib import closing
from datetime import datetime, timezone

import pytest
import yaml

from hearth_nb import calendar_write as cw
from hearth_nb.action_journal import journal_store, reset_journal_store_for_tests
from hearth_nb.calendar_event_registry import reset_calendar_event_registry_for_tests
from hearth_nb.calendar_write_idempotency import reset_calendar_write_idempotency_for_tests
from hearth_nb.store.db import drop_hearth_db_handle
from test_hea506_mac_workspace import ROOT, requires_swift, workspace_guards as workspace_guards, workspace_host as workspace_host

FLAG = "HEARTH_NB_CALENDAR_CREATE_ACTIVITY_DESTINATION_ENABLED"


class UnreadableCalendar(cw.FakeCalendarWriteBackend):
    def get_event(self, event_id: str) -> dict | None:
        return None


@pytest.fixture
def saved_calendars(tmp_path, monkeypatch):
    dataset = ROOT / "evals/features/hea814-calendar-create-destination.yaml"
    scenarios = yaml.safe_load(dataset.read_text())["cases"][0]["metadata"]["scenarios"]
    results = []
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    try:
        for scenario in scenarios:
            support = tmp_path / scenario["name"]
            data = support / "data/nb"
            data.mkdir(parents=True)
            db = data / "hearth.db"
            monkeypatch.setenv("HEARTH_DATA_DIR", str(data.parent))
            monkeypatch.setenv("HEARTH_HEARTH_DB", str(db))
            if "flag" in scenario:
                monkeypatch.setenv(FLAG, scenario["flag"])
            else:
                monkeypatch.delenv(FLAG, raising=False)
            backend_type = cw.FakeCalendarWriteBackend if scenario.get("snapshot") else UnreadableCalendar
            backend = backend_type(fail_writes=scenario.get("fail", False))
            cw.set_calendar_write_backend_for_tests(backend)
            request = cw.CalendarWriteRequest(
                datetime(2027, 1, 8, 10, tzinfo=timezone.utc),
                datetime(2027, 1, 8, 11, tzinfo=timezone.utc),
                title="Synthetic event",
                calendar=scenario.get("calendar"),
            )
            reply = cw.execute_create_event(request, chat_id="synthetic-chat", approval_id="synthetic-approval")
            # Open the real journal even if the writer correctly recorded nothing.
            journal_store()
            # Close the writer so the separate macOS process reads a checkpointed journal.
            drop_hearth_db_handle(db)
            results.append((scenario, support, db, reply, backend.events))
        yield results
    finally:
        cw.reset_calendar_write_backend_for_tests()
        reset_calendar_event_registry_for_tests()
        reset_calendar_write_idempotency_for_tests()
        reset_journal_store_for_tests()


def test_saved_calendar_is_reloaded_from_the_action_journal(saved_calendars):
    destinations = {}
    for scenario, _, db, reply, events in saved_calendars:
        with closing(sqlite3.connect(db)) as connection:
            rows = connection.execute(
                "SELECT action_type, forward_json, inverse_json FROM action_journal"
            ).fetchall()
        if scenario.get("fail"):
            assert "couldn't save that event" in reply
            assert not events and not rows
            continue
        assert "Created calendar event 'Synthetic event'" in reply
        assert list(events) == ["evt-1"]
        [(action, forward_json, inverse_json)] = rows
        assert action == "calendar_create"
        forward = json.loads(forward_json)
        assert forward["title"] == "Synthetic event"
        if "destination" in scenario:
            destinations[scenario["name"]] = forward.get("destination")
        else:
            assert "destination" not in forward
        assert bool(json.loads(inverse_json)) == scenario["snapshot"]
    assert destinations == {
        scenario["name"]: scenario["destination"]
        for scenario, *_ in saved_calendars
        if "destination" in scenario
    }


@requires_swift
@pytest.mark.timeout(240)  # Allow the native workspace build from a cold Swift cache.
def test_activity_shows_the_saved_calendar(saved_calendars, workspace_host, tmp_path):
    _, binary, _ = workspace_host
    executable = shutil.copy2(binary, tmp_path / "workspace-check")
    env = {"HOME": str(tmp_path), "CFFIXED_USER_HOME": str(tmp_path),
           "XDG_CONFIG_HOME": str(tmp_path), "PATH": "/usr/bin:/bin"}
    for scenario, support, db, _, _ in saved_calendars:
        # Give the sandboxed Swift process a standalone SQLite file to reopen.
        with closing(sqlite3.connect(db)) as connection:
            connection.execute("PRAGMA journal_mode=DELETE").fetchone()
        fixture = support / "activity.json"
        fixture.write_text(json.dumps({
            "spoken": [scenario["spoken"]],
            "hidden": scenario.get("hidden", []),
        }))
        result = subprocess.run(
            [str(executable), "activity", str(support), str(fixture), "-AppleLocale", "en_US"],
            env=env, capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, f"{scenario['name']}: {result.stderr}"
