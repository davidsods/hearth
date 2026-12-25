"""Replay routine-manager evals: seeded routine, watch and briefing, scripted model picks, fake clock (HEA-495)."""

import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from unittest.mock import patch
from zoneinfo import ZoneInfo

OTHER = "other-synthetic-chat"


@contextmanager
def use_routine_manager_eval_fixture(metadata, work_dir):
    script = metadata.get("routine_manager")
    if not script:
        yield None
        return

    from hearth_nb.app import chat
    from hearth_nb.briefing import runtime as briefing
    from hearth_nb.routine_manager import Owner, _source, list_items, record_outcome
    from hearth_nb.scheduled_tasks.access import open_store
    from hearth_nb.scheduled_tasks.schedule import ParsedJob
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.store.db import resolve_hearth_db_path
    from hearth_nb.watch import service as watch
    from hearth_nb.watch.service import WatchArgs, WatchService

    tz = ZoneInfo("America/New_York")
    now = datetime(2026, 12, 21, 12, tzinfo=tz).timestamp()
    responses = deque(script.get("structured", ()))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def fetch(url):
        return "<main>Synthetic flight HX12 is on time</main>"

    async def seed(settings, chat_id):
        for owner in (chat_id, OTHER):  # repeats share one data folder
            for item in list_items(Owner(settings.data_dir, owner, owner)):
                assert _source(item).change(Owner(settings.data_dir, owner, owner), item, "delete", None)
        for owner in (chat_id, OTHER) if script.get("seed", True) else ():
            store = open_store(settings.data_dir)
            job = store.add(owner, ParsedJob("0 8 * * 1-5", tz.key, "Every weekday at 8:00 AM", "summarize my unread mail"),
                            now_ms=int(now * 1000) - 86_400_000)
            record_outcome(settings.data_dir, f"scheduled:{job.id}", "nothing", now - 4 * 3600)
            await watch.get_watch_service(settings).create(owner, WatchArgs(url="https://flights.example.com/hx12"))
        if script.get("seed", True):
            briefing.SQLiteBriefingStore(resolve_hearth_db_path(settings.data_dir)).upsert(
                briefing.BriefingSchedule(chat_id, 7, 30, tz.key, True, "2026-12-21", "2026-12-20T00:00:00+00:00"))

    async def replay(settings, gate, chat_id):
        """Turns: ``say``, phrases expected in ``reply`` and, optionally, the ``items`` left as [when, paused]."""
        reply = ""
        for turn in script.get("turns", ()):
            if pending := gate.get_pending(chat_id):
                mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply)
            reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
            assert all(phrase in reply for phrase in turn["reply"]), reply
            if "items" in turn:
                items = [[i.when, i.paused] for i in list_items(Owner(settings.data_dir, chat_id, chat_id))]
                assert items == turn["items"], items
        if script.get("seed", True):
            other = list_items(Owner(settings.data_dir, OTHER, OTHER))
            assert [i.paused for i in other] == [False, False], "Another chat's items changed"
        assert not responses, "Unused structured responses"

    data_dir = work_dir / "nb-routine-manager"
    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_USER_TIMEZONE": tz.key}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("SCHEDULED_TASKS", "WATCH_PAGE", "BRIEFING")}
    with (
        patch.dict(os.environ, env),
        patch("hearth_nb.routine_manager.clock", lambda: now),
        patch.object(watch, "_ACTIVE", WatchService(data_dir, fetch=fetch, clock=lambda: now)),
        patch("hearth_nb.research_ollama.ollama_json_chat", respond),
    ):
        yield seed, replay
