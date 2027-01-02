"""Replay Mac helper actions with synthetic sources and a fixed clock."""

import asyncio
import json
import os
from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/New_York")
CHAT = "synthetic-chat"


async def _replay_ideas(script, data_dir, settings):
    from hearth_nb import calendar_read, mac_checks
    from hearth_nb.mail import runtime as mail
    from hearth_nb.settings import get_settings

    now = datetime.fromisoformat(script["at"]).replace(tzinfo=ZONE)
    events = []
    for days, title in enumerate(script["meetings"], 1):
        start = now + timedelta(days=days)
        events.append(calendar_read.CalendarEvent(title, start, start + timedelta(minutes=30)))
    rows = tuple(mail.MailMessageRow(str(i), "Test Sender", subject, now.isoformat(), mailbox=mailbox)
                 for i, (subject, mailbox) in enumerate(script["mail"].items(), 1))
    scopes = {"calendar": {"id": "synthetic"}, "email": {"account": "test", "path": ["Projects"]}}
    (data_dir / "connection-scopes.json").write_text(json.dumps(scopes))

    before = {p.name: p.read_bytes() for p in data_dir.iterdir()}
    calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend(events))
    mail.set_mail_backend_for_tests(mail.FakeMailBackend(rows))
    try:
        with (
            patch.dict(os.environ, {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_NB_CONNECTION_SCOPES": "1",
                                    "HEARTH_NB_DAY_ONE_IDEAS_ENABLED": "1"}),
            patch.object(mac_checks, "clock", now.timestamp),
            patch.object(mac_checks, "local_zone", lambda: ZONE),
        ):
            get_settings.cache_clear()
            result = await mac_checks.handle(settings, {"action": "day_one_ideas"})
    finally:
        calendar_read.set_calendar_backend_for_tests(None)
        mail.reset_mail_backend_for_tests()
        get_settings.cache_clear()
    ideas = result["ideas"]
    assert 3 <= len(ideas) <= 5 and all(idea["text"] and idea["draft"] for idea in ideas), ideas
    for text, draft in script["expected"].items():
        assert any(text in idea["text"] and draft in idea["draft"] for idea in ideas), ideas
    assert all(text not in json.dumps(ideas) for text in script["never_shown"]), ideas
    assert {p.name: p.read_bytes() for p in data_dir.iterdir()} == before


async def _replay_starter_preview(data_dir, script):
    """Use the Mac helper with one selected calendar and a header-only mailbox."""
    from hearth_nb import calendar_read, mac_checks
    from hearth_nb.mail import runtime as mail
    from hearth_nb.settings import reload_settings

    reads = []

    class Calendar(calendar_read.FakeCalendarBackend):
        def list_events(self, **kwargs):
            reads.append("calendar")
            return super().list_events(**kwargs)

    class HeaderMailbox:
        def list_recent(self, *, limit, mailbox, since_hours):
            reads.append("email")
            assert mailbox == "Projects", mailbox
            return mail.MailListResult(tuple(
                mail.MailMessageRow(str(i), sender, "Project notes", "", False, "")
                for i, sender in enumerate(script["senders"])
            ), "granted")

    scopes = data_dir / "connection-scopes.json"
    now = datetime.now(ZONE)
    meetings = [calendar_read.CalendarEvent("Weekly planning", now + timedelta(days=d),
                 now + timedelta(days=d, minutes=30)) for d in (1, 8)]
    calendar_read.set_calendar_backend_for_tests(Calendar(meetings))
    mail.set_mail_backend_for_tests(HeaderMailbox())
    try:
        with patch.dict(os.environ, {
            "HEARTH_DATA_DIR": str(data_dir),
            "HEARTH_HEARTH_DB": str(data_dir / "hearth.db"),
            "HEARTH_NB_CONNECTION_SCOPES": "1",
            "HEARTH_USER_TIMEZONE": ZONE.key,
        }):
            os.environ.pop("HEARTH_NB_MAC_CHECKS_ENABLED", None)
            reload_settings()

            async def preview(chat):
                payload = json.dumps({"chat": chat, "action": "starter_preview"})
                return json.loads(await asyncio.to_thread(mac_checks.run_cli, payload))["reply"]

            choices = {"calendar": {"id": "synthetic", "label": "Work"},
                       "email": {"account": "Test", "path": ["Projects"]},
                       "starterPreviewChat": CHAT}
            scopes.write_text(json.dumps({"starterPreviewChat": CHAT}))
            assert await preview(CHAT) == ""
            assert not reads

            for omitted, selected in (("calendar", "email"), ("email", "calendar")):
                reads.clear()
                scopes.write_text(json.dumps(choices | {omitted: None}))
                before = {p.name: p.read_bytes() for p in data_dir.iterdir()}
                reply = await preview(CHAT)
                expected = "new mail" if selected == "email" else "what's on your calendar"
                unexpected = "what's on your calendar" if selected == "email" else "new mail"
                assert expected in reply and unexpected not in reply, reply
                assert set(reads) == {selected}
                reads.clear()
                assert await preview("another-chat") == ""
                assert not reads
                assert {p.name: p.read_bytes() for p in data_dir.iterdir()} == before

            scopes.write_text(json.dumps(choices))
            before = {p.name: p.read_bytes() for p in data_dir.iterdir()}
            reply = await preview(CHAT)
            assert 3 <= len(reply.splitlines()) <= 5, reply
            assert all(phrase in reply for phrase in script["suggestions"]), reply
            assert await preview("another-chat") == ""
            with patch.dict(os.environ, {"HEARTH_NB_CONNECTION_SCOPES": "0"}):
                assert await preview(CHAT) == ""
            assert {p.name: p.read_bytes() for p in data_dir.iterdir()} == before
    finally:
        mail.reset_mail_backend_for_tests()
        calendar_read.set_calendar_backend_for_tests(None)
        reload_settings()


