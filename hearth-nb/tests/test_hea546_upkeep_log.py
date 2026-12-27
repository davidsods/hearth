"""The maintenance log: dates, due dates, confirmed entries and reminders, and what is left alone (HEA-546). Synthetic data only."""

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from hearth_nb import app, apple_reminders, data_export, upkeep_log
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.reminders import runtime
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.turn_policy import route_turn
from hearth_nb.upkeep_log import Entry, Log, read_past

_CHAT = _USER = "12345"
_TODAY = date(2090, 6, 10)  # a Saturday


@pytest.fixture
def local(monkeypatch, tmp_path):
    for name, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9", "HEARTH_EGRESS_EVAL_MODE": "1",
        upkeep_log.FLAG: "1", "HEARTH_NB_REMINDERS_ENABLED": "1", "HEARTH_NB_APPLE_REMINDERS_ENABLED": "0", "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0", "HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr(upkeep_log, "_today", lambda: _TODAY)

    async def route(text, *_args, **_kwargs):
        return route_turn(text)

    monkeypatch.setattr(app, "resolve_turn_route", route)
    runtime.reset_reminder_service_for_tests()
    settings = app.load_settings()
    yield SimpleNamespace(settings=settings, gate=approval_gate_for(settings), log=Log(settings.data_dir, _CHAT))
    runtime.reset_reminder_service_for_tests()


def fill(local):
    for entry in (
        Entry("HVAC filter", "replace", "changed", date(2089, 12, 1), every=3, unit="month"), Entry("HVAC filter", "replace", "changed", date(2090, 3, 20), every=3, unit="month"),
        Entry("Oil change", "replace", "", date(2090, 2, 1), 42_500, "miles", 6, "month", 5000), Entry("Tires", "rotate", "rotated", date(2090, 1, 5), every=4, unit="month"),
        Entry("Tires", "replace", "replaced", date(2088, 4, 2)), Entry("Smoke detector batteries", "replace", "replaced", date(2090, 1, 1), every=1, unit="year"),
    ):
        local.log.add(entry)


async def _chat(local, text, chat_id=_CHAT):
    return await app.chat(text, settings=local.settings, chat_id=chat_id, user_id=_USER, approval_gate=local.gate, source_message_id="11")


def _say(local, text, **who):
    return asyncio.run(_chat(local, text, **who))


def _confirm(local, reply, answer="yes"):
    mark_confirm_delivered_after_send(local.gate, _CHAT, local.gate.get_pending(_CHAT).action_id, user_id=_USER, sent_text=reply)
    return _say(local, answer)


def _handled(local, text):
    """The feature's own reply, or None when the message isn't for it."""
    ctx = SimpleNamespace(user_text=text, settings=local.settings, chat_id=_CHAT, user_id=_USER, approval_gate=local.gate, model_user_text=None, doc_view=None, file_context=None)
    reply = asyncio.run(upkeep_log.handle_turn(ctx)) if upkeep_log.should_run(ctx) else None
    if local.gate.get_pending(_CHAT):
        local.gate.handle_user_reply(_CHAT, "no", user_id=_USER)
    return reply


# ---------------------------------------------------------------- dates


@pytest.mark.parametrize(("words", "wanted"), [
    ("today", _TODAY), ("yesterday", date(2090, 6, 9)), ("3 weeks ago", date(2090, 5, 20)), ("two months ago", date(2090, 4, 10)), ("a year ago", date(2089, 6, 10)), ("Friday", date(2090, 6, 9)),
    ("last Saturday", date(2090, 6, 3)), ("June 5", date(2090, 6, 5)), ("June 15", date(2089, 6, 15)), ("5 March 2088", date(2088, 3, 5)), ("2090-01-02", date(2090, 1, 2)), ("5/25", date(2090, 5, 25)),
    ("Feb 29", date(2088, 2, 29)),
])
def test_past_dates(words, wanted):
    assert read_past(words, _TODAY) == wanted


@pytest.mark.parametrize("words", ["2090-07-01", "June 11 2090", "last summer", "4/5", "February 30"])
def test_future_and_unclear_dates_are_questioned(words):
    with pytest.raises(upkeep_log._Say):
        read_past(words, _TODAY)


@pytest.mark.parametrize(("done", "every", "unit", "due"), [
    ("2090-01-31", 1, "month", "2090-02-28"), ("2088-02-29", 1, "year", "2089-02-28"), ("2090-11-30", 3, "month", "2091-02-28"), ("2090-06-10", 90, "day", "2090-09-08"), ("2090-06-10", 2, "week", "2090-06-24"),
])
def test_due_dates(done, every, unit, due):
    assert Entry("X", "", "", date.fromisoformat(done), every=every, unit=unit).due() == date.fromisoformat(due)


