"""Hermetic saved-choice checks for native reads and scheduled Mail."""

import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch


async def run_connection_scope_fixture(data_dir: Path, fixture: dict) -> str:
    if fixture.get("whole_calendar_read"):
        # The eval runner replaces the native reader globally to protect real Calendar data.
        # Run the real reader in a fresh process, with only the EventKit edge faked.
        # Keep pytest's checkout paths ahead of any installed Hearth packages.
        result = subprocess.run(
            [sys.executable, "-c",
             "import sys; from pathlib import Path; "
             "from hearth_nb_dev.eval.connection_scope_fixture import _run_whole_calendar_read_fixture; "
             "print(_run_whole_calendar_read_fixture(Path(sys.argv[1])))",
             str(data_dir)],
            capture_output=True, text=True, timeout=20,
            env=dict(os.environ, PYTHONPATH=os.pathsep.join(entry for entry in sys.path if entry)),
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()
    if fixture.get("native_reads"):
        return await _run_native_read_fixture(data_dir)

    # Keep the Calendar subprocess from loading the scheduled Mail runtime.
    from hearth_nb.mail import runtime
    from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
    from hearth_nb.scheduled_tasks.service import ScheduledTaskService
    from hearth_nb.scheduled_tasks.store import ScheduledJob
    from hearth_nb.settings import NbSettings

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


def _run_whole_calendar_read_fixture(data_dir: Path) -> str:
    from hearth_nb.calendar_read import CalendarQuery, EventKitCalendarBackend, format_calendar_reply
    from hearth_nb.settings import reload_settings

    start = datetime(2026, 1, 2, tzinfo=timezone.utc)
    end = datetime(2026, 1, 3, tzinfo=timezone.utc)
    query = CalendarQuery(start, end, "tomorrow", False)
    scope_file = data_dir / "connection-scopes.json"
    flag = "HEARTH_NB_CALENDAR_WHOLE_READ_ENABLED"
    authorization = 3
    authorization_checks = []
    opened = []
    searches = []

    def event(title):
        return SimpleNamespace(
            title=lambda: title, startDate=lambda: SimpleNamespace(timeIntervalSince1970=start.timestamp),
            endDate=lambda: SimpleNamespace(timeIntervalSince1970=end.timestamp),
            organizer=lambda: None, attendees=list, URL=lambda: None, location=lambda: None,
            notes=lambda: None, isAllDay=lambda: True, availability=lambda: 0,
        )

    events = {"selected": event("Synthetic workshop"), "other": event("Synthetic meeting")}

    def search(calendars):
        searches.append(calendars)
        return list(events.values()) if calendars is None else [events[key] for key in calendars]

    store = SimpleNamespace(
        calendarWithIdentifier_=lambda identifier: identifier if identifier in events else None,
        predicateForEventsWithStartDate_endDate_calendars_=lambda _start, _end, calendars: calendars,
        eventsMatchingPredicate_=search,
    )

    def allocate():
        opened.append(True)
        return SimpleNamespace(init=lambda: store)

    def authorization_status(entity):
        authorization_checks.append(entity)
        return authorization

    eventkit = SimpleNamespace(
        EKEventStore=SimpleNamespace(authorizationStatusForEntityType_=authorization_status, alloc=allocate),
        EKEventAvailabilityFree=1,
    )
    foundation = SimpleNamespace(NSDate=SimpleNamespace(dateWithTimeIntervalSince1970_=float))

    backend = EventKitCalendarBackend()

    def ask():
        return format_calendar_reply(query, backend.list_events(start=start, end=end))

    def assert_disconnected(saved):
        if saved is None:
            scope_file.unlink(missing_ok=True)
        else:
            scope_file.write_text(saved)
        authorization_checks.clear()
        opened.clear()
        searches.clear()
        reply = ask()
        assert "Choose a Mac calendar in Connections" in reply, reply
        assert not authorization_checks and not opened and not searches
        assert (scope_file.read_text() if scope_file.exists() else None) == saved

    try:
        with (
            patch.dict(os.environ, HEARTH_DATA_DIR=str(data_dir), HEARTH_NB_CONNECTION_SCOPES="1"),
            patch.dict(sys.modules, EventKit=eventkit, Foundation=foundation),
            patch.object(sys, "platform", "darwin"),
        ):
            reload_settings()
            os.environ.pop(flag, None)
            connected = '{"calendar": true}'
            assert_disconnected(connected)

            os.environ[flag] = "1"
            reply = ask()
            assert "Synthetic workshop" in reply and "Synthetic meeting" in reply, reply
            assert scope_file.read_text() == connected

            for saved in ('{}', None, '{"calendar": false}', '{"calendar": 1}', '{"calendar": "true"}', '{'):
                assert_disconnected(saved)

            scope_file.write_text(connected)
            for authorization in (2, 4):  # Denied and write-only.
                reply = ask()
                assert "System Settings" in reply and "Synthetic" not in reply, reply
                assert not opened and not searches and scope_file.read_text() == connected
            authorization = 3

            scope_file.write_text('{"calendar": {"id": "selected"}}')
            reply = ask()
            assert "Synthetic workshop" in reply and "Synthetic meeting" not in reply, reply

            scope_file.write_text('{"calendar": {"id": "stale"}}')
            searches.clear()
            reply = ask()
            assert "Choose a Mac calendar in Connections" in reply and not searches, reply

            with patch.dict(os.environ, HEARTH_NB_CONNECTION_SCOPES="0"):
                assert_disconnected(connected)
    finally:
        reload_settings()

    return "Whole Calendar reads require saved consent and full read access."
