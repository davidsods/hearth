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
    if fixture.get("native_reads"):
        return await _run_native_read_fixture(data_dir)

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

            event_store.authorizationStatusForEntityType_.return_value = 2
            assert "System Settings" in await ask()
            event_store.alloc.assert_not_called()
            store.fetchRemindersMatchingPredicate_completion_.assert_not_called()

            for status in (3, 4):
                event_store.reset_mock()
                event_store.authorizationStatusForEntityType_.return_value = status
                connected_reply = await ask()
                assert connected_reply == "Your open Apple Reminders:\n- Water the synthetic basil"
                store.fetchRemindersMatchingPredicate_completion_.assert_called_once()

            event_store.reset_mock()
            scope_file.write_text('{"reminders": false}')
            assert await ask() == hint
            assert not event_store.mock_calls
            return connected_reply
    finally:
        reload_settings()


async def _run_native_read_fixture(data_dir: Path) -> str:
    import subprocess
    import sys
    from unittest.mock import Mock

    from hearth_nb.contacts.runtime import list_contacts, read_me_relations, run_find_contact
    from hearth_nb.settings import reload_settings
    from hearth_nb.tools.apple_notes import ReadAppleNoteTool, SearchAppleNotesTool

    contact = SimpleNamespace(
        givenName=lambda: "Synthetic", familyName=lambda: "Person",
        nickname=lambda: "", organizationName=lambda: "",
        identifier=lambda: "fixture-person", phoneNumbers=list, emailAddresses=list,
        postalAddresses=list, birthday=lambda: None, relations=list,
    )
    relation = SimpleNamespace(label=lambda: "sister", value=lambda: SimpleNamespace(name=lambda: "Synthetic Person"))
    store = SimpleNamespace(
        unifiedContactsMatchingPredicate_keysToFetch_error_=Mock(return_value=([contact], None)),
        enumerateContactsWithFetchRequest_error_usingBlock_=Mock(
            side_effect=lambda request, error, visit: visit(contact, None)
        ),
        unifiedMeContactWithKeysToFetch_error_=Mock(
            return_value=(SimpleNamespace(contactRelations=lambda: [relation]), None)
        ),
    )
    allocate = Mock(return_value=SimpleNamespace(init=lambda: store))
    contacts = SimpleNamespace(
        CNContactStore=SimpleNamespace(alloc=allocate, authorizationStatusForEntityType_=lambda entity: 3),
        CNEntityTypeContacts=0,
        CNContact=SimpleNamespace(predicateForContactsMatchingName_=str),
        CNContactFetchRequest=SimpleNamespace(alloc=lambda: SimpleNamespace(initWithKeysToFetch_=tuple)),
        **{f"CNContact{key}Key": key for key in (
            "Identifier", "GivenName", "FamilyName", "Nickname", "OrganizationName", "PhoneNumbers",
            "EmailAddresses", "PostalAddresses", "Birthday", "Relations",
        )},
    )
    note_title = "Synthetic Note"
    note_text = "Synthetic note body"
    note_id = "fixture-note"

    def notes_boundary(command, **kwargs):
        assert command[0] == "/usr/bin/osascript"
        args = json.loads(command[-1])
        if args == {"id": note_id}:
            payload = {"text": note_text, "truncated": False}
        else:
            assert args.get("query") == note_title and args.keys() <= {"query", "limit"}
            payload = {"locked": 0, "rows": [{
                "id": note_id, "title": note_title, "folder": "Fixture",
                "modified_date": "2026-01-02", "snippet": note_text,
            }]}
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    notes = Mock(side_effect=notes_boundary)
    run_process = subprocess.run

    def run_with_notes_spy(command, **kwargs):
        if Path(command[0]).name == "osascript":
            return notes(command, **kwargs)
        return run_process(command, **kwargs)

    search = SearchAppleNotesTool()
    read = ReadAppleNoteTool()
    scope_file = data_dir / "connection-scopes.json"
    settings_env = {
        "HEARTH_DATA_DIR": str(data_dir),
        "HEARTH_NB_CONTACTS_ENABLED": "1",
        "HEARTH_NB_APPLE_NOTES_ENABLED": "1",
    }

    async def assert_disconnected(choices: dict) -> None:
        saved = json.dumps(choices)
        scope_file.write_text(saved)
        allocate.reset_mock()
        notes.reset_mock()
        contacts_reply = "Connect Contacts in Connections, then ask again."
        notes_reply = "Connect Apple Notes in Connections, then ask again."
        assert run_find_contact("Synthetic Person", ("email",)) == contacts_reply, "Disconnected Contacts lookup"
        listing = list_contacts()
        assert (listing.permission, listing.detail, listing.matches) == ("denied", contacts_reply, ())
        assert read_me_relations() is None
        for result in (await search.execute(query=note_title), await read.execute(id=note_id)):
            assert result.is_error and result == notes_reply
        allocate.assert_not_called()
        notes.assert_not_called()
        assert scope_file.read_text() == saved

    try:
        with patch.dict(os.environ, settings_env):
            reload_settings()
            with (
                patch.dict(sys.modules, Contacts=contacts),
                patch.object(sys, "platform", "darwin"),
                patch.object(subprocess, "run", run_with_notes_spy),
            ):
                for scopes in ("0", "1"):
                    with patch.dict(os.environ, HEARTH_NB_CONNECTION_SCOPES=scopes):
                        await assert_disconnected({"contacts": 1, "apple_notes": "true"})
                        saved = json.dumps({"contacts": True, "apple_notes": True})
                        scope_file.write_text(saved)
                        assert "Synthetic Person" in run_find_contact("Synthetic Person", ("email",))
                        assert [card.display_name for card in list_contacts().matches] == ["Synthetic Person"]
                        assert [row.value().name() for row in read_me_relations()] == ["Synthetic Person"]
                        result = await search.execute(query=note_title)
                        assert not result.is_error and note_title in result and note_id in result
                        result = await read.execute(id=note_id)
                        assert not result.is_error and result == note_text
                        assert scope_file.read_text() == saved
                        await assert_disconnected({})
    finally:
        reload_settings()

    return "Contacts and Apple Notes only read with saved choices."
