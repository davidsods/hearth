"""HEA-501 timing and cancellation tests with a single-slot loopback Ollama."""

from __future__ import annotations

import asyncio
import json
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from anyio.abc import SocketStream
from httpcore._backends.anyio import AnyIOStream

from hearth_nb import idle_scheduler
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.idle_scheduler import FLAG, IdleScheduler, foreground
from hearth_nb.idle_scheduler.control import control_intent, control_reply
from hearth_nb.idle_scheduler import power
from hearth_nb.store.db import reset_hearth_db_connection_cache


@pytest.fixture(autouse=True)
def _no_leaked_webui(monkeypatch):
    """An earlier failing test can load these while pytest formats it; the Telegram channel refuses them."""
    for name in ("nanobot.webui", "nanobot.gateway", "nanobot.webui.remote_pairing"):
        monkeypatch.delitem(sys.modules, name, raising=False)


class Clock:
    now = 1000.0

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeOllama:
    """A request holds the fake inference slot until response completion or socket EOF."""

    def __init__(self):
        self.requests = asyncio.Queue()
        self.cancelled = asyncio.Queue()
        self.responses = asyncio.Queue()
        self.bodies = []
        self.slot = asyncio.Lock()
        self.handlers = set()

    async def handle(self, reader, writer):
        handler = asyncio.current_task()
        self.handlers.add(handler)
        try:
            headers = await reader.readuntil(b"\r\n\r\n")
            assert headers.startswith(b"POST /api/generate HTTP/1.1\r\n")
            size = next(
                int(line.split(b":", 1)[1])
                for line in headers.lower().splitlines() if line.startswith(b"content-length:")
            )
            body = json.loads(await reader.readexactly(size))
            async with self.slot:
                prompt = body["prompt"]
                self.bodies.append(body)
                self.requests.put_nowait(prompt)
                response = asyncio.create_task(self.responses.get())
                eof = asyncio.create_task(reader.read(1))
                try:
                    done, _ = await asyncio.wait({response, eof}, return_when=asyncio.FIRST_COMPLETED)
                    if eof in done:
                        self.cancelled.put_nowait(prompt)
                        return
                    payload = json.dumps(response.result()).encode()
                    writer.write(
                        b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nConnection: close\r\n"
                        + f"Content-Length: {len(payload)}\r\n\r\n".encode() + payload
                    )
                    await writer.drain()
                finally:
                    response.cancel()
                    eof.cancel()
                    await asyncio.gather(response, eof, return_exceptions=True)
        finally:
            writer.close()
            await writer.wait_closed()
            self.handlers.discard(handler)

    async def request(self, prompt):
        assert await asyncio.wait_for(self.requests.get(), timeout=2) == prompt

    async def disconnect(self, prompt):
        assert await asyncio.wait_for(self.cancelled.get(), timeout=2) == prompt

    def reply(self, result, *, done=True):
        self.responses.put_nowait({"done": done, "response": result})


@asynccontextmanager
async def fake_ollama(monkeypatch):
    fake = FakeOllama()
    fake.url = "http://127.0.0.1:11434"
    create_client = httpx.AsyncClient

    async def connect_tcp(host, port, **kwargs):
        assert (host, port) == ("127.0.0.1", 11434)
        # Carry real HTTP/1.1 bytes over socketpairs, including kernel EOF on disconnect.
        # This also runs in sandboxes that prohibit binding a TCP listener.
        client, server = socket.socketpair()
        reader, writer = await asyncio.open_connection(sock=server)
        asyncio.create_task(fake.handle(reader, writer))
        return AnyIOStream(await SocketStream.from_socket(client))

    def make_client(**kwargs):
        transport = httpx.AsyncHTTPTransport()
        transport._pool._network_backend.connect_tcp = connect_tcp
        return create_client(transport=transport, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(httpx, "AsyncClient", make_client)
        try:
            yield fake
        finally:
            tasks = fake.handlers.copy()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)


def settings(tmp_path, url="http://127.0.0.1:1"):
    return SimpleNamespace(data_dir=tmp_path, ollama_base_url=f"{url}/v1", ollama_model="test-model")


