"""Undo for Hearth's calendar create/move on the HEA-104 journal (HEA-473).

The snapshot is read back from Calendar after each write. Undo acts only while the
live event still matches it, and finds calendars by identifier so a rename is harmless.
"""

from __future__ import annotations

import logging
import sqlite3
from datetime import datetime

from hearth_nb import calendar_write as cw
from hearth_nb import connection_scopes
from hearth_nb.action_journal import journal_store, undo_enabled
from hearth_nb.calendar_event_registry import delete_calendar_event, rekey_calendar_event
from hearth_nb.reminders.runtime import default_user_timezone

_LOG = logging.getLogger(__name__)

CALENDAR_ACTIONS = frozenset({"calendar_create", "calendar_update"})
# Calendar names can be renamed; the identifier is what has to match.
_IGNORED_WHEN_COMPARING = {"calendar"}


def snapshot(event_id: str) -> dict | None:
    """Current event details, or ``None`` when undo is off or they can't be read."""
    if not undo_enabled() or not event_id:
        return None
    try:
        return cw._backend().get_event(event_id)
    except Exception:  # an unreadable snapshot only means "can't undo"
        _LOG.warning("Could not read calendar event for undo", exc_info=True)
        return None


def _rekey_journal(chat_id: str, old_id: str, new_id: str) -> None:
    """Point earlier open calendar actions at an event whose identifier changed."""
    if old_id == new_id:
        return
    store = journal_store()
    with store._lock, store._conn:
        store._conn.execute(
            "UPDATE action_journal SET inverse_json=replace(inverse_json, ?, ?) "
            "WHERE chat_id=? AND undone_at IS NULL AND action_type LIKE 'calendar_%'",
            (f'"event_id": "{old_id}"', f'"event_id": "{new_id}"', chat_id),
        )


def record_write(
    chat_id: str,
    action: str,
    *,
    event_id: str,
    title: str,
    before: dict | None = None,
    old_event_id: str = "",
    approval_id: str = "",
    destination: str | None = None,
) -> None:
    if not chat_id or not undo_enabled():
        return
    after = snapshot(event_id)
    inverse: dict | None = None
    if after is not None and (action == "calendar_create" or before is not None):
        inverse = {"event_id": event_id, "after": after, "before": before}
    forward = {"title": title}
    if destination:
        forward["destination"] = destination
    try:
        if old_event_id:
            _rekey_journal(chat_id, old_event_id, event_id)
        journal_store().record(
            chat_id=chat_id,
            action_type=action,
            forward=forward,
            inverse=inverse,
            action_id=f"{action}:{approval_id}" if approval_id else None,
        )
    except (sqlite3.Error, OSError):
        _LOG.warning("Could not journal calendar write")


def _when(snap: dict) -> str:
    tz = cw._default_tz(default_user_timezone())
    return cw._format_when_range(
        datetime.fromtimestamp(snap["start"], tz), datetime.fromtimestamp(snap["end"], tz)
    )


def _same(current: dict, expected: dict) -> bool:
    keys = (current.keys() | expected.keys()) - _IGNORED_WHEN_COMPARING
    return all(current.get(k) == expected.get(k) for k in keys)


def undo_calendar(action: str, forward: dict, inverse: dict, *, chat_id: str) -> tuple[bool, str]:
    """Return ``(consumed, reply)``; an unconsumed action can be retried."""
    title = str(forward.get("title") or "that event")
    cannot = f"I can't undo the calendar change for {title!r}"
    if not inverse:
        return True, f"{cannot}: I couldn't record its details. Nothing was changed."
    if not cw.nb_calendar_write_enabled():
        return False, "Calendar changes are switched off, so I didn't undo anything."
    backend = cw._backend()
    event_id, after, before = inverse["event_id"], inverse["after"], inverse["before"]
    unreachable = (False, "I couldn't reach Calendar, so nothing was undone.")
    try:
        current = backend.get_event(event_id)
    except Exception:
        _LOG.warning("Calendar undo read failed", exc_info=True)
        return unreachable
    if current is None:
        return True, f"{cannot}: I can't find that event anymore. Nothing was changed."
    if not _same(current, after):
        return True, f"{title!r} was changed after I updated it, so I left it alone."

    if connection_scopes.enabled():
        try:  # Recheck the selected calendar immediately before undo mutates the event.
            current = backend.get_event(event_id)
        except Exception:
            return unreachable
        if current is None:
            return True, f"{cannot}: I can't find that event anymore. Nothing was changed."

    if action == "calendar_create":
        if not backend.delete_event(event_id):
            return unreachable
        delete_calendar_event(event_id)
        return True, f"Undid: removed the calendar event {title!r} on {_when(after)}."

    changed = {k for k in ("title", "start", "end", "location", "notes") if before[k] != after[k]}
    if "location" in changed and before.get("geo"):
        return True, f"{cannot}: I can't restore its map location. Nothing was changed."
    calendar = None
    if before.get("calendar_id") != after.get("calendar_id"):
        calendar = backend.calendar_title(before.get("calendar_id") or "")
        if not calendar:
            return True, f"{cannot}: its earlier calendar is gone. Nothing was changed."
    tz = cw._default_tz(default_user_timezone())
    outcome = backend.update_event(
        event_id,
        cw.CalendarWriteRequest(
            title=before["title"] if "title" in changed else None,
            start=datetime.fromtimestamp(before["start"], tz),
            end=datetime.fromtimestamp(before["end"], tz),
            calendar=calendar,
            location=before["location"] if "location" in changed else None,
            notes=before["notes"] if "notes" in changed else None,
        ),
    )
    if not outcome.ok:
        return False, f"I couldn't undo that: {outcome.message}"
    restored_id = str(outcome.event_id or event_id)
    rekey_calendar_event(
        event_id,
        restored_id,
        title=before["title"],
        start=datetime.fromtimestamp(before["start"], tz),
        end=datetime.fromtimestamp(before["end"], tz),
        calendar=calendar or before.get("calendar"),
        location=before["location"] or None,
        notes=before["notes"] or None,
    )
    _rekey_journal(chat_id, event_id, restored_id)
    return True, f"Undid: moved {before['title']!r} back to {_when(before)}."
