"""Telegram text approvals bind delivered closing instructions for the current draft."""

from __future__ import annotations

import asyncio

import pytest
from nanobot.channels.telegram import runtime as telegram_runtime

from hearth_nb import approval_prompt
from hearth_nb.app import chat
from hearth_nb.channels import telegram
from hearth_nb.send.backend import recording_backend
from test_hea53_send_binding import CHAT_ID, send_setup, telegram_turn  # noqa: F401


def _assert_sent_once(body: str) -> None:
    backend = recording_backend()
    assert len(backend.attempts) == 1
    assert [request.text for request in backend.sent_by_key.values()] == [body]


def _yes_button(chunk) -> str:
    return chunk.reply_markup.inline_keyboard[0][0].callback_data


def test_single_chunk_yes_sends_once(send_setup, telegram_turn, monkeypatch):
    """Passes on main. Exercise the real send handler and a reply to its prompt."""
    _, gate, _ = send_setup
    turn, sent = telegram_turn
    monkeypatch.setattr(telegram, "chat", chat)

    async def run():
        await turn(1, "email penpal@example.com that draft body")
        (prompt,) = sent
        pending = gate.get_pending(CHAT_ID)
        assert pending.payload["send_confirm_message_ids"] == [prompt.message_id]
        assert _yes_button(prompt) == f"yes:{pending.action_id}"

        await turn(101, reply_to=prompt)
        assert sent[-1].text.startswith("Email sent")
        await turn(111, reply_to=prompt)
        _assert_sent_once("draft body")

    asyncio.run(run())


def test_multi_chunk_binds_only_final_closing_chunk(send_setup, telegram_turn):
    """Passes on main. A reply to the draft body must re-show it without sending."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    body = "x" * (telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN + 100)

    async def run():
        pending = await draft(body)
        await turn(1, "show draft")
        *earlier, closing = sent
        assert earlier
        assert all(chunk.reply_markup is None for chunk in earlier)
        assert _yes_button(closing) == f"yes:{pending.action_id}"
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [closing.message_id]

        await turn(150, reply_to=earlier[-1])
        assert not recording_backend().attempts
        await turn(200, reply_to=closing)
        _assert_sent_once(body)

    asyncio.run(run())


@pytest.mark.parametrize("split_quote", [False, True], ids=["intact-quote", "split-quote"])
def test_quoted_instruction_binds_real_closing_line(send_setup, telegram_turn, split_quote):
    """Fails on main, which rejects a duplicated closing instruction in the draft."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        probe = await draft()
        instruction = probe.payload["confirm_prompt"].splitlines()[-1]
        limit = telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN
        if split_quote:
            body = f"{'x' * (limit - 12)}{instruction}\n{'y' * 100}"
        else:
            body = f"{instruction}\n" + "y" * limit
        pending = await draft(body)
        await turn(1, "show draft")
        *earlier, closing = sent
        assert sum(instruction in chunk.text for chunk in earlier) == int(not split_quote)
        assert all(chunk.reply_markup is None for chunk in earlier)
        assert closing.text.rstrip().splitlines()[-1] == instruction
        assert _yes_button(closing) == f"yes:{pending.action_id}"
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [closing.message_id]

        await turn(250, reply_to=closing)
        _assert_sent_once(body)

    asyncio.run(run())