async def _replay_starter_activation(data_dir):
    """Drive the native helper and read the same card snapshot as the Mac app."""
    from hearth_nb import calendar_read, mac_checks
    from hearth_nb.settings import reload_settings

    with TemporaryDirectory(dir=data_dir) as directory:
        root = Path(directory)
        scopes = root / "connection-scopes.json"
        choices = {"starterPreviewChat": CHAT, "calendar": {"id": "synthetic", "label": "Work"}}
        env = {"HEARTH_DATA_DIR": directory, "HEARTH_HEARTH_DB": str(root / "hearth.db"),
               "HEARTH_NB_CONNECTION_SCOPES": "1",
               "HEARTH_USER_TIMEZONE": ZONE.key}

        async def action(name, chat=CHAT, **fields):
            payload = json.dumps({"action": name, "chat": chat, **fields})
            return json.loads(await asyncio.to_thread(mac_checks.run_cli, payload))

        def files():
            return {p.name: p.read_bytes() for p in root.iterdir() if p != scopes}

        def card(state):
            shown = json.loads((root / mac_checks.SNAPSHOT).read_text())
            [entry] = shown["checks"]
            [saved] = mac_checks.CheckStore(root).all()
            assert (entry["chat"], entry["state"], entry["can_resume"]) == (CHAT, state, state == "paused")
            assert (saved.chat, saved.state, saved.calendar_id, saved.at, saved.before) == (
                CHAT, state, "synthetic", "19:00", "09:00")
            assert all(text in entry["summary"] for text in ("Work", "7:00 PM", "9:00 AM"))
            assert not shown["updates"]
            return entry, saved

        calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([]))
        try:
            with patch.dict(os.environ, env):
                os.environ.pop("HEARTH_NB_MAC_CHECKS_ENABLED", None)
                reload_settings()
                scopes.write_text(json.dumps(choices | {"calendar": None}))
                assert "starter" not in await action("starter_preview")
                scopes.write_text(json.dumps(choices))
                before = files()
                preview = await action("starter_preview")
                assert "starter" in preview, "Selected calendars should offer an actionable early-meeting check"
                offer = preview["starter"]
                assert all(text in offer["summary"] for text in ("Work", "7:00 PM", "9:00 AM"))
                assert files() == before, "Skipping the preview must leave nothing scheduled"

                pick = {"suggestion": offer["suggestion"], "calendar_id": offer["calendar_id"]}

                async def refused(reason, chat=CHAT, **fields):
                    result = await action("starter_activate", chat, **(pick | fields))
                    assert reason in result["reply"], result
                    assert files() == before

                await refused("Choose the early-meeting check", suggestion="mail")
                await refused("Open the starter suggestions in this chat", chat="other-chat")
                scopes.write_text(json.dumps(choices | {"starterPreviewChat": None}))
                await refused("Open the starter suggestions in this chat")
                scopes.write_text(json.dumps(choices | {"calendar": None}))
                await refused("Choose a calendar")
                scopes.write_text(json.dumps(choices | {"calendar": {"id": "other", "label": "Work"}}))
                await refused("calendar choice changed")
                scopes.write_text(json.dumps(choices))
                with patch.dict(os.environ, {"HEARTH_NB_MAC_CHECKS_ENABLED": "0"}):
                    await refused("Checks are off")

                assert (await action("starter_activate", **pick))["outcome"] == "changed"
                on = card("on")
                assert (await action("starter_activate", **pick))["outcome"] == "unchanged"
                assert card("on") == on
                await action("pause")
                paused = card("paused")
                assert (await action("starter_activate", **pick))["outcome"] == "unchanged"
                assert card("paused") == paused
                await action("resume")
                card("on")
        finally:
            calendar_read.set_calendar_backend_for_tests(None)
            reload_settings()


