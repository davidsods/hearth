"""Reminders adapter — EventKit-oriented interface; macOS-only for real data."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from hearth_daemon.tools.platform import is_macos

logger = logging.getLogger(__name__)

_REMINDER_STUB_LOG: list[dict[str, Any]] = []


def reset_reminder_stub_log() -> None:
    _REMINDER_STUB_LOG.clear()


def reminder_stub_log() -> list[dict[str, Any]]:
    return list(_REMINDER_STUB_LOG)


@dataclass(frozen=True)
class ReminderItem:
    title: str
    due: str | None
    list_name: str


def list_open_reminders(*, limit: int = 15) -> list[ReminderItem]:
    """List incomplete reminders. Stub off-mac; on Mac documents Reminders permission."""
    limit = max(1, min(limit, 50))
    if not is_macos():
        return [
            ReminderItem(
                title="[stub] Buy milk",
                due=None,
                list_name="hearth-stub",
            )
        ]
    logger.info("reminders list stub limit=%s", limit)
    return [
        ReminderItem(
            title="[stub] Enable Reminders in Hearth.app",
            due=None,
            list_name="Hearth",
        )
    ]


def format_reminders(items: list[ReminderItem]) -> str:
    if not items:
        return "No open reminders."
    lines = [
        f"- [{r.list_name}] {r.title}" + (f" (due {r.due})" if r.due else "")
        for r in items
    ]
    return f"{len(items)} reminder(s):\n" + "\n".join(lines)


def create_reminder_stub(
    title: str,
    *,
    due_iso: str | None = None,
    list_name: str = "Hearth",
) -> str:
    """
    Create a reminder locally. M3 records intent in stub log; EventKit write lands with Mac app.

    Creating a personal reminder does not use the outbound approval gate.
    """
    title = title.strip()
    if not title:
        raise ValueError("Reminder title is required")
    record = {"title": title, "due_iso": due_iso, "list_name": list_name}
    _REMINDER_STUB_LOG.append(record)
    logger.info("Reminder stub create %r list=%s", title, list_name)
    on_mac = "macOS EventKit write pending Hearth.app entitlements." if is_macos() else "Run on Mac for Reminders.app integration."
    due_part = f" due {due_iso}" if due_iso else ""
    return f"Created reminder {title!r} in list {list_name!r}{due_part} [stub]. {on_mac}"