def checkpoint(lane, job="plan"):
    row = lane.db.execute("SELECT step, results FROM idle_jobs WHERE id=?", (job,)).fetchone()
    return row["step"], json.loads(row["results"])


def test_user_arrival_releases_socket_first_and_resumes_after_followup(tmp_path, monkeypatch):
    from hearth_nb.app import load_settings
    from hearth_nb.channels.telegram import TelegramChannel, build_telegram_channel

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))

    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            clock = Clock()
            lane = IdleScheduler(settings(tmp_path, ollama.url), clock=clock, power=lambda: None)
            monkeypatch.setattr(idle_scheduler, "_ACTIVE", lane)
            try:
                assert lane.submit("plan", ("completed", "interrupt me", "queued step"))
                await lane.tick()
                assert lane.step is None
                clock.advance(119)
                await lane.tick()
                assert lane.step is None
                clock.advance(1)
                await lane.tick()
                await ollama.request("completed")
                ollama.reply("first result")
                await lane.step
                assert checkpoint(lane) == (1, ["first result"])
                await lane.tick()
                await ollama.request("interrupt me")

                # Production PTB ingress must cancel before entering nanobot's ordered buffer.
                config = replace(load_settings(), telegram_allowed_chat_ids=(11,), telegram_allow_unrestricted=False)
                channel = build_telegram_channel(config, "12345:synthetic")
                buffered = AsyncMock()
                monkeypatch.setattr(TelegramChannel, "_on_message", buffered)
                user = SimpleNamespace(id=11)
                message = SimpleNamespace(chat_id=11, text="a follow-up", chat=SimpleNamespace(id=11))
                update = SimpleNamespace(message=message, effective_user=user)
                await channel._on_message(
                    SimpleNamespace(message=SimpleNamespace(chat_id=999), effective_user=user), None
                )
                assert lane.running
                buffered.reset_mock()

                async def foreground_inference(*args):
                    assert not lane.running
                    await ollama.disconnect("interrupt me")
                    async with httpx.AsyncClient(trust_env=False) as client:
                        task = asyncio.create_task(client.post(lane.url, json={"prompt": "foreground"}))
                        await ollama.request("foreground")
                        clock.advance(180)
                        await lane.tick()
                        ollama.reply("foreground reply")
                        assert (await task).json()["response"] == "foreground reply"

                buffered.side_effect = foreground_inference
                await channel._on_message(update, None)
                buffered.assert_awaited_once()
                assert checkpoint(lane) == (1, ["first result"])
                clock.advance(119)
                async with foreground(tmp_path):
                    await lane.tick()
                clock.advance(119)
                await lane.tick()
                assert not lane.running
                clock.advance(1)
                await lane.tick()
                await ollama.request("interrupt me")
                ollama.reply("second result")
                await lane.step
                await lane.tick()
                await ollama.request("queued step")
                ollama.reply("third result")
                await lane.step
                assert checkpoint(lane) == (3, ["first result", "second result", "third result"])
                assert [body["prompt"] for body in ollama.bodies] == [
                    "completed", "interrupt me", "foreground", "interrupt me", "queued step",
                ]
                for body in ollama.bodies:
                    if body["prompt"] != "foreground":
                        assert body["stream"] is False and body["options"]["num_predict"] == 128
                        assert "tools" not in body and "messages" not in body
            finally:
                lane.db.close()

    asyncio.run(scenario())


def test_telegram_stop_preempts_background_before_ordered_queue(tmp_path, monkeypatch):
    from hearth_nb.channels.telegram import build_telegram_channel, load_settings

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    config = replace(load_settings(), telegram_allowed_chat_ids=(11,), telegram_allow_unrestricted=False)
    channel = build_telegram_channel(config, "12345:synthetic")
    update = SimpleNamespace(message=SimpleNamespace(chat_id=11, text="/stop"), effective_user=SimpleNamespace(id=11))

    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            lane = IdleScheduler(config, cooldown=0, power=lambda: None)
            monkeypatch.setattr(idle_scheduler, "_ACTIVE", lane)
            try:
                assert lane.submit("plan", ("interrupt me",))
                await lane.tick()
                await ollama.request("interrupt me")
                step = lane.step
                assert lane.running

                def enqueue(**kwargs):
                    assert step.cancelled()

                queued = Mock(side_effect=enqueue)
                monkeypatch.setattr(channel, "_running", True)
                monkeypatch.setattr(channel, "_enqueue_ordered_update", queued)
                await channel._forward_command(update, None)

                queued.assert_called_once_with(kind="command", update=update)
                await ollama.disconnect("interrupt me")
                assert checkpoint(lane) == (0, [])
            finally:
                if pending := lane.interrupt():
                    await asyncio.gather(pending, return_exceptions=True)
                lane.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("run_fails", [False, True])
