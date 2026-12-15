"""Hermetic tests for binding send approvals to Telegram delivery and approval IDs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.app import HearthSettings, chat
from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, ImpactTag, bind_approval_user_id
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.privacy import SEND_TRACE_REPLY, SEND_TRACE_USER_MESSAGE
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.registry import wrap_tool
from hearth_nb_dev.eval.send_fixture import mark_send_eval_confirm_delivered

CHAT_ID = "111"
OWNER_ID = "222"


@pytest.fixture(params=["legacy", "persisted"])
def send_setup(request, monkeypatch, tmp_path: Path):
    data_dir = tmp_path / "data"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data_dir))
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1" if request.param == "persisted" else "0")
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv("HEARTH_NB_VOICE_ENABLED", "1")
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
    tool = wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id=CHAT_ID, impact=ImpactTag.OUTBOUND)

    async def draft(body: str = "draft body", **kwargs):
        bind_approval_user_id(OWNER_ID)
        await tool.execute(recipient="penpal@example.com", channel="email", text=body, **kwargs)
        pending = gate.get_pending(CHAT_ID)
        assert pending is not None
        return pending

    recording_backend().reset()
    yield settings, gate, draft
    recording_backend().reset()


@pytest.fixture
def telegram_turn(send_setup, monkeypatch):
    settings, _, _ = send_setup
    token = "123456789:fake-token"
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(token=token, inline_keyboards=True, rich_messages=False),
        telegram.MessageBus(),
        settings,
    )
    sent: list[SimpleNamespace] = []

    async def send_message(*, chat_id, text, **kwargs):
        message = SimpleNamespace(chat_id=chat_id, message_id=100 + 10 * len(sent), text=text)
        sent.append(message)
        return message

    voice_file = SimpleNamespace(download_to_drive=AsyncMock())
    channel._app = SimpleNamespace(
        bot=SimpleNamespace(send_message=send_message, get_file=AsyncMock(return_value=voice_file))
    )
    channel._app_ready.set()
    monkeypatch.setattr(telegram, "chat", AsyncMock(return_value=""))
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(
        "hearth_nb.voice.telegram_voice.prepare_voice_turn",
        AsyncMock(return_value=("yes", {}, None)),
    )

    async def turn(
        message_id: int, text: str = "yes", *, reply_to=None, voice: bool = False, callback=None
    ):
        user = SimpleNamespace(id=int(OWNER_ID))
        if callback is not None:
            query = SimpleNamespace(
                data=callback, message=reply_to, answer=AsyncMock(), edit_message_reply_markup=AsyncMock()
            )
            await channel._on_callback_query(SimpleNamespace(callback_query=query, effective_user=user), None)
            return
        message = SimpleNamespace(
            message_id=message_id,
            chat_id=int(CHAT_ID),
            chat=SimpleNamespace(type="private"),
            from_user=user,
            reply_to_message=reply_to,
            text=None if voice else text,
            voice=SimpleNamespace(duration=1, file_id="voice") if voice else None,
        )
        await telegram.accept_telegram_update(
            channel, SimpleNamespace(message=message, effective_user=user)
        )
        assert await telegram.dispatch_inbound_once(channel, settings, token)

    return turn, sent


@pytest.mark.parametrize("voice", [False, True], ids=["text", "voice"])
def test_reply_to_superseded_prompt_reshows_and_reply_to_reshow_sends(send_setup, telegram_turn, voice):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        await draft()
        await turn(1, "show draft")
        old = await draft()
        await turn(101, "show draft")
        old_prompt = sent[-1]
        current = await draft()
        await turn(111, "show draft")
        assert old.action_id != current.action_id
        assert old.payload["confirm_prompt"] == current.payload["confirm_prompt"]

        await turn(121, reply_to=old_prompt, voice=voice)
        assert not recording_backend().attempts
        assert gate.get_pending(CHAT_ID).action_id == current.action_id
        reshown = sent[-1]
        assert current.payload["confirm_prompt"] in reshown.text
        assert reshown.message_id != old_prompt.message_id

        await turn(131, reply_to=reshown)
        assert len(recording_backend().attempts) == 1
        await turn(141, reply_to=reshown)
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


@pytest.mark.parametrize("send_setup", ["persisted"], indirect=True)
def test_reply_to_prompt_reshown_after_stale_callback_sends(send_setup, telegram_turn, monkeypatch):
    _, _, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        old = await draft()
        await turn(1, "show draft")
        old_prompt = sent[-1]
        current = await draft("replacement draft")
        await turn(101, "show draft")
        await turn(111, reply_to=old_prompt, callback=f"yes:{old.action_id}")
        assert not recording_backend().attempts
        assert current.payload["confirm_prompt"] in sent[-1].text
        await turn(121, reply_to=sent[-1])
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


@pytest.mark.parametrize("reply", [False, True], ids=["bare", "reply"])
def test_yes_after_prompt_delivery_sends_once(send_setup, telegram_turn, reply):
    _, _, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        await draft()
        await turn(1, "show draft")
        target = sent[-1] if reply else None
        await turn(101, reply_to=target)
        assert len(recording_backend().attempts) == 1
        await turn(111, reply_to=target)
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


def test_queued_bare_yes_predating_delivery_reshows(send_setup, telegram_turn):
    _, _, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        await turn(1, "show draft")
        await turn(99)
        assert len(sent) == 2
        assert pending.payload["confirm_prompt"] in sent[-1].text
        assert not recording_backend().attempts
        await turn(111)
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


def test_send_tool_cannot_supply_telegram_delivery_ids(send_setup, telegram_turn):
    _, _, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft(
            send_confirm_message_ids=[10],
            send_confirm_delivered_message_id=10,
        )
        await turn(11, "show draft")
        await turn(101, reply_to=SimpleNamespace(message_id=10))
        assert pending.payload["confirm_prompt"] in sent[-1].text
        assert not recording_backend().attempts

    asyncio.run(run())


@pytest.mark.parametrize("answer", ["yes?", "ok?", "confirm?"])
def test_tentative_yes_is_rejected_by_send_gate(send_setup, answer):
    _, gate, draft = send_setup
    pending = asyncio.run(draft())
    assert gate.mark_confirm_delivered(pending.action_id, chat_id=CHAT_ID, user_id=OWNER_ID)
    gate.handle_user_reply(CHAT_ID, answer, user_id=OWNER_ID)
    assert gate.get_pending(CHAT_ID).action_id == pending.action_id
    assert not recording_backend().attempts


def test_eval_requires_the_delivered_prompt(send_setup):
    _, gate, draft = send_setup
    pending = asyncio.run(draft())
    for reply in ("", "I need your approval before I do this."):
        mark_send_eval_confirm_delivered(gate, CHAT_ID, reply)
        assert not gate.get_pending(CHAT_ID).confirm_shown
    mark_send_eval_confirm_delivered(gate, CHAT_ID, pending.payload["confirm_prompt"])
    assert gate.get_pending(CHAT_ID).confirm_shown


@pytest.mark.parametrize("send_setup", ["persisted"], indirect=True)
def test_checked_approval_cannot_claim_replacement(send_setup, monkeypatch):
    _, gate, draft = send_setup
    pending = asyncio.run(draft())
    assert gate.mark_confirm_delivered(pending.action_id, chat_id=CHAT_ID, user_id=OWNER_ID)
    check_delivery = gate._confirm_delivery_block_reply

    def replace_after_check(*args, **kwargs):
        blocked = check_delivery(*args, **kwargs)
        gate.request(
            CHAT_ID,
            action_type=pending.action_type,
            impact=pending.impact,
            summary="Replacement",
            payload={"recipient": "penpal@example.com", "channel": "email", "text": "replacement"},
            user_id=OWNER_ID,
        )
        return blocked

    monkeypatch.setattr(gate, "_confirm_delivery_block_reply", replace_after_check)
    gate.handle_user_reply(CHAT_ID, "yes", user_id=OWNER_ID)
    replacement = gate.get_pending(CHAT_ID)
    assert replacement is not None and replacement.action_id != pending.action_id
    assert not recording_backend().attempts


@pytest.mark.parametrize("decision", ["yes", "no"])
def test_bound_send_confirmation_redacts_history(send_setup, decision):
    settings, gate, draft = send_setup
    pending = asyncio.run(draft("body that must stay out of history"))
    answer = f"{decision}:{pending.action_id}"
    reply = asyncio.run(chat(answer, settings=settings, approval_gate=gate, chat_id=CHAT_ID, user_id=OWNER_ID))
    assert reply
    if decision == "yes":
        assert pending.payload["text"] in reply
    history = str(ThreadHistory(settings.data_dir / "nb", CHAT_ID, 4096).messages(4096))
    assert answer not in history
    assert pending.payload["text"] not in history
    assert "penpal@example.com" not in history
    assert SEND_TRACE_USER_MESSAGE in history
    assert SEND_TRACE_REPLY in history
    assert not recording_backend().attempts
