"""Synthetic follow-through turns and reminder delivery on a simulated clock."""

import asyncio
from dataclasses import replace
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nanobot.cron import service as cron
from nanobot.providers.base import LLMResponse
from telegram.error import TelegramError, TimedOut

from hearth_nb import app, follow_through
from hearth_nb.reminders import runtime
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.turn_policy import TurnRoute
from hearth_nb.web_turn_reply import _NOT_GROUNDED_REPLY


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    monkeypatch.setenv(follow_through.FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_THREAD_HISTORY_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "UTC")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr("hearth_nb.intent_router.resolve_turn_route", AsyncMock(return_value=TurnRoute()))
    return app.HearthSettings(
        "http://localhost:11434", "fake", 4096, "", "5m", False, None, tmp_path,
        telegram_allowed_chat_ids=(17,),
    )


def test_create_list_close_and_sender_isolation(settings):
    asyncio.run(_create_list_close_and_sender_isolation(settings))


async def _create_list_close_and_sender_isolation(settings):
    settings = replace(settings, thread_history_enabled=True)

    async def turn(text, source=None, chat="17", sender="101"):
        return await app.chat(
            text, settings=settings, chat_id=chat, user_id=sender,
            source_message_id=source, trace_channel="telegram",
        )

    await runtime.ensure_reminder_delivery(settings, AsyncMock())
    try:
        assert await turn("What's still open?") == "You have no open items."
        add = "Remind me to follow up on the lease"
        assert await turn(add, "1") == "Kept open: Item 1 — the lease."
        assert await turn("What's still open?", chat="18") == "You have no open items."
        assert await turn("What's still open?", sender="102") == "You have no open items."
        for request in (
            "Snooze item 1 for 5 minutes", "Remind me about item 1 in 1 minute",
            "Close item 1", "Close item the lease",
        ):
            assert "couldn't find" in await turn(request, sender="102")
        assert follow_through._scheduler.cron.list_jobs() == []
        assert await turn("What’s still open?") == "Open items\nItem 1 — the lease"
        assert await turn(add, "1", sender="102") == "Kept open: Item 2 — the lease."
        assert "already processed" in await turn(add, "1")
        assert await turn("Close item 1", "2") == "Closed Item 1 — the lease."
        assert await turn("What's still open?") == "You have no open items."
        assert await turn("What's still open?", sender="102") == "Open items\nItem 2 — the lease"
        assert ThreadHistory(settings.data_dir / "nb", "17", settings.ollama_num_ctx).messages(4096) == []
    finally:
        await runtime.stop_reminder_cron()


def test_missing_sender_fails_closed(settings, monkeypatch):
    async def verify():
        monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", AsyncMock(
            return_value=LLMResponse(content="I don't know."),
        ))

        async def turn(text, sender=None):
            return await app.chat(text, settings=settings, chat_id="17", user_id=sender)

        for text in (
            "What's still open?", "Track an open item: check the lease", "Close item 1",
            "Snooze item 1 for 5 minutes", "Remind me about item 1 in 1 minute",
        ):
            assert "know who's asking" in await turn(text)
        assert "I don't know" in await turn("When does the greenhouse close?")
        db = runtime.get_hearth_db(settings.data_dir)
        with db.lock:
            assert not db.conn.execute("SELECT name FROM sqlite_master WHERE name LIKE 'follow_through%'").fetchall()
        assert await turn("What's still open?", "101") == "You have no open items."

    asyncio.run(verify())


def test_pre_review_chat_only_rows_are_inaccessible(settings):
    async def verify():
        db = runtime.get_hearth_db(settings.data_dir)
        with db.lock, db.conn as conn:
            conn.executescript("""
                CREATE TABLE follow_through (
                    id INTEGER PRIMARY KEY, chat TEXT NOT NULL, title TEXT NOT NULL,
                    title_key TEXT NOT NULL, closed INTEGER NOT NULL DEFAULT 0,
                    snoozed_until INTEGER, remind_at INTEGER, UNIQUE(chat, title_key)
                );
                INSERT INTO follow_through (chat, title, title_key, remind_at)
                    VALUES ('17', 'old lease', 'old lease', 1);
                CREATE TABLE follow_through_turns (
                    chat TEXT NOT NULL, source TEXT NOT NULL, PRIMARY KEY(chat, source)
                );
                INSERT INTO follow_through_turns VALUES ('17', '1');
            """)
        delivery = AsyncMock()
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivery)
        try:
            opts = dict(settings=settings, chat_id="17", user_id="101")
            assert await app.chat("What's still open?", **opts) == "You have no open items."
            assert "Kept open" in await app.chat(
                "Track an open item: old lease", source_message_id="1", **opts,
            )
            assert follow_through._scheduler.cron.list_jobs() == []
            delivery.assert_not_awaited()
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_captures_an_unanswered_question_and_a_deferred_promise(settings, monkeypatch):
    asyncio.run(_captures_an_unanswered_question_and_a_deferred_promise(settings, monkeypatch))


