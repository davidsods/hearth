"""Hermetic Telegram channel: allow rules, one post-finalize send, no token leak."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pytest

from hearth_nb.app import HearthSettings
from hearth_nb.channels.telegram import (
    accept_telegram_update,
    build_telegram_channel,
    dispatch_inbound_once,
    install_log_redaction,
    telegram_chat_allowed,
)
from hearth_nb.integrity_hook import finalize_turn_reply
from hearth_nb.test_bot_token import require_test_bot_token
from tests.e2e.fake_ollama import ChatScript, FakeOllamaServer

TOKEN = "123456789:AAFakeTelegramTokenValue_abcdefghijk"
ALLOWED = 111111111
OTHER = 222222222


def _settings(tmp_path: Path, base_url: str, **overrides: object) -> HearthSettings:
    values: dict[str, object] = {
        "ollama_base_url": base_url,
        "ollama_model": "llama3.2",
        "ollama_num_ctx": 4096,
        "ollama_api_key": "ollama",
        "ollama_keep_alive": "30m",
        "ollama_preload_on_startup": False,
        "ollama_reasoning_effort": None,
        "data_dir": tmp_path / "data",
        "intent_router_mode": "deterministic",
        "tracing_enabled": True,
        "telegram_allowed_chat_ids": (ALLOWED,),
        "telegram_allow_unrestricted": False,
    }
    values.update(overrides)
    return HearthSettings(**values)  # type: ignore[arg-type]


def _home_with_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = tmp_path / "home"
    env_path = home / ".hearth" / "test-bot.env"
    env_path.parent.mkdir(parents=True)
    env_path.write_text(f"HEARTH_TELEGRAM_BOT_TOKEN={TOKEN}\n", encoding="utf-8")
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.delenv("HEARTH_TELEGRAM_ALLOW_UNRESTRICTED", raising=False)
    return home


class _Obj:
    def __init__(self, **kwargs: object) -> None:
        self.__dict__.update(kwargs)


def _update(chat_id: int, text: str) -> _Obj:
    chat = _Obj(id=chat_id, type="private")
    message = _Obj(message_id=1, chat_id=chat_id, chat=chat, text=text)
    user = _Obj(id=chat_id, username=None, first_name="Ada")
    return _Obj(message=message, effective_user=user, update_id=1)


def test_chat_allowed_matches_daemon_rules(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert telegram_chat_allowed(123, allowed=(), unrestricted=False) is False
    assert telegram_chat_allowed(123, allowed=(), unrestricted=True) is True
    assert telegram_chat_allowed(42, allowed=(42, 99), unrestricted=False) is True
    assert telegram_chat_allowed(7, allowed=(42, 99), unrestricted=True) is False
    assert telegram_chat_allowed(-100123, allowed=(-100123,), unrestricted=False) is True

    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS", "42, -100")
    monkeypatch.setenv("HEARTH_TELEGRAM_ALLOW_UNRESTRICTED", "true")
    from hearth_nb.app import load_settings

    loaded = load_settings()
    assert loaded.telegram_allowed_chat_ids == (42, -100)
    assert loaded.telegram_allow_unrestricted is True
    assert (
        telegram_chat_allowed(
            7,
            allowed=loaded.telegram_allowed_chat_ids,
            unrestricted=loaded.telegram_allow_unrestricted,
        )
        is False
    )


def test_non_allowed_chat_is_dropped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = _home_with_token(tmp_path, monkeypatch)
    settings = _settings(tmp_path, "http://127.0.0.1:11434/v1")
    channel = build_telegram_channel(settings, require_test_bot_token())
    sent: list[object] = []

    async def _send(message: object) -> None:
        sent.append(message)

    channel.send = _send  # type: ignore[method-assign]
    asyncio.run(accept_telegram_update(channel, _update(OTHER, "hello from a stranger")))
    assert asyncio.run(dispatch_inbound_once(channel, settings, TOKEN)) is False
    assert sent == []
    assert channel.bus.inbound.empty()
    assert not (home / ".nanobot").exists()
    assert not any(path.name == "pairing.json" for path in tmp_path.rglob("*"))


def test_allow_unrestricted_accepts_when_allowlist_empty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _home_with_token(tmp_path, monkeypatch)
    settings = _settings(
        tmp_path,
        "http://127.0.0.1:11434/v1",
        telegram_allowed_chat_ids=(),
        telegram_allow_unrestricted=True,
    )
    channel = build_telegram_channel(settings, TOKEN)
    asyncio.run(accept_telegram_update(channel, _update(OTHER, "hello anywhere")))
    assert channel.bus.inbound.qsize() == 1
    queued = channel.bus.inbound.get_nowait()
    assert queued.chat_id == str(OTHER)
    assert queued.content == "hello anywhere"


def test_update_sends_once_after_finalize_and_hides_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    home = _home_with_token(tmp_path, monkeypatch)
    server = FakeOllamaServer(model_name="llama3.2")
    server.state.set_chat_script(ChatScript(replies=[{"content": "pong"}]))
    server.start()
    order: list[str] = []
    sent: list[str] = []
    try:
        settings = _settings(tmp_path, server.base_url)
        token = require_test_bot_token()
        install_log_redaction(token)
        caplog.set_level(logging.INFO)
        logging.getLogger("hearth_nb.channels.telegram").info("seen token %s", token)
        channel = build_telegram_channel(settings, token)
        assert channel.config.streaming is False
        assert channel.supports_streaming is False
        assert all(command.command != "pairing" for command in channel.BOT_COMMANDS)
        assert "nanobot.webui" not in __import__("sys").modules
        assert "nanobot.gateway" not in __import__("sys").modules

        real_finalize = finalize_turn_reply

        def _spy_finalize(*args: object, **kwargs: object) -> str:
            text = real_finalize(*args, **kwargs)  # type: ignore[arg-type]
            order.append("finalize")
            return text

        monkeypatch.setattr(
            "hearth_nb.integrity_hook.finalize_turn_reply", _spy_finalize
        )

        async def _send(message: object) -> None:
            order.append("send")
            sent.append(str(getattr(message, "content", "")))

        channel.send = _send  # type: ignore[method-assign]
        user_text = f"hello {token}"

        async def _once() -> bool:
            await accept_telegram_update(channel, _update(ALLOWED, user_text))
            return await dispatch_inbound_once(channel, settings, token)

        assert asyncio.run(_once()) is True
    finally:
        server.stop()

    assert order == ["finalize", "send"]
    assert sent == ["pong"]
    assert TOKEN not in caplog.text
    blob = "\n".join(
        path.read_text(encoding="utf-8", errors="ignore")
        for path in tmp_path.rglob("*")
        if path.is_file() and path != home / ".hearth" / "test-bot.env"
    )
    assert TOKEN not in blob
    assert not (home / ".nanobot").exists()
    assert (tmp_path / "data" / "nb").is_dir()