def replay_weekday_reminder(data_dir, script):
    """Seed SQLite and return the scheduler's first due snapshot for native refresh."""
    import sqlite3
    from contextlib import closing
    from types import SimpleNamespace

    from hearth_nb import calendar_read, mac_checks, mac_debug, status_cli
    from hearth_nb.store.db import drop_hearth_db_handle

    db = data_dir / "hearth.db"
    snapshot = data_dir / "mac-checks.json"
    # The legacy calendar row and the confirmed reminder are both due on Friday.
    thursday, friday = "2030-01-10", "2030-01-11"
    task = script["task"] + " " + script["secret"] + " " + "basil " * 30 + "tail-marker"
    reminder = dict(state="pending", task=task, at="09:00", next_day=thursday)
    calendar = dict(chat="legacy", state="on", at="09:00", before="09:00",
                    calendar_id="synthetic", calendar="Synthetic", next_day=friday, done_day="", retry_at=0, note="")
    start = datetime(2030, 1, 12, 8, 30, tzinfo=ZONE)

    with patch.dict(os.environ, {
        "HEARTH_HEARTH_DB": str(db), "HEARTH_DATA_DIR": str(data_dir),
        "HEARTH_NB_CONNECTION_SCOPES": "1",
    }), closing(sqlite3.connect(db)) as conn:
        from hearth_nb.settings import get_settings

        get_settings.cache_clear()
        settings = SimpleNamespace(data_dir=data_dir, ollama_base_url="http://localhost",
                                   ollama_model="synthetic", ollama_num_ctx=4096)
        calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([
            calendar_read.CalendarEvent("Standup", start, start + timedelta(minutes=30)),
        ]))
        try:
            with conn:
                conn.execute("CREATE TABLE mac_checks (chat TEXT PRIMARY KEY, body TEXT NOT NULL)")
                conn.execute("INSERT INTO mac_checks VALUES (?, ?)", ("legacy", json.dumps(calendar)))
            (data_dir / "connection-scopes.json").write_text(json.dumps({"calendar": {"id": "synthetic"}}))

            def tick(day_time):
                now = datetime.fromisoformat(day_time).replace(tzinfo=ZONE)
                with patch.object(mac_checks, "clock", now.timestamp), patch.object(mac_checks, "local_zone", lambda: ZONE):
                    mac_checks.tick(settings)
                    mac_checks.tick(settings)
                return json.loads(snapshot.read_text())

            def saved(chat):
                return conn.execute("SELECT body FROM mac_weekday_reminders WHERE chat=?", (chat,)).fetchone()[0]

            # Open the real store first so the new table is created by the scheduler.
            os.environ["HEARTH_NB_MAC_CHECKS_ENABLED"] = "1"
            tick(thursday + "T08:00")
            assert conn.execute("SELECT name FROM sqlite_master WHERE name='mac_weekday_reminders'").fetchone(), (
                "The Mac scheduler must have a store for weekday reminders"
            )
            with conn:
                conn.executemany("INSERT INTO mac_weekday_reminders VALUES (?, ?)", [
                    ("first", json.dumps(reminder)), ("corrupt", "{unreadable"),
                ])
            assert tick(thursday + "T09:00")["updates"] == []
            assert json.loads(saved("first")) == reminder

            # Model confirmation by seeding the confirmed row. This slice starts at delivery.
            reminder.update(state="confirmed", next_day=friday)
            with conn:
                conn.execute("UPDATE mac_weekday_reminders SET body=? WHERE chat='first'", (json.dumps(reminder),))
            assert tick(friday + "T08:59:59")["updates"] == []
            assert json.loads(saved("first")) == reminder

            os.environ.pop("HEARTH_NB_MAC_CHECKS_ENABLED")
            [legacy] = tick(friday + "T09:00")["updates"]
            assert legacy["chat"] == "legacy" and "Standup" in legacy["text"]
            assert json.loads(saved("first")) == reminder
            os.environ["HEARTH_NB_MAC_CHECKS_ENABLED"] = "0"
            assert tick(friday + "T09:01")["updates"] == [legacy]
            assert json.loads(saved("first")) == reminder

            os.environ["HEARTH_NB_MAC_CHECKS_ENABLED"] = "1"
            for when in ("2030-01-12T09:00", "2030-01-13T09:00", "2030-01-14T08:59:59"):
                assert tick(when)["updates"] == [legacy]
                assert json.loads(saved("first")) == reminder

            shown = tick("2030-01-14T09:00")
            [first] = [u for u in shown["updates"] if u["chat"] == "first"]
            assert shown["updates"] == [legacy, first]
            assert first["text"].startswith("Reminder: " + script["task"])
            assert script["secret"] not in first["text"] and "tail-marker" not in first["text"]
            assert "<REDACTED>" in first["text"] and len(first["text"].removeprefix("Reminder: ")) <= 120
            assert json.loads(saved("first"))["next_day"] == "2030-01-15"
            native_snapshot = snapshot.read_bytes()

            tuesday = tick("2030-01-15T09:00")
            [second] = [u for u in tuesday["updates"] if u["id"] not in {legacy["id"], first["id"]}]
            assert second["chat"] == "first" and second["text"] == first["text"]
            assert tuesday["updates"] == [legacy, first, second]
            assert json.loads(saved("first"))["next_day"] == "2030-01-16"
            assert saved("corrupt") == "{unreadable"
            assert [card["chat"] for card in tuesday["checks"]] == ["legacy"]

            with patch.object(status_cli, "read_launchd_snapshot", status_cli.LaunchdSnapshot):
                debug = mac_debug.report(settings)
            assert [card["Check"] for card in debug["checks"]] == ["Early meeting"]
            assert debug["delivery"]["Backlog"] == "1 not in chat yet"
            assert script["task"] not in json.dumps(debug)
            return native_snapshot, first
        finally:
            calendar_read.set_calendar_backend_for_tests(None)
            drop_hearth_db_handle(db)
            get_settings.cache_clear()


