"""HEA-493: quiet hours, no repeats and silence when nothing changed (synthetic data, fake clock)."""

from __future__ import annotations

import asyncio
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb import quiet_hours as qh
from hearth_nb.quiet_hours import QuietGate, QuietStore, handle_quiet_turn, in_window, quiet_turn_should_run
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.runner import ScheduledRunResult
from hearth_nb.scheduled_tasks.schedule import ParsedJob
from hearth_nb.scheduled_tasks.service import ScheduledTaskService
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.watch import service as watch_mod
from hearth_nb.watch.service import WatchArgs, WatchService

TZ = "America/New_York"
CHAT = "42"
NIGHT = {"start": "22:00", "end": "08:00", "days": [], "urgent": ""}
SET_NIGHT = "Don't message me between 10 PM and 8 AM unless it's about my flight"


def at(text: str) -> float:
    return datetime.fromisoformat(text).replace(tzinfo=ZoneInfo(TZ)).timestamp()


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_USER_TIMEZONE", TZ)
    monkeypatch.setenv(qh.FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "1")
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    replies: list = []
    asked: list[dict] = []

    async def judge(settings, *, model_cls, **kw):
        asked.append(kw)
        value = replies.pop(0) if replies else None
        return None if value is None else model_cls.model_validate(value)

    monkeypatch.setattr(qh.research_ollama, "ollama_json_chat", judge)
    sent: list[tuple[str, str]] = []
    clock = [at("2026-12-21T23:00")]

    async def deliver(chat_id: str, body: str) -> None:
        sent.append((chat_id, body))

    settings = SimpleNamespace(data_dir=tmp_path)
    gate = QuietGate(settings, deliver, clock=lambda: clock[0])
    monkeypatch.setattr(qh, "_ACTIVE", gate)
    yield SimpleNamespace(gate=gate, sent=sent, clock=clock, replies=replies, asked=asked, settings=settings,
                          dir=tmp_path, deliver=deliver, send=gate.wrap(deliver))
    drop_hearth_db_handle(tmp_path / "nb" / "hearth.db")


def say(env, text: str) -> str | None:
    return asyncio.run(handle_quiet_turn(text, chat_id=CHAT, settings=env.settings))


def test_set_hold_release_together_and_turn_off(env) -> None:
    env.replies.append({"operation": "set", "start": "22:00", "end": "08:00", "days": []})
    reply = say(env, SET_NIGHT)
    assert "10:00 PM to 8:00 AM every day, unless it's about my flight" in reply

    asyncio.run(env.send(CHAT, "Page watch #1: The page changed."))
    asyncio.run(env.send(CHAT, "Package update"))
    asyncio.run(env.send(CHAT, "Package update"))  # an identical held message collapses
    asyncio.run(env.gate.tick())
    assert env.sent == []

    env.clock[0] = at("2026-12-22T08:01")
    asyncio.run(env.gate.tick())
    asyncio.run(env.gate.tick())
    assert env.sent == [(CHAT, "While quiet hours were on:\n\nPage watch #1: The page changed.\n\nPackage update")]

    env.clock[0] = at("2026-12-22T23:00")
    asyncio.run(env.send(CHAT, "held again"))
    assert "Quiet hours are off." in say(env, "Turn off quiet hours")
    asyncio.run(env.gate.tick())
    asyncio.run(env.send(CHAT, "straight through"))
    assert [b for _, b in env.sent[1:]] == ["While quiet hours were on:\n\nheld again", "straight through"]


def test_urgent_exception_goes_through_and_doubt_holds(env) -> None:
    env.gate.store.save_window(CHAT, {**NIGHT, "urgent": "it's about my flight"})
    asyncio.run(env.send(CHAT, "Your flight HX12 is delayed"))
    assert len(env.sent) == 1 and env.asked == []  # the user's own word, no model needed
    env.replies.extend([{"matches": True}, {"matches": False}, None])
    for body in ("HX12 now departs at 6 AM", "Newsletter", "Model unavailable"):
        asyncio.run(env.send(CHAT, body))
    assert [b for _, b in env.sent] == ["Your flight HX12 is delayed", "HX12 now departs at 6 AM"]