def test_scheduled_delivery_restarts_idle_cooldown(tmp_path, monkeypatch, run_fails):
    from nanobot.providers.base import LLMResponse

    from hearth_nb.app import HearthOllamaProvider, load_settings
    from hearth_nb.channels.telegram_approvals import approval_gate_for
    from hearth_nb.scheduled_tasks.access import open_store
    from hearth_nb.scheduled_tasks.runner import run_scheduled_request
    from hearth_nb.scheduled_tasks.schedule import ParsedJob
    from hearth_nb.scheduled_tasks.service import ScheduledTaskService

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)

    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", f"{ollama.url}/v1")
            config = load_settings()
            clock = Clock()
            lane = IdleScheduler(config, clock=clock, power=lambda: None)
            monkeypatch.setattr(idle_scheduler, "_ACTIVE", lane)
            try:
                lane.submit("plan", ("one",))
                open_store(tmp_path).add(
                    "11", ParsedJob("* * * * *", "UTC", "Every minute", "Please give me a check-in."),
                    now_ms=int(clock() * 1000),
                )
                clock.advance(lane.cooldown)
                await lane.tick()
                await ollama.request("one")

                async def reply(*args, **kwargs):
                    await ollama.disconnect("one")
                    await lane.tick()
                    assert not lane.running
                    assert checkpoint(lane) == (0, [])
                    return LLMResponse(content="Here is your scheduled check-in.", finish_reason="stop")

                monkeypatch.setattr(HearthOllamaProvider, "chat", reply)
                monkeypatch.setattr(HearthOllamaProvider, "chat_stream", reply)

                async def runner(job):
                    result = await run_scheduled_request(
                        job, settings=config, tool_pool=[], approval_gate=approval_gate_for(config),
                    )
                    if run_fails:
                        raise RuntimeError("scheduled run failed")
                    return result

                delivered = []

                async def deliver(chat_id, body):
                    clock.advance(lane.cooldown)
                    await lane.tick()
                    assert not lane.running
                    delivered.append(body)

                service = ScheduledTaskService(tmp_path, runner=runner, deliver=deliver, clock=clock)
                await service.tick()
                (body,) = delivered
                assert ("couldn't run" if run_fails else "scheduled check-in") in body
                await lane.tick()
                assert not lane.running
                clock.advance(lane.cooldown - 1)
                await lane.tick()
                assert not lane.running
                clock.advance(1)
                await lane.tick()
                await ollama.request("one")
                ollama.reply("complete")
                await lane.step
                assert checkpoint(lane) == (1, ["complete"])
            finally:
                lane.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize("legacy", [False, True])
def test_pending_confirmation_and_queued_foreground_hold_lane(tmp_path, monkeypatch, legacy):
    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            clock = Clock()
            lane = IdleScheduler(settings(tmp_path, ollama.url), clock=clock, power=lambda: None)
            try:
                lane.submit("plan", ("one",))
                if legacy:
                    lane.db.execute("INSERT INTO pending_approvals VALUES ('other-chat', 'skill_enable', '{}', '')")
                else:
                    ApprovalsStore.open(data_dir=tmp_path).insert_pending(
                        tool="skill_enable", args={}, description="Enable skill",
                        impact="update", chat_id="other-chat", user_id="other-user",
                    )
                lane.db.commit()
                clock.advance(240)
                await lane.tick()
                assert lane.step is None
                if legacy:
                    lane.db.execute("DELETE FROM pending_approvals")
                else:
                    lane.db.execute("UPDATE approvals SET expires_at='2000-01-01T00:00:00+00:00'")
                lane.db.commit()
                await lane.tick()
                assert lane.step is None
                clock.advance(120)
                lane.queued = lambda: True
                await lane.tick()
                assert lane.step is None
                lane.queued = lambda: False
                await lane.tick()
                await ollama.request("one")
                ollama.reply("complete")
                await lane.step
            finally:
                lane.db.close()

    asyncio.run(scenario())


