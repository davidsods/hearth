"""Notebook and Apple Notes inverses on the existing HEA-104 journal."""

from __future__ import annotations

import json
import logging
import sqlite3
from pathlib import Path
from threading import RLock
from uuid import uuid4

from hearth_nb.action_journal import (
    ActionJournalStore,
    JournalRow,
    _utc_now,
    journal_store,
    undo_enabled,
    undo_selected_action,
)
from hearth_nb.calendar_undo import CALENDAR_ACTIONS, undo_calendar
from hearth_nb.file_organize_config import file_organize_undo_enabled

# Apple Notes writes and Undo share an ordering boundary with journal selection.
write_undo_lock = RLock()
_LOG = logging.getLogger(__name__)
_FAILED = "I couldn't verify that I undid the last action."
_NOTE_ACTIONS = {
    "note_save": "removed saved note",
    "note_edit": "restored the prior version of note",
    "note_delete": "restored deleted note",
}
_APPLE_NOTES_WRITE = "apple_notes_write"


def record_note(conn, action: str, after, *, before=None, chat_id: str | None) -> None:
    if not chat_id or not undo_enabled():
        return
    # Share the note's transaction so a retry cannot leave an unjournaled change.
    conn.execute(
        "INSERT INTO action_journal (id, chat_id, action_type, forward_json, inverse_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?)",
        (str(uuid4()), chat_id, action, json.dumps(dict(after)),
         json.dumps(dict(before) if before is not None else None), _utc_now()),
    )


def note_write_chat() -> str | None:
    from hearth_nb.reminders.runtime import get_reminder_turn_context

    ctx = get_reminder_turn_context()
    return ctx.chat_id if ctx and undo_enabled() else None


def record_apple_notes_write(
    chat_id: str, forward: dict, inverse: dict | None, approval_id: str, *, data_dir: Path
) -> None:
    if not chat_id or not undo_enabled():
        return
    try:
        journal_store(data_dir).record(
            chat_id=chat_id,
            action_type=_APPLE_NOTES_WRITE,
            forward=forward,
            inverse=inverse,
            action_id=f"{_APPLE_NOTES_WRITE}:{approval_id}" if approval_id else None,
        )
    except (sqlite3.Error, OSError):
        _LOG.warning("Could not journal Apple Notes write")


def _undo_note(store: ActionJournalStore, row: JournalRow, after: dict, before: dict | None) -> str:
    with store._lock, store._conn:
        conn = store._conn
        conn.execute("BEGIN IMMEDIATE")
        note_id = after["id"]
        current = conn.execute("SELECT * FROM notes WHERE id=?", (note_id,)).fetchone()
        reply = f"Undid: {_NOTE_ACTIONS[row.action_type]} #{note_id}."
        if current is None or dict(current) != after:
            reply = f"Note #{note_id} changed after that action. I left it alone."
        elif before is None:
            conn.execute("DELETE FROM notes WHERE id=?", (note_id,))
        else:
            conn.execute(
                "UPDATE notes SET body=:body, body_norm=:body_norm, status=:status, "
                "updated_at=:updated_at, revision=:revision WHERE id=:id",
                before,
            )
        conn.execute("UPDATE action_journal SET undone_at=? WHERE id=?", (_utc_now(), row.id))
    return reply


def _undo_apple_notes_write(forward: dict, inverse: dict) -> str | None:
    from hearth_nb.tools.apple_notes_write import undo_notes_append

    target = f"Apple Notes {forward['operation']} for {forward['title']!r}"
    restored = undo_notes_append(inverse) if inverse else False
    if restored is None:
        return None
    return f"Undid: {target}." if restored else f"I can't undo the {target} safely."


def undo_with_writes(*, chat_id: str, source_message_id: str | None, data_dir: Path | None) -> str:
    with write_undo_lock:
        store = journal_store(data_dir)
        if source_message_id:
            # Telegram message IDs are local to a chat. Honor old log rows for that chat.
            with store._lock:
                legacy = store._conn.execute(
                    "SELECT reply_text FROM undo_turn_log WHERE source_message_id=? AND chat_id=?",
                    (source_message_id, chat_id),
                ).fetchone()
            if legacy:
                return str(legacy["reply_text"])
            source_message_id = "undo:" + json.dumps([chat_id, source_message_id])
            # Commit the claim before selecting or applying any inverse.
            with store._lock, store._conn:
                claimed = store._conn.execute(
                    "INSERT OR IGNORE INTO undo_turn_log VALUES (?, ?, ?, ?)",
                    (source_message_id, chat_id, _FAILED, _utc_now()),
                ).rowcount
            if not claimed:
                return store.undo_turn_reply(source_message_id) or _FAILED
        row = store.newest_open(
            chat_id, include_organize=file_organize_undo_enabled(), include_other=undo_enabled()
        )
        ours = _NOTE_ACTIONS.keys() | {_APPLE_NOTES_WRITE} | CALENDAR_ACTIONS
        if row is None or row.action_type not in ours:
            reply = undo_selected_action(store, row, data_dir=data_dir)
        else:
            try:
                forward, inverse = json.loads(row.forward_json), json.loads(row.inverse_json)
                if row.action_type in _NOTE_ACTIONS:
                    reply = _undo_note(store, row, forward, inverse)
                elif row.action_type in CALENDAR_ACTIONS:
                    consumed, reply = undo_calendar(row.action_type, forward, inverse, chat_id=chat_id)
                    if consumed:
                        store.mark_undone(row.id)
                elif (reply := _undo_apple_notes_write(forward, inverse)) is not None:
                    store.mark_undone(row.id)
                else:
                    reply = "I couldn't verify the Apple Notes undo."
            except Exception:  # a failed inverse must not look like success
                _LOG.warning("Could not complete undo for %s", row.action_type)
                reply = _FAILED
        if source_message_id:
            with store._lock, store._conn:
                store._conn.execute(
                    "UPDATE undo_turn_log SET reply_text=? WHERE source_message_id=?",
                    (reply, source_message_id),
                )
        return reply