def test_failed_release_keeps_messages_and_other_chats_are_unaffected(env) -> None:
    env.gate.store.save_window(CHAT, NIGHT)
    asyncio.run(env.send(CHAT, "one"))
    asyncio.run(env.send("43", "other chat"))
    assert env.sent == [("43", "other chat")]
    env.clock[0] = at("2026-12-22T09:00")

    async def broken(chat_id: str, body: str) -> None:
        raise RuntimeError("offline")

    env.gate.deliver = broken
    asyncio.run(env.gate.tick())
    env.gate.deliver = env.deliver
    asyncio.run(env.gate.tick())
    assert env.sent[1:] == [(CHAT, "While quiet hours were on:\n\none")]


@pytest.mark.parametrize("window,when,inside", [
    (NIGHT, "2026-12-21T22:00", True), (NIGHT, "2026-12-21T07:59", True), (NIGHT, "2026-12-21T08:00", False),
    ({"start": "00:00", "end": "09:00", "days": [0, 6]}, "2026-12-26T08:00", True),  # Saturday
    ({"start": "00:00", "end": "09:00", "days": [0, 6]}, "2026-12-25T08:00", False),
    ({"start": "22:00", "end": "08:00", "days": [5]}, "2026-12-26T07:00", True),  # Friday night runs into Saturday
    ({"start": "22:00", "end": "08:00", "days": [5]}, "2026-12-25T07:00", False),
])
def test_window_edges(window, when, inside) -> None:
    assert in_window(window, datetime.fromisoformat(when)) is inside


def test_weekend_window_adds_and_same_days_replace_keeping_exception(env) -> None:
    env.gate.store.save_window(CHAT, {**NIGHT, "urgent": "it's urgent"})
    env.replies.append({"operation": "set", "start": "00:00", "end": "09:00", "days": [6, 0]})
    assert "on weekends" in say(env, "No updates on weekends before 9")
    env.replies.append({"operation": "set", "start": "23:00", "end": "07:00", "days": []})
    say(env, "Change my quiet hours to 11 PM to 7 AM")
    assert [(w["start"], w["urgent"]) for w in QuietStore(env.dir).windows(CHAT)] == [("00:00", ""), ("23:00", "it's urgent")]


def test_missing_hours_or_model_failure_saves_nothing(env) -> None:
    env.replies.extend([{"operation": "set", "start": "22:00", "end": "", "days": []}, None])
    assert "Nothing changed" in say(env, "Don't message me after 10 PM")
    assert "Nothing changed" in say(env, SET_NIGHT)
    assert QuietStore(env.dir).windows(CHAT) == []


@pytest.mark.parametrize("text,runs", [
    (SET_NIGHT, True), ("no updates on weekends before 9", True), ("Turn off quiet hours", True),
    ("What are my quiet hours?", True), ("Set quiet hours from 10pm to 7am", True),
    ("What are the quiet hours at the Berlin hostel?", False), ("Remind me to call Maya before 9", False),
    ("Why did you message me after 10?", False), ("Don't forget the milk", False),
])
def test_only_quiet_requests_match(env, monkeypatch, text, runs) -> None:
    assert quiet_turn_should_run(text) is runs
    monkeypatch.setenv(qh.FLAG, "0")
    assert quiet_turn_should_run(text) is False


def _routine(env, results: list, request: str = "summarize my unread mail"):
    job = open_store(env.dir).add(CHAT, ParsedJob("0 9 * * *", TZ, "Every day at 9:00 AM", request),
                                  now_ms=int(at("2026-12-20T10:00") * 1000))

    async def runner(_job):
        value = results.pop(0)
        if isinstance(value, Exception):
            raise value
        return value if isinstance(value, ScheduledRunResult) else ScheduledRunResult(value, False)

    shown: list[str] = []
    service = ScheduledTaskService(env.dir, runner=runner, deliver=env.send, confirm_shown=shown.append,
                                   clock=lambda: env.clock[0])

    def day(n: int) -> int:
        env.clock[0] = at(f"2026-12-{n}T09:01")
        before = len(env.sent)
        asyncio.run(service.tick())
        return len(env.sent) - before

    return job, day, shown


