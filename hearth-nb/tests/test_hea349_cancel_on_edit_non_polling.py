"""HEA-349: edited Telegram messages cancel pending browser plans in webhook / non-polling ingress too."""

import asyncio
import functools
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from telegram import Update, User
from telegram.ext import Application, CommandHandler, Updater

from hearth_nb.approvals_store import _BROWSER_PLANS
from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_batching import telegram_prefetch_eligible
from test_hea342_approval_boundaries import CHAT, SENDER, deliver, delivered_plan, gate  # noqa: F401

WEBHOOK = {"mode": "webhook", "webhook_url": "https://example.com/telegram", "webhook_secret_token": "s3cret"}
MODES = [pytest.param({"mode": "polling"}, id="polling"), pytest.param(WEBHOOK, id="webhook")]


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


def _is_edit_handler(handler):
    return handler.filters == telegram.filters.UpdateType.EDITED_MESSAGE


def _simulate_nanobot_start(monkeypatch, app, *, inline_keyboards):
    """Stand in for nanobot _start_app: start ingress with its own allowed_updates."""
    allowed = ["message", "callback_query"] if inline_keyboards else ["message"]
    seen = {}

    async def start(channel):
        channel._app = app
        if channel.config.mode == "webhook":
            # Record whether the edit handler exists before ingress starts.
            await Updater.start_webhook(channel._app.updater, allowed_updates=allowed)
        else:
            await Updater.start_polling(channel._app.updater, allowed_updates=allowed)

    monkeypatch.setattr(telegram.TelegramChannel, "_start_app", start)
    return seen


def _fake_app():
    updater = SimpleNamespace(stop=AsyncMock(), start_polling=AsyncMock())
    return SimpleNamespace(updater=updater, add_handler=Mock(), bot=SimpleNamespace(set_webhook=AsyncMock()))


def _edit_update(app, *, chat_id=int(CHAT), sender=int(SENDER), message_id=10, text="yes", command=False, **extra):
    message = {
        "message_id": message_id, "date": 1700000000, "edit_date": 1700000100,
        "chat": {"id": chat_id, "type": "private"},
        "from": {"id": sender, "is_bot": False, "first_name": "A"},
        "text": text, **extra,
    }
    if command:
        message["entities"] = [{"type": "bot_command", "offset": 0, "length": len(text.split()[0])}]
    return Update.de_json({"update_id": message_id, "edited_message": message}, app.bot)


async def _dispatch_app(channel, monkeypatch, *, commands=()):
    """Start the channel with a real PTB Application (offline) and return it."""
    app = Application.builder().token("123456:TESTTOKEN").build()
    app._initialized = True  # process_update needs initialize(); avoid the network getMe.
    app.bot._bot_user = User(id=1, first_name="b", is_bot=True, username="hearthbot")
    for command, callback in commands:
        app.add_handler(CommandHandler(command, callback), group=0)
    monkeypatch.setattr(app, "updater", SimpleNamespace(stop=AsyncMock(), start_polling=AsyncMock()))
    monkeypatch.setattr(Updater, "start_webhook", AsyncMock())
    monkeypatch.setattr(Updater, "start_polling", AsyncMock())
    _simulate_nanobot_start(monkeypatch, app, inline_keyboards=channel.config.inline_keyboards)
    await channel._start_app()
    return app


@pytest.mark.parametrize("inline_keyboards", [True, False])
def test_webhook_mode_subscribes_to_telegram_edits_before_ingress_starts(gate, monkeypatch, inline_keyboards):
    app = _fake_app()
    seen = {}

    async def record_start(updater, *args, **kwargs):
        # Count edit handlers at the moment ingress starts.
        seen["handlers_before_ingress"] = sum(
            _is_edit_handler(c.args[0]) for c in app.add_handler.call_args_list
        )

    start_webhook = AsyncMock(side_effect=record_start)
    monkeypatch.setattr(Updater, "start_webhook", start_webhook)
    channel = _channel(**WEBHOOK, inline_keyboards=inline_keyboards)
    _simulate_nanobot_start(monkeypatch, app, inline_keyboards=inline_keyboards)
    asyncio.run(channel._start_app())

    start_webhook.assert_awaited_once()
    expected = ["message", "callback_query"] if inline_keyboards else ["message"]
    assert start_webhook.await_args.kwargs["allowed_updates"] == [*expected, "edited_message"]
    assert seen["handlers_before_ingress"] == 1
    edit_handlers = [c.args[0] for c in app.add_handler.call_args_list if _is_edit_handler(c.args[0])]
    assert len(edit_handlers) == 1
    assert edit_handlers[0].callback == channel._on_edited_message
    app.updater.stop.assert_not_awaited()
    app.updater.start_polling.assert_not_awaited()
    app.bot.set_webhook.assert_not_awaited()
    assert Updater.start_webhook is start_webhook  # class patch restored


