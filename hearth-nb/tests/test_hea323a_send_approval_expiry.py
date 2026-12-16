"""Manual outbound send approvals expire with either global flag value."""

from __future__ import annotations

import asyncio
import json
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from threading import Barrier
from unittest.mock import Mock

import pytest

from hearth_nb import approvals_store
from hearth_nb.approvals import ImpactTag, persisted_approvals_enabled
from hearth_nb.channels import telegram, telegram_approvals
from hearth_nb.channels.telegram_approvals import approval_gate_for
from hearth_nb.lists.runtime import get_lists_store
from hearth_nb.send.backend import recording_backend
from hearth_nb.send.delivery_approval import payload_hash_for_tool_args
from hearth_nb.send_turn import MSG_SEND_APPROVAL_OWNER_ONLY
from hearth_nb.store.db import drop_hearth_db_handle, get_hearth_db
from hearth_nb.tools.lists import named_list_tools
from hearth_nb.tools.outbound_send import SendOutboundMessageTool
from hearth_nb.tools.registry import wrap_tool
from test_hea53_send_binding import CHAT_ID, OWNER_ID, send_setup, telegram_turn  # noqa: F401

EXPIRED = "That approval has expired. I did not run the action."
REFUSED = "That confirmation does not match a pending approval. I did not run anything."
ARGS = {"recipient": "penpal@example.com", "channel": "email", "text": "Synthetic message"}


async def _deliver_draft(draft, telegram_turn):
    turn, sent = telegram_turn
    pending = await draft()
    await turn(1, "show draft", chat_type="group")
    return pending, sent[-1].message_id


@pytest.mark.parametrize("elapsed, older_row", [(299, False), (300, False), (301, False), (300, True)])
def test_manual_send_expiry(send_setup, telegram_turn, monkeypatch, elapsed, older_row):
    settings, gate, draft = send_setup
    turn, sent = telegram_turn
    now = datetime(2026, 12, 16, 12, tzinfo=UTC)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    monkeypatch.setenv("HEARTH_NB_APPROVAL_TTL_SECONDS", "3600")

    async def run():
        nonlocal now
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        handle = get_hearth_db(settings.data_dir)
        with handle.lock, handle.conn:
            tool, created_at, expires_at = handle.conn.execute(
                "SELECT tool, created_at, expires_at FROM approvals WHERE id=?", (pending.action_id,)
            ).fetchone()
            assert tool == "send_outbound_message"
            ttl = datetime.fromisoformat(expires_at) - datetime.fromisoformat(created_at)
            assert ttl == timedelta(seconds=300)
            assert handle.conn.execute("SELECT chat_id FROM pending_approvals").fetchall() == []
            if older_row:
                handle.conn.execute(
                    "UPDATE approvals SET expires_at=? WHERE id=?",
                    ((now + timedelta(days=1)).isoformat(), pending.action_id),
                )

        now += timedelta(seconds=elapsed)
        await turn(confirm_id + 1, chat_type="group")
        if elapsed < 300:
            assert sent[-1].text.startswith("Email sent")
            await turn(confirm_id + 2, chat_type="group")
            assert len(recording_backend().attempts) == 1
        else:
            assert sent[-1].text == EXPIRED
            assert not recording_backend().attempts
        assert gate.get_pending(CHAT_ID) is None

    asyncio.run(run())


def test_other_group_member_cannot_approve_send(send_setup, telegram_turn):
    _, gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        await turn(confirm_id + 1, from_id="333", chat_type="group")
        expected = REFUSED if persisted_approvals_enabled() else MSG_SEND_APPROVAL_OWNER_ONLY
        assert sent[-1].text == expected
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id
        assert not recording_backend().attempts

    asyncio.run(run())


def test_yes_before_delivered_message_id_reprints(send_setup, telegram_turn):
    _, _, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        await turn(confirm_id - 1, chat_type="group")
        assert len(sent) == 2
        assert sent[-1].text == pending.payload["confirm_prompt"]
        assert not recording_backend().attempts

    asyncio.run(run())


