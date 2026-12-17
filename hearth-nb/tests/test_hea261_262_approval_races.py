"""Cross-connection regression tests for the approval claim and delivery gates."""

import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb import approvals
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.channels import telegram

CHAT_ID = "111"
USER_ID = "222"


def _request_calendar(gate, title):
    gate.request(
        CHAT_ID, action_type="create_event", impact=ImpactTag.OUTBOUND,
        summary=title, payload={"title": title}, user_id=USER_ID,
    )
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None
    return pending


def _request_list_clear(gate, name):
    gate.request(
        CHAT_ID, action_type="clear_list", impact=ImpactTag.DESTRUCTIVE,
        summary=name, payload={"list_name": name}, user_id=USER_ID,
    )
    pending = gate.get_pending(CHAT_ID)
    assert pending is not None
    return pending


@pytest.fixture
def legacy_gates(tmp_path, monkeypatch):
    monkeypatch.setenv(approvals.PERSISTED_APPROVALS_FLAG, "0")
    path = tmp_path / "hearth.db"
    first = ApprovalGate(PendingApprovalStore(path))
    with closing(sqlite3.connect(path, check_same_thread=False)) as second_conn:
        second_conn.row_factory = sqlite3.Row
        with monkeypatch.context() as mp:
            mp.setattr(approvals, "lookup_hearth_handle", lambda _: None)
            mp.setattr(approvals, "open_hearth_connection", lambda _: second_conn)
            mp.setattr(ApprovalsStore, "open", lambda **_: ApprovalsStore(second_conn))
            second = ApprovalGate(PendingApprovalStore(path))
        assert first._memory._conn is not second._memory._conn
        yield first, second


def test_hea261_concurrent_legacy_claim_executes_once(legacy_gates):
    first, second = legacy_gates
    pending = _request_list_clear(first, "Synthetic list")
    assert first.mark_confirm_delivered(pending.action_id, chat_id=CHAT_ID, user_id=USER_ID)
    executors = [Mock(return_value="List cleared."), Mock(return_value="List cleared.")]
    before_delete = Barrier(2, timeout=5)

    def wait_for_other_claim(sql):
        # Both connections must reach the DELETE with the same checked approval.
        if sql.startswith("DELETE FROM pending_approvals"):
            before_delete.wait()

    for gate, executor in zip(legacy_gates, executors, strict=True):
        gate.register_executor(pending.action_type, executor)
        gate._memory._conn.set_trace_callback(wait_for_other_claim)
    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(
                lambda gate: gate.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID),
                legacy_gates,
            ))
    finally:
        for gate in legacy_gates:
            gate._memory._conn.set_trace_callback(None)
    assert not before_delete.broken
    assert replies.count("List cleared.") == 1
    assert [executor.call_count for executor in executors] == [
        int(reply == "List cleared.") for reply in replies
    ]
    assert first.get_pending(CHAT_ID) is None


def test_hea261_legacy_claim_leaves_replacement_pending(legacy_gates):
    first, writer = legacy_gates
    original = _request_list_clear(first, "Original list")
    assert first.mark_confirm_delivered(original.action_id, chat_id=CHAT_ID, user_id=USER_ID)
    executor = Mock(return_value="List cleared.")
    first.register_executor(original.action_type, executor)
    replacements = []

    def replace_before_delete(sql):
        if sql.startswith("DELETE FROM pending_approvals"):
            replacements.append(_request_list_clear(writer, "Replacement list"))

    first._memory._conn.set_trace_callback(replace_before_delete)
    try:
        first.handle_user_reply(CHAT_ID, "yes", user_id=USER_ID)
    finally:
        first._memory._conn.set_trace_callback(None)
    executor.assert_not_called()
    assert len(replacements) == 1
    assert first.get_pending(CHAT_ID) == replacements[0]


