"""Goal turns and scheduler delivery without a model, a bot, or a real clock."""

import asyncio
import sqlite3
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from nanobot.cron import service as cron
from nanobot.providers.base import LLMResponse, ToolCallRequest
from telegram.error import BadRequest, NetworkError, TimedOut

from hearth_nb import app, tracing
from hearth_nb.goals import GoalDeliveryUnconfirmed, GoalScheduler, goal_reply
from hearth_nb.reminders import runtime
from hearth_nb.store.db import reset_hearth_db_cache_for_tests


def test_goal_turn_routes_only_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "bootstrap_hearth_nb", lambda settings: (settings, None))

    async def model_route(text, *_args, **_kwargs):
        raise RuntimeError(text)

    monkeypatch.setattr(app, "resolve_turn_route", model_route)
    monkeypatch.setattr("hearth_nb.intent_router.resolve_turn_route", model_route)
    settings = app.HearthSettings("http://localhost:11434", "fake", 4096, "", "", False, None, tmp_path)
    prompt = "Help me write a draft by Friday, check in on me"
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "0")
    monkeypatch.delenv("HEARTH_NB_GOALS_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match=prompt):
        asyncio.run(app.chat(prompt, settings=settings, source_message_id="1"))
    assert not (tmp_path / "nb" / "hearth.db").exists()
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    for ordinary in ("I want to sort this list by date", "I would like to pay by card"):
        with pytest.raises(RuntimeError, match=ordinary):
            asyncio.run(app.chat(ordinary, settings=settings, source_message_id="1"))
    assert not (tmp_path / "nb" / "hearth.db").exists()
    assert "No check-in scheduled" in asyncio.run(app.chat(prompt, settings=settings, source_message_id="1"))


@pytest.mark.parametrize("path", ["regex", "tool", "tool-skipped"])
def test_goal_confirmation_requires_a_committed_write(tmp_path, monkeypatch, path):
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_TRACING", "1")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    settings = app.HearthSettings(
        "http://localhost:11434", "fake", 4096, "", "5m", False, None, tmp_path,
    )
    model_claim = LLMResponse(content="Got it! Your goal is to draft a proposal.")
    call = LLMResponse(content=None, tool_calls=[
        ToolCallRequest(id="goal", name="save_goal", arguments={}),
    ], finish_reason="tool_calls")
    responses = ([call, model_claim] if path == "tool" else [model_claim]) * 2
    model = AsyncMock(side_effect=responses)
    monkeypatch.setattr(app.HearthOllamaProvider, "chat_stream_with_retry", model)

    def turn(text, source=None):
        return asyncio.run(app.chat(
            text, settings=settings, chat_id="goal-test", trace_channel="telegram",
            source_message_id=source,
        ))

    prompt = ("Create a goal: draft a proposal" if path == "regex"
              else "Please save draft a proposal as a goal")
    assert turn("What are my goals?") == "You have no saved goals."
    with sqlite3.connect(tmp_path / "nb" / "hearth.db") as conn:
        conn.executescript("""
            CREATE TABLE goal_parent (id INTEGER PRIMARY KEY);
            CREATE TABLE goal_constraint (
                id INTEGER REFERENCES goal_parent(id) DEFERRABLE INITIALLY DEFERRED
            );
            CREATE TRIGGER fail_goal_commit AFTER INSERT ON goals BEGIN
                INSERT INTO goal_constraint VALUES (1);
            END;
        """)
        failed = turn(prompt, "create")
        assert "couldn't" in failed and "Got it!" not in failed
        assert conn.execute("SELECT count(*) FROM goals").fetchone() == (0,)
        assert conn.execute("SELECT count(*) FROM goal_turns").fetchone() == (0,)
        conn.execute("DROP TRIGGER fail_goal_commit")
    reply = turn(prompt, "create")
    listing = turn("What are my goals?")
    runtime = tracing.get_tracing(settings)
    assert runtime is not None
    turns = runtime.store.recent_turns()
    assert [turn["final_reply"] for turn in turns[:3]] == [listing, reply, failed]
    assert turns[2]["status"] == "error"

    if path == "tool-skipped":
        assert "couldn't save" in reply
        assert listing == "You have no saved goals."
        return
    assert "Goal 1 • draft a proposal" in reply and "Got it!" not in reply
    assert "Goal 1 • draft a proposal" in listing
    if path == "tool":
        assert turns[1]["tools_invoked"] == ["save_goal"]
    else:
        model.assert_not_awaited()
    adjusted = turn("Update goal 1: Sketch the outline", "update")
    stopped = turn("Stop checking in", "stop")
    assert "Sketch the outline" in adjusted
    assert "Stopped check-ins" in stopped
    assert [t["final_reply"] for t in runtime.store.recent_turns()[:2]] == [stopped, adjusted]


