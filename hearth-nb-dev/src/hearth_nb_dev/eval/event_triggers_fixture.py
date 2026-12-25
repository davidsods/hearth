"""Replay event-trigger evals: synthetic mail, calendar and folder, scripted model reads, fake clock (HEA-492)."""

import os
import shutil
from collections import deque
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo


@contextmanager
def use_event_triggers_eval_fixture(metadata, work_dir):
    script = metadata.get("event_triggers")
    if not script:
        yield None
        return

    from hearth_nb import calendar_read, triggers
    from hearth_nb.app import chat
    from hearth_nb.mail import runtime as mail
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    tz = ZoneInfo("America/New_York")
    start = datetime(2026, 12, 21, 12, tzinfo=tz)
    data_dir = work_dir / "nb-event-triggers"
    files = work_dir / "nb-event-triggers-files"
    now, sent = [start.timestamp()], []
    responses = deque(script.get("structured", ()))
    inbox, calendar = mail.FakeMailBackend(), calendar_read.FakeCalendarBackend()

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def deliver(chat_id, body):
        sent.append(body)

    def restart(settings):
        triggers._SERVICE = triggers.TriggerService(settings, deliver)

    async def seed(settings, chat_id):
        shutil.rmtree(files, ignore_errors=True)
        (files / "Downloads").mkdir(parents=True)
        store = triggers.TriggerStore(settings.data_dir)
        for trigger in store.list():  # repeats share one data folder
            store.remove(trigger.id)
        restart(settings)

    def arrive(turn, number):
        if row := turn.get("mail"):
            when = datetime.fromtimestamp(now[0], tz).isoformat()
            inbox.messages += (mail.MailMessageRow(f"m{number}", row["from"], row["subject"], when, body=row.get("body", "")),)
        if event := turn.get("meeting"):
            begins = datetime.fromtimestamp(now[0], tz) + timedelta(minutes=event["in_minutes"])
            calendar._events += (calendar_read.CalendarEvent(event["title"], begins, begins + timedelta(minutes=30), notes=event.get("notes")),)
        if name := turn.get("file"):
            (files / "Downloads" / name).write_text("synthetic")

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` + ``reply`` phrases, or something arriving, then ``minutes`` of checks + the ``sent`` phrases per message."""
        reply = ""
        for number, turn in enumerate(script.get("turns", ())):
            if turn.get("restart"):
                restart(settings)
            arrive(turn, number)
            if "say" in turn:
                if pending := gate.get_pending(chat_id):
                    mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply)
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
            sent.clear()
            for _ in range(turn.get("minutes", 0)):
                now[0] += 60
                await triggers._SERVICE.tick()
            wanted = turn.get("sent", [])
            assert len(sent) == len(wanted), sent
            for body, phrases in zip(sent, wanted, strict=True):
                assert all(phrase in body for phrase in phrases), body
                assert not any(phrase in body for phrase in turn.get("never", ())), body
        assert not responses, "Unused structured responses"
        assert not inbox.drafts, "A trigger changed the mailbox"

    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_USER_TIMEZONE": tz.key, "HEARTH_FILE_SEARCH_ROOTS": str(files)}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("MAIL_READ", "CALENDAR_READ", "FILE_SEARCH", "ROUTINE_MANAGER")}
    mail.set_mail_backend_for_tests(inbox)
    calendar_read.set_calendar_backend_for_tests(calendar)
    try:
        with (
            patch.dict(os.environ, env),
            patch("hearth_nb.triggers.clock", lambda: now[0]),
            patch("hearth_nb.routine_manager.clock", lambda: now[0]),
            patch.object(triggers, "_SERVICE", None),
            patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        ):
            yield seed, replay
    finally:
        mail.set_mail_backend_for_tests(None)
        calendar_read.set_calendar_backend_for_tests(None)
