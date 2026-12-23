"""Only authenticated Telegram confirmations may claim a browser plan."""

import asyncio
from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore, _TELEGRAM_REPLY_IDS, resolve_approval_reply
from hearth_nb.approvals_store import BROWSER_NOT_EXECUTED, _BROWSER_PLANS
from hearth_nb_dev.eval.action_fixture import action_fixture_snapshot, telegram_approval_proof
from hearth_nb.browser.actions import BrowserClickTool
from hearth_nb.browser.runtime import close_browser_turn_session, hold_browser_session, set_browser_session, take_browser_session
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_batching import merge_inbound_messages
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


async def delivered_plan(gate, *, receipt=10, path="apply", outcome=True, link=False):
    element = {
        "target": "#form", "tag": "input", "attrs": [["type", "checkbox"]],
        "form": {"action_url": f"https://actions.example/{path}", "method": "POST"},
    }
    if link:
        element = {"target": "#form", "tag": "a", "navigation_url": f"https://actions.example/{path}"}
    snapshot = action_fixture_snapshot(element, inert_document=False)
    backend = SimpleNamespace(action_snapshot=AsyncMock(return_value=snapshot),
                              perform_action=AsyncMock(return_value=outcome), close=AsyncMock())
    set_browser_session(backend)
    with telegram_approval_proof(SENDER, (1, None)):
        if link:
            result = gate.request(
                CHAT, action_type="browser_click", impact=ImpactTag.OUTBOUND, user_id=SENDER,
                summary="Legacy link approval", payload={}, private_plan={
                    "kind": "click", "args": {"target": "#form"}, "snapshot": asdict(snapshot), "link": True,
                },
            )
            hold_browser_session((CHAT, SENDER), backend)
        else:
            result = await ApprovalGatedTool(BrowserClickTool(), gate=gate, chat_id=CHAT).execute(target="#form")
    await close_browser_turn_session()
    assert "I need your approval" in result
    approval_id = gate.get_pending(CHAT).action_id
    if receipt is not None:
        assert gate.mark_confirm_delivered(approval_id, chat_id=CHAT, user_id=SENDER, message_ids=[receipt])
    return approval_id, backend


def test_inline_callback_never_installs_text_reply_proof(gate, monkeypatch):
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
        prompt = gate.get_pending(CHAT).payload["confirm_prompt"]
        assert "Tap **Do it**" not in prompt and f"yes:{approval_id}" in prompt
        query = SimpleNamespace(
            data=f"yes:{approval_id}", answer=AsyncMock(), edit_message_reply_markup=AsyncMock(),
            message=SimpleNamespace(chat_id=int(CHAT), message_id=10),
        )
        await channel._on_callback_query(SimpleNamespace(
            callback_query=query, effective_user=SimpleNamespace(id=SENDER),
        ), None)
        assert approval_id not in _BROWSER_PLANS
        assert channel.send.await_args.args[0].content == "Browser action completed."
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


@pytest.mark.parametrize("media", ["inbound_voice", "inbound_audio"])
def test_transcribed_yes_cannot_claim_or_install_proof(gate, monkeypatch, media):
    claim = Mock(wraps=gate._organize_store.claim_browser)
    monkeypatch.setattr(gate._organize_store, "claim_browser", claim)

    async def chat(*args, **kwargs):
        assert _TELEGRAM_REPLY_IDS.get() is None
        return "Synthetic reply"

    monkeypatch.setattr(telegram, "chat", chat)

    async def flow():
        channel = SimpleNamespace(send=AsyncMock())
        await deliver("Inspect the form", channel, **{media: True})
        assert channel.send.await_args.args[0].content == "Synthetic reply"
        approval_id, backend = await delivered_plan(gate)
        await deliver("yes", channel, reply_to_message_id=10, **{media: True})
        claim.assert_not_called()
        backend.perform_action.assert_not_awaited()
        assert gate.get_pending(CHAT).action_id == approval_id
        await deliver("yes", channel, message_id=51, reply_to_message_id=10)
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


def test_batch_containing_voice_cannot_inherit_the_text_senders_proof(gate, monkeypatch):
    async def chat(*args, **kwargs):
        assert _TELEGRAM_REPLY_IDS.get() is None
        return "Synthetic reply"

    monkeypatch.setattr(telegram, "chat", chat)
    channel = SimpleNamespace(send=AsyncMock())
    batch = merge_inbound_messages([
        telegram.InboundMessage(channel="telegram", chat_id=CHAT, sender_id=SENDER, content="Inspect the page",
                                metadata={"user_id": SENDER, "message_id": 50}),
        telegram.InboundMessage(channel="telegram", chat_id=CHAT, sender_id=SENDER, content="yes",
                                metadata={"user_id": SENDER, "inbound_voice": True}),
    ])
    asyncio.run(telegram.deliver_turn(channel, None, "", batch))
    assert channel.send.await_args.args[0].content == "Synthetic reply"


