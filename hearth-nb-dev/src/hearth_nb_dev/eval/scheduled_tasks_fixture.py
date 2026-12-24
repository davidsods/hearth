"""Replay scheduled-task eval responses and follow-ups in the shared nb turn."""

import asyncio
import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime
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

    async def replay(settings, gate, chat_id, reply):
        store = open_store(settings.data_dir)
        initial_pending = gate.has_pending(chat_id)
        try:
            assert all(phrase in reply for phrase in metadata.get("preview", ())), reply
            assert not store.list_for_chat(chat_id), "Routine saved before approval"
            for text, expected, count in metadata.get("turns", ()):
                if pending := gate.get_pending(chat_id):
                    mark_confirm_delivered_after_send(
                        gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply,
                    )
                    assert gate.get_pending(chat_id).confirm_shown, "Approval preview was not delivered"
                reply = await asyncio.wait_for(
                    chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id),
                    timeout=10,
                )
                assert expected in reply, reply
                assert len(store.list_for_chat(chat_id)) == count, "Unexpected routine count after follow-up"
            assert not responses, "Unused structured responses"
            return initial_pending
        finally:
            for job in store.list_for_chat(chat_id):
                store.remove(job.id, chat_id)

    with (
        patch.dict(os.environ, {"HEARTH_DATA_DIR": str(work_dir / "nb-scheduled-tasks"), "HEARTH_USER_TIMEZONE": tz.key}),
        patch("hearth_nb.scheduled_tasks.routines.clock", now.timestamp),
        patch("hearth_nb.scheduled_tasks.runner_ready", return_value=True),
        patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        patch("hearth_nb.app.HearthOllamaProvider.chat", agent_reply),
        patch("hearth_nb.app.HearthOllamaProvider.chat_stream", agent_reply),
    ):
        yield replay