def test_concurrent_yeses_send_once(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    pending, confirm_id = asyncio.run(_deliver_draft(draft, telegram_turn))
    store = gate._approval_store_for(pending.action_type)
    claim = store.claim_for_execution
    ready = Barrier(2, timeout=5)

    def claim_together(*args, **kwargs):
        ready.wait()
        return claim(*args, **kwargs)

    monkeypatch.setattr(store, "claim_for_execution", claim_together)

    def reply(offset):
        return gate.handle_user_reply(
            CHAT_ID, "yes", user_id=OWNER_ID, expected_approval_id=pending.action_id,
            telegram_message_ids=(confirm_id + offset, confirm_id),
        )

    with ThreadPoolExecutor(max_workers=2) as executor:
        replies = list(executor.map(reply, [1, 2]))
    assert any(reply.startswith("Email sent") for reply in replies)
    assert len(recording_backend().attempts) == 1
    assert store.get_by_id(pending.action_id).status == "executed"


def test_bound_yes_after_no_refuses(send_setup, telegram_turn, monkeypatch):
    _, gate, draft = send_setup
    turn, sent = telegram_turn
    from hearth_nb.app import chat

    async def run():
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        await turn(confirm_id + 1, "no", chat_type="group")
        assert sent[-1].text.startswith("Cancelled")
        monkeypatch.setattr(telegram, "chat", chat)
        await turn(confirm_id + 2, f"yes:{pending.action_id}", chat_type="group")
        assert sent[-1].text == REFUSED
        assert gate.get_pending(CHAT_ID) is None
        assert not recording_backend().attempts

    asyncio.run(run())


def test_unavailable_store_refuses_send(send_setup, monkeypatch):
    settings, _, _ = send_setup
    settings = replace(settings, data_dir=settings.data_dir / "unavailable")
    cannot_open = Mock(side_effect=sqlite3.OperationalError("unable to open database file"))
    monkeypatch.setattr(approvals_store.ApprovalsStore, "open", cannot_open)
    gate = approval_gate_for(settings)
    tool = wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id=CHAT_ID, impact=ImpactTag.OUTBOUND)

    result = asyncio.run(tool.execute(**ARGS))

    cannot_open.assert_called_once()
    assert "I can't save a send approval right now. I did not send anything." in str(result)
    assert gate.get_pending(CHAT_ID) is None
    gate.handle_user_reply(CHAT_ID, "yes", user_id=OWNER_ID)
    assert not recording_backend().attempts


def test_newer_clear_list_request_supersedes_send(send_setup, telegram_turn):
    _, gate, draft = send_setup
    turn, _ = telegram_turn

    async def run():
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        gate.request(
            CHAT_ID, action_type="clear_list", impact=ImpactTag.DESTRUCTIVE,
            summary="Clear list", payload={"list_name": "sandbox"}, user_id=OWNER_ID,
        )
        await turn(confirm_id + 1, f"yes:{pending.action_id}", chat_type="group")
        assert gate.get_pending(CHAT_ID).action_type == "clear_list"
        assert not recording_backend().attempts

    asyncio.run(run())


