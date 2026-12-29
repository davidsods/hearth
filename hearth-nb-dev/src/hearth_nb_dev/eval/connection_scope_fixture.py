"""Hermetic disconnect through the same Mail and scheduler boundaries as a recurring check."""

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from hearth_nb.mail import runtime
from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
from hearth_nb.scheduled_tasks.service import ScheduledTaskService
from hearth_nb.scheduled_tasks.store import ScheduledJob
from hearth_nb.settings import NbSettings


async def run_connection_scope_fixture(data_dir: Path, fixture: dict) -> str:
    owner = str(fixture["owner_chat"])
    now = datetime(2026, 1, 2, 8, tzinfo=timezone.utc).timestamp()
    notices = []
    calls = []

    def mail_boundary(args, **kwargs):
        calls.append(json.loads(kwargs["input"])["scope"])
        return SimpleNamespace(returncode=0, stdout='{"messages":[]}', stderr="")

    async def run(job):
        assert job.chat_id == owner
        assert runtime.OsascriptMailBackend().list_recent(limit=1, mailbox="", since_hours=0).permission == "denied"
        return ScheduledRunResult("Scheduled check finished", False)

    async def deliver(chat_id, body):
        notices.append((chat_id, body))

    scope_file = data_dir / "connection-scopes.json"
    selected = fixture["selected"]
    scope_file.write_text(json.dumps({"email": selected}))
    settings = NbSettings(HEARTH_DATA_DIR=data_dir, HEARTH_HEARTH_DB="")
    with (
        patch.dict(os.environ, HEARTH_NB_CONNECTION_SCOPES="1"),
        patch("hearth_nb.settings.get_settings", return_value=settings),
        patch("hearth_nb.connection_scopes.get_settings", return_value=settings),
        patch.object(runtime, "sys", SimpleNamespace(platform="darwin")),
        patch.object(runtime, "subprocess", SimpleNamespace(run=mail_boundary)),
    ):
        service = ScheduledTaskService(data_dir, runner=run, deliver=deliver, clock=lambda: now)
        created = int((now - 3600) * 1000)
        job = service._store.add(owner, ScheduledJob(
            id="", chat_id=owner, cron_expr="0 8 * * *", schedule_text="daily",
            request_text="Check synthetic mail", tz="UTC", last_fired_slot_ms=None,
            created_at_ms=created, updated_ms=created,
        ), now_ms=created)
        assert runtime.OsascriptMailBackend().list_recent(limit=1, mailbox="", since_hours=0).permission == "granted"
        assert calls == [selected]
        scope_file.write_text("{}")
        await service.tick()
        restarted = ScheduledTaskService(data_dir, runner=run, deliver=deliver, clock=lambda: now + 86400)
        paused = restarted._store.get(job.id)
        assert paused is not None and paused.paused_until_ms == -1 and paused.last_fired_slot_ms == int(now * 1000)
        await restarted.tick()
        assert calls == [selected]
        assert [chat_id for chat_id, _ in notices] == [owner]
        return notices[0][1]
