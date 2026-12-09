"""RAM-tier default Ollama model and reasoning-effort defaults (salvaged from PR #95)."""

from __future__ import annotations

import pytest

from hearth_nb.app import load_settings
from hearth_nb.ollama_defaults import (
    GPT_OSS_20B_MODEL,
    LLAMA32_BASE_MODEL,
    RAM_GIB_FOR_GPT_OSS,
    base_model_from_hearth_variant,
    default_base_ollama_model_for_ram,
    default_reasoning_effort_for_model,
    is_gpt_oss_model,
    resolve_default_base_ollama_model,
)


@pytest.mark.parametrize(
    ("ram_gb", "expected"),
    [
        (RAM_GIB_FOR_GPT_OSS - 1, LLAMA32_BASE_MODEL),
        (RAM_GIB_FOR_GPT_OSS, GPT_OSS_20B_MODEL),
        (RAM_GIB_FOR_GPT_OSS + 8, GPT_OSS_20B_MODEL),
        (8, LLAMA32_BASE_MODEL),
        (16, LLAMA32_BASE_MODEL),
    ],
)
def test_default_base_model_ram_thresholds(ram_gb: int, expected: str) -> None:
    assert default_base_ollama_model_for_ram(ram_gb) == expected


def test_explicit_model_and_base_override_ram() -> None:
    assert (
        resolve_default_base_ollama_model(
            ram_gb=48,
            explicit_model="custom-runtime",
            explicit_base_model=None,
        )
        == "custom-runtime"
    )
    assert (
        resolve_default_base_ollama_model(
            ram_gb=8,
            explicit_model=None,
            explicit_base_model="llama3.2:1b",
        )
        == "llama3.2:1b"
    )
    assert (
        resolve_default_base_ollama_model(
            ram_gb=48,
            explicit_model="hearth-llama3.2",
            explicit_base_model=GPT_OSS_20B_MODEL,
        )
        == LLAMA32_BASE_MODEL
    )


def test_hearth_variant_round_trip() -> None:
    assert base_model_from_hearth_variant("hearth-gpt-oss-20b") == GPT_OSS_20B_MODEL
    assert base_model_from_hearth_variant("hearth-llama3.2") == LLAMA32_BASE_MODEL
    assert base_model_from_hearth_variant("hearth-llama3.2-1b") == "llama3.2:1b"


def test_reasoning_effort_defaults() -> None:
    assert default_reasoning_effort_for_model(LLAMA32_BASE_MODEL) is None
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL) == "low"
    assert default_reasoning_effort_for_model("hearth-gpt-oss-20b") == "low"
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL, explicit_effort="high") == "high"
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL, explicit_effort="off") is None
    assert is_gpt_oss_model("hearth-gpt-oss-20b")


def test_load_settings_ram_tier_default_model_without_explicit_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("HEARTH_OLLAMA_MODEL", raising=False)
    monkeypatch.delenv("HEARTH_OLLAMA_BASE_MODEL", raising=False)
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "32")
    settings = load_settings()
    assert settings.ollama_model == GPT_OSS_20B_MODEL
    assert settings.ollama_reasoning_effort == "low"


def test_load_settings_explicit_model_skips_ram_tier(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    settings = load_settings()
    assert settings.ollama_model == "llama3.2"
    assert settings.ollama_reasoning_effort is None