def seed_confirmed_reminders(conn, other_chat, task, other_task):
    conn.execute("CREATE TABLE mac_weekday_reminders (chat TEXT PRIMARY KEY NOT NULL, body TEXT NOT NULL)")
    conn.executemany("INSERT INTO mac_weekday_reminders VALUES (?, ?)", [
        (chat, json.dumps(dict(state="confirmed", task=label, at="09:00", next_day=day)))
        for chat, label, day in [("first", task, "2030-01-10"), (other_chat, other_task, "2030-01-11")]
    ])


def run_typed_reminder_helper():
    """Native harness subprocess, using the same helper and scheduler as the app."""
    import sys

    from hearth_nb import mac_checks
    from hearth_nb.app import load_settings

    payload = sys.stdin.read()
    day, hour = map(int, sys.argv[1:])
    now = datetime(2030, 1, day, hour, tzinfo=mac_checks.local_zone())
    with patch.object(mac_checks, "clock", now.timestamp):
        if json.loads(payload) is None:
            mac_checks.tick(load_settings())
            print("{}")
        else:
            print(mac_checks.run_cli(payload))


async def replay_typed_reminder(data_dir, script, settings):
    import sqlite3
    from contextlib import closing
    from uuid import uuid4

    import httpx

    from hearth_nb import mac_checks
    from hearth_nb.settings import reload_settings
    from hearth_nb.store.db import drop_hearth_db_handle

    db = data_dir / "hearth.db"
    settings = replace(settings, data_dir=data_dir, ollama_base_url="http://localhost:1")
    first, other, calendar_chat = "first", "other", "calendar"
    scopes = data_dir / "connection-scopes.json"
    chosen = json.dumps({"calendar": {"id": "synthetic", "label": "Test calendar"}})
    early = "Tell me the night before if my first meeting starts before 9 AM"
    change = "Check for the early meeting at 8 PM instead"
    incomplete = "Tell me the night before if my first meeting starts early"

    async def classify(_transport, request):
        prompt = json.loads(request.content)["messages"][-1]["content"].split("Message: ", 1)[-1]
        fields = {
            early: ("create", "", "09:00"),
            change: ("change", "20:00", ""),
            incomplete: ("create", "", ""),
        }
        operation, check_time, cutoff = fields.get(prompt, ("none", "", ""))
        return httpx.Response(200, json={"message": {"content": json.dumps({
            "operation": operation, "check_time": check_time, "meeting_before": cutoff,
        })}})
    previous = {}
    now = datetime(2030, 1, 10, 8, tzinfo=mac_checks.local_zone())

    async def say(text, chat=first, *, preceding=None):
        turn = str(uuid4())
        payload = {"action": "say", "chat": chat, "text": text, "turn_id": turn,
                   "previous_turn_id": previous.get(chat) if preceding is None else preceding}
        result = await mac_checks.handle(settings, payload)
        previous[chat] = turn
        return result["reply"]

    def saved():
        with closing(sqlite3.connect(db)) as conn:
            return {chat: json.loads(body) for chat, body in
                    conn.execute("SELECT chat, body FROM mac_weekday_reminders")}

    def updates():
        mac_checks.tick(settings)
        mac_checks.tick(settings)
        return json.loads((data_dir / mac_checks.SNAPSHOT).read_text())["updates"]

    with (patch.dict(os.environ, {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_HEARTH_DB": str(db),
                                  "HEARTH_NB_CONNECTION_SCOPES": "1", mac_checks.FLAG: "1"}),
          patch.object(httpx.AsyncHTTPTransport, "handle_async_request", classify),
          patch.object(mac_checks, "clock", lambda: now.timestamp())):
        reload_settings()
        try:
            assert "What time" in await say("Remind me on weekdays to " + script["task"])
            proposal = await say(script["request"])
            assert "9:00 AM" in proposal and script["task"] in proposal and "Say yes" in proposal
            first_proposal = previous[first]
            pending = saved()
            assert pending[first]["state"] == "pending"
            assert await say("yes", other, preceding=first_proposal) == ""
            assert "no confirmed reminder" in (await say("list reminders")).lower()
            assert "no current proposal" in (await say("yes")).lower()
            assert saved() == pending
            assert updates() == []
            assert "short task" in await say("Remind me on weekdays at 9 AM")
            assert "no current proposal" in (await say("yes")).lower()

            scopes.write_text(chosen)
            assert "weekday reminder is waiting" in await say(early)
            assert "no current proposal" in (await say("yes")).lower()
            assert saved() == pending

            assert "off until" in await say(early, calendar_chat)
            assert "early-meeting check is waiting" in await say(script["request"], calendar_chat)
            assert "no current proposal" in (await say("yes", calendar_chat)).lower()
            assert "off until" in await say(early, calendar_chat)
            assert "How early" in await say(incomplete, calendar_chat)
            assert "no current proposal" in (await say("yes", calendar_chat)).lower()
            assert "off until" in await say(early, calendar_chat)
            scopes.write_text("{}")
            assert "Choose a calendar" in await say(early, calendar_chat)
            scopes.write_text(chosen)
            assert "no current proposal" in (await say("yes", calendar_chat)).lower()
            shown = json.loads((data_dir / mac_checks.SNAPSHOT).read_text())
            assert [(check["chat"], check["state"]) for check in shown["checks"]] == [(calendar_chat, "proposed")]
            assert saved() == pending

            assert "off until" in await say(early, calendar_chat)
            assert "It's on" in await say("yes", calendar_chat)
            assert "Say yes" in await say(script["request"], calendar_chat)
            assert "Updated" in await say(change, calendar_chat)
            assert "no current proposal" in (await say("yes", calendar_chat)).lower()
            assert saved()[calendar_chat]["state"] == "pending"
            assert "removed" in (await mac_checks.handle(settings, {
                "action": "remove", "chat": calendar_chat,
            }))["reply"]
            assert "Say yes" in await say(script["request"], calendar_chat)
            assert "left the reminder off" in await say("no", calendar_chat)

            assert "Say yes" in await say(script["request"])
            approved_proposal = previous[first]
            assert "confirmed" in (await say("yes")).lower()
            confirmed = saved()
            assert set(confirmed) == {first} and confirmed[first]["state"] == "confirmed"
            assert await say("yes", preceding=approved_proposal) == ""
            assert saved() == confirmed
            assert "already has" in await say("Remind me on weekdays at 10 AM to stretch")
            assert await say("yes") == ""
            assert saved() == confirmed

            now = now.replace(hour=9)
            sent = updates()
            assert [(row["chat"], row["text"]) for row in sent] == [(first, f"Reminder: {script['task']}")]
            assert script["task"] in await say("list reminders")
            assert "Stopped" in await say("stop reminder " + script["task"])
            assert "no confirmed reminder" in (await say("list reminders")).lower()
            assert saved() == {}
            now += timedelta(days=1)
            assert updates() == sent
        finally:
            drop_hearth_db_handle(db)
    reload_settings()


