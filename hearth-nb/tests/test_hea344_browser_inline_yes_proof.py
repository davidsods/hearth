"""HEA-344: Telegram inline callbacks bind the browser plan, sender, and receipt."""

import asyncio
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram.error import BadRequest, TelegramError

from hearth_nb import approvals_store
from hearth_nb.approvals import ImpactTag, _FORGED_MESSAGE, _TELEGRAM_CALLBACK_PROOF, resolve_approval_reply
from hearth_nb.approvals_store import BROWSER_APPROVAL_EXPIRED, _BROWSER_PLANS
from hearth_nb.browser import actions
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_approvals import approval_reply_buttons
from test_hea342_approval_boundaries import CHAT, SENDER, delivered_plan, gate  # noqa: F401


@pytest.fixture
def channel(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(inline_keyboards=True), telegram.MessageBus(), settings,
    )

    async def send(_):
        assert _TELEGRAM_CALLBACK_PROOF.get() is None

    channel.send = AsyncMock(side_effect=send)
    return channel


async def tap(channel, data, *, message_id=10, sender=SENDER, forwarded=False, clear_keyboard=False, on_answer=None):
    message = SimpleNamespace(chat_id=int(CHAT), message_id=message_id)
    if forwarded:
        message.forward_origin = object()
    query = SimpleNamespace(
        data=data, answer=AsyncMock(side_effect=on_answer), edit_message_reply_markup=AsyncMock(), message=message,
    )
    update = SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=int(sender)))
    sent_before = channel.send.await_count
    await channel._on_callback_query(update, None)
    assert channel.send.await_count == sent_before + 1
    assert _TELEGRAM_CALLBACK_PROOF.get() is None
    query.answer.assert_awaited_once()
    if clear_keyboard:
        query.edit_message_reply_markup.assert_awaited_once_with(reply_markup=None)
    else:
        query.edit_message_reply_markup.assert_not_awaited()
    return channel.send.await_args.args[0].content


def assert_plan_pending(gate, approval_id, backend):
    backend.perform_action.assert_not_awaited()
    assert gate._approval_row_by_id(approval_id).status == "pending"
    assert approval_id in _BROWSER_PLANS


def test_owner_inline_yes_runs_bound_plan_once(gate, channel):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        keyboard = channel._build_keyboard(approval_reply_buttons(gate, CHAT))
        yes = keyboard.inline_keyboard[0][0].callback_data
        assert yes == f"yes:{approval_id}"

        assert await tap(channel, yes, clear_keyboard=True) == "Browser action completed."
        backend.perform_action.assert_awaited_once()
        assert backend.perform_action.await_args.args[:2] == ("submit", {"target": "#form"})
        assert approval_id not in _BROWSER_PLANS
        assert "approval changed" in await tap(channel, yes)
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


@pytest.mark.parametrize("update_fields", [
    {"sender": "1003"}, {"message_id": 11}, {"message_id": 10.0}, {"forwarded": True},
], ids=["non-owner", "wrong-receipt", "non-integer-receipt", "forwarded"])
def test_invalid_tap_leaves_confirmation_claimable(gate, channel, update_fields):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        yes = f"yes:{approval_id}"
        assert await tap(channel, yes, **update_fields) == _FORGED_MESSAGE
        assert_plan_pending(gate, approval_id, backend)
        assert await tap(channel, yes, clear_keyboard=True) == "Browser action completed."
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


def test_forged_approval_id_cannot_use_another_plans_confirm_message(gate, channel):
    async def flow():
        old_id, old_backend = await delivered_plan(gate, receipt=10)
        new_id, new_backend = await delivered_plan(gate, receipt=11, path="new")
        assert new_id != old_id
        assert await tap(channel, f"yes:{new_id}", message_id=10) == _FORGED_MESSAGE
        assert await tap(channel, f"yes:{old_id}", message_id=11) == _FORGED_MESSAGE
        old_backend.perform_action.assert_not_awaited()
        assert_plan_pending(gate, new_id, new_backend)
        assert await tap(channel, f"yes:{new_id}", message_id=11, clear_keyboard=True) == "Browser action completed."
        new_backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


