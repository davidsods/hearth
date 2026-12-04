"""Unit tests for HEA-49 reminder scheduler (fake clock, no real Telegram)."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, time, timedelta, timezone
from typing import Callable, Literal
from zoneinfo import ZoneInfo

import pytest

from hearth_daemon.reminders.scheduler import (
    QuietHours,
    Reminder,
    ReminderScheduler,
    format_reminder_message,
    parse_complete_reply,
    parse_recurrence,
    parse_snooze_reply,
    unsupported_recurrence_message,
    utc_now,
)

ALLOWED_CHAT = "71001"
BLOCKED_CHAT = "99999"


def _reminder(
    *,
    rid: str = "r1",
    chat_id: str = ALLOWED_CHAT,
    due: datetime,
    status: Literal["pending", "fired", "completed", "canceled", "snoozed"] = "pending",
    recurrence: str | None = None,
    snoozed_until: str | None = None,
    fired_at: str | None = None,
    tz: str = "UTC",
) -> Reminder:
    return Reminder(
        id=rid,
        source_message_id=None,
        chat_id=chat_id,
        text="Take the bins out",
        due_at_utc=due.replace(microsecond=0).isoformat(),
        tz=tz,
        recurrence=recurrence,
        status=status,
        created_at=due.isoformat(),
        fired_at=fired_at,
        snoozed_until=snoozed_until,
        eventkit_id=None,
    )


class FakeReminderStore:
    def __init__(self, items: dict[str, Reminder]) -> None:
        self._items = {k: replace(v) for k, v in items.items()}

    def list_due(self, now_utc: datetime) -> list[Reminder]:
        out: list[Reminder] = []
        for r in self._items.values():
            if r.status not in ("pending", "snoozed"):
                continue
            due = (
                datetime.fromisoformat(r.snoozed_until.replace("Z", "+00:00"))
                if r.status == "snoozed" and r.snoozed_until
                else datetime.fromisoformat(r.due_at_utc.replace("Z", "+00:00"))
            )
            if due <= now_utc:
                out.append(r)
        return out

    def list_pending(self) -> list[Reminder]:
        return [
            r
            for r in self._items.values()
            if r.status in ("pending", "snoozed")
        ]

    def mark_fired(self, reminder_id: str, fired_at: str) -> bool:
        r = self._items[reminder_id]
        if r.recurrence:
            if r.fired_at == fired_at:
                return False
            self._items[reminder_id] = replace(r, fired_at=fired_at)
            return True
        if r.status == "fired":
            return False
        self._items[reminder_id] = replace(r, status="fired", fired_at=fired_at)
        return True

    def snooze(self, reminder_id: str, until_utc: str) -> None:
        r = self._items[reminder_id]
        self._items[reminder_id] = replace(
            r, status="snoozed", snoozed_until=until_utc, fired_at=None
        )

    def complete(self, reminder_id: str) -> None:
        r = self._items[reminder_id]
        self._items[reminder_id] = replace(r, status="completed")

    def get(self, reminder_id: str) -> Reminder | None:
        return self._items.get(reminder_id)


class FakeSender:
    def __init__(self) -> None:
        self.messages: list[tuple[str, str]] = []

    async def send(self, chat_id: str, text: str) -> str:
        self.messages.append((chat_id, text))
        return "msg-stub"


class FakeMemory:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def append_message(self, chat_id: str, role: Literal["assistant"], content: str) -> object:
        self.rows.append((chat_id, role, content))
        return object()


class AllowList:
    def __init__(self, allowed: set[str]) -> None:
        self._allowed = allowed

    def is_allowed(self, chat_id: str) -> bool:
        return chat_id in self._allowed


def _scheduler_for(
    store: FakeReminderStore,
    *,
    sender: FakeSender | None = None,
    memory: FakeMemory | None = None,
    quiet: QuietHours | None = None,
    now_fn=utc_now,
) -> ReminderScheduler:
    return ReminderScheduler(
        store=store,
        sender=sender or FakeSender(),
        memory=memory or FakeMemory(),
        allowlist=AllowList({ALLOWED_CHAT}),
        quiet_hours=quiet,
        misfire_grace_seconds=86_400,
        now_fn=now_fn,
    )



def _frozen_clock(at: datetime | None = None) -> tuple[datetime, Callable[[], datetime]]:
    """Fixed instant plus a now_fn that always reports it (does not track wall time)."""
    frozen = at or utc_now()
    return frozen, lambda: frozen


async def _wait_for_messages(sender: FakeSender, count: int, *, timeout: float = 2.0) -> None:
    deadline = asyncio.get_event_loop().time() + timeout
    while len(sender.messages) < count:
        if asyncio.get_event_loop().time() > deadline:
            raise AssertionError(f"Expected {count} messages, got {len(sender.messages)}")
        await asyncio.sleep(0.05)


@pytest.mark.asyncio
async def test_fires_near_due_time() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen + timedelta(seconds=1)
    store = FakeReminderStore({"r1": _reminder(due=due)})
    sender = FakeSender()
    memory = FakeMemory()
    sched = _scheduler_for(store, sender=sender, memory=memory, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1)
    await sched.shutdown()
    assert sender.messages[0][0] == ALLOWED_CHAT
    assert sender.messages[0][1].startswith("Reminder")
    assert "was due" not in sender.messages[0][1]
    assert len(memory.rows) == 1
    assert store.get("r1").status == "fired"


@pytest.mark.asyncio
async def test_rebuild_after_restart_no_duplicate() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen + timedelta(seconds=1)
    store = FakeReminderStore({"r1": _reminder(due=due)})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1)
    await sched.shutdown()
    # Simulate restart before status flushed — mark_fired already ran.
    sched2 = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched2.start()
    await asyncio.sleep(0.2)
    await sched2.shutdown()
    assert len(sender.messages) == 1


@pytest.mark.asyncio
async def test_late_fire_shows_original_due_time() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen - timedelta(hours=2)
    store = FakeReminderStore({"r1": _reminder(due=due)})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1, timeout=0.5)
    body = sender.messages[0][1]
    assert "was due" in body
    assert store.get("r1").status == "fired"


@pytest.mark.asyncio
async def test_overdue_on_start_fires_once() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen - timedelta(minutes=30)
    store = FakeReminderStore({"r1": _reminder(due=due)})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1, timeout=0.5)
    await sched._fire_reminder("r1", expected_misfire=True)
    await sched.shutdown()
    assert len(sender.messages) == 1


@pytest.mark.asyncio
async def test_recurrence_every_monday_at_nine_parses() -> None:
    trig = parse_recurrence("every Monday at 9", "America/New_York")
    assert trig is not None
    assert "9" in repr(trig)


def test_dst_zoneinfo_has_abbreviation() -> None:
    tz = ZoneInfo("America/New_York")
    spring = datetime(2026, 3, 8, 14, 30, tzinfo=timezone.utc).astimezone(tz)
    fall = datetime(2026, 11, 1, 14, 30, tzinfo=timezone.utc).astimezone(tz)
    assert spring.tzname() in {"EDT", "EST"}
    assert fall.tzname() in {"EDT", "EST"}


@pytest.mark.asyncio
async def test_quiet_hours_defers_proactive_send() -> None:
    tz = ZoneInfo("America/Chicago")
    quiet = QuietHours(start=time(22, 0), end=time(7, 0), tz=tz)
    # 2026-06-02 04:00 UTC == 2026-06-01 23:00 CDT, inside 22:00–07:00 quiet hours.
    # Freeze the scheduler clock here so start()/list_due()/quiet-hours checks do
    # not depend on the real wall clock (a June due date is overdue in December).
    due = datetime(2026, 6, 2, 4, 0, tzinfo=timezone.utc)
    store = FakeReminderStore({"r1": _reminder(due=due, tz="America/Chicago")})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, quiet=quiet, now_fn=lambda: due)
    await sched.start()
    await asyncio.sleep(0.25)
    await sched.shutdown()
    assert len(sender.messages) == 0


@pytest.mark.asyncio
async def test_quiet_hours_ignored_flag() -> None:
    tz = ZoneInfo("UTC")
    quiet = QuietHours(start=time(0, 0), end=time(23, 59), tz=tz, ignored=True)
    frozen, now_fn = _frozen_clock()
    due = frozen + timedelta(milliseconds=120)
    store = FakeReminderStore({"r1": _reminder(due=due)})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, quiet=quiet, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1)
    await sched.shutdown()
    assert sender.messages


@pytest.mark.asyncio
async def test_snooze_and_complete_reply() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen - timedelta(minutes=1)
    store = FakeReminderStore(
        {"r1": _reminder(due=due, status="fired", fired_at=due.isoformat())}
    )
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    sched._last_fired_by_chat = {ALLOWED_CHAT: "r1"}
    assert await sched.handle_reply(ALLOWED_CHAT, "snooze 5m") is True
    assert store.get("r1").status == "snoozed"
    store._items["r1"] = replace(store.get("r1"), status="fired")
    sched._last_fired_by_chat[ALLOWED_CHAT] = "r1"
    assert await sched.handle_reply(ALLOWED_CHAT, "done") is True
    assert store.get("r1").status == "completed"
    await sched.shutdown()


def test_parse_complete_and_snooze_helpers() -> None:
    assert parse_complete_reply("DONE") is True
    assert parse_snooze_reply("snooze 15m") == timedelta(minutes=15)
    assert unsupported_recurrence_message("every full moon")


@pytest.mark.asyncio
async def test_unsupported_recurrence_refusal_message() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen + timedelta(milliseconds=100)
    store = FakeReminderStore(
        {"r1": _reminder(due=due, recurrence="every full moon")}
    )
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1)
    await sched.shutdown()
    assert "can't schedule" in sender.messages[0][1].lower()


@pytest.mark.asyncio
async def test_never_sends_to_blocked_chat() -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen + timedelta(milliseconds=100)
    store = FakeReminderStore({"r1": _reminder(due=due, chat_id=BLOCKED_CHAT)})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    await asyncio.sleep(0.25)
    await sched.shutdown()
    assert sender.messages == []


def test_late_message_format() -> None:
    due = datetime(2026, 1, 15, 9, 0, tzinfo=timezone.utc)
    msg = format_reminder_message(_reminder(due=due), late=True)
    assert "was due" in msg


@pytest.mark.parametrize("jitter_ms", [50, 75, 100, 125, 150])
@pytest.mark.asyncio
async def test_randomized_due_jitter_fires_once(jitter_ms: int) -> None:
    frozen, now_fn = _frozen_clock()
    due = frozen + timedelta(seconds=1, milliseconds=jitter_ms)
    store = FakeReminderStore({f"r-{jitter_ms}": _reminder(due=due, rid=f"r-{jitter_ms}")})
    sender = FakeSender()
    sched = _scheduler_for(store, sender=sender, now_fn=now_fn)
    await sched.start()
    await _wait_for_messages(sender, 1)
    await sched.shutdown()
    assert len(sender.messages) == 1