async def replay_reminder_controls(data_dir, script, settings):
    import sqlite3
    from contextlib import ExitStack, closing

    import httpx

    from hearth_nb import mac_checks
    from hearth_nb.settings import reload_settings
    from hearth_nb.store.db import drop_hearth_db_handle

    db = data_dir / "hearth.db"
    settings = replace(settings, data_dir=data_dir, ollama_base_url="http://localhost:1")
    task = script["task"]
    other = "second"
    display_task = script["other_task"] + " " + script["secret"] + " " + "more " * 30 + "tail-marker"

    async def no_calendar_command(_transport, request):
        return httpx.Response(200, request=request, json={"message": {"content": json.dumps(
            {"operation": "none", "check_time": "", "meeting_before": ""})}})

    async def say(text, chat="first"):
        return (await mac_checks.handle(settings, {"action": "say", "chat": chat, "text": text}))["reply"]

    def saved():
        return dict(conn.execute("SELECT chat, body FROM mac_weekday_reminders"))

    def due(day):
        now = datetime(2030, 1, day, 9, tzinfo=ZONE)
        store = mac_checks.CheckStore(data_dir)
        store.deliver_reminders(now)
        store.publish(now)
        return json.loads((data_dir / mac_checks.SNAPSHOT).read_text())["updates"]

    with ExitStack() as stack:
        stack.callback(reload_settings)
        stack.enter_context(patch.dict(os.environ, {"HEARTH_HEARTH_DB": str(db)}))
        conn = stack.enter_context(closing(sqlite3.connect(db)))
        stack.enter_context(patch.object(httpx.AsyncHTTPTransport, "handle_async_request", no_calendar_command))
        reload_settings()
        try:
            with conn:
                seed_confirmed_reminders(conn, other, task, display_task)
            before = saved()
            for flag in (None, "0"):
                if flag is None:
                    os.environ.pop(mac_checks.FLAG, None)
                else:
                    os.environ[mac_checks.FLAG] = flag
                assert "off" in await say("list reminders")
                assert "off" in await say("stop reminder basil")
                assert saved() == before

            os.environ[mac_checks.FLAG] = "1"
            listed = await say("list reminders", other)
            assert script["other_task"] in listed and "9:00 AM" in listed
            assert script["secret"] not in listed and "<redacted>" in listed.lower()
            assert task not in listed and "tail-marker" not in listed and len(listed) <= 160
            assert task in await say("list reminders")
            for rejected in script["rejected"]:
                assert "matching confirmed reminder" in await say("stop reminder " + rejected)
            assert "matching confirmed reminder" in await say("stop reminder basil", other)
            assert saved() == before

            past = due(10)
            assert [(u["chat"], u["text"]) for u in past] == [("first", f"Reminder: {task}")]
            after_delivery = saved()
            assert json.loads(after_delivery["first"])["next_day"] == "2030-01-11"
            assert "Stopped" in await say("stop reminder BASIL")
            assert saved() == {other: before[other]}
            assert "no confirmed reminder" in (await say("list reminders")).lower()
            assert "matching confirmed reminder" in await say("stop reminder " + task)
            future = due(11)
            assert [u for u in future if u["chat"] == "first"] == past
            [other_update] = [u for u in future if u["chat"] == other]
            assert other_update["text"].startswith(f"Reminder: {script['other_task']}")
            assert set(saved()) == {other} and json.loads(saved()[other])["next_day"] == "2030-01-14"

            newer = json.dumps(dict(state="pending", task=task, at="10:00", next_day="2030-01-14"))
            with conn:
                conn.execute("INSERT INTO mac_weekday_reminders VALUES (?, ?)", ("first", newer))
            assert "no confirmed reminder" in (await say("list reminders")).lower()
            assert "matching confirmed reminder" in await say("stop reminder " + task)
            assert saved()["first"] == newer
        finally:
            drop_hearth_db_handle(db)


