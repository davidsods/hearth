"""Approval gate: high-impact actions require explicit yes; denial does not execute."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.approvals import (
    ApprovalGate,
    ImpactTag,
    outbound_stub_log,
    parse_confirmation,
    register_default_executors,
    reset_outbound_stub_log,
)
from hearth_daemon.memory import MemoryStore


@pytest.fixture(autouse=True)
def _clear_stub_log() -> None:
    reset_outbound_stub_log()
    yield
    reset_outbound_stub_log()


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    store = MemoryStore(tmp_path / "hearth.db")
    gate = ApprovalGate(store)
    register_default_executors(gate)
    return gate


def test_parse_confirmation_yes_no() -> None:
    assert parse_confirmation("yes") is True
    assert parse_confirmation("YES!") is True
    assert parse_confirmation("go ahead") is True
    assert parse_confirmation("no") is False
    assert parse_confirmation("cancel") is False
    assert parse_confirmation("maybe later") is None
    assert parse_confirmation("send it tomorrow") is None


def test_outbound_requires_approval_before_execute(gate: ApprovalGate) -> None:
    chat_id = "42"
    prompt = gate.request(
        chat_id,
        action_type="outbound_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send to 'Ada': 'Hello'",
        payload={"recipient": "Ada", "body": "Hello"},
    )
    assert "yes" in prompt.lower()
    assert gate.has_pending(chat_id)
    assert outbound_stub_log() == []

    # Denial must not execute.
    reply = gate.handle_user_reply(chat_id, "no")
    assert reply is not None
    assert "not" in reply.lower() or "cancel" in reply.lower()
    assert outbound_stub_log() == []
    assert not gate.has_pending(chat_id)


def test_outbound_executes_only_after_explicit_yes(gate: ApprovalGate) -> None:
    chat_id = "7"
    gate.request(
        chat_id,
        action_type="outbound_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send to 'Bob': 'Ping'",
        payload={"recipient": "Bob", "body": "Ping"},
    )
    assert outbound_stub_log() == []

    # Unclear reply must not execute.
    remind = gate.handle_user_reply(chat_id, "what does that mean?")
    assert remind is not None
    assert "yes" in remind.lower()
    assert outbound_stub_log() == []
    assert gate.has_pending(chat_id)

    result = gate.handle_user_reply(chat_id, "yes")
    assert result is not None
    assert "Bob" in result
    assert outbound_stub_log() == [{"recipient": "Bob", "body": "Ping"}]
    assert not gate.has_pending(chat_id)


def test_pending_approval_survives_store_reopen(tmp_path: Path) -> None:
    db = tmp_path / "hearth.db"
    store = MemoryStore(db)
    gate = ApprovalGate(store)
    register_default_executors(gate)
    gate.request(
        "99",
        action_type="outbound_send",
        impact=ImpactTag.OUTBOUND,
        summary="Send to 'Cara': 'Hi'",
        payload={"recipient": "Cara", "body": "Hi"},
    )
    store.close()

    store2 = MemoryStore(db)
    gate2 = ApprovalGate(store2)
    register_default_executors(gate2)
    assert gate2.has_pending("99")
    result = gate2.handle_user_reply("99", "yes")
    assert result is not None
    assert outbound_stub_log() == [{"recipient": "Cara", "body": "Hi"}]
    store2.close()
