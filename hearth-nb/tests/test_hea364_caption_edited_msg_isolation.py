"""Media captions and unverified Telegram edits cannot change approval state."""

import asyncio
import functools
from dataclasses import replace
from itertools import count
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb.app import chat, load_settings
from hearth_nb.approvals import ImpactTag, bind_approval_user_id
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.channels.telegram_batching import merge_inbound_messages
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.schema import SendRequest
from hearth_nb.turn.protocol import HandlerResult
from test_hea323_send_draft_reply import DRAFT, SEND, mailbox  # noqa: F401
from test_hea342_approval_boundaries import CHAT, SENDER, delivered_plan, gate  # noqa: F401
from test_hea53_send_binding import CHAT_ID, send_setup  # noqa: F401


def _sync(fn):
    """Run an async test without pytest-asyncio (the CI hearth-nb venv has none)."""

    @functools.wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return run



@pytest.fixture
def owned_send(send_setup):
    settings, gate, _ = send_setup
    gate.request(
        CHAT_ID,
        action_type="send_outbound_message",
        impact=ImpactTag.OUTBOUND,
        summary="Send the original draft",
        payload={"recipient": "penpal@example.com", "channel": "email", "text": "original draft"},
        user_id=CHAT_ID,
    )
    pending = gate.get_pending(CHAT_ID)
    assert gate.mark_confirm_delivered(
        pending.action_id, chat_id=CHAT_ID, user_id=CHAT_ID, message_ids=[10],
    )
    return settings, gate, gate.get_pending(CHAT_ID)


@pytest.fixture
def media_channel(owned_send, monkeypatch):
    settings, gate, _ = owned_send
    settings = replace(settings, document_qa_enabled=True)
    monkeypatch.setenv("HEARTH_NB_PHOTOS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setattr("hearth_nb.channels.telegram_approvals.approval_gate_for", lambda _: gate)
    monkeypatch.setattr(
        "hearth_nb.photos.pipeline.prepare_photo_turn",
        AsyncMock(return_value=("Recognized photo text.", None)),
    )

    async def download(*, custom_path):
        Path(custom_path).write_text("Synthetic meeting notes.\n", encoding="utf-8")

    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel._app = SimpleNamespace(
        bot=SimpleNamespace(get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download))),
    )
    channel.send = AsyncMock()
    return channel


async def _deliver_caption(channel, caption, *, photo=False, forwarded=False):
    sender = SimpleNamespace(id=int(CHAT_ID))
    message = SimpleNamespace(
        message_id=20, chat_id=int(CHAT_ID), from_user=sender, caption=caption,
        forward_origin=object() if forwarded else None,
    )
    if photo:
        message.photo = [SimpleNamespace(file_id="photo", file_size=30)]
    else:
        message.document = SimpleNamespace(
            file_id="file", file_name="notes.txt", mime_type="text/plain", file_size=30,
        )
    await telegram.accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=sender))
    channel.send.assert_awaited_once()
    return channel.send.await_args.args[0].content


def _assert_send_untouched(gate, pending):
    assert gate.get_pending(CHAT_ID) == pending
    assert not recording_backend().attempts


@_sync
@pytest.mark.parametrize("caption", [
    pytest.param("yes", id="approve"),
    pytest.param("no", id="cancel"),
    pytest.param("Send an email to other@example.com: replacement", id="new-request"),
])
async def test_forwarded_document_caption_cannot_change_pending_send(owned_send, media_channel, caption):
    """Fails on origin/main for cancel and new-request. Approve already passes."""
    _, gate, pending = owned_send
    reply = await _deliver_caption(media_channel, caption, forwarded=True)
    _assert_send_untouched(gate, pending)
    if caption.startswith("Send"):
        assert "Request this action in a text message" in reply


@_sync
@pytest.mark.parametrize("caption", [
    pytest.param("yes:{id}", id="approve"),
    pytest.param("no:{id}", id="cancel"),
    pytest.param("Change it to: replacement text", id="redraft"),
])
async def test_photo_caption_cannot_change_pending_send(owned_send, media_channel, caption):
    """Fails on origin/main for persisted cancel and redraft. Other variants pass."""
    _, gate, pending = owned_send
    await _deliver_caption(media_channel, caption.format(id=pending.action_id), photo=True)
    _assert_send_untouched(gate, pending)


@_sync
@pytest.mark.parametrize("user_id", ["", None], ids=["empty", "missing"])
@pytest.mark.parametrize("text", ["yes", "no", "yes:{id}", "no:{id}", "Change it to: replacement text"])
async def test_prepare_requires_explicit_sender(owned_send, user_id, text):
    """Fails on origin/main. Preparation treats the chat ID as the missing sender."""
    settings, gate, pending = owned_send
    await chat(
        text.format(id=pending.action_id), settings=settings, chat_id=CHAT_ID,
        approval_gate=gate, user_id=user_id,
    )
    _assert_send_untouched(gate, pending)


