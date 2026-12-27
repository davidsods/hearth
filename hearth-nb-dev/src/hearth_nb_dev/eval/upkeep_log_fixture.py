"""Keep a synthetic maintenance log through chat on a fixed day, with a stand-in for Apple Reminders (HEA-546)."""

import os
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch


@contextmanager
def use_upkeep_log_eval_fixture(metadata):
    script = metadata.get("upkeep_log")
    if not script:
        yield None
        return

    from hearth_nb import apple_reminders, upkeep_log
    from hearth_nb.app import chat
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, then ``logged``: [item, day] newest first, and ``reminders``: [title, day]."""
        fake = apple_reminders.FakeAppleRemindersBackend()
        with (
            patch.dict(os.environ, {"HEARTH_NB_APPLE_REMINDERS_ENABLED": "1"}), patch.object(upkeep_log, "_today", lambda: date.fromisoformat(script["today"])),
            patch.object(apple_reminders, "_backend", lambda: fake),
        ):
            log = upkeep_log.Log(settings.data_dir, chat_id)
            log.delete([entry.id for entry in log.all()])  # repeats share one data folder
            logged, reminders = [], []
            for turn in script["turns"]:
                pending = gate.get_pending(chat_id)
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
                assert not any(phrase in reply for phrase in turn.get("not", [])), reply
                logged, reminders = turn.get("logged", logged), turn.get("reminders", reminders)  # nothing may change without the turn saying so
                assert [[entry.item, entry.done_on.isoformat()] for entry in log.all()] == logged, turn["say"]
                assert [[item["title"], item["due_at"].date().isoformat()] for item in fake.writes] == reminders, (turn["say"], fake.writes)
                if (now := gate.get_pending(chat_id)) and now != pending:
                    mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    yield replay