def test_atomic_checkpoint_invalid_response_commit_failure_and_restart(tmp_path, monkeypatch):
    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            config = settings(tmp_path, ollama.url)
            lane = IdleScheduler(config, cooldown=0, power=lambda: None)
            monkeypatch.setattr(idle_scheduler, "_ACTIVE", lane)
            lane.submit("plan", ("one", "two"))
            await lane.tick()
            await ollama.request("one")
            ollama.reply("partial", done=False)
            await lane.step
            assert checkpoint(lane) == (0, [])
            lane.db.execute("""
                CREATE TRIGGER cannot_checkpoint BEFORE UPDATE ON idle_jobs
                BEGIN SELECT RAISE(ABORT, 'checkpoint blocked'); END;
            """)
            await lane.tick()
            await ollama.request("one")
            ollama.reply("commit should fail")
            await lane.step
            assert checkpoint(lane) == (0, [])
            lane.db.execute("DROP TRIGGER cannot_checkpoint")
            await lane.tick()
            await ollama.request("one")
            ollama.reply("persist this")
            await lane.step
            assert await control_reply(tmp_path, "pause") == (
                "Background thinking is paused until you ask me to resume it."
            )
            lane.db.close()
            reset_hearth_db_connection_cache()
            lane = IdleScheduler(config, cooldown=0, power=lambda: None)
            monkeypatch.setattr(idle_scheduler, "_ACTIVE", lane)
            try:
                assert not lane.submit("plan", ("different plan",))
                assert checkpoint(lane) == (1, ["persist this"])
                await lane.tick()
                assert lane.step is None
                assert "waiting" in await control_reply(tmp_path, "resume")
                await lane.tick()
                await ollama.request("two")
                ollama.reply("second")
                await lane.step
                assert checkpoint(lane) == (2, ["persist this", "second"])
            finally:
                lane.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("source", "low", "thermal", "reason"),
    [
        ("Battery Power", 0, 0, "battery power"),
        ("AC Power", 1, 0, "Low Power Mode"),
        ("AC Power", 0, 2, "too hot"),
        ("AC Power", 0, 3, "too hot"),
        ("Unrecognized", 0, 0, "unavailable"),
    ],
)
def test_power_blocks_and_disconnects_then_resumes(tmp_path, monkeypatch, source, low, thermal, reason):
    state = ["AC Power", 0, 0]
    monkeypatch.setattr(
        power.subprocess, "check_output", lambda *a, **kw: f"Now drawing from '{state[0]}'\n"
    )
    monkeypatch.setattr(
        power, "_process_info", lambda: (None, lambda *_: state[1], None, lambda *_: state[2], None)
    )

    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            lane = IdleScheduler(settings(tmp_path, ollama.url), cooldown=0)
            monkeypatch.setattr(idle_scheduler, "_ACTIVE", lane)
            try:
                lane.submit("plan", ("one",))
                await lane.tick()
                await ollama.request("one")
                assert "was working" in await control_reply(tmp_path, "status")
                state[:] = [source, low, thermal]
                ollama.reply("arrived before the power poll")
                await lane.step
                assert checkpoint(lane) == (0, [])
                state[:] = ["AC Power", 0, 0]
                await lane.tick()
                await ollama.request("one")
                state[:] = [source, low, thermal]
                await lane.tick()
                await ollama.disconnect("one")
                assert reason in await control_reply(tmp_path, "status")
                assert checkpoint(lane) == (0, [])
                await lane.tick()
                assert not lane.running
                state[:] = ["AC Power", 0, 0]
                await lane.tick()
                await ollama.request("one")
                ollama.reply("commit")
                await lane.step
                assert checkpoint(lane) == (1, ["commit"])
            finally:
                lane.db.close()

    asyncio.run(scenario())