def test_webhook_mode_restores_start_webhook_when_startup_fails(gate, monkeypatch):
    app = _fake_app()
    start_webhook = AsyncMock(side_effect=OSError("port in use"))
    monkeypatch.setattr(Updater, "start_webhook", start_webhook)
    channel = _channel(**WEBHOOK)
    _simulate_nanobot_start(monkeypatch, app, inline_keyboards=False)
    with pytest.raises(OSError):
        asyncio.run(channel._start_app())
    assert Updater.start_webhook is start_webhook


def test_polling_mode_still_subscribes_to_telegram_edits(gate, monkeypatch):
    app = _fake_app()
    monkeypatch.setattr(Updater, "start_webhook", AsyncMock())
    asyncio.run(_start_polling(app, monkeypatch))

    edit_handlers = [c.args[0] for c in app.add_handler.call_args_list if _is_edit_handler(c.args[0])]
    assert len(edit_handlers) == 1
    app.updater.stop.assert_awaited_once()
    assert "edited_message" in app.updater.start_polling.await_args.kwargs["allowed_updates"]
    Updater.start_webhook.assert_not_awaited()


async def _start_polling(app, monkeypatch):
    async def start(channel):
        channel._app = app

    monkeypatch.setattr(telegram.TelegramChannel, "_start_app", start)
    await _channel(mode="polling")._start_app()