@pytest.mark.parametrize("deadline", [
    "April", "Friday", "tomorrow", "next week", "2035-01-01", "1/1/2035",
    "end of day", "the end of this month", "April 15, 2035",
])
def test_goal_accepts_date_like_deadline(tmp_path, deadline):
    reply = goal_reply(tmp_path, "9", f"I want to draft a proposal by {deadline}.", "1",
                       can_schedule=False)
    assert f"draft a proposal by {deadline}" in reply


@pytest.mark.parametrize("command", ["Stop checking in", "Stop check-ins!", "stop", "stop it", "no more"])
def test_stop_uses_quoted_goal_or_all_goals_in_chat(tmp_path, command):
    def turn(text, sid, chat="9", quote=None):
        return goal_reply(tmp_path, chat, text, sid, quote, can_schedule=True, now=lambda: 0)

    for chat, goal_id in [("9", 1), ("9", 2), ("10", 3)]:
        turn(f"Create a goal: project {goal_id}", f"create-{goal_id}", chat)
        turn(f"Schedule goal {goal_id}: 2035-01-01 12:00Z weekly", f"schedule-{goal_id}", chat)
    quote = "Goal 2 check-in (2035-01-01 12:00 UTC)\nproject 2"
    assert turn(command, "stop-one", quote=quote) == "Stopped check-ins for goal 2."
    listing = turn("list goals", None)
    assert listing.count("Next check-in") == 1
    assert "No check-in scheduled" in listing.split("Goal 2")[1]
    assert "Next step — Choose one milestone" in listing.split("Goal 2")[1]
    assert "all goals" in turn(command, "stop-all")
    assert turn("list goals", None).count("No check-in scheduled") == 2
    assert "Next check-in" in turn("list goals", None, "10")


@pytest.mark.parametrize("target", ["my goal", "goal 1"])
@pytest.mark.parametrize(("suffix", "quote"), [
    (" and stop checking in.", None),
    (" and stop checking in on me!", None),
    (" and stop check-ins?", None),
    (", and stop checkins", None),
    (" and stop check ins", None),
    (" and stop checking in", "Goal 1 check-in (2035-01-01 12:00 UTC)\nread two chapters a week"),
])
def test_remove_goal_and_stop_checkins(tmp_path, target, suffix, quote):
    def turn(text, sid=None, reply_target=None):
        return goal_reply(tmp_path, "9", text, sid, reply_target, can_schedule=True, now=lambda: 0)

    turn("Create a goal: read two chapters a week", "create")
    turn("Schedule goal 1: 2035-01-01 12:00Z weekly", "schedule")
    assert "Next check-in" in turn("list goals")
    assert turn(f"Remove {target}{suffix}", "remove", quote) == "Removed goal 1 and its check-ins."
    assert turn("list goals") == "You have no saved goals."


@pytest.mark.parametrize("target", ["my goal", "goal 1"])
def test_update_goal_replaces_title_and_resets_step(tmp_path, target):
    def turn(text, sid=None):
        return goal_reply(tmp_path, "9", text, sid, can_schedule=False)

    assert "Sketch an outline" in turn("Create a goal: draft a proposal", "create")
    assert "read three chapters a week." in turn(f"Update {target}: read three chapters a week.", "update")
    listing = turn("list goals")
    assert listing.splitlines()[0] == "Goal 1 • read three chapters a week"
    assert "Next step — Choose one milestone" in listing
    assert "draft a proposal" not in listing
    assert "Sketch an outline" not in listing