def test_checkpoint_rechecks_queue_after_awaiting_power(tmp_path, monkeypatch):
    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            lane = IdleScheduler(settings(tmp_path, ollama.url), cooldown=0, power=lambda: None)
            try:
                lane.submit("plan", ("one",))
                await lane.tick()
                await ollama.request("one")

                async def power_while_message_queues(probe):
                    await asyncio.sleep(0)
                    lane.queued = lambda: True
                    return probe()

                with monkeypatch.context() as patch:
                    patch.setattr(asyncio, "to_thread", power_while_message_queues)
                    ollama.reply("foreground work arrived during the power check")
                    await lane.step

                assert checkpoint(lane) == (0, [])
                assert not lane.eligible()
            finally:
                lane.db.close()

    asyncio.run(scenario())


def test_flag_off_service_and_controls_do_not_create_db(tmp_path, monkeypatch):
    monkeypatch.delenv(FLAG, raising=False)
    assert control_intent("pause background thinking") is None

    async def scenario():
        async with idle_scheduler.serve(settings(tmp_path)) as lane:
            assert lane is None
            assert not (tmp_path / "nb" / "hearth.db").exists()

    asyncio.run(scenario())



def test_telegram_bot_registers_and_resumes_startup_job(tmp_path, monkeypatch):
    from hearth_nb.channels import telegram
    from hearth_nb.skills import routines
    from hearth_nb.store import backup

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_NB_IDLE_BACKGROUND_COOLDOWN_SECONDS", "0")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(
        idle_scheduler, "IdleScheduler", lambda config, **kwargs: IdleScheduler(config, power=lambda: None, **kwargs)
    )
    monkeypatch.setattr(telegram, "_resolve_telegram_token", lambda: "12345:synthetic")
    monkeypatch.setattr(telegram, "install_log_redaction", Mock())
    monkeypatch.setattr(telegram, "nb_browser_actions_enabled", lambda: False)
    monkeypatch.setattr(telegram, "ensure_reminder_delivery", AsyncMock())
    monkeypatch.setattr(telegram, "get_briefing_service", lambda *args, **kwargs: None)
    monkeypatch.setattr(telegram, "stop_briefing_cron", AsyncMock())
    monkeypatch.setattr(telegram, "stop_reminder_cron", AsyncMock())
    monkeypatch.setattr(backup, "nb_backup_enabled", lambda: False)
    monkeypatch.setattr(routines, "start_routine_cron", AsyncMock())
    monkeypatch.setattr(routines, "stop_routine_cron", AsyncMock())

    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", f"{ollama.url}/v1")
            monkeypatch.setattr(asyncio.get_running_loop(), "add_signal_handler", Mock())
            config = replace(telegram.load_settings(), telegram_allowed_chat_ids=(11,))
            channel = telegram.build_telegram_channel(config, "12345:synthetic")
            monkeypatch.setattr(telegram, "load_settings", lambda: config)
            monkeypatch.setattr(telegram, "build_telegram_channel", lambda *_: channel)
            send = AsyncMock()
            monkeypatch.setattr(channel, "send", send)
            monkeypatch.setattr(channel, "stop", AsyncMock())
            prompt = "Reply with the single word READY."
            job = "scheduler-readiness-v1"

            async def stop_during_inference():
                await ollama.request(prompt)
                assert checkpoint(idle_scheduler.active_scheduler(tmp_path), job) == (0, [])

            monkeypatch.setattr(channel, "start", stop_during_inference)
            await telegram.run_telegram_bot()
            await ollama.disconnect(prompt)
            assert idle_scheduler.active_scheduler(tmp_path) is None

            async def finish_after_restart():
                await ollama.request(prompt)
                lane = idle_scheduler.active_scheduler(tmp_path)
                assert checkpoint(lane, job) == (0, [])
                ollama.reply("READY")
                await lane.step
                assert checkpoint(lane, job) == (1, ["READY"])

            monkeypatch.setattr(channel, "start", finish_after_restart)
            await telegram.run_telegram_bot()

            async def check_completed_job():
                lane = idle_scheduler.active_scheduler(tmp_path)
                # Let the worker try registration and tick before checking the database.
                await asyncio.sleep(0)
                assert checkpoint(lane, job) == (1, ["READY"])
                assert lane.db.execute("SELECT count(*) FROM idle_jobs").fetchone()[0] == 1
                assert lane.step is None

            monkeypatch.setattr(channel, "start", check_completed_job)
            await telegram.run_telegram_bot()
            send.assert_not_awaited()
            assert len(ollama.bodies) == 2

    asyncio.run(scenario())


