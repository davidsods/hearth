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
from hearth_nb.routine_manager import Owner, handle_manager_turn, list_items, manager_turn_should_run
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
    pages: list = ["<main>Flight HX12 on time</main>"]

    async def fetch(url: str):
        return pages[-1]

    alerts: list[str] = []

    async def deliver(chat: str, body: str) -> None:
        alerts.append(body)

    watch = WatchService(tmp_path, fetch=fetch, deliver=deliver, clock=lambda: now[0])
    monkeypatch.setattr(watch_mod, "_ACTIVE", watch)
    monkeypatch.setattr("hearth_nb.prompts.loader.web_research_enabled_from_env", lambda: True)
    gate = ApprovalGate(ApprovalsStore.open(tmp_path))
    yield SimpleNamespace(dir=tmp_path, now=now, watch=watch, pages=pages, alerts=alerts, deliver=deliver, gate=gate)
    drop_hearth_db_handle(resolve_hearth_db_path(tmp_path))


def owner(env, chat: str = "42", user: str | None = None) -> Owner:
    return Owner(env.dir, chat, user or chat)


def say(env, text: str, chat: str = "42") -> str | None:
    return handle_manager_turn(owner=owner(env, chat)) if manager_turn_should_run(text) else None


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


def test_paused_items_say_so(env) -> None:
    seed(env)
    store = open_store(env.dir)
    job = store.list_for_chat("42")[0]
    store.set_pause(rm.replace(job, paused_until_ms=int(at("2026-12-28T00:00") * 1000)), now_ms=int(env.now[0] * 1000))
    briefing.SQLiteBriefingStore(resolve_hearth_db_path(env.dir)).disable("42")
    reply = say(env, LIST)
    assert "summarize my unread mail. Every weekday at 8:00 AM. Paused until Mon Dec 28 at 8:00 AM." in reply
    assert "Your daily briefing. Every day at 7:30 AM. Paused." in reply


def test_nothing_set_up_gives_one_example(env) -> None:
    assert say(env, LIST) == rm._EMPTY


def test_other_chats_and_users_are_never_listed(env) -> None:
    seed(env)
    with follow_through._store(env.dir) as conn:
        conn.execute("INSERT INTO follow_through_items(chat, user_id, title, title_key, remind_at) VALUES ('42','42','call Sam','call sam',?)",
                     (int(at("2026-12-23T09:00") * 1000),))
    assert len(list_items(owner(env))) == 4
    assert len(list_items(owner(env, "42", "7"))) == 3
    assert say(env, LIST, chat="7") == rm._EMPTY
    assert say(env, LIST, chat="-100") == rm._PRIVATE


def test_follow_up_package_and_goal_are_listed(env) -> None:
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


def test_taught_routine_is_listed_once_approved(env, monkeypatch) -> None:
    from hearth_nb.skills.routines import RoutineSpec, Routines

    monkeypatch.setenv("HEARTH_NB_ROUTINES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    taught = Routines(env.dir)
    taught.propose(RoutineSpec(chat_id="42", tool="list_reminders", weekday=0, hour=9), "monday reminders summary", "Every monday", env.gate)
    assert list_items(owner(env)) == []  # not approved yet
    taught.skills.enable("monday-reminders-summary")
    assert "1. monday reminders summary. Every Monday at 9:00 AM. Next: Mon Dec 28 at 9:00 AM. Hasn't run yet." in say(env, LIST)


def test_watch_check_records_its_outcome(env) -> None:
    asyncio.run(env.watch.create("42", WatchArgs(url="https://flights.example.com/hx12")))
    for page, expected in ((env.pages[0], "nothing new"), ("<main>Flight HX12 delayed</main>", "had an update for you"), (None, "couldn't check")):
        env.pages.append(page)
        env.now[0] += 3601
        asyncio.run(env.watch.check_due())
        assert list_items(owner(env))[0].last.endswith(expected)


@pytest.mark.parametrize("text", [
    "what are you watching for me?", "What are you watching?", "what routines do I have", "what triggers and routines do I have?",
    "show me everything you're doing for me", "what do you do on your own?", "can you list everything you're watching",
])
def test_list_phrases(env, text: str) -> None:
    assert manager_turn_should_run(text)


@pytest.mark.parametrize("text", [
    "list my watches", "show my routines", "what's scheduled", "what pages are you watching", "stop watching https://a.example/x",
    "delete 2", "cancel my dentist appointment", "what are you watching on TV tonight in the living room", "turn off quiet hours",
    "pause", "move my meeting to 9",
])
def test_other_commands_keep_their_own_path(env, text: str) -> None:
    assert not manager_turn_should_run(text)


def test_flag_off_is_inert(env, monkeypatch) -> None:
    monkeypatch.delenv("HEARTH_NB_ROUTINE_MANAGER_ENABLED")
    assert not manager_turn_should_run(LIST)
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
