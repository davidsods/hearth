"""HEA-499: offer starter routines after the first connection and save only the picked ones (synthetic data, fake clock)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import scheduled_tasks, starter_routines, triggers
from hearth_nb.calendar_read import CalendarEvent, FakeCalendarBackend, set_calendar_backend_for_tests
from hearth_nb.mail.runtime import FakeMailBackend, MailMessageRow, set_mail_backend_for_tests
from hearth_nb.memory import bootstrap
from hearth_nb.permission_check import probe
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.schedule import slot_time
from hearth_nb.store.db import drop_hearth_db_handle, resolve_hearth_db_path

TZ = ZoneInfo("America/New_York")
START = datetime(2030, 1, 7, 9, tzinfo=TZ)  # a Monday; far ahead because Mail's age filter uses the real clock


def event(title: str, days: int, hour: int = 10, **kw) -> CalendarEvent:
    begins = START.replace(hour=hour) + timedelta(days=days)
    return CalendarEvent(title, begins, begins + timedelta(minutes=30), **kw)


def mail(number: int, sender: str, subject: str = "Hi", body: str = "Synthetic text") -> MailMessageRow:
    return MailMessageRow(str(number), sender, subject, (START - timedelta(days=1, minutes=number)).isoformat(), body=body)


MAYA, SAM = "Maya Lin <maya@example.com>", "Sam Chen <sam@example.com>"
INBOX = (mail(1, MAYA), mail(2, MAYA), mail(3, MAYA), mail(4, SAM), mail(5, SAM), mail(6, "Deals <news@shop.example>"),
         mail(7, "Deals <news@shop.example>"), mail(8, "Shop <orders@store.example>", "Order confirmation #RET42",
                                                   "Merchant: Finch Supply\nReturn by: 2030-01-18"))


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ.key)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    for name in ("STARTER_ROUTINES", "EVENT_TRIGGERS", "SCHEDULED_TASKS", "ROUTINE_MANAGER", "MAIL_READ", "CALENDAR_READ", "ORDERS_RETURNS"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    for name in ("MEMORY_BOOTSTRAP", "BRIEFING", "QUIET_HOURS"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "0")
    now, answers, asked = [START], [], []
    for module in (starter_routines, triggers):
        monkeypatch.setattr(module, "clock", lambda: now[0].timestamp())
    monkeypatch.setattr(scheduled_tasks, "runner_ready", lambda: True)
    set_mail_backend_for_tests(FakeMailBackend(INBOX))
    set_calendar_backend_for_tests(FakeCalendarBackend([event("Budget sync", 1), event("Budget sync", 8), event("Lunch", 2)]))
    probe.set_permission_probe_backend_for_tests(probe.FakePermissionProbeBackend({"calendars": "granted", "automation_mail": "granted"}))

    async def model(settings, *, model_cls, user, **kw):
        asked.append(user)
        value = answers.pop(0)
        return None if value is None else model_cls.model_validate(value)

    monkeypatch.setattr(starter_routines.research_ollama, "ollama_json_chat", model)

    async def deliver(chat: str, body: str) -> None:
        raise AssertionError("nothing is sent during setup")

    settings = SimpleNamespace(data_dir=tmp_path, telegram_allowed_chat_ids=(42,), telegram_allow_unrestricted=False)
    monkeypatch.setattr(bootstrap, "_is_chat_text", lambda text: True)  # the eval case covers the real turn context
    monkeypatch.setattr(triggers, "_SERVICE", triggers.TriggerService(settings, deliver))
    starter_routines._pending.clear()
    starter_routines._not_connected.clear()
    yield SimpleNamespace(settings=settings, now=now, answers=answers, asked=asked, monkeypatch=monkeypatch, data=tmp_path)
    starter_routines._pending.clear()
    set_mail_backend_for_tests(None)
    set_calendar_backend_for_tests(None)
    probe.set_permission_probe_backend_for_tests(None)
    drop_hearth_db_handle(resolve_hearth_db_path(tmp_path))


def context(env, text: str, chat: str = "42"):
    return SimpleNamespace(settings=env.settings, trace_channel="hearth-nb", chat_id=chat, user_id=chat, user_text=text, model_user_text=None)


def offered(env, chat: str = "42") -> bool:
    ctx = context(env, "Hello", chat)
    return starter_routines.eligible(ctx) and asyncio.run(starter_routines.offer(ctx, "Hi.")) != "Hi."


def say(env, text: str, *answers: dict, chat: str = "42") -> str | None:
    ctx = context(env, text, chat)
    env.answers.extend(answers)
    return asyncio.run(starter_routines.handle_turn(ctx)) if starter_routines.turn_should_run(ctx) else None


def saved(env) -> tuple[list[str], list[str]]:
    return ([t.describe() for t in triggers.TriggerStore(env.data).list("42")],
            [f"{j.schedule_text}: {j.request_text}" for j in open_store(env.data).list_for_chat("42")])


def suggestions(env) -> str:
    assert offered(env)
    reply = say(env, "skip")
    assert reply is not None
    return reply


def test_offer_is_made_once_even_after_a_restart(env) -> None:
    assert offered(env)
    starter_routines._pending.clear()
    assert not offered(env)


@pytest.mark.parametrize("flag", ["STARTER_ROUTINES", "BOTH_SOURCES", "NOTHING_TO_RUN"])
def test_no_offer_without_the_flag_a_source_or_a_running_feature(env, flag) -> None:
    names = {"BOTH_SOURCES": ("MAIL_READ", "CALENDAR_READ"), "NOTHING_TO_RUN": ("EVENT_TRIGGERS", "SCHEDULED_TASKS")}.get(flag, (flag,))
    for name in names:
        env.monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "0")
    assert not offered(env)
    for name in names:
        env.monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    env.now[0] += timedelta(hours=2)
    assert offered(env)  # a refusal is not remembered as an offer


def test_no_offer_in_a_chat_that_gets_no_messages(env) -> None:
    assert not offered(env, "-7")
    assert not offered(env, "99")


def test_offer_waits_for_the_memory_bootstrap_and_its_summary(env) -> None:
    from hearth_nb.document_memory import hearth_db_store
    from time import monotonic

    env.monkeypatch.setenv(bootstrap.FLAG, "1")
    assert not offered(env)
    store = hearth_db_store(env.data)
    with store._lock, store._conn:
        store._conn.execute("INSERT INTO storage_meta VALUES (?, 'yes')", (bootstrap._MARKER,))
    scope = (store.path.resolve(), "hearth-nb", "42", "42")
    bootstrap._pending[scope] = bootstrap.Review([], [], monotonic() + 600, None, None)
    try:
        assert not offered(env)
    finally:
        del bootstrap._pending[scope]
    assert offered(env)


def test_proposals_come_from_the_users_own_apps(env) -> None:
    reply = suggestions(env)
    assert "1. Tell you what's on your calendar every day at 8:00 AM." in reply
    assert '2. Brief you 20 minutes before each meeting about "Budget sync". It repeats on your calendar.' in reply
    assert "3. Tell you about new mail from Maya Lin. They sent you 3 emails" in reply
    assert "4. Check your mail for return deadlines every Monday at 8:00 AM. Your Finch Supply order can go back until January 18." in reply
    assert "5. Tell you about new mail from Sam Chen." in reply
    assert not any(word in reply for word in ("Deals", "Lunch", "6.", "cron", "* *", "HEARTH"))
    assert saved(env) == ([], [])


def test_answers_shape_the_proposals(env) -> None:
    offered(env)
    reply = say(env, "About 6:45 and anything from the school", {"kind": "answer", "start_time": "06:45", "watch": ["anything from the school"]},
                {"kind": "mail", "sender": "the school", "topic": "", "minutes": 0, "folder": ""})
    assert "1. Tell you about new mail from the school. You asked me to watch for this." in reply
    assert "every day at 6:45 AM. That's when you start your day." in reply


def test_invented_time_and_unwatchable_things_are_not_used(env) -> None:
    offered(env)
    reply = say(env, "watch the weather please", {"kind": "answer", "start_time": "05:00", "watch": ["the weather", "my bank"]},
                {"kind": "none", "sender": "", "topic": "", "minutes": 0, "folder": ""})
    assert "8:00 AM" in reply and "5:00" not in reply
    assert "I can't watch for \"the weather\" yet." in reply and "my bank" not in reply


@pytest.mark.parametrize(("pick", "answers", "kept"), [
    ("2 and 4", (), (1, 1)), ("2, 3", (), (2, 0)), ("All!", (), (3, 2)), ("none", (), (0, 0)), ("Not now.", (), (0, 0)),
    ("the calendar ones", ({"kind": "some", "items": [1, 2]},), (1, 1)),
])
def test_only_picked_items_are_saved(env, pick, answers, kept) -> None:
    suggestions(env)
    reply = say(env, pick, *answers)
    found, jobs = saved(env)
    assert (len(found), len(jobs)) == kept
    assert reply.startswith("Done. I turned on:" if any(kept) else "OK. Nothing was set up.")
    assert say(env, "1") is None  # the list is closed


def test_saved_items_match_what_was_shown(env) -> None:
    suggestions(env)
    say(env, "all")
    found, _ = saved(env)
    assert found == ['Brief you 20 minutes before each meeting about "Budget sync"', "Tell you about new mail from Maya Lin",
                     "Tell you about new mail from Sam Chen"]
    weekly, daily = sorted(open_store(env.data).list_for_chat("42"), key=lambda job: job.schedule_text)  # "Every Monday", "Every day"
    assert daily.read_only and weekly.read_only and daily.tz == TZ.key
    after = START + timedelta(minutes=1)
    assert slot_time(daily.cron_expr, after, forward=True) == START.replace(hour=8) + timedelta(days=1)
    assert slot_time(weekly.cron_expr, after, forward=True) == START.replace(hour=8) + timedelta(days=7)


def test_wrong_number_saves_nothing_and_keeps_the_list_open(env) -> None:
    suggestions(env)
    assert "There's no number 9" in say(env, "1 and 9")
    assert saved(env) == ([], [])
    say(env, "1")
    assert len(saved(env)[1]) == 1


@pytest.mark.parametrize("answer", [None, {"kind": "other", "items": []}, {"kind": "some", "items": []}])
def test_unrelated_or_unclear_reply_saves_nothing_and_goes_on(env, answer) -> None:
    suggestions(env)
    assert say(env, "What's the weather?", answer) is None
    assert saved(env) == ([], [])


def test_offer_expires(env) -> None:
    suggestions(env)
    env.now[0] += timedelta(minutes=11)
    assert say(env, "all") is None
    assert saved(env) == ([], [])


@pytest.mark.parametrize(("off", "gone"), [("EVENT_TRIGGERS", ("new mail", "Brief you")), ("SCHEDULED_TASKS", ("on your calendar every", "return deadlines")),
                                            ("MAIL_READ", ("mail",)), ("ORDERS_RETURNS", ("return deadlines",))])
def test_switched_off_features_are_not_offered(env, off, gone) -> None:
    env.monkeypatch.setenv(f"HEARTH_NB_{off}_ENABLED", "0")
    reply = suggestions(env)
    assert not any(phrase in reply for phrase in gone)
    assert "3. " in reply or off == "MAIL_READ"


def test_feature_switched_off_after_the_list_is_reported(env) -> None:
    suggestions(env)
    env.monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "0")
    reply = say(env, "1 and 2")
    assert "Done. I turned on:\n• Brief you" in reply and "I couldn't turn on:\n• Tell you what's on your calendar" in reply
    assert saved(env)[1] == []


def test_asking_again_skips_what_is_already_on(env) -> None:
    suggestions(env)
    say(env, "2 and 3")
    assert "What time do you usually start your day" in say(env, "Suggest some routines for me")
    reply = say(env, "skip")
    assert "Budget sync" not in reply and "Maya" not in reply and "Sam Chen" in reply


def test_briefing_is_offered_when_it_is_on(env) -> None:
    from hearth_nb.briefing.runtime import SQLiteBriefingStore, reset_briefing_service_for_tests

    env.monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")
    reset_briefing_service_for_tests()
    try:
        assert "1. Send your daily briefing every day at 8:00 AM." in suggestions(env)
        assert "Done." in say(env, "1")
        row = SQLiteBriefingStore(resolve_hearth_db_path(env.data)).get()
        assert (row.chat_id, row.hour, row.minute, row.enabled) == ("42", 8, 0, True)
    finally:
        reset_briefing_service_for_tests()


def test_default_time_is_after_the_users_quiet_hours(env) -> None:
    from hearth_nb.quiet_hours import QuietStore

    env.monkeypatch.setenv("HEARTH_NB_QUIET_HOURS_ENABLED", "1")
    QuietStore(env.data).save_window("42", {"days": [], "start": "22:00", "end": "09:30", "urgent": ""})
    assert "every day at 9:30 AM" in suggestions(env)


def test_every_saved_request_reaches_its_reader_when_it_runs_alone(env) -> None:
    """Without this wording the unattended run gets no mail or calendar tool."""
    from hearth_nb.calendar_read import user_message_requests_calendar_read
    from hearth_nb.mail.runtime import user_message_requests_mail_read
    from hearth_nb.scheduled_tasks.guard import preflight_refusal

    env.monkeypatch.setenv("HEARTH_NB_EVENT_TRIGGERS_ENABLED", "0")
    suggestions(env)
    texts = [p.job.request_text for p in starter_routines._pending[next(iter(starter_routines._pending))].proposals]
    assert len(texts) == 3
    for text in texts:
        assert preflight_refusal(text) is None
        assert (user_message_requests_mail_read if "email" in text else user_message_requests_calendar_read)(text), text