def test_only_owner_in_private_chat_can_change_background_pause(tmp_path, monkeypatch):
    from hearth_nb.channels.telegram import accept_telegram_update, build_telegram_channel, load_settings

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    config = replace(load_settings(), telegram_allowed_chat_ids=(11, -22, 33), telegram_allow_unrestricted=False)
    channel = build_telegram_channel(config, "12345:synthetic")
    send = AsyncMock()
    monkeypatch.setattr(channel, "send", send)

    async def send_control(text, *, chat_id, chat_type, user_id, is_bot=False):
        chat = SimpleNamespace(id=chat_id, type=chat_type)
        user = SimpleNamespace(id=user_id, is_bot=is_bot)
        message = SimpleNamespace(chat=chat, chat_id=chat_id, text=text, from_user=user)
        await accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=user))
        return send.await_args.args[0].content

    async def scenario():
        owner = dict(chat_id=11, chat_type="private", user_id=11)
        for command, expected in (("pause", "waiting"), ("resume", "paused until")):
            for sender in (
                dict(chat_id=-22, chat_type="supergroup", user_id=33),
                dict(chat_id=-22, chat_type="supergroup", user_id=11),
                dict(chat_id=33, chat_type="private", user_id=33),
                dict(chat_id=11, chat_type="private", user_id=33),
                dict(owner, is_bot=True),
            ):
                reply = await send_control(f"{command} background thinking", **sender)
                assert "Only the bot owner" in reply
                assert expected in await send_control("Is Hearth working in the background?", **owner)
            reply = await send_control(f"{command} background thinking", **owner)
            assert ("paused until" if command == "pause" else "waiting") in reply

    asyncio.run(scenario())


@pytest.mark.parametrize("has_settings", [False, True])
def test_partial_channel_passes_background_control_text_through(monkeypatch, has_settings):
    from hearth_nb.channels.telegram import HearthTelegramChannel, accept_telegram_update

    monkeypatch.setenv(FLAG, "1")
    channel = object.__new__(HearthTelegramChannel)
    if has_settings:
        channel._settings = SimpleNamespace()
    channel._configured_allowed = (11,)
    channel._unrestricted = False
    channel._running = False
    channel._handle_message = AsyncMock()
    chat = SimpleNamespace(id=11, type="private")
    user = SimpleNamespace(id=11, is_bot=False)
    message = SimpleNamespace(chat=chat, chat_id=chat.id, text="pause background thinking")

    asyncio.run(accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=user)))

    channel._handle_message.assert_awaited_once()
    assert channel._handle_message.await_args.kwargs["content"] == message.text


def test_pause_waits_for_earlier_queued_telegram_update(tmp_path, monkeypatch):
    from hearth_nb.channels.telegram import accept_telegram_update, build_telegram_channel, load_settings

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    config = replace(load_settings(), telegram_allowed_chat_ids=(11,), telegram_allow_unrestricted=False)
    channel = build_telegram_channel(config, "12345:synthetic")
    messages_before_reply = []

    async def record_earlier_message(_reply):
        messages_before_reply.append(channel.bus.inbound.get_nowait().content)

    send = AsyncMock(side_effect=record_earlier_message)
    monkeypatch.setattr(channel, "send", send)
    chat = SimpleNamespace(id=11, type="private")
    user = SimpleNamespace(id=11, is_bot=False)

    def update(message_id, text):
        message = SimpleNamespace(chat=chat, chat_id=chat.id, message_id=message_id, text=text)
        return SimpleNamespace(message=message, effective_user=user)

    async def scenario():
        channel._running = True
        try:
            earlier = update(1, "An earlier message")
            await accept_telegram_update(channel, earlier)
            worker = channel._inbound_workers["telegram:11"]
            await accept_telegram_update(channel, update(2, "pause background thinking"))
            send.assert_not_awaited()
            assert "waiting" in await control_reply(tmp_path, "status")
            await asyncio.wait_for(worker, timeout=2)
            assert messages_before_reply == [earlier.message.text]
            send.assert_awaited_once()
            assert "paused until" in send.await_args.args[0].content
        finally:
            await channel.stop()

    asyncio.run(scenario())


