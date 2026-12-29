"""Replay Mac helper actions with synthetic sources and a fixed clock."""

import json
import os
from collections import deque
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime, timedelta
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


@contextmanager
def use_mac_checks_eval_fixture(metadata, work_dir):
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
        for step in script["steps"]:
            now[0] = datetime.fromisoformat(step["at"]).replace(tzinfo=ZONE).timestamp()
            calendar_read.set_calendar_backend_for_tests(calendar(step))
            scopes = {"calendar": {"id": "synthetic", "label": "Work · Test"} if step.get("calendar", True) else None}
            (settings.data_dir / "connection-scopes.json").write_text(json.dumps(scopes))
            reply = ""
            if "action" in step:
                reply = (await mac_checks.handle(settings, {"chat": step.get("chat", CHAT), **step["action"]}))["reply"]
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
            yield replay
    finally:
        calendar_read.set_calendar_backend_for_tests(None)
