"""Synthetic open-item intake and replies to its one-shot reminder."""

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from nanobot.cron import service as cron
from nanobot.providers.base import LLMResponse
from test_hea445_follow_through import settings  # noqa: F401  (shared fixture)

from hearth_nb import app, follow_through
from hearth_nb.reminders import runtime


@pytest.fixture(autouse=True)
def mock_model(monkeypatch):
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", AsyncMock(
        return_value=LLMResponse(content="Understood."),
    ))


@pytest.fixture
def clock(monkeypatch):
    clock = SimpleNamespace(now_ms=int(datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp() * 1000))
    monkeypatch.setattr(cron, "_now_ms", lambda: clock.now_ms)
    monkeypatch.setattr(follow_through, "time", SimpleNamespace(time=lambda: clock.now_ms / 1000))
    return clock


@pytest.mark.parametrize("request_text,title", [
    ("Follow up on the lease that ends March 3", "the lease that ends March 3"),
    ("Follow up on the lease that expires tomorrow at 9 am", "the lease that expires tomorrow at 9 am"),
    ("Follow up on the lease expiring on 2035-03-03 at 9 am", "the lease expiring on 2035-03-03 at 9 am"),
    ("Follow up on the lease that ends March 3, at 9 am", "the lease that ends March 3, at 9 am"),
    ("Track an open item: check the lease that ends March 3", "check the lease that ends March 3"),
    ("Follow up on the Friday at 9 am inspection", "the Friday at 9 am inspection"),
    ("Follow up on the lease by Friday at 9 am", "the lease by Friday at 9 am"),
    ("Follow up on the lease for 5 minutes", "the lease for 5 minutes"),
    ("Follow up on the inspection scheduled for Friday at 9 am", "the inspection scheduled for Friday at 9 am"),
    ("Follow up on the inspection taking place on Friday at 9 am", "the inspection taking place on Friday at 9 am"),
    ("Follow up on the inspection set to take place on Friday at 9 am",
     "the inspection set to take place on Friday at 9 am"),
    ("Follow up on the inspection set to happen on Friday at 9 am",
     "the inspection set to happen on Friday at 9 am"),
    ("Follow up on the inspection set to happen with the landlord Friday at 9 am",
     "the inspection set to happen with the landlord Friday at 9 am"),
    ("Follow up on the inspection set to happen at the rental on Friday at 9 am",
     "the inspection set to happen at the rental on Friday at 9 am"),
    ("Follow up on the hearing set to begin at 9 am on Friday", "the hearing set to begin at 9 am on Friday"),
    ("Follow up on the hearing set to begin with opening remarks on Friday at 9 am",
     "the hearing set to begin with opening remarks on Friday at 9 am"),
    ("Follow up on the hearing set to begin with remarks on Friday at 9 am",
     "the hearing set to begin with remarks on Friday at 9 am"),
    ("Follow up on the renovation set to begin from scratch Friday at 9 am",
     "the renovation set to begin from scratch Friday at 9 am"),
    ("Follow up on the renovation set to start from scratch Friday at 9 am",
     "the renovation set to start from scratch Friday at 9 am"),
    ("Follow up on the hearing occurring at 9 am on Friday", "the hearing occurring at 9 am on Friday"),
    ("Follow up on the inspection being held at the rental on Friday at 9 am",
     "the inspection being held at the rental on Friday at 9 am"),
    ("Follow up on the inspection scheduled for March 3 at 9 am", "the inspection scheduled for March 3 at 9 am"),
    ("Follow up on the inspection March 3 at 9 am", "the inspection March 3 at 9 am"),
    ("Follow up on the inspection for Friday at 9 am", "the inspection for Friday at 9 am"),
    ("Follow up on the permit due on Tuesday at 9 am", "the permit due on Tuesday at 9 am"),
])
def test_description_date_is_kept_without_a_reminder(settings, clock, request_text, title):
    async def verify():
        opts = dict(settings=settings, chat_id="17", user_id="101", trace_channel="telegram")
        delivery = AsyncMock()
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivery)
        try:
            assert await app.chat(request_text, **opts) == f"Kept open: Item 1 — {title}."
            assert follow_through._scheduler.cron.list_jobs() == []
            with follow_through._store(settings.data_dir) as conn:
                row = conn.execute("SELECT title, closed, remind_at FROM follow_through_items").fetchone()
                assert tuple(row) == (title, 0, None)
            clock.now_ms = int(datetime(2035, 3, 4, 12, tzinfo=timezone.utc).timestamp() * 1000)
            await follow_through._scheduler.cron._run_timer()
            delivery.assert_not_awaited()
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


