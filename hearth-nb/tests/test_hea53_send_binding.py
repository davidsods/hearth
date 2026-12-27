"""Hermetic tests for binding send approvals to Telegram delivery and approval IDs."""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.app import HearthSettings, chat
from hearth_nb.approvals import (
    PERSISTED_APPROVALS_FLAG,
    ApprovalGate,
    ApprovalReshow,
    ImpactTag,
    PendingApprovalStore,
    bind_approval_user_id,
    uses_bound_approval_id,
)
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.privacy import SEND_TRACE_REPLY, SEND_TRACE_USER_MESSAGE
from hearth_nb.thread_history import ThreadHistory
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.registry import wrap_tool
from hearth_nb.voice.transcribe import TranscriptionResult
from hearth_nb_dev.eval.send_fixture import mark_send_eval_confirm_delivered

CHAT_ID = "111"
OWNER_ID = "222"


@pytest.fixture(params=["legacy", "persisted"])
def send_setup(request, monkeypatch, tmp_path: Path):
    data_dir = tmp_path / "data"
    mode = request.param.removeprefix("memory-")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(data_dir))
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1" if mode == "persisted" else "0")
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
    if request.param.startswith("memory-"):
        (data_dir / "nb").mkdir(parents=True)
        gate = ApprovalGate(PendingApprovalStore())
        monkeypatch.setattr(telegram, "approval_gate_for", lambda _settings: gate)
    else:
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
    settings, gate, _ = send_setup
    token = "123456789:fake-token"
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(token=token, inline_keyboards=True, rich_messages=False),
        telegram.MessageBus(),
        settings,
    )
    sent: list[SimpleNamespace] = []

    async def send_message(*, chat_id, text, **kwargs):
        message = SimpleNamespace(
            chat_id=chat_id,
            message_id=100 + 10 * len(sent),
            text=text,
            reply_markup=kwargs.get("reply_markup"),
        )
        sent.append(message)
        return message

    voice_file = SimpleNamespace(download_to_drive=AsyncMock())
    channel._app = SimpleNamespace(
        bot=SimpleNamespace(send_message=send_message, get_file=AsyncMock(return_value=voice_file))
    )
    channel._app_ready.set()
    def mock_chat_reply(text, **_kwargs):
        reply = mock_chat.return_value
        if text == "show draft":
            pending = gate.get_pending(CHAT_ID)
            if pending is not None and pending.action_type == "send_outbound_message":
                return ApprovalReshow(reply or pending.payload["confirm_prompt"], pending.action_id)
        return reply

    mock_chat = AsyncMock(return_value="", side_effect=mock_chat_reply)
    monkeypatch.setattr(telegram, "chat", mock_chat)
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    transcribe_file = AsyncMock()
    monkeypatch.setattr(
        "hearth_nb.voice.telegram_voice.resolve_voice_transcriber",
        lambda: SimpleNamespace(transcribe_file=transcribe_file),
    )

    async def turn(
        message_id: int,
        text: str = "yes",
        *,
        reply_to=None,
        voice: bool = False,
        confidence: float | None = 0.95,
        chat_type: str = "private",
        callback=None,
        on_answer=None,
        from_id: str = OWNER_ID,
        **reply_context,
    ):
        user = SimpleNamespace(id=int(from_id))
        if callback is not None:
            query = SimpleNamespace(
                data=callback,
                message=reply_to,
                answer=AsyncMock(side_effect=on_answer),
                edit_message_reply_markup=AsyncMock(),
            )
            await channel._on_callback_query(SimpleNamespace(callback_query=query, effective_user=user), None)
            if not telegram.nb_confirm_buttons_enabled():
                assert await telegram.dispatch_inbound_once(channel, settings, token)
            return
        transcribe_file.return_value = TranscriptionResult(text, confidence)
        message = SimpleNamespace(
            message_id=message_id,
            chat_id=int(CHAT_ID),
            chat=SimpleNamespace(type=chat_type),
            from_user=user,
            reply_to_message=reply_to,
            text=None if voice else text,
            voice=SimpleNamespace(duration=1, file_id="voice") if voice else None,
            **reply_context,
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


@pytest.mark.parametrize("voice", [False, True], ids=["text", "voice"])
@pytest.mark.parametrize("unknown_target", ["external_reply", "quote", "other_chat"])
def test_yes_to_unknown_reply_target_reshows(send_setup, telegram_turn, voice, unknown_target):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        await turn(1, "show draft")
        target = sent[-1]
        if unknown_target == "other_chat":
            context = {"reply_to": SimpleNamespace(chat_id=999, message_id=target.message_id)}
        else:
            context = {unknown_target: SimpleNamespace()}

        await turn(101, voice=voice, **context)

        assert not recording_backend().attempts
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        assert len(sent) == 2
        assert pending.payload["confirm_prompt"] in sent[-1].text

    asyncio.run(run())


@pytest.mark.parametrize("chat_type", ["private", "group"])
@pytest.mark.parametrize("answer", ["yes", "no", "yes:{id}", "no:{id}"])
@pytest.mark.parametrize("confidence", [0.1, None], ids=["low", "unscored"])
@pytest.mark.parametrize("send_setup", ["memory-legacy", "memory-persisted"], indirect=True)
def test_low_confidence_voice_confirmation_reshows(
    send_setup, telegram_turn, monkeypatch, chat_type, answer, confidence
):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft", chat_type=chat_type)
        prompt = sent[-1]
        handle_reply = Mock(wraps=gate.handle_user_reply)
        monkeypatch.setattr(gate, "handle_user_reply", handle_reply)

        await turn(
            101, answer.format(id=pending.action_id), voice=True, confidence=confidence,
            reply_to=prompt if ":" in answer else None, chat_type=chat_type,
        )
        handle_reply.assert_not_called()
        executor.assert_not_called()
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        assert len(sent) == 2
        assert sent[-1].text == prompt.text

        await turn(111, voice=True, reply_to=sent[-1], chat_type=chat_type)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_low_confidence_voice_confirmation_stays_out_of_chat(telegram_turn):
    turn, sent = telegram_turn

    asyncio.run(turn(1, voice=True, confidence=0.1))

    telegram.chat.assert_not_awaited()
    assert "misheard" in sent[-1].text


def test_split_reply_binds_only_prompt_chunk(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        pending = await draft()
        prompt = pending.payload["confirm_prompt"]
        follow_up = "Channel: email"
        monkeypatch.setattr(
            "nanobot.channels.telegram.runtime.TELEGRAM_MAX_MESSAGE_LEN", len(prompt) + 1
        )
        telegram.chat.return_value = f"{prompt}\n\n{follow_up}"
        await turn(1, "show draft")
        prompt_chunk, follow_up_chunk = sent
        assert prompt_chunk.text == prompt
        assert prompt_chunk.reply_markup is not None
        assert follow_up_chunk.text == follow_up
        assert follow_up_chunk.reply_markup is None
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["send_confirm_message_ids"] == [prompt_chunk.message_id]
        assert payload["send_confirm_delivered_message_id"] == prompt_chunk.message_id
        if uses_bound_approval_id(pending.action_type):
            assert payload["confirm_message_id"] == str(prompt_chunk.message_id)

        await turn(111, reply_to=follow_up_chunk)
        assert not recording_backend().attempts
        assert sent[-1].text == prompt
        await turn(121, reply_to=prompt_chunk)
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


@pytest.mark.parametrize("target_index", [None, 0, 1, 2], ids=["bare", "first", "middle", "last"])
@pytest.mark.parametrize("fenced", [False, True], ids=["plain", "fenced"])
def test_long_send_prompt_binds_only_final_chunk(send_setup, telegram_turn, target_index, fenced):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        # The closing fence lands exactly at the split in the fenced body.
        body = "```\n" + "x" * 3992 + "\n```\n" + "y" * 99 if fenced else "x" * 4100
        pending = await draft(body)
        prompt = pending.payload["confirm_prompt"]
        follow_up = "f" * 4000
        telegram.chat.return_value = f"{prompt}\n\n{follow_up}"
        await turn(1, "show draft")
        *prompt_chunks, follow_up_chunk = sent
        assert len(prompt_chunks) == 3
        assert follow_up_chunk.text == follow_up
        assert follow_up_chunk.reply_markup is None
        assert all(chunk.reply_markup is None for chunk in prompt_chunks[:-1])
        assert prompt_chunks[-1].reply_markup is not None
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["send_confirm_message_ids"] == [prompt_chunks[-1].message_id]
        assert payload["send_confirm_delivered_message_id"] == prompt_chunks[-1].message_id

        target = None if target_index is None else prompt_chunks[target_index]
        await turn(141, reply_to=target)
        if target_index in (0, 1):
            assert not recording_backend().attempts
            assert "Reply **yes**" in sent[-1].text
            assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        else:
            assert len(recording_backend().attempts) == 1
            assert recording_backend().attempts[0][1].text == body

    asyncio.run(run())


@pytest.mark.parametrize("reply", [False, True], ids=["bare", "reply"])
def test_incomplete_prompt_reshows_without_sending(send_setup, telegram_turn, monkeypatch, reply):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    send_with_retry = telegram.HearthTelegramChannel._call_with_retry
    fail_next_chunk = True

    async def fail_second_chunk(channel, fn, *args, **kwargs):
        nonlocal fail_next_chunk
        if len(sent) == 1 and fail_next_chunk:
            fail_next_chunk = False
            raise RuntimeError("simulated second chunk delivery failure")
        return await send_with_retry(channel, fn, *args, **kwargs)

    monkeypatch.setattr(telegram.HearthTelegramChannel, "_call_with_retry", fail_second_chunk)

    async def run():
        pending = await draft("x" * 4100)
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft")
        (first_chunk,) = sent
        assert first_chunk.reply_markup is None
        incomplete = gate.get_pending(CHAT_ID)
        assert not incomplete.confirm_shown
        assert not incomplete.payload.get("confirm_delivered_at")
        assert "send_confirm_delivered_message_id" not in incomplete.payload
        assert not incomplete.payload.get("send_confirm_message_ids")

        await turn(101, reply_to=first_chunk if reply else None)
        executor.assert_not_called()
        assert "Reply **yes**" in sent[-1].text
        delivered = gate.get_pending(CHAT_ID)
        assert delivered.confirm_shown
        assert delivered.action_id == pending.action_id
        assert delivered.payload["send_confirm_message_ids"] == [sent[-1].message_id]
        assert delivered.payload["send_confirm_delivered_message_id"] == sent[-1].message_id

    asyncio.run(run())


def test_reply_to_superseded_notice_does_not_send_replacement(send_setup, telegram_turn):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        await draft("x" * 4100)
        pending = await draft("replacement draft")
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft")
        old_chunk = next(chunk for chunk in sent if "x" * 100 in chunk.text)
        assert "replacement draft" not in old_chunk.text
        assert old_chunk.reply_markup is None
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [sent[-1].message_id]

        count = len(sent)
        await turn(200, reply_to=old_chunk)
        executor.assert_not_called()
        assert len(sent) > count
        assert "replacement draft" in sent[-1].text
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id

    asyncio.run(run())


@pytest.mark.parametrize("target_index", [0, 1], ids=["first", "second"])
def test_reply_to_either_complete_prompt_copy_sends(send_setup, telegram_turn, monkeypatch, target_index):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        prompt = pending.payload["confirm_prompt"]
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        monkeypatch.setattr(
            "nanobot.channels.telegram.runtime.TELEGRAM_MAX_MESSAGE_LEN", len(prompt) + 1
        )
        telegram.chat.return_value = f"{prompt}\n\n{prompt}"
        await turn(1, "show draft")
        assert [chunk.text for chunk in sent] == [prompt, prompt]
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [
            chunk.message_id for chunk in sent
        ]

        target = sent[target_index]
        await turn(121, reply_to=target)
        executor.assert_called_once()
        await turn(131, reply_to=target)
        executor.assert_called_once()

    asyncio.run(run())


def test_prompt_delivery_survives_later_chunk_failure(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    ids_at_failure = []

    async def run():
        pending = await draft("x" * 4100)
        prompt = pending.payload["confirm_prompt"]
        follow_up = "f" * 4000
        send_with_retry = telegram.HearthTelegramChannel._call_with_retry

        async def fail_follow_up(channel, fn, *args, **kwargs):
            if kwargs.get("text") == follow_up:
                ids_at_failure.extend(
                    gate.get_pending(CHAT_ID).payload.get("send_confirm_message_ids", [])
                )
                raise RuntimeError("simulated follow-up delivery failure")
            return await send_with_retry(channel, fn, *args, **kwargs)

        monkeypatch.setattr(telegram.HearthTelegramChannel, "_call_with_retry", fail_follow_up)
        telegram.chat.return_value = f"{prompt}\n\n{follow_up}"
        await turn(1, "show draft")
        assert len(sent) == 3
        prompt_chunk = sent[-1]
        assert ids_at_failure == [prompt_chunk.message_id]
        delivered = gate.get_pending(CHAT_ID)
        assert delivered.confirm_shown
        assert delivered.payload["confirm_delivered_at"]
        assert delivered.payload["send_confirm_message_ids"] == [prompt_chunk.message_id]
        assert delivered.payload["send_confirm_delivered_message_id"] == prompt_chunk.message_id
        assert prompt_chunk.reply_markup is not None

        await turn(131, reply_to=prompt_chunk)
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


@pytest.mark.parametrize("approve", ["no_reply", "reply_final"])
@pytest.mark.parametrize(
    ("send_setup", "bound"),
    [("memory-legacy", False), ("memory-persisted", False), ("memory-persisted", True)],
    indirect=["send_setup"],
    ids=["legacy-bare", "persisted-bare", "persisted-bound"],
)
def test_yes_between_prompt_chunks_reshows(send_setup, telegram_turn, approve, bound):
    """A yes without a reply target must follow the closing chunk, even with an ID."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft("x" * 4100)
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft")
        first, middle, final = sent
        assert (first.message_id, middle.message_id, final.message_id) == (100, 110, 120)
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["send_confirm_message_ids"] == [120]
        assert payload["send_confirm_delivered_message_id"] == 120

        # Telegram finished the preview before Hearth processed the queued yes.
        answer = f"yes:{pending.action_id}" if bound else "yes"
        await turn(105, answer)
        executor.assert_not_called()
        assert len(sent) > 3
        assert sent[-1].text.endswith(final.text)
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        assert gate.get_pending(CHAT_ID).payload["send_confirm_delivered_message_id"] == 120

        if approve == "reply_final":
            await turn(121, reply_to=final)
        else:
            await turn(121, answer)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.parametrize("target", ["first_copy", "second_copy", "non_closing"])
def test_two_fenced_copies_at_chunk_limit_bind_each_closing_chunk(send_setup, telegram_turn, target):
    """Review issue C: both copies of a long fenced draft stay reply targets."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        body = "```\n" + "x" * 3992 + "\n```\n" + "y" * 99
        pending = await draft(body)
        prompt = pending.payload["confirm_prompt"]
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        telegram.chat.return_value = f"{prompt}\n\n{prompt}"
        await turn(1, "show draft")
        assert all(len(chunk.text) <= 4000 for chunk in sent)
        closing = [chunk for chunk in sent if "Reply **yes**" in chunk.text]
        assert len(closing) == 2
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["send_confirm_message_ids"] == [chunk.message_id for chunk in closing]
        assert payload["send_confirm_delivered_message_id"] == closing[0].message_id
        assert closing[0].reply_markup is not None
        assert all(chunk.reply_markup is None for chunk in sent if chunk is not closing[0])
        non_closing = [chunk for chunk in sent if chunk not in closing]
        assert non_closing

        replies = {"first_copy": closing[0], "second_copy": closing[1], "non_closing": non_closing[-1]}
        await turn(1000, reply_to=replies[target])
        if target == "non_closing":
            executor.assert_not_called()
            assert "Reply **yes**" in sent[-1].text
            assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        else:
            executor.assert_called_once()
            assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_group_reprint_by_other_member_binds_for_owner(send_setup, telegram_turn):
    """Review issue 3: a reprint another member triggers is recorded under the draft owner."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft", chat_type="group")
        original = sent[-1]
        await turn(
            101, from_id="333", chat_type="group",
            reply_to=SimpleNamespace(chat_id=999, message_id=original.message_id),
        )
        executor.assert_not_called()
        reprint = sent[-1]
        assert reprint is not original
        assert reprint.text == pending.payload["confirm_prompt"]
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [
            original.message_id, reprint.message_id
        ]

        await turn(121, chat_type="group", reply_to=reprint)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.parametrize("send_setup", ["memory-persisted"], indirect=True)
@pytest.mark.parametrize(
    ("kind", "forward_field"),
    [
        ("text", "forward_origin"),
        ("voice", "forward_from"),
        ("bound", "forward_from_chat"),
        ("callback", "forward_date"),
        ("text", "forward_sender_name"),
        ("legacy_callback", "is_automatic_forward"),
    ],
)
def test_forwarded_telegram_confirmation_reshows_without_approving(
    send_setup, telegram_turn, monkeypatch, kind, forward_field
):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "0" if kind == "legacy_callback" else "1")

    async def run():
        pending = await draft()
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft")
        prompt = sent[-1]
        forward = {forward_field: True}
        bound_yes = f"yes:{pending.action_id}"

        async def approve(message_id, **provenance):
            if kind in {"callback", "legacy_callback"}:
                source = SimpleNamespace(**vars(prompt), **provenance)
                await turn(message_id, reply_to=source, callback=bound_yes)
            else:
                await turn(
                    message_id,
                    bound_yes if kind == "bound" else "yes",
                    voice=kind == "voice",
                    **provenance,
                )

        await approve(101, **forward)
        executor.assert_not_called()
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        assert len(sent) == 2
        assert sent[-1].text == prompt.text

        await approve(121)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.parametrize("send_setup", ["memory-persisted"], indirect=True)
@pytest.mark.parametrize("target", ["closing", "non_closing", "unknown", "missing", "legacy"])
def test_send_button_requires_bound_closing_chunk(send_setup, telegram_turn, monkeypatch, target):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        pending = await draft()
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        prompt = pending.payload["confirm_prompt"]
        if target == "legacy":
            tapped = SimpleNamespace(chat_id=int(CHAT_ID), message_id=90)
            gate.store_confirm_message_id(
                pending.action_id, chat_id=CHAT_ID, message_id=tapped.message_id
            )
            payload = gate.get_pending(CHAT_ID).payload
            assert payload["confirm_message_id"] == str(tapped.message_id)
            assert not payload.get("send_confirm_message_ids")
        else:
            monkeypatch.setattr(
                "nanobot.channels.telegram.runtime.TELEGRAM_MAX_MESSAGE_LEN", len(prompt) + 1
            )
            telegram.chat.return_value = f"{prompt}\n\nChannel: email"
            await turn(1, "show draft")
            closing, follow_up = sent
            assert closing.reply_markup is not None
            assert follow_up.reply_markup is None
            assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [closing.message_id]
            tapped = {
                "closing": closing,
                "non_closing": follow_up,
                "unknown": SimpleNamespace(chat_id=int(CHAT_ID), message_id=999),
                "missing": SimpleNamespace(chat_id=int(CHAT_ID)),
            }[target]

        callback = f"yes:{pending.action_id}"
        before = len(sent)

        def check_legacy_delivery():
            executor.assert_not_called()
            current = gate.get_pending(CHAT_ID)
            assert current.action_id == pending.action_id
            assert not current.confirm_shown
            assert not current.payload.get("send_confirm_message_ids")

        await turn(
            121, reply_to=tapped, callback=callback,
            on_answer=check_legacy_delivery if target == "legacy" else None,
        )
        if target == "closing":
            executor.assert_called_once()
            assert gate.get_pending(CHAT_ID) is None
        else:
            executor.assert_not_called()
            assert len(sent) == before + 1
            assert sent[-1].text == prompt
            assert gate.get_pending(CHAT_ID).action_id == pending.action_id

    asyncio.run(run())


@pytest.mark.parametrize("send_setup", ["persisted"], indirect=True)
def test_stale_callback_requires_a_separate_confirmation_of_the_current_draft(send_setup, telegram_turn, monkeypatch):
    _, _, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        old = await draft()
        await turn(1, "show draft")
        old_prompt = sent[-1]
        current = await draft("replacement draft")
        await turn(101, "show draft")
        current_prompt = sent[-1]
        await turn(111, reply_to=old_prompt, callback=f"yes:{old.action_id}")
        assert not recording_backend().attempts
        assert sent[-1].text.startswith("That approval changed.")
        assert sent[-1].reply_markup is None
        assert current.payload["confirm_prompt"] in current_prompt.text
        await turn(121, reply_to=current_prompt)
        assert len(recording_backend().attempts) == 1

    asyncio.run(run())


@pytest.mark.parametrize("send_setup", ["persisted"], indirect=True)
def test_stale_callback_does_not_deliver_a_draft_replaced_while_answering(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        old = await draft()
        await turn(1, "show draft")
        old_prompt = sent[-1]
        current = await draft()

        async def replace_during_answer():
            await draft()

        await turn(
            101,
            reply_to=old_prompt,
            callback=f"yes:{old.action_id}",
            on_answer=replace_during_answer,
        )

        replacement = gate.get_pending(CHAT_ID)
        assert replacement.action_id != current.action_id
        assert replacement.payload["confirm_prompt"] == current.payload["confirm_prompt"]
        assert len(sent) == 2
        assert sent[-1].text.startswith("That approval changed.")
        assert sent[-1].reply_markup is None
        assert not replacement.payload.get("send_confirm_message_ids")
        assert not replacement.confirm_shown
        await turn(111, reply_to=sent[-1])
        assert not recording_backend().attempts

    asyncio.run(run())


@pytest.mark.parametrize("trace_channel", ["hearth-nb", "telegram"], ids=["direct", "telegram"])
def test_yes_with_reply_context_and_no_inbound_message_id(send_setup, trace_channel):
    settings, gate, draft = send_setup

    async def run():
        pending = await draft()
        prompt = pending.payload["confirm_prompt"]
        assert gate.mark_confirm_delivered(
            pending.action_id, chat_id=CHAT_ID, user_id=OWNER_ID, message_ids=[100]
        )

        reply = await chat(
            "yes",
            settings=settings,
            approval_gate=gate,
            chat_id=CHAT_ID,
            user_id=OWNER_ID,
            trace_channel=trace_channel,
            reply_target_text=prompt,
        )
        if trace_channel == "telegram":
            assert reply == prompt
            assert not recording_backend().attempts
        else:
            assert len(recording_backend().attempts) == 1
            assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.parametrize("reply", [False, True], ids=["bare", "reply"])
def test_yes_after_prompt_delivery_sends_once(send_setup, telegram_turn, reply):
    _, _, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        await draft()
        await turn(1, "show draft")
        assert sent[-1].reply_markup is not None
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



@pytest.mark.parametrize("send_setup", ["persisted"], indirect=True)
def test_checked_calendar_approval_cannot_claim_replacement_send(send_setup, monkeypatch):
    """Review 10 item 1: a non-send yes claims only the approval that passed the check."""
    _, gate, draft = send_setup
    calendar_executor = Mock(return_value="Event created.")
    send_executor = Mock(return_value="Sent.")
    gate.register_executor("create_event", calendar_executor)
    gate.register_executor("send_outbound_message", send_executor)
    token = bind_approval_user_id(OWNER_ID)
    try:
        gate.request(
            CHAT_ID,
            action_type="create_event",
            impact=ImpactTag.OUTBOUND,
            summary="Create event: Synthetic standup",
            payload={"title": "Synthetic standup"},
            user_id=OWNER_ID,
        )
    finally:
        from hearth_nb.approvals import _APPROVAL_USER_ID

        _APPROVAL_USER_ID.reset(token)
    calendar = gate.get_pending(CHAT_ID)
    assert calendar.action_type == "create_event"
    assert gate.mark_confirm_delivered(calendar.action_id, chat_id=CHAT_ID, user_id=OWNER_ID)
    check_delivery = gate._confirm_delivery_block_reply
    replacement: list[str] = []

    def replace_after_check(*args, **kwargs):
        blocked = check_delivery(*args, **kwargs)
        if not replacement:
            replacement.append(asyncio.run(draft("undelivered replacement")).action_id)
        return blocked

    monkeypatch.setattr(gate, "_confirm_delivery_block_reply", replace_after_check)
    gate.handle_user_reply(CHAT_ID, "yes", user_id=OWNER_ID)

    send_executor.assert_not_called()
    assert not recording_backend().attempts
    current = gate.get_pending(CHAT_ID)
    assert current is not None and current.action_id == replacement[0]
    assert current.action_type == "send_outbound_message"
    assert not current.confirm_shown


@pytest.mark.parametrize("send_setup", ["memory-legacy"], indirect=True)
@pytest.mark.parametrize("replacement_owner", [OWNER_ID, "333"], ids=["owner", "other-member"])
def test_legacy_calendar_yes_cannot_claim_replacement_send(
    send_setup, telegram_turn, monkeypatch, replacement_owner
):
    _, gate, _ = send_setup
    turn, sent = telegram_turn
    calendar_executor = Mock(return_value="Event created.")
    send_executor = Mock(return_value="Sent.")
    gate.register_executor("create_event", calendar_executor)
    gate.register_executor("send_outbound_message", send_executor)
    gate.request(
        CHAT_ID,
        action_type="create_event",
        impact=ImpactTag.OUTBOUND,
        summary="Create event: Synthetic standup",
        payload={"title": "Synthetic standup"},
        user_id=OWNER_ID,
    )
    calendar = gate.get_pending(CHAT_ID)
    assert calendar is not None
    assert gate.mark_confirm_delivered(calendar.action_id, chat_id=CHAT_ID, user_id=OWNER_ID)
    execute = gate.execute_approved
    replacement = None

    def replace_before_execute(*args, **kwargs):
        nonlocal replacement
        gate.request(
            CHAT_ID,
            action_type="send_outbound_message",
            impact=ImpactTag.OUTBOUND,
            summary="Replacement draft",
            payload={"channel": "email", "recipient": "penpal@example.com", "text": "replacement"},
            user_id=replacement_owner,
        )
        replacement = gate.get_pending(CHAT_ID)
        assert replacement is not None
        if replacement_owner == OWNER_ID:
            assert gate.mark_confirm_delivered(
                replacement.action_id, chat_id=CHAT_ID, user_id=replacement_owner, message_ids=[100]
            )
            replacement = gate.get_pending(CHAT_ID)
        return execute(*args, **kwargs)

    monkeypatch.setattr(gate, "execute_approved", replace_before_execute)
    asyncio.run(turn(101, chat_type="group"))

    calendar_executor.assert_not_called()
    send_executor.assert_not_called()
    assert replacement is not None and replacement.user_id == replacement_owner
    assert gate.get_pending(CHAT_ID) == replacement
    assert "Replacement draft" not in sent[-1].text


@pytest.mark.parametrize("send_setup", ["legacy"], indirect=True)
def test_legacy_send_superseded_after_check_neither_runs_nor_deletes_replacement(
    send_setup, monkeypatch
):
    """Review 10 item 2: the legacy claim is compare-and-claim on the checked id."""
    _, gate, draft = send_setup
    pending = asyncio.run(draft("original draft"))
    executor = Mock(return_value="Sent.")
    gate.register_executor(pending.action_type, executor)
    assert gate.mark_confirm_delivered(pending.action_id, chat_id=CHAT_ID, user_id=OWNER_ID)
    check_delivery = gate._confirm_delivery_block_reply
    replacement: list[str] = []

    def replace_after_check(*args, **kwargs):
        blocked = check_delivery(*args, **kwargs)
        if not replacement:
            replacement.append(asyncio.run(draft("replacement draft")).action_id)
        return blocked

    monkeypatch.setattr(gate, "_confirm_delivery_block_reply", replace_after_check)
    reply = gate.handle_user_reply(CHAT_ID, "yes", user_id=OWNER_ID)

    executor.assert_not_called()
    assert not recording_backend().attempts
    current = gate.get_pending(CHAT_ID)
    assert current is not None and current.action_id == replacement[0] != pending.action_id
    assert current.payload["text"] == "replacement draft"
    assert "replacement draft" in reply


@pytest.mark.parametrize("caption", ["yes:{id}", "yes"])
def test_document_caption_never_approves_send(send_setup, monkeypatch, tmp_path, caption):
    """Review 10 item 3: captions carry no validated reply target, so they re-show."""
    import dataclasses

    from hearth_nb.documents.pipeline import deliver_inbound_document_turn
    from hearth_nb.documents.types import InboundDocument

    settings, gate, draft = send_setup
    settings = dataclasses.replace(settings, document_qa_enabled=True)
    monkeypatch.setattr(
        "hearth_nb.channels.telegram_approvals.approval_gate_for", lambda _settings: gate
    )
    doc = tmp_path / "notes.txt"
    doc.write_text("Synthetic meeting notes.\n", encoding="utf-8")

    async def run():
        pending = await draft()
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        assert gate.mark_confirm_delivered(
            pending.action_id, chat_id=CHAT_ID, user_id=OWNER_ID, message_ids=[100]
        )
        reply = await deliver_inbound_document_turn(
            settings,
            CHAT_ID,
            caption.format(id=pending.action_id),
            InboundDocument(
                filename="notes.txt", file_key="notes", path=doc, declared_bytes=doc.stat().st_size
            ),
            approval_gate=gate,
        )
        executor.assert_not_called()
        assert not recording_backend().attempts
        assert pending.payload["confirm_prompt"] in reply
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id

    asyncio.run(run())


def test_handler_reply_with_prepended_stored_prompt_binds_prompt_copy(send_setup, telegram_turn):
    """Review 10 item 4: the real email preview (handler reply + stored prompt) is approvable."""
    settings, gate, _ = send_setup
    turn, sent = telegram_turn

    async def run():
        handler_reply = await chat(
            "email penpal@example.com that draft body",
            settings=settings, approval_gate=gate, chat_id=CHAT_ID, user_id=OWNER_ID,
            trace_channel="telegram",
        )
        pending = gate.get_pending(CHAT_ID)
        prompt = pending.payload["confirm_prompt"]
        closing = prompt.splitlines()[-1]
        assert handler_reply.count(prompt) == 1  # the recipient is shown (HEA-575)
        handler_reply = redact_secrets(handler_reply)  # a reply that differs from the stored prompt
        assert closing in handler_reply and prompt not in handler_reply
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)

        telegram.chat.return_value = handler_reply
        await turn(1, "show draft")
        (preview,) = sent
        assert preview.text.count(closing) == 2 and preview.text.count(prompt) == 1
        assert preview.reply_markup is not None
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["send_confirm_message_ids"] == [preview.message_id]

        await turn(99)
        executor.assert_not_called()
        assert len(sent) == 2 and prompt in sent[-1].text

        await turn(111, reply_to=preview)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_handler_reply_shows_the_recipient_in_one_approvable_prompt(send_setup, telegram_turn):
    """HEA-575: the preview is no longer masked, so the stored prompt is not repeated."""
    settings, gate, _ = send_setup
    turn, sent = telegram_turn

    async def run():
        handler_reply = await chat(
            "email penpal@example.com that draft body",
            settings=settings, approval_gate=gate, chat_id=CHAT_ID, user_id=OWNER_ID,
            trace_channel="telegram",
        )
        pending = gate.get_pending(CHAT_ID)
        prompt = pending.payload["confirm_prompt"]
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)

        telegram.chat.return_value = handler_reply
        await turn(1, "show draft")
        (preview,) = sent
        assert preview.text.count(prompt) == 1 and "penpal@example.com" in preview.text
        assert preview.text.count(prompt.splitlines()[-1]) == 1
        assert preview.reply_markup is not None
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [preview.message_id]

        await turn(111, reply_to=preview)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_long_handler_reply_binds_only_stored_prompt_closing_chunk(send_setup, telegram_turn):
    """Item 4, split: the handler's own closing line is not a reply target."""
    settings, gate, _ = send_setup
    turn, sent = telegram_turn

    async def run():
        body = "x" * 4100
        handler_reply = await chat(
            f"email penpal@example.com that {body}",
            settings=settings, approval_gate=gate, chat_id=CHAT_ID, user_id=OWNER_ID,
            trace_channel="telegram",
        )
        pending = gate.get_pending(CHAT_ID)
        prompt = pending.payload["confirm_prompt"]
        closing = prompt.splitlines()[-1]
        handler_reply = redact_secrets(handler_reply)  # a reply that differs from the stored prompt
        assert closing in handler_reply and prompt not in handler_reply
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)

        telegram.chat.return_value = handler_reply
        await turn(1, "show draft")
        closing_chunks = [chunk for chunk in sent if closing in chunk.text]
        assert len(closing_chunks) == 2
        prompt_close, handler_close = closing_chunks
        assert sent.index(prompt_close) < sent.index(handler_close)
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["send_confirm_message_ids"] == [prompt_close.message_id]
        assert prompt_close.reply_markup is not None
        assert handler_close.reply_markup is None

        await turn(prompt_close.message_id - 5)
        executor.assert_not_called()
        await turn(1000, reply_to=handler_close)
        executor.assert_not_called()
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id

        await turn(1010, reply_to=prompt_close)
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_draft_quoting_closing_line_binds_the_prompt(send_setup, telegram_turn):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        probe = await draft()
        closing = probe.payload["confirm_prompt"].splitlines()[-1]
        pending = await draft(f"hello\n{closing}\nbye")
        executor = Mock(return_value="Sent.")
        gate.register_executor(pending.action_type, executor)
        await turn(1, "show draft")
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [sent[-1].message_id]
        await turn(101, reply_to=sent[-1])
        executor.assert_called_once()
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())