async def _captures_an_unanswered_question_and_a_deferred_promise(settings, monkeypatch):
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", AsyncMock(side_effect=[
        LLMResponse(content="I couldn't verify the greenhouse's closing time yet."),
        LLMResponse(content="The next shuttle arrives at noon."),
    ]))

    async def turn(text, sender="101"):
        return await app.chat(text, settings=settings, chat_id="17", user_id=sender)

    assert "couldn't verify" in await turn("When does the greenhouse close?")
    assert "noon" in await turn("When does the next shuttle arrive?")
    assert "Kept open" in await turn("I'll check the flight prices later")
    listing = await turn("Show my follow-ups")
    assert "When does the greenhouse close" in listing
    assert "check the flight prices" in listing
    assert "shuttle" not in listing
    assert await turn("Show my follow-ups", "102") == "You have no open items."


@pytest.mark.parametrize("reply", [_NOT_GROUNDED_REPLY, "I don't know. Try calling the front desk."])
def test_clear_nonanswers_open_the_question(settings, monkeypatch, reply):
    async def verify():
        monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", AsyncMock(
            return_value=LLMResponse(content=reply),
        ))
        opts = dict(settings=settings, chat_id="17", user_id="101")
        question = "When does the greenhouse close?"
        assert await app.chat(question, **opts) == reply
        assert question.rstrip("?") in await app.chat("What's still open?", **opts)

    asyncio.run(verify())


@pytest.mark.parametrize("reply", [
    "It closes at 6 pm. I don't know when it opens.",
    "I don't know when it opens, but it closes at 6 pm.",
    "I don't know when the greenhouse opens.",
])
def test_other_uncertainty_does_not_open_a_question(settings, monkeypatch, reply):
    async def verify():
        monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", AsyncMock(
            return_value=LLMResponse(content=reply),
        ))
        opts = dict(settings=settings, chat_id="17", user_id="101")
        assert await app.chat("When does the greenhouse close?", **opts) == reply
        assert await app.chat("What's still open?", **opts) == "You have no open items."

    asyncio.run(verify())


def test_disabled_feature_preserves_existing_reminder_handling(settings, monkeypatch):
    asyncio.run(_disabled_feature_preserves_existing_reminder_handling(settings, monkeypatch))


async def _disabled_feature_preserves_existing_reminder_handling(settings, monkeypatch):
    monkeypatch.delenv(follow_through.FLAG)
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    runtime.reset_reminder_service_for_tests()
    try:
        reply = await app.chat("Remind me to follow up on the lease", settings=settings, chat_id="17")
        assert reply == "When should I remind you to follow up on the lease?"
        with runtime.get_hearth_db(settings.data_dir).lock:
            assert runtime.get_hearth_db(settings.data_dir).conn.execute(
                "SELECT name FROM sqlite_master WHERE name LIKE 'follow_through%'"
            ).fetchall() == []
    finally:
        runtime.reset_reminder_service_for_tests()


def test_snooze_visibility_and_one_shot_reminder(settings, monkeypatch):
    asyncio.run(_snooze_visibility_and_one_shot_reminder(settings, monkeypatch))


