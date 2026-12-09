"""HEA-46 model bake-off catalog (no default model changes)."""

from __future__ import annotations

import os

import pytest

from hearth_nb.model_bakeoff_catalog import (
    filter_bakeoff_model_tags,
    filter_planned_bakeoff_model_tags,
    ram_tier_install_model,
)
from hearth_nb.ollama_defaults import GPT_OSS_20B_MODEL, LLAMA32_BASE_MODEL


def test_ram_tier_unchanged() -> None:
    assert ram_tier_install_model(8) == LLAMA32_BASE_MODEL
    assert ram_tier_install_model(16) == LLAMA32_BASE_MODEL
    assert ram_tier_install_model(24) == GPT_OSS_20B_MODEL
    assert ram_tier_install_model(48) == GPT_OSS_20B_MODEL


def test_filter_allows_approved_without_extended(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_BAKEOFF_EXTENDED_CANDIDATES_ENABLED", raising=False)
    allowed, rejected = filter_bakeoff_model_tags(
        [LLAMA32_BASE_MODEL, GPT_OSS_20B_MODEL, "qwen3.5:9b"]
    )
    assert allowed == [LLAMA32_BASE_MODEL, GPT_OSS_20B_MODEL]
    assert len(rejected) == 1


def test_baseline_model_gated_without_extended_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_BAKEOFF_EXTENDED_CANDIDATES_ENABLED", raising=False)
    allowed, rejected = filter_planned_bakeoff_model_tags(
        [LLAMA32_BASE_MODEL],
        "qwen3.5:35b",
    )
    assert allowed == [LLAMA32_BASE_MODEL]
    assert any("qwen3.5:35b" in line for line in rejected)

