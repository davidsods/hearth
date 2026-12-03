"""RAM-tier default Ollama model and reasoning-effort defaults."""

from __future__ import annotations

from unittest import mock

import pytest

from hearth_daemon.config import Settings
from hearth_daemon.ollama_context import (
    EnsureVariantResult,
    HearthModelPlan,
    ensure_hearth_variant_on_disk,
)
from hearth_daemon.ollama_defaults import (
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
    assert is_gpt_oss_model("hearth-gpt-oss-20b")


def test_settings_reasoning_effort_when_gpt_oss_default_model(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.delenv("HEARTH_OLLAMA_REASONING_EFFORT", raising=False)
    settings = Settings(data_dir=tmp_path, ollama_model=GPT_OSS_20B_MODEL, _env_file=None)
    assert settings.ollama_reasoning_effort == "low"


def test_settings_explicit_reasoning_effort_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_REASONING_EFFORT", "medium")
    settings = Settings(data_dir=tmp_path, ollama_model=GPT_OSS_20B_MODEL, _env_file=None)
    assert settings.ollama_reasoning_effort == "medium"


def test_pull_fallback_to_llama_on_gpt_oss_failure() -> None:
    plan = HearthModelPlan(
        base_model=GPT_OSS_20B_MODEL,
        variant_name="hearth-gpt-oss-20b",
        run_model="hearth-gpt-oss-20b",
        num_ctx=16384,
        use_variant=True,
    )

    def fake_pull(model: str) -> None:
        if model == GPT_OSS_20B_MODEL:
            from hearth_daemon.ollama_defaults import OllamaPullError

            raise OllamaPullError(model, "not enough disk space")
        return None

    with (
        mock.patch("hearth_daemon.ollama_context._ollama_pull", side_effect=fake_pull),
        mock.patch("hearth_daemon.ollama_context._ollama_show_modelfile", return_value=None),
        mock.patch("hearth_daemon.ollama_context._ollama_create"),
    ):
        result = ensure_hearth_variant_on_disk(plan, pull_base=True)

    assert isinstance(result, EnsureVariantResult)
    assert result.plan.base_model == LLAMA32_BASE_MODEL
    assert result.plan.run_model == "hearth-llama3.2"
    assert result.pull_fallback_message
    assert "Falling back" in result.pull_fallback_message