# ---------------------------------------------------------------- logging


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_one_yes_logs_it_and_adds_the_reminder(local, answer):
    reply = _say(local, "I changed the HVAC filter today, remind me every 3 months")
    assert "HVAC filter (changed): June 10, 2090" in reply and "add a reminder to this chat for September 10, 2090 at 9:00 AM" in reply
    service = runtime.get_reminder_service(local.settings)
    assert not local.log.all() and not service.store.list_pending()
    done = _confirm(local, reply, answer)
    if answer == "no":
        assert not local.log.all() and not service.store.list_pending()
        return
    assert "Logged HVAC filter" in done and "Reminder set for September 10, 2090" in done
    [entry], [row] = local.log.all(), service.store.list_pending()
    assert (entry.item, entry.action, entry.done_on, entry.every, entry.unit, entry.category) == ("HVAC filter", "replace", _TODAY, 3, "month", "Home")
    assert row.text == "HVAC filter is due (last done June 10, 2090)"


def test_apple_reminders_are_used_when_they_are_on(local, monkeypatch):
    fake = apple_reminders.FakeAppleRemindersBackend()
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setattr(apple_reminders, "_backend", lambda: fake)
    reply = _say(local, "I changed the HVAC filter today, remind me every 3 months")
    assert "in Apple Reminders for September 10, 2090" in reply and not fake.writes
    assert "Added 'HVAC filter is due (last done June 10, 2090)' to Apple Reminders" in _confirm(local, reply)
    [written] = fake.writes
    assert written["due_at"].astimezone(upkeep_log.ZoneInfo(runtime.default_user_timezone())).isoformat()[:16] == "2090-09-10T09:00"
    assert not runtime.get_reminder_service(local.settings).store.list_pending()


@pytest.mark.parametrize(("text", "wanted"), [
    ("changed HVAC filter today, remind me every 3 months", "HVAC filter (changed): June 10, 2090"), ("Oil change at 42,500 miles", "Oil change: June 10, 2090, at 42,500 miles"),
    ("I got an oil change yesterday at 42500 miles", "Oil change: June 9, 2090, at 42,500 miles"), ("Log an oil change at 42,500 miles on June 1", "Oil change: June 1, 2090, at 42,500 miles"),
    ("Log that I cleaned the gutters last Saturday", "Gutters (cleaned): June 3, 2090"), ("I just replaced the smoke detector batteries", "Smoke detector batteries (replaced): June 10, 2090"), ("We replaced the smoke detector batteries on May 2", "Smoke detector batteries (replaced): May 2, 2090"),
    ("I rotated my tires 2 weeks ago", "Tires (rotated): May 27, 2090"), ("I had the furnace serviced on March 3", "Furnace (serviced): March 3, 2090"), ("I've descaled the espresso machine today, every 2 months", "Espresso machine (descaled): June 10, 2090"),
    ("Add haircut to my maintenance log", "Haircut: June 10, 2090"), ("Log a dental cleaning on April 4, every 6 months", "Dental cleaning: April 4, 2090"),
    ("Log tire rotation at 80,000 km, every 10,000 km", "Tire rotation: June 10, 2090, at 80,000 km"), ("Record: changed the cabin filter today. Note: Fixture brand, size 20", "Cabin filter (changed): June 10, 2090 (Fixture brand, size 20)"),
    ("I cleaned the dryer vent today and remind me every year please", "Dryer vent (cleaned): June 10, 2090"), ("Changed the oil in the Honda today at 61,200 miles", "Oil in the Honda (changed): June 10, 2090, at 61,200 miles"), ("Just had my oil changed at 61,200 miles", "Oil (changed): June 10, 2090, at 61,200 miles"),
    ("Got new tires on May 3 at 58,000 miles", "Tires (replaced): May 3, 2090, at 58,000 miles"), ("Tires rotated today", "Tires (rotated): June 10, 2090"), ("Changed HVAC filter", "HVAC filter (changed): June 10, 2090"),
    ("Replaced the water filter in the fridge, remind me in 6 months", "Repeats every 6 months, so it is due on December 10, 2090"), ("I got a haircut today", "Haircut: June 10, 2090"),
    ("Add to my maintenance log: replaced wiper blades today", "Wiper blades (replaced): June 10, 2090"), ("Please log that the gutters were cleaned yesterday", "Gutters (cleaned): June 9, 2090"),
    ("Log this: replaced wiper blades today", "Wiper blades (replaced): June 10, 2090"), ("Put water heater flush in my maintenance log, June 2", "Water heater flush: June 2, 2090"),
])
def test_ways_to_log(local, text, wanted):
    assert wanted in (_handled(local, text) or "")


