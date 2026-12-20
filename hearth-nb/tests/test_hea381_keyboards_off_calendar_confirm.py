"""HEA-381: Telegram calendar confirmation replies work without keyboards."""

from __future__ import annotations

import asyncio
from datetime import datetime
from types import SimpleNamespace

import pytest
from nanobot.channels.telegram import runtime as telegram_runtime

import test_hea351_calendar_confirm_message_ids as hea351
from hearth_nb import approvals_store
from hearth_nb.channels import telegram
from test_hea351_calendar_confirm_message_ids import send_setup  # noqa: F401
from test_hea53_send_binding import CHAT_ID, OWNER_ID, telegram_turn  # noqa: F401

LIMIT = telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN
OTHER_USER = str(int(OWNER_ID) + 1)
TYPED_IDS = "calendar_typed_reply_message_ids"


@pytest.fixture
def keyboards_off(monkeypatch):
    init = telegram.HearthTelegramChannel.__init__

    def init_without_keyboards(self, config, bus, settings):
        config.inline_keyboards = False
        init(self, config, bus, settings)

    monkeypatch.setattr(telegram.HearthTelegramChannel, "__init__", init_without_keyboards)


@pytest.fixture(params=["0", "1"], ids=["buttons-flag-off", "buttons-flag-on"])
def confirm_buttons(request, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", request.param)
    return request.param == "1"


async def _show_split_confirm(send_setup, telegram_turn, monkeypatch):
    _, gate, (request_event, backend) = send_setup
    turn, sent = telegram_turn
    monkeypatch.setitem(hea351.EVENT_ARGS, "title", "Long " + "x" * (2 * LIMIT))
    prefix = "x" * LIMIT  # Identical to a chunk inside the prompt.
    suffix = "S" * LIMIT
    prompt_chunks = []

    async def model_turn(*args, **kwargs):
        pending = await request_event()
        prompt = pending.payload["confirm_prompt"]
        prompt_chunks.extend(telegram_runtime._split_telegram_markdown(prompt, LIMIT))
        return f"{prefix}\n\n{prompt}\n\n{suffix}"

    telegram.chat.side_effect = model_turn
    await turn(1, "Schedule planning Wednesday 8am")
    telegram.chat.side_effect = None
    assert len(prompt_chunks) >= 3
    targets = sent[1:1 + len(prompt_chunks)]
    assert [chunk.text.rstrip() for chunk in targets] == prompt_chunks
    assert sent[0].text.rstrip() == prefix and sent[1 + len(targets)].text.rstrip() == suffix
    return gate, backend, turn, sent, targets


@pytest.mark.usefixtures("keyboards_off", "confirm_buttons")
@pytest.mark.parametrize(
    ("index", "answer"), [(0, "yes"), (1, "no"), (2, "yes"), (-1, "yes"), (-1, "no")]
)
def test_split_prompt_reply_resolves(send_setup, telegram_turn, monkeypatch, index, answer):
    async def run():
        gate, backend, turn, sent, targets = await _show_split_confirm(send_setup, telegram_turn, monkeypatch)
        assert all(chunk.reply_markup is None for chunk in sent)
        payload = gate.get_pending(CHAT_ID).payload
        assert payload[TYPED_IDS] == [chunk.message_id for chunk in targets]
        assert not payload.get("send_confirm_message_ids")
        await turn(900, answer, reply_to=targets[index])
        assert len(backend.events) == (1 if answer == "yes" else 0)
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.usefixtures("keyboards_off")
@pytest.mark.parametrize("rejection", ["unrelated", "preceding", "trailing", "wrong-user", "wrong-chat", "bound", "alias"])
def test_split_prompt_unmatched_reply_fails_closed(send_setup, telegram_turn, monkeypatch, rejection):
    async def run():
        gate, backend, turn, sent, targets = await _show_split_confirm(send_setup, telegram_turn, monkeypatch)
        pending = gate.get_pending(CHAT_ID)
        target = {
            "unrelated": SimpleNamespace(message_id=777, chat_id=int(CHAT_ID), text="unrelated"),
            "preceding": sent[0],
            "trailing": sent[-2],
            "wrong-user": targets[1],
            "bound": sent[-2],
            "alias": targets[1],
            "wrong-chat": SimpleNamespace(
                message_id=targets[1].message_id, chat_id=int(CHAT_ID) + 1, text=targets[1].text
            ),
        }[rejection]
        text = {"wrong-user": "no", "bound": f"yes:{pending.action_id}", "alias": "approve"}.get(rejection, "yes")
        await turn(900, text, reply_to=target, from_id=OTHER_USER if rejection == "wrong-user" else OWNER_ID)
        assert not backend.events
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id

    asyncio.run(run())


async def _show_again(send_setup, telegram_turn, *, from_id=OWNER_ID):
    gate, backend, turn, sent, prompt, pending = await hea351._show_confirm(send_setup, telegram_turn)
    await turn(400, "show it", from_id=from_id)
    reshow = sent[-1]
    assert reshow.text.startswith("I still need an explicit yes or no before I (")
    return gate, backend, turn, prompt, pending, reshow


@pytest.mark.usefixtures("keyboards_off")
@pytest.mark.parametrize("confirm_buttons", ["1"], indirect=True)
@pytest.mark.parametrize("target_kind", ["split", "reshow"])
@pytest.mark.parametrize("answer", ["yes", "no"])
def test_bound_reply_to_keyboards_off_target(send_setup, telegram_turn, monkeypatch, confirm_buttons, target_kind, answer):
    async def run():
        _, sent = telegram_turn
        if target_kind == "split":
            gate, backend, turn, _, targets = await _show_split_confirm(send_setup, telegram_turn, monkeypatch)
            target = targets[0] if answer == "yes" else targets[-1]
        else:
            gate, backend, turn, _, _, target = await _show_again(send_setup, telegram_turn)
        pending = gate.get_pending(CHAT_ID)
        assert target.reply_markup is None
        assert target.message_id in pending.payload[TYPED_IDS]

        await turn(900, f"{answer}:wrong-action-id", reply_to=target)
        assert "That approval changed." in sent[-1].text
        assert not backend.events
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id

        await turn(901, f"{answer}:{pending.action_id}", reply_to=target)
        assert len(backend.events) == (1 if answer == "yes" else 0)
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.usefixtures("keyboards_off")
@pytest.mark.parametrize("answer", ["yes", "no"])
def test_keyboards_off_reshow_reply_resolves(send_setup, telegram_turn, confirm_buttons, answer):
    async def run():
        gate, backend, turn, prompt, pending, reshow = await _show_again(send_setup, telegram_turn)
        assert reshow.reply_markup is None
        current = gate.get_pending(CHAT_ID)
        assert current.action_id == pending.action_id
        assert current.payload.get("send_confirm_message_ids", []) == ([] if confirm_buttons else [prompt.message_id])
        assert current.payload[TYPED_IDS] == [reshow.message_id]
        assert not current.payload.get("confirm_message_id")
        await turn(900, answer, reply_to=reshow)
        assert len(backend.events) == (1 if answer == "yes" else 0)
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.usefixtures("keyboards_off")
@pytest.mark.parametrize("rejection", ["wrong-user", "unrelated", "expired", "replaced", "wrong-reshow-user"])
def test_keyboards_off_reshow_unmatched_reply_fails_closed(send_setup, telegram_turn, monkeypatch, rejection):
    async def run():
        gate, backend, turn, prompt, pending, reshow = await _show_again(
            send_setup, telegram_turn, from_id=OTHER_USER if rejection == "wrong-reshow-user" else OWNER_ID
        )
        current = gate.get_pending(CHAT_ID)
        assert current.payload["send_confirm_message_ids"] == [prompt.message_id]
        assert current.payload.get(TYPED_IDS, []) == ([] if rejection == "wrong-reshow-user" else [reshow.message_id])
        if rejection == "expired":
            row = gate._approval_row_by_id(pending.action_id)
            deadline = datetime.fromisoformat(row.expires_at)
            monkeypatch.setattr(approvals_store, "_utc_now", lambda: deadline)
        elif rejection == "replaced":
            gate.handle_user_reply(CHAT_ID, "no", user_id=OWNER_ID)
            *_, current = await hea351._show_confirm(send_setup, telegram_turn)
            assert current.action_id != pending.action_id
            assert not current.payload.get(TYPED_IDS)
        target = (
            SimpleNamespace(message_id=777, chat_id=int(CHAT_ID), text="unrelated")
            if rejection == "unrelated" else reshow
        )
        await turn(900, reply_to=target, from_id=OTHER_USER if rejection == "wrong-user" else OWNER_ID)
        assert not backend.events
        remaining = gate.get_pending(CHAT_ID)
        if rejection == "expired":
            assert remaining is None
        else:
            assert remaining.action_id == current.action_id

    asyncio.run(run())


def test_keyboards_on_reshow_uses_keyboard_receipt(send_setup, telegram_turn, confirm_buttons):
    async def run():
        gate, backend, turn, prompt, _, reshow = await _show_again(send_setup, telegram_turn)
        assert reshow.reply_markup is not None
        payload = gate.get_pending(CHAT_ID).payload
        assert payload.get("send_confirm_message_ids", []) == ([] if confirm_buttons else [prompt.message_id])
        assert payload["confirm_message_id"] == str(reshow.message_id)
        assert not payload.get(TYPED_IDS)
        await turn(900, reply_to=reshow)
        assert len(backend.events) == 1
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


@pytest.mark.usefixtures("keyboards_off")
@pytest.mark.parametrize("change", ["expired", "replaced"])
def test_changed_approval_during_reshow_does_not_record_receipt(send_setup, telegram_turn, monkeypatch, change):
    async def run():
        gate, backend, turn, sent, prompt, pending = await hea351._show_confirm(send_setup, telegram_turn)
        _, _, (request_event, _) = send_setup
        send_text = telegram.HearthTelegramChannel._send_text

        async def change_before_receipt(channel, *args, **kwargs):
            await send_text(channel, *args, **kwargs)
            if change == "expired":
                row = gate._approval_row_by_id(pending.action_id)
                deadline = datetime.fromisoformat(row.expires_at)
                monkeypatch.setattr(approvals_store, "_utc_now", lambda: deadline)
            else:
                await request_event()

        with monkeypatch.context() as patch:
            patch.setattr(telegram.HearthTelegramChannel, "_send_text", change_before_receipt)
            await turn(400, "show it")
        reshow = sent[-1]
        assert reshow.text.startswith("I still need an explicit yes or no before I (")
        original = gate._approval_row_by_id(pending.action_id)
        assert original.extra["send_confirm_message_ids"] == [prompt.message_id]
        assert not original.extra.get(TYPED_IDS)
        if change == "replaced":
            replacement = gate.get_pending(CHAT_ID)
            assert replacement.action_id != pending.action_id
            assert not replacement.payload.get("send_confirm_message_ids")
        await turn(900, reply_to=reshow)
        assert not backend.events

    asyncio.run(run())


@pytest.mark.usefixtures("confirm_buttons")
def test_keyboards_on_split_prompt_keeps_keyboard_receipt(send_setup, telegram_turn, monkeypatch):
    async def run():
        gate, backend, turn, sent, targets = await _show_split_confirm(send_setup, telegram_turn, monkeypatch)
        pending = gate.get_pending(CHAT_ID)
        assert sent[-1].reply_markup is not None
        assert pending.payload["confirm_message_id"] == str(sent[-1].message_id)
        assert not pending.payload.get("send_confirm_message_ids")
        assert not pending.payload.get(TYPED_IDS)
        for target in targets:
            await turn(900, reply_to=target)
            assert not backend.events
            assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        await turn(901, reply_to=sent[1 + len(targets)])
        assert len(backend.events) == 1

    asyncio.run(run())


@pytest.mark.usefixtures("keyboards_off")
@pytest.mark.parametrize("target_kind", ["split", "reshow", "full"])
@pytest.mark.parametrize("confidence", [0.1, 0.95], ids=["low-confidence", "high-confidence"])
def test_keyboards_off_voice_replies_follow_main(
    send_setup, telegram_turn, monkeypatch, confirm_buttons, target_kind, confidence,
):
    monkeypatch.setenv("HEARTH_NB_VOICE_ENABLED", "1")

    async def run():
        _, sent = telegram_turn
        if target_kind == "split":
            gate, backend, turn, _, targets = await _show_split_confirm(send_setup, telegram_turn, monkeypatch)
            target = targets[-1]
        elif target_kind == "reshow":
            gate, backend, turn, _, _, target = await _show_again(send_setup, telegram_turn)
        else:
            gate, backend, turn, _, target, _ = await hea351._show_confirm(send_setup, telegram_turn)
        pending = gate.get_pending(CHAT_ID)
        await turn(900, voice=True, confidence=confidence, reply_to=target)
        if target_kind == "full" and not confirm_buttons:
            assert len(backend.events) == 1
            assert gate.get_pending(CHAT_ID) is None
            return
        assert not backend.events
        assert "That approval changed." in sent[-1].text
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        await turn(901)
        assert len(backend.events) == 1
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())