def test_unknown_approval_before_receipt_keeps_keyboard_for_owner(gate, channel):
    async def flow():
        approval_id, backend = await delivered_plan(gate, receipt=None)
        assert await tap(channel, "yes:unknown-approval") == _FORGED_MESSAGE
        assert_plan_pending(gate, approval_id, backend)
        assert gate.mark_confirm_delivered(approval_id, chat_id=CHAT, user_id=SENDER, message_ids=[10])
        assert await tap(channel, f"yes:{approval_id}", clear_keyboard=True) == "Browser action completed."
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


@pytest.mark.parametrize("expires_during_claim", [False, True])
def test_expired_inline_yes_leaves_row_and_plan_unchanged(gate, channel, monkeypatch, expires_during_claim):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        before = gate._approval_row_by_id(approval_id)
        deadline = datetime.fromisoformat(before.expires_at)
        store = gate._organize_store
        claim = store.claim_browser

        def expire_at_claim(*args, **kwargs):
            monkeypatch.setattr(approvals_store, "_browser_now", lambda: deadline)
            return claim(*args, **kwargs)

        spy = Mock(side_effect=expire_at_claim)
        monkeypatch.setattr(store, "claim_browser", spy)
        if not expires_during_claim:
            monkeypatch.setattr(approvals_store, "_browser_now", lambda: deadline)
        assert "browser approval has expired" in await tap(channel, f"yes:{approval_id}")
        assert spy.call_count == int(expires_during_claim)
        assert gate._approval_row_by_id(approval_id) == before
        assert_plan_pending(gate, approval_id, backend)

    asyncio.run(flow())


@pytest.mark.parametrize("expires_during_claim", [False, True], ids=["already-expired", "expires-at-update"])
def test_expired_inline_no_leaves_row_and_plan_unchanged(gate, channel, monkeypatch, expires_during_claim):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        before = gate._approval_row_by_id(approval_id)
        plan = _BROWSER_PLANS[approval_id]
        deadline = datetime.fromisoformat(before.expires_at)
        now = deadline - timedelta(microseconds=1) if expires_during_claim else deadline
        monkeypatch.setattr(approvals_store, "_browser_now", lambda: now)
        store = gate._organize_store
        supersede = store._supersede_browser

        def expire_at_update(*args, **kwargs):
            nonlocal now
            now = deadline
            return supersede(*args, **kwargs)

        update = Mock(side_effect=expire_at_update)
        monkeypatch.setattr(store, "_supersede_browser", update)
        assert await tap(channel, f"no:{approval_id}") == BROWSER_APPROVAL_EXPIRED
        assert update.call_count == int(expires_during_claim)
        assert gate._approval_row_by_id(approval_id) == before
        assert _BROWSER_PLANS[approval_id] is plan
        assert_plan_pending(gate, approval_id, backend)

    asyncio.run(flow())


def test_browser_execution_has_no_proof_and_follows_acknowledgement(gate, channel, monkeypatch):
    answer_fails = False
    events = []
    execute = actions.execute_claimed_action

    async def answer():
        assert _TELEGRAM_CALLBACK_PROOF.get() is None
        events.append("answer")
        if answer_fails:
            raise BadRequest("Query is too old")

    async def execute_without_proof(*args):
        assert _TELEGRAM_CALLBACK_PROOF.get() is None
        events.append("execute")
        return await execute(*args)

    monkeypatch.setattr(actions, "execute_claimed_action", execute_without_proof)

    async def flow():
        approval_id, backend = await delivered_plan(gate)
        assert await tap(channel, f"yes:{approval_id}", clear_keyboard=True, on_answer=answer) == "Browser action completed."
        assert events == ["answer", "execute"]
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


