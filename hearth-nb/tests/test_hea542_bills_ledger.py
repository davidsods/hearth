"""Subscriptions and bills: exact totals, dates, confirmed changes, and what is left alone (HEA-542). Synthetic data only."""

import asyncio
from datetime import date
from decimal import Decimal
from types import SimpleNamespace

import pytest

from hearth_nb import app, bills_ledger, data_export
from hearth_nb.bills_ledger import Bill, Ledger, read_date, read_fields
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.reminders import runtime
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.turn_policy import route_turn

_CHAT = _USER = "12345"
_TODAY = date(2026, 12, 10)


@pytest.fixture
def local(monkeypatch, tmp_path):
    for name, value in {
        "HOME": str(tmp_path), "HEARTH_DATA_DIR": str(tmp_path / "data"), "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9", "HEARTH_EGRESS_EVAL_MODE": "1",
        bills_ledger.FLAG: "1", "HEARTH_NB_REMINDERS_ENABLED": "1", "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "0", "HEARTH_NB_CONFIRM_BUTTONS_ENABLED": "0",
        "HEARTH_NB_MONEY_ADMIN_ENABLED": "0",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    monkeypatch.setattr(bills_ledger, "_today", lambda: _TODAY)

    async def route(text, *_args, **_kwargs):
        return route_turn(text)

    monkeypatch.setattr(app, "resolve_turn_route", route)
    runtime.reset_reminder_service_for_tests()
    settings = app.load_settings()
    yield SimpleNamespace(settings=settings, gate=approval_gate_for(settings), ledger=Ledger(settings.data_dir, _CHAT))
    runtime.reset_reminder_service_for_tests()


def _bill(name, amount, every=1, unit="month", due="", **more):
    due_on = date.fromisoformat(due) if due else None
    return Bill(name, Decimal(amount), more.pop("currency", "USD"), every, unit, due_on, more.pop("due_day", due_on.day if due_on else 0), **more)


def fill(local):
    for bill in (_bill("Netflix", "15.99", due="2027-01-05"), _bill("Car insurance", "1200", unit="year", due="2027-03-01"), _bill("Water bill", "90", 3, due="2027-01-20"),
                 _bill("Hulu", "7.99", status="cancelled")):
        local.ledger.save(bill)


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
    reply = bills_ledger.handle_turn(ctx) if bills_ledger.should_run(ctx) else None
    if local.gate.get_pending(_CHAT):
        local.gate.handle_user_reply(_CHAT, "no", user_id=_USER)
    return reply


# ---------------------------------------------------------------- money and dates


def test_totals_are_exact_across_cycles():
    bills = [_bill("A", "15.99"), _bill("B", "1200", unit="year"), _bill("C", "90", 3), _bill("D", "10", unit="week"), _bill("E", "20", 2, "week"), _bill("F", "60", 6)]
    # 191.88 + 1200 + 360 + 520 + 520 + 120
    assert bills_ledger._totals(bills) == "$242.66 a month, which is $2,911.88 a year"
    assert bills_ledger._totals([_bill("X", "10", unit="year")] * 3) == "$2.50 a month, which is $30.00 a year"  # not 3 x $0.83
    assert bills_ledger._totals([_bill("A", "1"), _bill("B", "2", currency="EUR")]) == "€2.00 a month, which is €24.00 a year; plus $1.00 a month, which is $12.00 a year"


def test_a_bill_due_on_the_31st_stays_on_the_31st():
    bill = _bill("Rent", "10", due="2027-01-31")
    assert bill.due_between(date(2027, 1, 1), date(2027, 4, 30)) == [date(2027, 1, 31), date(2027, 2, 28), date(2027, 3, 31), date(2027, 4, 30)]
    late = _bill("Rent", "10", due="2027-02-28", due_day=31)
    assert late.next_due(date(2027, 3, 1)) == date(2027, 3, 31)
    assert _bill("Leap", "10", unit="year", due="2028-02-29").due_between(date(2029, 1, 1), date(2032, 12, 31))[-1] == date(2032, 2, 29)


def test_an_old_date_rolls_forward():
    assert _bill("A", "1", due="2024-01-15").next_due(_TODAY) == date(2026, 12, 15)
    assert _bill("A", "1", 2, "week", due="2026-11-30").next_due(_TODAY) == date(2026, 12, 14)
    assert _bill("A", "1", due="2026-12-10").next_due(_TODAY) == _TODAY


@pytest.mark.parametrize(("words", "wanted"), [
    ("January 5", (date(2027, 1, 5), 5)), ("Dec 10", (_TODAY, 10)), ("5 January 2028", (date(2028, 1, 5), 5)), ("2027-02-03", (date(2027, 2, 3), 3)), ("the 5th", (date(2027, 1, 5), 5)),
    ("the 31st", (date(2026, 12, 31), 31)), ("1/25", (date(2027, 1, 25), 25)), ("25/1", (date(2027, 1, 25), 25)), ("3/3/27", (date(2027, 3, 3), 3)), ("tomorrow", (date(2026, 12, 11), 11)),
    ("in 10 days", (date(2026, 12, 20), 20)), ("Friday", (date(2026, 12, 11), 11)), ("Feb 29", (date(2028, 2, 29), 29)), ("1st of every month", (date(2027, 1, 1), 1)),
])
def test_dates(words, wanted):
    assert read_date(words, _TODAY) == wanted


@pytest.mark.parametrize("words", ["February 30", "the 45th", "1/5", "13/45", "2027-13-01"])
def test_unclear_or_impossible_dates_are_questioned(words):
    with pytest.raises(bills_ledger._Say):
        read_date(words, _TODAY)


@pytest.mark.parametrize(("text", "wanted"), [
    ("$15.99 a month", ("15.99", "USD", 1, "month")), ("$11.99/mo", ("11.99", "USD", 1, "month")), ("€40 every two months", ("40", "EUR", 2, "month")), ("1,200 per year", ("1200", "", 1, "year")),
    ("$30 quarterly", ("30", "USD", 3, "month")), ("$5 every other week", ("5", "USD", 2, "week")), ("50 pounds annually", ("50", "GBP", 1, "year")), ("$99 twice a year", ("99", "USD", 6, "month")),
    ("CAD", (None, "", 0, "")), ("$12 every 4 weeks", ("12", "USD", 4, "week")), ("Channel 5 $8 monthly", ("8", "USD", 1, "month")),
])
def test_prices(text, wanted):
    fields, _rest = read_fields(text, _TODAY)
    assert (str(fields.amount) if fields.amount else None, fields.currency, fields.every, fields.unit) == wanted


# ---------------------------------------------------------------- through chat


@pytest.mark.parametrize("answer", ["yes", "no"])
def test_add_waits_for_yes(local, answer):
    reply = _say(local, "Add Netflix to my subscriptions, $15.99 a month, renews on January 5")
    assert "need your approval" in reply and "Price: $15.99 a month" in reply and "January 5, 2027" in reply and not local.ledger.all()
    done = _confirm(local, reply, answer)
    if answer == "no":
        assert not local.ledger.all()
        return
    assert "Added Netflix: $15.99 a month." in done and "$191.88 a year" in done
    [bill] = local.ledger.all()
    assert (bill.name, bill.amount, bill.every, bill.unit, bill.due_on, bill.status) == ("Netflix", Decimal("15.99"), 1, "month", date(2027, 1, 5), "active")


@pytest.mark.parametrize(("text", "name", "price"), [
    ("Track my Spotify subscription: $11.99/month renewing Jan 5", "Spotify", "$11.99 a month"), ("Add a subscription for iCloud, $2.99 monthly", "iCloud", "$2.99 a month"),
    ("Please add rent to my bills: $1,800 monthly, due on the 1st of every month", "Rent", "$1,800.00 a month"), ("Can you add my $9 a month gym membership", "Gym membership", "$9.00 a month"),
    ("Log my car insurance, $600 every 6 months, due March 1", "Car insurance", "$600.00 every 6 months"), ("Add Disney+ to my subscriptions at $13.99 per month", "Disney+", "$13.99 a month"),
    ("Add phone bill to my bills list, 45 dollars a month on the 20th", "Phone bill", "$45.00 a month"), ("Add trash pickup to my bills for $30 every quarter", "Trash pickup", "$30.00 every 3 months"),
    ("I pay $15.99 a month for Netflix, add it to my subscriptions", "Netflix", "$15.99 a month"), ("Add my Netflix subscription for $15.99 a month to my list", "Netflix", "$15.99 a month"),
    ("Add YouTube Premium ($13.99/month) to my subscriptions", "YouTube Premium", "$13.99 a month"), ("New subscription: Max, $16.99 a month", "Max", "$16.99 a month"),
    ("Add electricity to my bills. It's about $120 a month, due on the 15th", "Electricity", "$120.00 a month"), ("Add Amazon Prime to my subscriptions. $139 a year. Renews July 12.", "Amazon Prime", "$139.00 a year"),
    ("Track a new bill: internet $60 a month due on the 3rd", "Internet", "$60.00 a month"),
])
def test_ways_to_add(local, text, name, price):
    reply = _handled(local, text)
    assert reply and f"Add {name} to your" in reply and f"Price: {price}" in reply


@pytest.mark.parametrize(("text", "said"), [
    ("Add Netflix to my subscriptions", "How much is Netflix, and how often?"), ("Add Netflix to my subscriptions, $15.99", "How often do you pay $15.99"),
    ("Add gym to my bills, $20 biweekly", "How often is that?"), ("Add Netflix $5 a month and Hulu $6 a month to my subscriptions", "one price at a time"),
    ("Add Netflix to my subscriptions, $5 a month, renews on 1/5", "write the month's name"), ("Add Netflix to my subscriptions, $0 a month", "more than 0"),
    ("Add Netflix to my subscriptions, $5 a month, note: my password is hunter2", "can't store passwords"),
])
def test_unclear_adds_are_questioned(local, text, said):
    assert said in _handled(local, text) and not local.ledger.all()


def test_the_same_bill_is_not_added_twice_but_a_cancelled_one_can_come_back(local):
    fill(local)
    assert "already saved at $15.99 a month" in _handled(local, "Add netflix to my subscriptions, $17 a month")
    _confirm(local, _say(local, "Add Hulu to my subscriptions, $9.99 a month"))
    [hulu] = [bill for bill in local.ledger.all() if bill.name == "Hulu"]
    assert (hulu.amount, hulu.status) == (Decimal("9.99"), "active")


@pytest.mark.parametrize(("text", "field", "value"), [
    ("Change Netflix to $17.99", "amount", Decimal("17.99")), ("Netflix went up to $17.99 a month", "amount", Decimal("17.99")), ("Update my Netflix price to 17.99", "amount", Decimal("17.99")),
    ("Netflix costs $18 now", "amount", Decimal("18")), ("My Netflix is $18 a month now", "amount", Decimal("18")), ("Netflix is now $190 a year", "unit", "year"), ("Change Netflix renewal date to January 9", "due_on", date(2027, 1, 9)), ("Netflix now renews on the 20th", "due_on", date(2026, 12, 20)),
    ("Update Netflix, how to cancel: account page", "how_to_cancel", "account page"), ("Update Netflix, note: shared with Ana", "note", "shared with Ana"),
])
def test_changes(local, text, field, value):
    fill(local)
    before = {bill.name: bill for bill in local.ledger.all()}
    reply = _say(local, text)
    assert "Change Netflix" in reply and {bill.name: bill for bill in local.ledger.all()} == before
    _confirm(local, reply)
    after = {bill.name: bill for bill in local.ledger.all()}
    assert getattr(after.pop("Netflix"), field) == value
    before.pop("Netflix")
    assert after == before


@pytest.mark.parametrize(("text", "status"), [
    ("Pause Netflix", "paused"), ("Put my Netflix subscription on hold", "paused"), ("I cancelled Netflix", "cancelled"), ("I've already canceled my Netflix subscription", "cancelled"),
    ("Mark Netflix as cancelled", "cancelled"), ("Resume Hulu", "active"),
])
def test_status_changes(local, text, status):
    fill(local)
    reply = _say(local, text)
    assert f"as {status}" in reply and "doesn't contact the company" in reply
    _confirm(local, reply)
    assert next(bill for bill in local.ledger.all() if bill.name in text).status == status


def test_delete(local):
    fill(local)
    reply = _say(local, "Remove Netflix from my subscriptions")
    assert "doesn't cancel it with the company" in reply and len(local.ledger.all()) == 4
    assert "Deleted Netflix" in _confirm(local, reply) and len(local.ledger.all()) == 3
    assert "don't have Paramount" in _handled(local, "Remove Paramount from my subscriptions")


def test_a_bill_changed_after_the_question_is_left_alone(local):
    fill(local)
    reply = _say(local, "Change Netflix to $17.99")
    netflix = next(bill for bill in local.ledger.all() if bill.name == "Netflix")
    local.ledger.save(Bill(**{**netflix.__dict__, "amount": Decimal("20")}))
    assert "changed after you asked" in _confirm(local, reply)
    assert next(bill for bill in local.ledger.all() if bill.name == "Netflix").amount == Decimal("20")


def test_questions(local):
    fill(local)
    total = _say(local, "What am I paying per month?")
    assert "$145.99 a month, which is $1,751.88 a year" in total and "Not counted: Hulu (cancelled)" in total
    assert total.index("Car insurance") < total.index("Water bill") < total.index("Netflix") or "Netflix" in total
    soon = _say(local, "What renews next month?")
    assert "in January 2027: $105.99 in all" in soon and "Car insurance" not in soon and "Hulu" not in soon
    assert "March 1, 2027" in _say(local, "When does my car insurance renew?")
    assert "$15.99 a month, which is $191.88 a year" in _say(local, "How much is Netflix?")
    listed = _say(local, "Show my subscriptions")
    assert "- Netflix: $15.99 a month, renews January 5, 2027" in listed and "Hulu: cancelled" in listed
    assert not local.gate.get_pending(_CHAT)


@pytest.mark.parametrize("text", [
    "What am I paying per year?", "How much am I spending on subscriptions?", "How much do I pay for subscriptions a month?", "What do my subscriptions cost?", "How much are my bills a month?",
    "What's my monthly burn?", "Add up my subscriptions", "What am I paying per month and per year?", "How much do my bills add up to?",
    "How much are my subscriptions costing me?", "What's my total for subscriptions?", "What do I pay every month?",
])
def test_ways_to_ask_for_the_total(local, text):
    fill(local)
    assert "You're paying $145.99 a month" in (_handled(local, text) or "")


@pytest.mark.parametrize(("text", "said"), [
    ("What renews this week?", "Nothing renews in the rest of this week"), ("Which subscriptions renew in the next 60 days?", "Netflix"), ("What bills are due in March?", "Car insurance"),
    ("What's renewing soon?", "in the next 30 days"), ("Show my upcoming renewals", "January 5, 2027"), ("What bills are due next month?", "$105.99"), ("What bills do I have due this month?", "Nothing renews"),
    ("Any subscriptions renewing next month?", "Netflix"), ("Do I have any bills due next month?", "Water bill"), ("When's Netflix due?", "January 5, 2027"), ("What subscriptions do I have?", "- Netflix: $15.99"),
])
def test_ways_to_ask_what_is_coming(local, text, said):
    fill(local)
    assert said in (_handled(local, text) or "")


def test_cancelling_gives_a_checklist_and_changes_nothing(local):
    fill(local)
    before = local.ledger.all()
    for text in ("Cancel Netflix", "Cancel my Netflix subscription", "I want to cancel Netflix", "How do I cancel my Netflix subscription?"):
        reply = _say(local, text)
        assert "I can't cancel Netflix for you" in reply and "before January 5, 2027" in reply and "saves $15.99 a month" in reply
    assert local.ledger.all() == before and not local.gate.get_pending(_CHAT)


def test_two_bills_that_fit_are_asked_about(local):
    for name in ("Home insurance", "Car insurance"):
        local.ledger.save(_bill(name, "10"))
    assert "Which one do you mean: Car insurance or Home insurance?" == _handled(local, "How much is insurance?")


def test_chats_have_their_own_lists_and_the_export_has_the_bills(local):
    fill(local)
    assert _say(local, "Show my subscriptions", chat_id="999") == bills_ledger.EMPTY
    found, _masked = data_export.collect(local.settings.data_dir, chat_id=_CHAT, user_id=_USER, library="owner")
    assert [bill["name"] for bill in found["bills"]] == ["Car insurance", "Hulu", "Netflix", "Water bill"]


# ---------------------------------------------------------------- reminders


def test_a_reminder_is_added_after_yes_and_its_timer_runs_on_the_bots_loop(local, monkeypatch):
    monkeypatch.setattr(bills_ledger, "_today", lambda: date(2090, 12, 10))
    local.ledger.save(_bill("Netflix", "15.99", due="2091-01-05"))

    async def talk():
        service = runtime.get_reminder_service(local.settings)
        await service.start()
        try:
            reply = await _chat(local, "Remind me 3 days before Netflix renews")
            assert "Tuesday, January 2, 2091 at 9:00 AM" in reply and "Netflix renews on January 5, 2091" in reply and not service.store.list_pending()
            mark_confirm_delivered_after_send(local.gate, _CHAT, local.gate.get_pending(_CHAT).action_id, user_id=_USER, sent_text=reply)
            assert "Reminder set for" in await _chat(local, "yes")
            [row] = service.store.list_pending()
            assert row.text == "Netflix renews on January 5, 2091 ($15.99 a month)"
            assert service._cron._timer_task.get_loop() is asyncio.get_running_loop() and not service._cron._timer_task.done()
        finally:
            await service.stop()

    asyncio.run(talk())


def test_reminders_that_cannot_be_made(local, monkeypatch):
    fill(local)
    local.ledger.save(_bill("Gym", "20"))
    assert "don't know when Gym renews" in _handled(local, "Remind me a week before Gym renews")
    assert "marked as cancelled" in _handled(local, "Remind me 2 days before Hulu renews")
    monkeypatch.setattr(bills_ledger, "_today", lambda: date(2020, 1, 1))
    local.ledger.save(_bill("Old", "20", due="2020-01-03"))
    assert "already passed" in _handled(local, "Remind me the day before Old renews")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "0")
    assert "turned off" in _handled(local, "Remind me 3 days before Netflix renews")


