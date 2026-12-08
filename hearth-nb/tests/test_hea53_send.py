"""HEA-53: outbound send only after explicit yes."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

pytest.importorskip("hearth_daemon")

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.flags import HEARTH_NB_SEND_ENABLED_ENV, nb_send_enabled
from hearth_nb.send.schema import SendValidationError, parse_send_request
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import wrap_tool


@pytest.fixture(autouse=True)
def _recording_backend() -> None:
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
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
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

    reply = gate.handle_user_reply("hea53", "yes", user_id="u1")
    assert reply is not None
    assert "sent" in reply.lower()
    assert len(recording_backend().sent_by_key) == 1
    assert not gate.has_pending("hea53")

    again = gate.handle_user_reply("hea53", "yes", user_id="u1")
    assert again is None or "not" in (again or "").lower() or "forged" in (again or "").lower()
    assert len(recording_backend().sent_by_key) == 1


@pytest.mark.asyncio
async def test_draft_then_no_does_not_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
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
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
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
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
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
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    recording_backend().fail_next = True
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "ap.db"))
    wrapped = wrap_tool(
        SendOutboundMessageTool(),
        gate=gate,
        chat_id="hea53-fail",
        impact=ImpactTag.OUTBOUND,
    )
    await wrapped.execute(recipient="jordan@example.com", channel="email", text="ping")
    reply = gate.handle_user_reply("hea53-fail", "yes", user_id="u1")
    assert reply is not None
    assert "could not" in reply.lower() or "failure" in reply.lower()
    assert len(recording_backend().sent_by_key) == 0


def test_allowlist_blocks_unknown_recipient(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", "sam@example.com")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    out = asyncio.run(
        SendOutboundMessageTool().execute(
            recipient="other@example.com",
            channel="email",
            text="hi",
        )
    )
    assert "allow-list" in str(out).lower()


def test_routing_text_sam_phrase(monkeypatch: pytest.MonkeyPatch) -> None:
    from hearth_nb.intent_router import TurnIntent, classify_turn_intent

    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    assert classify_turn_intent("Text Sam that I'm running late") == TurnIntent.GATED_SEND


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