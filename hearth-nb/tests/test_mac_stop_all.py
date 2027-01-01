"""HEA-747: a stopped early-meeting check stays paused until explicitly resumed."""

import asyncio
import json
import threading
from datetime import datetime, time, timedelta
from types import SimpleNamespace

import pytest

from hearth_nb import calendar_read, mac_checks
from hearth_nb.store.db import drop_hearth_db_handle, resolve_hearth_db_path


@pytest.mark.asyncio
async def test_stop_all_pauses_due_checks_across_reopen_and_discards_in_flight_result(tmp_path, monkeypatch):
    from hearth_nb.runtime_control import mac_stop_all

    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", "")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_NB_MAC_CHECKS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAC_STOP_ALL_ENABLED", "1")
    settings = SimpleNamespace(data_dir=tmp_path)
    db = resolve_hearth_db_path(tmp_path)
    (tmp_path / "connection-scopes.json").write_text(json.dumps({"calendar": {"id": "test"}}))
    zone = mac_checks.local_zone()
    today = datetime.now(zone).date()
    loop = asyncio.get_running_loop()
    reading = asyncio.Event()
    release = threading.Event()
    reads = []

    class Calendar(calendar_read.FakeCalendarBackend):
        def list_events(self, *, start, end):
            reads.append(start)
            loop.call_soon_threadsafe(reading.set)
            if not release.wait(10):
                raise TimeoutError("calendar read was never released")
            meeting = datetime.combine(start.date(), time(8), zone)
            return calendar_read.FakeCalendarBackend([
                calendar_read.CalendarEvent("Standup", meeting, meeting + timedelta(minutes=15)),
            ]).list_events(start=start, end=end)

    def snapshot():
        return json.loads((tmp_path / mac_checks.SNAPSHOT).read_text())

    calendar_read.set_calendar_backend_for_tests(Calendar([]))
    try:
        store = mac_checks.CheckStore(tmp_path)
        for chat, state in (("reading", "on"), ("due", "on"), ("proposal", "proposed")):
            store.save(mac_checks.Check(chat, state, "00:00", "09:00", "test", "Test", today.isoformat()))
        tick = asyncio.create_task(asyncio.to_thread(mac_checks.tick, settings))
        try:
            await asyncio.wait_for(reading.wait(), 10)
            result = await mac_stop_all(settings)
            assert result.drained_turns == 0
            assert result.mac_checks_paused == 2
        finally:
            release.set()
            await tick

        drop_hearth_db_handle(db)
        (tmp_path / mac_checks.SNAPSHOT).unlink()
        reads_before = len(reads)
        assert reads_before == 1
        await asyncio.to_thread(mac_checks.tick, settings)
        saved = {check.chat: check.state for check in mac_checks.CheckStore(tmp_path).all()}
        assert saved == {"due": "paused", "proposal": "proposed", "reading": "paused"}
        assert {card["chat"]: card["state"] for card in snapshot()["checks"]} == saved
        assert len(reads) == reads_before
        assert snapshot()["updates"] == []

        refused = await mac_checks.handle(settings, {"chat": "due", "action": "approve"})
        assert refused["outcome"] == "unchanged" and '"resume"' in refused["reply"]
        assert mac_checks.CheckStore(tmp_path).get("due").state == "paused"
        assert (await mac_checks.handle(settings, {"chat": "due", "action": "resume"}))["outcome"] == "changed"
        assert {card["chat"]: card["state"] for card in snapshot()["checks"]} == (saved | {"due": "on"})
    finally:
        calendar_read.set_calendar_backend_for_tests(None)
        drop_hearth_db_handle(db)
