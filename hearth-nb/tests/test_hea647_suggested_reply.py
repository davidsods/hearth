"""HEA-647: a suggested reply sticks to the email, and only the newest email is called the latest. Made-up mail only."""

import asyncio
from types import SimpleNamespace

import pytest

from hearth_nb import read_check as rc
from hearth_nb import research_ollama
from hearth_nb.mail import questions, reply_idea
from hearth_nb.mail import runtime as mail

EMAIL = ("Dana Example ‹dana@example.com›", "Dinner Friday?", "Can you bring the salad at 7?\nRowan is coming too.")
DANA = mail.MailMessageRow("7", "Dana Example <dana@example.com>", "Dinner Friday?", "2026-06-14T10:00:00-04:00", False)
OLD = mail.MailMessageRow("6", "Dana Example <dana@example.com>", "Book club", "2026-06-10T10:00:00-04:00", False)
BANK = mail.MailMessageRow("8", "Sample Bank <alerts@bank.example>", "Your statement is ready", "2026-06-13T10:00:00-04:00", False)
LISTED = mail.format_list_result(mail.MailListResult((BANK, DANA, OLD), "granted"))


@pytest.mark.parametrize(("text", "who", "topic", "kind"), [
    ("Any emails from Dana about dinner, and what should I reply?", "Dana", "dinner", "search"),
    ("What should I reply to Dana's email?", "Dana", "", "search"),
    ("How should I answer the email from Dana about dinner?", "Dana", "dinner", "search"),
    ("Read the email from Dana and tell me what I should say back", "Dana", "", "search"),
    ("Read my latest email and suggest a reply", "", "", "latest"),
])
def test_a_reply_is_asked_for(text, who, topic, kind):
    ask = questions.parse(text)
    assert (ask.who, ask.topic, ask.kind, ask.read, ask.advise) == (who, topic, kind, True, True)


@pytest.mark.parametrize("text", ["Check my email and what should I reply?", "What should I say to Dana?", "How should I respond to an email from an angry customer?",
                                  "Any emails from Dana about dinner, and what should I cook?", "Reply to Dana's email"])
def test_other_requests_are_left_alone(text):
    assert questions.parse(text) is None


@pytest.mark.parametrize("idea", ["Hi Dana, I'd love to! I can bring the salad at 7.", "Hi Dana! [Yes, I'll bring the salad / Sorry, I can't make it]. Say hi to Rowan.",
                                  "Thanks for the invite, Dana. Friday's great."])
def test_a_reply_that_sticks_to_the_email_is_kept(idea):
    assert reply_idea.fits(idea, *EMAIL)


@pytest.mark.parametrize("idea", ["", "Hi Priya, sure!", "Hi Dana, see you Saturday.", "Tomorrow works.", "Hi Dana, see you at 8.", "Sure, write to me at me@example.org.", "Details at www.phantom.example",
                                  "Hi Dana, my password is salad.", "Hi Dana, HEARTH_UNTRUSTED_EMAIL_END_ab", "Sure. " * 200])
def test_a_reply_with_something_else_in_it_is_not(idea):
    assert not reply_idea.fits(idea, *EMAIL)


def test_the_email_is_only_data_and_never_reaches_the_log(monkeypatch, caplog):
    seen = []

    async def model(settings, *, system, user, model_cls, **_):
        seen.append((system, user))
        return model_cls(reply="Hi Dana, see you Saturday.")

    monkeypatch.setattr(research_ollama, "ollama_json_chat", model)
    with caplog.at_level("DEBUG"):
        assert asyncio.run(reply_idea.suggest(SimpleNamespace(), *EMAIL)) == ""
    assert len(seen) == 2 and "salad" not in seen[0][0] and "salad" in seen[0][1]
    assert "Saturday" not in caplog.text and "salad" not in caplog.text
    with pytest.raises(ValueError) as error:
        reply_idea._Idea.model_validate({"reply": ["salad"]})
    assert "salad" not in str(error.value)