@pytest.mark.parametrize("target_index", [0, 1], ids=["original", "reshow"])
def test_text_reshow_preserves_receipts_while_updating_keyboard_id(
    send_setup, telegram_turn, monkeypatch, target_index,
):
    """Fails on main when the keyboard ID write clobbers a concurrent receipt."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        await draft("superseded draft")
        await turn(1, "show draft")
        stale = sent[-1]
        current = await draft()
        await turn(101, "show draft")
        original = sent[-1]
        store = gate._approval_store_for(current.action_type)
        read_row = store.get_by_id
        record = gate.mark_confirm_delivered
        deferred = None

        def defer_receipt(*args, **kwargs):
            nonlocal deferred
            deferred = (args, kwargs)
            return True

        def read_before_receipt(approval_id):
            nonlocal deferred
            row = read_row(approval_id)
            if deferred is not None:
                args, kwargs = deferred
                deferred = None
                assert record(*args, **kwargs)
            return row

        with monkeypatch.context() as patch:
            patch.setattr(gate, "mark_confirm_delivered", defer_receipt)
            patch.setattr(store, "get_by_id", read_before_receipt)
            await turn(111, reply_to=stale)
        reprint = sent[-1]
        assert not recording_backend().attempts
        assert reprint.text == original.text == current.payload["confirm_prompt"]
        assert deferred is None
        payload = gate.get_pending(CHAT_ID).payload
        assert payload["confirm_message_id"] == str(reprint.message_id)
        assert payload["send_confirm_message_ids"] == [original.message_id, reprint.message_id]

        target = (original, reprint)[target_index]
        callback = _yes_button(target)
        await turn(121, reply_to=target, callback=callback)
        await turn(131, reply_to=target, callback=callback)
        _assert_sent_once("draft body")

    asyncio.run(run())


def test_callback_reshow_gets_a_keyboard(send_setup, telegram_turn, monkeypatch):
    """Fails on main, where a stale button reprints the prompt without its keyboard."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    async def run():
        old = await draft("superseded draft")
        await turn(1, "show draft")
        (stale,) = sent
        current = await draft()
        await turn(101, reply_to=stale, callback=f"yes:{old.action_id}")
        assert not recording_backend().attempts
        reprint = sent[-1]
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [reprint.message_id]
        await turn(111, reply_to=reprint, callback=_yes_button(reprint))
        _assert_sent_once("draft body")

    asyncio.run(run())


@pytest.mark.parametrize("buttons_enabled", ["0", "1"], ids=["buttons-off", "buttons-on"])
@pytest.mark.parametrize("via_callback", [False, True], ids=["text", "callback"])
def test_reshow_does_not_bind_identical_replacement(
    send_setup, telegram_turn, monkeypatch, buttons_enabled, via_callback,
):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", buttons_enabled)

    async def run():
        await draft()
        await turn(1, "show draft")
        (stale,) = sent
        current = await draft()
        handler_name = (
            "handle_approval_callback" if via_callback and buttons_enabled == "1"
            else "handle_user_reply"
        )
        handle_reply = getattr(gate, handler_name)

        def replace_after_reshow(*args, **kwargs):
            reply = handle_reply(*args, **kwargs)
            store = gate._approval_store_for(current.action_type)
            row = store.get_by_id(current.action_id)
            replacement_prompt = gate.request(
                CHAT_ID, action_type=row.tool, impact=current.impact,
                summary=row.description, payload=row.args, user_id=row.user_id,
            )
            assert current.payload["confirm_prompt"] == reply == replacement_prompt
            return reply

        with monkeypatch.context() as patch:
            patch.setattr(gate, handler_name, replace_after_reshow)
            await turn(101, reply_to=stale, callback=_yes_button(stale) if via_callback else None)

        assert len(sent) == 2
        reprint = sent[-1]
        assert reprint.text == current.payload["confirm_prompt"]
        assert reprint.reply_markup is None
        replacement = gate.get_pending(CHAT_ID)
        assert replacement.action_id != current.action_id
        assert not replacement.confirm_shown
        assert not replacement.payload.get("send_confirm_message_ids")
        assert not replacement.payload.get("confirm_message_id")
        await turn(111, reply_to=reprint)
        assert not recording_backend().attempts

    asyncio.run(run())