@pytest.mark.parametrize("request_text,title,delay_seconds", [
    ("Remind me to follow up on the lease that ends March 3, in 1 minute", "the lease that ends March 3", 60),
    ("Follow up on the lease that ends March 3, in 1 minute", "the lease that ends March 3", 60),
    ("Follow up on the lease in 1 minute", "the lease", 60),
    ("Follow up on the chess set inventory in 1 minute", "the chess set inventory", 60),
    ("Remind me to follow up on the chess set to the left in 1 minute", "the chess set to the left", 60),
    ("Remind me to follow up on the chess set to begin with in 1 minute", "the chess set to begin with", 60),
    ("Remind me to follow up on the starter set to begin with in 1 minute", "the starter set to begin with", 60),
    ("Remind me to follow up on the chess set to begin my collection in 1 minute",
     "the chess set to begin my collection", 60),
    ("Remind me to follow up on the chess set to begin from scratch in 1 minute",
     "the chess set to begin from scratch", 60),
    ("Remind me to follow up on the chess set to start with in 1 minute", "the chess set to start with", 60),
    ("Remind me to follow up on the starter set to start with in 1 minute", "the starter set to start with", 60),
    ("Remind me to follow up on the inspection set to take place on Friday at 9 am, in 1 minute",
     "the inspection set to take place on Friday at 9 am", 60),
    ("Remind me to follow up on the inspection set to happen on Friday at 9 am, in 1 minute",
     "the inspection set to happen on Friday at 9 am", 60),
    ("Remind me to follow up on the inspection set to happen with the landlord Friday at 9 am, in 1 minute",
     "the inspection set to happen with the landlord Friday at 9 am", 60),
    ("Follow up on the inspection set to happen on Friday at 9 am, at 10 am on Thursday",
     "the inspection set to happen on Friday at 9 am", (3 * 24 - 2) * 3600),
    ("Follow up on the open permit at 9 am", "the open permit", 21 * 3600),
    ("Remind me Friday at 9 am to follow up on the inspection", "the inspection", (4 * 24 - 3) * 3600),
    ("Remind me on Friday at 9 am to follow up on the inspection", "the inspection", (4 * 24 - 3) * 3600),
    ("Remind me at 9 am on Friday to follow up on the inspection", "the inspection", (4 * 24 - 3) * 3600),
    ("Follow up on the open permit at 9 am on Friday", "the open permit", (4 * 24 - 3) * 3600),
    ("Remind me to follow up on the inspection for Friday at 9 am", "the inspection", (4 * 24 - 3) * 3600),
    (
        "Remind me Friday at 9 am to follow up on the permit due on Tuesday",
        "the permit due on Tuesday", (4 * 24 - 3) * 3600,
    ),
])
def test_explicit_time_schedules_and_fires_once(settings, clock, request_text, title, delay_seconds):
    async def verify():
        opts = dict(settings=settings, chat_id="17", user_id="101", trace_channel="telegram", source_message_id="1")
        delivery = AsyncMock()
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivery)
        try:
            reply = await app.chat(request_text, **opts)
            assert f"Kept open: Item 1 — {title}. Reminder set for" in reply
            assert "already processed" in await app.chat(request_text, **opts)
            scheduler = follow_through._scheduler
            job, = scheduler.cron.list_jobs()
            assert job.schedule.at_ms == clock.now_ms + delay_seconds * 1000
            clock.now_ms = job.schedule.at_ms - 1
            await scheduler.cron._run_timer()
            delivery.assert_not_awaited()
            clock.now_ms += 1
            await scheduler.cron._run_timer()
            await scheduler.fire(job)
            delivery.assert_awaited_once_with("17", f"Follow-through reminder: Item 1 — {title}.")
            assert scheduler.cron.list_jobs() == []
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