@contextmanager
def use_mac_checks_eval_fixture(metadata, work_dir):
    if typed := metadata.get("mac_typed_reminder"):
        async def replay(settings):
            with TemporaryDirectory(dir=work_dir) as directory:
                await replay_typed_reminder(Path(directory), typed, settings)

        yield replay
        return
    if controls := metadata.get("mac_reminder_controls"):
        async def replay(settings):
            with TemporaryDirectory(dir=work_dir) as directory:
                await replay_reminder_controls(Path(directory), controls, settings)

        yield replay
        return

    if reminder := metadata.get("mac_weekday_reminder"):
        async def replay(_settings):
            with TemporaryDirectory(dir=work_dir) as directory:
                replay_weekday_reminder(Path(directory), reminder)

        yield replay
        return

    if schedule := metadata.get("mac_weekday_schedule"):
        from hearth_nb import mac_checks

        async def replay_schedule(_settings):
            at = schedule["time"]
            for step in schedule["steps"]:
                now = datetime.fromisoformat(step["now"]).replace(tzinfo=ZONE)
                if "first" in step:
                    assert mac_checks.next_weekday_slot(now, at) == step["first"], step
                if "next_day" in step:
                    assert mac_checks.weekday_due(now, at, step["next_day"]) == step["due"], step
                if "advanced" in step:
                    next_day = mac_checks.next_weekday_slot(now, at)
                    assert next_day == step["advanced"], step
                    assert mac_checks.weekday_due(now, at, next_day) is None, step

        yield replay_schedule
        return

    if first_calendar := metadata.get("mac_first_calendar"):
        async def replay(settings):
            await replay_first_calendar(settings, work_dir, first_calendar)

        # The greeting just starts the eval turn. Only the explicit action may scan.
        with patch.dict(os.environ, {"HEARTH_NB_MEMORY_BOOTSTRAP_ENABLED": "0"}):
            yield replay
        return

    script = metadata.get("mac_checks")
    if ideas := metadata.get("mac_day_one_ideas"):
        data_dir = work_dir / "nb-mac-ideas"
        data_dir.mkdir(parents=True, exist_ok=True)

        async def replay(settings):
            await _replay_ideas(ideas, data_dir, replace(settings, data_dir=data_dir))

        yield replay
        return
    if not script:
        yield None
        return

    from hearth_nb import calendar_read, mac_checks, mac_debug, status_cli

    data_dir = work_dir / "nb-mac-checks"
    data_dir.mkdir(parents=True, exist_ok=True)
    if script.get("starter_activation"):
        async def replay_activation(_settings):
            await _replay_starter_activation(data_dir)

        yield replay_activation
        return
    if "starter_preview" in script:
        async def replay_starters(_settings):
            await _replay_starter_preview(data_dir, script["starter_preview"])

        yield replay_starters
        return

    now, responses = [0.0], deque(script.get("structured", ()))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    def calendar(step):
        events = []
        for title, start in step.get("meetings", {}).items():
            begins = datetime.fromisoformat(start).replace(tzinfo=ZONE)
            events.append(calendar_read.CalendarEvent(title, begins, begins + timedelta(minutes=30), declined=title in step.get("declined", ())))
        return calendar_read.FakeCalendarBackend(events, permission=step.get("permission", "granted"))

    def check_debug(settings, expected):
        def stored():
            with mac_checks.CheckStore(settings.data_dir)._db.conn as conn:
                return list(conn.iterdump()), {p.name: p.read_bytes() for p in settings.data_dir.glob("*.json")}

        before, report = stored(), mac_debug.report(settings)
        assert stored() == before, "Reading Debug changed stored data"
        assert not [text for text in script.get("never_shown", ()) if text in json.dumps(report)]
        trace = [e for e in report["events"] if e["run"] == report["events"][-1]["run"]]
        assert [f"{e['step']} {e['outcome']}" for e in trace] == expected.pop("trace"), trace
        assert [e["at"] for e in trace] == sorted(e["at"] for e in trace)
        for section, fields in expected.items():
            shown = report[section][0] if section == "checks" else report[section]
            assert shown | fields == shown, shown

    async def replay(settings):
        """Steps set the clock ``at``, then run one app ``action`` or the background service, then compare what the app shows.

        ``chat`` names another chat, and ``update_chat`` is the only chat with an update. ``calendar: false`` is a skipped connection. ``declined`` lists meeting titles the user declined.
        ``delivery`` is what the app recorded after showing the newest update. ``debug`` compares the Debug panel's report: ``trace`` is
        the newest run in order, the rest are fields. None of ``never_shown`` may appear in it, and reading it may not change anything."""
        with mac_checks.CheckStore(settings.data_dir)._db.conn as conn:  # repeats share one data folder
            conn.execute("DELETE FROM mac_checks")
            conn.execute("DELETE FROM mac_check_updates")
            conn.execute("DELETE FROM mac_check_runs")
        for name in (mac_debug.DELIVERY, mac_checks.SNAPSHOT):
            (settings.data_dir / name).unlink(missing_ok=True)
        submission = None
        for step in script["steps"]:
            now[0] = datetime.fromisoformat(step["at"]).replace(tzinfo=ZONE).timestamp()
            calendar_read.set_calendar_backend_for_tests(calendar(step))
            scopes = {"calendar": {"id": "synthetic", "label": "Work · Test"} if step.get("calendar", True) else None}
            (settings.data_dir / "connection-scopes.json").write_text(json.dumps(scopes))
            reply = ""
            chat = step.get("chat", CHAT)
            if step.get("submit_classified"):
                reply = (await mac_checks.handle(settings, {"chat": chat, "action": "submit", **submission}))["reply"]
                submission = None
            elif "action" in step:
                reply = (await mac_checks.handle(settings, {"chat": chat, **step["action"]}))["reply"]
                if "classified" in step:
                    submission = json.loads(reply) if reply else {}
                    assert submission.get("operation") == step["classified"], submission
                    assert [c.state for c in mac_checks.CheckStore(settings.data_dir).all()] == step["state"]
            else:
                mac_checks.tick(settings)
                mac_checks.tick(settings)
            assert all(phrase in reply for phrase in step.get("reply", ())), reply
            file = settings.data_dir / mac_checks.SNAPSHOT
            shown = json.loads(file.read_text()) if file.exists() else {"checks": [], "updates": []}
            assert [c["state"] for c in shown["checks"]] == step["state"], shown
            assert [u["text"] for u in shown["updates"]] == step.get("updates", []), shown
            if "update_chat" in step:
                assert {u["chat"] for u in shown["updates"]} == {step["update_chat"]}, shown
            note = "".join(c["note"] for c in shown["checks"])
            assert (step["note"] in note) if step.get("note") else not note, note
            if "delivery" in step:
                rows = [{"run": shown["updates"][-1]["run"], "at": now[0] + n, "step": name, **row} for n, (name, row) in enumerate(step["delivery"].items(), 1)]
                (settings.data_dir / mac_debug.DELIVERY).write_text(json.dumps(rows))
            if "debug" in step:
                check_debug(settings, dict(step["debug"]))
        assert not responses, "Unused structured responses"

    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_NB_MAC_CHECKS_ENABLED": "1", "HEARTH_NB_CONNECTION_SCOPES": "1"}
    try:
        with (
            patch.dict(os.environ, env),
            patch.object(mac_checks, "clock", lambda: now[0]),
            patch.object(mac_checks, "local_zone", lambda: ZONE),
            patch("hearth_nb.research_ollama.ollama_json_chat", respond),
            patch.object(status_cli, "read_launchd_snapshot", lambda: status_cli.LaunchdSnapshot(True, 4812, 1, 0)),
        ):
            if script.get("use_default_flag"):
                os.environ.pop(mac_checks.FLAG, None)
            yield replay
    finally:
        calendar_read.set_calendar_backend_for_tests(None)


