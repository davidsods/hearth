"""Config and parsing for Ollama keep_alive (HEA-74)."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from hearth_daemon.config import Settings
from hearth_daemon.ollama_keep_alive import validate_keep_alive
from hearth_daemon.ollama_runtime import merge_openai_model_settings, ollama_extra_body


def test_validate_keep_alive_durations() -> None:
    assert validate_keep_alive("30m") == "30m"
    assert validate_keep_alive("1H") == "1h"
    assert validate_keep_alive("-1") == "-1"
    assert validate_keep_alive("0") == "0"
    assert validate_keep_alive("300s") == "300s"


def test_validate_keep_alive_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        validate_keep_alive("forever")


def test_settings_default_keep_alive() -> None:
    s = Settings()
    assert s.ollama_keep_alive == "30m"
    assert s.ollama_preload_on_startup is True


def test_settings_env_override() -> None:
    s = Settings(HEARTH_OLLAMA_KEEP_ALIVE="1h", HEARTH_OLLAMA_PRELOAD_ON_STARTUP="false")
    assert s.ollama_keep_alive == "1h"
    assert s.ollama_preload_on_startup is False


def test_settings_invalid_keep_alive() -> None:
    with pytest.raises(ValidationError):
        Settings(HEARTH_OLLAMA_KEEP_ALIVE="not-a-duration")


def test_merge_model_settings_extra_body() -> None:
    s = Settings(HEARTH_OLLAMA_KEEP_ALIVE="25m")
    merged = merge_openai_model_settings({"tool_choice": "none"}, settings=s)
    assert merged is not None
    assert merged["extra_body"]["keep_alive"] == "25m"
    assert merged["tool_choice"] == "none"


def test_ollama_extra_body() -> None:
    s = Settings(HEARTH_OLLAMA_KEEP_ALIVE="30m")
    assert ollama_extra_body(s) == {"keep_alive": "30m"}


@pytest.mark.asyncio
async def test_preload_skipped_when_disabled() -> None:
    from hearth_daemon.ollama_runtime import preload_ollama_model

    s = Settings(HEARTH_OLLAMA_PRELOAD_ON_STARTUP=False)
    result = await preload_ollama_model(s)
    assert result.ok is True
    assert "disabled" in result.detail.lower()