def test_routine_is_silent_when_empty_unchanged_or_uneventful(env) -> None:
    _, day, _ = _routine(env, ["", "Maya wrote.", "maya  wrote.", "Nothing new.", "Leo wrote.", "Model down."])
    assert day(21) == 0
    env.replies.append({"kind": "new"})
    assert day(22) == 1
    assert day(23) == 0  # repeated
    env.replies.extend([{"kind": "nothing"}, {"kind": "new"}, None])
    assert day(24) == 0
    assert "Maya wrote." in env.asked[-1]["user"]  # compared with the last report actually sent
    assert day(25) == 1
    assert day(26) == 1  # no verdict: send


def test_reworded_report_is_silent_but_a_failed_check_is_told(env) -> None:
    _, day, _ = _routine(env, ["Maya wrote.", "Maya sent a note.", "I couldn't check your mail because access is off."])
    env.replies.extend([{"kind": "new"}, {"kind": "same"}, {"kind": "failed"}])
    assert (day(21), day(22), day(23)) == (1, 0, 1)


def test_an_end_time_the_user_never_gave_is_asked_for(env) -> None:
    window = {"operation": "set", "start": "22:00", "end": "00:00", "days": []}
    env.replies.append(window)
    assert "Quiet hours set" not in say(env, "Don't message me after 10 PM")
    env.replies.append(window)
    assert "10:00 PM to 12:00 AM" in say(env, "Don't message me between 10 PM and midnight")


def test_always_send_by_request_or_by_setting(env) -> None:
    job, day, _ = _routine(env, ["", "", ""])
    assert day(21) == 0
    assert "every time" in say(env, "Always send my mail summary, even if nothing changed")
    assert day(22) == 1 and "(nothing to report)" in env.sent[-1][1]
    assert "only when there is something new" in say(env, "Only send my mail summary when there's something new")
    assert day(23) == 0
    assert asyncio.run(env.gate.has_news(job.id, "summarize mail, always send even if nothing changed", ""))


def test_repeated_failure_is_reported_once_then_recovery_is_sent(env) -> None:
    _, day, _ = _routine(env, [RuntimeError("x"), RuntimeError("x"), "Maya wrote."])
    assert (day(21), day(22)) == (1, 0)
    env.replies.append({"kind": "new"})
    assert day(23) == 1


def test_paused_connection_notice_is_sent_without_a_news_check(env) -> None:
    from hearth_nb import connection_scopes

    job, day, _ = _routine(env, [])

    async def runner(_job):
        connection_scopes.paused.get().append("Choose a mailbox in Connections.")
        return ScheduledRunResult("", False)

    service = ScheduledTaskService(env.dir, runner=runner, deliver=env.send, clock=lambda: env.clock[0])
    env.clock[0] = at("2026-12-21T09:01")
    asyncio.run(service.tick())
    assert "Scheduled check paused" in env.sent[-1][1] and not env.asked
    assert open_store(env.dir).list_for_chat(CHAT)[0].paused_until_ms == -1


def test_approval_prompt_is_never_held_unseen(env) -> None:
    env.gate.store.save_window(CHAT, {**NIGHT, "end": "10:00"})
    job, day, shown = _routine(env, [ScheduledRunResult("I need your approval", True)] * 2)
    assert day(21) == 1 and shown == [CHAT]  # already running when quiet hours began: shown, not held
    env.gate.store.write("UPDATE scheduled_jobs SET read_only=0")
    assert day(22) == 0 and shown == [CHAT]  # a run that may ask for approval waits
    env.clock[0] = at("2026-12-22T10:01")
    assert open_store(env.dir).due(int(env.clock[0] * 1000))[0][0].id == job.id


def test_deleted_routine_leaves_no_saved_report(env) -> None:
    job, day, _ = _routine(env, ["Maya wrote."])
    day(21)
    open_store(env.dir).remove(job.id, CHAT)
    asyncio.run(env.gate.tick())
    assert env.gate.store.rows("SELECT * FROM quiet_reports") == []