def test_legacy_send_is_hidden_and_skipped_on_migration(send_setup):
    settings, _, _ = send_setup
    settings = replace(settings, data_dir=settings.data_dir / "upgrade")
    handle = get_hearth_db(settings.data_dir)
    now = datetime.now(UTC).isoformat()
    payload = {
        **ARGS, "action_id": "abcdef01", "impact": "outbound",
        "confirm_shown": True, "confirm_delivered_at": now,
        "send_confirm_message_ids": [100], "send_confirm_delivered_message_id": 100,
        "_hearth_approval_user_id": CHAT_ID, "_send_payload_hash": payload_hash_for_tool_args(ARGS),
    }
    with handle.lock, handle.conn:
        handle.conn.execute(
            "INSERT INTO pending_approvals VALUES (?,?,?,?)",
            (CHAT_ID, "send_outbound_message", json.dumps(payload), now),
        )
    gate = approval_gate_for(settings)
    wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id=CHAT_ID, impact=ImpactTag.OUTBOUND)

    assert gate.get_pending(CHAT_ID) is None
    for answer in ("yes", "yes:abcdef01"):
        gate.handle_user_reply(CHAT_ID, answer, user_id=CHAT_ID, telegram_message_ids=(101, 100))
    assert gate.handle_approval_callback(
        chat_id=CHAT_ID, user_id=CHAT_ID, approved=True, approval_id="abcdef01", message_id=100,
    ) == REFUSED
    with handle.lock:
        assert handle.conn.execute("SELECT id FROM approvals").fetchall() == []
    assert not recording_backend().attempts


@pytest.mark.parametrize("migrated", [True, False], ids=["migrated", "old-persisted"])
def test_send_saved_before_upgrade_expires(send_setup, telegram_turn, monkeypatch, migrated):
    settings, _, _ = send_setup
    turn, sent = telegram_turn
    now = datetime(2026, 12, 16, 12, tzinfo=UTC)
    monkeypatch.setattr(approvals_store, "_utc_now", lambda: now)
    owner = CHAT_ID if migrated else OWNER_ID
    delivery = {
        "confirm_delivered_at": now.isoformat(),
        "send_confirm_message_ids": [100], "send_confirm_delivered_message_id": 100,
        "_send_payload_hash": payload_hash_for_tool_args(ARGS),
        "_hearth_approval_user_id": owner,
    }
    extra = {"confirm_shown": True, "confirm_prompt": "Synthetic send confirmation"}
    args = dict(ARGS)
    if migrated:
        # The old migration copied delivery metadata into args. A legacy "no"
        # cleared pending_approvals but left this copy behind.
        args.update(delivery)
    else:
        extra.update(delivery)
    handle = get_hearth_db(settings.data_dir)
    with handle.lock, handle.conn:
        handle.conn.execute(
            "INSERT INTO approvals VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "abcdef01", "send_outbound_message", json.dumps(args), "Synthetic send", "outbound",
                now.isoformat(), (now + timedelta(seconds=300)).isoformat(),
                CHAT_ID, owner, "pending", None, json.dumps(extra),
            ),
        )
    monkeypatch.setattr(telegram_approvals, "_GATES", {})
    gate = approval_gate_for(settings)
    wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id=CHAT_ID)

    asyncio.run(turn(101, "yes:abcdef01", chat_type="group", from_id=owner))

    assert sent[-1].text == EXPIRED
    assert gate.get_pending(CHAT_ID) is None
    assert gate._approval_store_for("send_outbound_message").get_by_id("abcdef01").status == "expired"
    assert not recording_backend().attempts


@pytest.mark.parametrize("send_enabled", [True, False], ids=["available", "unavailable"])
def test_delivered_send_after_gate_restart(send_setup, telegram_turn, monkeypatch, send_enabled):
    settings, original_gate, draft = send_setup
    turn, sent = telegram_turn

    async def run():
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        drop_hearth_db_handle(get_hearth_db(settings.data_dir).path)
        monkeypatch.setattr(telegram_approvals, "_GATES", {})
        monkeypatch.setenv("HEARTH_NB_SEND_ENABLED", "1" if send_enabled else "0")
        gate = approval_gate_for(settings)
        assert gate is not original_gate
        assert gate.get_pending(CHAT_ID).action_id == pending.action_id

        await turn(confirm_id + 1, chat_type="group")
        row = gate._approval_store_for(pending.action_type).get_by_id(pending.action_id)
        if send_enabled:
            assert sent[-1].text.startswith("Email sent")
            await turn(confirm_id + 2, chat_type="group")
            assert len(recording_backend().attempts) == 1
            assert row.status == "executed"
        else:
            assert sent[-1].text == "I can't complete this send right now. I did not send anything."
            assert row.status == "pending"
            assert not recording_backend().attempts

    asyncio.run(run())


