"""HEA-349: edited Telegram messages cancel pending browser plans in webhook / non-polling ingress too."""

import asyncio
import functools
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update
from telegram.ext import Application

from hearth_nb.approvals_store import _BROWSER_PLANS
from hearth_nb.channels.telegram_batching import telegram_prefetch_eligible
from hearth_nb.channels import telegram
from test_hea342_approval_boundaries import CHAT, SENDER, deliver, delivered_plan, gate  # noqa: F401

WEBHOOK = {"mode": "webhook", "webhook_url": "https://example.com/telegram", "webhook_secret_token": "s3cret"}


def _sync(fn):
    @functools.wraps(fn)
    def run(*args, **kwargs):
        return asyncio.run(fn(*args, **kwargs))

    return run


def _channel(**config):
    settings = SimpleNamespace(telegram_allowed_chat_ids=(int(CHAT),), telegram_allow_unrestricted=False)
    channel = telegram.HearthTelegramChannel(telegram.TelegramConfig(**config), telegram.MessageBus(), settings)
    channel.send = AsyncMock()
    return channel


def _fake_app(monkeypatch):
    updater = SimpleNamespace(stop=AsyncMock(), start_polling=AsyncMock())
    app = SimpleNamespace(updater=updater, add_handler=Mock(), bot=SimpleNamespace(set_webhook=AsyncMock()))

    async def start(channel):
        channel._app = app

    monkeypatch.setattr(telegram.TelegramChannel, "_start_app", start)
    return app


def _edit_handlers(app):
    return [c.args[0] for c in app.add_handler.call_args_list
            if c.args[0].filters == telegram.filters.UpdateType.EDITED_MESSAGE]


def _edit_update(app, *, chat_id=int(CHAT), sender=int(SENDER), message_id=10, text="yes", **extra):
    message = {
        "message_id": message_id, "date": 1700000000, "edit_date": 1700000100,
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": sender, "is_bot": False, "first_name": "A"},
        "text": text, **extra,
    }
    return Update.de_json({"update_id": message_id, "edited_message": message}, app.bot)


async def _dispatch_app(channel, monkeypatch, **config):
    """Start the channel with a real PTB Application (offline) and return it."""
    app = Application.builder().token("123456:TESTTOKEN").build()
    app._initialized = True  # process_update needs initialize(); avoid the network getMe.
    updater = SimpleNamespace(stop=AsyncMock(), start_polling=AsyncMock())

    async def start(ch):
        ch._app = app

    monkeypatch.setattr(telegram.TelegramChannel, "_start_app", start)
    monkeypatch.setattr(app, "updater", updater)
    monkeypatch.setattr(type(app.bot), "set_webhook", AsyncMock())
    await channel._start_app()
    return app


@pytest.mark.parametrize("inline_keyboards", [True, False])
def test_webhook_mode_subscribes_to_telegram_edits(gate, monkeypatch, inline_keyboards):
    app = _fake_app(monkeypatch)
    channel = _channel(**WEBHOOK, inline_keyboards=inline_keyboards)
    asyncio.run(channel._start_app())

    assert len(_edit_handlers(app)) == 1
    app.updater.stop.assert_not_awaited()
    app.updater.start_polling.assert_not_awaited()
    kwargs = app.bot.set_webhook.await_args.kwargs
    expected = ["message", "callback_query"] if inline_keyboards else ["message"]
    assert kwargs["allowed_updates"] == [*expected, "edited_message"]
    assert kwargs["url"] == WEBHOOK["webhook_url"]
    assert kwargs["secret_token"] == WEBHOOK["webhook_secret_token"]
    assert kwargs["drop_pending_updates"] is False


def test_polling_mode_still_subscribes_to_telegram_edits(gate, monkeypatch):
    app = _fake_app(monkeypatch)
    asyncio.run(_channel(mode="polling")._start_app())

    assert len(_edit_handlers(app)) == 1
    app.updater.stop.assert_awaited_once()
    assert "edited_message" in app.updater.start_polling.await_args.kwargs["allowed_updates"]
    app.bot.set_webhook.assert_not_awaited()


def test_webhook_mode_without_browser_actions_leaves_webhook_alone(gate, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    app = _fake_app(monkeypatch)
    asyncio.run(_channel(**WEBHOOK)._start_app())

    assert _edit_handlers(app) == []
    app.bot.set_webhook.assert_not_awaited()


@pytest.mark.parametrize("config", [pytest.param({"mode": "polling"}, id="polling"),
                                    pytest.param(WEBHOOK, id="webhook")])
@pytest.mark.parametrize("edited_id", [1, 10, 11])
@_sync
async def test_edited_message_cancels_browser_plan_via_process_update(gate, monkeypatch, config, edited_id):
    channel = _channel(**config)
    app = await _dispatch_app(channel, monkeypatch)
    approval_id, backend = await delivered_plan(gate)

    await app.process_update(_edit_update(app, message_id=edited_id))

    assert gate._approval_row_by_id(approval_id).status == "denied"
    assert approval_id not in _BROWSER_PLANS
    assert channel.bus.inbound.empty()
    await deliver(f"yes:{approval_id}", channel, message_id=50)
    backend.perform_action.assert_not_awaited()


@pytest.mark.parametrize("config", [pytest.param({"mode": "polling"}, id="polling"),
                                    pytest.param(WEBHOOK, id="webhook")])
@pytest.mark.parametrize(("chat_id", "sender", "extra"), [
    pytest.param(int(CHAT), int(SENDER) + 1, {}, id="non-owner-sender"),
    pytest.param(int(CHAT) + 7, int(CHAT) + 7, {}, id="other-chat"),
    pytest.param(int(CHAT), int(SENDER), {"forward_origin": {
        "type": "user", "date": 1699999999,
        "sender_user": {"id": 5, "is_bot": False, "first_name": "F"}}}, id="forwarded"),
    pytest.param(int(CHAT), int(SENDER), {"caption": "yes", "text": None}, id="caption-only"),
])
@_sync
async def test_untrusted_edit_via_process_update_leaves_plan_and_prefetch_untouched(
    gate, monkeypatch, config, chat_id, sender, extra
):
    channel = _channel(**config)
    app = await _dispatch_app(channel, monkeypatch)
    approval_id, backend = await delivered_plan(gate)
    before = gate._approval_row_by_id(approval_id)

    await app.process_update(_edit_update(app, chat_id=chat_id, sender=sender, **extra))

    assert gate._approval_row_by_id(approval_id) == before
    assert approval_id in _BROWSER_PLANS
    assert channel.bus.inbound.empty()
    backend.perform_action.assert_not_awaited()


@_sync
async def test_owner_edit_via_process_update_never_publishes_or_grants_prefetch(gate, monkeypatch):
    channel = _channel(**WEBHOOK)
    app = await _dispatch_app(channel, monkeypatch)
    approval_id, _ = await delivered_plan(gate)

    await app.process_update(_edit_update(app, text="open https://example.com"))

    assert gate._approval_row_by_id(approval_id).status == "denied"
    # An edit is never republished as an inbound turn, so it cannot carry a prefetch grant.
    assert channel.bus.inbound.empty()
    published = []
    while not channel.bus.inbound.empty():
        published.append(channel.bus.inbound.get_nowait())
    assert not any(telegram_prefetch_eligible(m) for m in published)