@pytest.mark.parametrize(("text", "every"), [
    ("every 6 months or 5,000 miles", "every 6 months or 5,000 miles"), ("every 5,000 miles or 6 months", "every 6 months or 5,000 miles"), ("every 5000 miles", "every 5,000 miles"), ("yearly", "every year"),
    ("twice a year", "every 6 months"), ("every 90 days", "every 90 days"), ("every other month", "every 2 months"), ("every quarter", "every 3 months"),
])
def test_intervals(local, text, every):
    assert f"Repeats {every}, so it" in _handled(local, f"Log an oil change at 42,500 miles, {text}")


@pytest.mark.parametrize(("text", "said"), [
    ("I changed the oil today, remind me", "How often should I remind you?"), ("I changed the oil today, remind me every 5,000 miles", "How often should I remind you?"),
    ("Log an oil change on August 1 2090", "hasn't happened yet"), ("Log an oil change last summer", "Which day was that?"), ("Log an oil change at 80,000 km, every 5,000 miles", "miles or kilometers"),
    ("Log an oil change today, note: my password is hunter2", "can't store passwords"), ("Log an oil change on January 2, remind me every 2 weeks", "no later day to remind you on"),
])
def test_unclear_logs_are_questioned(local, text, said):
    assert said in _handled(local, text) and not local.log.all()


def test_a_new_entry_keeps_the_name_and_interval_of_the_last_one(local):
    fill(local)
    _confirm(local, _say(local, "I replaced the furnace filter today"))
    newest = local.log.all()[0]
    assert (newest.item, newest.done_on, newest.every, newest.unit) == ("HVAC filter", _TODAY, 3, "month") and len(local.log.all()) == 7
    _confirm(local, _say(local, "Changed the oil today at 47,100 miles"))
    newest = local.log.all()[0]
    assert (newest.item, newest.odometer, newest.every_distance) == ("Oil change", 47_100, 5000)


# ---------------------------------------------------------------- questions


@pytest.mark.parametrize(("text", "said"), [
    ("When did I last change the furnace filter?", "HVAC filter (changed): last done 82 days ago, on March 20, 2090. It is due on June 20, 2090."), ("When did I last change the oil?", "42,500 miles"),
    ("When was my last oil change?", "February 1, 2090"), ("When were the tires last rotated?", "January 5, 2090"), ("When did I last replace my tires?", "April 2, 2088"), ("How long since I last rotated the tires?", "156 days ago"),
    ("When did I last have the oil changed?", "February 1, 2090"), ("What was the mileage at my last oil change?", "42,500 miles"), ("When is my next oil change due?", "August 1, 2090 or at 47,500 miles"),
    ("When should I change the HVAC filter again?", "June 20, 2090"), ("Is my HVAC filter due?", "June 20, 2090"), ("When's the next tire rotation?", "was due on May 5, 2090"), ("Show the history of the HVAC filter", "2 entries"),
    ("When do I need to replace the tires?", "don't know how often"), ("When did I last clean the gutters?", "I don't have that in your maintenance log"), ("When did I last change the tires?", "April 2, 2088"), ("Last oil change?", "February 1, 2090"), ("When was the last time I changed the oil?", "42,500 miles"),
    ("When was the last time the tires were rotated?", "January 5, 2090"), ("What's overdue in my maintenance log?", "Tires: was due"), ("Is any maintenance overdue?", "Tires: was due"), ("When is my HVAC filter due for a change?", "June 20, 2090"),
    ("Do I need to change the HVAC filter?", "June 20, 2090"), ("What car maintenance have I done?", "Oil change"),
    ("What maintenance is due soon?", "Overdue:\n- Tires: was due on May 5, 2090"), ("What maintenance is due soon?", "HVAC filter: June 20, 2090"), ("Any upkeep due this month?", "HVAC filter"),
    ("What home maintenance is coming up in the next 60 days?", "Oil change: August 1, 2090"), ("Show overdue maintenance", "Tires"), ("Show my maintenance log", "Car:\n- Oil change"), ("Show my maintenance log", "Home:\n- HVAC filter"),
])
def test_questions(local, text, said):
    fill(local)
    assert said in (_handled(local, text) or "") and len(local.log.all()) == 6