@pytest.mark.parametrize(("command", "expected"), [
    ("Update goal 1: run a 10k", "You already have a goal with that name."),
    ("Update goal 1: run a 10k.", "You already have a goal with that name."),
    ("Update goal 1", "Please give a single line of 1 to 240 characters."),
    ("Update goal 1: .!?", "Please give a single line of 1 to 240 characters."),
    ("Update goal 1: " + "x" * 241, "Please give a single line of 1 to 240 characters."),
    ("Update goal 1: read\tmore", "Please give a single line of 1 to 240 characters."),
])
def test_goal_update_rejects_duplicate_or_invalid_title(tmp_path, command, expected):
    def turn(text, sid=None):
        return goal_reply(tmp_path, "9", text, sid, can_schedule=False)

    turn("Create a goal: draft a proposal", "first")
    turn("Create a goal: run a 10k", "second")
    before = turn("list goals")
    assert turn(command, "update") == expected
    assert turn("list goals") == before


def test_goal_list_fits_telegram(tmp_path):
    for n in range(10):
        goal_reply(tmp_path, "9", f"Create a goal: {n} " + "🌱" * 238, str(n), can_schedule=True)
        goal_reply(tmp_path, "9", f"Update goal {n + 1}: {n}" + "🌱" * 239, f"edit-{n}", can_schedule=True)
    reply = goal_reply(tmp_path, "9", "list goals", None, can_schedule=True)
    assert len(reply.encode("utf-16-le")) // 2 <= 4096
    assert reply.endswith("More goals are saved.")


def test_goal_delivery_after_restart(tmp_path, monkeypatch):
    asyncio.run(_delivery_after_restart(tmp_path, monkeypatch))


async def _delivery_after_restart(tmp_path, monkeypatch):
    due = datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp()
    now = due - 120
    monkeypatch.setattr(cron, "_now_ms", lambda: int(now * 1000))
    sent = []

    async def deliver(chat, body):
        sent.append((chat, body))

    def turn(text, sid="1", *, chat="9", quoted=None):
        return goal_reply(tmp_path, chat, text, sid, quoted, can_schedule=True, now=lambda: now)

    assert "No check-in scheduled" in turn("I want to run a 10k by April")
    assert "already processed" in turn("I want to run a 10k by April")
    assert "future check-in time" in turn("schedule my goal: 2035-01-01 12:00+00:99", "2")
    assert "scheduled for 2035-01-01 12:00 UTC" in turn("schedule my goal: 2035-01-01 12:00Z weekly", "3")
    scheduler = GoalScheduler(tmp_path, deliver, now=lambda: now)
    await scheduler.start()
    try:
        await scheduler.cron.run_job("hearth-goal-check-ins")
        assert sent == []
    finally:
        scheduler.cron.stop()
    reset_hearth_db_cache_for_tests()

    scheduler = GoalScheduler(tmp_path, deliver, now=lambda: now)
    await scheduler.start()
    try:
        now = due
        await scheduler.cron._on_timer()
        await scheduler.cron.run_job("hearth-goal-check-ins")
        assert len(sent) == 1 and sent[0][0] == "9"
        assert "Updated goal" in turn("Run twice this week", "4", quoted=sent[0][1])
        listing = turn("list goals")
        assert "Goal 1 • run a 10k by April" in listing
        assert "Next step — Run twice this week" in listing
        assert "couldn't find" in turn("remove goal 1", "4", chat="10")
        now += 7 * 86400 + 61
        await scheduler.cron.run_job("hearth-goal-check-ins")
        assert len(sent) == 2
        assert "2035-01-08 12:00 UTC" in sent[-1][1]
        assert "Stopped check-ins" in turn("stop my goal", "5")
        now = due + 14 * 86400
        await scheduler.cron.run_job("hearth-goal-check-ins")
        assert len(sent) == 2
        assert "Removed goal" in turn("remove my goal", "6")
        assert turn("What are my goals?") == "You have no saved goals."
    finally:
        scheduler.cron.stop()


