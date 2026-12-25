"""Replay scheduled-task eval responses and follow-ups in the shared nb turn."""

import asyncio
import os
from collections import deque
from contextlib import contextmanager
from datetime import UTC, datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo


@contextmanager
def use_scheduled_tasks_eval_fixture(metadata, work_dir):
    if metadata.get("flag") != "HEARTH_NB_SCHEDULED_TASKS_ENABLED" or not any(
        key in metadata for key in ("structured", "preview", "turns")
    ):
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.scheduled_tasks.access import open_store
    from hearth_nb.scheduled_tasks.schedule import ParsedJob
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    tz = ZoneInfo("America/New_York")
    now = datetime(2026, 12, 21, 7, tzinfo=tz)
    responses = deque(metadata.get("structured", ()))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def agent_reply(*args, **kwargs):
        if "fallback_reply" in metadata:
            from nanobot.providers.base import LLMResponse

            return LLMResponse(content=metadata["fallback_reply"], finish_reason="stop")
        raise AssertionError("Scheduled-task eval unexpectedly reached the general agent loop")

    def seed(settings, chat_id):
        store = open_store(settings.data_dir)
        for index, (cron, label, task, *anchor) in enumerate(metadata.get("seed_jobs", ())):
            anchor_ms = int(datetime.fromisoformat(anchor[0]).replace(tzinfo=tz).timestamp() * 1000) if anchor else None
            store.add(chat_id, ParsedJob(cron, tz.key, label, task),
                      now_ms=int(now.timestamp() * 1000) - 1000 + index, anchor_ms=anchor_ms)
        return store.list_for_chat(chat_id)

    async def replay(settings, gate, chat_id, reply, original):
        store = open_store(settings.data_dir)
        initial_pending = gate.has_pending(chat_id)
        try:
            assert all(phrase in reply for phrase in metadata.get("preview", ())), reply
            assert store.list_for_chat(chat_id) == original, "Routines changed before approval"
            for text, expected, count, *expected_jobs in metadata.get("turns", ()):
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
            if "final_pending" in metadata:
                assert gate.has_pending(chat_id) == metadata["final_pending"], "Unexpected pending approval after follow-up"
            assert not responses, "Unused structured responses"
            return initial_pending
        finally:
            for job in store.list_for_chat(chat_id):
                store.remove(job.id, chat_id)

    with (
        patch.dict(os.environ, {"HEARTH_DATA_DIR": str(work_dir / "nb-scheduled-tasks"), "HEARTH_USER_TIMEZONE": tz.key}),
        patch("hearth_nb.scheduled_tasks.routines.clock", now.timestamp),
        patch("hearth_nb.approvals_store._utc_now", return_value=now.astimezone(UTC)),
        patch("hearth_nb.scheduled_tasks.runner_ready", return_value=True),
        patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        patch("hearth_nb.app.HearthOllamaProvider.chat", agent_reply),
        patch("hearth_nb.app.HearthOllamaProvider.chat_stream", agent_reply),
    ):
        yield seed, replay