async def replay_first_calendar(settings, work_dir, script):
    """Drive the native actions using a synthetic Calendar and the local extraction model."""
    import httpx

    from hearth_nb import calendar_read, mac_checks
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.memory import bootstrap
    from hearth_nb.notebook.store import list_active_notes
    from hearth_nb.settings import reload_settings

    safe, private = script["safe_title"], script["private_titles"]
    forget = script.get("forget")
    chat_titles = script.get("chat_titles", ())
    provenance_flag = "HEARTH_NB_CALENDAR_MEMORY_PROVENANCE_ENABLED"
    begins = datetime.now(ZONE) - timedelta(days=1)
    reads = []

    class Calendar(calendar_read.FakeCalendarBackend):
        def list_events(self, **kwargs):
            reads.append(self.permission)
            return super().list_events(**kwargs)

    backend = Calendar([
        calendar_read.CalendarEvent(title, begins, begins + timedelta(minutes=30))
        for title in (safe, *private)
    ], permission="denied")
    transport = httpx.AsyncHTTPTransport.handle_async_request
    observed = []

    async def inspect_request(client, request):
        body = json.loads(request.content)
        assert request.url.path == "/api/chat" and body["model"] == "qwen4:35b-a3b"
        records = json.loads(body["messages"][-1]["content"])
        if chat_titles and observed:
            assert {evidence.splitlines()[0] for source, evidence in records.values()
                    if source == "Calendar"} == set(chat_titles)
        else:
            assert records == {"1": ["Calendar", safe]}, "Unexpected evidence sent to local extraction"
        observed.append(True)
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            facts = []
            for index, (_, evidence) in records.items():
                title = evidence.splitlines()[0]
                facts.append(dict(category="Daily rhythm", text=title, record=int(index), quote=title))
            return httpx.Response(200, json={"message": {"content": json.dumps({"facts": facts})}})
        return await transport(client, request)

    with TemporaryDirectory(dir=work_dir) as directory:
        data_dir = Path(directory)
        settings = replace(settings, data_dir=data_dir)
        scopes = data_dir / "connection-scopes.json"
        env = {"HEARTH_DATA_DIR": directory, "HEARTH_HEARTH_DB": "",
               "HEARTH_NB_CONNECTION_SCOPES": "1", bootstrap.FLAG: "0"}

        if forget:
            env[provenance_flag] = "1"

        def notes():
            return [note.body for note in list_active_notes(hearth_db_store(data_dir))]

        start = {"action": "review_first_calendar", "chat": CHAT}
        try:
            with patch.dict(os.environ, env), patch.object(httpx.AsyncHTTPTransport, "handle_async_request", inspect_request):
                reload_settings()
                calendar_read.set_calendar_backend_for_tests(backend)
                scopes.write_text(json.dumps({"calendar": {"id": "synthetic"}}))
                assert (await mac_checks.handle(settings, start))["reply"] == ""
                os.environ[bootstrap.FLAG] = "1"
                scopes.write_text(json.dumps({"calendar": None}))
                assert (await mac_checks.handle(settings, start))["reply"] == ""
                assert not reads and not observed and not notes()

                scopes.write_text(json.dumps({"calendar": {"id": "synthetic"}}))
                assert (await mac_checks.handle(settings, start))["reply"] == ""
                assert reads == ["denied"] and not observed
                backend.permission = "granted"
                proposal = await mac_checks.handle(settings, start)
                wording = safe.casefold().removeprefix("i ")
                assert wording in proposal["reply"].casefold(), proposal
                assert all(title not in proposal["reply"] for title in private)
                assert not notes()
                confirm = start | {"action": "confirm_calendar_memory", "proposal_id": proposal["proposal_id"], "selected": [1]}
                reply = await mac_checks.handle(settings, confirm | {"chat": "other-chat"})
                assert "no current memory summary" in reply["reply"] and not notes()
                reply = await mac_checks.handle(settings, confirm)
                assert "Saved 1 memory item" in reply["reply"]
                assert len(notes()) == 1 and wording in notes()[0].casefold()
                scopes.write_text(json.dumps({"calendar": {"id": "reconnected"}}))
                assert (await mac_checks.handle(settings, start))["reply"] == ""
                assert reads == ["denied", "granted"] and len(observed) == 1
                if forget:
                    await _replay_calendar_forget(settings, chat_titles, begins, provenance_flag, notes()[0])
        finally:
            calendar_read.set_calendar_backend_for_tests(None)
            reload_settings()


