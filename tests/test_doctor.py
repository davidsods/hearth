"""Doctor CLI checks (no live Ollama required)."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.doctor import run_doctor_partial
from hearth_daemon.ollama_client import OllamaUnavailableError


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        HEARTH_DATA_DIR=str(tmp_path / "data"),
        HEARTH_TELEGRAM_BOT_TOKEN="",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="",
        HEARTH_TELEGRAM_ALLOW_UNRESTRICTED="false",
    )


def test_doctor_partial_without_token(settings: Settings) -> None:
    with patch(
        "hearth_daemon.doctor.check_ollama",
        new_callable=AsyncMock,
        side_effect=OllamaUnavailableError("ollama down"),
    ):
        report = run_doctor_partial(settings)
    names = {c.name for c in report.checks}
    assert "data_dir" in names
    assert "telegram_token" in names
    assert "ollama" in names
    assert report.ok is False
    assert any(c.name == "telegram_token" and not c.ok for c in report.checks)


def test_doctor_partial_happy_path(settings: Settings) -> None:
    settings = Settings(
        HEARTH_DATA_DIR=str(settings.data_dir),
        HEARTH_TELEGRAM_BOT_TOKEN="123:abc",
        HEARTH_TELEGRAM_ALLOWED_CHAT_IDS="1",
    )
    with patch("hearth_daemon.doctor.check_ollama", new_callable=AsyncMock):
        report = run_doctor_partial(settings)
    assert report.ok is True