async def _snooze_visibility_and_one_shot_reminder(settings, monkeypatch):
    initial_ms = int(datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    now_ms = initial_ms
    monkeypatch.setattr(cron, "_now_ms", lambda: now_ms)
    monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: now_ms / 1000))
    delivery = AsyncMock()
    await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivery)
    scheduler = follow_through._scheduler
    assert scheduler is not None

    async def turn(text):
        return await app.chat(text, settings=settings, chat_id="17", user_id="101", trace_channel="telegram")

    try:
        assert "Kept open" in await turn("Remind me to follow up on the lease")
        assert scheduler.cron.list_jobs() == []
        assert "12:05 PM UTC" in await turn("Snooze item 1 until 2035-01-01 12:05")
        assert await turn("What's still open?") == "You have no open items."
        now_ms += 300_000
        await scheduler.cron._run_timer()
        delivery.assert_not_called()
        assert "the lease" in await turn("What's still open?")

        assert "12:06 PM UTC" in await turn("Remind me about item 1 in 1 minute")
        assert "12:07 PM UTC" in await turn("Snooze item 1 until 2035-01-01 12:07")
        await scheduler.cron._run_timer()
        delivery.assert_not_called()
        now_ms += 60_000
        await scheduler.cron._run_timer()
        delivery.assert_not_called()
        now_ms += 60_000
        await scheduler.cron._run_timer()
        await scheduler.cron._run_timer()
        delivery.assert_awaited_once_with("17", "Follow-through reminder: Item 1 — the lease.")
        assert "the lease" in await turn("What's still open?")
    finally:
        await runtime.stop_reminder_cron()


def test_close_cancels_reminder_and_restart_recovers_an_overdue_item(settings, monkeypatch):
    asyncio.run(_close_cancels_reminder_and_restart_recovers_an_overdue_item(settings, monkeypatch))


async def _close_cancels_reminder_and_restart_recovers_an_overdue_item(settings, monkeypatch):
    now_ms = int(datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
    monkeypatch.setattr(cron, "_now_ms", lambda: now_ms)
    monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: now_ms / 1000))
    delivery = AsyncMock()
    scheduler = follow_through.FollowThroughScheduler(settings.data_dir, delivery)
    await scheduler.start()
    monkeypatch.setattr(follow_through, "_scheduler", scheduler)

    async def turn(text):
        return await app.chat(text, settings=settings, chat_id="17", user_id="101", trace_channel="telegram")

    try:
        assert "Reminder set" in await turn("Remind me to follow up on the lease in 5 minutes")
        assert "Reminder set" in await turn("Remind me to follow up on the permit in 5 minutes")
        assert "Closed" in await turn("Close item 1")
    finally:
        scheduler.cron.stop()
    now_ms += 360_000
    restarted = follow_through.FollowThroughScheduler(settings.data_dir, delivery)
    await restarted.start()
    try:
        now_ms += 1000
        await restarted.cron._run_timer()
        delivery.assert_awaited_once_with("17", "Follow-through reminder: Item 2 — the permit.")
    finally:
        restarted.cron.stop()


def test_failed_delivery_survives_restart_and_replays_send_once(settings, monkeypatch):
    async def verify():
        now_ms = int(datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000)
        monkeypatch.setattr(cron, "_now_ms", lambda: now_ms)
        monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: now_ms / 1000))
        failed = AsyncMock(side_effect=httpx.ConnectError("synthetic failure before send"))
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=failed)
        try:
            assert "Reminder set" in await app.chat(
                "Remind me to follow up on the lease in 1 minute",
                settings=settings, chat_id="17", user_id="101", trace_channel="telegram",
            )
            now_ms += 60_000
            await follow_through._scheduler.cron._run_timer()
            failed.assert_awaited_once_with("17", "Follow-through reminder: Item 1 — the lease.")
        finally:
            await runtime.stop_reminder_cron()

        entered, release = asyncio.Event(), asyncio.Event()

        async def send(chat_id, body):
            entered.set()
            await release.wait()

        delivered = AsyncMock(side_effect=send)
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivered)
        try:
            scheduler = follow_through._scheduler
            job, = scheduler.cron.list_jobs()
            now_ms += 1000
            timer = asyncio.create_task(scheduler.cron._run_timer())
            await asyncio.wait_for(entered.wait(), timeout=1)
            replay = asyncio.create_task(scheduler.fire(job))
            await asyncio.sleep(0)
            release.set()
            await asyncio.gather(timer, replay)
            delivered.assert_awaited_once_with("17", "Follow-through reminder: Item 1 — the lease.")
        finally:
            await runtime.stop_reminder_cron()
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivered)
        try:
            assert follow_through._scheduler.cron.list_jobs() == []
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_group_open_items_stay_private(settings, monkeypatch):
    async def verify():
        settings_with_group = replace(settings, telegram_allowed_chat_ids=(17, -1000000017))
        now_ms = 2_000_000_000_000
        monkeypatch.setattr(cron, "_now_ms", lambda: now_ms)
        monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: now_ms / 1000))
        with follow_through._store(settings.data_dir) as conn:
            conn.execute("""
                INSERT INTO follow_through_items (chat, user_id, title, title_key, remind_at)
                VALUES ('-1000000017', '101', 'group lease', 'group lease', ?),
                       ('17', '101', 'private lease', 'private lease', ?)
            """, (now_ms, now_ms + 60_000))

        async def turn(text, chat, sender="101"):
            return await app.chat(
                text, settings=settings_with_group, chat_id=chat, user_id=sender, trace_channel="telegram",
            )

        delivery = AsyncMock()
        await runtime.ensure_reminder_delivery(settings_with_group, AsyncMock(), goal_delivery=delivery)
        try:
            for sender in ("101", "102"):
                for request in ("What's still open?", "Remind me about item 1 in 1 minute", "Close item 1"):
                    assert await turn(request, "-1000000017", sender) == (
                        "Use a private Telegram chat to manage open items."
                    )
            assert await turn("What's still open?", "17") == "Open items\nItem 2 — private lease"
            scheduler = follow_through._scheduler
            job, = scheduler.cron.list_jobs()
            await scheduler.fire(replace(job, id=f"open-item-1-{now_ms}"))
            delivery.assert_not_awaited()
            now_ms += 60_000
            await scheduler.cron._run_timer()
            delivery.assert_awaited_once_with("17", "Follow-through reminder: Item 2 — private lease.")
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


