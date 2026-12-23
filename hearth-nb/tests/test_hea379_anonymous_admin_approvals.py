"""HEA-379: a sender id shared by several people (anonymous admins) cannot own or drive approvals."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from test_hea342_approval_boundaries import CHAT, SENDER, deliver, delivered_plan, gate  # noqa: F401

from hearth_nb.channels import telegram


def test_known_shared_ids_are_not_attributable():
    for shared in ("1087968824", 1087968824, "777000"):
        assert telegram._attributable_user_id(shared) == ""
    assert telegram._attributable_user_id("1002") == "1002"
    assert telegram._attributable_user_id(None) == ""


@pytest.fixture
def anonymous_sender(monkeypatch):
    """Make the test sender look like the shared anonymous-admin identity."""
    monkeypatch.setattr(telegram, "_UNATTRIBUTABLE_SENDER_IDS", frozenset({SENDER}))


def _channel():
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel.send = AsyncMock()
    return channel


def test_anonymous_admin_edit_does_not_cancel_a_matching_pending_approval(gate, anonymous_sender):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        before = gate._approval_row_by_id(approval_id)
        edit = SimpleNamespace(chat_id=int(CHAT), message_id=10, text="yes")
        await telegram.accept_telegram_update(
            _channel(), SimpleNamespace(edited_message=edit, effective_user=SimpleNamespace(id=int(SENDER)))
        )
        assert gate._approval_row_by_id(approval_id) == before
        backend.perform_action.assert_not_awaited()

    asyncio.run(flow())


def test_edit_carrying_sender_chat_never_cancels(gate):
    async def flow():
        approval_id, _ = await delivered_plan(gate)
        before = gate._approval_row_by_id(approval_id)
        edit = SimpleNamespace(chat_id=int(CHAT), message_id=10, text="yes", sender_chat=object())
        await telegram.accept_telegram_update(
            _channel(), SimpleNamespace(edited_message=edit, effective_user=SimpleNamespace(id=int(SENDER)))
        )
        assert gate._approval_row_by_id(approval_id) == before

    asyncio.run(flow())


def test_owner_text_edit_still_cancels(gate):
    async def flow():
        approval_id, _ = await delivered_plan(gate)
        edit = SimpleNamespace(chat_id=int(CHAT), message_id=10, text="yes")
        await telegram.accept_telegram_update(
            _channel(), SimpleNamespace(edited_message=edit, effective_user=SimpleNamespace(id=int(SENDER)))
        )
        assert gate._approval_row_by_id(approval_id).status == "denied"

    asyncio.run(flow())


def test_anonymous_sender_cannot_approve_a_browser_action(gate, anonymous_sender):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        channel = SimpleNamespace(send=AsyncMock())
        await deliver(f"yes:{approval_id}", channel, message_id=51, reply_to_message_id=10)
        backend.perform_action.assert_not_awaited()
        assert gate.get_pending(CHAT).action_id == approval_id

    asyncio.run(flow())
