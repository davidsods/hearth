"""Shared fixtures for hermetic E2E tests."""

from __future__ import annotations

from pathlib import Path
from typing import Iterator

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.logging_setup import configure_logging
from tests.e2e.fake_ollama import FakeOllamaServer
from tests.e2e.fake_telegram import FakeTelegramServer

# Dummy credentials — never real Telegram/Ollama secrets.
E2E_BOT_TOKEN = "9000000001:AAHermeticE2eDummyTokenNotRealXxxxxxxxx"
E2E_PAIRED_CHAT_ID = 9_000_001
E2E_STRANGER_CHAT_ID = 9_000_002
E2E_MODEL = "hermetic-model"


@pytest.fixture(autouse=True)
def _configure_test_logging() -> None:
    configure_logging("INFO")


@pytest.fixture
def hermetic_env(tmp_path: Path) -> Iterator[tuple[Settings, FakeTelegramServer, FakeOllamaServer]]:
    data_dir = tmp_path / "hearth-data"
    fake_tg = FakeTelegramServer(E2E_BOT_TOKEN)
    fake_ollama = FakeOllamaServer(model_name=E2E_MODEL)
    fake_tg.start()
    ollama_v1, _native = fake_ollama.start()
    settings = Settings(
        HEARTH_DATA_DIR=str(data_dir),
        HEARTH_TELEGRAM_BOT_TOKEN=E2E_BOT_TOKEN,
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS=str(E2E_PAIRED_CHAT_ID),
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
        HEARTH_CHANNEL_TELEGRAM_ENABLED="true",
        HEARTH_CHANNEL_IMESSAGE_ENABLED="false",
        HEARTH_CHANNEL_WHATSAPP_ENABLED="false",
        HEARTH_OLLAMA_MODEL=E2E_MODEL,
        HEARTH_OLLAMA_BASE_URL=ollama_v1,
        HEARTH_TELEGRAM_BOT_API_BASE=fake_tg.base_url,
        HEARTH_LOG_LEVEL="INFO",
    )
    try:
        yield settings, fake_tg, fake_ollama
    finally:
        fake_ollama.stop()
        fake_tg.stop()