@pytest.mark.parametrize("outcome", ["delivered", "retry", "missed", "unconfirmed"])
def test_one_time_goal_catch_up_and_status(tmp_path, outcome):
    async def run():
        due = datetime(2035, 1, 1, 12, tzinfo=timezone.utc).timestamp()
        now = due - 60
        attempts = 0

        async def deliver(_chat, _body):
            nonlocal attempts
            attempts += 1
            await asyncio.sleep(0)
            if outcome == "retry" and attempts == 1:
                raise OSError("send rejected")
            if outcome == "unconfirmed":
                raise GoalDeliveryUnconfirmed

        def turn(text, sid=None):
            return goal_reply(tmp_path, "9", text, sid, can_schedule=True, now=lambda: now)

        turn("Create a goal: draft a proposal", "1")
        turn("Schedule goal 1: 2035-01-01 12:00Z", "2")
        now = due + (86401 if outcome == "missed" else 3600)
        scheduler = GoalScheduler(tmp_path, deliver, now=lambda: now)
        other_scheduler = GoalScheduler(tmp_path, deliver, now=lambda: now)
        await asyncio.gather(scheduler.run_due(None), other_scheduler.run_due(None))
        if outcome == "retry":
            status = turn("list goals")
            assert "Check-in failed. Retry pending" in status
            assert "Next check-in 2035-01-01 12:00 UTC" in status
        if outcome == "unconfirmed":
            assert "Check-in delivery is unconfirmed" in turn("list goals")
        reset_hearth_db_cache_for_tests()
        scheduler = GoalScheduler(tmp_path, deliver, now=lambda: now)
        await scheduler.run_due(None)
        assert attempts == {"delivered": 1, "retry": 2, "missed": 0, "unconfirmed": 1}[outcome]
        if outcome == "unconfirmed":
            now = due + 86401
            await scheduler.run_due(None)
            assert attempts == 1
            assert "could not be confirmed" in turn("list goals")
        status = turn("list goals")
        assert "No check-in scheduled" in status
        assert ("Check-in was missed" in status) == (outcome == "missed")
        assert "Retry pending" not in status

    asyncio.run(run())


@pytest.mark.parametrize("error, cause, expected", [
    (BadRequest("rejected"), None, BadRequest),
    (NetworkError("offline"), httpx.ConnectError("offline"), NetworkError),
    (TimedOut(), httpx.ReadTimeout("waiting for response"), GoalDeliveryUnconfirmed),
])
def test_telegram_goal_send_attempts_once(error, cause, expected):
    from hearth_nb.channels.telegram import HearthTelegramChannel

    error.__cause__ = cause
    send_message = AsyncMock(side_effect=error)
    channel = SimpleNamespace(_wait_for_app=AsyncMock(
        return_value=SimpleNamespace(bot=SimpleNamespace(send_message=send_message)),
    ))
    with pytest.raises(expected):
        asyncio.run(HearthTelegramChannel.send_goal_checkin(channel, "9", "check-in"))
    send_message.assert_awaited_once_with(chat_id=9, text="check-in")


@pytest.mark.parametrize("reminders_enabled", [True, False])
def test_goal_startup_is_independent_of_reminders(tmp_path, monkeypatch, caplog, reminders_enabled):
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1" if reminders_enabled else "0")
    monkeypatch.setattr(runtime, "_ACTIVE", None)
    calls = []
    settings = SimpleNamespace(
        data_dir=tmp_path, telegram_allowed_chat_ids=(9,), telegram_allow_unrestricted=False,
    )

    async def deliver(chat, body):
        calls.append((chat, body))

    async def start_goals(data_dir, send):
        assert data_dir == tmp_path
        if reminders_enabled:
            raise RuntimeError("private goal text")
        with pytest.raises(PermissionError):
            await send("10", "check-in")
        await send("9", "check-in")

    monkeypatch.setattr(runtime, "ensure_goal_cron", start_goals)

    async def run():
        svc = await runtime.ensure_reminder_delivery(settings, deliver)
        try:
            if reminders_enabled:
                assert svc is not None and svc._started
                assert "Could not start goal check-ins" in caplog.text
                assert "private goal text" not in caplog.text
            else:
                assert svc is None
                assert calls == [("9", "check-in")]
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(run())


def test_goal_delivery_kwarg_only_passed_when_goals_enabled(monkeypatch):
    from hearth_nb.channels import telegram as tg

    channel = SimpleNamespace(send_goal_checkin=AsyncMock())
    monkeypatch.delenv("HEARTH_NB_GOALS_ENABLED", raising=False)
    assert tg._goal_delivery_kwargs(channel) == {}
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    kwargs = tg._goal_delivery_kwargs(channel)
    assert set(kwargs) == {"goal_delivery"}
    asyncio.run(kwargs["goal_delivery"]("42", "hi"))
    channel.send_goal_checkin.assert_awaited_once_with("42", "hi")
