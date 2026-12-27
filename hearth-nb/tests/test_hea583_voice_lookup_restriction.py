"""HEA-583 regressions with synthetic Telegram updates."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import pytest

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import TELEGRAM_VOICE_REVIEW_ACTION, ApprovalsStore
from hearth_nb.channels import telegram
from hearth_nb.lists.runtime import get_lists_store
from hearth_nb.reminders.runtime import Reminder, get_reminder_service, reset_reminder_service_for_tests
from test_hea530_telegram_voice_notes import (
    ALLOWED, SYNTHETIC_VOICE, _confirmation, _reply, _transcriber, _turn, voice_channel,
)


@pytest.fixture(autouse=True)
def isolate_reminders():
    reset_reminder_service_for_tests()
    yield
    reset_reminder_service_for_tests()


def test_restricted_reminder_is_staged_for_its_sender_and_runs_once(voice_channel, monkeypatch):
    settings, channel, downloaded = voice_channel
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    delivery = AsyncMock()
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", delivery)
    chat = AsyncMock()
    search = AsyncMock()
    monkeypatch.setattr(telegram, "chat", chat)
    monkeypatch.setattr("hearth_nb.tools.web.SearchWebTool.execute", search)
    spoken = "Don’t search the web. Remind me at 9 to check the compass."
    _transcriber(monkeypatch, spoken)
    service = get_reminder_service(settings)
    proactive = AsyncMock()
    monkeypatch.setattr(service, "_deliver", proactive)
    store = ApprovalsStore.open(settings.data_dir)
    scope = f"telegram-voice:{ALLOWED}:{ALLOWED}:20"
    chat_id = str(ALLOWED)

    async def exercise():
        assert await _turn(settings, channel, message_thread_id=20)
        confirmation = _confirmation(channel)
        assert spoken.replace("’", "'") in _reply(channel) and "run this request locally" in _reply(channel)
        assert downloaded and all(not path.parent.exists() for path in downloaded)
        pending = store.get_latest_pending(scope, chat_id)
        assert pending is not None and pending.args["text"] == spoken
        assert not service.store.list_for_chat(chat_id)

        await _turn(settings, channel, text=confirmation, sender=22, message_thread_id=20)
        await _turn(settings, channel, text=confirmation, message_thread_id=21)
        gate = telegram.approval_gate_for(settings)
        gate.request(chat_id, action_type="cancel_reminder", impact=ImpactTag.DESTRUCTIVE,
                     summary="Cancel a synthetic reminder", user_id=chat_id)
        await _turn(settings, channel, text=confirmation, message_thread_id=20)
        assert "Finish the pending action approval" in _reply(channel)
        assert not service.store.list_for_chat(chat_id)
        assert store.get_latest_pending(scope, chat_id) == pending
        gate.handle_user_reply(chat_id, "no", user_id=chat_id)
        assert not gate.has_pending(chat_id)

        await _turn(settings, channel, text=confirmation, message_thread_id=20)
        assert "Reminder set" in _reply(channel)
        await _turn(settings, channel, text=confirmation, message_thread_id=20)
        assert [row.text for row in service.store.list_for_chat(chat_id)] == ["check the compass"]

        _transcriber(monkeypatch, "Cancel my reminder about check the compass without searching the web.")
        await _turn(settings, channel, message_thread_id=20)
        assert gate.get_pending(chat_id) is None
        await _turn(settings, channel, text=_confirmation(channel), message_thread_id=20)
        downstream = gate.get_pending(chat_id)
        assert downstream is not None and downstream.action_type == "cancel_reminder"
        assert [row.text for row in service.store.list_for_chat(chat_id)] == ["check the compass"]
        (job,) = service._cron.list_jobs()
        assert await service._cron.run_job(job.id, force=True)
        proactive.assert_awaited_once_with(chat_id, "Reminder: check the compass")

    asyncio.run(exercise())
    chat.assert_not_awaited()
    search.assert_not_awaited()
    delivery.assert_not_awaited()


@pytest.mark.parametrize("spoken", [
    "Keep everything local. Remind me at 9 to check the compass.",
    "Remind me at 9 to check the compass, but stay local.",
    "Don't search the web. Remind me at 9 to check the compass offline only.",
    "Keep everything local. Add batteries due tomorrow to my camping list.",
])
def test_device_local_voice_review_cannot_schedule_a_telegram_due_job(voice_channel, monkeypatch, spoken):
    settings, channel, _ = voice_channel
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_LIST_DEADLINES_ENABLED", "1")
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
        receipt = _reply(channel)
        pending = store.get_latest_pending(scope, chat_id)
        # Exercise confirmation even if a review was already staged before the fix.
        review_id = pending.id if pending else store.insert_pending(
            tool=TELEGRAM_VOICE_REVIEW_ACTION,
            args={"text": spoken, "metadata": {
                "voice_action_request": True, "voice_web_restricted": True, "voice_transcript_unchanged": True,
            }},
            description="Previously staged voice review", impact="outbound", chat_id=scope,
            user_id=chat_id, ttl_seconds=300,
        )
        await _turn(settings, channel, text=f"confirm voice {review_id}")
        jobs = service._cron.list_jobs()
        for job in jobs:
            await service._cron.run_job(job.id, force=True)
        proactive.assert_not_awaited()
        assert not jobs and not service.store.list_for_chat(chat_id)
        assert "kept this voice request local" in receipt and "confirm voice" not in receipt
        assert "kept this voice request local" in _reply(channel)

    asyncio.run(exercise())
    chat.assert_not_awaited()


def test_restricted_list_update_waits_for_voice_confirmation(voice_channel, monkeypatch):
    settings, channel, _ = voice_channel
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    chat = AsyncMock()
    monkeypatch.setattr(telegram, "chat", chat)
    _transcriber(monkeypatch, "Add batteries to my camping list, but don't search the web.")
    store = get_lists_store()

    async def exercise():
        await _turn(settings, channel)
        assert store.items_for_list(chat_id=str(ALLOWED), list_name="camping")[0] == []
        await _turn(settings, channel, text=_confirmation(channel))
        assert store.items_for_list(chat_id=str(ALLOWED), list_name="camping")[0] == ["batteries"]

    asyncio.run(exercise())
    chat.assert_not_awaited()


@pytest.mark.parametrize(("spoken", "request_text", "result"), [
    ("Keep everything local. Show my camping list.", "Show my camping list.", "synthetic trail lantern"),
    ("Keep everything local. Show my reminders.", "Show my reminders.", "synthetic compass repair"),
    ("Show my camping list, but stay local.", "Show my camping list.", "synthetic trail lantern"),
    ("Don't search the web. Show my reminders offline only.", "Show my reminders.", "synthetic compass repair"),
    ("Don't search the web. Show my reminders only on this Mac.", "Show my reminders.", "synthetic compass repair"),
    ("Show my reminders only on this Mac, but don't search the web.", "Show my reminders.", "synthetic compass repair"),
    ("Don't search the web. List my reminders on this Mac.", "Show my reminders.", "synthetic compass repair"),
    ("Don't search the web. Remind me at 9 to check the compass only on this Mac.", "Show my reminders.", "synthetic compass repair"),
])
def test_device_local_voice_cannot_disclose_stored_data(voice_channel, monkeypatch, spoken, request_text, result):
    settings, channel, _ = voice_channel
    monkeypatch.setenv("HEARTH_DATA_DIR", str(settings.data_dir))
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_REMINDERS_ENABLED", "1")
    chat = AsyncMock()
    search = AsyncMock()
    monkeypatch.setattr(telegram, "chat", chat)
    monkeypatch.setattr("hearth_nb.tools.web.SearchWebTool.execute", search)
    chat_id = str(ALLOWED)
    list_item = "synthetic trail lantern"
    reminder_text = "synthetic compass repair"
    get_lists_store().add_items(chat_id=chat_id, list_name="camping", items=[list_item])
    get_reminder_service(settings).store.upsert(Reminder(
        id="synthetic-reminder", source_message_id="synthetic-reminder-source", chat_id=chat_id,
        text=reminder_text, due_at_utc="2099-01-01T10:00:00+00:00", tz="UTC",
        status="pending", created_at="2026-01-01T10:00:00+00:00",
    ))
    store = ApprovalsStore.open(settings.data_dir)
    scope = f"telegram-voice:{chat_id}:{chat_id}:0"

    async def exercise():
        _transcriber(monkeypatch, spoken)
        assert await _turn(settings, channel)
        receipt = _reply(channel)
        pending = store.get_latest_pending(scope, chat_id)
        # Confirm a previously staged row even when new staging correctly refuses.
        review_id = pending.id if pending else store.insert_pending(
            tool=TELEGRAM_VOICE_REVIEW_ACTION,
            args={"text": spoken, "metadata": {
                "voice_action_request": True, "voice_web_restricted": True, "voice_transcript_unchanged": True,
            }},
            description="Previously staged voice review", impact="outbound", chat_id=scope, user_id=chat_id,
            ttl_seconds=300,
        )
        await _turn(settings, channel, text=f"confirm voice {review_id}")
        for call in channel.send.await_args_list:
            assert list_item not in call.args[0].content
            assert reminder_text not in call.args[0].content
        assert pending is None
        assert "kept this voice request local" in receipt and "confirm voice" not in receipt
        assert "kept this voice request local" in _reply(channel)

        _transcriber(monkeypatch, f"Don't search the web. {request_text}")
        assert await _turn(settings, channel)
        await _turn(settings, channel, text=_confirmation(channel))
        assert result in _reply(channel)

    asyncio.run(exercise())
    chat.assert_not_awaited()
    search.assert_not_awaited()


@pytest.mark.parametrize("spoken", [
    "Search the web for aurora forecasts but do not search the web.",
    "Do not search the web. Send the forecast to Sam.",
    "Do not search the web. Remind me at 9 to check the compass. Only if I approve the plan.",
])
def test_lookup_restriction_without_one_supported_action_stays_closed(voice_channel, monkeypatch, spoken):
    settings, channel, _ = voice_channel
    _transcriber(monkeypatch, spoken)
    chat = AsyncMock()
    search = AsyncMock()
    monkeypatch.setattr(telegram, "chat", chat)
    monkeypatch.setattr("hearth_nb.tools.web.SearchWebTool.execute", search)

    assert asyncio.run(_turn(settings, channel))
    assert "kept this voice request local" in _reply(channel)
    assert "confirm voice" not in _reply(channel)
    chat.assert_not_awaited()
    search.assert_not_awaited()
