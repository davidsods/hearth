"""Telegram onboarding pairing (allowlist via /start code)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hearth_daemon.channels.base import InboundMessage
from hearth_daemon.channels.telegram_adapter import TelegramAdapter
from hearth_daemon.config import Settings
from hearth_daemon.telegram_pairing import (
    append_chat_id_to_env,
    parse_start_command,
    read_allowlist_from_env,
    try_pair_private_start,
    write_pending,
)


@pytest.mark.parametrize(
    ("text", "code"),
    [
        ("/start HEARTH-ABCD", "HEARTH-ABCD"),
        ("/start@mybot HEARTH-wxyz", "HEARTH-WXYZ"),
        ("/help", None),
        ("/start", None),
    ],
)
def test_parse_start_command(text: str, code: str | None) -> None:
    assert parse_start_command(text) == code


def test_pairing_writes_allowlist_and_marks_done(tmp_path: Path) -> None:
    home = tmp_path / "home"
    app = home / "Library/Application Support/Hearth"
    app.mkdir(parents=True)
    (app / ".env").write_text("HEARTH_TELEGRAM_BOT_TOKEN=123456789:AAFakeTokenForTestsOnly\n", encoding="utf-8")
    write_pending("HEARTH-TEST", home=home, ttl_seconds=3600)
    settings = Settings(
        HEARTH_TELEGRAM_BOT_TOKEN="123456789:AAFakeTokenForTestsOnly",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
    )
    paired, reply = try_pair_private_start(
        chat_id=991_001,
        chat_type="private",
        message_text="/start HEARTH-TEST",
        settings=settings,
        home=home,
    )
    assert paired is True
    assert reply
    assert settings.telegram_chat_allowed(991_001)
    assert read_allowlist_from_env(home) == [991_001]


def test_pairing_ignores_wrong_code(tmp_path: Path) -> None:
    home = tmp_path / "home"
    app = home / "Library/Application Support/Hearth"
    app.mkdir(parents=True)
    write_pending("HEARTH-GOOD", home=home)
    settings = Settings(HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="")
    paired, _ = try_pair_private_start(
        chat_id=991_002,
        chat_type="private",
        message_text="/start HEARTH-BAD",
        settings=settings,
        home=home,
    )
    assert paired is False
    assert settings.telegram_chat_allowed(991_002) is False


def test_append_chat_id_idempotent(tmp_path: Path) -> None:
    home = tmp_path / "home"
    env = home / "Library/Application Support/Hearth"
    env.mkdir(parents=True)
    (env / ".env").write_text("HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=991_003\n", encoding="utf-8")
    changed = append_chat_id_to_env(991_003, home=home)
    assert changed is False
    assert read_allowlist_from_env(home) == [991_003]


@pytest.mark.asyncio
async def test_telegram_adapter_silent_deny(tmp_path: Path) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(tmp_path),
        HEARTH_TELEGRAM_BOT_TOKEN="123456789:AAFakeTokenForTestsOnly",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
    )
    conversation = AsyncMock()
    adapter = TelegramAdapter(settings, conversation)  # type: ignore[arg-type]
    with patch.object(adapter, "send_text", new_callable=AsyncMock) as send:
        await adapter.handle_inbound(
            InboundMessage(channel="telegram", sender_id="991_004", text="hello")
        )
        send.assert_not_awaited()
    conversation.handle_turn.assert_not_awaited()