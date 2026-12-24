"""Telegram may only deliver the approval created by the current turn."""

import asyncio
from contextvars import Context
from functools import wraps
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb import send_turn
from hearth_nb.app import HearthSettings
from hearth_nb.approvals import ApprovalGate, ImpactTag, SendApprovalReshow
from hearth_nb.approvals_store import APPLE_NOTES_WRITE_ACTION, ApprovalsStore
from hearth_nb.channels import telegram


CHAT_ID, USER_ID = "101", "202"


def run_async(test):
    @wraps(test)
    def run(*args, **kwargs):
        return asyncio.run(test(*args, **kwargs))

    return run


@pytest.fixture
def approval_setup(tmp_path, monkeypatch):
    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:1/v1", ollama_model="synthetic", ollama_num_ctx=4096,
        ollama_api_key="", ollama_keep_alive="0", ollama_preload_on_startup=False,
        ollama_reasoning_effort=None, data_dir=tmp_path, tracing_enabled=False,
        telegram_allowed_chat_ids=(int(CHAT_ID),),
    )
    store = ApprovalsStore.open(db_path=":memory:")
    gate = ApprovalGate(store)
    monkeypatch.setattr(telegram, "approval_gate_for", lambda _: gate)
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "remember_token_for_traces", Mock())
    yield settings, gate, store
    store._conn.close()


def request_note(gate, title):
    gate.request(
        CHAT_ID, action_type=APPLE_NOTES_WRITE_ACTION, impact=ImpactTag.OUTBOUND,
        summary="Synthetic note request", user_id=USER_ID,
        payload={"operation": "create", "folder": "Fixtures", "title": title, "body": "Test body"},
    )
    return gate.get_pending(CHAT_ID)


def request_send(gate, body):
    gate.request(
        CHAT_ID, action_type="send_outbound_message", impact=ImpactTag.OUTBOUND,
        summary=body, user_id=USER_ID,
        payload={"channel": "email", "recipient": "fixture@example.com", "text": body},
    )
    return gate.get_pending(CHAT_ID)


def bot_channel(settings):
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(inline_keyboards=True, rich_messages=False), telegram.MessageBus(), settings,
    )
    send_message = AsyncMock(return_value=SimpleNamespace(message_id=50))
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    return channel, send_message


@pytest.mark.parametrize("timing", ["single", "before_delivery", "during_send", "unrelated_turn"])
@run_async
async def test_notes_delivery_uses_the_turns_approval_id(approval_setup, monkeypatch, timing):
    settings, gate, store = approval_setup
    chat_lookup = Mock(wraps=gate.get_pending)
    mark = Mock(wraps=gate.mark_confirm_delivered)
    size_check = Mock(wraps=telegram.notes_approval_fits)
    monkeypatch.setattr(gate, "get_pending", chat_lookup)
    monkeypatch.setattr(gate, "mark_confirm_delivered", mark)
    monkeypatch.setattr(telegram, "notes_approval_fits", size_check)
    insert_replacement = asyncio.Event()

    async def concurrent_request():
        await insert_replacement.wait()
        return request_note(gate, "Concurrent request")

    # Start the competing task outside the delivery turn's context.
    competitor = asyncio.create_task(concurrent_request())
    original = None

    async def chat(*_args, **_kwargs):
        nonlocal original
        if timing != "unrelated_turn":
            original = await asyncio.to_thread(request_note, gate, "Original request")
        if timing in {"before_delivery", "unrelated_turn"}:
            insert_replacement.set()
            await competitor
        return "Synthetic turn reply."

    async def send(_outbound):
        if timing == "during_send":
            insert_replacement.set()
            await competitor
            chat_lookup.reset_mock()

    channel = SimpleNamespace(send=AsyncMock(side_effect=send))
    monkeypatch.setattr(telegram, "chat", chat)
    try:
        await telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
            channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="Synthetic request",
        ))
        channel.send.assert_awaited_once()
        outbound = channel.send.await_args.args[0]
        assert "Concurrent request" not in outbound.content

        if timing in {"single", "during_send"}:
            assert original.payload["confirm_prompt"] in outbound.content
            assert outbound.buttons == [[f"yes:{original.action_id}"], [f"no:{original.action_id}"]]
            size_check.assert_called_once_with(outbound.content, None)
        else:
            assert not outbound.buttons
            size_check.assert_not_called()
            expected = "That approval changed." if timing == "before_delivery" else "Synthetic turn reply."
            assert outbound.content.startswith(expected)

        if timing == "single":
            mark.assert_called_once_with(original.action_id, chat_id=CHAT_ID, user_id=USER_ID, message_ids=None)
            assert store.get_by_id(original.action_id).extra["confirm_delivered_at"]
        else:
            mark.assert_not_called()
            if timing == "during_send":
                chat_lookup.assert_not_called()
            replacement = competitor.result()
            assert not store.get_by_id(replacement.action_id).extra.get("confirm_delivered_at")
            if original:
                assert original.action_id != replacement.action_id
                assert not store.get_by_id(original.action_id).extra.get("confirm_delivered_at")
    finally:
        if not competitor.done():
            competitor.cancel()
            await asyncio.gather(competitor, return_exceptions=True)