def test_hea261_legacy_delivery_cannot_restore_replaced_draft(legacy_gates, monkeypatch):
    first, writer = legacy_gates
    original = _request_list_clear(first, "Original list")
    record = ApprovalsStore.record_confirm_delivery
    replacements = []

    def replace_before_delivery_write(payload, delivered_at, message_ids):
        replacements.append(_request_list_clear(writer, "Replacement list"))
        return record(payload, delivered_at, message_ids)

    monkeypatch.setattr(
        ApprovalsStore, "record_confirm_delivery", staticmethod(replace_before_delivery_write)
    )
    assert not first.mark_confirm_delivered(
        original.action_id, chat_id=CHAT_ID, user_id=USER_ID, message_ids=[100]
    )
    assert len(replacements) == 1
    assert first.get_pending(CHAT_ID) == replacements[0]
    assert not approvals.pending_confirm_delivered(replacements[0])


@pytest.mark.parametrize("replace_at", ["gate-entry", "claim"])
def test_hea262_telegram_calendar_yes_cannot_claim_delivered_replacement(
    tmp_path, monkeypatch, replace_at,
):
    monkeypatch.setenv(approvals.PERSISTED_APPROVALS_FLAG, "1")
    path = tmp_path / "hearth.db"
    gate = ApprovalGate(PendingApprovalStore(path))
    calendar = _request_calendar(gate, "Synthetic standup")
    # The yes (reply_to_message_id=99) replies to the delivered confirm, so record its message id.
    assert gate.mark_confirm_delivered(calendar.action_id, chat_id=CHAT_ID, user_id=USER_ID, message_ids=[99])
    calendar_executor = Mock(return_value="Event created.")
    send_executor = Mock(return_value="Email sent.")
    gate.register_executor("create_event", calendar_executor)
    gate.register_executor("send_outbound_message", send_executor)
    channel = SimpleNamespace(send=AsyncMock())
    monkeypatch.setattr(telegram, "approval_gate_for", lambda _: gate)
    monkeypatch.setattr(telegram, "chat", AsyncMock(side_effect=AssertionError("unexpected chat")))
    monkeypatch.setattr(telegram, "remember_channel_turn", Mock())

    with closing(sqlite3.connect(path)) as conn:
        conn.row_factory = sqlite3.Row
        writer = ApprovalGate(ApprovalsStore(conn))
        replacements = []

        def replace_then_continue(handler, *args, **kwargs):
            writer.request(
                CHAT_ID, action_type="send_outbound_message", impact=ImpactTag.OUTBOUND,
                summary="Replacement draft",
                payload={"channel": "email", "recipient": "friend@example.com", "text": "Draft"},
                user_id=USER_ID,
            )
            replacement = writer.get_pending(CHAT_ID)
            assert replacement is not None and replacement.action_id != calendar.action_id
            assert writer.mark_confirm_delivered(
                replacement.action_id, chat_id=CHAT_ID, user_id=USER_ID, message_ids=[100]
            )
            replacements.append(writer.get_pending(CHAT_ID))
            return handler(*args, **kwargs)

        if replace_at == "gate-entry":
            handler = gate.handle_user_reply
            monkeypatch.setattr(
                gate, "handle_user_reply", lambda *a, **kw: replace_then_continue(handler, *a, **kw)
            )
        else:
            handler = gate.store.claim_for_execution
            monkeypatch.setattr(
                gate.store, "claim_for_execution", lambda *a, **kw: replace_then_continue(handler, *a, **kw)
            )
        message = telegram.InboundMessage(
            channel="telegram", sender_id=USER_ID, chat_id=CHAT_ID, content="yes",
            metadata={"user_id": USER_ID, "message_id": 101, "reply_to_message_id": 99},
        )
        asyncio.run(telegram.deliver_turn(channel, SimpleNamespace(), "", message))

    calendar_executor.assert_not_called()
    send_executor.assert_not_called()
    telegram.chat.assert_not_awaited()
    assert len(replacements) == 1
    assert gate.get_pending(CHAT_ID) == replacements[0]
    channel.send.assert_awaited_once()
    reply = channel.send.await_args.args[0]
    assert reply.content == "That approval changed. Please review the current request and confirm again."
    assert not reply.buttons
    assert not reply.metadata
