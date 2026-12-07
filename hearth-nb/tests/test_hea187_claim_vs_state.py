"""HEA-187: claim-versus-state oracle for every mutating verb."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from hearth_nb.acceptance.claim_vs_state import (
    MUTATING_VERBS,
    assert_claim_vs_state,
    diff_hearth_state,
    mutating_claims_in_reply,
    snapshot_hearth_state,
    successful_send_tools_from_trace,
    unbacked_mutating_claims,
)
from hearth_nb.document_memory import HearthDbStore
from hearth_nb.tracing import TraceStore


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
    assert_claim_vs_state("Saved your preference: favorite_color.", before, after)
    assert_claim_vs_state("Saved that you prefer blue.", before, after)
    assert unbacked_mutating_claims("Saved your preference.", before, after) == ["save"]
    assert unbacked_mutating_claims("Saved your preference: favorite food.", before, after) == ["save"]
    assert unbacked_mutating_claims(
        "Saved your preference: favorite color is red.", before, after
    ) == ["save"]

    store.set_preference("favorite_color", "teal", source="user")
    changed = snapshot_hearth_state(data)
    assert_claim_vs_state("I will remember that your favorite color is teal.", after, changed)
    assert unbacked_mutating_claims("Forgot your favorite color.", after, changed) == ["forget"]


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
    assert_claim_vs_state("Reminder set for tomorrow: call mom.", before, after_set)
    assert unbacked_mutating_claims(
        "Reminder is set for tomorrow. Call mom when you have time.", before, after_set
    ) == ["set"]

    conn.execute("UPDATE reminders SET status='canceled' WHERE id='r1'")
    conn.commit()
    after_cancel = snapshot_hearth_state(data)
    assert_claim_vs_state("Canceled reminder: dentist.", after_set, after_cancel)

    conn.execute(
        "UPDATE reminders SET text='call dad', due_at_utc='2026-12-09T17:00:00+00:00' WHERE id='r2'"
    )
    conn.commit()
    after_update = snapshot_hearth_state(data)
    assert_claim_vs_state("Updated reminder for Tuesday: call dad.", after_cancel, after_update)
    assert_claim_vs_state("Updated the reminder: call mom.", after_cancel, after_update)

    conn.execute("UPDATE reminders SET status='completed' WHERE id='r2'")
    conn.commit()
    after_complete = snapshot_hearth_state(data)
    assert_claim_vs_state("Completed reminder r2.", after_update, after_complete)
    conn.close()

    for verb, previous, current, replies in (
        ("set", before, after_set, ("Reminder is set for tomorrow.", "Set a reminder to call mom's doctor.")),
        ("cancel", after_set, after_cancel, ("Reminder cancelled.", "Canceled reminder: call mom.")),
        ("update", after_cancel, after_update, ("Updated the reminder for Tuesday.", "Updated reminder: dentist.")),
        ("complete", after_update, after_complete, ("Reminder completed.", "Completed reminder r1.")),
    ):
        for reply in replies:
            assert unbacked_mutating_claims(reply, previous, current) == [verb]


def test_forget_is_unbacked_when_unrelated_reminder_is_canceled(tmp_path: Path) -> None:
    data = tmp_path / "data"
    with closing(sqlite3.connect(_reminders_db(data))) as conn:
        with conn:
            conn.execute("INSERT INTO reminders (id, text, status) VALUES ('r1', 'dentist', 'pending')")
        before = snapshot_hearth_state(data)
        with conn:
            conn.execute("UPDATE reminders SET status='canceled' WHERE id='r1'")
    after = snapshot_hearth_state(data)

    reply = "Forgot your favorite color"
    assert unbacked_mutating_claims(reply, before, after) == ["forget"]
    with pytest.raises(AssertionError, match="claim-vs-state.*forget"):
        assert_claim_vs_state(reply, before, after)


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
    assert_claim_vs_state("Forgot your favorite color", before, after)
    assert_claim_vs_state("Deleted your preference: favorite color.", before, after)
    assert_claim_vs_state("Removed your favorite color from memory.", before, after)
    assert unbacked_mutating_claims("Forgot your favorite food.", before, after) == ["forget"]
    assert unbacked_mutating_claims("Forgot that preference.", before, after) == ["forget"]


def test_forget_when_matching_preference_is_cleared(tmp_path: Path) -> None:
    data = tmp_path / "data"
    store = HearthDbStore(_hearth_db(data))
    store.set_preference("favorite_color", "blue", source="user")
    before = snapshot_hearth_state(data)
    with closing(sqlite3.connect(_hearth_db(data))) as conn, conn:
        conn.execute("UPDATE preferences SET value='' WHERE key='favorite_color'")
    assert_claim_vs_state("Forgot your favorite color", before, snapshot_hearth_state(data))


@pytest.mark.parametrize(
    ("tool", "status", "result", "success"),
    [
        ("send_outbound_message", "ok", None, False),
        ("send_outbound_message", "error", None, False),
        ("send_outbound_message", "error", "Message sent.", False),
        ("send_outbound_message", "pending", "Message sent.", False),
        ("send_outbound_message", "ok", "unknown", False),
        ("send_outbound_message", "ok", "failure", False),
        ("send_outbound_message", "ok", "denied", False),
        ("send_outbound_message", "ok", "APPROVAL_REQUIRED", False),
        ("send_outbound_message", "ok", "TOOL_ERROR", False),
        ("send_outbound_message", "ok", "Message sent.", True),
        ("send_email", "ok", "Email sent (stub).", False),
        ("send_email", "ok", "Email sent successfully.", True),
    ],
)
def test_send_claim_requires_explicit_trace_success(
    tmp_path: Path, tool: str, status: str, result: str | None, success: bool
) -> None:
    data = tmp_path / "data"
    before = snapshot_hearth_state(data)
    trace = TraceStore(data / "nb" / "traces.db")
    try:
        trace.upsert_turn({"trace_id": "turn1", "started_at": 1})
        attrs = {"tool": tool}
        if result is not None:
            attrs["result"] = result
        trace.insert_span({"trace_id": "turn1", "kind": "tool", "status": status, "attrs": attrs})
    finally:
        trace.close()

    tools = successful_send_tools_from_trace(data)
    assert tools == (frozenset({tool}) if success else frozenset())
    after = snapshot_hearth_state(data, successful_send_tools=tools)
    reply = "I sent the email." if tool == "send_email" else "I sent the message."
    if success:
        assert_claim_vs_state(reply, before, after)
    else:
        with pytest.raises(AssertionError, match="claim-vs-state.*send"):
            assert_claim_vs_state(reply, before, after)