@_sync
@pytest.mark.parametrize("text", [
    pytest.param("no", id="cancel"),
    pytest.param("Change it to: replacement text", id="redraft"),
])
async def test_forwarded_text_cannot_change_pending_send(owned_send, monkeypatch, text):
    """Fails on the review baseline when a forwarded message can change a draft."""
    settings, gate, pending = owned_send
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr("hearth_nb.turn.pipeline.run_chat_handler_pipeline", AsyncMock(return_value="ok"))
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel.send = AsyncMock()
    sender = SimpleNamespace(id=int(CHAT_ID))
    message = SimpleNamespace(
        chat_id=int(CHAT_ID), message_id=20, from_user=sender, text=text, forward_origin=object(),
    )
    await telegram.accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=sender))
    assert await telegram.dispatch_inbound_once(channel, settings, "")
    _assert_send_untouched(gate, pending)


@_sync
@pytest.mark.parametrize("source", ["forwarded-text", "document-caption"])
async def test_untrusted_turn_cannot_rewrite_saved_mail_draft(mailbox, monkeypatch, source):
    """Both variants rewrite the draft before the guard. On origin/main, only forwarded text fails."""
    settings = replace(load_settings(), document_qa_enabled=True, telegram_allowed_chat_ids=(int(CHAT_ID),))
    gate = approval_gate_for(settings)
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(
        "hearth_nb.turn.handlers.agent_loop.AgentLoopHandler.handle",
        AsyncMock(return_value=HandlerResult(reply="Okay.")),
    )

    sent = []
    message_ids = count(20)
    sender = SimpleNamespace(id=int(CHAT_ID))
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(inline_keyboards=True, rich_messages=False), telegram.MessageBus(), settings,
    )

    async def send_message(*, chat_id, text, **kwargs):
        message = SimpleNamespace(chat_id=chat_id, message_id=next(message_ids), text=text)
        sent.append(message)
        return message

    async def download(*, custom_path):
        Path(custom_path).write_text("Synthetic meeting notes.\n", encoding="utf-8")

    channel._app = SimpleNamespace(bot=SimpleNamespace(
        send_message=send_message, get_file=AsyncMock(return_value=SimpleNamespace(download_to_drive=download)),
    ))
    channel._app_ready.set()

    async def text_turn(text, *, reply_to=None, forwarded=False):
        message = SimpleNamespace(
            chat_id=int(CHAT_ID), message_id=next(message_ids), chat=SimpleNamespace(type="private"),
            from_user=sender, text=text, reply_to_message=reply_to,
            forward_origin=object() if forwarded else None,
        )
        await telegram.accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=sender))
        assert await telegram.dispatch_inbound_once(channel, settings, "")
        return sent[-1]

    assert "Saved a draft" in (await text_turn(DRAFT)).text
    draft_id = next(iter(mailbox.drafts))
    original = mailbox.drafts[draft_id]
    prompt = await text_turn(SEND)
    assert "to proceed" in prompt.text
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None and pending.payload["confirm_shown"]
    assert pending.payload["text"] == original[1]

    if source == "forwarded-text":
        await text_turn("Change the draft to Tuesday works", forwarded=True)
    else:
        message = SimpleNamespace(
            chat_id=int(CHAT_ID), message_id=next(message_ids), from_user=sender,
            caption="Change the draft to remind me about Tuesday",
            document=SimpleNamespace(file_id="file", file_name="notes.txt", mime_type="text/plain", file_size=30),
        )
        await telegram.accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=sender))

    assert mailbox.drafts[draft_id] == original
    _assert_send_untouched(gate, pending)
    assert (await text_turn("yes", reply_to=prompt)).text == "Email sent."
    await text_turn("yes", reply_to=prompt)
    assert [request for _, request in recording_backend().attempts] == [
        SendRequest("sam@example.com", "email", original[1], "Re: Deck review"),
    ]


@_sync
@pytest.mark.parametrize("send_setup", ["legacy"], indirect=True)
@pytest.mark.parametrize("user_id", ["", None], ids=["empty", "missing"])
async def test_senderless_chat_without_gate_cannot_replace_pending_send(owned_send, monkeypatch, user_id):
    """Fails on the review baseline when send is enabled with persisted approvals off."""
    settings, gate, pending = owned_send
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    await chat(
        "Send an email to other@example.com: replacement", settings=settings, chat_id=CHAT_ID,
        user_id=user_id,
    )
    _assert_send_untouched(gate, pending)


@_sync
async def test_unverified_gated_request_cannot_replace_pending_send(owned_send):
    """Fails on the review baseline when the request falls back to the chat ID."""
    _, gate, pending = owned_send
    bind_approval_user_id("")
    gate.request(
        CHAT_ID,
        action_type="send_outbound_message",
        impact=ImpactTag.OUTBOUND,
        summary="Replace draft",
        payload={"recipient": "other@example.com", "channel": "email", "text": "replacement"},
    )
    _assert_send_untouched(gate, pending)


