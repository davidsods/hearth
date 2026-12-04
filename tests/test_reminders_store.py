from __future__ import annotations

from pathlib import Path

from hearth_daemon.reminders.models import Reminder
from hearth_daemon.reminders.store import SQLiteReminderStore


def test_upsert_idempotent_by_source_message(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    store = SQLiteReminderStore(db)
    r1 = Reminder(
        id=store.new_id(),
        source_message_id="msg-1",
        chat_id="chat-a",
        text="call mom",
        due_at_utc="2026-12-03T17:00:00+00:00",
        tz="America/Los_Angeles",
        recurrence=None,
        status="pending",
        created_at="2026-12-03T10:00:00+00:00",
    )
    store.upsert(r1)
    r2 = Reminder(
        id=store.new_id(),
        source_message_id="msg-1",
        chat_id="chat-a",
        text="call mom",
        due_at_utc="2026-12-03T18:00:00+00:00",
        tz="America/Los_Angeles",
        recurrence=None,
        status="pending",
        created_at="2026-12-03T10:00:00+00:00",
    )
    store.upsert(r2)
    rows = store.list_for_chat("chat-a")
    assert len(rows) == 1
    assert rows[0].due_at_utc.endswith("18:00:00+00:00")
    store.close()


def test_list_due_and_complete(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    store = SQLiteReminderStore(db)
    rid = store.new_id()
    store.upsert(
        Reminder(
            id=rid,
            source_message_id="m2",
            chat_id="c",
            text="tea",
            due_at_utc="2026-01-01T12:00:00+00:00",
            tz="UTC",
            recurrence=None,
            status="pending",
            created_at="2026-01-01T00:00:00+00:00",
        )
    )
    due = store.list_due("2026-01-01T12:01:00+00:00")
    assert len(due) == 1
    store.complete(rid)
    assert store.list_for_chat("c") == []
    store.close()