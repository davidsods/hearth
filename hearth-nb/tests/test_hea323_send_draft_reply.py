"""HEA-323: a saved Mail reply becomes a normal HEA-53 approval."""

from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import timedelta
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
from hearth_nb.secret_redaction import register_exact_secret
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.routing import user_message_is_nb_outbound_send_request
from hearth_nb.send.schema import SendRequest
from test_hea53_send_binding import telegram_turn as send_telegram_turn
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

CHAT_ID = "111"
OWNER_ID = 222
DRAFT = "Reply to Sam saying Thursday works"
SEND = "send that reply"
NO_DRAFT = "There's no draft to send."
STALE_DRAFT = "The Mail draft changed or is unavailable. I did not send anything."
SECRET = "syntheticcredential"


@pytest.fixture
def mailbox(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_NB_MAIL_DRAFT_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", "sam@example.com,jo@example.com")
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
    "Send that reply now.", "send the draft now, please", "send this reply now!",
])
def test_supported_phrases_queue_the_saved_reply(mailbox, phrase):
    settings = load_settings()
    gate = approval_gate_for(settings)
    asyncio.run(chat(DRAFT, chat_id=CHAT_ID, settings=settings, user_id=str(OWNER_ID)))
    draft_id = next(iter(mailbox.drafts))
    body = "Hi Sam,\n\nUpdated in Mail. Contact jo@example.com for details."
    mailbox.drafts[draft_id] = ("1", body)
    assert user_message_is_nb_outbound_send_request(phrase)
    reply = asyncio.run(chat(phrase, chat_id=CHAT_ID, user_id=str(OWNER_ID),
                             settings=replace(settings, intent_router_mode="ollama")))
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
    "don't send that reply now", "send that reply now to Sam", "send that reply later",
    "Send that reply right now.", "please send that reply now",
])
def test_narrow_match(mailbox, phrase):
    assert not user_message_is_nb_outbound_send_request(phrase)


@pytest.mark.parametrize(("scenario", "header_changes"), [
    ("other-chat", {}), ("legacy-ledger", {}), ("deleted", {}), ("edit-timeout", {}),
    ("new-timeout", {}), ("missing-sender", {}), ("missing-addresses", {"to": None}),
    ("multiple", {"to": ["sam@example.com", "jo@example.com"]}),
    ("cc", {"cc": ["jo@example.com"]}), ("bcc", {"bcc": ["jo@example.com"]}),
    ("non-plain", {"to": ["Sam <sam@example.com>"]}),
    ("secret-subject", {"subject": SECRET}), ("secret-address", {"to": [SECRET + "@example.com"]}),
])
def test_unavailable_drafts_do_not_queue_approval(mailbox, monkeypatch, scenario, header_changes):
    draft_chat = "other" if scenario == "other-chat" else CHAT_ID
    asyncio.run(chat(DRAFT, chat_id=draft_chat))
    draft_id = next(iter(mailbox.drafts))
    register_exact_secret(SECRET)
    mailbox.draft_headers[draft_id].update(header_changes)
    if scenario == "legacy-ledger":
        mailbox.draft_ledger[CHAT_ID] = {
            "drafts": {"1": {"draft_id": draft_id}}, "active": "1", "it_until": 0, "send_ready": True,
        }
    elif scenario == "deleted":
        mailbox.drafts.clear()
    elif scenario == "missing-sender":
        assert "couldn't find" in asyncio.run(chat("Reply to Lee saying Hi", chat_id=CHAT_ID))
    elif scenario.endswith("-timeout"):
        monkeypatch.setattr(mailbox, "save_draft", lambda **_: {"error": "timeout"})
        text = "change the draft to Friday works" if scenario == "edit-timeout" else "reply to Jo saying Friday works"
        assert "didn't answer in time" in asyncio.run(chat(text, chat_id=CHAT_ID))
    assert asyncio.run(chat(SEND, chat_id=CHAT_ID)) == NO_DRAFT
    assert approval_gate_for(load_settings()).get_pending(CHAT_ID) is None
    assert not recording_backend().attempts


@pytest.fixture
def send_setup(mailbox, monkeypatch):
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "Okay."}]))
    url, _ = server.start()
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", url)
    settings = replace(load_settings(), telegram_allowed_chat_ids=(int(CHAT_ID),))
    try:
        yield settings, approval_gate_for(settings), None
    finally:
        server.stop()