@run_async
async def test_yes_cannot_deliver_a_send_approval_inserted_during_turn(approval_setup, monkeypatch):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    initial_check_done = asyncio.Event()

    async def request_concurrent_draft():
        await initial_check_done.wait()
        return request_send(gate, "Synthetic send draft")

    competitor = asyncio.create_task(request_concurrent_draft())

    async def insert_concurrent_draft(*_args, **_kwargs):
        initial_check_done.set()
        await competitor

    reshow = None
    real_chat = telegram.chat

    async def chat(*args, **kwargs):
        nonlocal reshow
        reshow = await real_chat(*args, **kwargs)
        return reshow

    monkeypatch.setattr(telegram, "ensure_reminder_delivery", insert_concurrent_draft)
    monkeypatch.setattr(telegram, "chat", chat)
    try:
        await telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
            channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="yes", metadata={"message_id": 1},
        ))
        assert competitor.done()
        replacement = competitor.result()
    finally:
        if not competitor.done():
            competitor.cancel()
            await asyncio.gather(competitor, return_exceptions=True)

    # HEA-465: the unseen draft is no longer quoted back at all.
    assert reshow == telegram._APPROVAL_CHANGED_MESSAGE
    assert gate.get_pending(CHAT_ID).action_id == replacement.action_id
    row = store.get_by_id(replacement.action_id)
    assert not row.extra.get("confirm_delivered_at")
    assert not row.extra.get("send_confirm_message_ids")
    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["text"].startswith("That approval changed.")
    assert send_message.await_args.kwargs["reply_markup"] is None


@run_async
async def test_replaced_notes_preview_is_not_sent_after_telegram_becomes_ready(approval_setup, monkeypatch):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._running = True
    waiting = asyncio.Event()
    wait_for_app = channel._wait_for_app
    original = None

    async def chat(*_args, **_kwargs):
        nonlocal original
        original = request_note(gate, "Original request")
        return "Synthetic turn reply."

    async def signal_wait():
        waiting.set()
        return await wait_for_app()

    monkeypatch.setattr(telegram, "chat", chat)
    monkeypatch.setattr(channel, "_wait_for_app", signal_wait)
    turn = asyncio.create_task(telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="Synthetic request",
    )))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=1)
        send_message.assert_not_awaited()
        replacement = request_note(gate, "Concurrent request")
        assert replacement.action_id != original.action_id
        channel._app_ready.set()
        await turn

        send_message.assert_not_awaited()
        assert gate.get_pending(CHAT_ID).action_id == replacement.action_id
        for pending in (original, replacement):
            assert not store.get_by_id(pending.action_id).extra.get("confirm_delivered_at")
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)


@run_async
async def test_old_send_button_cannot_deliver_the_replacement(approval_setup, monkeypatch):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    executor = Mock()
    gate.register_executor("send_outbound_message", executor)

    original = request_send(gate, "Original draft")
    assert gate.mark_confirm_delivered(original.action_id, chat_id=CHAT_ID, user_id=USER_ID, message_ids=[12])
    replacement = request_send(gate, "Replacement draft")
    query = SimpleNamespace(
        data=f"yes:{original.action_id}",
        message=SimpleNamespace(chat_id=int(CHAT_ID), message_id=12),
        answer=AsyncMock(),
        edit_message_reply_markup=AsyncMock(),
    )
    await channel._on_callback_query(
        SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=int(USER_ID))), None,
    )

    query.answer.assert_awaited_once()
    executor.assert_not_called()
    assert gate.get_pending(CHAT_ID).action_id == replacement.action_id
    assert store.get_by_id(original.action_id).extra["send_confirm_message_ids"] == [12]
    assert not store.get_by_id(replacement.action_id).extra.get("confirm_delivered_at")
    assert not store.get_by_id(replacement.action_id).extra.get("send_confirm_message_ids")
    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["text"].startswith("That approval changed.")
    assert send_message.await_args.kwargs["reply_markup"] is None


