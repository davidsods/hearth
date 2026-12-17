"""Only an authenticated Telegram text reply may claim a browser plan."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.approvals import ApprovalGate, PendingApprovalStore, _TELEGRAM_REPLY_IDS, resolve_approval_reply
from hearth_nb.approvals_store import _BROWSER_PLANS
from hearth_nb.browser.action_fixture import action_fixture_snapshot, telegram_approval_proof
from hearth_nb.browser.actions import BrowserSubmitTool
from hearth_nb.browser.runtime import close_browser_turn_session, set_browser_session
from hearth_nb.channels import telegram
from hearth_nb.tools.gated import ApprovalGatedTool

CHAT, SENDER = "1001", "1002"


@pytest.fixture
def gate(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "approvals.db"))
    monkeypatch.setattr(telegram, "approval_gate_for", lambda _: gate)
    monkeypatch.setattr(telegram, "remember_channel_turn", Mock())
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    return gate


async def deliver(text, channel, *, message_id=50, **metadata):
    await telegram.deliver_turn(channel, None, "", telegram.InboundMessage(
        channel="telegram", chat_id=CHAT, sender_id=SENDER, content=text,
        metadata={"user_id": SENDER, "message_id": message_id, **metadata},
    ))


async def delivered_plan(gate, *, receipt=10, path="apply"):
    snapshot = action_fixture_snapshot({
        "target": "#form", "tag": "form", "form": {"action_url": f"https://actions.example/{path}", "method": "POST"},
    }, inert_document=False)
    backend = SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot),
                              perform_action=AsyncMock(return_value=True), close=AsyncMock())
    set_browser_session(backend)
    with telegram_approval_proof(SENDER, (1, None)):
        result = await ApprovalGatedTool(BrowserSubmitTool(), gate=gate, chat_id=CHAT).execute(target="#form")
    await close_browser_turn_session()
    assert "I need your approval" in result
    approval_id = gate.get_pending(CHAT).action_id
    assert gate.mark_confirm_delivered(approval_id, chat_id=CHAT, user_id=SENDER, message_ids=[receipt])
    return approval_id, backend


def test_inline_callback_never_installs_proof(gate, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel.send = AsyncMock()
    callback = gate.handle_approval_callback

    def observe_proof(**kwargs):
        assert _TELEGRAM_REPLY_IDS.get() is None
        return callback(**kwargs)

    monkeypatch.setattr(gate, "handle_approval_callback", observe_proof)

    async def flow():
        approval_id, backend = await delivered_plan(gate)
        query = SimpleNamespace(
            data=f"yes:{approval_id}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(chat_id=int(CHAT), message_id=10),
        )
        await channel._on_callback_query(SimpleNamespace(
            callback_query=query, effective_user=SimpleNamespace(id=SENDER),
        ), None)
        assert approval_id in _BROWSER_PLANS
        backend.perform_action.assert_not_awaited()
        await deliver(f"yes:{approval_id}", channel)
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


@pytest.mark.parametrize("forwarded", [True, False])
def test_forwarded_nonapproval_text_cannot_supply_proof_to_chat(gate, monkeypatch, forwarded):
    async def chat(*args, **kwargs):
        assert _TELEGRAM_REPLY_IDS.get() == (None if forwarded else (50, None))
        return "Synthetic reply"

    monkeypatch.setattr(telegram, "chat", chat)
    channel = SimpleNamespace(send=AsyncMock())
    asyncio.run(deliver("Look at the browser page", channel, telegram_forwarded=forwarded))
    assert channel.send.await_args.args[0].content == "Synthetic reply"


def test_unverified_reply_leaves_delivery_claimable_by_telegram_sender(gate, monkeypatch):
    claim = Mock(wraps=gate._organize_store.claim_browser)
    monkeypatch.setattr(gate._organize_store, "claim_browser", claim)

    async def flow():
        approval_id, backend = await delivered_plan(gate)
        text = f"yes:{approval_id}"
        result = await resolve_approval_reply(gate.handle_user_reply(
            CHAT, text, user_id=SENDER, telegram_message_ids=(50, 10),
        ))
        assert "through Telegram" in result
        claim.assert_not_called()
        assert approval_id in _BROWSER_PLANS
        assert gate.get_pending(CHAT).action_id == approval_id
        backend.perform_action.assert_not_awaited()

        channel = SimpleNamespace(send=AsyncMock())
        await deliver(text, channel, reply_to_message_id=10)
        claim.assert_called_once()
        backend.perform_action.assert_awaited_once()
        assert channel.send.await_args.args[0].content == "Browser action completed."

    asyncio.run(flow())


def test_telegram_edit_denies_old_plan_and_requires_fresh_confirmation(gate):
    async def flow():
        channel = SimpleNamespace(send=AsyncMock())
        original, backend = await delivered_plan(gate)
        await deliver("Change the form destination", channel, message_id=50, reply_to_message_id=10)
        assert "new confirmation" in channel.send.await_args.args[0].content
        assert gate._approval_row_by_id(original).status == "denied"
        assert original not in _BROWSER_PLANS and gate.get_pending(CHAT) is None
        await deliver("yes", channel, message_id=51)
        await deliver(f"yes:{original}", channel, message_id=52)
        backend.perform_action.assert_not_awaited()

        replacement, edited = await delivered_plan(gate, receipt=53, path="revised")
        assert replacement != original
        await deliver("yes", channel, message_id=54)
        edited.perform_action.assert_not_awaited()
        await deliver(f"yes:{replacement}", channel, message_id=55)
        edited.perform_action.assert_awaited_once()

    asyncio.run(flow())
