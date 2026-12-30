"""Replay idle searches over a synthetic calendar and notes, with suggestions, answers and a fake clock (HEA-503)."""

import json
import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/New_York")


@contextmanager
def use_opportunities_eval_fixture(metadata, work_dir):
    mac_script = metadata.get("mac_idle_opportunities")
    script = metadata.get("opportunities")
    if not mac_script and not script:
        yield None
        return

    from hearth_nb import calendar_read, opportunities

    def moment(text):
        return datetime.fromisoformat(text).replace(tzinfo=ZONE)

    def event(row):
        start = moment(row["start"])
        return calendar_read.CalendarEvent(row["title"], start, start + timedelta(minutes=row.get("minutes", 60)),
                                           location=row.get("location"), attendees=tuple(row.get("attendees", ())))

    if mac_script:
        async def replay_mac(_settings, _gate, _chat_id):
            from hearth_nb.settings import reload_settings

            backend = calendar_read.FakeCalendarBackend([event(row) for row in mac_script["calendar"]])
            model = AssertionError("Mac idle candidates must not call a model")
            try:
                with TemporaryDirectory(dir=work_dir) as folder, patch.dict(os.environ, {
                    "HEARTH_DATA_DIR": folder,
                    "HEARTH_HEARTH_DB": str(Path(folder) / "hearth.db"),
                    "HEARTH_NB_CONNECTION_SCOPES": "1",
                }), patch("hearth_nb.research_ollama.ollama_json_chat", side_effect=model) as ask:
                    selection = Path(folder) / "connection-scopes.json"
                    selection.write_text(json.dumps({"calendar": {"id": "work", "label": "Work"}}))
                    calendar_read.set_calendar_backend_for_tests(backend)
                    try:
                        reload_settings()
                        for turn in mac_script["turns"]:
                            candidate = opportunities.mac_idle_candidate(moment(turn["at"]), quiet_windows=mac_script["quiet"])
                            if expected := turn.get("candidate"):
                                assert candidate is not None and expected in candidate.line, candidate
                            else:
                                assert candidate is None, candidate
                        ask.assert_not_called()
                        assert list(Path(folder).iterdir()) == [selection]
                    finally:
                        calendar_read.reset_calendar_backend_for_tests()
            finally:
                reload_settings()

        yield replay_mac
        return

    from hearth_nb import nudges
    from hearth_nb.app import chat
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.mail import runtime as mail
    from hearth_nb.notebook.store import save_note
    from hearth_nb.quiet_hours import QuietStore
    from hearth_nb.reminders import runtime as reminders

    now, sent, responses = [0.0], [], deque(script.get("structured", ()))

    async def respond(settings, *, model_cls, **kwargs):
        """Numbers to keep, or for the notes, numbers of open promises."""
        numbers = responses.popleft()
        if "notes" in model_cls.model_fields:
            return model_cls.model_validate({"notes": [{"note": n, "kind": "writer_promised", "done_in_note": 0} for n in numbers]})
        return model_cls.model_validate({"numbers": numbers})

    async def deliver(chat_id, body):
        sent.append(body)

    async def replay(settings, gate, chat_id):
        """Turns: the clock ``at`` with ``look`` for an idle search and the phrases of each message ``sent``, or ``say`` with ``reply`` phrases."""
        store = opportunities._store(settings.data_dir)  # repeats share one data folder
        for table in ("nudges", "ideas_off"):
            store.write(f"DELETE FROM {table}")
        store.write("DELETE FROM reminders WHERE source_message_id LIKE 'nudge:%'")
        QuietStore(settings.data_dir).write("DELETE FROM quiet_hours")
        if window := script.get("quiet"):
            QuietStore(settings.data_dir).save_window(chat_id, {**window, "days": [], "urgent": ""})
        notes = hearth_db_store(settings.data_dir)
        with notes._lock, notes._conn as conn:
            conn.execute("DELETE FROM notes")
        for body in script.get("notes", ()):
            save_note(notes, body=body, source_message_id=None, source_chat_id=chat_id)
        with notes._lock, notes._conn as conn:
            conn.execute("UPDATE notes SET created_at='2030-01-01T09:00:00+00:00'")
        service = nudges._SERVICE = nudges.NudgeService(settings, deliver, chat=chat_id)
        for turn in script["turns"]:
            if "at" in turn:
                now[0] = moment(turn["at"]).timestamp()
                sent.clear()
                if turn.get("look"):
                    lane = SimpleNamespace(power=lambda: None, eligible=lambda idle=turn["look"] != "interrupted": idle)
                    assert await opportunities.look(settings, chat_id, lane) is (turn["look"] != "interrupted")
                await service.tick()
                wanted = turn.get("sent", [])
                assert len(sent) == len(wanted), sent
                for body, phrases in zip(sent, wanted, strict=True):
                    assert all(phrase in body for phrase in phrases), body
                    assert not any(phrase in body for phrase in turn.get("never", ())), body
            if "say" in turn:
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
            assert len(reminders.get_reminder_service(settings).store.list_pending()) == turn.get("reminders", 0)
        assert not responses, "Unused structured responses"

    env = {"HEARTH_DATA_DIR": str(work_dir / "nb-opportunities"), "HEARTH_USER_TIMEZONE": ZONE.key}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("CALENDAR_READ", "NOTES", "REMINDERS", "MEETING_PREP", "QUIET_HOURS")}
    calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([event(row) for row in script.get("calendar", ())]))
    mail.set_mail_backend_for_tests(mail.FakeMailBackend())  # a meeting brief searches mail, so never the real Mail app
    reminders.reset_reminder_service_for_tests()
    try:
        with (
            patch.dict(os.environ, env),
            patch("hearth_nb.nudges.clock", lambda: now[0]),
            patch("hearth_nb.channels.telegram_approvals.approval_gate_for", lambda settings: SimpleNamespace(has_pending=lambda chat_id: False)),
            patch.object(nudges, "_SERVICE", None),
            patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        ):
            yield replay
    finally:
        calendar_read.reset_calendar_backend_for_tests()
        mail.reset_mail_backend_for_tests()
        reminders.reset_reminder_service_for_tests()