@pytest.mark.parametrize("send_setup", ["legacy"], indirect=True)
def test_side_store_failure_keeps_legacy_executor(send_setup, telegram_turn, monkeypatch):
    settings, _, _ = send_setup
    turn, sent = telegram_turn
    monkeypatch.setattr(telegram_approvals, "_GATES", {})
    monkeypatch.setattr(approvals_store.ApprovalsStore, "open", Mock(side_effect=OSError))
    gate = approval_gate_for(settings)
    clear = Mock(return_value="List cleared.")
    gate.register_executor("clear_list", clear)
    gate.request(CHAT_ID, action_type="clear_list", impact=ImpactTag.DESTRUCTIVE, summary="Clear list")
    assert gate.mark_confirm_delivered(gate.get_pending(CHAT_ID).action_id, chat_id=CHAT_ID)

    asyncio.run(turn(101, from_id=CHAT_ID))

    clear.assert_called_once()
    assert sent[-1].text == "List cleared."
    assert gate.get_pending(CHAT_ID) is None
    tool = wrap_tool(SendOutboundMessageTool(), gate=gate, chat_id=CHAT_ID)
    result = asyncio.run(tool.execute(**ARGS))
    assert "I can't save a send approval right now. I did not send anything." in str(result)
    assert not recording_backend().attempts


@pytest.mark.parametrize("send_setup", ["legacy"], indirect=True)
def test_clear_list_saved_during_outage_supersedes_send(send_setup, telegram_turn, monkeypatch):
    settings, _, draft = send_setup
    turn, sent = telegram_turn
    monkeypatch.setenv("HEARTH_NB_LISTS_ENABLED", "1")
    lists = get_lists_store()
    lists.add_items(chat_id=CHAT_ID, list_name="sandbox", items=["test item"])
    clear_list = next(tool for tool in named_list_tools() if tool.name == "clear_list")

    async def run():
        pending, confirm_id = await _deliver_draft(draft, telegram_turn)
        with monkeypatch.context() as outage:
            outage.setattr(telegram_approvals, "_GATES", {})
            outage.setattr(approvals_store.ApprovalsStore, "open", Mock(side_effect=OSError))
            gate = approval_gate_for(settings)
            clear = wrap_tool(clear_list, gate=gate, chat_id=CHAT_ID)
            await clear.execute(list_name="sandbox")
            clear_pending = gate.get_pending(CHAT_ID)
            assert clear_pending.action_type == "clear_list"
            assert gate.mark_confirm_delivered(
                clear_pending.action_id, chat_id=CHAT_ID, user_id=OWNER_ID
            )
            assert lists.items_for_list(chat_id=CHAT_ID, list_name="sandbox")[0] == ["test item"]

        monkeypatch.setattr(telegram_approvals, "_GATES", {})
        recovered = approval_gate_for(settings)
        wrap_tool(clear_list, gate=recovered, chat_id=CHAT_ID)
        await turn(confirm_id + 1, "yes", chat_type="group")
        assert len(recording_backend().attempts) == 0
        assert sent[-1].text == "Cleared 1 item(s) from sandbox."
        assert lists.items_for_list(chat_id=CHAT_ID, list_name="sandbox")[0] == []

        store = recovered._approval_store_for(pending.action_type)
        assert store.get_by_id(pending.action_id).status == "denied"
        assert recovered.handle_user_reply(
            CHAT_ID, f"yes:{pending.action_id}", user_id=OWNER_ID
        ) == REFUSED
        assert len(recording_backend().attempts) == 0

    asyncio.run(run())