@_sync
async def test_senderless_telegram_turn_does_not_mark_confirmation_delivered(send_setup, monkeypatch):
    """Fails on the review baseline when Telegram records delivery under the draft owner."""
    settings, gate, draft = send_setup
    pending = await draft()
    assert not pending.payload["confirm_shown"]
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(rich_messages=False), telegram.MessageBus(), settings,
    )
    send_message = AsyncMock(return_value=SimpleNamespace(message_id=30))
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()
    await telegram.deliver_turn(
        channel, settings, "",
        telegram.InboundMessage(
            channel="telegram", chat_id=CHAT_ID, sender_id=CHAT_ID, content="show draft",
            metadata={"user_id": None, "message_id": 20},
        ),
    )
    send_message.assert_awaited()
    _assert_send_untouched(gate, pending)


@pytest.mark.parametrize(("metadata", "approval_metadata"), [
    pytest.param({"telegram_forwarded": True}, {"telegram_forwarded": True}, id="forwarded"),
    pytest.param({"user_id": None}, {"user_id": None}, id="senderless"),
])
def test_untrusted_text_cannot_inherit_sender_provenance_through_batching(metadata, approval_metadata):
    """Fails on the review baseline where a batch takes metadata from its first message."""
    first = telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=CHAT_ID, content="first",
        metadata={"user_id": CHAT_ID},
    )
    last = telegram.InboundMessage(
        channel="telegram", chat_id=CHAT_ID, sender_id=CHAT_ID, content="last",
        metadata={"user_id": CHAT_ID, **metadata},
    )
    batch = merge_inbound_messages([first, last])
    assert approval_metadata.items() <= batch.metadata.items()


@_sync
@pytest.mark.parametrize("edit_fields", [
    pytest.param({"forward_origin": object()}, id="forwarded"),
    pytest.param({"photo": [object()], "caption": "yes", "text": None}, id="photo-caption"),
    pytest.param({"document": object(), "caption": "no", "text": None}, id="document-caption"),
    pytest.param({}, id="non-owner-text"),
])
async def test_untrusted_edits_leave_pending_send_untouched(owned_send, monkeypatch, edit_fields):
    """Passes on origin/main. A send draft does not participate in edit invalidation."""
    settings, gate, pending = owned_send
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    monkeypatch.setattr(telegram, "approval_gate_for", lambda _: gate)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel.send = AsyncMock()
    sender = int(CHAT_ID) if edit_fields else int(CHAT_ID) + 1
    edit = SimpleNamespace(**{"chat_id": int(CHAT_ID), "message_id": 10, "text": "yes", **edit_fields})
    await telegram.accept_telegram_update(
        channel, SimpleNamespace(edited_message=edit, effective_user=SimpleNamespace(id=sender)),
    )
    _assert_send_untouched(gate, pending)
    channel.send.assert_not_awaited()


@_sync
@pytest.mark.parametrize(("sender", "edit_fields"), [
    pytest.param(SENDER, {"forward_origin": object()}, id="forward-origin"),
    pytest.param(SENDER, {"forward_from": object()}, id="legacy-forward-from"),
    pytest.param(SENDER, {"api_kwargs": {"forward_date": 123}}, id="legacy-forward-date"),
    pytest.param(SENDER, {"is_automatic_forward": True}, id="automatic-forward"),
    pytest.param(SENDER, {"photo": [object()], "caption": "no", "text": None}, id="photo-caption"),
    pytest.param(SENDER, {"document": object(), "caption": "yes", "text": None}, id="document-caption"),
    pytest.param(SENDER, {"caption": "no", "text": None}, id="other-caption"),
    pytest.param("1003", {}, id="non-owner-with-matching-message-id"),
    pytest.param(SENDER, {}, id="owner-text"),
])
async def test_only_owner_plain_text_edit_can_cancel_browser_action(gate, sender, edit_fields):
    """Fails on origin/main for every untrusted edit. The owner text edit already passes."""
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel.send = AsyncMock()
    approval_id, backend = await delivered_plan(gate)
    before = gate._approval_row_by_id(approval_id)
    edit = SimpleNamespace(**{"chat_id": int(CHAT), "message_id": 10, "text": "yes", **edit_fields})
    await telegram.accept_telegram_update(
        channel, SimpleNamespace(edited_message=edit, effective_user=SimpleNamespace(id=sender)),
    )
    after = gate._approval_row_by_id(approval_id)
    if sender == SENDER and not edit_fields:
        assert after.status == "denied"
    else:
        assert after == before
    backend.perform_action.assert_not_awaited()
    channel.send.assert_not_awaited()
