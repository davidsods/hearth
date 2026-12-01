"""Onboarding-shaped iMessage env vars (mirrors Hearth.app EnvConfigStore)."""

from __future__ import annotations

from pathlib import Path

from hearth_daemon.config import Settings


def test_imessage_enabled_env_parses() -> None:
    inbox = Path("/tmp/hearth-imessage-inbox.jsonl")
    settings = Settings(
        HEARTH_CHANNEL_IMESSAGE_ENABLED="true",
        HEARTH_IMESSAGE_INBOX_PATH=str(inbox),
        HEARTH_IMESSAGE_ALLOW_UNRESTRICTED="true",
        HEARTH_IMESSAGE_POLL_SECONDS="2",
        HEARTH_TELEGRAM_BOT_TOKEN="",
    )
    assert settings.channel_imessage_enabled is True
    assert settings.imessage_inbox_path == inbox
    assert settings.imessage_allow_unrestricted is True
    settings.require_imessage_enabled_config()


def test_imessage_skipped_env_parses() -> None:
    settings = Settings(
        HEARTH_CHANNEL_IMESSAGE_ENABLED="false",
        HEARTH_TELEGRAM_BOT_TOKEN="123:abc",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="1",
    )
    assert settings.channel_imessage_enabled is False
    assert "imessage" not in settings.enabled_channels()