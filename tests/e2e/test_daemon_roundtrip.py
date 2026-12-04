"""Hermetic Telegram ↔ daemon ↔ Ollama round trip (Ubuntu CI)."""

from __future__ import annotations

import asyncio
import re
import time

import pytest

from hearth_daemon.memory import MemoryStore
from tests.e2e.conftest import E2E_PAIRED_CHAT_ID, E2E_STRANGER_CHAT_ID, E2E_BOT_TOKEN
from tests.e2e.daemon_harness import running_daemon
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer
from tests.e2e.fake_telegram import FakeTelegramServer


async def _await_sent(
    fake_tg: FakeTelegramServer, chat_id: int, *, min_count: int = 1, timeout: float = 45.0
) -> list:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        sent = [m for m in fake_tg.state.sent_messages if m.chat_id == chat_id]
        if len(sent) >= min_count:
            return sent
        await asyncio.sleep(0.15)
    raise AssertionError(f"expected >= {min_count} sendMessage for chat {chat_id}")


def _messages_for_chat(memory: MemoryStore, chat_id: str) -> list:
    return memory.get_recent_messages(chat_id, limit=50)


@pytest.mark.asyncio
async def test_paired_chat_message_roundtrip(hermetic_env) -> None:
    settings, fake_tg, fake_ollama = hermetic_env
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "Hello from hermetic Hearth."}]))

    async with running_daemon(settings) as (_, log_lines, memory):
        fake_tg.state.push_text(E2E_PAIRED_CHAT_ID, "Hello there")
        sent = await _await_sent(fake_tg, E2E_PAIRED_CHAT_ID)
        assert any("Hello from hermetic" in m.text for m in sent)

        rows = _messages_for_chat(memory, str(E2E_PAIRED_CHAT_ID))
        roles = [r.role for r in rows]
        assert roles.count("user") >= 1
        assert roles.count("assistant") >= 1
        assert E2E_BOT_TOKEN not in "\n".join(log_lines)


@pytest.mark.asyncio
async def test_stranger_chat_gets_no_reply(hermetic_env) -> None:
    settings, fake_tg, _fake_ollama = hermetic_env

    async with running_daemon(settings) as (_, _log_lines, memory):
        fake_tg.state.push_text(E2E_STRANGER_CHAT_ID, "I am not on the allowlist")
        await asyncio.sleep(2.0)
        sent = [m for m in fake_tg.state.sent_messages if m.chat_id == E2E_STRANGER_CHAT_ID]
        assert sent == []
        rows = _messages_for_chat(memory, str(E2E_STRANGER_CHAT_ID))
        assert rows == []


@pytest.mark.parametrize(
    "prompt",
    [
        "who are you",
        "what can you do",
    ],
)
@pytest.mark.asyncio
async def test_identity_questions_advertise_zero_tools(hermetic_env, prompt: str) -> None:
    settings, fake_tg, fake_ollama = hermetic_env
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": f"Answering: {prompt}"}]))

    async with running_daemon(settings) as (_, log_lines, _memory):
        fake_tg.state.push_text(E2E_PAIRED_CHAT_ID, prompt)
        await _await_sent(fake_tg, E2E_PAIRED_CHAT_ID)
        joined = "\n".join(log_lines)
        assert "tool_profile=none" in joined
        assert re.search(r"tools=0\b", joined)


@pytest.mark.asyncio
async def test_ollama_tool_call_roundtrip_completes(hermetic_env) -> None:
    settings, fake_tg, fake_ollama = hermetic_env
    fake_ollama.state.push_chat_script(
        ChatScript(
            replies=[
                {
                    "tool_calls": [
                        {
                            "id": "call_hermetic_1",
                            "type": "function",
                            "function": {
                                "name": "search_web",
                                "arguments": '{"query": "hermetic weather"}',
                            },
                        }
                    ]
                },
            ]
        )
    )
    fake_ollama.state.push_chat_script(
        ChatScript(replies=[{"content": "I looked that up locally in the hermetic test."}])
    )

    async with running_daemon(settings) as (_, log_lines, _memory):
        fake_tg.state.push_text(E2E_PAIRED_CHAT_ID, "Please look up the weather on the web")
        await _await_sent(fake_tg, E2E_PAIRED_CHAT_ID)
        assert len(fake_ollama.state.chat_requests) >= 2
        tools_lines = [ln for ln in log_lines if "Ollama turn" in ln and "tools=" in ln]
        assert any(re.search(r"tools=[1-9]", ln) for ln in tools_lines)


@pytest.mark.asyncio
async def test_crashed_model_yields_graceful_reply(hermetic_env) -> None:
    settings, fake_tg, fake_ollama = hermetic_env
    fake_ollama.state.set_chat_script(ChatScript(replies=[{"content": "unused"}], status_code=503))

    async with running_daemon(settings) as (_, _log_lines, _memory):
        fake_tg.state.push_text(E2E_PAIRED_CHAT_ID, "Tell me a joke")
        sent = await _await_sent(fake_tg, E2E_PAIRED_CHAT_ID)
        assert any("Sorry" in m.text or "error" in m.text.lower() for m in sent)


@pytest.mark.asyncio
async def test_slow_model_times_out_gracefully(hermetic_env, monkeypatch) -> None:
    import hearth_daemon.session as session_mod

    monkeypatch.setattr(session_mod, "_AGENT_TURN_TIMEOUT_SEC", 0.75)
    settings, fake_tg, fake_ollama = hermetic_env
    fake_ollama.state.set_chat_script(
        ChatScript(replies=[{"content": "too slow"}], delay_seconds=3.0)
    )

    async with running_daemon(settings) as (_, _log_lines, _memory):
        fake_tg.state.push_text(E2E_PAIRED_CHAT_ID, "Quick ping")
        sent = await _await_sent(fake_tg, E2E_PAIRED_CHAT_ID, min_count=1)
        assert any("too long" in m.text.lower() for m in sent)