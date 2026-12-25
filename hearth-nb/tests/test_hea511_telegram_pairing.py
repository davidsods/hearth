import asyncio
import json
import logging
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest
import yaml
from nanobot.bus.delivery import DeliveryRejectedError
from nanobot.bus.events import OutboundMessage
from nanobot.bus.queue import MessageBus
from telegram.error import BadRequest, RetryAfter

from hearth_nb.channels import telegram
from hearth_nb.channels.telegram_pairing import CALLBACK_PREFIX, TelegramPairing, private_user
from hearth_nb_dev.eval.telegram_pairing_fixture import (
    BOT_ID,
    TOKEN,
    callback_for,
    pending_link,
    run_pairing_fixture,
    update_for,
    write_link,
)


def test_pairing_feature_eval(tmp_path, caplog):
    dataset = Path(__file__).resolve().parents[2] / "evals/features/hea511-optional-telegram-channel.yaml"
    case = yaml.safe_load(dataset.read_text())["cases"][0]
    fixture = case["metadata"]["telegram_pairing_eval_fixture"]
    code_seed = "synthetic-hidden-callback-value"
    root = logging.getLogger()
    root_filters = list(root.filters)
    handler_filters = [(handler, list(handler.filters)) for handler in root.handlers]
    known_handlers = list(root.handlers)
    noisy = {
        name: logging.getLogger(name).level
        for name in getattr(telegram, "_NOISY_HTTP_LOGGERS", ())
    }
    try:
        # Earlier browser suites can leave nanobot.webui loaded (Playwright startup makes
        # inspect.getmodule scan sys.modules, which loads nanobot's lazy webui alias).
        # Drop modules loaded before this test; an import caused by building the channel
        # itself still trips the guard.
        for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing"):
            sys.modules.pop(name, None)
        with caplog.at_level(logging.DEBUG), patch(
            "hearth_nb.channels.telegram_pairing.secrets.token_urlsafe", return_value=code_seed,
        ):
            reply = asyncio.run(run_pairing_fixture(tmp_path, fixture, case["inputs"]["prompt"]))
        assert reply == fixture["assistant_reply"]
        assert TOKEN not in caplog.text
        assert code_seed not in caplog.text
    finally:
        # run_pairing_fixture installs process-wide log redaction; do not leak it.
        root.filters[:] = root_filters
        for handler, filters in handler_filters:
            handler.filters[:] = filters
        for handler in root.handlers:
            if handler not in known_handlers:
                handler.filters[:] = [
                    item for item in handler.filters
                    if not isinstance(item, telegram._SecretLogFilter)
                ]
        for name, level in noisy.items():
            logging.getLogger(name).setLevel(level)


def test_pairing_feature_eval_after_earlier_webui_import(tmp_path, caplog):
    """The pairing eval must pass even when an earlier test left nanobot.webui loaded."""
    import types

    sys.modules.setdefault("nanobot.webui", types.ModuleType("nanobot.webui"))
    test_pairing_feature_eval(tmp_path, caplog)


def test_private_identity_and_restarted_challenge(tmp_path):
    async def scenario():
        disabled = TelegramPairing(tmp_path)
        enabled = TelegramPairing(tmp_path, BOT_ID)
        wrong_bot = TelegramPairing(tmp_path, BOT_ID + 1)
        owner = update_for(711001, "/pair")
        pending_link(tmp_path)
        for pairing in (disabled, wrong_bot):
            await pairing.on_pair_command(owner)
        owner.message.reply_text.assert_not_awaited()
        for update in (update_for(711001, "/pair", chat_type="group"),
                       update_for(711001, "/pair", sender_id=711002)):
            assert private_user(update) is None
            await enabled.on_pair_command(update)
            update.message.reply_text.assert_not_awaited()

        await enabled.on_pair_command(owner)
        code = owner.message.reply_text.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data
        pending_link(tmp_path)
        callback = callback_for(owner, code)
        await enabled.on_pair_callback(callback)
        callback.callback_query.answer.assert_awaited_once_with("This link is invalid or expired.")
        assert enabled.allowed_chat_ids() == ()
    asyncio.run(scenario())