@pytest.mark.parametrize("text", ["Is Hearth working in the background?", "pause background thinking"])
def test_telegram_background_control_reply_preserves_forum_topic(tmp_path, monkeypatch, text):
    from hearth_nb.channels.telegram import accept_telegram_update, build_telegram_channel, load_settings
    from hearth_nb.documents.draft import DOCUMENT_FLAG

    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.delenv(DOCUMENT_FLAG, raising=False)
    config = replace(load_settings(), telegram_allowed_chat_ids=(11, -22), telegram_allow_unrestricted=False)
    channel = build_telegram_channel(config, "12345:synthetic")
    send = AsyncMock()
    monkeypatch.setattr(channel, "send", send)
    chat = SimpleNamespace(id=-22, type="supergroup", is_forum=True)
    user = SimpleNamespace(id=11, is_bot=False)
    message = SimpleNamespace(chat=chat, chat_id=chat.id, message_thread_id=42, text=text)

    asyncio.run(accept_telegram_update(channel, SimpleNamespace(message=message, effective_user=user)))

    send.assert_awaited_once()
    assert send.await_args.args[0].metadata["message_thread_id"] == 42


def test_secrets_redacted_before_job_admission_and_checkpoint(tmp_path, monkeypatch):
    from hearth_nb.secret_redaction import register_exact_secret

    prompt_secret = "synthetic-admission-secret"
    result_secret = "synthetic-checkpoint-secret"
    register_exact_secret(prompt_secret)
    register_exact_secret(result_secret)

    async def scenario():
        async with fake_ollama(monkeypatch) as ollama:
            lane = IdleScheduler(settings(tmp_path, ollama.url), cooldown=0, power=lambda: None)
            try:
                assert lane.submit("plan", (f"Input {prompt_secret}",))
                await lane.tick()
                await ollama.request("Input <REDACTED>")
                # Redact before truncating even when a secret crosses the 4096-character boundary.
                prefix = "a" * (4096 - len("<REDACTED>"))
                ollama.reply(f"{prefix}{result_secret}")
                await lane.step
                row = lane.db.execute("SELECT * FROM idle_jobs WHERE id='plan'").fetchone()
                assert "synthetic-" not in row["prompts"] + row["results"]
                assert json.loads(row["prompts"]) == ["Input <REDACTED>"]
                assert checkpoint(lane) == (1, [prefix + "<REDACTED>"])
            finally:
                lane.db.close()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    ("utterance", "intent"),
    [
        ("pause background thinking", "pause"),
        ("Please stop working in the background.", "pause"),
        ("Could you resume background thinking, please?", "resume"),
        ("Is Hearth working in the background?", "status"),
        ("Don't stop working in the background", None),
        ("Is background radiation harmful?", None),
        ("Pause background thinking\nWhat is the forecast?", None),
    ],
)
def test_control_intents(monkeypatch, utterance, intent):
    monkeypatch.setenv(FLAG, "1")
    assert control_intent(utterance) == intent


def test_job_admission_is_bounded(tmp_path):
    lane = IdleScheduler(settings(tmp_path))
    try:
        assert lane.submit("redaction-expands", ("a@b.test " * 444,))
        row = lane.db.execute("SELECT prompts FROM idle_jobs WHERE id='redaction-expands'").fetchone()
        assert len(json.loads(row["prompts"])[0]) == 4000
        for i in range(31):
            assert lane.submit(f"job-{i}", ("prompt",))
        assert not lane.submit("overflow", ("prompt",))
        with pytest.raises(ValueError, match="Invalid background job"):
            lane.submit("too many steps", ("prompt",) * 9)
    finally:
        lane.db.close()
