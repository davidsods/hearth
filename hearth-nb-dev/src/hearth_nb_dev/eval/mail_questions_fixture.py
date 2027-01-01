"""Ask everyday mail questions through chat (HEA-611). The mailbox is a stand-in that counts every look, and any change to it fails the case.

HEA-625 adds ``draft``: what the model answers without calling its reader, every time it is asked in that turn."""

import os
from contextlib import ExitStack, contextmanager, nullcontext
from datetime import datetime, timedelta, timezone
from unittest.mock import patch
from zoneinfo import ZoneInfo


@contextmanager
def use_mail_questions_eval_fixture(metadata):
    script = metadata.get("mail_questions")
    if not script:
        yield None
        return

    from nanobot.agent.runner import AgentRunner
    from nanobot.providers.base import LLMResponse

    from hearth_nb import calendar_read, research_ollama
    from hearth_nb.app import chat
    from hearth_nb.google import api, oauth_flow
    from hearth_nb.google.constants import RECONNECT_MSG
    from hearth_nb.mail import runtime
    from hearth_nb.settings import reload_settings

    class Mailbox(runtime.FakeMailBackend):
        looks = 0

        def list_recent(self, **kwargs):
            self.looks += 1
            return super().list_recent(**kwargs)

        def search(self, **kwargs):
            self.looks += 1
            return super().search(**kwargs)

    class Calendar(calendar_read.FakeCalendarBackend):
        looks = 0
        fails = False

        def list_events(self, **kwargs):
            self.looks += 1
            if self.fails:
                return calendar_read.CalendarListResult((), "unavailable", calendar_read._MAC_FAILED)
            return super().list_events(**kwargs)

    def event(row):
        start = (datetime.now(ZoneInfo("America/New_York")) + timedelta(days=1)).replace(hour=row["hour"], minute=0, second=0, microsecond=0)
        return calendar_read.CalendarEvent(row["title"], start, start + timedelta(hours=1))

    def model(turn):
        """The scripted model, or the real one."""
        if "draft" not in turn:
            return nullcontext()

        async def answer(*_args, **_kwargs):
            return LLMResponse(turn["draft"], finish_reason="stop")

        return patch.object(AgentRunner, "_invoke_model", answer)

    def google(turn):
        """Google Calendar for one turn: ``events``, "fails", "expired" or "never" (switched on, never connected)."""
        wanted = turn.get("google")

        def read(**_kwargs):
            if wanted == "fails":
                raise OSError("synthetic-google-secret")
            return RECONNECT_MSG if wanted in ("expired", "never") else tuple(event(row) for row in wanted)

        stack = ExitStack()
        if wanted is not None:
            stack.enter_context(patch.object(oauth_flow, "is_google_connected", lambda: wanted != "never"))
            stack.enter_context(patch.object(api, "list_google_calendar_events", read))
        return stack

    def ideas(turn):
        """What the model suggests as a reply, one per try."""
        if "suggests" not in turn:
            return nullcontext()
        left = list(turn["suggests"])

        async def answer(*_args, model_cls, **_kwargs):
            return model_cls(reply=left.pop(0)) if left else None

        return patch.object(research_ollama, "ollama_json_chat", answer)

    def message(i, row):
        when = datetime.now(timezone.utc) - timedelta(days=row["day"], minutes=i + 1)
        return runtime.MailMessageRow(str(i), row["from"], row["subject"], when.isoformat(), read=not row.get("unread", False), body=row.get("body", ""))

    async def replay(settings, gate, chat_id):
        """Turns: ``say``, ``looks`` (how often the mailbox was read), ``reply`` phrases to find, ``never`` phrases, ``off`` to turn Mail reading off, ``denied``, ``mac_fails``, ``google`` and ``suggests``."""
        mailbox = Mailbox(tuple(message(i, row) for i, row in enumerate(script["mail"])))
        before = mailbox.messages
        calendar = Calendar([event(row) for row in script.get("events", ())])
        runtime.set_mail_backend_for_tests(mailbox)
        calendar_read.set_calendar_backend_for_tests(calendar)
        try:
            for turn in script["turns"]:
                on = {"HEARTH_NB_MAIL_READ_ENABLED": "0" if turn.get("off") else "1", "HEARTH_NB_CALENDAR_READ_ENABLED": "1" if script.get("events") else "0", "HEARTH_NB_GOOGLE_CONNECT_ENABLED": "1" if "google" in turn else "0", "HEARTH_USER_TIMEZONE": "America/New_York"}
                if "scam_flags" in turn:
                    on["HEARTH_NB_MAIL_SCAM_FLAGS_ENABLED"] = "1" if turn["scam_flags"] else "0"
                with patch.dict(os.environ, on), model(turn), google(turn), ideas(turn):
                    reload_settings()
                    mailbox.looks = calendar.looks = 0
                    mailbox.permission = calendar.permission = "denied" if turn.get("denied") else "granted"
                    calendar.fails = bool(turn.get("mac_fails"))
                    calendar._events = tuple(event(row) for row in turn.get("events", script.get("events", ())))
                    reply = await chat(
                        turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id,
                        user_id=chat_id, prefetch_eligible=turn.get("prefetch_eligible", False),
                    )
                low = reply.casefold()
                assert not (gone := [one for one in turn.get("reply", ()) if one.casefold() not in low]), (turn["say"], gone, reply)
                if "likely_scams" in turn:
                    assert low.count("likely scam:") == turn["likely_scams"], (turn["say"], reply)
                # A question about received mail must never get these. General advice, such as how to email a photo, is the model's own.
                never = [*turn.get("never", ()), *(("nothing was sent", "mcp") if turn["looks"] or turn.get("off") else ())]
                assert not (extra := [one for one in never if one.casefold() in low]), (turn["say"], extra, reply)
                assert mailbox.looks + calendar.looks == turn["looks"], (turn["say"], mailbox.looks, calendar.looks, reply)
                assert mailbox.messages == before and not mailbox.drafts, "A question must not change the mailbox"
                assert gate.get_pending(chat_id) is None
        finally:
            runtime.reset_mail_backend_for_tests()
            calendar_read.reset_calendar_backend_for_tests()

    try:
        yield replay
    finally:
        reload_settings()
