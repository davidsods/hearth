"""Ollama keep_alive merge and preload behavior in hearth-nb."""

from __future__ import annotations

import pytest

from pathlib import Path

from hearth_nb.app import HearthSettings, warmup_ollama
from hearth_nb.ollama_keep_alive import validate_keep_alive
from hearth_nb.ollama_runtime import merge_openai_model_settings, ollama_extra_body


def _settings(**overrides: object) -> HearthSettings:
    defaults: dict[str, object] = {
        "ollama_base_url": "http://127.0.0.1:11434/v1",
        "ollama_model": "llama3.2",
        "ollama_num_ctx": 8192,
        "ollama_api_key": "ollama",
        "ollama_keep_alive": "30m",
        "ollama_preload_on_startup": True,
        "ollama_reasoning_effort": None,
        "data_dir": Path("data"),
    }
    defaults.update(overrides)
    return HearthSettings(**defaults)  # type: ignore[arg-type]


def test_validate_keep_alive_durations() -> None:
    assert validate_keep_alive("30m") == "30m"
    assert validate_keep_alive("1H") == "1h"
    assert validate_keep_alive("-1") == "-1"


def test_merge_model_settings_extra_body() -> None:
    settings = _settings(ollama_keep_alive="25m")
    merged = merge_openai_model_settings({"tool_choice": "none"}, settings=settings)
    assert merged is not None
    assert merged["extra_body"]["keep_alive"] == "25m"
    assert merged["tool_choice"] == "none"


def test_ollama_extra_body() -> None:
    settings = _settings()
    assert ollama_extra_body(settings) == {"keep_alive": "30m"}


def test_preload_skipped_when_disabled() -> None:
    import asyncio

    settings = _settings(ollama_preload_on_startup=False)
    result = asyncio.run(warmup_ollama(settings))
    assert result.ok is True
    assert "disabled" in result.detail.lower()