@pytest.mark.parametrize("replace_draft", [False, True], ids=["single", "replaced"])
@run_async
async def test_send_preview_checks_pending_after_telegram_becomes_ready(approval_setup, monkeypatch, replace_draft):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._running = True
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    waiting = asyncio.Event()
    wait_for_app = channel._wait_for_app
    original = None

    async def chat(*_args, **_kwargs):
        nonlocal original
        original = request_send(gate, "Original draft")
        return original.payload["confirm_prompt"]

    async def signal_wait():
        waiting.set()
        return await wait_for_app()

    monkeypatch.setattr(telegram, "chat", chat)
    monkeypatch.setattr(channel, "_wait_for_app", signal_wait)
    turn = asyncio.create_task(telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="Synthetic request",
    )))
    try:
        await asyncio.wait_for(waiting.wait(), timeout=1)
        send_message.assert_not_awaited()
        if replace_draft:
            replacement = request_send(gate, "Replacement draft")
            assert replacement.action_id != original.action_id
        channel._app_ready.set()
        await turn

        original_receipt = store.get_by_id(original.action_id).extra
        if replace_draft:
            send_message.assert_not_awaited()
            assert gate.get_pending(CHAT_ID).action_id == replacement.action_id
            for receipt in (original_receipt, store.get_by_id(replacement.action_id).extra):
                assert not receipt.get("confirm_delivered_at")
                assert not receipt.get("send_confirm_message_ids")
        else:
            send_message.assert_awaited_once()
            assert send_message.await_args.kwargs["text"] == original.payload["confirm_prompt"]
            assert original_receipt["confirm_delivered_at"]
            assert original_receipt["send_confirm_message_ids"] == [50]
    finally:
        if not turn.done():
            turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)


@run_async
async def test_yes_cannot_deliver_a_notes_preview_inserted_during_turn(approval_setup, monkeypatch):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()
    initial_check_done = asyncio.Event()
    notes_approval_fits = telegram.notes_approval_fits
    size_check = Mock(wraps=notes_approval_fits)
    monkeypatch.setattr(telegram, "notes_approval_fits", size_check)

    async def request_concurrent_note():
        await initial_check_done.wait()
        return request_note(gate, "Concurrent Notes preview " + "x" * 4500)

    competitor = asyncio.create_task(request_concurrent_note())

    async def insert_concurrent_note(*_args, **_kwargs):
        initial_check_done.set()
        await competitor

    prepared_reply = None
    real_chat = telegram.chat

    async def chat(*args, **kwargs):
        nonlocal prepared_reply
        prepared_reply = await real_chat(*args, **kwargs)
        return prepared_reply

    monkeypatch.setattr(telegram, "ensure_reminder_delivery", insert_concurrent_note)
    monkeypatch.setattr(telegram, "chat", chat)
    try:
        await telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
            channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="yes", metadata={"message_id": 1},
        ))
        replacement = competitor.result()
    finally:
        if not competitor.done():
            competitor.cancel()
            await asyncio.gather(competitor, return_exceptions=True)

    # HEA-465: the unseen preview is no longer quoted back at all.
    assert prepared_reply == telegram._APPROVAL_CHANGED_MESSAGE
    assert not notes_approval_fits(replacement.payload["confirm_prompt"])
    size_check.assert_not_called()
    assert gate.get_pending(CHAT_ID).action_id == replacement.action_id
    assert not store.get_by_id(replacement.action_id).extra.get("confirm_delivered_at")
    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["text"].startswith("That approval changed.")
    assert send_message.await_args.kwargs["reply_markup"] is None


