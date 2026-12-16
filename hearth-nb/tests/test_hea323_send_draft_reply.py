"""HEA-323: a saved Mail reply becomes a normal HEA-53 approval."""

from __future__ import annotations

import asyncio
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
from hearth_nb.intent_router import TurnIntent, resolve_turn_route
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
        MailMessageRow("2", "Jo <jo@example.com>", "Schedule", "2026-12-08"),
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
def test_supported_phrases_queue_the_saved_reply(mailbox, phrase):
    settings = load_settings()
    gate = approval_gate_for(settings)
    asyncio.run(chat(DRAFT, chat_id=CHAT_ID, settings=settings, user_id=str(OWNER_ID)))
    draft_id = next(iter(mailbox.drafts))
    body = "Hi Sam,\n\nUpdated in Mail. Contact jo@example.com for details."
    mailbox.drafts[draft_id] = ("1", body)
    assert user_message_is_nb_outbound_send_request(phrase)
    reply = asyncio.run(chat(
        phrase,
        chat_id=CHAT_ID,
        settings=replace(settings, intent_router_mode="ollama"),
        user_id=str(OWNER_ID),
    ))
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None
    assert pending.action_type == "send_outbound_message"
    assert pending.payload["text"] == body
    assert "Updated in Mail." in reply
    assert pending.payload["recipient"] == "sam@example.com"
    assert "Subject: Re: Deck review" in reply
    assert "to proceed" in reply
    assert not recording_backend().attempts


@pytest.mark.parametrize("phrase", [
    "don't send that reply", "send that reply to Sam", '"send the draft"', "send it",
])
def test_narrow_match(mailbox, phrase):
    assert not user_message_is_nb_outbound_send_request(phrase)


@pytest.mark.parametrize("scenario", ["other-chat", "legacy-ledger", "deleted", "edit-timeout", "new-timeout"])
def test_unavailable_drafts_do_not_queue_approval(mailbox, monkeypatch, scenario):
    draft_chat = "other" if scenario == "other-chat" else CHAT_ID
    asyncio.run(chat(DRAFT, chat_id=draft_chat))
    if scenario == "legacy-ledger":
        del mailbox.draft_ledger[CHAT_ID]["drafts"]["1"]["owner_id"]
    elif scenario == "deleted":
        mailbox.drafts.clear()
    elif scenario.endswith("-timeout"):
        monkeypatch.setattr(mailbox, "save_draft", lambda **_: {"error": "timeout"})
        text = "change the draft to Friday works" if scenario == "edit-timeout" else "reply to Jo saying Friday works"
        assert "didn't answer in time" in asyncio.run(chat(text, chat_id=CHAT_ID))

    assert asyncio.run(chat(SEND, chat_id=CHAT_ID)) == "There's no draft to send."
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
def test_telegram_draft_send_confirmation(mailbox, telegram_turn, monkeypatch, decision):
    turn, gate = telegram_turn
    if decision == "yes":
        # Use the on-disk ledger while keeping Mail itself fake.
        del mailbox.draft_ledger

    async def run():
        assert "Saved a draft" in (await turn(DRAFT)).text
        assert "Updated the draft" in (await turn("change it to Friday works")).text
        if decision == "yes":
            ledger = load_settings().data_dir / "mail_drafts.json"
            assert ledger.stat().st_mode & 0o777 == 0o600
            assert "Friday works" not in ledger.read_text()
            assert (await turn(SEND, sender=OWNER_ID + 1)).text == "There's no draft to send."
            assert gate.get_pending(CHAT_ID) is None
        prompt = await turn(SEND)
        assert "to proceed" in prompt.text
        assert "Approval will send a new email" in prompt.text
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
            return
        assert not backend.attempts
        if decision == "other-sender-yes":
            assert "I did not run anything." in answer.text
            assert gate.get_pending(CHAT_ID) is not None
        elif decision == "expired-yes":
            assert "expired" in answer.text.lower()
        else:
            assert "cancel" in answer.text.lower()

    asyncio.run(run())


@pytest.mark.parametrize("flag", ["HEARTH_NB_SEND_ENABLED", "HEARTH_NB_MAIL_DRAFT_ENABLED"])
def test_flag_off_preserves_route_and_fallback(telegram_turn, monkeypatch, flag):
    from hearth_nb import intent_router_ollama

    monkeypatch.setenv(flag, "0")
    classify = AsyncMock(return_value=TurnIntent.QUESTION_NO_TOOLS)
    monkeypatch.setattr(intent_router_ollama, "classify_turn_intent_ollama", classify)
    settings = replace(load_settings(), intent_router_mode="ollama")
    route = asyncio.run(resolve_turn_route(SEND, settings))
    assert route.turn_intent == TurnIntent.QUESTION_NO_TOOLS
    classify.assert_awaited_once()
    assert asyncio.run(chat(SEND, chat_id=CHAT_ID, settings=settings)) == "Okay."
    assert not recording_backend().attempts
