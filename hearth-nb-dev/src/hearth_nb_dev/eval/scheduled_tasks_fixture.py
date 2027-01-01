"""Replay scheduled-task eval responses and follow-ups in the shared nb turn."""

import asyncio
import os
from collections import deque
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo


def uses_scheduled_tasks_eval_fixture(metadata):
    return metadata.get("flag") == "HEARTH_NB_SCHEDULED_TASKS_ENABLED" and any(
        key in metadata for key in ("structured", "preview", "turns")
    )


@contextmanager
def use_scheduled_tasks_eval_fixture(metadata, work_dir):
    if not uses_scheduled_tasks_eval_fixture(metadata):
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.scheduled_tasks.access import open_store
    from hearth_nb.scheduled_tasks.schedule import ParsedJob
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.watch import service as watch

    tz = ZoneInfo("America/New_York")
    now = datetime(2026, 12, 21, 7, tzinfo=tz)
    responses = deque(metadata.get("structured", ()))
    watch_page = metadata.get("watch_page")
    watch_enabled = metadata.get("HEARTH_NB_SCHEDULED_PAGE_WATCH_ENABLED") == "1"
    prices = deque(watch_page["prices"] if watch_page else ())
    fetched, sent = [], []
    watch_now = now
    watch_service = None

    async def fetch(url):
        fetched.append(url)
        if prices:
            return f'<main><span itemprop="price">${prices.popleft()}</span></main>'
        return None  # The cancellation case has no readable page fixture.

    async def deliver(chat_id, reply):
        sent.append((chat_id, reply))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def agent_reply(*args, **kwargs):
        if "fallback_reply" in metadata:
            from nanobot.providers.base import LLMResponse

            return LLMResponse(content=metadata["fallback_reply"], finish_reason="stop")
        raise AssertionError("Scheduled-task eval unexpectedly reached the general agent loop")

    def seed(settings, chat_id):
        nonlocal watch_service
        if watch_enabled:
            watch_service = watch.WatchService(settings.data_dir, deliver=deliver, clock=lambda: watch_now.timestamp())
            fixtures.enter_context(patch.object(watch, "_ACTIVE", watch_service))
        store = open_store(settings.data_dir)
        for index, (cron, label, task, *anchor) in enumerate(metadata.get("seed_jobs", ())):
            anchor_ms = int(datetime.fromisoformat(anchor[0]).replace(tzinfo=tz).timestamp() * 1000) if anchor else None
            store.add(chat_id, ParsedJob(cron, tz.key, label, task),
                      now_ms=int(now.timestamp() * 1000) - 1000 + index, anchor_ms=anchor_ms)
        return store.list_for_chat(chat_id)

    async def replay(settings, gate, chat_id, reply, original):
        nonlocal watch_now
        store = open_store(settings.data_dir)
        initial_pending = gate.has_pending(chat_id)
        try:
            if watch_page is not None:
                assert initial_pending, "Watch preview did not request approval"
            assert all(phrase in reply for phrase in metadata.get("preview", ())), reply
            assert store.list_for_chat(chat_id) == original, "Routines changed before approval"
            for text, expected, count, *expected_jobs in metadata.get("turns", ()):
                if watch_service is not None:
                    assert not fetched and not sent, "Watch read or notified before approval"
                    assert not watch_service.list_for_chat(chat_id), "Watch saved before approval"
                if pending := gate.get_pending(chat_id):
                    mark_confirm_delivered_after_send(
                        gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply,
                    )
                    assert gate.get_pending(chat_id).confirm_shown, "Approval preview was not delivered"
                reply = await asyncio.wait_for(
                    chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id),
                    timeout=10,
                )
                phrases = [expected] if isinstance(expected, str) else expected
                assert all(phrase in reply for phrase in phrases), reply
                jobs = store.list_for_chat(chat_id)
                assert len(jobs) == count, "Unexpected routine count after follow-up"
                if expected_jobs:
                    actual = [[job.cron_expr, job.request_text, job.anchor_ms is not None] for job in jobs]
                    assert actual == expected_jobs[0], actual
            if watch_service is not None and watch_page is None:
                assert not fetched and not sent, "Cancelled watch read or notified"
                assert not watch_service.list_for_chat(chat_id), "Cancelled watch stayed active"
            if watch_service is not None and watch_page is not None:
                url = watch_page["url"]
                assert fetched == [url] and not sent, "Approval should read one baseline without notifying"
                (saved,) = watch_service.list_for_chat(chat_id)
                assert saved["url"] == url and saved["met"] == 0
                watch_now = now.replace(hour=18)
                for read_count, expected_value in enumerate(watch_page["alerts_so_far"], start=2):
                    await watch_service.check_due()
                    await watch_service.check_due()  # The same slot must not read twice.
                    assert fetched == [url] * read_count
                    if expected_value is None:
                        assert not sent, "Non-matching price notified"
                    else:
                        ((recipient, alert),) = sent
                        assert recipient == chat_id and f"Current value: {expected_value}" in alert, alert
                    (saved,) = watch_service.list_for_chat(chat_id)
                    watch_now += timedelta(days=1)
                    assert saved["next_check"] == watch_now.timestamp()
                    assert bool(saved["met"]) == (expected_value is not None)
                assert not prices, "Unused synthetic watch prices"
            if "final_pending" in metadata:
                assert gate.has_pending(chat_id) == metadata["final_pending"], "Unexpected pending approval after follow-up"
            assert not responses, "Unused structured responses"
            return initial_pending
        finally:
            if watch_service is not None:
                for row in watch_service.list_for_chat(chat_id):
                    watch_service.remove(row["id"])
            for job in store.list_for_chat(chat_id):
                store.remove(job.id, chat_id)

    with (
        ExitStack() as fixtures,
        patch.dict(os.environ, {"HEARTH_DATA_DIR": str(work_dir / "nb-scheduled-tasks"), "HEARTH_USER_TIMEZONE": tz.key}),
        patch("hearth_nb.scheduled_tasks.routines.clock", now.timestamp),
        patch("hearth_nb.approvals_store._utc_now", return_value=now.astimezone(UTC)),
        patch("hearth_nb.scheduled_tasks.runner_ready", return_value=True),
        patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        patch("hearth_nb.app.HearthOllamaProvider.chat", agent_reply),
        patch("hearth_nb.app.HearthOllamaProvider.chat_stream", agent_reply),
    ):
        if watch_enabled:
            # Exercise the watch with synthetic HTML even when live web research is off.
            fixtures.enter_context(patch.dict(os.environ, {"HEARTH_WEB_RESEARCH_ENABLED": "true"}))
            fixtures.enter_context(patch.object(watch, "fetch_page_html", fetch))
        yield seed, replay
