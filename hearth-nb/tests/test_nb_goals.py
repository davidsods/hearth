"""Goal turns and scheduler delivery without a model, a bot, or a real clock."""

import asyncio
from datetime import datetime, timezone

import pytest
from nanobot.cron import service as cron

from hearth_nb import app
from hearth_nb.goals import GoalScheduler, goal_reply
from hearth_nb.store.db import reset_hearth_db_cache_for_tests


def test_goal_turn_routes_only_when_enabled(tmp_path, monkeypatch):
    monkeypatch.setattr(app, "bootstrap_hearth_nb", lambda settings: (settings, None))

    async def model_route(text, *_args, **_kwargs):
        raise RuntimeError(text)

    monkeypatch.setattr(app, "resolve_turn_route", model_route)
    settings = app.HearthSettings("http://localhost:11434", "fake", 4096, "", "", False, None, tmp_path)
    prompt = "Help me write a draft by Friday, check in on me"
    monkeypatch.delenv("HEARTH_NB_GOALS_ENABLED", raising=False)
    with pytest.raises(RuntimeError, match=prompt):
        asyncio.run(app.chat(prompt, settings=settings, source_message_id="1"))
    assert not (tmp_path / "nb" / "hearth.db").exists()
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    assert "No check-in scheduled" in asyncio.run(app.chat(prompt, settings=settings, source_message_id="1"))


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
        assert "couldn't find" in turn("remove goal 1", "4", chat="10")
        now += 7 * 86400 + 61
        await scheduler.cron.run_job("hearth-goal-check-ins")
        assert len(sent) == 1
        assert "Stopped check-ins" in turn("stop my goal", "5")
        now = due + 14 * 86400
        await scheduler.cron.run_job("hearth-goal-check-ins")
        assert len(sent) == 1
        assert "Removed goal" in turn("remove my goal", "6")
        assert turn("What are my goals?") == "You have no saved goals."
    finally:
        scheduler.cron.stop()
