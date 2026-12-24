"""HEA-433: snooze a fired reminder, recurring reminders, series vs occurrence cancel."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from hearth_nb.reminders.recurrence import cron_expression, describe, next_after, normalize_rule
from hearth_nb.reminders.runtime import (
    ParsedDue,
    ReminderService,
    get_reminder_service,
    reset_reminder_service_for_tests,
    set_reminder_turn_context,
)
from hearth_nb.tools.reminders import reminder_tools

_CHAT = {"_hearth_chat_id": "c1", "_hearth_user_turn_text": "x"}


class _Env:
    def __init__(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, start: datetime) -> None:
        self.clock = {"t": start}
        self.sent: list[str] = []
        monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
        monkeypatch.setenv("HEARTH_USER_TIMEZONE", "UTC")
        monkeypatch.setattr(time, "time", lambda: self.clock["t"].timestamp())
        import nanobot.cron.service as cron_mod

        monkeypatch.setattr(cron_mod, "_now_ms", lambda: int(self.clock["t"].timestamp() * 1000))
        reset_reminder_service_for_tests()
        self.tmp_path = tmp_path

    async def deliver(self, _c: str, body: str) -> None:
        self.sent.append(body)

    def now_ms(self) -> int:
        return int(self.clock["t"].timestamp() * 1000)

    async def service(self) -> ReminderService:
        # Use the process singleton the tools resolve, so both sides share one store.
        class _S:
            data_dir = self.tmp_path

        svc = get_reminder_service(_S())
        assert svc is not None
        svc._deliver = self.deliver
        svc._now_ms = self.now_ms
        await svc.start()
        return svc

    def tool(self, name: str):
        return next(t for t in reminder_tools() if t.name == name)


@pytest.fixture(autouse=True)
def _reset() -> None:
    set_reminder_turn_context(None)
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


def _run(coro):
    return asyncio.run(coro)


async def _fire(svc: ReminderService, env: _Env, at: datetime, jid_prefix: str = "hearth-rem-") -> None:
    env.clock["t"] = at
    for j in svc._cron.list_jobs(include_disabled=True):
        if j.id.startswith(jid_prefix):
            await svc._cron.run_job(j.id, force=True)


def test_recurrence_rules_and_descriptions() -> None:
    mon = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
    assert normalize_rule("every day", mon) == "daily"
    assert normalize_rule("weekly", mon) == "weekly:mon"
    assert normalize_rule("every Monday and Wednesday", mon) == "weekly:mon,wed"
    assert normalize_rule("whenever", mon) is None
    assert cron_expression("weekly:mon,wed", mon) == "0 9 * * 1,3"
    assert describe("weekly:mon", mon) == "every Monday at 9:00 AM"
    nxt = next_after("0 9 * * 1", "UTC", mon)
    assert nxt == datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc)


def test_snooze_after_fire_reschedules_and_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc = await env.service()
        due = env.clock["t"] + timedelta(minutes=1)
        await svc.create(
            chat_id="c1", source_message_id="s1", text="stretch",
            due=ParsedDue(due_at_utc=due, display_local="soon"), tz="UTC",
        )
        await _fire(svc, env, due)
        assert env.sent == ["Reminder: stretch"]
        out = await env.tool("snooze_reminder").execute(minutes=10, **_CHAT)
        assert "Snoozed: stretch" in str(out) and "8:11 AM" in str(out)
        row = svc.store.find_match("c1", "stretch")
        assert row is not None and row.status == "pending"
        await _fire(svc, env, due + timedelta(minutes=10))
        assert env.sent == ["Reminder: stretch", "Reminder: stretch"]
        await svc.stop()

    _run(go())


def test_snooze_with_nothing_fired_asks_which(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc = await env.service()
        await svc.create(
            chat_id="c1", source_message_id="s1", text="later",
            due=ParsedDue(due_at_utc=env.clock["t"] + timedelta(hours=3), display_local="x"), tz="UTC",
        )
        out = str(await env.tool("snooze_reminder").execute(minutes=10, **_CHAT))
        assert "No reminder has gone off recently" in out and "Which" in out
        assert "Snoozed" not in out
        bad = str(await env.tool("snooze_reminder").execute(**_CHAT))
        assert "How long" in bad
        await svc.stop()

    _run(go())


def test_recurring_fires_at_each_scheduled_time_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)  # Monday
    env = _Env(tmp_path, monkeypatch, start)

    async def go() -> None:
        svc = await env.service()
        local = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
        row, msg = await svc.create_recurring(
            chat_id="c1", source_message_id="s1", text="standup", rule="weekly:mon", due_local=local, tz="UTC"
        )
        assert "every Monday at 9:00 AM" in msg
        job = svc._cron.get_job(f"hearth-rem-{row.id}") if hasattr(svc._cron, "get_job") else None
        for week in range(3):
            at = datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc) + timedelta(weeks=week)
            await _fire(svc, env, at)
            assert len(env.sent) == week + 1
        assert env.sent == ["Reminder: standup"] * 3
        assert svc.store.get(row.id).status == "pending"
        del job
        await svc.stop()

    _run(go())


def test_recurring_not_otherwise_scheduled(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    start = datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc)
    env = _Env(tmp_path, monkeypatch, start)

    async def go() -> None:
        svc = await env.service()
        row, _ = await svc.create_recurring(
            chat_id="c1", source_message_id="s1", text="water", rule="daily",
            due_local=datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc), tz="UTC",
        )
        job = next(j for j in svc._cron.list_jobs(include_disabled=True) if j.id == f"hearth-rem-{row.id}")
        assert job.schedule.kind == "cron" and job.schedule.expr == "0 9 * * *"
        assert job.delete_after_run is False
        nxt = next_after(job.schedule.expr, "UTC", start)
        assert nxt == datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc)
        assert next_after(job.schedule.expr, "UTC", nxt) == datetime(2026, 12, 8, 9, 0, tzinfo=timezone.utc)
        assert env.sent == []
        await svc.stop()

    _run(go())


def _recurring_setup(env: _Env):
    async def make() -> tuple[ReminderService, str]:
        svc = await env.service()
        row, _ = await svc.create_recurring(
            chat_id="c1", source_message_id="s1", text="standup", rule="weekly:mon",
            due_local=datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc), tz="UTC",
        )
        return svc, row.id

    return make


def test_cancel_recurring_asks_occurrence_or_series(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc, rid = await _recurring_setup(env)()
        out = str(await env.tool("cancel_reminder").execute(text_match="standup", **_CHAT))
        assert "repeats" in out and "whole series" in out
        assert svc.store.get(rid).status == "pending"
        assert svc.store.get_recurrence(rid) is not None
        await svc.stop()

    _run(go())


def test_cancel_occurrence_skips_only_next(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc, rid = await _recurring_setup(env)()
        out = str(await env.tool("cancel_reminder").execute(text_match="standup", scope="occurrence", **_CHAT))
        assert "Skipped the next one" in out
        await _fire(svc, env, datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc))
        assert env.sent == []
        await _fire(svc, env, datetime(2026, 12, 14, 9, 0, tzinfo=timezone.utc))
        assert env.sent == ["Reminder: standup"]
        await svc.stop()

    _run(go())


def test_cancel_series_stops_all(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc, rid = await _recurring_setup(env)()
        out = str(await env.tool("cancel_reminder").execute(text_match="standup", scope="series", **_CHAT))
        assert "Canceled reminder: standup" in out
        assert svc.store.get(rid).status == "canceled"
        await _fire(svc, env, datetime(2026, 12, 7, 9, 0, tzinfo=timezone.utc))
        assert env.sent == []
        await svc.stop()

    _run(go())


def test_failed_change_is_reported_not_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc = await env.service()
        out = str(await env.tool("cancel_reminder").execute(text_match="nonexistent", scope="series", **_CHAT))
        assert out.startswith("TOOL_ERROR") and "No matching" in out
        await svc.stop()

    _run(go())


def test_list_shows_repeats_and_unparseable_rule_asks(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc, _ = await _recurring_setup(env)()
        listing = str(await env.tool("list_reminders").execute(**_CHAT))
        assert "standup" in listing and "repeats every Monday at 9:00 AM" in listing
        ask = str(
            await env.tool("add_reminder").execute(
                title="x", due_iso="2026-12-08T09:00:00+00:00", recurrence="sometimes", **_CHAT
            )
        )
        assert "How often" in ask
        await svc.stop()

    _run(go())


def test_migration_10_creates_recurrence_table(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    env = _Env(tmp_path, monkeypatch, datetime(2026, 12, 7, 8, 0, tzinfo=timezone.utc))

    async def go() -> None:
        svc = await env.service()
        cols = {r[1] for r in svc.store._c.execute("PRAGMA table_info(reminder_recurrence)")}
        assert {"reminder_id", "rule", "cron_expr", "tz", "description", "last_fired_at", "skip_next"} <= cols
        await svc.stop()

    _run(go())
