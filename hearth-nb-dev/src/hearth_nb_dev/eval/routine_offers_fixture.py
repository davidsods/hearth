"""Replay a chat over several synthetic days: calendar questions, offers and answers, with a fake clock (HEA-496)."""

import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/New_York")


@contextmanager
def use_routine_offers_eval_fixture(metadata, work_dir):
    script = metadata.get("routine_offers")
    if not script:
        yield None
        return

    from hearth_nb import calendar_read, routine_offers, scheduled_tasks
    from hearth_nb.app import chat
    from hearth_nb.quiet_hours import QuietStore
    from hearth_nb.scheduled_tasks.access import open_store
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.turn import pipeline

    data_dir = work_dir / "nb-routine-offers"
    now, responses, scripted = [0.0], deque(script.get("structured", ())), [None]
    answer = pipeline.run_handler_pipeline

    async def answer_or_script(ctx):
        """The turn runs for real. ``model`` then fixes its wording, which a real model picks at random."""
        reply = await answer(ctx)
        return scripted[0] or reply

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate({"same_as": [], "already_offered": False, "sensitive": False, "source": "none", "subject": ""}
                                        | responses.popleft())

    def jobs(settings, chat_id):
        return [f"{job.schedule_text}: {job.request_text}" for job in open_store(settings.data_dir).list_for_chat(chat_id)]

    def seed(settings, chat_id):
        """Repeats share one data folder."""
        now[0] = datetime.fromisoformat("2030-01-06T09:00").replace(tzinfo=ZONE).timestamp()
        store = routine_offers.OfferStore(settings.data_dir)
        for table in ("offer_requests", "offers_made", "offers_off"):
            store.write(f"DELETE FROM {table}")
        for job in open_store(settings.data_dir).list_for_chat(chat_id):
            open_store(settings.data_dir).remove(job.id, chat_id)
        routine_offers._pending.clear()
        if window := script.get("quiet"):
            QuietStore(settings.data_dir).save_window(chat_id, {**window, "days": [], "urgent": ""})

    async def replay(settings, gate, chat_id):
        """Turns: the clock ``at``, ``say``, phrases the ``reply`` must hold and must ``never`` hold, and the ``saved`` routines. ``model`` scripts the model's own reply."""
        reply = ""
        for turn in script["turns"]:
            if pending := gate.get_pending(chat_id):
                mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply)
            now[0] = datetime.fromisoformat(turn["at"]).replace(tzinfo=ZONE).timestamp()
            scripted[0] = turn.get("model")
            reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id, prefetch_eligible=True)
            assert all(phrase in reply for phrase in turn.get("reply", ())), reply
            assert not any(phrase in reply for phrase in turn.get("never", ())), reply
            assert jobs(settings, chat_id) == turn.get("saved", []), jobs(settings, chat_id)
        assert not responses, "Unused structured responses"

    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_USER_TIMEZONE": ZONE.key, "HEARTH_NB_QUIET_HOURS_ENABLED": "1" if script.get("quiet") else "0"}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("ROUTINE_OFFERS", "CALENDAR_READ", "SCHEDULED_TASKS", "WATCH_PAGE")}
    calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([]))
    try:
        with (
            patch.dict(os.environ, env),
            patch("hearth_nb.routine_offers.clock", lambda: now[0]),
            patch("hearth_nb.scheduled_tasks.routines.clock", lambda: now[0]),
            patch.object(scheduled_tasks, "runner_ready", lambda: True),
            patch.object(pipeline, "run_handler_pipeline", answer_or_script),
            patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        ):
            yield seed, replay
    finally:
        calendar_read.set_calendar_backend_for_tests(None)