@pytest.fixture
def telegram_turn(send_telegram_turn, send_setup, monkeypatch):
    run_turn, sent = send_telegram_turn
    monkeypatch.setattr(telegram, "chat", chat)

    async def turn(text, *, sender=OWNER_ID, reply_to=None):
        await run_turn(101 + 10 * len(sent), text, from_id=str(sender), reply_to=reply_to, chat_type="group")
        return sent[-1]

    return turn, send_setup[1]


@pytest.mark.parametrize(("decision", "expected", "header_changes"), [
    ("yes", "Email sent.", {}), ("no", "cancel", {}), ("expired-yes", "expired", {}),
    ("other-sender-yes", "I did not run anything.", {}), ("changed-body", STALE_DRAFT, {}),
    ("changed-subject", STALE_DRAFT, {"subject": "Changed in Mail"}),
    ("changed-recipient", STALE_DRAFT, {"to": ["jo@example.com"]}), ("deleted", STALE_DRAFT, {}),
])
def test_telegram_draft_send_confirmation(mailbox, telegram_turn, monkeypatch, decision, expected, header_changes):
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
            assert (await turn(SEND, sender=OWNER_ID + 1)).text == NO_DRAFT
            assert gate.get_pending(CHAT_ID) is None
            mailbox.draft_headers[next(iter(mailbox.drafts))].update(to=["jo@example.com"], subject="New subject")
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
        draft_id = next(iter(mailbox.drafts))
        mailbox.draft_headers[draft_id].update(header_changes)
        if decision == "deleted":
            mailbox.drafts.clear()
        elif decision == "changed-body":
            mailbox.drafts[draft_id] = ("1", "Changed in Mail.")
        sender = OWNER_ID + 1 if decision == "other-sender-yes" else OWNER_ID
        answer = await turn("no" if decision == "no" else "yes", sender=sender, reply_to=prompt)
        assert expected.lower() in answer.text.lower()

        if decision == "yes":
            assert answer.text == "Email sent."
            await turn("yes", reply_to=prompt)
            assert [req for _, req in backend.attempts] == [
                SendRequest("jo@example.com", "email", "Hi Sam,\n\nFriday works.", "New subject"),
            ]
            assert len(backend.sent_by_key) == 1
        else:
            assert not backend.attempts
        if decision == "other-sender-yes":
            assert gate.get_pending(CHAT_ID) is not None

    asyncio.run(run())


@pytest.mark.parametrize("target", ["active", "earlier", "unknown"])
def test_group_drafts_and_reply_targets(telegram_turn, target):
    turn, gate = telegram_turn

    async def run():
        first = await turn(DRAFT)
        await turn("Reply to Jo saying Later")
        unrelated = await turn("Reply to Sam saying Other words", sender=OWNER_ID + 1)
        reply_to = {"active": None, "earlier": first, "unknown": unrelated}[target]
        answer = await turn(SEND, reply_to=reply_to)
        pending = gate.get_pending(CHAT_ID)
        if target == "unknown":
            assert answer.text == NO_DRAFT
            assert pending is None
        else:
            assert pending is not None
            who, body = ("sam@example.com", "Thursday works.") if target == "earlier" else ("jo@example.com", "Later.")
            assert pending.payload["recipient"] == who
            assert pending.payload["text"].endswith(body)
        assert not recording_backend().attempts

    asyncio.run(run())


@pytest.mark.parametrize(("flag", "phrase"), [
    ("HEARTH_NB_SEND_ENABLED", SEND),
    ("HEARTH_NB_MAIL_DRAFT_ENABLED", SEND),
    ("HEARTH_NB_SEND_ENABLED", "Send that reply now."),
])
def test_flag_off_preserves_route_and_fallback(telegram_turn, monkeypatch, flag, phrase):
    from hearth_nb import intent_router_ollama

    _, gate = telegram_turn
    assert "Saved a draft" in asyncio.run(chat(DRAFT, chat_id=CHAT_ID))
    monkeypatch.setenv(flag, "0")
    classify = AsyncMock(return_value=TurnIntent.QUESTION_NO_TOOLS)
    monkeypatch.setattr(intent_router_ollama, "classify_turn_intent_ollama", classify)
    settings = replace(load_settings(), intent_router_mode="ollama")
    assert not user_message_is_nb_outbound_send_request(phrase)
    route = asyncio.run(resolve_turn_route(phrase, settings))
    assert route.turn_intent == TurnIntent.QUESTION_NO_TOOLS
    classify.assert_awaited_once()
    assert asyncio.run(chat(phrase, chat_id=CHAT_ID, settings=settings)) == "Okay."
    assert gate.get_pending(CHAT_ID) is None
    assert not recording_backend().attempts
