"""HEA-323: a saved Mail reply becomes a normal HEA-53 approval."""

from __future__ import annotations

from dataclasses import replace
from datetime import timedelta
from itertools import count
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from hearth_nb import approvals_store
from hearth_nb.app import chat, load_settings
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.mail.runtime import (
    FakeMailBackend,
    MailMessageRow,
    reset_mail_backend_for_tests,
    set_mail_backend_for_tests,
)
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.routing import user_message_is_nb_outbound_send_request
from hearth_nb.send.schema import SendRequest
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

CHAT_ID = "111"
OWNER_ID = 222
DRAFT = "Reply to Sam saying Thursday works"
SEND = "send that reply"


@pytest.fixture
def mailbox(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_MAIL_DRAFT_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", "sam@example.com")
    monkeypatch.setenv("HEARTH_NB_PERSISTED_APPROVALS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:9/v1")
    fake = FakeMailBackend((
        MailMessageRow("1", "Sam Chen <sam@example.com>", "Re: Deck review", "2026-12-08"),
    ))
    set_mail_backend_for_tests(fake)
    recording_backend().reset()
    try:
        yield fake
    finally:
        reset_mail_backend_for_tests()
        recording_backend().reset()


@pytest.mark.parametrize("phrase", [
    "send that reply", "SEND THAT DRAFT!", "send the reply please.",
    "send the draft, please", "send this reply, please!", "Send this draft?",
])
@pytest.mark.asyncio
async def test_supported_phrases_queue_the_saved_reply(mailbox, phrase):
    settings = load_settings()
    gate = approval_gate_for(settings)
    await chat(DRAFT, chat_id=CHAT_ID, settings=settings)
    assert user_message_is_nb_outbound_send_request(phrase)
    reply = await chat(
        phrase,
        chat_id=CHAT_ID,
        settings=replace(settings, intent_router_mode="ollama"),
        user_id=str(OWNER_ID),
    )
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None
    assert pending.action_type == "send_outbound_message"
    body = next(iter(mailbox.drafts.values()))[1]
    assert body in reply
    assert "Subject: Re: Deck review" in reply
    assert "to proceed" in reply
    assert not recording_backend().attempts


@pytest.mark.parametrize("phrase", [
    "don't send that reply", "send that reply to Sam", '"send the draft"', "send it",
])
def test_narrow_match(mailbox, phrase):
    assert not user_message_is_nb_outbound_send_request(phrase)


@pytest.mark.parametrize("scenario", ["other-chat", "legacy-ledger", "disabled", "edit-timeout"])
@pytest.mark.asyncio
async def test_unavailable_drafts_do_not_queue_approval(mailbox, monkeypatch, scenario):
    draft_chat = "other" if scenario == "other-chat" else CHAT_ID
    await chat(DRAFT, chat_id=draft_chat)
    expected = "There's no draft to send."
    if scenario == "legacy-ledger":
        del mailbox.draft_ledger[CHAT_ID]["drafts"]["1"]["body"]
    elif scenario == "disabled":
        monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "0")
        expected = "Sending email is unavailable."
    elif scenario == "edit-timeout":
        monkeypatch.setattr(mailbox, "save_draft", lambda **_: {"error": "timeout"})
        await chat("change the draft to Friday works", chat_id=CHAT_ID)

    assert await chat(SEND, chat_id=CHAT_ID) == expected
    assert approval_gate_for(load_settings()).get_pending(CHAT_ID) is None
    assert not recording_backend().attempts


@pytest.fixture
def telegram_turn(mailbox, monkeypatch):
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "Okay."}]))
    url, _ = server.start()
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", url)
    settings = replace(load_settings(), telegram_allowed_chat_ids=(int(CHAT_ID),))
    token = "123456789:fake-token"
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(token=token, rich_messages=False), telegram.MessageBus(), settings,
    )
    ids = count(1)
    sent = []

    async def send_message(*, chat_id, text, **kwargs):
        message = SimpleNamespace(chat_id=chat_id, message_id=next(ids), text=text)
        sent.append(message)
        return message

    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=send_message))
    channel._app_ready.set()
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())

    async def turn(text, *, sender=OWNER_ID, reply_to=None):
        user = SimpleNamespace(id=sender)
        message = SimpleNamespace(
            chat_id=int(CHAT_ID),
            chat=SimpleNamespace(type="group"),
            message_id=next(ids),
            from_user=user,
            reply_to_message=reply_to,
            text=text,
        )
        await telegram.accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=user))
        assert await telegram.dispatch_inbound_once(channel, settings, token)
        return sent[-1]

    try:
        yield turn, approval_gate_for(settings)
    finally:
        server.stop()


@pytest.mark.parametrize("decision", ["yes", "no", "expired-yes", "other-sender-yes"])
@pytest.mark.asyncio
async def test_telegram_draft_send_confirmation(mailbox, telegram_turn, monkeypatch, decision):
    turn, gate = telegram_turn
    if decision == "yes":
        # Use the on-disk ledger while keeping Mail itself fake.
        del mailbox.draft_ledger
    assert "Saved a draft" in (await turn(DRAFT)).text
    assert "Updated the draft" in (await turn("change it to Friday works")).text
    prompt = await turn(SEND)
    assert "to proceed" in prompt.text
    assert "Friday works." in prompt.text
    assert gate.get_pending(CHAT_ID) is not None
    backend = recording_backend()
    assert not backend.attempts

    if decision == "expired-yes":
        tomorrow = approvals_store._utc_now() + timedelta(days=2)
        monkeypatch.setattr(approvals_store, "_utc_now", lambda: tomorrow)
    sender = OWNER_ID + 1 if decision == "other-sender-yes" else OWNER_ID
    answer = await turn("no" if decision == "no" else "yes", sender=sender, reply_to=prompt)

    if decision == "yes":
        assert answer.text == "Email sent."
        await turn("yes", reply_to=prompt)
        assert [req for _, req in backend.attempts] == [
            SendRequest("sam@example.com", "email", "Hi Sam,\n\nFriday works.", "Re: Deck review"),
        ]
        assert len(backend.sent_by_key) == 1
    else:
        assert not backend.attempts
        if decision == "other-sender-yes":
            assert "I did not run anything." in answer.text
            assert gate.get_pending(CHAT_ID) is not None
        elif decision == "expired-yes":
            assert "expired" in answer.text.lower()
        else:
            assert "cancel" in answer.text.lower()