def test_two_jobs_that_fit_are_asked_about(local):
    fill(local)
    assert _handled(local, "Remind me when the tires are due") == "Which one do you mean: Tires (rotated) or Tires (replaced)?"


# ---------------------------------------------------------------- changing


def test_change_the_interval_and_delete(local):
    fill(local)
    reply = _say(local, "Set the HVAC filter to every 2 months")
    assert "every 2 months" in reply and "(was every 3 months)" in reply and local.log.all()[0].every == 3
    assert "now repeats every 2 months" in _confirm(local, reply) and local.log.all()[0].every == 2
    reply = _say(local, "Delete the last HVAC filter entry")
    assert "Delete this entry for HVAC filter (changed)" in reply and "March 20, 2090" in reply
    assert "Deleted 1 entry" in _confirm(local, reply) and len(local.log.all()) == 5
    reply = _say(local, "Remove the oil change from my maintenance log")
    assert "Deleted 1 entry for Oil change" in _confirm(local, reply) and len(local.log.all()) == 4
    assert "don't have dishwasher" in _handled(local, "Remove dishwasher from my maintenance log")


def test_reminder_later_and_when_it_cannot_be_made(local, monkeypatch):
    fill(local)
    reply = _say(local, "Remind me when the HVAC filter is due")
    assert "June 20, 2090 at 9:00 AM" in reply
    assert "Reminder set for" in _confirm(local, reply) and len(runtime.get_reminder_service(local.settings).store.list_pending()) == 1
    assert "no later day to remind you on" in _handled(local, "Remind me about my next tire rotation")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert "turned off" in _handled(local, "Remind me when the HVAC filter is due")


def test_chats_have_their_own_logs_and_the_export_has_the_log(local):
    fill(local)
    assert _say(local, "Show my maintenance log", chat_id="999") == upkeep_log.EMPTY
    found, _masked = data_export.collect(local.settings.data_dir, chat_id=_CHAT, user_id=_USER, library="owner")
    assert len(found["upkeep"]) == 6 and found["upkeep"][0]["item"] == "HVAC filter"


# ---------------------------------------------------------------- what is left alone


@pytest.mark.parametrize("text", [
    "I changed my mind today", "I changed the meeting to every 3 weeks", "I cleaned the kitchen today", "I replaced the battery in the remote today", "I got a new job yesterday", "I had pizza last night",
    "I tested positive yesterday", "How often should I change my oil?", "Remind me to change the HVAC filter tomorrow", "Remind me every Monday to take out the trash", "Remind me every 3 months to call Ana",
    "I need to change the oil today", "I haven't changed the oil this year", "Should I change the oil every 5,000 miles?", "When did I last see Ana?", "When did I last change my password?", "When was my last meeting?",
    "Log my weight today", "Track my package", "Add milk to my groceries", "Add an oil change to my calendar on June 20", "Schedule an oil change", "When is my next dentist appointment?", "What's due this week?",
    "I did my homework today", "I ran 5 miles today", "The car is at 42,500 miles", "How do I change a tire?", "Set a timer for 5 minutes", "Is the report due?", "When is rent due?", "Change the briefing to every weekday",
    "Email Ana that I changed the oil today", "I drove 300 miles yesterday", "Record a note that I like tea", "What did I change yesterday?", "I had a dentist appointment yesterday", "Show my search history",
    "I swapped seats with Ana on Friday", "Delete my browser history", "Set the thermostat to 70", "Did I change the oil?",
    "I got a new truck today", "I had a flat tire yesterday", "I tested the engine code every day", "We drained the pool of candidates last month", "Oil prices last month", "I had water today", "I had oil on my shirt yesterday",
    "I replaced Ana on the car team today", "I had my eye on that car last week", "Got a parking ticket for the car on Friday", "Track the storm every day", "Car insurance is due every 6 months", "When was the last oil crisis?",
    "How long since the last ice age?", "Lens change every year on Sony cameras", "I changed the oil and now the car smells", "Last week", "Last question", "I had my car stolen today", "I got water in my ear today",
    "Do I need to change trains?", "Do I need to get a visa?", "What did I do yesterday?", "I cleaned the car with Ana today",
])
def test_leaves_other_messages_alone(local, text):
    fill(local)
    assert _handled(local, text) is None and len(local.log.all()) == 6


def test_flag_off(local, monkeypatch):
    ctx = SimpleNamespace(user_text="Show my maintenance log", user_id=_USER, model_user_text=None, doc_view=None, file_context=None)
    assert upkeep_log.should_run(ctx)
    monkeypatch.setenv(upkeep_log.FLAG, "0")
    assert not upkeep_log.should_run(ctx)
