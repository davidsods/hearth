"""Hermetic tests for HEA-108 Telegram turn progress (fake bot)."""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from hearth_nb.app import HearthSettings, chat
from hearth_nb.channels import telegram as tg_mod
from hearth_nb.channels import telegram_progress as progress_mod
from hearth_nb.channels.telegram import deliver_turn
from hearth_nb.channels.telegram_progress import (
    HEARTH_NB_PROGRESS_ENABLED_ENV,
    TelegramTurnProgress,
    bind_telegram_turn_progress,
    nb_telegram_progress_enabled,
    notify_telegram_tool_start,
    reset_telegram_turn_progress,
    safe_tool_status_line,
)
from nanobot.bus.events import InboundMessage
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer


class _FakeSent:
    def __init__(self, message_id: int) -> None:
        self.message_id = message_id


class FakeTelegramBot:
    def __init__(self, *, fail_chat_action: bool = False, fail_status: bool = False) -> None:
        self.fail_chat_action = fail_chat_action
        self.fail_status = fail_status
        self.chat_actions: list[tuple[int, str]] = []
        self.messages: list[tuple[int, str]] = []
        self.edits: list[tuple[int, int, str]] = []
        self.deletes: list[tuple[int, int]] = []
        self.status_attempted = asyncio.Event()
        self._next_id = 1

    async def send_chat_action(self, *, chat_id: int, action: str) -> None:
        if self.fail_chat_action:
            raise RuntimeError("chat action down")
        self.chat_actions.append((chat_id, action))

    async def send_message(self, *, chat_id: int, text: str, **kwargs: object) -> _FakeSent:
        del kwargs
        self.status_attempted.set()
        if self.fail_status:
            raise RuntimeError("status send down")
        mid = self._next_id
        self._next_id += 1
        self.messages.append((chat_id, text))
        return _FakeSent(mid)

    async def edit_message_text(
        self, *, text: str, chat_id: int, message_id: int, **kwargs: object
    ) -> None:
        del kwargs
        if self.fail_status:
            raise RuntimeError("status edit down")
        self.edits.append((chat_id, message_id, text))

    async def delete_message(self, *, chat_id: int, message_id: int) -> None:
        self.deletes.append((chat_id, message_id))


@dataclass
class _FakeChannel:
    bot: FakeTelegramBot
    _app: object = field(default=None, repr=False)

    def __post_init__(self) -> None:
        if self._app is None:
            self._app = _Obj(bot=self.bot)


class _Obj:
    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)


def test_flag_off_is_noop(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(HEARTH_NB_PROGRESS_ENABLED_ENV, raising=False)
    assert nb_telegram_progress_enabled() is False


def test_deliver_turn_with_flag_off_never_starts_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.delenv(HEARTH_NB_PROGRESS_ENABLED_ENV, raising=False)
    created: list[str] = []

    class _SpyProgress(TelegramTurnProgress):
        def __init__(self, *args: object, **kwargs: object) -> None:
            created.append("yes")
            super().__init__(*args, **kwargs)  # type: ignore[misc]

    monkeypatch.setattr(tg_mod, "TelegramTurnProgress", _SpyProgress)
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "ok"}]))
    server.start()
    try:
        settings = HearthSettings(
            ollama_base_url=server.base_url,
            ollama_model="llama3.2",
            ollama_num_ctx=4096,
            ollama_api_key="ollama",
            ollama_keep_alive="30m",
            ollama_preload_on_startup=False,
            ollama_reasoning_effort=None,
            data_dir=tmp_path / "data",
            intent_router_mode="deterministic",
        )
        channel = _FakeChannel(bot=FakeTelegramBot())
        sent: list[str] = []

        async def _send(message: object) -> None:
            sent.append(str(getattr(message, "content", "")))

        channel.send = _send  # type: ignore[attr-defined, method-assign]
        asyncio.run(
            deliver_turn(
                channel,  # type: ignore[arg-type]
                settings,
                "token",
                InboundMessage(
                    channel="telegram",
                    sender_id="1",
                    chat_id="1",
                    content="What is the capital of France?",
                ),
            )
        )
    finally:
        server.stop()
    assert created == []
    assert sent == ["ok"]