def test_webhook_mode_without_browser_actions_leaves_webhook_alone(gate, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    app = _fake_app()
    start_webhook = AsyncMock()
    monkeypatch.setattr(Updater, "start_webhook", start_webhook)
    channel = _channel(**WEBHOOK, inline_keyboards=True)
    _simulate_nanobot_start(monkeypatch, app, inline_keyboards=True)
    asyncio.run(channel._start_app())

    # The edit guard is installed even with browser actions off, but the
    # webhook subscription is not expanded to edited_message.
    assert len([c for c in app.add_handler.call_args_list if _is_edit_handler(c.args[0])]) == 1
    assert start_webhook.await_args.kwargs["allowed_updates"] == ["message", "callback_query"]
    assert Updater.start_webhook is start_webhook


@pytest.mark.parametrize("config", MODES)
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


@pytest.mark.parametrize("config", MODES)
@pytest.mark.parametrize(("chat_id", "sender", "extra"), [
    pytest.param(int(CHAT), int(SENDER) + 1, {}, id="non-owner-sender"),
    pytest.param(int(CHAT) + 7, int(CHAT) + 7, {}, id="other-chat"),
    pytest.param(int(CHAT), int(SENDER), {"forward_origin": {
        "type": "user", "date": 1699999999,
        "sender_user": {"id": 5, "is_bot": False, "first_name": "F"}}}, id="forwarded"),
    pytest.param(int(CHAT), int(SENDER), {"caption": "yes", "text": None}, id="caption-only"),
])
@_sync
async def test_untrusted_edit_via_process_update_leaves_plan_untouched(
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


@pytest.mark.parametrize("config", MODES)
@_sync
async def test_owner_edit_via_process_update_never_publishes_or_grants_prefetch(gate, monkeypatch, config):
    channel = _channel(**config)
    app = await _dispatch_app(channel, monkeypatch)
    approval_id, _ = await delivered_plan(gate)

    await app.process_update(_edit_update(app, text="open https://example.com"))

    assert gate._approval_row_by_id(approval_id).status == "denied"
    # An edit is never republished as an inbound turn, so it cannot carry a prefetch grant.
    published = []
    while not channel.bus.inbound.empty():
        published.append(channel.bus.inbound.get_nowait())
    assert published == []
    assert not any(telegram_prefetch_eligible(m) for m in published)


@pytest.mark.parametrize("config", MODES)
@pytest.mark.parametrize("command", ["badreply", "traces", "why"])
@_sync
async def test_edited_command_does_not_reach_later_command_handlers(gate, monkeypatch, config, command):
    hits = []

    async def record(update, context):
        hits.append(update.effective_message.text)

    channel = _channel(**config)
    app = await _dispatch_app(channel, monkeypatch, commands=[(command, record)])
    await delivered_plan(gate)

    await app.process_update(_edit_update(app, text=f"/{command} x", command=True))
    assert hits == []

    # A fresh (non-edited) command still reaches its handler.
    fresh = {"message_id": 20, "date": 1700000000, "chat": {"id": int(CHAT), "type": "private"},
             "from": {"id": int(SENDER), "is_bot": False, "first_name": "A"}, "text": f"/{command} x",
             "entities": [{"type": "bot_command", "offset": 0, "length": len(command) + 1}]}
    await app.process_update(Update.de_json({"update_id": 20, "message": fresh}, app.bot))
    assert hits == [f"/{command} x"]


def test_overlapping_webhook_starts_both_subscribe_to_edits(gate, monkeypatch):
    calls = []
    release = asyncio.Event()
    entered = 0

    async def slow_start_webhook(updater, *args, **kwargs):
        nonlocal entered
        entered += 1
        if entered == 1:
            await release.wait()
        calls.append(list(kwargs["allowed_updates"]))

    original = Updater.start_webhook
    monkeypatch.setattr(Updater, "start_webhook", slow_start_webhook)
    apps = []
    overlap = []

    async def start(channel):
        app = _fake_app()
        apps.append(app)
        channel._app = app
        await Updater.start_webhook(app.updater, allowed_updates=["message", "callback_query"])

    monkeypatch.setattr(telegram.TelegramChannel, "_start_app", start)

    async def flow():
        first = asyncio.create_task(_channel(**WEBHOOK, inline_keyboards=True)._start_app())
        while entered < 1:
            await asyncio.sleep(0)
        second = asyncio.create_task(_channel(**WEBHOOK, inline_keyboards=True)._start_app())
        # The second start must reach start_webhook while the first is still
        # inside it; otherwise startup is serialized.
        for _ in range(200):
            if entered >= 2:
                break
            await asyncio.sleep(0.005)
        overlap.append(entered >= 2)
        release.set()
        await asyncio.gather(first, second)

    asyncio.run(flow())
    assert overlap == [True], "second webhook start did not enter while the first was running"
    assert calls == [["message", "callback_query", "edited_message"]] * 2
    for app in apps:
        assert sum(_is_edit_handler(c.args[0]) for c in app.add_handler.call_args_list) == 1
    assert Updater.start_webhook is slow_start_webhook
    monkeypatch.setattr(Updater, "start_webhook", original)


@_sync
async def test_failed_edit_cancellation_is_reported_and_still_stops_handlers(gate, monkeypatch):
    hits = []

    async def record(update, context):
        hits.append(update.effective_message.text)

    channel = _channel(**WEBHOOK)
    app = await _dispatch_app(channel, monkeypatch, commands=[("badreply", record)])
    errors = []

    async def on_error(update, context):
        errors.append(context.error)

    app.add_error_handler(on_error)

    async def boom(update, context):
        raise RuntimeError("approval store unavailable")

    monkeypatch.setattr(channel, "_on_message", boom)
    await app.process_update(_edit_update(app, text="/badreply x", command=True))

    assert [type(e) for e in errors] == [RuntimeError]
    assert hits == []


def test_polling_mode_without_browser_actions_installs_edit_guard_without_resubscribing(gate, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    app = _fake_app()
    asyncio.run(_start_polling(app, monkeypatch))

    edit_handlers = [c.args[0] for c in app.add_handler.call_args_list if _is_edit_handler(c.args[0])]
    assert len(edit_handlers) == 1
    app.updater.stop.assert_not_awaited()
    app.updater.start_polling.assert_not_awaited()


@pytest.mark.parametrize("config", MODES)
@pytest.mark.parametrize("command", ["badreply", "traces", "why"])
@_sync
async def test_flag_off_edited_command_does_not_reach_command_handlers(gate, monkeypatch, config, command):
    """After a flag rollback, an edit delivered under the earlier subscription is still stopped."""
    hits = []

    async def record(update, context):
        hits.append(update.effective_message.text)

    channel = _channel(**config)
    approval_id, backend = await delivered_plan(gate)
    # Browser actions are off before startup, as after a flag rollback + restart.
    monkeypatch.setenv("HEARTH_NB_BROWSER_ACTIONS_ENABLED", "0")
    app = await _dispatch_app(channel, monkeypatch, commands=[(command, record)])

    await app.process_update(_edit_update(app, text=f"/{command} x", command=True))
    await app.process_update(_edit_update(app, message_id=11, text="yes"))

    assert hits == []
    # Cancellation itself stays gated on the flag.
    assert gate._approval_row_by_id(approval_id).status == "pending"
    assert channel.bus.inbound.empty()
    backend.perform_action.assert_not_awaited()

    fresh = {"message_id": 20, "date": 1700000000, "chat": {"id": int(CHAT), "type": "private"},
             "from": {"id": int(SENDER), "is_bot": False, "first_name": "A"}, "text": f"/{command} x",
             "entities": [{"type": "bot_command", "offset": 0, "length": len(command) + 1}]}
    await app.process_update(Update.de_json({"update_id": 20, "message": fresh}, app.bot))
    assert hits == [f"/{command} x"]