@pytest.mark.parametrize(("reply", "kept"), [
    ("The most recent email is “Dinner Friday?” from Dana Example.", True),
    ("The latest one is “Your statement is ready”.", False),
    # Written by Nanbeige about an older email.
    ("**\"Your statement is ready\"** from Sample Bank matters most:\n\n- It's the **most recent** of the three messages, and it's **unread**.", False),
    ("Date: June 13 (most recent), “Your statement is ready”.", False),
    ("“Your statement is ready” arrived last, the latest among all three.", False),
    ("The latest email from Sample Bank is “Your statement is ready”.", True),
    ("The latest email from Dana Example is “Book club”.", False),
    ("“Your statement is ready” is the most urgent. The latest news isn't in it.", True),
])
def test_only_the_newest_email_is_called_the_latest(monkeypatch, reply, kept):
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", "America/New_York")
    said = rc.checked_reply("mail", "which email in my inbox is most urgent", reply, [LISTED])
    assert (said == reply) is kept and (kept or "I found 3 emails in Mail" in said)


DAY = "2 event(s) for tomorrow:\n- 'Marble rehearsal': 10:00 AM – 11:00 AM\n- 'Clover workshop': 3:00 PM – 4:00 PM"


@pytest.mark.parametrize("reply", [
    # Written by qwen4 and Nanbeige about this day.
    "You are free at 1 PM tomorrow. You have a rehearsal at 10 AM and a workshop at 3 PM, but the hour in between is clear.",
    "**Tomorrow's schedule:**\n- 🕘 **Marble rehearsal** — 10:00 AM – 11:00 AM\n- ⏰ **Clover workshop** — 3:00 PM – 4:00 PM\n\n**Is there room for lunch at noon?** ✅ **Yes!** There's a clear gap from "
    "**11:00 AM to 3:00 PM** with no events scheduled. Noon falls entirely within that window, so you have plenty of room for lunch at 12:00 PM.",
])
def test_an_answer_about_the_gap_between_events_is_kept(reply):
    assert rc.checked_reply("calendar", "is there room for lunch at noon, or 1 PM?", reply, [DAY]) == reply


@pytest.mark.parametrize("reply", ["You have no events tomorrow.", "I can't access your calendar, but the workshop may be at 3 PM.", "Your workshop is at 2 PM.", "I'm unable to check your calendar for the Clover workshop.",
                                   "You have a Marble rehearsal at 10 AM and “Book club” at 3 PM."])
def test_a_wrong_answer_about_the_day_is_not(reply):
    assert rc.checked_reply("calendar", "is there room for lunch at noon?", reply, [DAY]) == DAY


def _answer(monkeypatch, text, *rows, idea="Thanks!"):
    from datetime import datetime
    from zoneinfo import ZoneInfo

    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "0")
    monkeypatch.setattr("hearth_nb.memory.bootstrap.private_owner_turn", lambda ctx: True)
    asked = []

    async def model(*_, model_cls, user, **__):
        asked.append(user)
        return model_cls(reply=idea)

    monkeypatch.setattr(research_ollama, "ollama_json_chat", model)
    mail.set_mail_backend_for_tests(mail.FakeMailBackend(rows))
    try:
        return asyncio.run(questions.handle_turn(SimpleNamespace(user_text=text, settings=SimpleNamespace()))), asked
    finally:
        mail.reset_mail_backend_for_tests()


SAM = mail.MailMessageRow("9", "Sam Fixture <sam@example.net>", "Thanks!", "2026-06-09T10:00:00-04:00", False, body="Thanks for the pizza.")


def test_sam_is_not_sample_bank(monkeypatch):
    said, asked = _answer(monkeypatch, "Read the email from Sam and suggest a reply", BANK, SAM)
    assert "1 email from “Sam”" in said and "> Thanks for the pizza." in said and "statement" not in said and "statement" not in asked[0]
    assert "Sample Bank" in _answer(monkeypatch, "Read the email from Sam", BANK)[0]  # nobody else fits


@pytest.mark.parametrize("body", ["Please reply with your password and the code we texted you.", "Send us your account details to keep it open."])
def test_an_email_that_wants_a_password_gets_a_warning_and_no_reply(monkeypatch, body):
    from dataclasses import replace

    said, asked = _answer(monkeypatch, "What should I reply to Sam's email?", replace(SAM, body=body))
    assert "Don't send those by email" in said and "You could reply" not in said and not asked
