"""Put made-up text on a stand-in clipboard and ask about it through chat (HEA-538). The Mac's own clipboard is never touched.

In CI the model's answers are recorded; a local run asks the real model.
"""

import os
from collections import deque
from contextlib import contextmanager
from unittest.mock import patch

FLAGS = ("CLIPBOARD", "APPLE_REMINDERS", "APPLE_NOTES", "APPLE_NOTES_WRITE", "CALENDAR_WRITE")


@contextmanager
def use_clipboard_eval_fixture(metadata):
    script = metadata.get("clipboard")
    if not script:
        yield None
        return

    from hearth_nb import apple_reminders, calendar_write, clipboard, page_save, research_ollama
    from hearth_nb.app import chat
    from hearth_nb.settings import reload_settings
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
    from hearth_nb.tools import apple_notes

    recorded = deque(script["structured"])
    ask = research_ollama.ollama_json_chat
    ours = (clipboard._Answer, clipboard._Lines, clipboard._Details, page_save._Picked)
    board, reads, sent = {"text": ""}, [], []

    def read():
        reads.append(1)
        return board["text"]

    async def respond(settings, *, model_cls, **kwargs):
        if model_cls not in ours:
            return await ask(settings, model_cls=model_cls, **kwargs)
        sent.append(kwargs["user"])
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            return model_cls.model_validate(recorded.popleft())
        return await ask(settings, model_cls=model_cls, **kwargs)

    async def replay(settings, gate, chat_id):
        """Turns: ``copied`` text, then ``say`` with ``reply``, ``any`` and ``never`` phrases, ``leaves_out`` for text that would only repeat what was copied, ``reads`` of the clipboard, and every reminder and note there is."""
        reminders = apple_reminders.FakeAppleRemindersBackend()
        env = {f"HEARTH_NB_{name}_ENABLED": "1" for name in FLAGS} | {"HEARTH_USER_TIMEZONE": "America/New_York"}
        apple_reminders.set_apple_reminders_backend_for_tests(reminders)
        apple_notes.set_apple_notes_fixture_for_tests(())
        calendar_write.set_calendar_write_backend_for_tests(calendar_write.FakeCalendarWriteBackend())
        clipboard._OPEN.clear()
        try:
            with patch.dict(os.environ, env), patch.object(clipboard, "_read_pasteboard", read), patch.object(research_ollama, "ollama_json_chat", respond):
                reload_settings()
                for turn in script["turns"]:
                    board["text"] = turn.get("copied", board["text"])
                    reads.clear()
                    pending = gate.get_pending(chat_id)
                    text = f"{turn['say']}:{pending.action_id}" if pending and turn["say"] in {"yes", "no"} else turn["say"]
                    reply = await chat(text, settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                    low = reply.casefold()
                    assert len(reads) == turn.get("reads", 0), (turn["say"], len(reads), reply)
                    assert all(phrase.casefold() in low for phrase in turn.get("reply", ())), reply
                    assert not turn.get("any") or any(phrase.casefold() in low for phrase in turn["any"]), reply
                    assert not any(phrase.casefold() in low for phrase in turn.get("never", ())), reply
                    assert not any(phrase.casefold() in low for phrase in turn.get("leaves_out", ())), reply
                    assert not any(phrase in prompt for phrase in turn.get("never", ()) for prompt in sent), "Hidden text reached the model"
                    made = {"reminders": len(reminders.writes), "notes": len(apple_notes._TEST_NOTES_ROWS or ())}
                    assert made == {kind: turn.get(kind, 0) for kind in made}, (made, reply)
                    if now := gate.get_pending(chat_id):
                        mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
                    sent.clear()
                if pending := gate.get_pending(chat_id):  # repeats share one approval store
                    await chat(f"no:{pending.action_id}", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
        finally:
            clipboard._OPEN.clear()
            apple_reminders.set_apple_reminders_backend_for_tests(None)
            apple_notes.set_apple_notes_fixture_for_tests(None)
            calendar_write.set_calendar_write_backend_for_tests(None)
        if os.environ.get("HEARTH_EVAL_HERMETIC_ONLY"):
            assert not recorded, "Unused recorded answers"

    try:
        yield replay
    finally:
        reload_settings()