def test_bad_or_mismatched_state_never_adds_an_allowlist_entry(tmp_path):
    pairing = TelegramPairing(tmp_path, BOT_ID)
    request = pending_link(tmp_path)
    approved = dict(request, state="approved", chatId=711001)
    write_link(tmp_path, approved)
    assert pairing.allowed_chat_ids() == ()

    receipt = {"requestId": request["requestId"], "botId": BOT_ID, "chatId": 711001}
    (tmp_path / "telegram-link-receipt.json").write_text(json.dumps(receipt))
    assert pairing.allowed_chat_ids() == (711001,)
    assert TelegramPairing(tmp_path).allowed_chat_ids() == ()
    assert TelegramPairing(tmp_path, BOT_ID + 1).allowed_chat_ids() == ()
    for bad_id in (711002, True, "711001", -711001):
        write_link(tmp_path, dict(approved, chatId=bad_id))
        assert pairing.allowed_chat_ids() == ()
    (tmp_path / "telegram-link.json").write_text("{incomplete")
    assert pairing.allowed_chat_ids() == ()


@pytest.fixture
def paired_channel(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_TELEGRAM_PAIRING", "1")
    settings = SimpleNamespace(
        data_dir=tmp_path, telegram_allowed_chat_ids=(711002,), telegram_allow_unrestricted=False,
    )
    channel = telegram.HearthTelegramChannel(
        telegram.TelegramConfig(token=TOKEN, rich_messages=False), MessageBus(), settings,
    )
    channel._pairing = TelegramPairing(tmp_path, BOT_ID)
    state = pending_link(tmp_path)
    write_link(tmp_path, dict(state, state="approved", chatId=711001))
    receipt = {"requestId": state["requestId"], "botId": BOT_ID, "chatId": 711001}
    (tmp_path / "telegram-link-receipt.json").write_text(json.dumps(receipt))
    channel._app = SimpleNamespace(bot=SimpleNamespace(send_message=AsyncMock(), send_chat_action=AsyncMock()))
    channel._app_ready.set()
    return channel


def test_stale_pairing_callback_is_reserved_after_flag_rollback(paired_channel, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_TELEGRAM_PAIRING", "0")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "0")
    channel = telegram.HearthTelegramChannel(paired_channel.config, MessageBus(), paired_channel._settings)
    owner = update_for(711002, "Choose an option")
    channel._handle_message = AsyncMock()

    async def verify():
        callback = callback_for(owner, CALLBACK_PREFIX + "stale")
        callback.callback_query.message = owner.message
        await channel._on_callback_query(callback, None)
        channel._handle_message.assert_not_awaited()
        callback.callback_query.data = "A normal option"
        await channel._on_callback_query(callback, None)
        assert channel._handle_message.await_args.kwargs["content"] == "A normal option"

    asyncio.run(verify())


def test_browser_approval_rechecks_pairing_after_answer(paired_channel, monkeypatch):
    channel = paired_channel
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    owner = update_for(711001, "Approve a browser action")
    callback = callback_for(owner, "yes:fixture-approval")
    query = callback.callback_query
    query.message = owner.message
    query.edit_message_reply_markup = AsyncMock()
    row = SimpleNamespace(tool="browser_click", chat_id="711001", user_id="711001",
                          extra={"send_confirm_message_ids": (owner.message.message_id,)})
    gate = Mock()
    gate._approval_row_by_id.return_value = row
    gate.handle_approval_callback.return_value = "Approved"
    monkeypatch.setattr(telegram, "approval_gate_for", lambda _settings: gate)

    async def disconnect():
        await asyncio.sleep(0)
        (channel._settings.data_dir / "telegram-link.json").unlink()

    query.answer.side_effect = disconnect
    asyncio.run(channel._on_callback_query(callback, None))

    query.answer.assert_awaited_once_with()
    gate.handle_approval_callback.assert_not_called()
    query.edit_message_reply_markup.assert_not_awaited()


def test_pairing_does_not_start_nanobot_typing_loop(paired_channel):
    async def verify():
        paired_channel._start_typing("711001")
        await asyncio.sleep(0)
        (paired_channel._settings.data_dir / "telegram-link.json").unlink()
        assert not paired_channel._typing_tasks
        paired_channel._app.bot.send_chat_action.assert_not_awaited()

    asyncio.run(verify())


@pytest.mark.parametrize("disconnect", ["before_send", "during_readiness", "during_retry"])
def test_proactive_send_reports_disconnection(paired_channel, disconnect):
    channel = paired_channel
    link = channel._settings.data_dir / "telegram-link.json"
    send_message = channel._app.bot.send_message
    message = OutboundMessage(channel="telegram", chat_id="711001", content="A scheduled update.")

    async def reject_with_retry(**_kwargs):
        link.unlink()
        raise RetryAfter(0)

    async def verify():
        if disconnect == "before_send":
            link.unlink()
        if disconnect == "during_retry":
            send_message.side_effect = reject_with_retry
        if disconnect == "during_readiness":
            channel._app_ready.clear()
            channel._running = True
        sending = asyncio.create_task(channel.send(message, proactive=True))
        if disconnect == "during_readiness":
            await asyncio.sleep(0)
            assert not sending.done()
            link.unlink()
            channel._app_ready.set()
        with pytest.raises(DeliveryRejectedError, match="disconnected"):
            await sending
        await channel.send(message)
        assert send_message.await_count == int(disconnect == "during_retry")

    asyncio.run(verify())


def test_goal_scheduler_uses_live_allowlist_and_rechecks_at_send(paired_channel, monkeypatch):
    from hearth_nb.quiet_hours import active_gate
    from hearth_nb.reminders import runtime

    channel = paired_channel
    settings = channel._settings
    link = settings.data_dir / "telegram-link.json"
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_QUIET_HOURS_ENABLED", "1")
    start = AsyncMock()
    deliver = AsyncMock()
    monkeypatch.setattr(runtime, "ensure_goal_cron", start)

    async def verify():
        try:
            await runtime.ensure_reminder_delivery(settings, deliver, **telegram._goal_delivery_kwargs(channel))
            send = start.await_args.args[1]
            await send("711001", "Goal check-in")
            channel._app.bot.send_message.assert_awaited_once_with(chat_id=711001, text="Goal check-in")
            with pytest.raises(PermissionError):
                await send("711002", "Legacy-only chat")

            held = active_gate()
            held.store.write("INSERT INTO quiet_held (chat_id, body) VALUES (?, ?)", ("711001", "Held check-in"))
            await held.tick()
            deliver.assert_awaited_once_with("711001", "While quiet hours were on:\n\nHeld check-in")

            channel._app_ready.clear()
            channel._running = True
            sending = asyncio.create_task(send("711001", "Another check-in"))
            await asyncio.sleep(0)
            assert not sending.done()
            link.unlink()
            channel._app_ready.set()
            with pytest.raises(BadRequest, match="disconnected"):
                await sending
            with pytest.raises(PermissionError):
                await send("711001", "Disconnected chat")
            assert channel._app.bot.send_message.await_count == 1
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_quiet_hours_uses_live_pairing_with_goals_off(paired_channel, monkeypatch):
    from hearth_nb.quiet_hours import active_gate
    from hearth_nb.reminders import runtime

    channel = paired_channel
    settings = channel._settings
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_QUIET_HOURS_ENABLED", "1")
    deliver = AsyncMock()

    async def verify():
        try:
            await runtime.ensure_reminder_delivery(settings, deliver, **telegram._goal_delivery_kwargs(channel))
            held = active_gate()
            insert = "INSERT INTO quiet_held (chat_id, body) VALUES (?, ?)"
            held.store.write(insert, ("711001", "Paired update"))
            held.store.write(insert, ("711002", "Legacy update"))
            await held.tick()
            deliver.assert_awaited_once_with("711001", "While quiet hours were on:\n\nPaired update")

            (settings.data_dir / "telegram-link.json").unlink()
            held.store.write(insert, ("711001", "Held after disconnect"))
            deliver.reset_mock()
            await held.tick()
            deliver.assert_not_awaited()
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_scheduled_tasks_admit_only_the_current_pairing(paired_channel, monkeypatch):
    from hearth_nb.reminders import runtime
    from hearth_nb.scheduled_tasks import service
    from hearth_nb.scheduled_tasks.schedule import ParsedJob

    channel = paired_channel
    settings = channel._settings
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_QUIET_HOURS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "1")
    fire = AsyncMock()
    monkeypatch.setattr(service.ScheduledTaskService, "_fire", fire)

    async def verify():
        try:
            await runtime.ensure_reminder_delivery(settings, AsyncMock(), **telegram._goal_delivery_kwargs(channel))
            scheduler = service._ACTIVE
            assert scheduler is not None
            scheduler._clock = lambda: 120
            spec = ParsedJob("* * * * *", "UTC", "every minute", "Check fixture data")
            paired = scheduler._store.add("711001", spec, now_ms=1)
            scheduler._store.add("711002", spec, now_ms=1)
            await scheduler.tick()
            fire.assert_awaited_once_with(paired)

            (settings.data_dir / "telegram-link.json").unlink()
            scheduler._clock = lambda: 180
            fire.reset_mock()
            await scheduler.tick()
            fire.assert_not_awaited()
        finally:
            await runtime.stop_reminder_cron()

    asyncio.run(verify())


def test_scheduled_task_disconnect_while_foreground_pending_does_not_claim(paired_channel, monkeypatch):
    from contextlib import asynccontextmanager

    from hearth_nb.reminders import runtime
    from hearth_nb.scheduled_tasks import service
    from hearth_nb.scheduled_tasks.schedule import ParsedJob

    channel = paired_channel
    settings = channel._settings
    monkeypatch.setenv("HEARTH_NB_GOALS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_QUIET_HOURS_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_SCHEDULED_TASKS_ENABLED", "1")
    fire = AsyncMock()
    monkeypatch.setattr(service.ScheduledTaskService, "_fire", fire)

    entered = asyncio.Event()
    release = asyncio.Event()

    @asynccontextmanager
    async def pending_foreground(data_dir):
        entered.set()
        await release.wait()
        yield False

    monkeypatch.setattr(service, "foreground", pending_foreground)

    async def verify():
        task = None
        try:
            await runtime.ensure_reminder_delivery(settings, AsyncMock(), **telegram._goal_delivery_kwargs(channel))
            scheduler = service._ACTIVE
            assert scheduler is not None
            scheduler._clock = lambda: 120
            spec = ParsedJob("* * * * *", "UTC", "every minute", "Check fixture data")
            paired = scheduler._store.add("711001", spec, now_ms=1)
            claims = []
            original_claim = scheduler._store.claim_slot

            def counting_claim(*args, **kwargs):
                claims.append((args, kwargs))
                return original_claim(*args, **kwargs)

            scheduler._store.claim_slot = counting_claim
            task = asyncio.create_task(scheduler.tick())
            await asyncio.wait_for(entered.wait(), timeout=5)
            assert not task.done()
            assert claims == []
            (settings.data_dir / "telegram-link.json").unlink()
            release.set()
            await asyncio.wait_for(task, timeout=5)
            assert claims == []
            fire.assert_not_awaited()
            stored = scheduler._store.get(paired.id)
            assert stored is not None and stored.last_fired_slot_ms is None
        finally:
            release.set()
            if task is not None and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            await runtime.stop_reminder_cron()

    asyncio.run(verify())
