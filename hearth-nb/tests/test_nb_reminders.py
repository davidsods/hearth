"""Hermetic reminder cron tests (HEA-146)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.reminders.runtime import (
    ParsedDue,
    Reminder,
    ReminderService,
    nb_reminders_enabled,
    reset_reminder_service_for_tests,
    resolve_due_time,
)
from hearth_nb.reminders.runtime import SQLiteReminderStore


@pytest.fixture(autouse=True)
def _reset_service() -> None:
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


def test_duplicate_source_message_id(tmp_path: Path) -> None:
    store = SQLiteReminderStore(tmp_path / "r.db")
    now = datetime.now(timezone.utc)
    due = ParsedDue(due_at_utc=now + timedelta(hours=1), display_local="x")
    first = Reminder(
        id=store.new_id(),
        source_message_id="m1",
        chat_id="1",
        text="a",
        due_at_utc=due.due_at_utc.isoformat(),
        tz="UTC",
        status="pending",
        created_at=now.isoformat(),
    )
    store.upsert(first)
    store.upsert(
        Reminder(
            id=store.new_id(),
            source_message_id="m1",
            chat_id="1",
            text="b",
            due_at_utc=due.due_at_utc.isoformat(),
            tz="UTC",
            status="pending",
            created_at=now.isoformat(),
        )
    )
    assert store.get_by_source_message("m1") is not None


def test_fires_once_after_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_test_fires_once_after_restart(tmp_path, monkeypatch))


async def _test_fires_once_after_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
    clock = {"t": base}

    monkeypatch.setattr(time, "time", lambda: clock["t"].timestamp())
    import nanobot.cron.service as cron_mod

    monkeypatch.setattr(cron_mod, "_now_ms", lambda: int(clock["t"].timestamp() * 1000))
    sent: list[str] = []

    async def deliver(_c: str, body: str) -> None:
        sent.append(body)

    svc = ReminderService(
        tmp_path,
        deliver=deliver,
        now_ms=lambda: int(clock["t"].timestamp() * 1000),
    )
    await svc.start()
    due = resolve_due_time(
        user_text="at 5",
        due_iso=(base + timedelta(minutes=2)).isoformat(),
        tz_name="UTC",
        reference_utc=base,
    )
    assert isinstance(due, ParsedDue)
    await svc.create(chat_id="9", source_message_id="s1", text="stretch", due=due, tz="UTC")
    jobs = [j for j in svc._cron.list_jobs(include_disabled=True) if j.id.startswith("hearth-rem-")]
    assert len(jobs) == 1
    clock["t"] = base + timedelta(minutes=2)
    await svc._cron.run_job(jobs[0].id, force=True)
    assert len(sent) == 1
    await svc.stop()

    sent.clear()
    svc2 = ReminderService(
        tmp_path, deliver=deliver, now_ms=lambda: int(clock["t"].timestamp() * 1000)
    )
    await svc2.start()
    for j in svc2._cron.list_jobs(include_disabled=True):
        await svc2._cron.run_job(j.id, force=True)
    assert sent == []
    await svc2.stop()


def test_cancel(tmp_path: Path) -> None:
    asyncio.run(_test_cancel(tmp_path))


async def _test_cancel(tmp_path: Path) -> None:
    svc = ReminderService(tmp_path)
    await svc.start()
    due = ParsedDue(due_at_utc=datetime(2026, 6, 1, 9, 0, tzinfo=timezone.utc), display_local="x")
    await svc.create(chat_id="1", source_message_id="x", text="mom", due=due, tz="UTC")
    row = svc.store.find_match("1", "mom")
    assert row is not None
    svc.unschedule(row.id)
    svc.store.set_status(row.id, "canceled")
    assert svc.store.list_for_chat("1") == []
    await svc.stop()


def test_add_reminder_tool_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_test_add_reminder_tool_idempotent(tmp_path, monkeypatch))


async def _test_add_reminder_tool_idempotent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    from hearth_nb.reminders.runtime import ReminderTurnContext, set_reminder_turn_context
    from hearth_nb.tools.reminders import reminder_tools

    add = next(t for t in reminder_tools() if t.name == "add_reminder")
    due = (datetime(2026, 7, 1, 9, 0, tzinfo=timezone.utc)).isoformat()
    set_reminder_turn_context(
        ReminderTurnContext(chat_id="1", user_turn_text="remind me", source_message_id="dup-1")
    )
    first = await add.execute(title="mom", due_iso=due)
    second = await add.execute(title="mom", due_iso=due)
    assert "already set" in str(second)
    assert not first.is_error


def test_routing_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "true")
    assert nb_reminders_enabled()
    from hearth_nb.intent_router import TurnIntent, classify_turn_intent

    assert classify_turn_intent("Remind me at 5") == TurnIntent.REMINDER