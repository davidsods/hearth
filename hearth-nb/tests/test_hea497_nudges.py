"""HEA-497: one nudge per deadline or loose end, with a next step after a yes (synthetic mail, fake clock)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import follow_through, nudges
from hearth_nb.briefing import runtime as briefing
from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, set_mail_backend_for_tests
from hearth_nb.memory import bootstrap
from hearth_nb.quiet_hours import QuietStore
from hearth_nb.reminders import runtime as reminders
from hearth_nb.store.db import drop_hearth_db_handle, resolve_hearth_db_path

TZ = ZoneInfo("America/New_York")
RECEIPT = MailMessageRow("<o1>", "Northwind <orders@northwind.example>", "Order confirmation A-100", "2030-01-01T09:00:00-05:00",
                         body="Order ID: A-100\nReturn by: 2030-01-10\nTotal: $40.00")
SECOND = MailMessageRow("<o2>", "Harbor <orders@harbor.example>", "Order confirmation B-200", "2030-01-02T09:00:00-05:00",
                        body="Order ID: B-200\nReturn by: 2030-01-12\nTotal: $25.00")
SENT = MailMessageRow("<s1>", "me@home.example", "Something else", "2030-01-02T08:00:00-05:00", body="Hello", mailbox="Sent")


class Home:
    def __init__(self, data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settings = SimpleNamespace(data_dir=data, telegram_allowed_chat_ids=[42], telegram_allow_unrestricted=False)
        self.now, self.sent, self.asked, self.answers, self.fail, self.pending = 0.0, [], [], {}, False, False
        monkeypatch.setattr(nudges, "clock", lambda: self.now)

        async def model(settings, *, model_cls, user, **kw):
            self.asked.append((model_cls.__name__, user))
            answer = self.answers.get(model_cls.__name__)
            return answer and model_cls.model_validate(answer)

        monkeypatch.setattr(nudges.research_ollama, "ollama_json_chat", model)
        self.start()

    def start(self) -> None:
        self.service = nudges.NudgeService(self.settings, self.deliver, chat="42")
        nudges._SERVICE = self.service

    async def deliver(self, chat: str, body: str) -> None:
        if self.fail:
            raise OSError("offline")
        self.sent.append(body)

    def mail(self, *rows: MailMessageRow) -> None:
        self.box = FakeMailBackend((*rows, SENT))
        set_mail_backend_for_tests(self.box)

    def at(self, when: str) -> list[str]:
        """Move the clock, look again and return what was sent."""
        self.now, self.sent, self.service._scan_due = datetime.fromisoformat(when).replace(tzinfo=TZ).timestamp(), [], 0.0
        asyncio.run(self.service.tick())
        return self.sent

    def say(self, text: str, chat: str = "42") -> str | None:
        gate = SimpleNamespace(has_pending=lambda chat: self.pending)
        ctx = SimpleNamespace(settings=self.settings, user_text=text, model_user_text=None, chat_id=chat, user_id=chat, trace_channel="hearth-nb", approval_gate=gate)
        return asyncio.run(nudges.handle_turn(ctx)) if nudges.turn_should_run(ctx) else None

    def keep_open(self, title: str) -> None:
        with follow_through._store(self.settings.data_dir) as conn:
            conn.execute("INSERT INTO follow_through_items(chat, user_id, title, title_key) VALUES ('42','42',?,?)", (title, title.casefold()))

    def reminders(self) -> list[tuple[str, str]]:
        rows = reminders.get_reminder_service(self.settings).store.list_pending()
        return [(row.text, datetime.fromisoformat(row.due_at_utc).astimezone(TZ).strftime("%Y-%m-%d %H:%M")) for row in rows]


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ.key)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    for name in ("NUDGES", "MAIL_READ", "MAIL_DRAFT", "ORDERS_RETURNS", "REMINDERS", "FOLLOW_THROUGH", "QUIET_HOURS"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    monkeypatch.setattr(bootstrap, "_is_chat_text", lambda text: True)
    monkeypatch.setattr("hearth_nb.channels.telegram_approvals.approval_gate_for", lambda settings: SimpleNamespace(has_pending=lambda chat: home.pending))
    reminders.reset_reminder_service_for_tests()
    briefing.reset_briefing_service_for_tests()
    home = Home(tmp_path, monkeypatch)
    home.mail()
    yield home
    nudges._SERVICE = None
    set_mail_backend_for_tests(None)
    reminders.reset_reminder_service_for_tests()
    briefing.reset_briefing_service_for_tests()
    drop_hearth_db_handle(resolve_hearth_db_path(tmp_path))


def test_return_window_three_days_before_with_a_draft_only_after_yes(home):
    home.mail(RECEIPT)
    assert not home.at("2030-01-06T12:00")
    assert home.at("2030-01-07T08:00") == []  # not before the day starts
    assert home.at("2030-01-07T09:30") == [
        "The return window for Northwind order A-100 closes on Thursday, January 10. Want me to draft the return request? Nothing is sent."]
    assert not home.box.drafts
    assert "It has not been sent" in home.say("yes")
    assert len(home.box.drafts) == 1
    assert not home.at("2030-01-08T09:30") and home.say("yes") is None


def test_open_item_without_a_time_comes_up_after_three_days(home):
    home.keep_open("send Sam the lease")
    assert not home.at("2030-01-07T10:00") and not home.at("2030-01-09T10:00")
    assert home.at("2030-01-10T10:00") == ["Still open: send Sam the lease. Want me to remind you tomorrow at 9:00 AM?"]
    home.say("ok")
    assert home.reminders() == [("Still open: send Sam the lease", "2030-01-11 09:00")]
    assert not home.at("2030-01-14T10:00")


def test_ignore_and_later(home):
    home.mail(RECEIPT)
    home.at("2030-01-07T10:00")
    home.answers["_Answer"] = {"action": "later", "item": 0, "when": "Wednesday"}
    assert home.say("remind me Wednesday") == "OK. I'll bring it up again on Wednesday, January 9 at 9:00 AM."
    assert not home.at("2030-01-08T10:00")
    assert len(home.at("2030-01-09T10:00")) == 1
    assert home.say("ignore that") == "OK. I won't bring that up again."
    assert not home.at("2030-01-10T10:00") and not home.box.drafts


def test_unclear_time_asks_and_keeps_the_question(home):
    home.mail(RECEIPT)
    home.at("2030-01-07T10:00")
    home.answers["_Answer"] = {"action": "later", "item": 0, "when": "someday"}
    assert "couldn't work out that time" in home.say("remind me someday")
    home.answers["_Answer"] = {"action": "later", "item": 0, "when": "Friday"}
    assert "When should I" in home.say("not now, later")  # the model's time was not in the message
    assert "Saved a draft" in home.say("yes")


def test_other_messages_end_the_question(home):
    home.mail(RECEIPT)
    home.at("2030-01-07T10:00")
    home.answers["_Answer"] = {"action": "other", "item": 0, "when": ""}
    assert home.say("what's the weather?") is None
    assert home.say("yes") is None and not home.box.drafts


def test_several_items_need_a_number(home):
    home.mail(RECEIPT, SECOND)
    body = home.at("2030-01-09T10:00")
    assert len(body) == 1 and "1. The return window" in body[0] and "2. The return window for Harbor" in body[0]
    assert home.say("yes") == "Which one? Say it with its number, 1 to 2."
    assert "Saved a draft" in home.say("yes to 2") and len(home.box.drafts) == 1


def test_quiet_hours_pending_question_and_nothing_due(home):
    assert not home.at("2030-01-07T10:00")
    home.mail(RECEIPT)
    QuietStore(home.settings.data_dir).save_window("42", {"start": "09:00", "end": "12:00", "days": [], "urgent": ""})
    assert not home.at("2030-01-07T10:00")
    home.pending = True
    assert not home.at("2030-01-07T12:30")
    home.pending = False
    assert len(home.at("2030-01-07T12:40")) == 1


def test_restart_and_failed_send(home):
    home.mail(RECEIPT)
    home.fail = True
    with pytest.raises(OSError):
        home.at("2030-01-07T10:00")
    assert home.say("yes") is None
    home.fail = False
    assert len(home.at("2030-01-07T10:01")) == 1
    home.start()
    assert not home.at("2030-01-07T11:00")
    assert "Saved a draft" in home.say("yes")  # the question survives a restart


def test_briefing_carries_it_when_one_is_coming(home, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")
    monkeypatch.setattr(briefing, "nb_briefing_enabled", lambda: True)
    home.mail(RECEIPT)
    service = briefing.get_briefing_service(home.settings)
    service.store.upsert(briefing.BriefingSchedule("42", 8, 0, TZ.key, True, None, "2030-01-01T00:00:00+00:00"))
    assert not home.at("2030-01-07T10:00")
    home.now = datetime(2030, 1, 8, 8, tzinfo=TZ).timestamp()
    service._now_ms, service._deliver = lambda: int(home.now * 1000), home.deliver
    home.fail = True
    with pytest.raises(OSError):
        asyncio.run(service._send_due(SimpleNamespace(id=briefing._BRIEFING_JOB_ID, payload=SimpleNamespace(origin_chat_id="42", message="briefing"))))
    assert nudges.for_briefing(home.settings.data_dir, "42")[0]  # not lost with the failed briefing
    home.fail = False
    service.store.upsert(briefing.BriefingSchedule("42", 8, 0, TZ.key, True, None, "2030-01-01T00:00:01+00:00"))
    asyncio.run(service._send_due(SimpleNamespace(id=briefing._BRIEFING_JOB_ID, payload=SimpleNamespace(origin_chat_id="42", message="briefing"))))
    assert "Morning briefing" in home.sent[-1] and "The return window for Northwind" in home.sent[-1]
    assert not home.at("2030-01-08T10:00") and "Saved a draft" in home.say("yes")


def test_too_late_for_the_briefing_is_said_today(home, monkeypatch):
    monkeypatch.setattr(briefing, "nb_briefing_enabled", lambda: True)
    briefing.get_briefing_service(home.settings).store.upsert(briefing.BriefingSchedule("42", 8, 0, TZ.key, True, None, "2030-01-01T00:00:00+00:00"))
    home.mail(RECEIPT)
    assert "(today)" in home.at("2030-01-10T10:00")[0]


def test_off_and_on_in_plain_words(home):
    assert "won't bring up" in home.say("please stop nudging me")
    home.mail(RECEIPT)
    assert not home.at("2030-01-07T10:00")
    assert "I'll bring up" in home.say("nudge me again")
    assert len(home.at("2030-01-07T10:05")) == 1


def test_flag_off_does_nothing(home, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_NUDGES_ENABLED", "0")
    assert home.say("stop nudging me") is None
    assert nudges.for_briefing(home.settings.data_dir, "42")[0] == ""