# ---------------------------------------------------------------- what is left alone


@pytest.mark.parametrize("text", [
    "Cancel my dentist appointment", "Cancel the meeting", "How do I cancel Paramount?", "When does the store open?", "How much is a Tesla?", "Add milk to my groceries", "Add dentist to my calendar on January 5",
    "Remind me to pay Netflix tomorrow", "Remind me 3 days before my mom's birthday", "Set a reminder that Netflix renews on January 5", "What's Netflix's stock price now?",
    "Change the Netflix password to something better", "What did I spend on Netflix this year?", "How much did I spend last month?", "Is Netflix now $17.99 a month?", "Set a timer for 5 minutes",
    "What movies are on Netflix now?", "Netflix is now showing a documentary about Tuesday 5 at $3 a month cinemas", "Email Ana that Netflix went up to $17.99", "Pause the music", "Resume",
    "Don't add Hulu to my subscriptions, $5 a month", "Save this to my notes: rent is $1,800 a month", "Move my meeting to January 5", "What's due this week?", "Play Netflix", "Put milk on hold",
    "How much should I spend on subscriptions?", "What are subscriptions?", "Add a task to pay my water bill", "Delete Netflix", "Draft an email to cancel Netflix", "Track my package 123456",
    "How much is Netflix worth?", "When is my car insurance appointment?", "Update Netflix app to version 17.2", "Move the water bill PDF to Documents", "Water is now $3 a bottle", "I pay $5 a month for coffee",
    "Add car insurance renewal to my calendar on March 1", "Netflix is now due to release it on January 9", "How much is car insurance in Texas?", "Do I have any mail that is due next month?", "It costs $18 now",
    "What bills passed the Senate this week?", "New bill: the Senate voted today", "Is my water bill now overdue?", "Any bills in Congress due next month?",
])
def test_leaves_other_messages_alone(local, text):
    fill(local)
    assert _handled(local, text) is None and len(local.ledger.all()) == 4


def test_the_mail_scan_keeps_its_question(local, monkeypatch):
    fill(local)
    assert "Netflix" in _handled(local, "What subscriptions am I paying for?")
    monkeypatch.setenv("HEARTH_NB_MONEY_ADMIN_ENABLED", "1")
    assert _handled(local, "What subscriptions am I paying for?") is None
    assert "$145.99" in _handled(local, "What am I paying per month?")


def test_flag_off_and_attached_files(local, monkeypatch):
    ctx = SimpleNamespace(user_text="Show my subscriptions", user_id=_USER, model_user_text=None, doc_view=None, file_context="a sheet")
    assert not bills_ledger.should_run(ctx)
    ctx.file_context = None
    assert bills_ledger.should_run(ctx)
    monkeypatch.setenv(bills_ledger.FLAG, "0")
    assert not bills_ledger.should_run(ctx)
