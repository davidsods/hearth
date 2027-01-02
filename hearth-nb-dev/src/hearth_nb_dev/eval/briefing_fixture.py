"""Run the briefing cron callback against synthetic data and capture delivery."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

from nanobot.bus.delivery import ChannelNotReadyError

from hearth_nb import calendar_read, settings
from hearth_nb.briefing.runtime import BriefingService, nb_briefing_enabled
from hearth_nb.mail import runtime as mail
from hearth_nb.reminders.runtime import Reminder, SQLiteReminderStore
from hearth_nb.store.db import drop_hearth_db_handle, get_hearth_db
from hearth_nb_dev.eval.calendar_fixture import _parse_event


async def run_briefing_fixture(data_dir: Path, chat_id: str, fixture: dict[str, Any]) -> str:
    if not nb_briefing_enabled():
        raise AssertionError("Daily briefing is disabled in the synthetic profile")
    now = datetime.fromisoformat(fixture["now"])
    tz = fixture["timezone"]
    zone = ZoneInfo(tz)
    local = now.astimezone(zone)
    schedule_changes = fixture.get("schedule_changes", [])
    schedule_lifecycle = fixture.get("schedule_lifecycle", False)
    clock = now - timedelta(seconds=1) if schedule_changes or schedule_lifecycle else now
    calendar_backend = calendar_read.FakeCalendarBackend(
        [_parse_event(item, tz=zone) for item in fixture.get("events", [])],
        permission=fixture.get("calendar_permission", "granted"),
    )
    mail_backend = mail.FakeMailBackend(
        tuple(mail.MailMessageRow(**row) for row in fixture.get("mail", [])),
        permission=fixture.get("mail_permission", "granted"),
    )
    google_events = tuple(_parse_event(item, tz=zone) for item in fixture.get("google_events", []))
    google_result = "Synthetic Google Calendar permission denied" if fixture.get("google_denied") else google_events
    google_flag = nullcontext() if schedule_lifecycle else patch(
        "hearth_nb.google.flags.nb_google_connect_enabled",
        return_value=any(key in fixture for key in ("google_events", "google_denied")),
    )
    delivered: list[tuple[str, str]] = []
    attempts = 0

    async def capture(recipient: str, body: str) -> None:
        nonlocal attempts
        attempts += 1
        if attempts == 1 and fixture.get("pre_send_failure"):
            raise ChannelNotReadyError("Synthetic transport was unavailable before sending")
        delivered.append((recipient, body))
        if fixture.get("unconfirmed_delivery"):
            raise RuntimeError("Synthetic transport error after accepting the message")

    db_path = data_dir / "nb" / "hearth.db"
    fixture_settings = settings.get_settings().model_copy(update={"hearth_db": str(db_path)})
    with (
        patch.object(settings, "get_settings", return_value=fixture_settings),
        patch.object(calendar_read, "_TEST_BACKEND", calendar_backend),
        patch.object(mail, "_TEST_BACKEND", mail_backend),
        google_flag,
        patch("hearth_nb.google.api.list_google_calendar_events", return_value=google_result),
        patch("nanobot.cron.service._now_ms", side_effect=lambda: int(clock.timestamp() * 1000)),
    ):
        try:
            db = get_hearth_db(data_dir)
            store = SQLiteReminderStore(db.path)
            for index, row in enumerate(fixture.get("reminders", [])):
                store.upsert(Reminder(
                    store.new_id(), str(index), chat_id if not row.get("other_chat") else "other",
                    row["text"], row["due_at"], tz, "pending", now.isoformat(),
                ))
            with db.lock, db.conn:
                db.conn.executemany(
                    "INSERT INTO important_dates (chat_id, name_key, name, kind, day, tz) VALUES (?,?,?,?,?,?)",
                    [(chat_id if not row.get("other_chat") else "other", row["name"].casefold(),
                      row["name"], row["kind"], row["day"], tz) for row in fixture.get("dates", [])],
                )

            def new_service() -> BriefingService:
                return BriefingService(
                    data_dir, owner_chat_id=int(chat_id), deliver=capture,
                    now_ms=lambda: int(clock.timestamp() * 1000),
                )

            service = new_service()
            await service.start()
            try:
                if schedule_lifecycle:
                    await service._cron._on_timer()
                    assert service.store.get() is None and not delivered
                    refusal = await service.configure(chat_id="43", hour=local.hour, minute=local.minute, tz=tz)
                    assert "Only the Hearth owner" in refusal
                    assert service.store.get() is None and not delivered
                await service.configure(chat_id=chat_id, hour=local.hour, minute=local.minute, tz=tz)
                if schedule_lifecycle:
                    await service.stop()
                    drop_hearth_db_handle(db_path)
                    service = new_service()
                    await service.start()
                    schedule = service.store.get()
                    assert schedule is not None and schedule.enabled and schedule.chat_id == chat_id
                    assert not delivered
                    clock = now
                    await service._cron._on_timer()
                    assert len(delivered) == 1 and delivered[0][0] == chat_id
                elif schedule_changes:
                    clock = now
                    await service._cron._on_timer()
                    assert len(delivered) == 1, "The initial scheduled briefing must deliver"
                    for change in schedule_changes:
                        due_at = datetime.fromisoformat(change["due_at"])
                        new_tz = change["timezone"]
                        new_local = due_at.astimezone(ZoneInfo(new_tz))
                        await service.configure(
                            chat_id=chat_id, hour=new_local.hour, minute=new_local.minute, tz=new_tz,
                        )
                        if change.get("restart"):
                            await service.stop()
                            drop_hearth_db_handle(db_path)
                            service = new_service()
                            await service.start()
                        clock = due_at
                        await service._cron._on_timer()
                        job = service._cron.get_job("hearth-briefing")
                        assert job.state.last_run_at_ms == int(clock.timestamp() * 1000)
                else:
                    await service._cron.run_job("hearth-briefing", force=True)
            finally:
                await service.stop()
            if fixture.get("restart"):
                drop_hearth_db_handle(db_path)
                service = new_service()
                await service.start()
                try:
                    if fixture.get("pre_send_failure"):
                        clock += timedelta(minutes=2)
                        await service._cron._on_timer()
                        if len(delivered) != 1 or attempts != 2:
                            raise AssertionError("Expected the scheduled retry to deliver after restart")
                    await service._cron.run_job("hearth-briefing", force=True)
                    if schedule_lifecycle:
                        schedule = service.store.get()
                        assert schedule is not None and schedule.last_fired_local_date == local.date().isoformat()
                finally:
                    await service.stop()
        finally:
            drop_hearth_db_handle(db_path)
    if len(delivered) != 1 or delivered[0][0] != chat_id:
        raise AssertionError(f"Expected one briefing to the scheduled chat, got {len(delivered)} deliveries")
    return delivered[0][1]