def test_pending_prompt_does_not_bind_replacement_after_rendering(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        await draft()
        current = await draft()
        render = approval_prompt.deliver_pending_gate_confirm

        def replace_after_render(*args, **kwargs):
            reply = render(*args, **kwargs)
            store = gate._approval_store_for(current.action_type)
            row = store.get_by_id(current.action_id)
            replacement_prompt = gate.request(
                CHAT_ID, action_type=row.tool, impact=current.impact,
                summary=row.description, payload=row.args, user_id=row.user_id,
            )
            assert reply == replacement_prompt
            return reply

        with monkeypatch.context() as patch:
            patch.setattr(approval_prompt, "deliver_pending_gate_confirm", replace_after_render)
            await turn(1, "show draft")

        (reprint,) = sent
        assert reprint.text == current.payload["confirm_prompt"]
        assert reprint.reply_markup is None
        replacement = gate.get_pending(CHAT_ID)
        assert replacement.action_id != current.action_id
        assert not replacement.confirm_shown
        assert not replacement.payload.get("send_confirm_message_ids")
        await turn(101, reply_to=reprint)
        assert not recording_backend().attempts

    asyncio.run(run())


def test_instruction_split_at_telegram_limit_is_delivered_whole(send_setup, telegram_turn):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    body = "```" + "x" * 3951 + "\nx"

    async def run():
        pending = await draft(body)
        prompt = pending.payload["confirm_prompt"]
        instruction = prompt.splitlines()[-1]
        original_chunks = telegram_runtime._split_telegram_markdown(prompt, 4000)
        assert original_chunks[-1].endswith("cancel.")
        assert all(instruction not in chunk for chunk in original_chunks)

        await turn(1, "show draft")
        *earlier, closing = sent
        assert earlier
        assert all(len(chunk.text) <= 4000 for chunk in sent)
        assert instruction in closing.text.splitlines()
        assert all(chunk.reply_markup is None for chunk in earlier)
        assert _yes_button(closing) == f"yes:{pending.action_id}"
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [closing.message_id]

        await turn(closing.message_id + 1, reply_to=closing)
        _assert_sent_once(body)

    asyncio.run(run())


@pytest.mark.parametrize(
    "suffix",
    [" thanks", " " + "x" * telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN],
    ids=["same-line", "same-line-split"],
)
def test_same_line_trailing_text_never_binds(send_setup, telegram_turn, suffix):
    """Both variants fail on main, including the real same-line chunk split."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        prompt = pending.payload["confirm_prompt"]
        telegram.chat.return_value = prompt + suffix
        await turn(1, "show draft")
        if suffix.startswith(" x"):
            assert sent[-2].text == prompt.splitlines()[-1]
            assert sent[-1].text == suffix.lstrip()
        assert all(chunk.reply_markup is None for chunk in sent)
        current = gate.get_pending(CHAT_ID)
        assert not current.confirm_shown
        assert not current.payload.get("send_confirm_message_ids")
        assert not current.payload.get("confirm_message_id")
        await turn(150)
        assert not recording_backend().attempts

    asyncio.run(run())


def test_invalid_copy_does_not_block_a_later_complete_copy(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        prompt = pending.payload["confirm_prompt"]
        suffix = "thanks"
        monkeypatch.setattr(telegram_runtime, "TELEGRAM_MAX_MESSAGE_LEN", len(prompt) + len(suffix) + 2)
        telegram.chat.return_value = f"{prompt} {suffix}\n\n{prompt}"
        await turn(1, "show draft")
        invalid, closing = sent
        assert invalid.text == f"{prompt} {suffix}"
        assert invalid.reply_markup is None
        assert closing.text == prompt
        assert _yes_button(closing) == f"yes:{pending.action_id}"
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [closing.message_id]

        await turn(111, reply_to=invalid)
        assert not recording_backend().attempts
        await turn(121, reply_to=closing)
        _assert_sent_once("draft body")

    asyncio.run(run())


def test_trailing_whitespace_still_binds(send_setup, telegram_turn):
    """Passes on main. Blank lines and trailing spaces are allowed."""
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending = await draft()
        telegram.chat.return_value = pending.payload["confirm_prompt"] + "  \n\n\t"
        await turn(1, "show draft")
        (closing,) = sent
        assert gate.get_pending(CHAT_ID).payload["send_confirm_message_ids"] == [closing.message_id]
        await turn(101, reply_to=closing)
        _assert_sent_once("draft body")

    asyncio.run(run())
