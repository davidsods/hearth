"""Replay messages after a page was read, with recorded model output and fake Calendar, Reminders and Notes (HEA-428)."""

import os
from collections import deque
from contextlib import contextmanager
from unittest.mock import patch

_EMPTY = {"title": "", "date_text": "", "start_text": "", "end_text": "", "zone_text": "", "place": "", "several": False, "first_line": 0, "last_line": 0}


@contextmanager
def use_page_save_eval_fixture(metadata):
    script = metadata.get("page_save")
    if not script:
        yield None
        return

    from hearth_nb import apple_reminders, calendar_write, page_save
    from hearth_nb.app import chat
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.tools import apple_notes

    responses = deque(script.get("structured", ()))
    calendar, reminders = calendar_write.FakeCalendarWriteBackend(), apple_reminders.FakeAppleRemindersBackend()

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate({**_EMPTY, **responses.popleft()})

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, then how many events, reminders and notes exist."""
        for turn in script["turns"]:
            pending = gate.get_pending(chat_id)
            text = f"{turn['say']}:{pending.action_id}" if pending and turn["say"] in {"yes", "no"} else turn["say"]
            reply = await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
            assert all(phrase in reply for phrase in turn["reply"]), reply
            assert not any(phrase in reply for phrase in turn.get("never", ())), reply
            made = {"events": len(calendar.events), "reminders": len(reminders.writes), "notes": len(apple_notes._TEST_NOTES_ROWS or ())}
            assert made == {kind: turn.get(kind, 0) for kind in made}, made
            if pending := gate.get_pending(chat_id):
                mark_confirm_delivered_after_send(gate, chat_id, pending.action_id, user_id=chat_id, sent_text=reply)
        assert not responses, "Unused structured responses"
        if pending := gate.get_pending(chat_id):  # repeats share one approval store
            await chat(f"no:{pending.action_id}", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    names = ("CALENDAR_WRITE", "APPLE_REMINDERS", "APPLE_NOTES", "APPLE_NOTES_WRITE")
    env = {f"HEARTH_NB_{name}_ENABLED": "1" for name in names} | {"HEARTH_USER_TIMEZONE": "America/New_York"}
    calendar_write.set_calendar_write_backend_for_tests(calendar)
    apple_reminders.set_apple_reminders_backend_for_tests(reminders)
    apple_notes.set_apple_notes_fixture_for_tests(())
    page_save._PAGES.clear()
    try:
        with patch.dict(os.environ, env), patch("hearth_nb.research_ollama.ollama_json_chat", respond):
            yield replay
    finally:
        page_save._PAGES.clear()
        calendar_write.set_calendar_write_backend_for_tests(None)
        apple_reminders.set_apple_reminders_backend_for_tests(None)
        apple_notes.set_apple_notes_fixture_for_tests(None)
