"""Swappable EventKit / Reminders.app bridge (HEA-48)."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Protocol

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class EventKitMirrorResult:
    ok: bool
    eventkit_id: str | None = None
    user_message: str | None = None


class HearthRemindersBackend(Protocol):
    """Interface HEA-51 calendar work can mirror for read-only EventKit MCP."""

    async def create_reminder(
        self, *, title: str, due_at_utc: str, list_name: str = "Hearth"
    ) -> EventKitMirrorResult: ...

    async def complete_reminder(self, eventkit_id: str) -> EventKitMirrorResult: ...


class NoopRemindersBackend:
    """Local DB only; no Reminders.app mirror."""

    async def create_reminder(
        self, *, title: str, due_at_utc: str, list_name: str = "Hearth"
    ) -> EventKitMirrorResult:
        _ = (title, due_at_utc, list_name)
        return EventKitMirrorResult(ok=True)

    async def complete_reminder(self, eventkit_id: str) -> EventKitMirrorResult:
        _ = eventkit_id
        return EventKitMirrorResult(ok=True)


class McpRemindersBackend:
    """Call allow-listed che-ical-mcp tools via an attached MCP runtime (not model-facing)."""

    def __init__(self, *, call_tool) -> None:
        self._call_tool = call_tool

    async def create_reminder(
        self, *, title: str, due_at_utc: str, list_name: str = "Hearth"
    ) -> EventKitMirrorResult:
        try:
            raw = await self._call_tool(
                "create_reminder",
                {"title": title, "due_date": due_at_utc, "list_name": list_name},
            )
        except Exception as exc:
            logger.warning("EventKit create failed: %s", exc)
            return EventKitMirrorResult(
                ok=False,
                user_message=(
                    "Reminder saved in Hearth, but Reminders.app is unavailable "
                    "(grant permission in System Settings when you're ready)."
                ),
            )
        eid = None
        if isinstance(raw, dict):
            eid = str(raw.get("id") or raw.get("reminder_id") or "") or None
        return EventKitMirrorResult(ok=True, eventkit_id=eid)

    async def complete_reminder(self, eventkit_id: str) -> EventKitMirrorResult:
        try:
            await self._call_tool("complete_reminder", {"id": eventkit_id})
        except Exception as exc:
            logger.warning("EventKit complete failed: %s", exc)
            return EventKitMirrorResult(ok=False)
        return EventKitMirrorResult(ok=True)