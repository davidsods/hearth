"""Synthetic scheduled briefings and delivery safety."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
import yaml
from nanobot.cron import service as cron_service
from nanobot.cron.service import CronJobSkippedError
from telegram.error import NetworkError, RetryAfter, TimedOut

from hearth_nb.briefing import content, runtime
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb_dev.eval.briefing_fixture import run_briefing_fixture

_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea432-daily-briefing-default-on.yaml"
_CASES = yaml.safe_load(_DATASET.read_text())["cases"]


@pytest.mark.parametrize("case", _CASES, ids=[case["name"] for case in _CASES])
def test_synthetic_briefing(case, tmp_path, monkeypatch):
    meta = case["metadata"]
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv(meta["flag"], "1")
    for name, value in meta.items():
        if name.startswith("HEARTH_NB_"):
            monkeypatch.setenv(name, value)
    if case["name"] == "mail-off":
        def unexpected_mail_read(**kwargs):
            pytest.fail("Mail read was called with the feature off")

        monkeypatch.setattr("hearth_nb.mail.runtime.list_recent_mail", unexpected_mail_read)

    body = asyncio.run(run_briefing_fixture(tmp_path, "42", meta["briefing_eval_fixture"]))
    expected = case["evaluators"][0]["HearthBehaviorCheck"]
    for text in expected["require_substrings"]:
        assert text in body
    for text in expected["forbid_substrings"]:
        assert text not in body


def test_sources_can_fail_independently_on_dst_day(tmp_path, monkeypatch):
    for source in ("CALENDAR_READ", "REMINDERS", "IMPORTANT_DATES", "MAIL_READ"):
        monkeypatch.setenv(f"HEARTH_NB_{source}_ENABLED", "1")

    def fail_mail(**kwargs):
        raise RuntimeError("Synthetic exception with data")

    monkeypatch.setattr("hearth_nb.mail.runtime.list_recent_mail", fail_mail)
    body = asyncio.run(run_briefing_fixture(tmp_path, "42", {
        "now": "2026-11-01T07:30:00-08:00",
        "timezone": "America/Los_Angeles",
        "calendar_permission": "denied",
        "reminders": [
            {"text": "Late on the 25-hour day", "due_at": "2026-11-02T07:30:00Z"},
            {"text": "Next local midnight", "due_at": "2026-11-02T08:00:00Z"},
        ],
    }))
    assert "Late on the 25-hour day" in body
    assert "Next local midnight" not in body
    assert "Skipped (off or unavailable): Calendar, Mail." in body
    assert "Synthetic exception with data" not in body


def test_unconfirmed_delivery_does_not_repeat_after_restart(tmp_path, monkeypatch):
    for source in ("CALENDAR_READ", "REMINDERS", "IMPORTANT_DATES", "MAIL_READ"):
        monkeypatch.setenv(f"HEARTH_NB_{source}_ENABLED", "0")
    body = asyncio.run(run_briefing_fixture(tmp_path, "42", {
        "now": "2099-03-08T07:30:00+00:00",
        "timezone": "UTC",
        "restart": True,
        "unconfirmed_delivery": True,
    }))
    assert "Morning briefing" in body


@pytest.fixture(autouse=True)
def _opt_in(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BRIEFING_ENABLED", "1")


@pytest.fixture
def telegram_briefing(tmp_path, monkeypatch):
    from hearth_nb.channels import telegram as tg

    db_path = tmp_path / "nb" / "hearth.db"
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(db_path))
    for source in ("CALENDAR_READ", "REMINDERS", "IMPORTANT_DATES", "MAIL_READ"):
        monkeypatch.setenv(f"HEARTH_NB_{source}_ENABLED", "0")
    now = datetime.fromisoformat("2099-03-08T07:30:00+00:00")

    def now_ms():
        return int(now.timestamp() * 1000)

    monkeypatch.setattr(cron_service, "_now_ms", now_ms)
    settings = SimpleNamespace(telegram_allowed_chat_ids=(42,), telegram_allow_unrestricted=False)
    config = tg.TelegramConfig(streaming=False, rich_messages=False)
    channel = tg.HearthTelegramChannel(config, tg.MessageBus(), settings)

    def new_service():
        return runtime.BriefingService(
            tmp_path, owner_chat_id=42, now_ms=now_ms,
            deliver=lambda chat_id, body: runtime.send_telegram_briefing(channel, chat_id, body),
        )

    def advance(delta):
        nonlocal now
        now += delta

    yield channel, new_service, advance
    drop_hearth_db_handle(db_path)


@pytest.mark.parametrize("first_failure", [
    pytest.param(None, id="success"), "timeout", "connect",
    pytest.param("rate-limit", marks=pytest.mark.filterwarnings("ignore:.*PTB_TIMEDELTA.*")),
])
def test_telegram_adapter_briefing_delivery(telegram_briefing, monkeypatch, first_failure):
    from hearth_nb.channels import telegram as tg
    from hearth_nb.skills import routines
    from hearth_nb.store import backup

    channel, new_service, advance = telegram_briefing
    attempts, submitted = [], []
    monkeypatch.delenv("PTB_TIMEDELTA", raising=False)

    async def send_message(*, chat_id, text, **_kwargs):
        attempts.append(chat_id)
        if len(attempts) == 1 and first_failure == "connect":
            raise NetworkError("Synthetic connection failed") from httpx.ConnectError("Synthetic dial failed")
        if first_failure == "rate-limit" and len(attempts) <= 2:
            raise RetryAfter(150)
        submitted.append((chat_id, text))
        if len(attempts) == 1 and first_failure == "timeout":
            raise TimedOut() from httpx.ReadTimeout("Synthetic acknowledgment lost")

    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()

    async def run():
        service = new_service()
        service._deliver = None

        async def exercise_running_bot():
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            assert await service._cron.run_job("hearth-briefing", force=True)
            assert attempts == [42]
            if first_failure == "connect":
                assert submitted == []
                assert service._cron.get_job("hearth-briefing-retry") is not None
            elif first_failure == "rate-limit":
                for expected_attempts in (1, 2):
                    assert service.store.get().last_fired_local_date.startswith("retry:2099-03-08")
                    retry_job = service._cron.get_job("hearth-briefing-retry")
                    assert retry_job.state.next_run_at_ms == service._now_ms() + 150_000
                    advance(timedelta(seconds=149))
                    await service._cron._on_timer()
                    assert attempts == [42] * expected_attempts and not submitted
                    advance(timedelta(seconds=1))
                    await service._cron._on_timer()
                assert attempts == [42, 42, 42] and len(submitted) == 1
                assert service._cron.get_job("hearth-briefing-retry") is None
            else:
                assert len(submitted) == 1
                assert service.store.get().last_fired_local_date == "2099-03-08"
                assert service._cron.get_job("hearth-briefing-retry") is None
                await service._cron.run_job("hearth-briefing", force=True)
                assert attempts == [42]

        # Run the real startup wiring with only the briefing cron and a synthetic bot.
        try:
            with monkeypatch.context() as fake:
                fake.setattr(tg, "_resolve_telegram_token", Mock(return_value="synthetic"))
                fake.setattr(tg, "install_log_redaction", Mock())
                fake.setattr(tg, "load_settings", Mock(return_value=channel._settings))
                fake.setattr(tg, "nb_browser_actions_enabled", Mock(return_value=False))
                fake.setattr(tg, "build_telegram_channel", Mock(return_value=channel))
                fake.setattr(tg, "ensure_reminder_delivery", AsyncMock(return_value=None))
                fake.setattr(tg, "stop_reminder_cron", AsyncMock())
                fake.setattr(backup, "nb_backup_enabled", Mock(return_value=False))
                fake.setattr(routines, "start_routine_cron", AsyncMock())
                fake.setattr(routines, "stop_routine_cron", AsyncMock())
                fake.setattr(tg, "get_briefing_service", Mock(return_value=service))
                fake.setattr(tg, "stop_briefing_cron", service.stop)
                fake.setattr(tg, "approval_gate_for", Mock(return_value=None))
                fake.setattr(tg, "start_inbound_worker", lambda *_: asyncio.create_task(asyncio.Event().wait()))
                fake.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
                fake.setattr(channel, "start", exercise_running_bot)
                fake.setattr(channel, "stop", AsyncMock())
                await tg.run_telegram_bot()
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        restarted = new_service()
        await restarted.start()
        try:
            if first_failure == "connect":
                advance(timedelta(hours=3))
                await restarted._cron._on_timer()
            await restarted._cron.run_job("hearth-briefing", force=True)
            assert attempts == [42] * {"connect": 2, "rate-limit": 3}.get(first_failure, 1)
            assert len(submitted) == 1 and submitted[0][0] == 42
            assert "Morning briefing" in submitted[0][1]
            assert restarted.store.get().last_fired_local_date == "2099-03-08"
            assert restarted._cron.get_job("hearth-briefing-retry") is None
        finally:
            await restarted.stop()

    asyncio.run(run())


@pytest.mark.parametrize("tz", ["UTC", "Pacific/Honolulu"])
def test_schedule_change_during_send_keeps_retry_deadline(telegram_briefing, monkeypatch, tz):
    channel, new_service, advance = telegram_briefing
    attempts, submitted = [], []
    monkeypatch.setenv("PTB_TIMEDELTA", "true")

    async def run():
        daily, retry = "hearth-briefing", "hearth-briefing-retry"
        service = new_service()
        hour = 7 if tz == "UTC" else 21

        async def send_message(*, chat_id, text):
            attempts.append(chat_id)
            if len(attempts) == 1:
                assert service.store.get().last_fired_local_date == "2099-03-08"
                await service.configure(chat_id="42", hour=hour, minute=31, tz=tz)
                raise RetryAfter(timedelta(seconds=300))
            submitted.append(chat_id)

        channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        channel._app_ready.set()
        await service.start()
        try:
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            await service._cron.run_job(daily, force=True)
            deadline = service._now_ms() + 300_000
            advance(timedelta(seconds=60))
            await service._cron._on_timer()
            assert service._cron.get_job(daily).state.last_run_at_ms == service._now_ms()
            assert attempts == [42] and not submitted
            assert service._cron.get_job(retry).state.next_run_at_ms == deadline

            advance(timedelta(seconds=240))
            await service._cron._on_timer()
            assert attempts == [42, 42] and submitted == [42]
            assert service._cron.get_job(retry) is None
            await service._cron.run_job(daily, force=True)
            assert attempts == [42, 42]
        finally:
            await service.stop()

    asyncio.run(run())


@pytest.mark.parametrize(("tz", "hour", "legacy", "expires"), [
    ("Europe/Paris", 8, False, False),
    ("Pacific/Honolulu", 21, False, False),
    ("Pacific/Honolulu", 21, True, False),
    ("Pacific/Honolulu", 13, False, True),
], ids=["same-date", "cross-date", "legacy-key", "original-day-expired"])
def test_timezone_change_checks_original_retry_day_after_restart(telegram_briefing, monkeypatch, tz, hour, legacy, expires):
    channel, new_service, advance = telegram_briefing
    attempts, submitted = [], []
    monkeypatch.setenv("PTB_TIMEDELTA", "true")

    async def send_message(*, chat_id, text):
        attempts.append(chat_id)
        if len(attempts) == 1:
            raise RetryAfter(timedelta(seconds=300))
        submitted.append(chat_id)

    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()

    async def run():
        daily, retry = "hearth-briefing", "hearth-briefing-retry"
        if expires:
            advance(timedelta(hours=16, minutes=28))  # 23:58 UTC, two minutes before the original day ends.
        service = new_service()
        start = datetime.fromtimestamp(service._now_ms() / 1000, tz=timezone.utc)
        await service.start()
        try:
            await service.configure(chat_id="42", hour=start.hour, minute=start.minute, tz="UTC")
            await service._cron.run_job(daily, force=True)
            deadline = service._now_ms() + 300_000
            if legacy:
                service.store.upsert(replace(service.store.get(), last_fired_local_date=f"retry:2099-03-08@{deadline}"))
            await service.configure(chat_id="42", hour=hour, minute=start.minute + 1, tz=tz)
            pending = service.store.get().last_fired_local_date
            assert pending.startswith("retry:2099-03-08") and pending.endswith(f"@{deadline}")

            advance(timedelta(seconds=60))
            await service._cron._on_timer()
            assert service._cron.get_job(daily).state.last_run_at_ms == service._now_ms()
            assert attempts == [42]
            assert service.store.get().last_fired_local_date == pending
            assert service._cron.get_job(retry).state.next_run_at_ms == deadline
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        restarted = new_service()
        await restarted.start()
        try:
            advance(timedelta(seconds=239))
            await restarted._cron.run_job(retry, force=True)
            assert attempts == [42]
            advance(timedelta(seconds=1))
            await restarted._cron._on_timer()
            assert submitted == ([] if expires else [42])
            assert restarted._cron.get_job(retry) is None
            await restarted._cron._on_timer()
            assert attempts == ([42] if expires else [42, 42])
            if not expires:
                await restarted.configure(chat_id="42", hour=7, minute=36, tz="UTC")
                advance(timedelta(minutes=1))
                await restarted._cron._on_timer()
                assert restarted._cron.get_job(daily).state.last_run_at_ms == restarted._now_ms()
                assert attempts == [42, 42]
        finally:
            await restarted.stop()

    asyncio.run(run())


def test_retry_after_timezone_edit_does_not_repeat_delivered_date(telegram_briefing, monkeypatch):
    channel, new_service, advance = telegram_briefing
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    calendar = Mock(return_value=([], None))
    monkeypatch.setattr(content, "_calendar", calendar)
    send = AsyncMock(side_effect=[None, RetryAfter(timedelta(minutes=5)), None])
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    channel._app_ready.set()

    async def run():
        retry = "hearth-briefing-retry"
        advance(-timedelta(days=1, seconds=1))
        service = new_service()
        await service.start()
        try:
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            advance(timedelta(seconds=1))
            await service._cron._on_timer()
            assert "Mar 07, 2099" in send.await_args.kwargs["text"]
            assert service.store.get().last_fired_local_date == "2099-03-07"

            advance(timedelta(days=1))
            await service._cron._on_timer()
            assert send.await_count == 2
            deadline = service._now_ms() + 300_000
            assert service.store.get().last_fired_local_date == f"retry:2099-03-08|UTC;2099-03-07@{deadline}"
            await service.configure(chat_id="42", hour=21, minute=31, tz="Pacific/Honolulu")
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        restarted = new_service()
        await restarted.start()
        try:
            advance(timedelta(minutes=1))
            await restarted._cron._on_timer()
            assert restarted._cron.get_job("hearth-briefing").state.last_run_at_ms == restarted._now_ms()
            assert send.await_count == calendar.call_count == 2
            assert restarted._cron.get_job(retry).state.next_run_at_ms == deadline

            advance(timedelta(minutes=4))
            await restarted._cron._on_timer()
            assert send.await_count == calendar.call_count == 3
            assert "Mar 08, 2099" in send.await_args.kwargs["text"]
            start = datetime(2099, 3, 8, tzinfo=timezone.utc)
            calendar.assert_called_with(start, start + timedelta(days=1))
            assert restarted.store.get().last_fired_local_date == "2099-03-08"
            assert restarted._cron.get_job(retry) is None
            await restarted._cron._on_timer()
            assert send.await_count == 3
        finally:
            await restarted.stop()

    asyncio.run(run())


@pytest.mark.parametrize("edit_ms", [250, 500], ids=["before-deadline", "at-deadline"])
def test_schedule_edit_keeps_subsecond_retry_deadline_before_midnight(telegram_briefing, monkeypatch, edit_ms):
    channel, new_service, advance = telegram_briefing
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    send = AsyncMock(side_effect=[RetryAfter(timedelta(seconds=59, milliseconds=500)), None])
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    channel._app_ready.set()

    async def run():
        retry = "hearth-briefing-retry"
        advance(timedelta(hours=16, minutes=28, seconds=59))  # 23:58:59 UTC
        service = new_service()
        await service.start()
        try:
            await service.configure(chat_id="42", hour=23, minute=59, tz="UTC")
            advance(timedelta(seconds=1))
            await service._cron._on_timer()
            send.assert_awaited_once()
            deadline = service._now_ms() + 59_500  # 23:59:59.500 UTC
            assert service._cron.get_job(retry).state.next_run_at_ms == deadline

            advance(timedelta(seconds=59, milliseconds=edit_ms))
            await service.configure(chat_id="42", hour=14, minute=0, tz="Pacific/Honolulu")
            await service._cron._on_timer()
            send.assert_awaited_once()

            next_run = service._cron.get_job(retry).state.next_run_at_ms
            if edit_ms == 250:
                assert next_run == deadline
            assert deadline <= next_run < deadline + 500
            advance(timedelta(milliseconds=next_run - service._now_ms()))
            await service._cron._on_timer()
            assert send.await_count == 2
            assert "Mar 08, 2099" in send.await_args.kwargs["text"]
            assert service.store.get().last_fired_local_date == "2099-03-08"
            assert service._cron.get_job(retry) is None

            advance(timedelta(milliseconds=750))
            await service._cron._on_timer()
            assert send.await_count == 2
        finally:
            await service.stop()

    asyncio.run(run())


@pytest.mark.parametrize(("save_ms", "tick_ms", "eligible"), [
    pytest.param(1, 1, True, id="at-deadline"),
    pytest.param(2, 1, True, id="just-after-deadline"),
    pytest.param(1, 1_001, False, id="expired"),
])
def test_schedule_save_crosses_retry_deadline_at_midnight(telegram_briefing, monkeypatch, save_ms, tick_ms, eligible):
    channel, new_service, advance = telegram_briefing
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    calendar = Mock(return_value=([], None))
    monkeypatch.setattr(content, "_calendar", calendar)
    send = AsyncMock(side_effect=[RetryAfter(timedelta(milliseconds=59_999)), None])
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    channel._app_ready.set()

    async def run():
        retry = "hearth-briefing-retry"
        advance(timedelta(hours=16, minutes=28, seconds=59))  # 23:58:59 UTC
        service = new_service()
        await service.start()
        try:
            await service.configure(chat_id="42", hour=23, minute=59, tz="UTC")
            advance(timedelta(seconds=1))
            await service._cron._on_timer()
            send.assert_awaited_once()
            deadline = service._now_ms() + 59_999  # 23:59:59.999 UTC
            assert service._cron.get_job(retry).state.next_run_at_ms == deadline
            advance(timedelta(milliseconds=59_998))  # 23:59:59.998 UTC
            assert service._now_ms() == deadline - 1

            save_store = service._cron._save_store

            def save_crossing_deadline():
                save_store()
                if service._now_ms() == deadline - 1:
                    advance(timedelta(milliseconds=save_ms))

            with monkeypatch.context() as edit:
                edit.setattr(service._cron, "_save_store", save_crossing_deadline)
                await service.configure(chat_id="42", hour=14, minute=1, tz="Pacific/Honolulu")
            assert service._now_ms() == deadline - 1 + save_ms

            advance(timedelta(milliseconds=tick_ms))
            await service._cron._on_timer()
            assert send.await_count == calendar.call_count == (2 if eligible else 1)
            if eligible:
                assert "Mar 08, 2099" in send.await_args.kwargs["text"]
                start = datetime(2099, 3, 8, tzinfo=timezone.utc)
                calendar.assert_called_with(start, start + timedelta(days=1))
                assert service.store.get().last_fired_local_date == "2099-03-08"
            assert service._cron.get_job(retry) is None
            await service._cron._on_timer()
            assert send.await_count == (2 if eligible else 1)
        finally:
            await service.stop()

    asyncio.run(run())


def test_timezone_round_trip_keeps_one_delivery_per_day(telegram_briefing):
    channel, new_service, advance = telegram_briefing
    send = AsyncMock()
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    channel._app_ready.set()

    async def run():
        daily = "hearth-briefing"
        advance(-timedelta(seconds=1))
        service = new_service()
        await service.start()
        try:
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            advance(timedelta(seconds=1))
            await service._cron._on_timer()
            send.assert_awaited_once()

            await service.configure(chat_id="42", hour=21, minute=31, tz="Pacific/Honolulu")
            advance(timedelta(minutes=1))
            await service._cron._on_timer()
            assert service._cron.get_job(daily).state.last_run_at_ms == service._now_ms()
            assert service.store.get().last_fired_local_date == "2099-03-08"
            send.assert_awaited_once()
            await service.configure(chat_id="42", hour=7, minute=32, tz="UTC")
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        restarted = new_service()
        await restarted.start()
        try:
            advance(timedelta(minutes=1))
            await restarted._cron._on_timer()
            assert restarted._cron.get_job(daily).state.last_run_at_ms == restarted._now_ms()
            send.assert_awaited_once()
            for day in range(9, 16):
                advance(timedelta(days=1))
                await restarted._cron._on_timer()
                assert send.await_count == day - 7
                assert restarted.store.get().last_fired_local_date == f"2099-03-{day:02}"
        finally:
            await restarted.stop()

    asyncio.run(run())


def test_cancelling_a_later_retry_preserves_an_earlier_delivery(telegram_briefing, monkeypatch):
    channel, new_service, advance = telegram_briefing
    monkeypatch.setenv("PTB_TIMEDELTA", "true")
    send = AsyncMock(side_effect=[None, RetryAfter(timedelta(minutes=5)), None])
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send))
    channel._app_ready.set()

    async def run():
        service = new_service()
        advance(timedelta(seconds=-1))
        await service.start()
        try:
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            advance(timedelta(seconds=1))
            await service._cron._on_timer()
            send.assert_awaited_once()

            advance(timedelta(hours=23, minutes=29))
            await service.configure(chat_id="42", hour=7, minute=0, tz="UTC")
            advance(timedelta(minutes=1))
            await service._cron._on_timer()
            assert send.await_count == 2
            assert service._cron.get_job("hearth-briefing-retry") is not None
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        restarted = new_service()
        await restarted.start()
        try:
            await restarted.stop_schedule(chat_id="42")
            await restarted.configure(chat_id="42", hour=21, minute=1, tz="Pacific/Honolulu")
            advance(timedelta(minutes=1))
            await restarted._cron._on_timer()
            assert send.await_count == 2
            assert restarted._cron.get_job("hearth-briefing").state.last_run_at_ms == restarted._now_ms()
            assert restarted._cron.get_job("hearth-briefing-retry") is None

            advance(timedelta(days=1))
            await restarted._cron._on_timer()
            assert send.await_count == 3
        finally:
            await restarted.stop()

    asyncio.run(run())


@pytest.mark.parametrize("stop_in_flight", [True, False], ids=["during-send", "pending-retry"])
def test_stop_cancels_retry_after_schedule_change(telegram_briefing, monkeypatch, stop_in_flight):
    channel, new_service, advance = telegram_briefing
    bot = AsyncMock()
    channel._app = SimpleNamespace(bot=bot)
    channel._app_ready.set()
    monkeypatch.setenv("PTB_TIMEDELTA", "true")

    async def run():
        daily, retry = "hearth-briefing", "hearth-briefing-retry"
        service = new_service()

        async def reject(**kwargs):
            await service.configure(chat_id="42", hour=21, minute=31, tz="Pacific/Honolulu")
            if stop_in_flight:
                await service.stop_schedule(chat_id="42")
            raise RetryAfter(timedelta(seconds=300))

        bot.send_message.side_effect = reject
        await service.start()
        try:
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            await service._cron.run_job(daily, force=True)
            if not stop_in_flight:
                assert service._cron.get_job(retry) is not None
                await service.stop_schedule(chat_id="42")
            assert service._cron.get_job(retry) is None
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        restarted = new_service()
        await restarted.start()
        try:
            advance(timedelta(seconds=300))
            await restarted._cron._on_timer()
            assert restarted._cron.get_job(retry) is None
            bot.send_message.assert_awaited_once()
        finally:
            await restarted.stop()

    asyncio.run(run())


@pytest.mark.parametrize("cron_saved", [False, True], ids=["before-cron-save", "after-cron-save"])
@pytest.mark.parametrize("rate_limited", [False, True], ids=["not-ready", "rate-limited"])
def test_pre_send_retry_recovers_across_cron_persistence(telegram_briefing, monkeypatch, cron_saved, rate_limited):
    channel, new_service, advance = telegram_briefing
    attempts, submitted = [], []
    retry_delay = timedelta(seconds=150)

    class Interrupted(BaseException):
        pass

    async def send_message(*, chat_id, text):
        attempts.append(chat_id)
        if rate_limited and len(attempts) == 1:
            raise RetryAfter(retry_delay)
        submitted.append((chat_id, text))

    def ready_bot():
        channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
        channel._app_ready.set()

    async def run():
        if rate_limited:
            ready_bot()
            monkeypatch.setenv("PTB_TIMEDELTA", "true")
        service = new_service()
        await service.start()
        try:
            await service.configure(chat_id="42", hour=7, minute=30, tz="UTC")
            register = service._cron.register_system_job

            def interrupt_at_retry_save(job):
                assert job.id == "hearth-briefing-retry"
                if cron_saved:
                    register(job)
                raise Interrupted

            monkeypatch.setattr(service._cron, "register_system_job", interrupt_at_retry_save)
            with pytest.raises(Interrupted):
                await service._cron.run_job("hearth-briefing", force=True)
            assert not submitted
            assert attempts == ([42] if rate_limited else [])
            assert service.store.get().last_fired_local_date.startswith("retry:2099-03-08")
        finally:
            await service.stop()
            drop_hearth_db_handle(service.store.path)

        ready_bot()
        if rate_limited:
            advance(timedelta(minutes=1))
        restarted = new_service()
        assert (restarted._cron.get_job("hearth-briefing-retry") is not None) == cron_saved
        await restarted.start()
        try:
            if rate_limited:
                retry_job = restarted._cron.get_job("hearth-briefing-retry")
                remaining = retry_delay - timedelta(minutes=1)
                remaining_ms = remaining // timedelta(milliseconds=1)
                assert retry_job.state.next_run_at_ms == restarted._now_ms() + remaining_ms
                advance(remaining - timedelta(seconds=1))
                await restarted._cron._on_timer()
                await restarted._cron.run_job("hearth-briefing", force=True)
                await restarted._cron.run_job("hearth-briefing-retry", force=True)
                assert attempts == [42] and not submitted
                advance(timedelta(seconds=1))
            else:
                advance(timedelta(minutes=2))
            await restarted._cron._on_timer()
            assert len(submitted) == 1
            await restarted._cron.run_job("hearth-briefing", force=True)
            assert attempts == ([42, 42] if rate_limited else [42])
            assert len(submitted) == 1 and submitted[0][0] == 42
            assert restarted.store.get().last_fired_local_date == "2099-03-08"
            assert restarted._cron.get_job("hearth-briefing-retry") is None
        finally:
            await restarted.stop()

    asyncio.run(run())


def test_stop_during_source_read_cancels_delivery(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))

    async def run():
        reading, resume = asyncio.Event(), asyncio.Event()
        sent = []

        async def capture(chat_id, body):
            sent.append((chat_id, body))

        async def read(**kwargs):
            reading.set()
            await resume.wait()
            return "Synthetic briefing"

        monkeypatch.setattr(runtime, "compose_briefing", read)
        now = datetime.fromisoformat("2026-12-24T08:00:00+00:00")
        service = runtime.BriefingService(
            tmp_path, owner_chat_id=42, deliver=capture, now_ms=lambda: int(now.timestamp() * 1000),
        )
        await service.start()
        try:
            await service.configure(chat_id="42", hour=8, minute=0, tz="UTC")
            pending = asyncio.create_task(service._cron.run_job("hearth-briefing", force=True))
            await reading.wait()
            assert await service.stop_schedule(chat_id="42") == "Morning briefing stopped."
            resume.set()
            await pending
            assert sent == []
        finally:
            await service.stop()

    asyncio.run(asyncio.wait_for(run(), timeout=5))


def test_legacy_group_schedule_never_reads_sources_or_delivers(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))

    async def unexpected(**kwargs):
        pytest.fail("A group schedule attempted to read private briefing sources")

    monkeypatch.setattr(runtime, "compose_briefing", unexpected)

    async def run():
        now = datetime.fromisoformat("2026-12-24T08:00:00+00:00")
        service = runtime.BriefingService(
            tmp_path, owner_chat_id=42, deliver=unexpected, now_ms=lambda: int(now.timestamp() * 1000),
        )
        legacy = runtime.BriefingSchedule("-100123", 8, 0, "UTC", True, None, now.isoformat())
        service.store.upsert(legacy)
        await service.start()
        try:
            job, = service._cron.list_jobs()
            with pytest.raises(CronJobSkippedError, match="not_private"):
                await service._on_job(job)
            assert "private chat" in await service.configure(chat_id=legacy.chat_id, hour=8, minute=0)
        finally:
            await service.stop()

    asyncio.run(run())


@pytest.mark.parametrize("allowlist", [(42, 43), ()], ids=["allowlisted-peer", "no-owner"])
def test_legacy_non_owner_schedule_never_reads_sources_or_delivers(tmp_path, monkeypatch, allowlist):
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "nb" / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_CALENDAR_READ_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_MAIL_READ_ENABLED", "1")

    async def unexpected(*args, **kwargs):
        pytest.fail("A non-owner schedule attempted to read sources or deliver")

    monkeypatch.setattr(runtime, "compose_briefing", unexpected)

    async def run():
        settings = SimpleNamespace(
            data_dir=tmp_path, telegram_allowed_chat_ids=allowlist, telegram_allow_unrestricted=not allowlist,
        )
        service = runtime.get_briefing_service(settings)
        assert service is not None
        service._deliver = unexpected
        legacy = runtime.BriefingSchedule("43", 8, 0, "UTC", True, None, "2020-01-01T00:00:00+00:00")
        service.store.upsert(legacy)
        await service.start()
        try:
            job, = service._cron.list_jobs()
            with pytest.raises(CronJobSkippedError, match="not_owner"):
                await service._on_job(job)
            if allowlist:
                assert "8:00" in await service.configure(chat_id="42", hour=8, minute=0, tz="UTC")
            assert "Only the Hearth owner" in await service.configure(chat_id="43", hour=9, minute=0, tz="UTC")
            assert service.store.get().chat_id == ("42" if allowlist else "43")
        finally:
            await runtime.stop_briefing_cron()

    asyncio.run(run())