@pytest.mark.parametrize(("tool", "payload"), [
    ("send_outbound_message", {"recipient": "penpal@example.com", "channel": "email", "text": "Synthetic message"}),
    ("create_event", {"title": "Synthetic event", "start": "2026-12-16T16:00:00Z"}),
])
def test_non_browser_executor_and_worker_have_no_callback_proof(gate, channel, tool, payload):
    workers = []

    async def observe_proof():
        return _TELEGRAM_CALLBACK_PROOF.get()

    def execute(_):
        assert _TELEGRAM_CALLBACK_PROOF.get() is None
        workers.append(asyncio.create_task(observe_proof()))
        return "Approved action completed."

    async def flow():
        gate.register_executor(tool, execute)
        gate.request(CHAT, action_type=tool, impact=ImpactTag.OUTBOUND, summary=tool, payload=payload, user_id=SENDER)
        approval_id = gate.get_pending(CHAT).action_id
        assert gate.mark_confirm_delivered(approval_id, chat_id=CHAT, user_id=SENDER, message_ids=[10])
        gate.store_confirm_message_id(approval_id, chat_id=CHAT, message_id=10)
        assert await tap(channel, f"yes:{approval_id}", clear_keyboard=True) == "Approved action completed."
        assert await asyncio.gather(*workers) == [None]

    asyncio.run(flow())


def test_browser_message_cannot_approve_another_tool(gate, channel):
    async def flow():
        _, backend = await delivered_plan(gate)
        executor = Mock(return_value="Executed")
        gate.register_executor("send_email", executor)
        other_id = gate._organize_store.insert_pending(
            tool="send_email", args={}, description="Send synthetic email", impact="outbound",
            chat_id=CHAT, user_id=SENDER,
        )
        assert gate.mark_confirm_delivered(other_id, chat_id=CHAT, user_id=SENDER)
        assert await tap(channel, f"yes:{other_id}") == _FORGED_MESSAGE
        assert gate._approval_row_by_id(other_id).status == "pending"
        executor.assert_not_called()
        backend.perform_action.assert_not_awaited()

    asyncio.run(flow())


@pytest.mark.parametrize("approved", [True, False])
def test_direct_callback_without_proof_leaves_plan_pending(gate, channel, approved):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        assert _TELEGRAM_CALLBACK_PROOF.get() is None
        result = gate.handle_approval_callback(
            chat_id=CHAT, user_id=SENDER, approved=approved, approval_id=approval_id, message_id=10,
        )
        assert await resolve_approval_reply(result) == _FORGED_MESSAGE
        assert_plan_pending(gate, approval_id, backend)
        assert await tap(channel, f"no:{approval_id}", clear_keyboard=True) == (
            "Cancelled. Request the browser action again for a new confirmation."
        )
        assert gate._approval_row_by_id(approval_id).status == "denied"
        assert approval_id not in _BROWSER_PLANS
        backend.perform_action.assert_not_awaited()

    asyncio.run(flow())


@pytest.mark.parametrize("approved", [True, False])
@pytest.mark.parametrize("error", [BadRequest("Query is too old and response timeout expired"), TelegramError("boom")])
def test_failed_acknowledgement_leaves_row_plan_and_keyboard_untouched(gate, channel, monkeypatch, approved, error):
    async def flow():
        approval_id, backend = await delivered_plan(gate)
        before = gate._approval_row_by_id(approval_id)
        plan = _BROWSER_PLANS[approval_id]
        handle = Mock(side_effect=AssertionError("gate must not be called"))
        monkeypatch.setattr(gate, "handle_approval_callback", handle)
        proofs = []

        async def answer():
            proofs.append(_TELEGRAM_CALLBACK_PROOF.get())
            raise error

        message = SimpleNamespace(chat_id=int(CHAT), message_id=10)
        query = SimpleNamespace(
            data=f"{'yes' if approved else 'no'}:{approval_id}", answer=AsyncMock(side_effect=answer),
            edit_message_reply_markup=AsyncMock(), message=message,
        )
        await channel._on_callback_query(
            SimpleNamespace(callback_query=query, effective_user=SimpleNamespace(id=int(SENDER))), None,
        )
        query.answer.assert_awaited_once()
        assert proofs == [None]
        assert _TELEGRAM_CALLBACK_PROOF.get() is None
        handle.assert_not_called()
        channel.send.assert_not_awaited()
        query.edit_message_reply_markup.assert_not_awaited()
        assert gate._approval_row_by_id(approval_id) == before
        assert _BROWSER_PLANS[approval_id] is plan
        assert_plan_pending(gate, approval_id, backend)

    asyncio.run(flow())
