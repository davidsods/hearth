"""HEA-645: a lookup-restricted voice note runs only when the whole command is supported."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from hearth_nb.approvals_store import TELEGRAM_VOICE_REVIEW_ACTION, ApprovalsStore
from hearth_nb.channels import telegram
from hearth_nb.reminders.runtime import get_reminder_service, reset_reminder_service_for_tests
from hearth_nb.voice.local_action import restricted_action_text
from test_hea530_telegram_voice_notes import ALLOWED, _confirmation, _reply, _transcriber, _turn, voice_channel  # noqa: F401

VETO = "Don't search the web. "


@pytest.fixture(autouse=True)
def reminders_on(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


@pytest.mark.parametrize("command", [
    "Remind me at 9 to check the compass.",
    "Please remind me at 21 to check the compass and the map.",
    "Remind me to check the compass at 9",
    "Remind me to check the compass.",
    "Remind me at 9 to charge the laptop.",
    "Cancel my reminder about the compass.",
    "Cancel the compass reminder",
    "Show my reminders.",
    "Add batteries to my camping list.",
])
def test_whole_supported_commands_are_offered(command):
    assert restricted_action_text(VETO + command) == command


@pytest.mark.parametrize("command", [
    # The two confirmed cases, and other places for the same restriction.
    "Remind me at 9 to check the compass only on this Mac please.",
    "Remind me to check the compass only on this Mac at 9.",
    "Remind me on this Mac at 9 to check the compass.",
    "Remind me at 9 to check the compass on my MacBook, thanks.",
    "Remind me at 9 to check the compass on the computer.",
    "Remind me at 9 to check the compass locally please.",
    "Remind me at 9 to check the compass and keep it local thanks.",
    "Remind me at 9 to check the compass offline please.",
    "Remind me to check the compass on this Mac.",
    "Cancel my reminder about the compass only on this Mac please.",
    "Show my reminders on this Mac please.",
    "Add batteries to my camping list on this Mac.",
    # Conditions and exceptions.
    "Remind me at 9 to check the compass but not on Telegram.",
    "Remind me at 9 to check the compass if it rains.",
    "Remind me at 9 to check the compass, don't message me.",
    "Cancel my compass reminder unless it already rang.",
    # Words that the reminder parser would drop, or a time that it would get wrong.
    "Remind me to check the compass at 9 and tell Sam.",
    "Remind me to check the box on the shelf at 9.",
    "Remind me at 3 pm to check the compass.",
    "Remind me at 9:30 to check the compass.",
    "Remind me on Friday at 9 to check the compass.",
    "Remind me at 25 to check the compass.",
    "Remind me at 9 to check the compass tomorrow.",
    "Remind me to check the compass in 20 minutes.",
])
def test_anything_else_is_refused(command):
    assert restricted_action_text(VETO + command) is None
    assert restricted_action_text(command.rstrip(".") + ", but don't search the web.") is None


@pytest.mark.parametrize("spoken", [
    "Don't search the web. Remind me at 9 to check the compass only on this Mac please.",
    "Don't search the web. Remind me to check the compass only on this Mac at 9.",
])
def test_device_only_reminder_creates_nothing_even_from_an_old_review(voice_channel, monkeypatch, spoken):  # noqa: F811
    settings, channel, _ = voice_channel
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    chat = AsyncMock()
    monkeypatch.setattr(telegram, "chat", chat)
    _transcriber(monkeypatch, spoken)
    service = get_reminder_service(settings)
    proactive = AsyncMock()
    monkeypatch.setattr(service, "_deliver", proactive)
    chat_id = str(ALLOWED)
    store = ApprovalsStore.open(settings.data_dir)
    scope = f"telegram-voice:{chat_id}:{chat_id}:0"

    async def exercise():
        assert await _turn(settings, channel)
        assert "I did not run it" in _reply(channel) and "confirm voice" not in _reply(channel)
        assert store.get_latest_pending(scope, chat_id) is None
        review = store.insert_pending(
            tool=TELEGRAM_VOICE_REVIEW_ACTION,
            args={"text": spoken, "metadata": {
                "voice_action_request": True, "voice_web_restricted": True, "voice_transcript_unchanged": True,
            }},
            description="Previously staged voice review", impact="outbound", chat_id=scope,
            user_id=chat_id, ttl_seconds=300,
        )
        await _turn(settings, channel, text=f"confirm voice {review}")
        assert "I did not run it" in _reply(channel)
        assert not service._cron.list_jobs() and not service.store.list_for_chat(chat_id)

    asyncio.run(exercise())
    proactive.assert_not_awaited()
    chat.assert_not_awaited()


@pytest.mark.parametrize("already_attached", [False, True])
def test_confirmed_reminder_is_delivered_once(voice_channel, monkeypatch, already_attached):  # noqa: F811
    settings, channel, _ = voice_channel
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    everything = AsyncMock()
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", everything)
    _transcriber(monkeypatch, "Don't search the web. Remind me at 9 to check the compass.")
    service = get_reminder_service(settings)
    attached = AsyncMock()
    if already_attached:
        service._deliver = attached

    async def exercise():
        await _turn(settings, channel)
        assert not service.store.list_for_chat(str(ALLOWED))
        await _turn(settings, channel, text=_confirmation(channel))
        assert "Reminder set" in _reply(channel)
        assert service._started
        (job,) = service._cron.list_jobs()
        channel.send.reset_mock()
        assert await service._cron.run_job(job.id, force=True)
        await service.stop()

    asyncio.run(exercise())
    if already_attached:
        attached.assert_awaited_once_with(str(ALLOWED), "Reminder: check the compass")
        channel.send.assert_not_awaited()
    else:
        channel.send.assert_awaited_once()
        assert channel.send.await_args.args[0].content == "Reminder: check the compass"
    # The wider start-up also runs services that may use the web.
    everything.assert_not_awaited()


def test_no_confirmation_when_the_timer_cannot_start(voice_channel, monkeypatch):  # noqa: F811
    settings, channel, _ = voice_channel
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    _transcriber(monkeypatch, "Don't search the web. Remind me at 9 to check the compass.")
    service = get_reminder_service(settings)
    monkeypatch.setattr(service, "start", AsyncMock(side_effect=OSError("synthetic")))

    async def exercise():
        await _turn(settings, channel)
        await _turn(settings, channel, text=_confirmation(channel))

    asyncio.run(exercise())
    assert "Reminder set" not in _reply(channel)
    assert not service.store.list_for_chat(str(ALLOWED))