def test_page_change_alerts_once_across_a_restart(env, monkeypatch) -> None:
    monkeypatch.setattr("hearth_nb.prompts.loader.web_research_enabled_from_env", lambda: True)
    pages = ["<main><p>Old notice text here</p></main>"]

    async def fetch(url: str) -> str:
        return pages[0]

    def service() -> WatchService:
        return WatchService(env.dir, fetch=fetch, deliver=env.send, clock=lambda: env.clock[0])

    first = service()
    asyncio.run(first.create(CHAT, WatchArgs(url="https://example.com/a", kind="change")))
    pages[0] = "<main><p>New notice text here</p></main>"
    env.clock[0] += 3601
    real_write = WatchService._write

    def crash(self, sql, args=()):
        if sql.startswith("UPDATE page_watches SET content"):
            raise SystemExit  # the process dies after the send, before the state is saved
        return real_write(self, sql, args)

    monkeypatch.setattr(watch_mod.WatchService, "_write", crash)
    with pytest.raises(SystemExit):
        asyncio.run(first.check_due())
    monkeypatch.setattr(watch_mod.WatchService, "_write", real_write)
    asyncio.run(service().check_due())
    env.clock[0] += 3601
    asyncio.run(service().check_due())
    assert len(env.sent) == 1


def test_failed_alert_can_be_retried(env) -> None:
    async def broken() -> None:
        raise RuntimeError("offline")

    with pytest.raises(RuntimeError):
        asyncio.run(env.gate.once("watch:1:1", broken()))
    asyncio.run(env.gate.once("watch:1:1", env.deliver(CHAT, "alert")))
    asyncio.run(env.gate.once("watch:1:1", env.deliver(CHAT, "alert")))
    assert env.sent == [(CHAT, "alert")]


def test_wiring_wraps_proactive_sends_but_not_reminders(env, monkeypatch) -> None:
    from hearth_nb.reminders import runtime

    got: dict = {}

    async def capture(settings, deliver):
        got["proactive"] = deliver

    reminder = SimpleNamespace(_deliver=None)

    async def start():
        return None

    reminder.start = start
    monkeypatch.setattr(watch_mod, "ensure_watch_delivery", capture)
    monkeypatch.setattr(runtime, "get_reminder_service", lambda *a, **k: reminder)
    env.gate.store.save_window(CHAT, NIGHT)

    async def run():
        await runtime.ensure_reminder_delivery(env.settings, env.deliver)
        await got["proactive"](CHAT, "watch alert")
        await reminder._deliver(CHAT, "Reminder: take pills")

    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "0")
    asyncio.run(run())
    assert env.sent == [(CHAT, "Reminder: take pills")]
    monkeypatch.setenv(qh.FLAG, "0")
    env.sent.clear()
    asyncio.run(run())
    assert [b for _, b in env.sent] == ["watch alert", "Reminder: take pills"]


def test_taught_routines_respect_quiet_hours(env, monkeypatch) -> None:
    from hearth_nb.skills import routines

    async def run_due(self, deliver):
        await deliver(CHAT, "Taught routine result")

    ticks = []

    class Cron:
        def __init__(self, _path, on_job):
            ticks.append(on_job)

        async def start(self):
            return None

        def register_system_job(self, _job):
            return None

    monkeypatch.setenv("HEARTH_NB_ROUTINES_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SKILLS_ENABLED", "1")
    monkeypatch.setattr(routines, "_CRON", None)
    monkeypatch.setattr(routines, "CronService", Cron)
    monkeypatch.setattr(routines, "Routines", type("R", (), {"__init__": lambda self, _dir: None, "run_due": run_due}))
    env.gate.store.save_window(CHAT, NIGHT)

    async def run():
        await routines.start_routine_cron(env.settings, env.deliver)
        await ticks[0](None)

    asyncio.run(run())
    assert env.sent == []
    env.clock[0] = at("2026-12-22T08:01")
    asyncio.run(env.gate.tick())
    assert "Taught routine result" in env.sent[0][1]


def test_model_must_state_hours_and_days() -> None:
    """qwen4 answered only {"operation": "set"} when the other fields were optional."""
    assert set(qh._QuietRequest.model_json_schema()["required"]) == {"operation", "start", "end", "days"}
