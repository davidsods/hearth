"""Ask about made-up people through chat (HEA-544): Contacts, Mail, Calendar, notes and memory are all stand-ins.

Days count from today, so the answers stay true whenever the case runs.
"""

import os
import re
from contextlib import contextmanager
from datetime import datetime, timedelta
from unittest.mock import patch
from zoneinfo import ZoneInfo

FLAGS = ("CONTACTS", "MAIL_READ", "CALENDAR_READ", "APPLE_NOTES", "NOTES")
ZONE = "America/New_York"


@contextmanager
def use_relationship_context_eval_fixture(metadata):
    script = metadata.get("relationship_context")
    if not script:
        yield None
        return

    from hearth_nb import calendar_read, relationship_context
    from hearth_nb.app import chat
    from hearth_nb.contacts import runtime as contacts
    from hearth_nb.mail import runtime as mail
    from hearth_nb.meeting_prep import seed_meeting_prep_eval_fixtures
    from hearth_nb.settings import reload_settings
    from hearth_nb.tools import apple_notes

    today = datetime.now(ZoneInfo(ZONE)).replace(hour=12, minute=0, second=0, microsecond=0)

    def day(offset):
        return today + timedelta(days=offset)

    def shown(phrase):
        """``{-9}`` in an expected phrase is the day nine days ago, as the reply writes it."""
        def write(match):
            when = day(int(match[1]))
            return f"{when:%a}, {when:%b} {when.day}" + ("" if when.year == today.year else f", {when.year}")

        return re.sub(r"\{(-?\d+)\}", write, phrase).casefold()

    def event(row):
        start = day(row["day"])
        return calendar_read.CalendarEvent(
            row["title"], start, start + timedelta(hours=1), notes=row.get("notes"), attendees=tuple(row.get("attendees", ())), declined=row.get("declined", False),
        )

    async def replay(settings, gate, chat_id):
        """Turns: ``say``, then ``reply`` phrases that must be there and ``never`` phrases that must not."""
        env = {f"HEARTH_NB_{name}_ENABLED": "1" for name in FLAGS} | {"HEARTH_USER_TIMEZONE": ZONE}
        cards = tuple(contacts.ContactCard(**{k: tuple(v) if isinstance(v, list) else v for k, v in row.items()}) for row in script["contacts"])
        contacts.set_contacts_backend_for_tests(contacts.FakeContactsBackend(cards))
        mail.set_mail_backend_for_tests(mail.FakeMailBackend(tuple(
            mail.MailMessageRow(str(i), row["from"], row["subject"], day(row["day"]).isoformat(), body=row["body"]) for i, row in enumerate(script["mail"])
        )))
        calendar_read.set_calendar_backend_for_tests(calendar_read.FakeCalendarBackend([event(row) for row in script["events"]]))
        apple_notes.set_apple_notes_fixture_for_tests(tuple(
            {"id": str(i), "title": row["title"], "body": row["body"], "modified_date": day(row["day"]).isoformat()} for i, row in enumerate(script["apple_notes"])
        ))
        relationship_context._OPEN.clear()
        try:
            with patch.dict(os.environ, env):
                reload_settings()
                seed_meeting_prep_eval_fixtures(data_dir=settings.data_dir, notes=script.get("notes"), people=script.get("people"))
                for turn in script["turns"]:
                    reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    low = reply.casefold()
                    assert not (gone := [phrase for phrase in turn.get("reply", ()) if shown(phrase) not in low]), (turn["say"], gone, reply)
                    assert not (extra := [phrase for phrase in turn.get("never", ()) if shown(phrase) in low]), (turn["say"], extra, reply)
                    assert gate.get_pending(chat_id) is None, "A lookup must never ask to change anything"
        finally:
            relationship_context._OPEN.clear()
            contacts.reset_contacts_backend_for_tests()
            mail.reset_mail_backend_for_tests()
            calendar_read.reset_calendar_backend_for_tests()
            apple_notes.reset_apple_notes_fixture_for_tests()

    try:
        yield replay
    finally:
        reload_settings()
