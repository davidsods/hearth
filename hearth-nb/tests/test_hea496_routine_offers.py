"""HEA-496: one offer to make a repeated request automatic, and only after a yes (synthetic data, fake clock)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import routine_offers as ro, scheduled_tasks, triggers
from hearth_nb.memory import bootstrap
from hearth_nb.quiet_hours import QuietStore
from hearth_nb.scheduled_tasks import routines
from hearth_nb.store.db import drop_hearth_db_handle, resolve_hearth_db_path

TZ = ZoneInfo("America/New_York")
ASK = "What's on my calendar tomorrow?"
NOTHING = {"kind": "other", "same_as": [], "already_offered": False, "sensitive": False, "source": "none", "subject": ""}


class Chat:
    def __init__(self, data: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.settings, self.now, self.asked, self.next = SimpleNamespace(data_dir=data), 0.0, [], None
        self.traced = SimpleNamespace(tools_invoked=[])
        for module in (ro, routines):
            monkeypatch.setattr(module, "clock", lambda: self.now)

        async def model(settings, *, model_cls, user, **kw):
            self.asked.append(user)
            return self.next and model_cls.model_validate(NOTHING | self.next)

        monkeypatch.setattr(ro.research_ollama, "ollama_json_chat", model)

    def ctx(self, text: str, chat: str = "42") -> SimpleNamespace:
        return SimpleNamespace(settings=self.settings, user_text=text, model_user_text=None, chat_id=chat, user_id=chat, trace_channel="hearth-nb",
                               prefetch_eligible=True, doc_view=None, file_context=None, approval_gate=None,
                               traced=self.traced)

    def say(self, at: str, text: str = ASK, reply: str = "Here you go.", chat: str = "42", **judged) -> str:
        """The offer added to a reply, or the reply of an answer to one."""
        self.now = datetime.fromisoformat(at).replace(tzinfo=TZ).timestamp()
        self.next, ctx = judged or None, self.ctx(text, chat)
        if ro.turn_should_run(ctx) and (answer := asyncio.run(ro.handle_turn(ctx))) is not None:
            return answer
        return asyncio.run(ro.offer(ctx, reply)).removeprefix(reply).strip() if ro.eligible(ctx) else ""

    def two_evenings(self, text: str = ASK) -> None:
        self.say("2030-01-07T18:00", text)
        self.say("2030-01-08T18:00", text)


@pytest.fixture
def chat(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ.key)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    for name in ("ROUTINE_OFFERS", "SCHEDULED_TASKS", "WATCH_PAGE", "EVENT_TRIGGERS", "MAIL_READ", "QUIET_HOURS"):
        monkeypatch.setenv(f"HEARTH_NB_{name}_ENABLED", "1")
    monkeypatch.setattr(scheduled_tasks, "runner_ready", lambda: True)
    monkeypatch.setattr(triggers, "_SERVICE", object())
    monkeypatch.setattr(bootstrap, "_is_chat_text", lambda text: True)  # the eval case covers the real turn context
    ro._pending.clear()
    yield Chat(tmp_path, monkeypatch)
    ro._pending.clear()
    drop_hearth_db_handle(resolve_hearth_db_path(tmp_path))


REPEAT = {"kind": "question", "same_as": [1, 2]}


def test_offer_names_what_and_when_on_the_third_day(chat):
    chat.two_evenings()
    assert not chat.asked  # two days are never enough, so the model is not asked
    offer = chat.say("2030-01-09T18:20", **REPEAT)
    assert offer == "You've asked this a few times. Want me to do it for you every day at 6:00 PM?"


def test_same_day_repeats_do_not_count(chat):
    for minute in range(5):
        assert not chat.say(f"2030-01-07T18:0{minute}")
    assert not chat.asked
    chat.say("2030-01-08T18:00")
    assert not chat.say("2030-01-09T18:00", kind="question", same_as=[1])  # the model links only one earlier day


def test_one_weekday_makes_a_weekly_offer(chat):
    chat.say("2030-01-07T09:00")
    chat.say("2030-01-14T09:10")
    assert "every Monday at 9:00 AM" in chat.say("2030-01-21T09:00", **REPEAT)


def test_yes_uses_the_normal_setup_and_saves_nothing_itself(chat, monkeypatch):
    seen = []

    async def setup(text, **kw):
        seen.append(text)
        return "Create this routine?"

    monkeypatch.setattr("hearth_nb.scheduled_tasks.turn.handle_scheduled_task_turn", setup)
    chat.two_evenings()
    chat.say("2030-01-09T18:00", **REPEAT)
    assert chat.say("2030-01-09T18:01", "Yes, please!") == "Create this routine?"
    assert seen == ["every day at 6:00 PM, What's on my calendar tomorrow"]


@pytest.mark.parametrize("answer", ["no", "What's the weather?", None])
def test_after_a_no_or_no_answer_the_same_offer_is_not_made_again(chat, answer):
    chat.two_evenings()
    assert chat.say("2030-01-09T18:00", **REPEAT)
    if answer:
        chat.say("2030-01-09T18:01", answer)
    assert not chat.say("2030-01-10T18:00", kind="question", same_as=[1, 2], already_offered=True)
    assert f"Known list:\n- {ASK}" in chat.asked[-1]


def test_late_yes_is_ordinary_chat(chat):
    chat.two_evenings()
    assert chat.say("2030-01-09T18:00", **REPEAT)
    assert not chat.say("2030-01-09T18:30", "yes")


def test_one_offer_a_day(chat):
    chat.two_evenings()
    assert chat.say("2030-01-09T18:00", **REPEAT)
    chat.say("2030-01-09T18:01", "no")
    watch = {"kind": "keep_watch", "source": "web_page", "subject": "this price"}
    assert not chat.say("2030-01-09T18:05", "Keep an eye on this price", **watch)
    assert "watch for this price" in chat.say("2030-01-10T18:05", "Keep an eye on this price", **watch)


@pytest.mark.parametrize("judged", [
    {"sensitive": True}, {"kind": "other"}, {"already_offered": True}, {"same_as": []}, {"same_as": [30]},
])
def test_no_offer_when_the_judgement_says_so(chat, judged):
    chat.two_evenings()
    assert not chat.say("2030-01-09T18:00", **(REPEAT | judged))


def test_model_failure_and_open_questions_leave_the_reply_alone(chat):
    chat.two_evenings()
    assert not chat.say("2030-01-09T18:00")
    assert not chat.say("2030-01-09T18:01", reply="Which calendar do you mean?", **REPEAT)
    assert chat.say("2030-01-09T18:02", kind="question", same_as=[3, 4])


WATCH = {"kind": "keep_watch", "source": "web_page", "subject": "the price of this"}
KEEP_EYE = "Can you keep an eye on the price of this?"
CANT = "I can't monitor prices. What product would you like me to check?"


def test_a_watch_offer_replaces_a_reply_that_only_asks_back(chat):
    """HEA-529: otherwise the user hears that it can't be done, or gets two questions at once."""
    offer = "I'm not watching this yet. Want me to set up a watch for the price of this and tell you here when something changes?"
    assert chat.say("2030-01-07T18:00", KEEP_EYE, reply=CANT, **WATCH) == offer
    assert "Send me the page link" in chat.say("2030-01-07T18:01", "yes")


