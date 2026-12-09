"""Model bake-off catalog and RAM-tier helpers for HEA-46 (hearth-nb engine).

Does not change install defaults; see ``ollama_defaults`` for shipped model selection.
"""

from __future__ import annotations

from dataclasses import dataclass

from hearth_nb.flags import is_flag_enabled
from hearth_nb.ollama_defaults import (
    GPT_OSS_20B_MODEL,
    GPT_OSS_DOWNLOAD_GIB,
    LLAMA32_BASE_MODEL,
    LLAMA32_DOWNLOAD_GIB,
    RAM_GIB_FOR_GPT_OSS,
    default_base_ollama_model_for_ram,
)

_FLAG_BAKEOFF_NB = "HEARTH_NB_MODEL_BAKEOFF_ENABLED"
_FLAG_EXTENDED = "HEARTH_NB_BAKEOFF_EXTENDED_CANDIDATES_ENABLED"

# Models already pulled on David's Mac; larger candidates need Product sign-off.
_APPROVED_TAGS = frozenset({LLAMA32_BASE_MODEL, GPT_OSS_20B_MODEL})


@dataclass(frozen=True, slots=True)
class BakeoffModelSpec:
    tag: str
    download_gib: float
    min_ram_gib: int
    license_note: str
    mac_dec_2026_tested: bool


# Mac bake-off (3 Dec 2026); see docs/model-bakeoff-results.md.
_CATALOG: tuple[BakeoffModelSpec, ...] = (
    BakeoffModelSpec(
        tag=LLAMA32_BASE_MODEL,
        download_gib=LLAMA32_DOWNLOAD_GIB,
        min_ram_gib=8,
        license_note="Llama 3.2 Community License",
        mac_dec_2026_tested=True,
    ),
    BakeoffModelSpec(
        tag=GPT_OSS_20B_MODEL,
        download_gib=GPT_OSS_DOWNLOAD_GIB,
        min_ram_gib=RAM_GIB_FOR_GPT_OSS,
        license_note="Apache-2.0",
        mac_dec_2026_tested=True,
    ),
    BakeoffModelSpec(
        tag="qwen3.5:9b",
        download_gib=7.6,
        min_ram_gib=16,
        license_note="Apache-2.0",
        mac_dec_2026_tested=True,
    ),
    BakeoffModelSpec(
        tag="qwen3.5:35b",
        download_gib=21.0,
        min_ram_gib=32,
        license_note="Apache-2.0",
        mac_dec_2026_tested=True,
    ),
    BakeoffModelSpec(
        tag="gemma4:26b",
        download_gib=16.0,
        min_ram_gib=32,
        license_note="Gemma Terms of Use",
        mac_dec_2026_tested=True,
    ),
)

_CATALOG_BY_TAG: dict[str, BakeoffModelSpec] = {s.tag: s for s in _CATALOG}


def nb_model_bakeoff_enabled() -> bool:
    """When true, ``hearth-model-bakeoff.sh`` runs the shared harness on engine nb."""
    return is_flag_enabled(_FLAG_BAKEOFF_NB)


def bakeoff_extended_candidates_enabled() -> bool:
    """When false, CLI model lists are limited to llama3.2 and gpt-oss:20b."""
    return is_flag_enabled(_FLAG_EXTENDED)


def catalog_for_tag(tag: str) -> BakeoffModelSpec | None:
    return _CATALOG_BY_TAG.get(tag.strip())


def ram_tier_install_model(ram_gb: int) -> str:
    """Install-time default *base* tag from RAM (unchanged HEA-46 policy)."""
    return default_base_ollama_model_for_ram(ram_gb)


def plan_bakeoff_model_tags(models: list[str], baseline_model: str) -> list[str]:
    """Tags to run: ``--models`` plus ``--baseline-model`` when it is not already listed."""
    ordered = list(dict.fromkeys(models))
    base = baseline_model.strip()
    if base and base not in ordered:
        ordered.insert(0, base)
    return ordered


def filter_planned_bakeoff_model_tags(
    models: list[str],
    baseline_model: str,
) -> tuple[list[str], list[str]]:
    """Filter the full planned set (candidates and baseline) through the catalog gate."""
    return filter_bakeoff_model_tags(plan_bakeoff_model_tags(models, baseline_model))


def filter_bakeoff_model_tags(models: list[str]) -> tuple[list[str], list[str]]:
    """Return (allowed, rejected) model tags for a bake-off run."""
    allowed: list[str] = []
    rejected: list[str] = []
    extended = bakeoff_extended_candidates_enabled()
    for raw in models:
        tag = raw.strip()
        if not tag:
            continue
        if tag in _APPROVED_TAGS:
            allowed.append(tag)
            continue
        if not extended:
            rejected.append(f"{tag} (needs {_FLAG_EXTENDED} or Product sign-off)")
            continue
        if catalog_for_tag(tag) is None:
            rejected.append(f"{tag} (not in committed bake-off catalog)")
            continue
        allowed.append(tag)
    return allowed, rejected

