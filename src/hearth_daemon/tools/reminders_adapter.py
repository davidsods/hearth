"""Reminders — local hearth.db source of truth + optional EventKit mirror."""

from __future__ import annotations

import logging
from dataclasses import replace
from datetime import datetime, timezone

from hearth_daemon.reminders.eventkit_adapter import HearthRemindersBackend, NoopRemindersBackend
from hearth_daemon.reminders.models import Reminder
from hearth_daemon.reminders.parse_time import (
    ParsedDue,
    extract_hour_from_text,
    is_ambiguous_time_phrase,
    parse_iso_datetime,
    parse_with_dateparser,
)
from hearth_daemon.reminders.store import SQLiteReminderStore

logger = logging.getLogger(__name__)

_DEFAULT_TZ = "America/Los_Angeles"


def resolve_user_tz(memory, settings_tz: str | None) -> str:
    if memory is not None:
        pref = memory.get_preference("timezone")
        if pref and pref.value.strip():
            return pref.value.strip()
    if settings_tz and settings_tz.strip():
        return settings_tz.strip()
    return _DEFAULT_TZ


def format_reminder_line(reminder: Reminder, *, tz_name: str) -> str:
    try:
        from zoneinfo import ZoneInfo

        due = datetime.fromisoformat(reminder.due_at_utc.replace("Z", "+00:00"))
        if due.tzinfo is None:
            due = due.replace(tzinfo=timezone.utc)
        local = due.astimezone(ZoneInfo(tz_name))
        when = local.strftime("%a %b %d, %I:%M %p").replace(" 0", " ")
    except Exception:
        when = reminder.due_at_utc
    return f"- {reminder.text} ({when}, id={reminder.id[:8]})"


def format_reminder_list(reminders: list[Reminder], *, tz_name: str) -> str:
    if not reminders:
        return "No open reminders."
    lines = [format_reminder_line(r, tz_name=tz_name) for r in reminders]
    return f"{len(reminders)} reminder(s):\n" + "\n".join(lines)


def resolve_due_time(
    *,
    user_text: str,
    due_iso: str | None,
    tz_name: str,
    reference_utc: datetime | None = None,
) -> ParsedDue | str:
    """Return ParsedDue or a single CLARIFY_* question string."""
    if is_ambiguous_time_phrase(user_text) and not due_iso:
        return "CLARIFY: What date and time should I set for this reminder?"
    if due_iso:
        parsed = parse_iso_datetime(due_iso, tz_name=tz_name)
        if parsed:
            return parsed
    hour = extract_hour_from_text(user_text)
    if hour is not None:
        from hearth_daemon.reminders.parse_time import naive_today_at_hour

        return naive_today_at_hour(hour, tz_name=tz_name, reference_utc=reference_utc)
    fallback = parse_with_dateparser(user_text, tz_name=tz_name, reference_utc=reference_utc)
    if fallback:
        return fallback
    return "CLARIFY: What date and time should I set for this reminder?"


async def create_reminder_record(
    store: SQLiteReminderStore,
    backend: HearthRemindersBackend,
    *,
    chat_id: str,
    source_message_id: str,
    text: str,
    due: ParsedDue,
    tz_name: str,
) -> tuple[Reminder | None, str]:
    existing = store.get_by_source_message(source_message_id)
    if existing is not None:
        return existing, (
            f"Reminder already set: {existing.text} "
            f"(understood {due.display_local})."
        )

    now = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    reminder = Reminder(
        id=store.new_id(),
        source_message_id=source_message_id,
        chat_id=str(chat_id),
        text=text.strip(),
        due_at_utc=due.due_at_utc.replace(microsecond=0).isoformat(),
        tz=tz_name,
        recurrence=None,
        status="pending",
        created_at=now,
    )
    mirror = await backend.create_reminder(
        title=reminder.text,
        due_at_utc=reminder.due_at_utc,
    )
    if mirror.eventkit_id:
        reminder = replace(reminder, eventkit_id=mirror.eventkit_id)
    stored = store.upsert(reminder)
    confirm = f"Reminder set for {due.display_local}: {stored.text}."
    if mirror.user_message:
        confirm += f" {mirror.user_message}"
    elif due.used_fallback_parser:
        confirm += " (Time parsed from your message — confirm that's right.)"
    return stored, confirm


def get_reminder_store(db_path) -> SQLiteReminderStore:
    return SQLiteReminderStore(db_path)


def default_backend() -> HearthRemindersBackend:
    return NoopRemindersBackend()