@run_async
async def test_send_edit_superseded_before_fast_path_delivery(approval_setup, monkeypatch):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    request_send(gate, "Original draft")
    real_redraft = send_turn.redraft_pending_send_from_edit
    edited = replacement = None

    async def redraft(*args, **kwargs):
        nonlocal edited, replacement
        prompt = await real_redraft(*args, **kwargs)
        edited = gate.get_pending(CHAT_ID)
        assert "Friday works" in prompt and prompt == edited.payload["confirm_prompt"]
        replacement = await asyncio.create_task(
            asyncio.to_thread(request_send, gate, "Concurrent draft"), context=Context(),
        )
        return prompt

    monkeypatch.setattr(send_turn, "redraft_pending_send_from_edit", redraft)
    await telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="Change it to: Friday works",
    ))

    assert gate.get_pending(CHAT_ID).action_id == replacement.action_id != edited.action_id
    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["text"] == telegram._APPROVAL_CHANGED_MESSAGE
    assert send_message.await_args.kwargs["reply_markup"] is None
    for pending in (edited, replacement):
        receipt = store.get_by_id(pending.action_id).extra
        assert not receipt.get("confirm_delivered_at")
        assert not receipt.get("send_confirm_message_ids")


@run_async
async def test_unrelated_chat_turn_does_not_attach_an_initial_notes_preview(approval_setup, monkeypatch):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel._app_ready.set()
    pending = await asyncio.to_thread(request_note, gate, "Concurrent Notes request")
    chat = AsyncMock(return_value="Synthetic unrelated reply.")
    monkeypatch.setattr(telegram, "chat", chat)
    await telegram.deliver_turn(channel, settings, "", telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=USER_ID, content="Unrelated forwarded text",
        metadata={"telegram_forwarded": True},
    ))

    chat.assert_awaited_once()
    send_message.assert_awaited_once()
    assert send_message.await_args.kwargs["text"] == "Synthetic unrelated reply."
    assert send_message.await_args.kwargs["reply_markup"] is None
    assert not store.get_by_id(pending.action_id).extra.get("confirm_delivered_at")


@pytest.mark.parametrize("mode", ["literal", "markdown", "typed_reply"])
@run_async
async def test_superseded_calendar_preview_is_dropped_before_send(approval_setup, monkeypatch, mode):
    settings, gate, store = approval_setup
    channel, send_message = bot_channel(settings)
    channel.config.inline_keyboards = mode != "typed_reply"
    channel._app_ready.set()
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")

    def request_calendar(title):
        gate.request(
            CHAT_ID, action_type="create_event", impact=ImpactTag.OUTBOUND,
            summary=title, user_id=USER_ID, payload={"title": title, "start": "2026-12-30T15:00:00Z"},
        )
        return gate.get_pending(CHAT_ID)

    original = request_calendar("Original event")
    prompt = original.payload["confirm_prompt"]
    outbound = telegram.OutboundMessage(
        channel="telegram", chat_id=CHAT_ID, content=prompt,
        buttons=telegram.approval_buttons_for_pending(original),
    )
    if mode == "markdown":
        outbound.content = "**Calendar event preview**"
    else:
        outbound.content += "\n\n" + "x" * telegram.telegram_runtime.TELEGRAM_MAX_MESSAGE_LEN

    replacement = None

    async def supersede():
        nonlocal replacement
        if replacement is None:
            replacement = request_calendar("Concurrent event")

    if mode == "markdown":
        wait_for_app = channel._wait_for_app

        async def wait_after_superseding():
            await supersede()
            return await wait_for_app()

        monkeypatch.setattr(channel, "_wait_for_app", wait_after_superseding)
    else:
        call_with_retry = channel._call_with_retry

        async def retry_after_superseding(send, **kwargs):
            await supersede()
            return await call_with_retry(send, **kwargs)

        monkeypatch.setattr(channel, "_call_with_retry", retry_after_superseding)

    targets = Mock(wraps=telegram._calendar_typed_reply_targets)
    monkeypatch.setattr(telegram, "_calendar_typed_reply_targets", targets)
    token = telegram._TELEGRAM_DELIVERY_GATE.set(gate)
    try:
        receipts = await telegram._send_recording_calendar_confirms(
            channel, outbound, original.action_id, pending=original, user_id=USER_ID,
        )
    finally:
        telegram._TELEGRAM_DELIVERY_GATE.reset(token)

    assert gate.get_pending(CHAT_ID).action_id == replacement.action_id != original.action_id
    send_message.assert_not_awaited()
    targets.assert_not_called()
    assert receipts == []
    for pending in (original, replacement):
        receipt = store.get_by_id(pending.action_id).extra
        assert not receipt.get("confirm_delivered_at")
        assert not receipt.get("send_confirm_message_ids")
        assert not receipt.get("confirm_message_id")
        assert not receipt.get("calendar_typed_reply_message_ids")