@pytest.mark.parametrize("with_goals", [False, True])
@pytest.mark.parametrize("error, cause", [
    pytest.param(TimedOut(), httpx.ReadTimeout("waiting for response"), id="timeout"),
    pytest.param(TelegramError("Invalid server response"), None, id="plain-telegram-error"),
])
def test_telegram_unconfirmed_send_does_not_replay(settings, monkeypatch, with_goals, error, cause):
    from hearth_nb.channels import telegram

    async def verify():
        now_ms = 2_000_000_000_000
        monkeypatch.setattr(cron, "_now_ms", lambda: now_ms)
        monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: now_ms / 1000))
        monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", str(int(with_goals)))
        accepted = []

        async def accept_then_raise(**request):
            accepted.append(request)
            raise error from cause

        bot = SimpleNamespace(send_message=accept_then_raise, initialize=AsyncMock(), shutdown=AsyncMock())
        channel = SimpleNamespace(_wait_for_app=AsyncMock(return_value=SimpleNamespace(bot=bot)))
        channel.send_goal_checkin = telegram.HearthTelegramChannel.send_goal_checkin.__get__(channel)
        monkeypatch.setattr(telegram, "_resolve_telegram_token", lambda: "synthetic")
        monkeypatch.setattr("telegram.Bot", lambda _: bot)

        async def ordinary_delivery(chat_id, body):
            try:
                await bot.send_message(chat_id=int(chat_id), text=body)
            except TimedOut:
                await bot.send_message(chat_id=int(chat_id), text=body)

        kwargs = telegram._goal_delivery_kwargs(channel)
        await runtime.ensure_reminder_delivery(settings, ordinary_delivery, **kwargs)
        try:
            assert "Reminder set" in await app.chat(
                "Remind me to follow up on the lease in 1 minute",
                settings=settings, chat_id="17", user_id="101", trace_channel="telegram",
            )
            scheduler = follow_through._scheduler
            job, = scheduler.cron.list_jobs()
            now_ms += 60_000
            await scheduler.cron._run_timer()
            await scheduler.fire(job)
        finally:
            await runtime.stop_reminder_cron()
        await runtime.ensure_reminder_delivery(settings, ordinary_delivery, **kwargs)
        try:
            assert follow_through._scheduler.cron.list_jobs() == []
            assert accepted == [{"chat_id": 17, "text": "Follow-through reminder: Item 1 — the lease."}]
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_item_date_is_not_a_reminder_time(settings, monkeypatch):
    async def verify():
        monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: 2_000_000_000))
        opts = dict(settings=settings, chat_id="17", user_id="101", trace_channel="telegram")
        await runtime.ensure_reminder_delivery(settings, AsyncMock())
        try:
            request = "Remind me to follow up on the lease that expires tomorrow at 9 am"
            assert "When should I remind you?" in await app.chat(request, **opts)
            assert await app.chat("What's still open?", **opts) == "You have no open items."
            assert follow_through._scheduler.cron.list_jobs() == []
            reply = await app.chat(f"{request}, in 5 minutes", **opts)
            assert "Reminder set" in reply and "lease that expires tomorrow at 9 am" in reply
            assert "Reminder set" in await app.chat("Remind me about item 1 tomorrow at 8 am", **opts)
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())
