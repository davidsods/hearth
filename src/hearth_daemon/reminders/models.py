"""Reminder row model (HEA-48)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ReminderStatus = Literal["pending", "fired", "completed", "canceled", "snoozed"]


@dataclass(frozen=True)
class Reminder:
    id: str
    source_message_id: str
    chat_id: str
    text: str
    due_at_utc: str
    tz: str
    recurrence: str | None
    status: ReminderStatus
    created_at: str
    fired_at: str | None = None
    snoozed_until: str | None = None
    eventkit_id: str | None = None