@pytest.mark.parametrize("traced", [None, SimpleNamespace(tools_invoked=["web_search"])])
def test_an_answer_that_looked_something_up_is_never_replaced(chat, traced):
    chat.traced = traced
    assert not chat.say("2030-01-07T18:00", KEEP_EYE, reply="It's $40 now. Anything else?", **WATCH)
    assert not chat.asked


def test_only_a_watch_can_replace_a_question(chat):
    text = "Can you check what's on my calendar tomorrow?"
    chat.two_evenings(text)
    assert not chat.say("2030-01-09T18:00", text, reply="Which calendar do you mean?", **REPEAT)
    assert not chat.say("2030-01-09T18:01", KEEP_EYE, reply=CANT, **(WATCH | {"source": "none"}))


def test_quiet_hours(chat):
    QuietStore(chat.settings.data_dir).save_window("42", {"start": "17:00", "end": "20:00", "days": [], "urgent": ""})
    chat.two_evenings()
    assert not chat.say("2030-01-09T18:00", **REPEAT)
    assert "Want me to" in chat.say("2030-01-09T20:30", kind="question", same_as=[1, 2, 3])


def test_turning_offers_off_forgets_the_requests_and_on_again_starts_fresh(chat):
    chat.two_evenings()
    assert "won't suggest routines" in chat.say("2030-01-09T17:00", "Please stop suggesting routines")
    store = ro.OfferStore(chat.settings.data_dir)
    assert not chat.say("2030-01-09T18:00", **REPEAT) and not store.rows("SELECT * FROM offer_requests")
    assert "I'll suggest a routine" in chat.say("2030-01-09T19:00", "Suggest routines again")
    assert not chat.say("2030-01-10T18:00", **REPEAT)


def test_mail_watch_goes_to_the_trigger_setup(chat, monkeypatch):
    seen = []

    async def setup(text, **kw):
        seen.append(text)
        return "Set this up?"

    monkeypatch.setattr(triggers, "handle_trigger_turn", setup)
    text = "Can you keep an eye on emails from my landlord?"
    assert "emails from my landlord" in chat.say("2030-01-07T18:00", text, kind="keep_watch", source="mail", subject="emails from my landlord")
    assert chat.say("2030-01-07T18:01", "yes") == "Set this up?" and seen == ["Let me know about any new emails from my landlord"]


@pytest.mark.parametrize("judged", [{"source": "none", "subject": "my knee"}, {"source": "web_page", "subject": "a boat"}, {"source": "web_page", "subject": ""}])
def test_no_watch_offer_for_something_it_cannot_watch_or_the_user_did_not_say(chat, judged):
    assert not chat.say("2030-01-07T18:00", "Keep an eye on my knee", kind="keep_watch", **judged)


def test_what_is_kept(chat, monkeypatch):
    chat.say("2030-01-07T18:00", "my password is hunter2-synthetic-91x")
    chat.say("2030-01-07T18:01", "x" * 300)
    chat.say("2030-01-07T18:02")
    chat.say("2030-01-07T18:03", chat="43")
    store = ro.OfferStore(chat.settings.data_dir)
    kept = [row["text"] for row in store.rows("SELECT text FROM offer_requests ORDER BY id")]
    assert kept == [ASK, ASK]
    chat.say("2030-01-30T18:00", "Hi")
    assert [row["text"] for row in store.rows("SELECT text FROM offer_requests")] == ["Hi"]


def test_other_chats_do_not_count(chat):
    chat.two_evenings()
    assert not chat.say("2030-01-09T18:00", chat="43", **REPEAT) and not chat.asked


def test_flag_off_keeps_nothing(chat, monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTH_NB_ROUTINE_OFFERS_ENABLED", "0")
    chat.two_evenings()
    assert not chat.say("2030-01-09T18:00", **REPEAT) and not resolve_hearth_db_path(tmp_path).exists()