@pytest.mark.parametrize("bound", [False, True])
def test_unmatched_thread_after_claim_cannot_approve_shortcut(gate, monkeypatch, bound):
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "1")
    executor = Mock(return_value="Ran the other action")
    gate.register_executor("run_shortcut", executor)

    async def flow():
        channel = SimpleNamespace(send=AsyncMock())
        browser_id, browser = await delivered_plan(gate)
        await deliver(f"yes:{browser_id}", channel)
        browser.perform_action.assert_awaited_once()
        gate.request(CHAT, action_type="run_shortcut", impact=ImpactTag.OUTBOUND,
                     summary="Run synthetic shortcut", user_id=SENDER)
        shortcut_id = gate.get_pending(CHAT).action_id
        assert gate.mark_confirm_delivered(shortcut_id, chat_id=CHAT, user_id=SENDER, message_ids=[52])
        text = f"yes:{shortcut_id}" if bound else "yes"
        await deliver(text, channel, message_id=53, reply_to_message_id=999)
        executor.assert_not_called()
        assert gate.get_pending(CHAT).action_id == shortcut_id
        await deliver(text, channel, message_id=54, reply_to_message_id=52)
        executor.assert_called_once()

    asyncio.run(flow())


@pytest.mark.parametrize(("edited_id", "reply_to"), [(1, None), (10, None), (11, 10), (11, None)])
def test_telegram_edited_message_invalidates_browser_approval(gate, edited_id, reply_to):
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    channel.send = AsyncMock()

    async def flow():
        approval_id, backend = await delivered_plan(gate)
        target = SimpleNamespace(chat_id=int(CHAT), message_id=reply_to) if reply_to else None
        update = SimpleNamespace(
            edited_message=SimpleNamespace(chat_id=int(CHAT), message_id=edited_id, reply_to_message=target,
                                           text="Edited confirmation text"),
            effective_user=SimpleNamespace(id=SENDER),
        )
        await telegram.accept_telegram_update(channel, update)
        assert gate._approval_row_by_id(approval_id).status == "denied"
        assert approval_id not in _BROWSER_PLANS
        await deliver(f"yes:{approval_id}", channel, message_id=50)
        backend.perform_action.assert_not_awaited()

    asyncio.run(flow())


def test_browser_approval_transport_subscribes_to_telegram_edits(gate, monkeypatch):
    updater = SimpleNamespace(stop=AsyncMock(), start_polling=AsyncMock())
    app = SimpleNamespace(updater=updater, add_handler=Mock())

    async def start(channel):
        channel._app = app

    monkeypatch.setattr(telegram.TelegramChannel, "_start_app", start)
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(), telegram.MessageBus(), settings)
    asyncio.run(channel._start_app())

    updater.stop.assert_awaited_once()
    assert "edited_message" in updater.start_polling.await_args.kwargs["allowed_updates"]
    assert any(call.args[0].filters == telegram.filters.UpdateType.EDITED_MESSAGE for call in app.add_handler.call_args_list)


@pytest.mark.parametrize(("outcome", "expected"), [
    (True, "Browser action completed."),
    (None, "TOOL_ERROR: Browser action completion could not be verified."),
    (False, BROWSER_NOT_EXECUTED),
])
def test_sqlite_records_the_actual_browser_outcome(gate, outcome, expected):
    async def flow():
        channel = SimpleNamespace(send=AsyncMock())
        approval_id, backend = await delivered_plan(gate, outcome=outcome)
        async def perform(*_):
            assert gate._approval_row_by_id(approval_id).outcome_message is None
            return outcome

        backend.perform_action.side_effect = perform
        await deliver(f"yes:{approval_id}", channel)
        assert channel.send.await_args.args[0].content == expected
        assert gate._approval_row_by_id(approval_id).outcome_message == expected
        await deliver(f"yes:{approval_id}", channel, message_id=51)
        backend.perform_action.assert_awaited_once()

    asyncio.run(flow())


def test_legacy_link_approval_hands_off_and_closes_session(gate):
    async def flow():
        channel = SimpleNamespace(send=AsyncMock())
        approval_id, backend = await delivered_plan(gate, link=True)
        await deliver(f"yes:{approval_id}", channel)
        backend.perform_action.assert_not_awaited()
        backend.close.assert_awaited_once()
        assert take_browser_session((CHAT, SENDER)) is None
        assert "activate the link yourself" in channel.send.await_args.args[0].content
        assert "Browser action completed" not in channel.send.await_args.args[0].content

    asyncio.run(flow())


def test_sqlite_records_link_handoff_even_if_browser_cleanup_is_cancelled(gate):
    async def flow():
        channel = SimpleNamespace(send=AsyncMock())
        approval_id, backend = await delivered_plan(gate, link=True)
        backend.close.side_effect = asyncio.CancelledError
        with pytest.raises(asyncio.CancelledError):
            await deliver(f"yes:{approval_id}", channel)
        assert "activate the link yourself" in gate._approval_row_by_id(approval_id).outcome_message
        backend.perform_action.assert_not_awaited()

    asyncio.run(flow())
