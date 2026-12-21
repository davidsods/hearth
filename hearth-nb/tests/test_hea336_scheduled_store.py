"""HEA-336 slice 1: job store, schedule parser, fire-once catch-up (fake clock)."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from hearth_nb.scheduled_tasks import (
    ParsedJob,
    ScheduleClarify,
    SQLiteScheduledJobStore,
    due_slot_ms,
    parse_scheduled_request,
    scheduled_tasks_enabled,
)
from hearth_nb.scheduled_tasks.store import MAX_JOBS_PER_CHAT, TooManyJobsError
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb.store.migrate import CURRENT_SCHEMA_VERSION

TZ = "America/Los_Angeles"


def ms(y: int, mo: int, d: int, h: int = 0, mi: int = 0) -> int:
    return int(datetime(y, mo, d, h, mi, tzinfo=ZoneInfo(TZ)).timestamp() * 1000)


# 2026-12-21 is a Monday.
MON_7 = ms(2026, 12, 21, 7)


@pytest.fixture
def store(tmp_path: Path):
    s = SQLiteScheduledJobStore(tmp_path / "hearth.db")
    yield s
    drop_hearth_db_handle(tmp_path / "hearth.db")


def _job(text: str = "every weekday at 8am, brief me on my calendar") -> ParsedJob:
    parsed = parse_scheduled_request(text, TZ)
    assert isinstance(parsed, ParsedJob)
    return parsed


def test_flag_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", raising=False)
    assert not scheduled_tasks_enabled()
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "true")
    assert scheduled_tasks_enabled()


def test_migration_registered() -> None:
    assert CURRENT_SCHEMA_VERSION >= 9


@pytest.mark.parametrize(
    ("text", "expr", "words", "req"),
    [
        ("every weekday at 8, brief me on my calendar and email", "0 8 * * 1-5",
         "Every weekday at 8:00 AM", "brief me on my calendar and email"),
        ("Every day at 7:30pm: summarize my mail", "30 19 * * *", "Every day at 7:30 PM", "summarize my mail"),
        ("every monday at 9am check the news", "0 9 * * 1", "Every Monday at 9:00 AM", "check the news"),
        ("every evening, read me the headlines", "0 18 * * *", "Every day at 6:00 PM", "read me the headlines"),
        ("every weekday at 17:30 summarize my day", "30 17 * * 1-5", "Every weekday at 5:30 PM", "summarize my day"),
    ],
)
def test_parse(text: str, expr: str, words: str, req: str) -> None:
    job = parse_scheduled_request(text, TZ)
    assert isinstance(job, ParsedJob)
    assert (job.cron_expr, job.schedule_text, job.request_text) == (expr, words, req)


@pytest.mark.parametrize(
    "text",
    ["every weekday at 5 brief me", "every day at 12 brief me", "every day brief me",
     "every day at 8am", "every day at 25 brief me", "every day at 13pm brief me"],
)
def test_ambiguous_or_incomplete_asks_instead_of_guessing(text: str) -> None:
    assert isinstance(parse_scheduled_request(text, TZ), ScheduleClarify)


@pytest.mark.parametrize("text", ["what do I have scheduled?", "remind me at 6", "check this every day", "every daytona race, tell me"])
def test_non_schedule_text_is_not_claimed(text: str) -> None:
    assert parse_scheduled_request(text, TZ) is None


def test_overlong_request_rejected() -> None:
    assert isinstance(parse_scheduled_request("every day at 8am " + "x" * 600, TZ), ScheduleClarify)


def test_weekday_job_fires_once_per_slot_and_skips_weekend(store: SQLiteScheduledJobStore) -> None:
    job = store.add("c1", _job(), now_ms=MON_7)
    assert store.due(MON_7) == []  # before the first slot
    tue = ms(2026, 12, 22, 8, 0)
    ((_, slot),) = store.due(ms(2026, 12, 21, 8, 0))
    assert slot == ms(2026, 12, 21, 8, 0)
    assert store.claim_slot(job.id, slot)
    assert store.due(ms(2026, 12, 21, 8, 30)) == []  # already fired
    assert not store.claim_slot(job.id, slot)  # second claimer loses
    ((_, slot2),) = store.due(tue)
    assert slot2 == tue
    store.claim_slot(job.id, slot2)
    # Friday fires, Saturday and Sunday do not.
    fri = ms(2026, 12, 25, 8, 0)
    assert [s for _, s in store.due(fri)] == [fri]
    store.claim_slot(job.id, fri)
    assert store.due(ms(2026, 12, 26, 12)) == []
    assert store.due(ms(2026, 12, 27, 12)) == []


def test_three_day_sleep_fires_once_not_three_times(store: SQLiteScheduledJobStore) -> None:
    job = store.add("c1", _job("every day at 8am, brief me"), now_ms=ms(2026, 12, 21, 9))
    woke = ms(2026, 12, 24, 10)  # slept through the 22nd, 23rd and 24th slots
    due = store.due(woke)
    assert [s for _, s in due] == [ms(2026, 12, 24, 8)]
    assert store.claim_slot(job.id, due[0][1])
    assert store.due(woke) == []


def test_slot_before_job_existed_never_fires() -> None:
    created = ms(2026, 12, 21, 9)
    assert due_slot_ms("0 8 * * *", TZ, created_at_ms=created, last_fired_slot_ms=None,
                       now_ms=ms(2026, 12, 21, 9, 5)) is None


def test_jobs_survive_restart(tmp_path: Path) -> None:
    path = tmp_path / "hearth.db"
    first = SQLiteScheduledJobStore(path)
    job = first.add("c1", _job(), now_ms=MON_7)
    first.claim_slot(job.id, ms(2026, 12, 21, 8))
    drop_hearth_db_handle(path)  # simulate a daemon restart: fresh connection, same file
    second = SQLiteScheduledJobStore(path)
    try:
        (again,) = second.list_for_chat("c1")
        assert (again.id, again.request_text) == (job.id, "brief me on my calendar")
        assert again.last_fired_slot_ms == ms(2026, 12, 21, 8)
        assert second.due(ms(2026, 12, 21, 12)) == []  # fired slot not repeated after restart
    finally:
        drop_hearth_db_handle(path)


def test_remove_only_by_owning_chat(store: SQLiteScheduledJobStore) -> None:
    job = store.add("c1", _job(), now_ms=MON_7)
    assert not store.remove(job.id, "other-chat")
    assert store.get(job.id) is not None
    assert store.remove(job.id, "c1")
    assert store.list_for_chat("c1") == []
    assert not store.remove(job.id, "c1")


def test_list_is_per_chat(store: SQLiteScheduledJobStore) -> None:
    store.add("c1", _job(), now_ms=MON_7)
    store.add("c2", _job(), now_ms=MON_7)
    assert len(store.list_for_chat("c1")) == 1


def test_per_chat_job_cap(store: SQLiteScheduledJobStore) -> None:
    for _ in range(MAX_JOBS_PER_CHAT):
        store.add("c1", _job(), now_ms=MON_7)
    with pytest.raises(TooManyJobsError):
        store.add("c1", _job(), now_ms=MON_7)
    store.add("c2", _job(), now_ms=MON_7)