async def _replay_calendar_forget(settings, titles, begins, flag, native_note):
    from hearth_nb import calendar_read
    from hearth_nb.app import chat
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.notebook import store as notebook
    from hearth_nb.permission_check.probe import FakePermissionProbeBackend, set_permission_probe_backend_for_tests
    from hearth_nb.settings import reload_settings

    settings = replace(settings, intent_router_mode="deterministic")
    store = hearth_db_store(settings.data_dir)
    if titles:
        calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([
            calendar_read.CalendarEvent(title, begins, begins + timedelta(minutes=30)) for title in titles
        ]))
        set_permission_probe_backend_for_tests(FakePermissionProbeBackend({"calendars": "granted"}))

    async def say(text):
        return await chat(text, settings=settings, chat_id=CHAT, user_id=CHAT)

    env = {f"HEARTH_NB_{name}": "0" for name in
           ("MAIL_READ_ENABLED", "CONTACTS_ENABLED", "APPLE_NOTES_ENABLED", "FILE_READ",
            "NOTES_ENABLED", "MEMORY_LEARN_ENABLED", "DAY_ONE_IDEAS_ENABLED")}
    env["HEARTH_NB_CALENDAR_READ_ENABLED"] = "1" if titles else "0"
    try:
        with patch.dict(os.environ, env):
            reload_settings()
            calendar_notes = {native_note}
            retained_notes = {"I keep a sketchbook by the window."}
            for body in retained_notes:
                _, status = notebook.save_note(store, body=body, source_message_id=None, source_chat_id=CHAT)
                assert status == "created"
            if titles:
                summary = await say("Look through my stuff and tell me what you know about me")
                proposed = [line.split(". ", 1)[1].removesuffix(" (from Calendar)")
                            for line in summary.splitlines() if line.endswith(" (from Calendar)")]
                assert len(proposed) == 2, summary
                # A manually saved duplicate can arrive between the proposal and confirmation.
                duplicate, chat_note = proposed
                _, status = notebook.save_note(store, body=duplicate, source_message_id=None, source_chat_id=CHAT)
                assert status == "created"
                retained_notes.add(duplicate)
                calendar_notes.add(chat_note)
                assert "Saved 2 memory items" in await say("Save all")
            store.set_preference("tea", "mint")
            person, _ = notebook.upsert_person(store, name="Synthetic Robin")
            assert person is not None
            before = await say("What do you remember about me?")
            assert all(body in before for body in calendar_notes | retained_notes), before
            for body in calendar_notes:
                assert body in {hit.body for hit in notebook.search_notes(store, body)}

            with patch.dict(os.environ):
                del os.environ[flag]
                assert notebook.forget_calendar_notes(store) == 0
            assert {note.body for note in notebook.list_active_notes(store)} == calendar_notes | retained_notes
            assert notebook.forget_calendar_notes(store) == len(calendar_notes)
            assert notebook.forget_calendar_notes(store) == 0
            assert {note.body for note in notebook.list_active_notes(store)} == retained_notes
            for body in calendar_notes:
                assert body not in {hit.body for hit in notebook.search_notes(store, body)}
            after = await say("What do you remember about me?")
            assert all(body in after for body in retained_notes)
            assert all(body not in after for body in calendar_notes)
            assert store.get_preference("tea").value == "mint"
            assert notebook.get_person_by_name(store, "Synthetic Robin") == person
    finally:
        set_permission_probe_backend_for_tests(None)
        reload_settings()
