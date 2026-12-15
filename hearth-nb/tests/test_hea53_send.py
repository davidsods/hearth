"""HEA-53: outbound send only after explicit yes."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("hearth_daemon")

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.send.backend import MailAppSendBackend, recording_backend
from hearth_nb.send.delivery import NEEDS_APPROVAL_MESSAGE, deliver_outbound
from hearth_nb.send.delivery_approval import (
    _record_send_delivery_claim,
    mint_send_delivery_token_for_claimed_approval,
    payload_hash_for_tool_args,
)
from hearth_nb.send.privacy import SEND_TRACE_REPLY, SEND_TRACE_USER_MESSAGE
from hearth_nb.send.flags import HEARTH_NB_SEND_ENABLED_ENV, nb_send_enabled
from hearth_nb.send.schema import SendValidationError, parse_send_request
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import wrap_tool
from approval_test_helpers import simulate_confirm_prompt_delivered_for_test


@pytest.fixture(autouse=True)
def _recording_backend(tmp_path: Path) -> None:
    import os

    os.environ.setdefault("HEARTH_DATA_DIR", str(tmp_path / "data"))
    recording_backend().reset()
    yield
    recording_backend().reset()


def test_flag_off_tool_pool_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_SEND_ENABLED_ENV, raising=False)
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "0")
    assert nb_send_enabled() is False
    names = {t.name for t in build_hearth_tool_pool()}
    assert "send_outbound_message" not in names


def test_flag_on_registers_send_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    names = {t.name for t in build_hearth_tool_pool()}
    assert "send_outbound_message" in names


def test_schema_rejects_invalid_channel() -> None:
    with pytest.raises(SendValidationError):
        parse_send_request(recipient="sam@example.com", channel="sms", text="hi")


@pytest.mark.asyncio
async def test_draft_then_yes_sends_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    bind_approval_user_id("u1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53",
        impact=ImpactTag.OUTBOUND,
    )
    out = await wrapped.execute(
        recipient="Sam",
        channel="telegram_contact",
        text="I'm running late",
    )
    assert "APPROVAL_REQUIRED" in str(out)
    assert gate.has_pending("hea53")
    assert len(recording_backend().sent_by_key) == 0

    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53", reply=str(out), user_id="u1"
    )
    reply = gate.handle_user_reply("hea53", "yes", user_id="u1")
    assert reply is not None
    assert "sent" in reply.lower()
    assert len(recording_backend().sent_by_key) == 1
    assert not gate.has_pending("hea53")

    again = gate.handle_user_reply("hea53", "yes", user_id="u1")
    assert again is None or "not" in (again or "").lower() or "forged" in (again or "").lower()
    assert len(recording_backend().sent_by_key) == 1


@pytest.mark.asyncio
async def test_persisted_draft_then_yes_sends_once(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.store.db import resolve_hearth_db_path

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("u1")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-persisted",
        impact=ImpactTag.OUTBOUND,
    )
    out = await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="hello from persisted gate",
    )
    assert "APPROVAL_REQUIRED" in str(out)
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-persisted", reply=str(out), user_id="u1"
    )

    async def yes_inside_running_loop() -> str | None:
        return gate.handle_user_reply("hea53-persisted", "yes", user_id="u1")

    reply = await yes_inside_running_loop()
    assert reply is not None
    assert "sent" in reply.lower()
    assert len(recording_backend().sent_by_key) == 1


@pytest.mark.asyncio
async def test_bound_yes_to_superseded_send_draft_does_not_deliver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.store.db import resolve_hearth_db_path

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("u1")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-stale",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="first body",
    )
    first = gate.get_pending("hea53-stale")
    assert first is not None
    stale_id = first.action_id
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="second body",
    )
    pending = gate.get_pending("hea53-stale")
    assert pending is not None
    assert pending.action_id != stale_id
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-stale", user_id="u1"
    )
    reply = gate.handle_user_reply(
        "hea53-stale", f"yes:{stale_id}", user_id="u1"
    )
    assert reply is not None
    assert "no longer valid" in reply.lower() or "not" in reply.lower()
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_yes_with_no_pending_send_does_not_deliver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap-none.db"))
    assert gate.handle_user_reply("hea53-none", "yes", user_id="u1") is None
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_expired_send_approval_yes_does_not_deliver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from datetime import datetime, timedelta, timezone

    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.store.db import resolve_hearth_db_path

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("u1")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-expired",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="too late",
    )
    pending = gate.get_pending("hea53-expired")
    assert pending is not None
    expired_at = (datetime.now(timezone.utc) - timedelta(seconds=60)).isoformat()
    gate.store._conn.execute(
        "UPDATE approvals SET expires_at=? WHERE id=?",
        (expired_at, pending.action_id),
    )
    gate.store._conn.commit()
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-expired", user_id="u1"
    )
    reply = gate.handle_user_reply("hea53-expired", "yes", user_id="u1")
    assert reply is not None
    assert "expired" in reply.lower()
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_draft_then_no_does_not_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-no",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient="Sam",
        channel="telegram_contact",
        text="ping",
    )
    reply = gate.handle_user_reply("hea53-no", "no", user_id="u1")
    assert reply is not None
    assert "not" in reply.lower() or "denied" in reply.lower() or "cancel" in reply.lower()
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_ambiguous_reply_does_not_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-maybe",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(recipient="Sam", channel="telegram_contact", text="late")
    reply = gate.handle_user_reply("hea53-maybe", "maybe later", user_id="u1")
    assert reply is not None
    assert gate.has_pending("hea53-maybe")
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_edit_restarts_confirmation(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-edit",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(recipient="Sam", channel="telegram_contact", text="late")
    first = gate.get_pending("hea53-edit")
    assert first is not None
    await wrapped.execute(recipient="Sam", channel="telegram_contact", text="ten minutes late")
    second = gate.get_pending("hea53-edit")
    assert second is not None
    assert second.payload.get("text") == "ten minutes late"


@pytest.mark.asyncio
async def test_backend_failure_honest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    bind_approval_user_id("u1")
    recording_backend().fail_next = True
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-fail",
        impact=ImpactTag.OUTBOUND,
    )
    fail_out = await wrapped.execute(
        recipient="jordan@example.com", channel="email", text="ping"
    )
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-fail", reply=str(fail_out), user_id="u1"
    )
    reply = gate.handle_user_reply("hea53-fail", "yes", user_id="u1")
    assert reply is not None
    assert "could not" in reply.lower() or "failure" in reply.lower()
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_inner_tool_without_approval_token_never_delivers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    out = await SendOutboundMessageTool().execute(
        recipient="jordan@example.com",
        channel="email",
        text="hi",
    )
    assert NEEDS_APPROVAL_MESSAGE.lower() in str(out).lower()
    assert len(recording_backend().attempts) == 0


@pytest.mark.asyncio
async def test_allowlist_blocks_unknown_recipient_after_approval_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", "sam@example.com")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-allow",
        impact=ImpactTag.OUTBOUND,
    )
    allow_out = await wrapped.execute(
        recipient="other@example.com", channel="email", text="hi"
    )
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-allow", reply=str(allow_out), user_id="u1"
    )
    reply = gate.handle_user_reply("hea53-allow", "yes", user_id="u1")
    assert reply is not None
    assert "allow-list" in reply.lower()
    assert len(recording_backend().attempts) == 0


def test_routing_text_sam_phrase(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.intent_router import TurnIntent, classify_turn_intent

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    assert classify_turn_intent("Text Sam that I'm running late") == TurnIntent.GATED_SEND


@pytest.mark.parametrize(
    "user_line",
    [
        "Send an email to friend@example.com: Hearth send test 1",
        "Email friend@example.com that Hearth send test 1",
    ],
)
def test_email_phrasings_route_gated_send_when_enabled(
    monkeypatch: pytest.MonkeyPatch, user_line: str
) -> None:
    from hearth_nb.intent_router import TurnIntent, classify_turn_intent

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    assert classify_turn_intent(user_line) == TurnIntent.GATED_SEND


@pytest.mark.parametrize(
    "user_line",
    [
        "Send an email to friend@example.com: Hearth send test 1",
        "Email friend@example.com that Hearth send test 1",
    ],
)
def test_email_phrasings_route_stub_when_send_disabled(
    monkeypatch: pytest.MonkeyPatch, user_line: str
) -> None:
    from hearth_nb.intent_router import TurnIntent, classify_turn_intent

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "0")
    assert classify_turn_intent(user_line) == TurnIntent.STUB_CAPABILITY


def test_stub_template_skips_outbound_email_when_send_enabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.action_verify import stub_capability_template

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    line = "Send an email to friend@example.com: Hearth send test 1"
    assert stub_capability_template(line) is None


@pytest.mark.asyncio
async def test_deterministic_send_email_shows_draft_without_sending(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    user_line = "Send an email to friend@example.com: Hearth send test 1"
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        reply = await chat(user_line, chat_id="hea53-email-draft")

        assert server.state.chat_requests == []
        assert len(recording_backend().sent_by_key) == 0
        assert "approval" in reply.lower() or "yes" in reply.lower()
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_send_email_edit_phrase_redrafts_via_chat(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, bind_approval_user_id
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-edit.db"))
        owner_token = bind_approval_user_id("owner-user")

        await chat(
            "Email friend@example.com that first draft body",
            chat_id="hea53-edit-chat",
            approval_gate=gate,
            user_id="owner-user",
        )
        await chat(
            "change it to: second draft body",
            chat_id="hea53-edit-chat",
            approval_gate=gate,
            user_id="owner-user",
        )
        pending = gate.get_pending("hea53-edit-chat")
        assert pending is not None
        assert pending.payload.get("text") == "second draft body"
        assert len(recording_backend().sent_by_key) == 0
        from hearth_nb.approvals import _APPROVAL_USER_ID

        _APPROVAL_USER_ID.reset(owner_token)
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_non_owner_message_while_send_pending_is_not_edit_denied(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, bind_approval_user_id
    from hearth_nb.send_turn import MSG_SEND_EDIT_DENIED
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-chat.db"))
        bind_approval_user_id("owner-user")

        await chat(
            "Email friend@example.com that hold while I ask",
            chat_id="hea53-pending-chat",
            approval_gate=gate,
            user_id="owner-user",
        )
        bind_approval_user_id("intruder-user")
        reply = await chat(
            "What is the capital of France?",
            chat_id="hea53-pending-chat",
            approval_gate=gate,
            user_id="intruder-user",
        )
        assert MSG_SEND_EDIT_DENIED not in (reply or "")
        assert "yes" in (reply or "").lower() or "approval" in (reply or "").lower()
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_edit_then_yes_sends_once_to_expected_recipient(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, bind_approval_user_id
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-yes.db"))
        bind_approval_user_id("owner-user")

        await chat(
            "Email friend@example.com that first body",
            chat_id="hea53-edit-yes",
            approval_gate=gate,
            user_id="owner-user",
        )
        await chat(
            "change it to: delivered body",
            chat_id="hea53-edit-yes",
            approval_gate=gate,
            user_id="owner-user",
        )
        await chat("yes", chat_id="hea53-edit-yes", approval_gate=gate, user_id="owner-user")

        sent = recording_backend().sent_by_key
        assert len(sent) == 1
        only = next(iter(sent.values()))
        assert only.text == "delivered body"
        assert "friend@example.com" in only.recipient
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_non_owner_yes_after_send_draft_is_refused(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, bind_approval_user_id
    from hearth_nb.send_turn import MSG_SEND_APPROVAL_OWNER_ONLY
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-intruder-yes.db"))
        bind_approval_user_id("owner-user")

        await chat(
            "Send an email to friend@example.com: do not send via intruder",
            chat_id="hea53-intruder-yes",
            approval_gate=gate,
            user_id="owner-user",
        )
        bind_approval_user_id("intruder-user")
        reply = await chat(
            "yes",
            chat_id="hea53-intruder-yes",
            approval_gate=gate,
            user_id="intruder-user",
        )
        assert reply == MSG_SEND_APPROVAL_OWNER_ONLY
        assert len(recording_backend().sent_by_key) == 0
    finally:
        server.stop()


@pytest.mark.parametrize("send_flag", ["0", "1"])
@pytest.mark.asyncio
async def test_ordinary_chat_keeps_raw_history_when_send_flag_varies(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    send_flag: str,
) -> None:
    from hearth_nb.app import chat
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    visible = "ordinary-history-token-Paris"
    user_line = f"What is the capital of France? Reply with exactly: {visible}"
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": visible}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, send_flag)
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.setenv("HEARTH_TRACING", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id=f"hea53-ordinary-{send_flag}")

        history_blob = _history_blob(tmp_path, f"hea53-ordinary-{send_flag}")
        assert visible in history_blob
        assert user_line in history_blob
        from hearth_nb.send.privacy import SEND_TRACE_USER_MESSAGE

        assert SEND_TRACE_USER_MESSAGE not in history_blob
        assert visible in _trace_user_message(tmp_path)
        assert user_line in _trace_user_message(tmp_path)
        assert SEND_TRACE_USER_MESSAGE not in _trace_user_message(tmp_path)
    finally:
        server.stop()


def test_telegram_deliver_turn_binds_approval_user_context_var() -> None:
    import inspect

    from hearth_nb.channels import telegram as tg_mod

    source = inspect.getsource(tg_mod.deliver_turn)
    assert "bind_approval_user_id" in source
    assert "user_id=approval_user_id" in source


@pytest.mark.asyncio
async def test_telegram_pending_send_edit_redrafts_draft(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dataclasses import dataclass

    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.app import HearthSettings
    from hearth_nb.channels.telegram import _deliver_turn_body
    from hearth_nb.store.db import resolve_hearth_db_path
    from nanobot.bus.events import InboundMessage, OutboundMessage

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("owner-user")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="tg-edit",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="first body",
    )

    sent: list[OutboundMessage] = []

    @dataclass
    class _StubChannel:
        bus: object = None

        async def send(self, msg: OutboundMessage) -> None:
            sent.append(msg)

    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )
    channel = _StubChannel()
    msg = InboundMessage(
        channel="telegram",
        sender_id="tg-edit",
        chat_id="tg-edit",
        content="change it to: test 2",
        metadata={"user_id": "owner-user"},
    )
    await _deliver_turn_body(
        channel,  # type: ignore[arg-type]
        settings,
        "fake-token",
        msg,
        gate=gate,
        chat_id="tg-edit",
        meta=dict(msg.metadata or {}),
        approval_user_id="owner-user",
        integrity_out=None,
        prior_messages=None,
    )
    pending = gate.get_pending("tg-edit")
    assert pending is not None
    assert pending.payload.get("text") == "test 2"
    assert sent and "approval" in sent[-1].content.lower()


def test_compound_email_and_reminder_still_requests_stub_capability(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.intent_router import TurnIntent, classify_turn_intent
    from hearth_nb.turn_policy import user_message_requests_stub_capability

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    line = "Email friend@example.com that lunch and remind me at 5"
    assert user_message_requests_stub_capability(line)
    assert classify_turn_intent(line) == TurnIntent.STUB_CAPABILITY


@pytest.mark.asyncio
async def test_compound_email_reminder_stub_chat_redacts_send_phrase_in_history_and_trace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "compound-stub-victim@example.com"
    secret_body = "lunch body must not persist on stub compound turn"
    user_line = f"Email {secret_addr} that {secret_body} and remind me at 5"
    echo_reply = f"Sure, I will email {secret_addr} about {secret_body}."
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": echo_reply}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.setenv("HEARTH_TRACING", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-compound-stub")

        history_blob = _history_blob(tmp_path, "hea53-compound-stub")
        trace_blob = _trace_db_blob(tmp_path)
        joined = f"{history_blob} {trace_blob}"
        assert secret_addr not in joined
        assert secret_body not in joined
        assert SEND_TRACE_USER_MESSAGE in joined
        assert SEND_TRACE_REPLY in joined
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_send_flag_off_keeps_raw_email_phrase_in_history_and_trace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "flag-off-raw@example.com"
    secret_body = "raw when send disabled"
    user_line = f"Email {secret_addr} that {secret_body}"
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "stub path"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "0")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.setenv("HEARTH_TRACING", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-flag-off-raw")

        history_blob = _history_blob(tmp_path, "hea53-flag-off-raw")
        trace_blob = _trace_db_blob(tmp_path)
        assert secret_body in history_blob
        assert secret_body in trace_blob
        assert SEND_TRACE_USER_MESSAGE not in history_blob
        assert SEND_TRACE_REPLY not in history_blob
        assert SEND_TRACE_USER_MESSAGE not in _trace_user_message(tmp_path)
        assert SEND_TRACE_REPLY not in trace_blob
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_unrecognized_edit_while_send_pending_redacts_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, bind_approval_user_id
    from hearth_nb.send.privacy import SEND_TRACE_REPLY, SEND_TRACE_USER_MESSAGE
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "pending-edit@example.com"
    secret_body = "new body without colon"
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-bad-edit.db"))
        bind_approval_user_id("owner-user")

        await chat(
            f"Email {secret_addr} that keep summary",
            chat_id="hea53-bad-edit",
            approval_gate=gate,
            user_id="owner-user",
        )
        await chat(
            f"change it to {secret_body}",
            chat_id="hea53-bad-edit",
            approval_gate=gate,
            user_id="owner-user",
        )

        history_blob = _history_blob(tmp_path, "hea53-bad-edit")
        assert secret_body not in history_blob
        assert secret_addr not in history_blob
        assert SEND_TRACE_USER_MESSAGE in history_blob
        assert SEND_TRACE_REPLY in history_blob
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_pending_send_yes_redacts_history_when_send_flag_turned_off(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "flag-off-victim@example.com"
    secret_body = "body while flag still on"
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.setenv("HEARTH_TRACING", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-flag-off.db"))

        await chat(
            f"Email {secret_addr} that {secret_body}",
            chat_id="hea53-flag-off-yes",
            approval_gate=gate,
            user_id="owner-only",
        )
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "0")
        await chat(
            "yes",
            chat_id="hea53-flag-off-yes",
            approval_gate=gate,
            user_id="owner-only",
        )

        history_blob = _history_blob(tmp_path, "hea53-flag-off-yes")
        trace_blob = _trace_db_blob(tmp_path)
        joined = f"{history_blob} {trace_blob}"
        assert secret_addr not in joined
        assert secret_body not in joined
        assert SEND_TRACE_USER_MESSAGE in joined
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_chat_binds_send_approval_owner_without_manual_context_bind(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import (
        ApprovalGate,
        PendingApprovalStore,
        pending_approval_owner_user_id,
    )
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-bind-owner.db"))

        await chat(
            "Send an email to friend@example.com: bind owner test",
            chat_id="hea53-bind-owner",
            approval_gate=gate,
            user_id="telegram-user-77",
        )
        pending = gate.get_pending("hea53-bind-owner")
        assert pending is not None
        assert pending_approval_owner_user_id(pending) == "telegram-user-77"
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_send_edit_denied_for_non_owner_chat_participant(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import (
        ApprovalGate,
        PendingApprovalStore,
        bind_approval_user_id,
    )
    from hearth_nb.send_turn import MSG_SEND_EDIT_DENIED
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-owner.db"))
        bind_approval_user_id("owner-user")

        await chat(
            "Email friend@example.com that keep this body",
            chat_id="hea53-owner-chat",
            approval_gate=gate,
            user_id="owner-user",
        )
        bind_approval_user_id("intruder-user")
        reply = await chat(
            "change it to: hijacked body",
            chat_id="hea53-owner-chat",
            approval_gate=gate,
            user_id="intruder-user",
        )
        assert reply == MSG_SEND_EDIT_DENIED
        pending = gate.get_pending("hea53-owner-chat")
        assert pending is not None
        assert pending.payload.get("text") == "keep this body"
        assert len(recording_backend().sent_by_key) == 0
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_deterministic_send_history_user_line_is_redacted(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.send.privacy import SEND_TRACE_REPLY, SEND_TRACE_USER_MESSAGE
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "history-redact@example.com"
    secret_body = "history redact body"
    user_line = f"Send an email to {secret_addr}: {secret_body}"
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-hist-user-redact")
        history_blob = _history_blob(tmp_path, "hea53-hist-user-redact")
        assert secret_addr not in history_blob
        assert secret_body not in history_blob
        assert SEND_TRACE_USER_MESSAGE in history_blob
        assert SEND_TRACE_REPLY in history_blob
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_tracing_hook_redacts_send_final_content_in_model_span(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    import sqlite3

    from nanobot.agent.hook import AgentHookContext
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.providers.base import LLMResponse

    from hearth_nb import tracing as nb_tracing
    from hearth_nb.send.privacy import SEND_TRACE_REPLY
    from hearth_nb.tracing_hook import TracingHook

    secret_addr = "span-final@example.com"
    secret_body = "span final content leak"
    leaky = f"Draft to {secret_addr}: {secret_body}"
    db_path = tmp_path / "data" / nb_tracing.TRACES_DB_NAME
    runtime = nb_tracing.TracingRuntime(db_path)
    with runtime.turn(
        source="test",
        channel="telegram",
        chat_id="hea53-span-final",
        user_message="send please",
    ) as traced:
        hook = TracingHook(
            traced,
            model_name="test",
            num_ctx=4096,
            registry=ToolRegistry(),
        )
        hook.mark_send_invoked()
        context = AgentHookContext(
            iteration=1,
            messages=[{"role": "user", "content": "send please"}],
            response=LLMResponse(content=None, finish_reason="stop"),
            final_content=leaky,
        )
        await hook.after_iteration(context)
    runtime.store.close()
    with sqlite3.connect(db_path) as conn:
        span_blobs = [str(row[0]) for row in conn.execute("SELECT attrs FROM spans").fetchall()]
    joined = " ".join(span_blobs)
    assert secret_addr not in joined
    assert secret_body not in joined
    assert SEND_TRACE_REPLY in joined


@pytest.mark.asyncio
async def test_send_email_no_via_chat_does_not_deliver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from hearth_nb.approvals import ApprovalGate, PendingApprovalStore
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)
        gate = ApprovalGate(PendingApprovalStore(tmp_path / "data" / "ap-no.db"))

        await chat(
            "Send an email to friend@example.com: decline me",
            chat_id="hea53-no-chat",
            approval_gate=gate,
        )
        reply = await chat("no", chat_id="hea53-no-chat", approval_gate=gate)
        assert len(recording_backend().sent_by_key) == 0
        assert reply is not None
        assert (
            "not" in reply.lower()
            or "cancel" in reply.lower()
            or "didn't" in reply.lower()
            or "did not" in reply.lower()
        )
    finally:
        server.stop()


def test_flag_off_imports_without_send_heavy_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "0")
    roots = (
        "hearth_nb.send_turn",
        "hearth_nb.tools.outbound_send",
        "hearth_nb.tools.pool",
    )
    for name in list(sys.modules):
        if any(name == root or name.startswith(f"{root}.") for root in roots):
            sys.modules.pop(name, None)
    from hearth_nb.tools.pool import build_hearth_tool_pool

    assert "send_outbound_message" not in {t.name for t in build_hearth_tool_pool()}


@pytest.mark.asyncio
async def test_tool_disabled_when_flag_off() -> None:
    out = await SendOutboundMessageTool().execute(
        recipient="Sam", channel="telegram_contact", text="x"
    )
    assert "disabled" in str(out).lower()


@pytest.mark.asyncio
async def test_durable_idempotency_blocks_duplicate_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "idem.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-idem",
        impact=ImpactTag.OUTBOUND,
    )
    idem_out = await wrapped.execute(
        recipient="jordan@example.com",
        channel="email",
        text="once",
    )
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-idem", reply=str(idem_out), user_id="u1"
    )
    gate.handle_user_reply("hea53-idem", "yes", user_id="u1")
    idem_out2 = await wrapped.execute(
        recipient="jordan@example.com",
        channel="email",
        text="once",
    )
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-idem", reply=str(idem_out2), user_id="u1"
    )
    second = gate.handle_user_reply("hea53-idem", "yes", user_id="u1")
    assert second is not None
    assert "duplicate" in second.lower() or "already sent" in second.lower()
    assert len(recording_backend().sent_by_key) == 1


@pytest.mark.asyncio
async def test_retry_after_definitive_backend_failure(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import bind_approval_user_id

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    bind_approval_user_id("u1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "retry.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-retry",
        impact=ImpactTag.OUTBOUND,
    )
    retry_out = await wrapped.execute(
        recipient="jordan@example.com", channel="email", text="retry-me"
    )
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-retry", reply=str(retry_out), user_id="u1"
    )
    recording_backend().fail_next = True
    fail_reply = gate.handle_user_reply("hea53-retry", "yes", user_id="u1")
    assert fail_reply is not None
    assert "could not" in fail_reply.lower() or "failure" in fail_reply.lower()
    assert len(recording_backend().sent_by_key) == 0

    retry_out2 = await wrapped.execute(
        recipient="jordan@example.com", channel="email", text="retry-me"
    )
    simulate_confirm_prompt_delivered_for_test(
        gate, "hea53-retry", reply=str(retry_out2), user_id="u1"
    )
    ok_reply = gate.handle_user_reply("hea53-retry", "yes", user_id="u1")
    assert ok_reply is not None
    assert "sent" in ok_reply.lower()
    assert len(recording_backend().sent_by_key) == 1


def test_mint_without_pending_approval_fails(tmp_path: Path) -> None:
    import os

    os.environ["HEARTH_DATA_DIR"] = str(tmp_path)
    args = {"recipient": "a@example.com", "channel": "email", "text": "hi"}
    with pytest.raises(PermissionError):
        mint_send_delivery_token_for_claimed_approval(args)


def test_mint_for_different_payload_fails(tmp_path: Path) -> None:
    import os

    from hearth_nb.send.delivery_approval import SendDeliveryMintScope, bind_send_delivery_mint_scope

    os.environ["HEARTH_DATA_DIR"] = str(tmp_path)
    args = {"recipient": "a@example.com", "channel": "email", "text": "hi"}
    digest = payload_hash_for_tool_args(args)
    _record_send_delivery_claim(approval_id="ap1", chat_id="c", payload_hash=digest)
    token = bind_send_delivery_mint_scope(
        SendDeliveryMintScope(approval_id="ap1", chat_id="c", payload_hash=digest)
    )
    try:
        bad = dict(args)
        bad["text"] = "different body"
        with pytest.raises(ValueError):
            mint_send_delivery_token_for_claimed_approval(bad)
    finally:
        from hearth_nb.send.delivery_approval import reset_send_delivery_mint_scope

        reset_send_delivery_mint_scope(token)


def test_mint_twice_for_same_approval_fails(tmp_path: Path) -> None:
    import os

    from hearth_nb.send.delivery_approval import SendDeliveryMintScope, bind_send_delivery_mint_scope

    os.environ["HEARTH_DATA_DIR"] = str(tmp_path)
    args = {"recipient": "a@example.com", "channel": "email", "text": "hi"}
    digest = payload_hash_for_tool_args(args)
    _record_send_delivery_claim(approval_id="ap2", chat_id="c", payload_hash=digest)
    token = bind_send_delivery_mint_scope(
        SendDeliveryMintScope(approval_id="ap2", chat_id="c", payload_hash=digest)
    )
    try:
        mint_send_delivery_token_for_claimed_approval(args)
        with pytest.raises(RuntimeError):
            mint_send_delivery_token_for_claimed_approval(args)
    finally:
        from hearth_nb.send.delivery_approval import reset_send_delivery_mint_scope

        reset_send_delivery_mint_scope(token)


def test_mail_osascript_passes_user_text_as_argv(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: list[list[str]] = []

    def fake_run(argv, **_kwargs):  # type: ignore[no-untyped-def]
        captured.append(list(argv))
        class _Proc:
            returncode = 0
            stdout = ""
            stderr = ""

        return _Proc()

    monkeypatch.setattr("hearth_nb.send.backend.subprocess.run", fake_run)
    monkeypatch.setattr("hearth_nb.send.backend.sys.platform", "darwin")
    req = parse_send_request(
        recipient='evil"@example.com',
        channel="email",
        text='line1\n"injected"',
        subject="Hi \"there\"",
    )
    MailAppSendBackend().send(req, idempotency_key="k")
    assert captured
    argv = captured[0]
    assert argv[:2] == ["osascript", "-e"]
    assert req.subject in argv
    assert req.text in argv
    assert req.recipient in argv
    joined_script = argv[2]
    assert req.text not in joined_script
    assert req.recipient not in joined_script


@pytest.mark.asyncio
async def test_send_turn_tracing_omits_body_and_address(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from nanobot.agent.tools.registry import ToolRegistry

    from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
    from hearth_nb.intent_router import TurnIntent
    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.send_turn import apply_send_turn_before_agent
    from hearth_nb.tools.registry import assert_registry_wrapped, wrap_tool
    from hearth_nb.tracing_hook import TracingHook

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "trace-ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="trace-chat",
        impact=ImpactTag.OUTBOUND,
    )
    registry = ToolRegistry()
    registry.register(wrapped)
    assert_registry_wrapped(registry)

    class _Turn:
        runtime = None

    captured_attrs: list[dict] = []
    hook = TracingHook(_Turn(), model_name="test", num_ctx=4096, registry=registry)

    def capture_insert(**kwargs):  # type: ignore[no-untyped-def]
        captured_attrs.append(dict(kwargs.get("attrs") or {}))

    hook._insert_span = capture_insert  # type: ignore[method-assign]

    secret_addr = "sensitive-friend@example.com"
    secret_body = "secret appointment details"
    route = type("R", (), {"turn_intent": TurnIntent.GATED_SEND})()
    await apply_send_turn_before_agent(
        f"Email {secret_addr} that {secret_body}",
        turn_route=route,
        registry=registry,
        state=TurnIntegrityState(user_text=f"Email {secret_addr} that {secret_body}"),
        tracing_hook=hook,
    )
    assert captured_attrs
    attrs = captured_attrs[-1]
    assert secret_body not in str(attrs)
    assert secret_addr not in str(attrs)
    assert attrs.get("text_len") == len(secret_body)
    assert attrs.get("status") == "approval_required"


@pytest.mark.asyncio
async def test_send_flow_trace_db_rows_redact_recipient_and_body(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    import json
    import sqlite3

    from hearth_nb import tracing as nb_tracing
    from hearth_nb.intent_router import TurnIntent
    from hearth_nb.integrity_hook import TurnIntegrityState
    from hearth_nb.send.privacy import SEND_TOOL_TRACE_ARGS
    from hearth_nb.send_turn import apply_send_turn_before_agent
    from hearth_nb.tools.registry import assert_registry_wrapped, wrap_tool
    from hearth_nb.tracing_hook import TracingHook
    from nanobot.agent.tools.registry import ToolRegistry

    nb_tracing._RUNTIMES.clear()
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "trace-store.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="trace-db",
        impact=ImpactTag.OUTBOUND,
    )
    registry = ToolRegistry()
    registry.register(wrapped)
    assert_registry_wrapped(registry)

    db_path = tmp_path / "data" / nb_tracing.TRACES_DB_NAME
    runtime = nb_tracing.TracingRuntime(db_path)
    secret_addr = "trace-victim@example.com"
    secret_body = "do not store this line in traces"
    user_line = f"Email {secret_addr} saying {secret_body}"
    route = type("R", (), {"turn_intent": TurnIntent.GATED_SEND})()

    with runtime.turn(
        source="test",
        channel="telegram",
        chat_id="trace-db",
        user_message=SEND_TRACE_USER_MESSAGE,
    ) as traced:
        hook = TracingHook(
            traced,
            model_name="test",
            num_ctx=4096,
            registry=registry,
            intent=TurnIntent.GATED_SEND.value,
        )
        await apply_send_turn_before_agent(
            user_line,
            turn_route=route,
            registry=registry,
            state=TurnIntegrityState(user_text=user_line),
            tracing_hook=hook,
        )
        traced.final_reply = SEND_TRACE_REPLY
        traced.tools_invoked = list(hook.tools_invoked)

    runtime.store.close()
    with sqlite3.connect(db_path) as conn:
        user_message, final_reply = conn.execute(
            "SELECT user_message, final_reply FROM turns"
        ).fetchone()
        span_blobs = [str(row[0]) for row in conn.execute("SELECT attrs FROM spans").fetchall()]
    joined = " ".join([user_message, final_reply, *span_blobs])
    assert secret_addr not in joined
    assert secret_body not in joined
    assert SEND_TRACE_USER_MESSAGE in user_message
    assert SEND_TRACE_REPLY in final_reply
    assert any(SEND_TOOL_TRACE_ARGS in blob for blob in span_blobs) or not span_blobs


def _history_blob(tmp_path: Path, chat_id: str) -> str:
    import json

    from hearth_nb.thread_history import ThreadHistory

    history = ThreadHistory(tmp_path / "data" / "nb", chat_id, 4096)
    return json.dumps(history.messages(1_000_000))


def _trace_user_message(tmp_path: Path) -> str:
    import sqlite3

    from hearth_nb import tracing as nb_tracing

    db_path = tmp_path / "data" / nb_tracing.TRACES_DB_NAME
    if not db_path.is_file():
        return ""
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT user_message FROM turns LIMIT 1").fetchone()
    return str(row[0]) if row and row[0] else ""


def _trace_db_blob(tmp_path: Path) -> str:
    import sqlite3

    from hearth_nb import tracing as nb_tracing

    db_path = tmp_path / "data" / nb_tracing.TRACES_DB_NAME
    if not db_path.is_file():
        return ""
    with sqlite3.connect(db_path) as conn:
        turn_row = conn.execute(
            "SELECT user_message, final_reply FROM turns LIMIT 1"
        ).fetchone()
        span_blobs = [str(row[0]) for row in conn.execute("SELECT attrs FROM spans").fetchall()]
    parts = [str(x) for x in (turn_row or ()) if x]
    parts.extend(span_blobs)
    return " ".join(parts)


@pytest.mark.asyncio
async def test_deterministic_send_chat_redacts_sqlite_and_thread_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "deterministic-victim@example.com"
    secret_body = "sqlite must not store this deterministic body"
    user_line = f"Text {secret_addr} that {secret_body}"

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-hist-det")

        assert server.state.chat_requests == []
        history_blob = _history_blob(tmp_path, "hea53-hist-det")
        trace_blob = _trace_db_blob(tmp_path)
        joined = f"{history_blob} {trace_blob}"
        assert secret_addr not in joined
        assert secret_body not in joined
        assert SEND_TRACE_USER_MESSAGE in joined
        assert SEND_TRACE_REPLY in joined
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_deterministic_send_writes_no_raw_why_events(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb import tracing as trace_db
    from hearth_nb.app import chat
    from hearth_nb.why_command import HEARTH_NB_WHY_ENABLED_ENV
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    secret_addr = "why-victim@example.com"
    secret_body = "why-store must not keep this send body raw"
    user_line = f"Email {secret_addr} with {secret_body}"

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "unused"}]))
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv(HEARTH_NB_WHY_ENABLED_ENV, "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-why-send")

        from hearth_nb.app import load_settings

        rt = trace_db.get_tracing(load_settings())
        assert rt is not None
        turn = rt.store.recent_turns(1)[0]
        events = rt.store.events_for(turn["trace_id"]) or []
        blob = " ".join(str(ev) for ev in events)
        assert secret_addr not in blob
        assert secret_body not in blob
        assert "send_outbound_message" not in blob or secret_body not in blob
    finally:
        server.stop()


def _script_server():
    from hearth_nb.acceptance.suite import load_handlers

    import hearth_nb.acceptance.suite as acceptance_suite

    load_handlers()
    return acceptance_suite._script_server()


@pytest.mark.asyncio
async def test_model_send_chat_redacts_sqlite_and_thread_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat

    secret_addr = "model-victim@example.com"
    secret_body = "model path must not persist this content"
    user_line = f"Please send message to {secret_addr} about {secret_body}"
    tool_args = {
        "recipient": secret_addr,
        "channel": "email",
        "text": secret_body,
    }
    model_leak = f"Draft for {secret_addr}: {secret_body}"

    server = _script_server()
    server.script(
        [
            {"tool": "send_outbound_message", "arguments": tool_args},
            {"content": model_leak},
        ]
    )
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
        monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-hist-model")

        history_blob = _history_blob(tmp_path, "hea53-hist-model")
        trace_blob = _trace_db_blob(tmp_path)
        joined = f"{history_blob} {trace_blob}"
        assert secret_addr not in joined
        assert secret_body not in joined
        assert SEND_TRACE_USER_MESSAGE in joined
        assert SEND_TRACE_REPLY in joined
        assert "send_outbound_message" in joined
        assert SEND_TRACE_USER_MESSAGE in _trace_user_message(tmp_path)
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_tracing_hook_redacts_user_message_when_send_scheduled_mid_turn(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    from nanobot.agent.hook import AgentHookContext
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.providers.base import LLMResponse, ToolCallRequest

    from hearth_nb import tracing as nb_tracing
    from hearth_nb.tracing_hook import TracingHook

    secret_line = "Email midturn-victim@example.com that redact after tool call"
    runtime = nb_tracing.TracingRuntime(tmp_path / "data" / nb_tracing.TRACES_DB_NAME)
    hook: TracingHook | None = None
    with runtime.turn(
        source="test",
        channel="telegram",
        chat_id="hea53-mid",
        user_message=secret_line,
    ) as traced:
        hook = TracingHook(
            traced,
            model_name="llama3.2",
            num_ctx=4096,
            registry=ToolRegistry(),
        )
        context = AgentHookContext(
            iteration=2,
            messages=[{"role": "user", "content": secret_line}],
            response=LLMResponse(content=None, finish_reason="tool_calls"),
            tool_calls=[
                ToolCallRequest(
                    id="call_mid",
                    name="send_outbound_message",
                    arguments={
                        "recipient": "midturn-victim@example.com",
                        "channel": "email",
                        "text": "redact after tool call",
                    },
                )
            ],
        )
        await hook.after_iteration(context)
        assert traced.user_message == SEND_TRACE_USER_MESSAGE
    runtime.store.close()
    assert hook is not None
    assert secret_line not in _trace_user_message(tmp_path)


@pytest.mark.asyncio
async def test_send_tool_offered_but_not_called_keeps_full_history_and_trace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from hearth_nb.app import chat
    from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

    visible_name = "Sam"
    visible_body = "visible lunch plans"
    user_line = f"Please send message to {visible_name} about {visible_body}"

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(
        ChatScript(replies=[{"content": "What should the message say to them?"}])
    )
    server.start()
    try:
        home = tmp_path / "home"
        home.mkdir()
        monkeypatch.setenv("HOME", str(home))
        monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
        monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", server.base_url)
        monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1")
        monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
        monkeypatch.delenv("HEARTH_INTENT_ROUTER", raising=False)

        await chat(user_line, chat_id="hea53-offer-only")

        history_blob = _history_blob(tmp_path, "hea53-offer-only")
        trace_user = _trace_user_message(tmp_path)
        assert visible_name in history_blob
        assert visible_body in history_blob
        assert visible_name in trace_user
        assert visible_body in trace_user
        assert SEND_TRACE_USER_MESSAGE not in trace_user
        assert SEND_TRACE_USER_MESSAGE not in history_blob
    finally:
        server.stop()


@pytest.mark.asyncio
async def test_telegram_yes_reply_to_superseded_send_prompt_does_not_deliver(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dataclasses import dataclass

    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.app import HearthSettings
    from hearth_nb.channels.telegram import _deliver_turn_body
    from hearth_nb.store.db import resolve_hearth_db_path
    from nanobot.bus.events import InboundMessage, OutboundMessage

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("owner-user")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="tg-stale-reply",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="first draft body",
    )
    first = gate.get_pending("tg-stale-reply")
    assert first is not None
    stale_prompt = str(first.payload.get("confirm_prompt") or "")
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="second draft body",
    )
    pending = gate.get_pending("tg-stale-reply")
    assert pending is not None
    assert pending.action_id != first.action_id
    simulate_confirm_prompt_delivered_for_test(
        gate, "tg-stale-reply", reply=str(pending.payload.get("confirm_prompt") or ""), user_id="owner-user"
    )
    gate.mark_confirm_delivered(
        pending.action_id,
        chat_id="tg-stale-reply",
        user_id="owner-user",
    )

    sent: list[OutboundMessage] = []

    @dataclass
    class _StubChannel:
        bus: object = None

        async def send(self, msg: OutboundMessage) -> None:
            sent.append(msg)

    settings = HearthSettings(
        ollama_base_url="http://127.0.0.1:11434/v1",
        ollama_model="llama3.2",
        ollama_num_ctx=4096,
        ollama_api_key="ollama",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )
    channel = _StubChannel()
    msg = InboundMessage(
        channel="telegram",
        sender_id="tg-stale-reply",
        chat_id="tg-stale-reply",
        content="yes",
        metadata={
            "user_id": "owner-user",
            "reply_target_text": stale_prompt,
        },
    )
    await _deliver_turn_body(
        channel,  # type: ignore[arg-type]
        settings,
        "fake-token",
        msg,
        gate=gate,
        chat_id="tg-stale-reply",
        meta=dict(msg.metadata or {}),
        approval_user_id="owner-user",
        integrity_out=None,
        prior_messages=None,
    )
    assert sent
    assert "second draft body" in sent[-1].content
    assert len(recording_backend().sent_by_key) == 0


@pytest.mark.asyncio
async def test_telegram_pending_send_edit_redacts_thread_history(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from dataclasses import dataclass

    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.app import HearthSettings
    from hearth_nb.channels.telegram import _deliver_turn_body
    from hearth_nb.store.db import resolve_hearth_db_path
    from nanobot.bus.events import InboundMessage, OutboundMessage

    secret_addr = "thread-redact@example.com"
    secret_body = "secret edit body"
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_HISTORY_ENABLED", "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("owner-user")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="tg-hist-redact",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient=secret_addr,
        channel="email",
        text="first body",
    )

    sent: list[OutboundMessage] = []

    @dataclass
    class _StubChannel:
        bus: object = None

        async def send(self, msg: OutboundMessage) -> None:
            sent.append(msg)

    from dataclasses import replace

    settings = replace(
        HearthSettings(
            ollama_base_url="http://127.0.0.1:11434/v1",
            ollama_model="llama3.2",
            ollama_num_ctx=4096,
            ollama_api_key="ollama",
            ollama_keep_alive="30m",
            ollama_preload_on_startup=False,
            ollama_reasoning_effort=None,
            data_dir=tmp_path / "data",
        ),
        thread_history_enabled=True,
    )
    channel = _StubChannel()
    msg = InboundMessage(
        channel="telegram",
        sender_id="tg-hist-redact",
        chat_id="tg-hist-redact",
        content=f"change it to: {secret_body}",
        metadata={"user_id": "owner-user"},
    )
    await _deliver_turn_body(
        channel,  # type: ignore[arg-type]
        settings,
        "fake-token",
        msg,
        gate=gate,
        chat_id="tg-hist-redact",
        meta=dict(msg.metadata or {}),
        approval_user_id="owner-user",
        integrity_out=None,
        prior_messages=None,
    )
    history_blob = _history_blob(tmp_path, "tg-hist-redact")
    assert secret_addr not in history_blob
    assert secret_body not in history_blob
    assert SEND_TRACE_USER_MESSAGE in history_blob
    assert SEND_TRACE_REPLY in history_blob


@pytest.mark.asyncio
async def test_send_pending_yes_question_mark_does_not_deliver(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.approvals import PERSISTED_APPROVALS_FLAG, bind_approval_user_id
    from hearth_nb.store.db import resolve_hearth_db_path

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    bind_approval_user_id("u1")
    gate = ApprovalGate(
        PendingApprovalStore(resolve_hearth_db_path(tmp_path / "data"))
    )
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-yes-q",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(
        recipient="penpal@example.com",
        channel="email",
        text="draft body",
    )
    simulate_confirm_prompt_delivered_for_test(gate, "hea53-yes-q", user_id="u1")
    pending = gate.get_pending("hea53-yes-q")
    assert pending is not None and pending.action_id
    gate.mark_confirm_delivered(
        pending.action_id, chat_id="hea53-yes-q", user_id="u1"
    )
    reply = gate.handle_user_reply("hea53-yes-q", "yes?", user_id="u1")
    assert reply is not None
    assert "sent" not in reply.lower()
    assert "approval" in reply.lower()
    assert len(recording_backend().sent_by_key) == 0