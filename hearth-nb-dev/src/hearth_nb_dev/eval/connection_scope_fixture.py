"""Hermetic connection changes through the normal runtime boundaries."""

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from hearth_nb.mail import runtime
from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
from hearth_nb.scheduled_tasks.service import ScheduledTaskService
from hearth_nb.scheduled_tasks.store import ScheduledJob
from hearth_nb.settings import NbSettings


async def run_connection_scope_fixture(data_dir: Path, fixture: dict) -> str:
    if fixture.get("source") == "reminders":
        return await _run_reminders_fixture(data_dir)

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


async def _run_reminders_fixture(data_dir: Path) -> str:
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.config.schema import Config

    from hearth_nb.app import load_settings
    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.settings import reload_settings
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn.handlers.reminder_early import ReminderEarlyHandler
    from hearth_nb.turn_policy import TurnRoute

    event_store = Mock()
    event_store.authorizationStatusForEntityType_.return_value = 3
    store = event_store.alloc.return_value.init.return_value

    def fetch(_predicate, completion):
        completion([SimpleNamespace(title=lambda: "Water the synthetic basil")])

    store.fetchRemindersMatchingPredicate_completion_.side_effect = fetch
    eventkit = SimpleNamespace(EKEventStore=event_store)
    handler = ReminderEarlyHandler()
    prompt = "what's on my reminders?"
    scope_file = data_dir / "connection-scopes.json"

    async def ask(chat_id: str = "123") -> str:
        ctx = TurnContext(
            user_text=prompt, settings=load_settings(), config=Config(), chat_id=chat_id,
            trace_channel="telegram", history=None, turn_route=TurnRoute(), provider=None,
            registry=ToolRegistry(), approval_gate=None, state=TurnIntegrityState(prompt),
            prior_messages=None, channel_deliveries=None, system_prompt=None, model_user_text=None,
            doc_view=None, file_context=None, source_message_id=None, reply_target_text=None,
            user_id="123",
        )
        assert handler.match(ctx), "The normal reminder handler did not claim the Apple listing request"
        result = await handler.handle(ctx)
        assert result and result.reply
        return result.reply

    hint = "Connect Apple Reminders in Connections, then ask again."
    try:
        with (
            patch.dict(os.environ, HEARTH_DATA_DIR=str(data_dir), HEARTH_NB_CONNECTION_SCOPES="1",
                       HEARTH_NB_APPLE_REMINDERS_ENABLED="1", HEARTH_NB_REMINDERS_ENABLED="0",
                       HEARTH_NB_FOLLOW_THROUGH_ENABLED="0"),
            patch.dict(sys.modules, EventKit=eventkit),
        ):
            reload_settings()
            assert await ask() == hint
            for malformed in ('{"reminders":', '{"reminders": "true"}'):
                scope_file.write_text(malformed)
                assert await ask() == hint
            assert not event_store.mock_calls

            scope_file.write_text('{"reminders": true}')
            assert await ask("-100123") == "Ask in a private chat to see your Apple Reminders."
            assert not event_store.mock_calls

            event_store.authorizationStatusForEntityType_.return_value = 4
            assert "System Settings" in await ask()
            store.fetchRemindersMatchingPredicate_completion_.assert_not_called()

            event_store.authorizationStatusForEntityType_.return_value = 3
            connected_reply = await ask()
            store.fetchRemindersMatchingPredicate_completion_.assert_called()

            event_store.reset_mock()
            scope_file.write_text('{"reminders": false}')
            assert await ask() == hint
            assert not event_store.mock_calls
            return connected_reply
    finally:
        reload_settings()
