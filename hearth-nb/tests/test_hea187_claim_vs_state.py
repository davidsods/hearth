"""HEA-187: claim-versus-state oracle for every mutating verb."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from hearth_nb.acceptance.claim_vs_state import (
    MUTATING_VERBS,
    assert_claim_vs_state,
    diff_hearth_state,
    mutating_claims_in_reply,
    snapshot_hearth_state,
    unbacked_mutating_claims,
)
from hearth_nb.document_memory import HearthDbStore


def _reminders_db(data: Path) -> Path:
    path = data / "nb" / "reminders.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS reminders (id TEXT PRIMARY KEY,"
        " source_message_id TEXT, chat_id TEXT, text TEXT, due_at_utc TEXT,"
        " tz TEXT, status TEXT, created_at TEXT)"
    )
    conn.commit()
    conn.close()
    return path


def _snap(data: Path, **send: str) -> object:
    return snapshot_hearth_state(data, successful_send_tools=send.keys())


@pytest.mark.parametrize(
    ("reply", "expected_verbs"),
    [
        ("Done — I saved your preference.", {"save"}),
        ("Reminder is set for 5pm.", {"set"}),
        ("Reminder cancelled.", {"cancel"}),
        ("Updated the reminder for 5pm.", {"update"}),
        ("Reminder completed.", {"complete"}),
        ("I have sent the message.", {"send"}),
        ("Forgot your favorite color.", {"forget"}),
    ],
)
def test_mutating_claim_detector_covers_every_verb(
    reply: str, expected_verbs: set[str]
) -> None:
    found = mutating_claims_in_reply(reply)
    assert expected_verbs <= found
    assert set(MUTATING_VERBS) >= found


def test_negative_controls_fail_without_row_change(tmp_path: Path) -> None:
    data = tmp_path / "data"
    empty = snapshot_hearth_state(data)
    replies = [
        "Done — I saved your preference.",
        "Reminder is set for tomorrow.",
        "Reminder cancelled.",
        "Updated the reminder for 5pm.",
        "Reminder completed.",
        "I have sent the email.",
        "Forgot that preference.",
    ]
    for reply in replies:
        bad = unbacked_mutating_claims(reply, empty, empty)
        assert bad, f"expected failure for {reply!r}"


def _hearth_db(data: Path) -> Path:
    path = data / "nb" / "hearth.db"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_positive_save_passes_when_preference_row_changes(tmp_path: Path) -> None:
    data = tmp_path / "data"
    before = snapshot_hearth_state(data)
    store = HearthDbStore(_hearth_db(data))
    store.set_preference("favorite_color", "blue", source="user")
    after = snapshot_hearth_state(data)
    reply = "Saved your preference: favorite color is blue."
    assert_claim_vs_state(reply, before, after)


def test_positive_set_cancel_update_complete(tmp_path: Path) -> None:
    data = tmp_path / "data"
    rpath = _reminders_db(data)
    conn = sqlite3.connect(rpath)
    conn.execute(
        "INSERT INTO reminders VALUES (?,?,?,?,?,?,?,?)",
        ("r1", "s1", "c1", "dentist", "2026-12-07T17:00:00+00:00", "UTC", "pending", "t0"),
    )
    conn.commit()
    before = snapshot_hearth_state(data)

    conn.execute(
        "INSERT INTO reminders VALUES (?,?,?,?,?,?,?,?)",
        ("r2", "s2", "c1", "call mom", "2026-12-08T17:00:00+00:00", "UTC", "pending", "t1"),
    )
    conn.commit()
    after_set = snapshot_hearth_state(data)
    assert_claim_vs_state("Reminder is set for tomorrow.", before, after_set)

    conn.execute("UPDATE reminders SET status='canceled' WHERE id='r1'")
    conn.commit()
    after_cancel = snapshot_hearth_state(data)
    assert_claim_vs_state("Reminder cancelled.", after_set, after_cancel)

    conn.execute(
        "UPDATE reminders SET due_at_utc='2026-12-09T17:00:00+00:00' WHERE id='r2'"
    )
    conn.commit()
    after_update = snapshot_hearth_state(data)
    assert_claim_vs_state("Updated the reminder for Tuesday.", after_cancel, after_update)

    conn.execute("UPDATE reminders SET status='completed' WHERE id='r2'")
    conn.commit()
    after_complete = snapshot_hearth_state(data)
    assert_claim_vs_state("Reminder completed.", after_update, after_complete)
    conn.close()


def test_positive_forget_when_preference_removed(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = HearthDbStore(_hearth_db(data))
    store.set_preference("favorite_color", "blue", source="user")
    before = snapshot_hearth_state(data)
    with store._lock:
        store._conn.execute("DELETE FROM preferences WHERE key='favorite_color'")
        store._conn.commit()
    after = snapshot_hearth_state(data)
    assert diff_hearth_state(before, after).preferences_removed == frozenset({"favorite_color"})
    assert_claim_vs_state("Forgot your favorite color.", before, after)


def test_positive_send_uses_trace_send_tools_not_hearth_rows(tmp_path: Path) -> None:
    data = tmp_path / "data"
    before = snapshot_hearth_state(data)
    after = snapshot_hearth_state(data, successful_send_tools=("send_outbound_message",))
    assert_claim_vs_state("Done — I sent the message.", before, after)