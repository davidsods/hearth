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
from hearth_nb.send.delivery_approval import issue_send_delivery_token_for_tool_args
from hearth_nb.send.flags import HEARTH_NB_SEND_ENABLED_ENV, nb_send_enabled
from hearth_nb.send.schema import SendValidationError, parse_send_request
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.pool import build_hearth_tool_pool
from hearth_nb.tools.registry import wrap_tool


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


def test_allowlist_blocks_unknown_recipient_after_approval_token(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_ALLOWED_RECIPIENTS", "sam@example.com")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    args = {
        "recipient": "other@example.com",
        "channel": "email",
        "text": "hi",
    }
    token = issue_send_delivery_token_for_tool_args(args, approval_id="allowlist-test")
    out = asyncio.run(
        SendOutboundMessageTool().execute(**args, _hearth_send_delivery_token=token)
    )
    assert "allow-list" in str(out).lower()
    assert len(recording_backend().attempts) == 0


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


def test_durable_idempotency_blocks_duplicate_delivery(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv(HEARTH_NB_SEND_ENABLED_ENV, "1")
    monkeypatch.setenv("HEARTH_NB_SEND_BACKEND", "recording")
    req = parse_send_request(
        recipient="jordan@example.com",
        channel="email",
        text="once",
    )
    tool_args = {
        "recipient": req.recipient,
        "channel": req.channel,
        "text": req.text,
        "subject": req.subject,
    }
    first_token = issue_send_delivery_token_for_tool_args(tool_args, approval_id="one")
    second_token = issue_send_delivery_token_for_tool_args(tool_args, approval_id="two")
    first = deliver_outbound(req, delivery_token=first_token)
    second = deliver_outbound(req, delivery_token=second_token)
    assert first.ok
    assert second.ok
    assert "duplicate" in second.message.lower() or "already sent" in second.message.lower()
    assert len(recording_backend().sent_by_key) == 1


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