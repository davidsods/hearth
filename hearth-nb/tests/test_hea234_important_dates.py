"""HEA-234 coverage without a model, Contacts permission, or Telegram."""

import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock

import pytest

from hearth_nb import app, important_dates as dates
from hearth_nb.contacts.runtime import ContactCard, FakeContactsBackend
from hearth_nb.reminders.runtime import ensure_reminder_delivery, stop_reminder_cron
from hearth_nb.store.db import get_hearth_db


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setenv(dates.FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "America/Los_Angeles")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    return app.load_settings()


def test_user_turn_and_untrusted_text(settings, monkeypatch):
    async def run():
        route = AsyncMock(side_effect=AssertionError("entered normal routing"))
        monkeypatch.setattr(app, "resolve_turn_route", route)
        request = "Mom's birthday is March 3, remind me a week before"
        assert "7 days before" in await app.chat(request, settings=settings, chat_id="42")
        assert "Draft message" in await app.chat("Draft a message for Mom's birthday", settings=settings)
        assert "Gift idea" in await app.chat("Suggest a gift idea for Mom's birthday", settings=settings)
        route.assert_not_awaited()
        with pytest.raises(AssertionError, match="entered normal routing"):
            await app.chat("Summarize the document", model_user_text=request.replace("Mom", "Eve"),
                           settings=settings, chat_id="42")
        monkeypatch.delenv(dates.FLAG)
        with pytest.raises(AssertionError, match="entered normal routing"):
            await app.chat("Eve's birthday is March 3", settings=settings, chat_id="42")
        db = get_hearth_db(settings.data_dir)
        assert [r[0] for r in db.conn.execute("SELECT name FROM important_dates")] == ["Mom"]

    asyncio.run(run())


def _due(settings):
    db = get_hearth_db(settings.data_dir)
    return db.conn.execute("SELECT due_ms FROM important_dates").fetchone()[0]


def test_failed_delivery_retries_then_advances_once(settings):
    async def run():
        now = datetime(2027, 2, 24, 17, tzinfo=timezone.utc)
        now_ms = int(now.timestamp() * 1000)
        await dates.reply("Pat's birthday is March 3, remind me a week before",
                          settings.data_dir, "42", now=now)
        db = get_hearth_db(settings.data_dir)
        original = _due(settings)

        failing = AsyncMock(side_effect=ConnectionError("down"))
        with pytest.raises(RuntimeError, match="delivery failed"):
            await dates.deliver_due(db, now_ms, failing)
        assert _due(settings) == original  # schedule not advanced on failure

        ok = AsyncMock()
        await dates.deliver_due(db, now_ms + 60_000, ok)
        ok.assert_awaited_once_with("42", "Reminder: Pat’s birthday is March 03.")
        advanced = _due(settings)
        assert advanced > original  # advanced only after success

        await dates.deliver_due(db, now_ms + 120_000, ok)
        assert ok.await_count == 1  # delivered once only

    asyncio.run(run())


def test_import_list_and_annual_delivery(settings, monkeypatch):
    async def run():
        monkeypatch.setenv("HEARTH_NB_CONTACTS_ENABLED", "1")
        monkeypatch.setattr(dates, "find_contacts", FakeContactsBackend((
            ContactCard("1", "Riley", birthday="03-03"), ContactCard("2", "Casey"),
        )).find_contacts)
        now = datetime(2027, 2, 24, 17, tzinfo=timezone.utc)
        save = "Remind me a week before Riley's birthday"
        assert "March 03" in await dates.reply(save, settings.data_dir, "42", now=now)
        assert "valid calendar date" in await dates.reply("My friend's anniversary is February 30", settings.data_dir, "42")
        assert "couldn't find" in await dates.reply("Remember Casey's birthday from Contacts", settings.data_dir, "42")
        assert "Riley" in await dates.reply("Whose birthday is coming up?", settings.data_dir, "42", now=now)
        assert "No saved" in await dates.reply("Whose birthday is coming up?", settings.data_dir, "43", now=now)

        send = AsyncMock()
        service = await ensure_reminder_delivery(settings, send)
        try:
            job = service._cron.get_job(dates.JOB_ID)
            service._now_ms = lambda: int(now.timestamp() * 1000)
            await service._on_job(job)
            await dates.reply(save, settings.data_dir, "42", now=now)
            await service._on_job(job)
            send.assert_awaited_once_with("42", "Reminder: Riley’s birthday is March 03.")
            now = datetime(2028, 2, 25, 17, tzinfo=timezone.utc)
            await service._on_job(job)
            assert send.await_count == 2
        finally:
            await stop_reminder_cron()

    asyncio.run(run())