def test_safe_status_never_reflects_args_or_urls() -> None:
    assert "http" not in safe_tool_status_line("research_web_page")
    assert "query" not in safe_tool_status_line("search_web")
    assert safe_tool_status_line("search_web") == "Searching the web..."
    assert safe_tool_status_line("mcp_linear_search") == "Using an integration..."


@pytest.mark.parametrize("send_enabled", [False, True], ids=["legacy", "hea53"])
def test_hea108_outbound_progress_and_denial(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, send_enabled: bool
) -> None:
    from nanobot.providers.base import LLMResponse, ToolCallRequest

    from hearth_nb import tracing
    from hearth_nb.app import HearthOllamaProvider, load_settings
    from hearth_nb.send.backend import recording_backend
    from hearth_nb.send.trace_match import (
        SEND_TRACE_MATCH_EVENT,
        SEND_TRACE_USER_MESSAGE,
        send_trace_match,
    )

    for name, value in {
        "HOME": str(tmp_path / "home"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_OLLAMA_MODEL": "llama3.2",
        "HEARTH_OLLAMA_NUM_CTX": "16384",
        "HEARTH_INTENT_ROUTER": "deterministic",
        "HEARTH_TRACING": "1",
        HEARTH_NB_PROGRESS_ENABLED_ENV: "1",
        "HEARTH_NB_GATED_SEND_ENABLED": "1",
        "HEARTH_NB_SEND_ENABLED": "1" if send_enabled else "0",
        "HEARTH_NB_SEND_BACKEND": "recording",
    }.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr("nanobot.utils.token_encoding.warmup_token_encoding", lambda: None)
    monkeypatch.setattr(progress_mod, "STATUS_DELAY_SECONDS", 0)
    settings = load_settings()
    bot = FakeTelegramBot()
    channel = _FakeChannel(bot=bot)
    send_reply = AsyncMock()
    channel.send = send_reply  # type: ignore[attr-defined]
    backend = recording_backend()
    backend.reset()

    body = "hello from me"
    prompt = f"Please send a message to Bob saying {body}"
    args = {"recipient": "Bob", "body": body}
    if send_enabled:
        args = {"recipient": "Bob", "channel": "telegram_contact", "text": body}
    tool_response = LLMResponse(
        content=None,
        finish_reason="tool_calls",
        tool_calls=[ToolCallRequest(id="draft", name="send_outbound_message", arguments=args)],
    )
    responses = iter([tool_response])

    async def model_chat(self: object, **kwargs: object) -> LLMResponse:
        response = next(responses, None)
        if response is not None:
            return response
        await asyncio.wait_for(bot.status_attempted.wait(), timeout=1)
        return LLMResponse(content="Please approve the message.", finish_reason="stop")

    monkeypatch.setattr(HearthOllamaProvider, "chat_stream_with_retry", model_chat)

    async def run_turns() -> None:
        for message in (prompt, "no"):
            await deliver_turn(
                channel,  # type: ignore[arg-type]
                settings,
                "",
                InboundMessage(channel="telegram", sender_id="42", chat_id="42", content=message),
            )

    asyncio.run(run_turns())
    replies = [call.args[0].content for call in send_reply.await_args_list]
    assert bot.messages == [(42, "Preparing a message...")]
    assert bot.deletes == [(42, 1)]
    assert len(replies) == 2
    assert re.search(r"approv|yes", replies[0], re.I)
    assert re.search(r"cancelled|did not run|not run", replies[1], re.I)
    assert not backend.attempts

    runtime = tracing.get_tracing(settings)
    assert runtime is not None
    turns = runtime.store.recent_turns()
    assert len(turns) == 1
    turn = runtime.store.full_trace(turns[0]["trace_id"])
    assert turn is not None
    assert turn["tools_invoked"] == ["send_outbound_message"]
    assert turn["user_message"] == SEND_TRACE_USER_MESSAGE
    assert body not in json.dumps(turn)
    digest = send_trace_match(runtime.db_path, turn["trace_id"], prompt)
    assert digest is not None
    matches = [
        event["attrs"] for event in turn["events"] if event["name"] == SEND_TRACE_MATCH_EVENT
    ]
    assert matches == [{"digest": digest}]


@pytest.mark.parametrize("slow", [False, True], ids=["fast", "slow"])
def test_hea226_tool_turn_progress(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, slow: bool
) -> None:
    monkeypatch.setenv(HEARTH_NB_PROGRESS_ENABLED_ENV, "1")
    monkeypatch.setattr(progress_mod, "STATUS_DELAY_SECONDS", 0.01, raising=False)
    settings = HearthSettings(
        ollama_base_url="",
        ollama_model="",
        ollama_num_ctx=4096,
        ollama_api_key="",
        ollama_keep_alive="30m",
        ollama_preload_on_startup=False,
        ollama_reasoning_effort=None,
        data_dir=tmp_path / "data",
    )
    bot = FakeTelegramBot()
    channel = _FakeChannel(bot=bot)
    replies: list[str] = []
    messages_at_tool_start: list[tuple[int, str]] = []
    messages_before_reply: list[tuple[int, str]] = []
    deletes_before_reply: list[tuple[int, int]] = []
    deletes_at_reply: list[tuple[int, int]] = []

    async def fake_chat(*args: object, **kwargs: object) -> str:
        await notify_telegram_tool_start("read_file")
        messages_at_tool_start.extend(bot.messages)
        if slow:
            await asyncio.wait_for(bot.status_attempted.wait(), timeout=1)
            messages_before_reply.extend(bot.messages)
            deletes_before_reply.extend(bot.deletes)
        return "Done"

    async def send_reply(message: object) -> None:
        deletes_at_reply.extend(bot.deletes)
        replies.append(str(getattr(message, "content", "")))

    async def ignore_reminder_delivery(*args: object) -> None:
        pass

    monkeypatch.setattr(tg_mod, "chat", fake_chat)
    monkeypatch.setattr(tg_mod, "ensure_reminder_delivery", ignore_reminder_delivery)
    channel.send = send_reply  # type: ignore[attr-defined, method-assign]

    async def run_turn() -> None:
        await deliver_turn(
            channel,  # type: ignore[arg-type]
            settings,
            "",
            InboundMessage(channel="telegram", sender_id="42", chat_id="42", content="Read a file"),
        )
        if not slow:
            # Give an uncancelled timer a chance to fire after the reply.
            await asyncio.sleep(0.03)

    asyncio.run(run_turn())
    expected_messages = [(42, "Working...")] if slow else []
    assert messages_at_tool_start == []
    assert messages_before_reply == expected_messages
    assert deletes_before_reply == []
    assert deletes_at_reply == ([(42, 1)] if slow else [])
    assert replies == ["Done"]
    assert bot.messages == expected_messages


def test_typing_stops_after_finish() -> None:
    bot = FakeTelegramBot()
    channel = _FakeChannel(bot=bot)
    progress = TelegramTurnProgress(channel, "42", typing_refresh_seconds=0.05)

    async def _run() -> None:
        await progress.start()
        await asyncio.sleep(0.12)
        await progress.finish()
        await asyncio.sleep(0.12)

    async def _after_finish() -> int:
        await _run()
        await asyncio.sleep(0.12)
        return len(bot.chat_actions)

    count_after_finish = asyncio.run(_after_finish())
    assert bot.chat_actions
    assert bot.chat_actions[0] == (42, "typing")
    assert count_after_finish >= 1


def test_status_line_send_edit_and_cleanup(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_mod, "STATUS_DELAY_SECONDS", 0)
    bot = FakeTelegramBot()
    channel = _FakeChannel(bot=bot)
    progress = TelegramTurnProgress(channel, "7")

    async def _run() -> None:
        await progress.start()
        await progress.on_tool_start("search_web")
        await asyncio.wait_for(bot.status_attempted.wait(), timeout=1)
        await progress.on_tool_start("list_preferences")
        await progress.finish()

    asyncio.run(_run())
    assert bot.messages == [(7, "Searching the web...")]
    assert bot.edits == [(7, 1, "Looking up preferences...")]
    assert bot.deletes == [(7, 1)]


def test_finish_deletes_status_when_send_is_in_flight(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_mod, "STATUS_DELAY_SECONDS", 0)

    async def run_turn() -> None:
        sending = asyncio.Event()
        allow_send_to_finish = asyncio.Event()

        class SlowBot(FakeTelegramBot):
            async def send_message(self, *, chat_id: int, text: str, **kwargs: object) -> _FakeSent:
                sending.set()
                await allow_send_to_finish.wait()
                return await super().send_message(chat_id=chat_id, text=text, **kwargs)

        bot = SlowBot()
        progress = TelegramTurnProgress(_FakeChannel(bot=bot), "17")
        await progress.start()
        await progress.on_tool_start("read_file")
        await asyncio.wait_for(sending.wait(), timeout=1)
        finishing = asyncio.create_task(progress.finish())
        await asyncio.sleep(0)
        assert not finishing.done()

        allow_send_to_finish.set()
        await asyncio.wait_for(finishing, timeout=1)
        assert bot.messages == [(17, "Working...")]
        assert bot.deletes == [(17, 1)]

    asyncio.run(run_turn())


def test_errors_swallowed_and_turn_can_finish(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_mod, "STATUS_DELAY_SECONDS", 0)
    bot = FakeTelegramBot(fail_chat_action=True, fail_status=True)
    channel = _FakeChannel(bot=bot)
    progress = TelegramTurnProgress(channel, "9")

    async def _run() -> None:
        await progress.start()
        await progress.on_tool_start("search_web")
        await asyncio.wait_for(bot.status_attempted.wait(), timeout=1)
        await progress.finish()

    asyncio.run(_run())
    assert bot.chat_actions == []
    assert bot.messages == []
    assert bot.deletes == []


def test_notify_tool_start_maps_tool_name_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(progress_mod, "STATUS_DELAY_SECONDS", 0)
    bot = FakeTelegramBot()
    channel = _FakeChannel(bot=bot)
    progress = TelegramTurnProgress(channel, "3")

    async def _run() -> None:
        await progress.start()
        token = bind_telegram_turn_progress(progress)
        try:
            await notify_telegram_tool_start("search_web")
            await asyncio.wait_for(bot.status_attempted.wait(), timeout=1)
        finally:
            reset_telegram_turn_progress(token)
        await progress.finish()

    asyncio.run(_run())
    assert bot.messages == [(3, "Searching the web...")]
    blob = str(bot.messages)
    assert "secret" not in blob
    assert "evil" not in blob


def _canonical_provider_request(body: dict[str, object]) -> str:
    return json.dumps(
        {
            "messages": body.get("messages"),
            "tools": body.get("tools"),
            "model": body.get("model"),
            "temperature": body.get("temperature"),
            "tool_choice": body.get("tool_choice"),
        },
        sort_keys=True,
        default=str,
    )


def test_progress_context_does_not_change_model_request(tmp_path: Path) -> None:
    """HEA-108: channel progress must not alter Ollama messages/tools."""

    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "one"}, {"content": "two"}]))
    server.start()
    try:
        settings = HearthSettings(
            ollama_base_url=server.base_url,
            ollama_model="llama3.2",
            ollama_num_ctx=4096,
            ollama_api_key="ollama",
            ollama_keep_alive="30m",
            ollama_preload_on_startup=False,
            ollama_reasoning_effort=None,
            data_dir=tmp_path / "data",
            intent_router_mode="deterministic",
        )
        bot = FakeTelegramBot()
        channel = _FakeChannel(bot=bot)
        progress = TelegramTurnProgress(channel, "1")

        async def _off() -> None:
            await chat("What is the capital of France?", settings=settings, chat_id="1")

        async def _on() -> None:
            await progress.start()
            token = bind_telegram_turn_progress(progress)
            try:
                await chat("What is the capital of France?", settings=settings, chat_id="1")
            finally:
                reset_telegram_turn_progress(token)
                await progress.finish()

        asyncio.run(_off())
        off_body = server.state.chat_requests[-1]
        asyncio.run(_on())
        on_body = server.state.chat_requests[-1]
        assert _canonical_provider_request(off_body) == _canonical_provider_request(on_body)
    finally:
        server.stop()
