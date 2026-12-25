"""HEA-495: one list of everything Hearth does on its own, managed by reply (synthetic data, fake clock)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import follow_through, goals, package_tracking
from hearth_nb import routine_manager as rm
from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.briefing import runtime as briefing
from hearth_nb.routine_manager import Owner, handle_manager_turn, list_items, manager_turn_should_run, take_shown_list
from hearth_nb.scheduled_tasks import routines
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
from hearth_nb.scheduled_tasks.schedule import ParsedJob
from hearth_nb.scheduled_tasks.service import ScheduledTaskService
from hearth_nb.store.db import drop_hearth_db_handle, resolve_hearth_db_path
from hearth_nb.watch import service as watch_mod
from hearth_nb.watch.service import WatchArgs, WatchService

TZ = "America/New_York"
LIST = "What are you watching for me?"
FLAGS = ("HEARTH_NB_ROUTINE_MANAGER_ENABLED", "HEARTH_NB_SCHEDULED_TASKS_ENABLED", "HEARTH_NB_WATCH_PAGE_ENABLED",
         "HEARTH_NB_BRIEFING_ENABLED", "HEARTH_NB_FOLLOW_THROUGH_ENABLED", "HEARTH_NB_PACKAGE_TRACKING_ENABLED", "HEARTH_NB_GOALS_ENABLED")


def at(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(TZ)).timestamp()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ)
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    for flag in FLAGS:
        monkeypatch.setenv(flag, "1")
    now = [at("2026-12-21T12:00")]  # a Monday
    monkeypatch.setattr(rm, "clock", lambda: now[0])
    monkeypatch.setattr(routines, "clock", lambda: now[0])
    pages: list = ["<main>Flight HX12 on time</main>"]

    async def fetch(url: str):
        return pages[-1]

    alerts: list[str] = []

    async def deliver(chat: str, body: str) -> None:
        alerts.append(body)

    watch = WatchService(tmp_path, fetch=fetch, deliver=deliver, clock=lambda: now[0])
    monkeypatch.setattr(watch_mod, "_ACTIVE", watch)
    monkeypatch.setattr("hearth_nb.prompts.loader.web_research_enabled_from_env", lambda: True)
    monkeypatch.setattr(briefing, "_ACTIVE", None)
    answers: list = []
    asked: list[str] = []

    async def model(settings, *, model_cls, user, **kw):
        asked.append(user)
        value = answers.pop(0)
        return None if value is None else model_cls.model_validate({"time": "", "days": [], **value})

    monkeypatch.setattr(rm.research_ollama, "ollama_json_chat", model)
    gate = ApprovalGate(ApprovalsStore.open(tmp_path))
    settings = SimpleNamespace(data_dir=tmp_path, telegram_allowed_chat_ids=frozenset({42}), telegram_allow_unrestricted=False)
    yield SimpleNamespace(dir=tmp_path, now=now, watch=watch, pages=pages, alerts=alerts, deliver=deliver, answers=answers,
                          asked=asked, gate=gate, settings=settings)
    rm._shown.clear()
    drop_hearth_db_handle(resolve_hearth_db_path(tmp_path))


def owner(env, chat: str = "42", user: str | None = None) -> Owner:
    return Owner(env.dir, chat, user or chat)


def say(env, text: str, chat: str = "42", user: str | None = None) -> str | None:
    """One turn: a yes or no answers the pending question, anything else goes to the manager."""
    who = owner(env, chat, user)
    shown = take_shown_list(who, text)
    if text.casefold() in {"yes", "no"}:
        env.gate.mark_confirm_shown(chat)
        reply = env.gate.handle_user_reply(chat, text, user_id=who.user_id)
        assert isinstance(reply, str)
        return reply
    if not manager_turn_should_run(text, shown):
        return None
    return asyncio.run(handle_manager_turn(text, owner=who, settings=env.settings, gate=env.gate, shown=shown))


def seed(env, chat: str = "42") -> None:
    made = int(env.now[0] * 1000)
    open_store(env.dir).add(chat, ParsedJob("0 8 * * 1-5", TZ, "Every weekday at 8:00 AM", "summarize my unread mail"), now_ms=made)
    asyncio.run(env.watch.create(chat, WatchArgs(url="https://flights.example.com/hx12")))
    briefing.SQLiteBriefingStore(resolve_hearth_db_path(env.dir)).upsert(
        briefing.BriefingSchedule(chat, 7, 30, TZ, True, "2026-12-21", "2026-12-20T00:00:00+00:00"))


def test_one_list_with_next_run_paused_state_and_last_outcome(env) -> None:
    seed(env)
    job = open_store(env.dir).list_for_chat("42")[0]
    rm.record_outcome(env.dir, f"scheduled:{job.id}", "nothing", at("2026-12-21T08:00"))
    reply = say(env, LIST)
    lines = reply.splitlines()
    assert lines[1] == ("1. summarize my unread mail. Every weekday at 8:00 AM. Next: Tue Dec 22 at 8:00 AM. "
                        "Last: Mon Dec 21 at 8:00 AM, nothing new.")
    assert lines[2].startswith("2. Watch https://flights.example.com/hx12 for any change to the main content. Every 60 minutes. "
                               "Next: Mon Dec 21 at 1:00 PM.")
    assert lines[3] == "3. Your daily briefing. Every day at 7:30 AM. Next: Tue Dec 22 at 7:30 AM. Last: Mon Dec 21, sent."
    assert not env.asked


def test_pause_by_number_changes_only_that_item_and_resume_restores_it(env) -> None:
    seed(env)
    say(env, LIST)
    assert "Paused: Watch https://flights.example.com/hx12" in say(env, "pause 2")
    assert [i.paused for i in list_items(owner(env))] == [False, True, False]
    env.pages.append("<main>Flight HX12 delayed</main>")
    env.now[0] = at("2027-06-01T12:00")
    asyncio.run(env.watch.check_due())
    assert env.alerts == []
    assert "Next: Tue Jun 1 at 1:00 PM" in say(env, "resume 2")
    env.now[0] += 3601
    asyncio.run(env.watch.check_due())
    assert len(env.alerts) == 1 and "The page changed" in env.alerts[0]
    assert "had an update for you" in say(env, LIST)
    assert not env.asked


def test_move_by_number_reschedules_only_that_item(env) -> None:
    seed(env)
    say(env, LIST)
    env.answers.append({"operation": "reschedule", "item": 1, "time": "09:00"})
    assert say(env, "move 3 to 9 AM") == "Moved: Your daily briefing. Every day at 9:00 AM. Next: Tue Dec 22 at 9:00 AM."
    assert [i.when for i in list_items(owner(env))] == ["Every weekday at 8:00 AM", "Every 60 minutes", "Every day at 9:00 AM"]
    # The model only ever sees the item the user numbered.
    assert "daily briefing" in env.asked[0] and "unread mail" not in env.asked[0]
    assert "1. Your daily briefing" in env.asked[0] and "Request: move item 1 to " in env.asked[0]


def test_move_keeps_days_or_takes_new_ones(env) -> None:
    seed(env)
    say(env, LIST)
    env.answers += [{"operation": "reschedule", "item": 1, "time": "17:30"},
                    {"operation": "reschedule", "item": 1, "time": "09:00", "days": [1]},
                    {"operation": "reschedule", "item": 1, "time": "10:00", "days": list(range(7))}]
    assert "Every weekday at 5:30 PM. Next: Mon Dec 21 at 5:30 PM." in say(env, "move 1 to 5:30 PM")
    assert "Every Monday at 9:00 AM. Next: Mon Dec 28 at 9:00 AM." in say(env, "move 2 to Mondays at 9")
    assert "Every day at 10:00 AM" in say(env, "change 1 to every day at 10")
    env.answers.append({"operation": "reschedule", "item": 1, "days": [1]})
    assert say(env, "move 3 to Mondays") == "Your briefing runs every day, so I can only change its time. Nothing changed."


def test_delete_by_description_asks_first_and_deletes_only_that_watch(env) -> None:
    seed(env)
    env.answers.append({"operation": "delete", "item": 2})
    prompt = say(env, "delete the flight watch")
    assert "Delete this for good: Watch https://flights.example.com/hx12" in prompt
    assert len(list_items(owner(env))) == 3
    assert say(env, "yes").startswith("Deleted: Watch https://flights.example.com/hx12")
    assert [i.key.partition(":")[0] for i in list_items(owner(env))] == ["scheduled", "briefing"]


def test_no_keeps_the_item_and_a_changed_item_is_not_deleted(env) -> None:
    seed(env)
    say(env, LIST)
    say(env, "delete 1")
    say(env, "no")
    assert len(list_items(owner(env))) == 3
    say(env, LIST)
    say(env, "delete 1")
    job = open_store(env.dir).list_for_chat("42")[0]
    open_store(env.dir).edit(rm.replace(job, request_text="something else"), now_ms=int(env.now[0] * 1000))
    assert "has changed" in say(env, "yes")
    assert len(list_items(owner(env))) == 3


def test_numbers_keep_their_meaning_after_a_delete_and_expire_after_another_request(env) -> None:
    seed(env)
    say(env, LIST)
    say(env, "delete 1")
    say(env, "yes")
    assert "Paused: Your daily briefing" in say(env, "pause 3")
    assert "That item is gone" in say(env, "pause 1")
    assert say(env, "what's the weather?") is None
    assert say(env, "delete 2") is None  # may now mean a list or a reminder


def test_delete_briefing_and_routine(env) -> None:
    seed(env)
    say(env, LIST)
    for number in (3, 1):
        say(env, f"delete {number}")
        assert say(env, "yes").startswith("Deleted: ")
    assert [i.key.partition(":")[0] for i in list_items(owner(env))] == ["watch"]


def test_nothing_set_up_gives_one_example(env) -> None:
    assert say(env, LIST) == rm._EMPTY
    assert say(env, "pause my price watch") is None and not env.asked


def test_other_chats_and_users_are_never_listed_or_changed(env) -> None:
    seed(env)
    with follow_through._store(env.dir) as conn:
        conn.execute("INSERT INTO follow_through_items(chat, user_id, title, title_key, remind_at) VALUES ('42','42','call Sam','call sam',?)",
                     (int(at("2026-12-23T09:00") * 1000),))
    assert len(list_items(owner(env))) == 4
    assert len(list_items(owner(env, "42", "7"))) == 3
    assert say(env, LIST, chat="7") == rm._EMPTY
    assert say(env, "pause 1", chat="7") is None
    assert say(env, LIST, chat="-100") == rm._PRIVATE
    # A payload naming another chat's item finds nothing there.
    item = list_items(owner(env))[0]
    assert "has changed" in rm.delete_item(env.dir, {"_hearth_chat_id": "7", "user": "7", "item": item.key, "seen": [item.what, item.when]})
    assert len(list_items(owner(env))) == 4


def test_follow_up_package_and_goal_are_listed_with_what_they_allow(env, monkeypatch) -> None:
    with follow_through._store(env.dir) as conn:
        conn.execute("INSERT INTO follow_through_items(chat, user_id, title, title_key, remind_at) VALUES ('42','42','call Sam','call sam',?)",
                     (int(at("2026-12-23T09:00") * 1000),))
    with package_tracking.closing(package_tracking._db(env.dir)) as db, db:
        db.execute("INSERT INTO packages (chat_id, number, watching, state, since) VALUES ('42','1Z999AA10123456784',1,'in transit',1)")
    with goals._transaction(goals._open(env.dir)) as conn:
        conn.execute("INSERT INTO goals (chat_id, title, step, due, weekly) VALUES ('42','run 5k','jog',?,1)", (int(at("2026-12-27T09:00")),))
    reply = say(env, "what routines do I have?")
    assert "1. Remind you about: call Sam. Once. Next: Wed Dec 23 at 9:00 AM." in reply
    assert "2. Track package 1Z999AA10123456784. Every 30 minutes until it is delivered. Last: in transit." in reply
    assert "3. Check in on your goal: run 5k. Every week. Next: Sun Dec 27 at 9:00 AM." in reply
    assert "I can't pause that one" in say(env, "pause 1")
    env.answers.append({"operation": "reschedule", "item": 1, "time": "16:00"})
    assert "Next: Mon Dec 21 at 4:00 PM" in say(env, "move 1 to 4 PM")
    for number in (3, 2, 1):
        say(env, f"delete {number}")
        assert say(env, "yes").startswith("Deleted: ")
    assert list_items(owner(env)) == []


def test_taught_routine_pause_resume_delete(env, monkeypatch) -> None:
    from hearth_nb.skills.routines import RoutineSpec, Routines

    monkeypatch.setenv("HEARTH_NB_ROUTINES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    taught = Routines(env.dir)
    taught.propose(RoutineSpec(chat_id="42", tool="list_reminders", weekday=0, hour=9), "monday reminders summary", "Every monday", env.gate)
    assert list_items(owner(env)) == []  # not approved yet
    taught.skills.enable("monday-reminders-summary")
    assert "1. monday reminders summary. Every Monday at 9:00 AM. Next: Mon Dec 28 at 9:00 AM. Hasn't run yet." in say(env, LIST)
    assert "Paused: " in say(env, "pause 1")
    assert list_items(owner(env))[0].paused
    assert "Resumed: " in say(env, "resume 1")
    assert "I can't move that one" in (env.answers.append({"operation": "reschedule", "item": 1, "time": "10:00"}) or say(env, "move 1 to 10"))
    say(env, "delete 1")
    assert say(env, "yes").startswith("Deleted: ")


def test_unclear_model_answers_change_nothing(env) -> None:
    seed(env)
    before = list_items(owner(env))
    env.answers += [None, {"operation": "none", "item": 0}, {"operation": "pause", "item": 9}]
    for _ in range(3):
        assert say(env, "pause the stock watch") is None  # left to the feature's own command
    say(env, LIST)
    env.answers.append(None)
    assert "Nothing changed." in say(env, "move 1 somewhere")
    assert "There's no number 8" in say(env, "pause 8")
    env.answers.append({"operation": "reschedule", "item": 1})
    assert say(env, "move 2 to later").endswith("Nothing changed.")
    assert "until you resume it" in say(env, "pause 1 until Friday")
    assert list_items(owner(env)) == before


@pytest.mark.parametrize("text", [
    "what are you watching for me?", "What are you watching?", "what routines do I have", "what triggers and routines do I have?",
    "show me everything you're doing for me", "what do you do on your own?", "can you list everything you're watching",
])
def test_list_phrases(env, text: str) -> None:
    assert manager_turn_should_run(text, ())


@pytest.mark.parametrize("text", [
    "list my watches", "show my routines", "what's scheduled", "what pages are you watching", "stop watching https://a.example/x",
    "delete 2", "cancel my dentist appointment", "what are you watching on TV tonight in the living room", "turn off quiet hours",
    "pause", "move my meeting to 9",
])
def test_other_commands_keep_their_own_path(env, text: str) -> None:
    assert not manager_turn_should_run(text, ())


def test_flag_off_is_inert(env, monkeypatch) -> None:
    monkeypatch.delenv("HEARTH_NB_ROUTINE_MANAGER_ENABLED")
    assert not manager_turn_should_run(LIST, ("scheduled:x",))
    rm.record_outcome(env.dir, "scheduled:x", "update", 1.0)
    db = rm.get_hearth_db(env.dir)
    assert not db.conn.execute("SELECT 1 FROM sqlite_master WHERE name='proactive_outcomes'").fetchall()


@pytest.mark.parametrize(("body", "fails", "expected"), [
    ("2 unread", False, "had an update for you"), ("", False, "nothing new"), ("x", True, "couldn't check")])
def test_scheduled_run_records_its_outcome(env, body: str, fails: bool, expected: str) -> None:
    open_store(env.dir).add("42", ParsedJob("0 8 * * *", TZ, "Every day at 8:00 AM", "summarize my unread mail"),
                            now_ms=int(at("2026-12-21T07:00") * 1000))

    async def runner(job):
        if fails:
            raise RuntimeError("model down")
        return ScheduledRunResult(reply=body, held_approval=False)

    env.now[0] = at("2026-12-21T08:00")
    service = ScheduledTaskService(env.dir, runner=runner, deliver=env.deliver, clock=lambda: env.now[0])
    asyncio.run(service.tick())
    assert list_items(owner(env))[0].last == f"Mon Dec 21 at 8:00 AM, {expected}"


def test_paused_watch_resumes_when_asked_for_again(env) -> None:
    args = WatchArgs(url="https://flights.example.com/hx12")
    asyncio.run(env.watch.create("42", args))
    say(env, LIST)
    say(env, "pause 1")
    assert "Already watching" in asyncio.run(env.watch.create("42", args))
    assert not list_items(owner(env))[0].paused


def test_paused_items_say_so(env) -> None:
    seed(env)
    store = open_store(env.dir)
    job = store.list_for_chat("42")[0]
    store.set_pause(rm.replace(job, paused_until_ms=int(at("2026-12-28T00:00") * 1000)), now_ms=int(env.now[0] * 1000))
    briefing.SQLiteBriefingStore(resolve_hearth_db_path(env.dir)).disable("42")
    reply = say(env, LIST)
    assert "summarize my unread mail. Every weekday at 8:00 AM. Paused until Mon Dec 28 at 8:00 AM." in reply
    assert "Your daily briefing. Every day at 7:30 AM. Paused." in reply


def test_watch_check_records_its_outcome(env) -> None:
    asyncio.run(env.watch.create("42", WatchArgs(url="https://flights.example.com/hx12")))
    for page, expected in ((env.pages[0], "nothing new"), ("<main>Flight HX12 delayed</main>", "had an update for you"), (None, "couldn't check")):
        env.pages.append(page)
        env.now[0] += 3601
        asyncio.run(env.watch.check_due())
        assert list_items(owner(env))[0].last.endswith(expected)
