"""Hermetic daily briefing tests (HEA-50)."""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.briefing.runtime import (
    BriefingService,
    get_briefing_service,
    nb_briefing_enabled,
    parse_briefing_local_time,
    reset_briefing_service_for_tests,
    user_message_requests_briefing_action,
)
from hearth_nb.intent_router import TurnIntent, classify_turn_intent
from hearth_nb.reminders.runtime import ParsedDue, Reminder, SQLiteReminderStore


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    for source in ("CALENDAR_READ", "GOOGLE_CONNECT", "IMPORTANT_DATES", "MAIL_READ", "REMINDERS"):
        monkeypatch.setenv(f"HEARTH_NB_{source}_ENABLED", "0")
    reset_briefing_service_for_tests()
    yield
    reset_briefing_service_for_tests()


def test_phrasing_and_flag_off(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    settings = SimpleNamespace(data_dir=tmp_path, telegram_allowed_chat_ids=(42,))
    prompt = "send me a morning briefing at 7"
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "true")
    assert user_message_requests_briefing_action("send me a briefing every morning at 7:30")
    assert classify_turn_intent("stop the morning briefing") == TurnIntent.BRIEFING
    assert parse_briefing_local_time("move my briefing to 8") == (8, 0)
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "0")
    assert not nb_briefing_enabled()
    assert classify_turn_intent(prompt) != TurnIntent.BRIEFING
    assert get_briefing_service(settings) is None

    monkeypatch.delenv("HEARTH_NB_BRIEFING_ENABLED")
    assert classify_turn_intent(prompt) == TurnIntent.BRIEFING


def test_tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_tools(tmp_path, monkeypatch))


async def _tools(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS", "42,43")
    from hearth_nb.briefing.runtime import BriefingTurnContext, set_briefing_turn_context
    from hearth_nb.tools.briefing import briefing_tools

    cfg = next(t for t in briefing_tools() if t.name == "configure_daily_briefing")
    stop = next(t for t in briefing_tools() if t.name == "stop_daily_briefing")
    set_briefing_turn_context(
        BriefingTurnContext("42", "send me a briefing every morning at 7:30")
    )
    assert "7:30" in str(await cfg.execute())
    set_briefing_turn_context(BriefingTurnContext("42", "move my briefing to 8"))
    assert "8:00" in str(await cfg.execute())
    assert "stopped" in str(await stop.execute()).lower()


def test_fire_persistence_late_dst(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    asyncio.run(_fire(tmp_path, monkeypatch))


async def _fire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    tz = "America/Los_Angeles"
    base = datetime(2026, 3, 10, 7, 30, tzinfo=ZoneInfo(tz))
    clock = {"t": base.astimezone(timezone.utc)}
    monkeypatch.setattr(time, "time", lambda: clock["t"].timestamp())
    import nanobot.cron.service as cron_mod

    monkeypatch.setattr(cron_mod, "_now_ms", lambda: int(clock["t"].timestamp() * 1000))
    sent: list[str] = []
    store = SQLiteReminderStore(tmp_path / "nb" / "reminders.db")
    due = ParsedDue(due_at_utc=clock["t"], display_local="x")
    store.upsert(
        Reminder(store.new_id(), "s", "9", "stretch", due.due_at_utc.isoformat(), tz, "pending", clock["t"].isoformat())
    )
    async def deliver(_c: str, b: str) -> None:
        sent.append(b)

    svc = BriefingService(
        tmp_path, owner_chat_id=9, deliver=deliver,
        now_ms=lambda: int(clock["t"].timestamp() * 1000), reminder_store=store,
    )
    await svc.start()
    await svc.configure(chat_id="9", hour=7, minute=30, tz=tz)
    job = next(j for j in svc._cron.list_jobs() if j.id == "hearth-briefing")
    await svc._cron.run_job(job.id, force=True)
    assert sent and "stretch" in sent[0]
    await svc.stop()
    sent.clear()
    svc2 = BriefingService(
        tmp_path, owner_chat_id=9, deliver=deliver,
        now_ms=lambda: int(clock["t"].timestamp() * 1000), reminder_store=store,
    )
    await svc2.start()
    await svc2._cron.run_job(job.id, force=True)
    assert not sent
    clock["t"] = (base + timedelta(hours=3)).astimezone(timezone.utc)
    sent.clear()
    await svc2._cron.run_job(job.id, force=True)
    assert not sent
    assert datetime(2026, 11, 2, 7, 30, tzinfo=ZoneInfo(tz)).strftime("%Z")
    await svc2.stop()
