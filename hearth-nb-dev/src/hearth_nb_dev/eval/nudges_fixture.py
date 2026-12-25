"""Replay synthetic mail and open items over several days, with nudges, answers and a fake clock (HEA-497)."""

import os
from collections import deque
from contextlib import contextmanager
from datetime import datetime
from types import SimpleNamespace
from unittest.mock import patch
from zoneinfo import ZoneInfo

ZONE = ZoneInfo("America/New_York")


@contextmanager
def use_nudges_eval_fixture(metadata, work_dir):
    script = metadata.get("nudges")
    if not script:
        yield None
        return

    from hearth_nb import follow_through, nudges
    from hearth_nb.app import chat
    from hearth_nb.mail import runtime as mail
    from hearth_nb.quiet_hours import QuietStore
    from hearth_nb.reminders import runtime as reminders

    data_dir = work_dir / "nb-nudges"
    now, sent, responses = [0.0], [], deque(script.get("structured", ()))
    inbox = mail.FakeMailBackend(tuple(mail.MailMessageRow(**row) for row in script.get("mail", ())))

    async def respond(settings, *, model_cls, **kwargs):
        return model_cls.model_validate(responses.popleft())

    async def deliver(chat_id, body):
        sent.append(body)

    def start(settings, chat_id):
        nudges._SERVICE = nudges.NudgeService(settings, deliver, chat=chat_id)

    def seed(settings, chat_id):
        """Repeats share one data folder."""
        now[0] = datetime.fromisoformat(script["start"]).replace(tzinfo=ZONE).timestamp()
        store = nudges.NudgeStore(settings.data_dir)
        for table in ("nudges", "nudge_mail", "nudge_seen", "nudges_off"):
            store.write(f"DELETE FROM {table}")
        with follow_through._store(settings.data_dir) as conn:
            conn.execute("DELETE FROM follow_through_items")
            for title in script.get("open_items", ()):
                conn.execute("INSERT INTO follow_through_items(chat, user_id, title, title_key) VALUES (?,?,?,?)", (chat_id, chat_id, title, title))
        store.write("DELETE FROM reminders WHERE source_message_id LIKE 'nudge:%'")
        QuietStore(settings.data_dir).write("DELETE FROM quiet_hours")
        if window := script.get("quiet"):
            QuietStore(settings.data_dir).save_window(chat_id, {**window, "days": [], "urgent": ""})
        start(settings, chat_id)

    async def replay(settings, gate, chat_id):
        """Turns: the clock ``at`` with the phrases of each message ``sent`` then, or ``say`` with ``reply`` phrases. ``drafts`` and ``reminders`` count what exists."""
        for turn in script["turns"]:
            if "at" in turn:
                now[0] = datetime.fromisoformat(turn["at"]).replace(tzinfo=ZONE).timestamp()
                sent.clear()
                if turn.get("restart"):
                    start(settings, chat_id)
                nudges._SERVICE._scan_due = 0.0
                await nudges._SERVICE.tick()
                wanted = turn.get("sent", [])
                assert len(sent) == len(wanted), sent
                for body, phrases in zip(sent, wanted, strict=True):
                    assert all(phrase in body for phrase in phrases), body
                    assert not any(phrase in body for phrase in turn.get("never", ())), body
            if "say" in turn:
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
            assert len(inbox.drafts) == turn.get("drafts", 0), inbox.drafts
            assert len(reminders.get_reminder_service(settings).store.list_pending()) == turn.get("reminders", 0)
        assert not responses, "Unused structured responses"

    env = {"HEARTH_DATA_DIR": str(data_dir), "HEARTH_USER_TIMEZONE": ZONE.key}
    env |= {f"HEARTH_NB_{name}_ENABLED": "1" for name in ("MAIL_READ", "MAIL_DRAFT", "ORDERS_RETURNS", "REMINDERS", "FOLLOW_THROUGH", "QUIET_HOURS")}
    mail.set_mail_backend_for_tests(inbox)
    reminders.reset_reminder_service_for_tests()
    try:
        with (
            patch.dict(os.environ, env),
            patch("hearth_nb.nudges.clock", lambda: now[0]),
            patch("hearth_nb.channels.telegram_approvals.approval_gate_for", lambda settings: SimpleNamespace(has_pending=lambda chat_id: False)),
            patch.object(nudges, "_SERVICE", None),
            patch("hearth_nb.research_ollama.ollama_json_chat", respond),
        ):
            yield seed, replay
    finally:
        mail.set_mail_backend_for_tests(None)
        reminders.reset_reminder_service_for_tests()
