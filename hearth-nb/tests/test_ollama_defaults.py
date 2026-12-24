"""Default Ollama model and reasoning-effort defaults."""

from __future__ import annotations

import pytest

from hearth_nb.app import load_settings
from hearth_nb.ollama_defaults import (
    GPT_OSS_20B_MODEL,
    LLAMA32_BASE_MODEL,
    NANBEIGE_BASE_MODEL,
    QWEN4_BASE_MODEL,
    base_model_from_hearth_variant,
    canonical_ollama_model_tag,
    default_base_ollama_model_for_ram,
    default_reasoning_effort_for_model,
    hearth_variant_name_for_base,
    is_gpt_oss_model,
    is_nanbeige_model,
    is_qwen4_model,
    resolve_default_base_ollama_model,
    should_disable_thinking,
)


@pytest.mark.parametrize(
    ("ram_gb", "expected"),
    [(0, NANBEIGE_BASE_MODEL), (8, NANBEIGE_BASE_MODEL), (47, NANBEIGE_BASE_MODEL),
     (48, QWEN4_BASE_MODEL), (64, QWEN4_BASE_MODEL)],
)
def test_default_base_model_uses_ram_tier(ram_gb: int, expected: str) -> None:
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
    assert (
        resolve_default_base_ollama_model(
            ram_gb=16,
            explicit_model=None,
            explicit_base_model=GPT_OSS_20B_MODEL,
        )
        == GPT_OSS_20B_MODEL
    )


def test_hearth_variant_round_trip() -> None:
    assert base_model_from_hearth_variant("hearth-gpt-oss-20b") == GPT_OSS_20B_MODEL
    assert base_model_from_hearth_variant("hearth-llama3.2") == LLAMA32_BASE_MODEL
    assert base_model_from_hearth_variant("hearth-llama3.2-1b") == "llama3.2:1b"
    variant = hearth_variant_name_for_base(NANBEIGE_BASE_MODEL)
    assert variant == "hearth-nanbeige-Nanbeige4.3-3B-q6_k"
    assert base_model_from_hearth_variant(variant) == NANBEIGE_BASE_MODEL
    qwen4_variant = hearth_variant_name_for_base(QWEN4_BASE_MODEL)
    assert qwen4_variant == "hearth-qwen4-35b-a3b"
    assert base_model_from_hearth_variant(qwen4_variant) == QWEN4_BASE_MODEL


def test_reasoning_effort_defaults() -> None:
    assert default_reasoning_effort_for_model(LLAMA32_BASE_MODEL) is None
    assert default_reasoning_effort_for_model(QWEN4_BASE_MODEL) == "none"
    assert default_reasoning_effort_for_model("hearth-qwen4-35b-a3b") == "none"
    assert default_reasoning_effort_for_model(QWEN4_BASE_MODEL, explicit_effort="none") == "none"
    assert default_reasoning_effort_for_model(NANBEIGE_BASE_MODEL) == "none"
    assert default_reasoning_effort_for_model("hearth-nanbeige-Nanbeige4.3-3B-q6_k") == "none"
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL) == "low"
    assert default_reasoning_effort_for_model("hearth-gpt-oss-20b") == "low"
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL, explicit_effort="high") == "high"
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL, explicit_effort="off") is None
    assert default_reasoning_effort_for_model(GPT_OSS_20B_MODEL, explicit_effort="none") is None
    assert default_reasoning_effort_for_model(NANBEIGE_BASE_MODEL, explicit_effort="none") == "none"
    assert is_gpt_oss_model("hearth-gpt-oss-20b")
    assert is_nanbeige_model(NANBEIGE_BASE_MODEL)
    assert is_qwen4_model(QWEN4_BASE_MODEL)
    assert is_qwen4_model("hearth-qwen4-35b-a3b")
    assert should_disable_thinking(QWEN4_BASE_MODEL) is True
    assert should_disable_thinking(QWEN4_BASE_MODEL, "none") is True
    assert should_disable_thinking(QWEN4_BASE_MODEL, "low") is False
    assert should_disable_thinking(NANBEIGE_BASE_MODEL) is True
    assert should_disable_thinking(GPT_OSS_20B_MODEL) is False


@pytest.mark.parametrize(
    "model",
    ["qwen4", "Qwen4:35b-a3b", "registry.ollama.ai/library/qwen4:35b-a3b", "library/hearth-qwen4-35b-a3b"],
)
def test_qwen4_aliases_disable_thinking(model: str) -> None:
    assert is_qwen4_model(model)
    assert should_disable_thinking(model) is True


def test_canonical_tag_keeps_non_library_namespace() -> None:
    assert canonical_ollama_model_tag("Registry.Example:443/Team/Model") == "registry.example:443/team/model:latest"


@pytest.mark.parametrize("ram_gb", [0, 47, 48])
def test_load_settings_default_without_explicit_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object, ram_gb: int
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("HEARTH_OLLAMA_MODEL", raising=False)
    monkeypatch.delenv("HEARTH_OLLAMA_BASE_MODEL", raising=False)
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", str(ram_gb))
    settings = load_settings()
    assert settings.ollama_model == default_base_ollama_model_for_ram(ram_gb)
    assert settings.ollama_reasoning_effort == "none"


@pytest.mark.parametrize("model", [NANBEIGE_BASE_MODEL, hearth_variant_name_for_base(NANBEIGE_BASE_MODEL)])
def test_load_settings_explicit_nanbeige_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object, model: str
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", model)
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_MODEL", QWEN4_BASE_MODEL)
    monkeypatch.delenv("HEARTH_OLLAMA_REASONING_EFFORT", raising=False)
    settings = load_settings()
    assert settings.ollama_model == model
    assert settings.ollama_reasoning_effort == "none"


def test_load_settings_explicit_gpt_oss_rollback(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_MODEL", GPT_OSS_20B_MODEL)
    settings = load_settings()
    assert settings.ollama_model == GPT_OSS_20B_MODEL
    assert settings.ollama_reasoning_effort == "low"


def test_load_settings_explicit_model_skips_default(
    monkeypatch: pytest.MonkeyPatch, tmp_path: object
) -> None:
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:11434/v1")
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_INSTALL_RAM_GB", "48")
    monkeypatch.setenv("HEARTH_OLLAMA_MODEL", "llama3.2")
    settings = load_settings()
    assert settings.ollama_model == "llama3.2"
    assert settings.ollama_reasoning_effort is None


def test_canonical_tag_keeps_custom_registry_host() -> None:
    assert (
        canonical_ollama_model_tag("registry.example/library/qwen4:35b-a3b")
        == "registry.example/library/qwen4:35b-a3b"
    )
    assert (
        canonical_ollama_model_tag("registry.example:5000/library/qwen4")
        == "registry.example:5000/library/qwen4:latest"
    )
