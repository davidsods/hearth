"""Synthetic iMessage admission, conversation routing, and approval delivery."""

import asyncio
from dataclasses import replace

from hearth_nb.app import load_settings
from hearth_nb.approvals import pending_confirm_delivered
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.contacts.runtime import (
    ContactCard,
    FakeContactsBackend,
    reset_contacts_backend_for_tests,
    set_contacts_backend_for_tests,
)
from hearth_nb.send.backend import recording_backend

SENDER = "+12025550101"
RECIPIENT = "+12025550102"
CHAT = f"imessage:{SENDER}"
BODY = "The rehearsal starts at noon."


def configure(monkeypatch, tmp_path):
    for name, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_HEARTH_DB": str(tmp_path / "hearth.db"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:9/v1",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_NB_SEND_ENABLED": "1",
        "HEARTH_NB_SEND_BACKEND": "recording",
        "HEARTH_NB_SEND_ALLOWED_RECIPIENTS": RECIPIENT,
        "HEARTH_NB_CONTACTS_ENABLED": "1",
        "HEARTH_NB_CONTACT_MESSAGE_DRAFT_ENABLED": "1",
        "HEARTH_NB_PERSISTED_APPROVALS_ENABLED": "1",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.delenv("HEARTH_EGRESS_EVAL_MODE", raising=False)
    return load_settings()


def test_imessage_text_request_cannot_send_without_a_delivered_preview(monkeypatch, tmp_path):
    from hearth_nb.channels.imessage import IMessageEnvelope, receive_imessage

    settings = configure(monkeypatch, tmp_path)
    gate = approval_gate_for(settings)
    recorder = recording_backend()
    recorder.reset()
    set_contacts_backend_for_tests(
        FakeContactsBackend((ContactCard("fixture", "Sam Example", phones=(RECIPIENT,)),))
    )
    deliveries = []

    async def record_reply(handle, text):
        deliveries.append((handle, text))

    async def turn(text):
        await receive_imessage(
            IMessageEnvelope(SENDER, text),
            settings=settings,
            allowed_handles=frozenset({SENDER}),
            send_reply=record_reply,
        )
        handle, reply = deliveries.pop()
        assert handle == SENDER
        assert "Approval previews are unavailable" in reply
        assert RECIPIENT not in reply and BODY not in reply

    async def exchange():
        await turn(f"Text Sam saying {BODY}")
        pending = gate.get_pending(CHAT)
        assert pending is not None
        assert pending.payload["recipient"] == RECIPIENT and pending.payload["text"] == BODY
        assert not pending_confirm_delivered(pending)

        await turn("yes")
        await turn(f"yes:{pending.action_id}")
        assert not recorder.attempts
        still_pending = gate.get_pending(CHAT)
        assert still_pending is not None and still_pending.action_id == pending.action_id
        assert not pending_confirm_delivered(still_pending)

    try:
        asyncio.run(exchange())
    finally:
        reset_contacts_backend_for_tests()
        recorder.reset()


def test_imessage_admission_and_reply_destination(monkeypatch, tmp_path):
    from hearth_nb.channels.imessage import IMessageEnvelope, receive_imessage
    from hearth_nb.eval_recorded_reply import EvalRecordedStep, arm_eval_script, reset_eval_script
    from hearth_nb.thread_history import ThreadHistory

    settings = replace(configure(monkeypatch, tmp_path), thread_history_enabled=True)
    monkeypatch.setenv("HEARTH_EGRESS_EVAL_MODE", "1")
    inbound = IMessageEnvelope(SENDER, f"Write a greeting for {RECIPIENT}.")
    deliveries = []

    async def record_reply(handle, text):
        deliveries.append((handle, text))

    async def exchange():
        for envelope, allowlist in (
            (inbound, None),
            (inbound, frozenset()),
            (replace(inbound, sender_handle=RECIPIENT), frozenset({SENDER})),
            (replace(inbound, is_group=True), frozenset({SENDER})),
            (replace(inbound, is_from_me=True), frozenset({SENDER})),
        ):
            await receive_imessage(envelope, settings=settings, allowed_handles=allowlist, send_reply=record_reply)
        assert not deliveries
        assert not (settings.data_dir / "nb").exists()

        token = arm_eval_script([EvalRecordedStep(content=f"Hello, {RECIPIENT}!")])
        try:
            await receive_imessage(
                inbound, settings=settings, allowed_handles=frozenset({SENDER}), send_reply=record_reply
            )
        finally:
            reset_eval_script(token)
        assert deliveries == [(SENDER, f"Hello, {RECIPIENT}!")]
        history = ThreadHistory(settings.data_dir / "nb", CHAT, settings.ollama_num_ctx)
        assert history.messages(4096) == [
            {"role": "user", "content": inbound.text},
            {"role": "assistant", "content": f"Hello, {RECIPIENT}!"},
        ]

    asyncio.run(exchange())
