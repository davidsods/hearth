"""HEA-351: Telegram calendar confirms record their delivered message IDs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from nanobot.channels.telegram import runtime as telegram_runtime

from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, ImpactTag, bind_approval_user_id
from hearth_nb.calendar_write import (
    FakeCalendarWriteBackend,
    execute_create_event,
    set_calendar_write_backend_for_tests,
    validate_create_request,
)
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.app import HearthSettings
from hearth_nb.tools.calendar_write import CreateEventTool, UpdateEventTool
from hearth_nb.tools.gated import ApprovalGatedTool
from test_hea53_send_binding import CHAT_ID, OWNER_ID, telegram_turn  # noqa: F401

EVENT_ARGS = {"title": "Synthetic HEA-351 planning", "start": "2026-12-16T16:00:00Z"}


@pytest.fixture(params=["legacy", "persisted"])
def send_setup(request, monkeypatch, tmp_path: Path):
    """Calendar stand-in for the HEA-53 fixture so `telegram_turn` drives real delivery."""
    data_dir = tmp_path / "data"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data_dir))
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1" if request.param == "persisted" else "0")
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_CALENDAR_WRITE_ENABLED", "1")
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:1/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=data_dir,
        telegram_allowed_chat_ids=(int(CHAT_ID),),
        thread_history_enabled=True,
        tracing_enabled=False,
    )
    gate = approval_gate_for(settings)
    backend = FakeCalendarWriteBackend()
    set_calendar_write_backend_for_tests(backend)
    async def request_event(tool_name: str = "create_event"):
        bind_approval_user_id(OWNER_ID)
        if tool_name == "update_event":
            execute_create_event(validate_create_request(**EVENT_ARGS))
            inner, args = UpdateEventTool(), {"event_id": next(iter(backend.events)), "start": "2026-12-16T18:00:00Z"}
        else:
            inner, args = CreateEventTool(), EVENT_ARGS
        await ApprovalGatedTool(inner, gate=gate, chat_id=CHAT_ID, impact=ImpactTag.OUTBOUND).execute(**args)
        pending = gate.get_pending(CHAT_ID)
        assert pending is not None and pending.action_type == tool_name
        return pending

    try:
        yield settings, gate, (request_event, backend)
    finally:
        set_calendar_write_backend_for_tests(None)


async def _show_confirm(send_setup, telegram_turn, tool_name="create_event", model_reply="I can schedule that."):
    _, gate, (request_event, backend) = send_setup
    turn, sent = telegram_turn
    created = []

    async def model_turn(*args, **kwargs):
        created.append(await request_event(tool_name))
        return model_reply

    telegram.chat.side_effect = model_turn
    await turn(1, "Schedule planning Wednesday 8am")
    telegram.chat.side_effect = None
    (pending,) = created
    prompt = next(chunk for chunk in reversed(sent) if pending.payload["confirm_prompt"] in chunk.text)
    return gate, backend, turn, sent, prompt, gate.get_pending(CHAT_ID)


def test_calendar_confirm_records_message_id_and_reply_yes_writes(send_setup, telegram_turn):
    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn)
        assert pending.payload["send_confirm_message_ids"] == [prompt.message_id]
        assert not backend.events
        await turn(101, reply_to=prompt)
        assert len(backend.events) == 1
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_calendar_bound_reply_yes_writes(send_setup, telegram_turn):
    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn)
        await turn(101, f"yes:{pending.action_id}", reply_to=prompt)
        assert len(backend.events) == 1

    asyncio.run(run())


@pytest.mark.parametrize("text", ["yes", "bound"])
def test_calendar_wrong_thread_yes_fails_closed(send_setup, telegram_turn, text):
    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn)
        other = SimpleNamespace(message_id=prompt.message_id + 5, chat_id=int(CHAT_ID), text="unrelated")
        reply = f"yes:{pending.action_id}" if text == "bound" else "yes"
        await turn(101, reply, reply_to=other)
        assert not backend.events
        assert "yes:" in sent[-1].text or "changed" in sent[-1].text.lower()
        assert gate.get_pending(CHAT_ID) is not None

    asyncio.run(run())


def test_calendar_other_sender_yes_fails_closed(send_setup, telegram_turn):
    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn)
        await turn(101, reply_to=prompt, from_id=str(int(OWNER_ID) + 1))
        assert not backend.events

    asyncio.run(run())


def test_reply_to_original_prompt_after_reshow_writes(send_setup, telegram_turn):
    """Fails on main: the reshow's keyboard ID replaced the only recorded confirm ID."""
    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn)
        await turn(50, "show it")
        reshow = sent[-1]
        assert reshow.message_id != prompt.message_id
        current = gate.get_pending(CHAT_ID).payload
        assert current["send_confirm_message_ids"] == [prompt.message_id]
        assert current["confirm_message_id"] == str(reshow.message_id)
        await turn(101, reply_to=prompt)
        assert len(backend.events) == 1

    asyncio.run(run())


def test_keyboards_off_reply_yes_writes(send_setup, telegram_turn, monkeypatch):
    """Fails on main: with no keyboard, nothing recorded the confirm's message ID."""
    monkeypatch.setattr(telegram.HearthTelegramChannel, "_build_keyboard", lambda self, buttons: None)

    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn)
        assert prompt.reply_markup is None
        assert pending.payload["send_confirm_message_ids"] == [prompt.message_id]
        assert not pending.payload.get("confirm_message_id")
        await turn(101, reply_to=prompt)
        assert len(backend.events) == 1

    asyncio.run(run())


def test_reply_to_superseded_calendar_prompt_fails_closed(send_setup, telegram_turn):
    async def run():
        gate, backend, turn, sent, old_prompt, old = await _show_confirm(send_setup, telegram_turn)
        gate.handle_user_reply(CHAT_ID, "no", user_id=OWNER_ID)
        assert gate.get_pending(CHAT_ID) is None
        _, _, _, _, new_prompt, new = await _show_confirm(send_setup, telegram_turn)
        assert new.action_id != old.action_id
        assert old_prompt.message_id not in new.payload["send_confirm_message_ids"]
        await turn(201, reply_to=old_prompt)
        assert not backend.events
        assert gate.get_pending(CHAT_ID).action_id == new.action_id

    asyncio.run(run())





def test_update_event_reply_yes_writes(send_setup, telegram_turn):
    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn, "update_event")
        assert pending.payload["send_confirm_message_ids"] == [prompt.message_id]
        (event,) = backend.events.values()
        before = repr(event)
        await turn(101, reply_to=prompt)
        assert gate.get_pending(CHAT_ID) is None
        assert repr(next(iter(backend.events.values()))) != before

    asyncio.run(run())


def test_model_text_chunks_are_not_confirm_targets(send_setup, telegram_turn):
    """Only the chunk holding the full prompt is recorded; the keyboard chunk keeps its HEA-342 confirm_message_id."""
    body = "x" * (2 * telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN + 100)

    async def run():
        gate, backend, turn, sent, prompt, pending = await _show_confirm(send_setup, telegram_turn, model_reply=body)
        middle, trailing = sent[-2:]
        assert prompt not in (middle, trailing) and middle.reply_markup is None
        assert trailing.reply_markup is not None and "Reply **yes" not in trailing.text
        assert pending.payload["send_confirm_message_ids"] == [prompt.message_id]
        await turn(201, reply_to=middle)
        assert not backend.events
        await turn(211, reply_to=prompt)
        assert len(backend.events) == 1

    asyncio.run(run())