@pytest.mark.parametrize("title", [
    "the lease agreement", "the rent", "my rent", "the rent for January", "June rent", "the overdue rent",
])
@pytest.mark.parametrize("response", [
    "No, it’s not done yet.",
    "Not yet",
    "I don't know.",
    "That's not an answer.",
    "No, it's not done. I'm waiting on the landlord.",
    "I have no answer yet.",
    "I don't have an answer yet",
    "I have no update yet",
    "It isn't finished because the landlord hasn't replied.",
    "I have no update yet, but I expect to hear tomorrow.",
    "I still haven't done it",
    "I'm waiting on the landlord, so I haven't done it yet",
    "I'm waiting on the landlord, so I don't have an answer yet",
    "The landlord hasn't replied. I still have no update.",
    "The landlord hasn't replied. I haven't yet completed it.",
    "I'm waiting on the landlord and it isn't finished yet.",
])
def test_response_to_reminder_is_recorded_and_keeps_item_open(settings, clock, title, response):
    async def verify():
        opts = dict(settings=settings, chat_id="17", user_id="101", trace_channel="telegram")
        delivery = AsyncMock()
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivery)
        try:
            assert "Reminder set" in await app.chat(f"Remind me to follow up on {title} in 1 minute", **opts)
            clock.now_ms += 60_000
            scheduler = follow_through._scheduler
            await scheduler.cron._run_timer()
            _, reminder = delivery.await_args.args
            kwargs = dict(opts, reply_target_text=reminder, source_message_id="2")
            assert await app.chat(response, **kwargs) == f"Recorded your response. Still open: Item 1 — {title}."
            assert "already recorded" in await app.chat(response, **kwargs)
            assert await app.chat("What's still open?", **opts) == f"Open items\nItem 1 — {title}"
            with follow_through._store(settings.data_dir) as conn:
                rows = conn.execute("SELECT item_id, response, recorded_at FROM follow_through_responses").fetchall()
                assert [tuple(row) for row in rows] == [(1, response, clock.now_ms)]
            assert scheduler.cron.list_jobs() == []
            assert delivery.await_count == 1
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_response_requires_a_matching_open_item_and_clear_status(settings, clock):
    async def verify():
        opts = dict(settings=settings, chat_id="17", user_id="101", trace_channel="telegram")
        assert "Kept open" in await app.chat("Follow up on the lease", **opts)
        quote = "Follow-through reminder: Item 1 — the lease."
        assert await app.chat("Not yet", **opts) == "Understood."
        for response in (
            "No, it's done", "No. It's done.", "No, please change the subject.",
            "I don't know when the next shuttle runs.", "Thanks for letting me know.",
            "The shuttle timetable changed, so I don't know yet.",
            "The shuttle timetable changed, so I don't have an answer about it yet.",
            "The shuttle timetable changed, so I haven't checked it yet.",
            "If I haven't done it by Friday, please ask again.",
        ):
            assert await app.chat(response, **opts, reply_target_text=quote) == "Understood."
        assert await app.chat("Not yet", **dict(opts, user_id="102", reply_target_text=quote)) == (
            "I couldn't find that open item."
        )
        assert await app.chat("Not yet", **opts, reply_target_text=quote.replace("lease", "permit")) == (
            "I couldn't find that open item."
        )
        assert "Closed" in await app.chat("Close item 1", **opts)
        assert await app.chat("Not yet", **opts, reply_target_text=quote) == "I couldn't find that open item."
        with follow_through._store(settings.data_dir) as conn:
            assert conn.execute("SELECT count(*) FROM follow_through_responses").fetchone()[0] == 0

    asyncio.run(verify())


@pytest.mark.parametrize("title,response", [
    ("the lease", "The shuttle timetable changed, so I don't have an answer yet"),
    ("the lease", "It's done. The shuttle timetable changed, so I don't have an answer yet"),
    ("the lease agreement", "It's done. I'm waiting on the landlord, so I don't have an answer yet"),
    ("the lease", "I'm waiting on the shuttle, so I don't have an answer yet"),
    ("the shuttle timetable", "I'm waiting on the landlord, so I don't have an answer yet"),
    ("the shuttle rental", "I'm waiting on the landlord, so I don't have an answer yet"),
    ("the shuttle timetable", "The landlord hasn't replied. I still have no update."),
    ("whether to lease a shuttle for the school trip", "I'm waiting on the landlord, so I don't have an answer yet"),
])
def test_later_nonanswer_requires_item_context(settings, clock, title, response):
    async def verify():
        opts = dict(settings=settings, chat_id="17", user_id="101", trace_channel="telegram")
        delivery = AsyncMock()
        await runtime.ensure_reminder_delivery(settings, AsyncMock(), goal_delivery=delivery)
        try:
            request = f"Remind me to follow up on {title} in 1 minute"
            assert f"Kept open: Item 1 — {title}. Reminder set for" in await app.chat(request, **opts)
            clock.now_ms += 60_000
            await follow_through._scheduler.cron._run_timer()
            delivery.assert_awaited_once_with("17", f"Follow-through reminder: Item 1 — {title}.")
            _, quote = delivery.await_args.args
            assert await app.chat(response, **opts, reply_target_text=quote) == "Understood."
            with follow_through._store(settings.data_dir) as conn:
                assert conn.execute("SELECT count(*) FROM follow_through_responses").fetchone()[0] == 0
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())
