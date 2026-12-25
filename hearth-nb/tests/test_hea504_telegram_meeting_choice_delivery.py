"""Numbered meeting choices bind to successful, synthetic Telegram sends."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.app import HearthSettings
from hearth_nb.channels import telegram
from hearth_nb.meeting_prep import FLAG
from hearth_nb.turn.handlers.meeting_prep import CHOICE_DELIVERY_FLAG
from hearth_nb.turn.protocol import HandlerResult
from hearth_nb_dev.eval.calendar_fixture import apply_calendar_eval_fixture, clear_calendar_eval_fixture


CHAT_ID = 501
USER_ID = 601
PREP = "Prep me for my 2pm"
FALLBACK = "Synthetic fallback."
SELECTED = "Meeting prep: 'Roadmap review'"


@pytest.fixture
def delivery(tmp_path, monkeypatch):
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(CHOICE_DELIVERY_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_GOOGLE_CONNECT_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_PROGRESS_ENABLED", "0")
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "remember_token_for_traces", lambda *_: None)

    async def fallback(self, ctx):
        return HandlerResult(reply=FALLBACK)

    monkeypatch.setattr("hearth_nb.turn.handlers.agent_loop.AgentLoopHandler.handle", fallback)
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:1/v1", ollama_model="synthetic", ollama_num_ctx=4096,
        ollama_api_key="", ollama_keep_alive="0", ollama_preload_on_startup=False,
        ollama_reasoning_effort=None, data_dir=tmp_path, tracing_enabled=False,
        intent_router_mode="deterministic", thread_history_enabled=False,
        telegram_allowed_chat_ids=(CHAT_ID,),
    )
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(rich_messages=False), telegram.MessageBus(), settings,
    )
    send_message = AsyncMock()
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()

    async def turn(text, message_id, reply_to=None, user_id=USER_ID, reply_chat=CHAT_ID):
        chat = SimpleNamespace(id=CHAT_ID, type="group")
        target = SimpleNamespace(chat_id=reply_chat, message_id=reply_to) if reply_to is not None else None
        message = SimpleNamespace(
            chat=chat, chat_id=chat.id, message_id=message_id, text=text, reply_to_message=target,
        )
        user = SimpleNamespace(id=user_id, is_bot=False, first_name="Synthetic")
        await telegram.accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=user))
        before = send_message.await_count
        assert await telegram.dispatch_inbound_once(channel, settings, "")
        return [call.kwargs["text"] for call in send_message.await_args_list[before:]]

    _calendar()
    yield turn, send_message
    clear_calendar_eval_fixture()


def _calendar(*, split=False):
    events = [{"title": title, "day_offset": 0, "hour": 14} for title in ("Design review", "Roadmap review")]
    if split:
        half_limit = telegram.telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN // 2
        for event, room in zip(events, ("A", "B")):
            event["location"] = room * half_limit
    assert apply_calendar_eval_fixture({"calendar_eval_events": events})


def _receipt(message_id):
    return SimpleNamespace(message_id=message_id)


@pytest.mark.parametrize(("source_id", "target_id"), [(420, 310), (311, None)])
def test_selects_using_the_actual_nonsequential_send_id(delivery, source_id, target_id):
    turn, send_message = delivery
    send_message.side_effect = [_receipt(310), _receipt(source_id + 1)]

    async def run():
        prompt, = await turn(PREP, 100)
        assert "1. Design review" in prompt and "2. Roadmap review" in prompt
        reply, = await turn("2", source_id, target_id)
        assert SELECTED in reply

    asyncio.run(run())


def test_wrong_chat_sender_and_predicted_id_do_not_resolve_the_list(delivery):
    turn, send_message = delivery
    send_message.side_effect = [_receipt(mid) for mid in (310, 312, 314, 316, 318)]

    async def run():
        await turn(PREP, 100)
        assert await turn("2", 311, 101) == [FALLBACK]
        assert await turn("2", 313, 310, user_id=602) == [FALLBACK]
        assert await turn("2", 315, 310, reply_chat=502) == [FALLBACK]
        assert SELECTED in (await turn("2", 317, 310))[0]

    asyncio.run(run())


@pytest.mark.parametrize("target_id", [310, 350])
def test_each_delivered_chunk_can_identify_a_split_list(delivery, target_id):
    turn, send_message = delivery
    _calendar(split=True)
    send_message.side_effect = [_receipt(mid) for mid in (310, 350, 421)]

    async def run():
        first, last = await turn(PREP, 100)
        assert "1. Design review" in first and "2. Roadmap review" in last
        assert SELECTED in (await turn("2", 420, target_id))[0]

    asyncio.run(run())


@pytest.mark.parametrize("last_receipt", [_receipt(0), RuntimeError("Synthetic send failure")])
def test_incomplete_delivery_does_not_activate_a_choice(delivery, last_receipt):
    turn, send_message = delivery
    _calendar(split=True)
    send_message.side_effect = [_receipt(310), last_receipt, _receipt(421)]

    async def run():
        assert len(await turn(PREP, 100)) == 2
        assert await turn("2", 420, 310) == [FALLBACK]

    asyncio.run(run())


def test_reprompt_binds_to_its_own_delivery(delivery):
    turn, send_message = delivery
    send_message.side_effect = [_receipt(mid) for mid in (310, 350, 401, 421)]

    async def run():
        await turn(PREP, 100)
        assert "Please pick a number from 1 to 2" in (await turn("3", 330, 310))[0]
        assert await turn("2", 400, 310) == [FALLBACK]
        assert SELECTED in (await turn("2", 420, 350))[0]

    asyncio.run(run())


def test_delayed_send_does_not_rebind_a_newer_list(delivery):
    turn, send_message = delivery

    async def run():
        sending_older = asyncio.Event()
        release_older = asyncio.Event()

        async def send(*, text, **_kwargs):
            if "1. Design review" in text:
                sending_older.set()
                await release_older.wait()
                return _receipt(350)
            return _receipt(310)

        send_message.side_effect = send
        older = asyncio.create_task(turn(PREP, 100))
        try:
            await asyncio.wait_for(sending_older.wait(), timeout=3)
            assert apply_calendar_eval_fixture({"calendar_eval_events": [
                {"title": title, "day_offset": 0, "hour": 14}
                for title in ("Launch review", "Staffing review")
            ]})
            assert "2. Staffing review" in (await turn(PREP, 200))[0]
        finally:
            release_older.set()
            await older

        send_message.side_effect = [_receipt(401), _receipt(421)]
        assert await turn("2", 400, 350) == [FALLBACK]
        assert "Meeting prep: 'Staffing review'" in (await turn("2", 420, 310))[0]

    asyncio.run(run())


def test_default_off_preserves_legacy_telegram_choice_delivery(delivery, monkeypatch):
    turn, send_message = delivery
    monkeypatch.delenv(CHOICE_DELIVERY_FLAG)
    send_message.side_effect = [_receipt(mid) for mid in (101, 103)]

    async def run():
        assert "Reply with its number." in (await turn(PREP, 100))[0]
        assert SELECTED in (await turn("2", 102))[0]

    asyncio.run(run())
