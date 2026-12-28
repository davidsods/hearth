"""Default local Ollama model selection (MVP: Qwen 4 35B-A3B targeting 48 GB+ Macs)."""

from __future__ import annotations

import functools
import os
import subprocess
from typing import Literal

ReasoningEffort = Literal["none", "low", "medium", "high"]

QWEN4_BASE_MODEL = "qwen4:35b-a3b"
QWEN4_DOWNLOAD_GIB = 36.0
RAM_GIB_FOR_QWEN4 = 48

NANBEIGE_BASE_MODEL = "nanbeige/Nanbeige4.3-3B:q6_k"
NANBEIGE_DOWNLOAD_GIB = 3.7

LLAMA32_BASE_MODEL = "llama3.2"
LLAMA32_SMALL_MODEL = "llama3.2:1b"
GPT_OSS_20B_MODEL = "gpt-oss:20b"
RAM_GIB_FOR_GPT_OSS = 24

GPT_OSS_DOWNLOAD_GIB = 13.0
LLAMA32_DOWNLOAD_GIB = 2.0
LLAMA32_1B_DOWNLOAD_GIB = 1.3

_HEARTH_VARIANT_PREFIX = "hearth-"
_NANBEIGE_VARIANT_QUANT = "-q6_k"


def hearth_variant_name_for_base(base_model: str) -> str:
    """Derive the Hearth Modelfile variant tag from a base model name."""
    safe = base_model.replace("/", "-").replace(":", "-")
    return f"{_HEARTH_VARIANT_PREFIX}{safe}"


def default_base_ollama_model_for_ram(ram_gb: int) -> str:
    """Use Qwen 4 on Macs with at least 48 GiB; unknown RAM uses Nanbeige."""
    return QWEN4_BASE_MODEL if ram_gb >= RAM_GIB_FOR_QWEN4 else NANBEIGE_BASE_MODEL


def resolve_default_base_ollama_model(
    *,
    ram_gb: int,
    explicit_model: str | None = None,
    explicit_base_model: str | None = None,
) -> str:
    """
    Default base model for install/pull when the user has not pinned a runtime model.

    ``HEARTH_OLLAMA_MODEL`` (``explicit_model``) and ``HEARTH_OLLAMA_BASE_MODEL``
    (``explicit_base_model``) always win when non-empty.
    """
    if explicit_model and explicit_model.strip():
        stripped = explicit_model.strip()
        if stripped.startswith(_HEARTH_VARIANT_PREFIX):
            return base_model_from_hearth_variant(stripped)
        return stripped
    if explicit_base_model and explicit_base_model.strip():
        return explicit_base_model.strip()
    return default_base_ollama_model_for_ram(ram_gb)


def base_model_from_hearth_variant(variant_name: str) -> str:
    """Map Hearth Modelfile variants back to an Ollama base tag."""
    name = variant_name.strip()
    if not name.startswith(_HEARTH_VARIANT_PREFIX):
        return name
    rest = name[len(_HEARTH_VARIANT_PREFIX) :]
    if rest.startswith("qwen4-"):
        tag = rest[len("qwen4-") :]
        return f"qwen4:{tag}" if tag else QWEN4_BASE_MODEL
    if rest.startswith("gpt-oss-"):
        tag = rest[len("gpt-oss-") :]
        return f"gpt-oss:{tag}" if tag else GPT_OSS_20B_MODEL
    if rest.startswith("nanbeige-") and rest.endswith(_NANBEIGE_VARIANT_QUANT):
        middle = rest[len("nanbeige-") : -len(_NANBEIGE_VARIANT_QUANT)]
        return f"nanbeige/{middle}:q6_k"
    if rest.endswith("-1b"):
        return f"{rest[:-3]}:1b"
    return rest


def is_gpt_oss_model(model_name: str) -> bool:
    """True for gpt-oss base tags and Hearth variants derived from them."""
    name = model_name.strip().lower()
    if name.startswith("gpt-oss"):
        return True
    if name.startswith("hearth-gpt-oss"):
        return True
    return base_model_from_hearth_variant(model_name).lower().startswith("gpt-oss")


def canonical_ollama_model_tag(model_name: str) -> str:
    """Normalize default Ollama registry/library prefixes to local tag form."""
    tag = model_name.strip().lower()
    for prefix in ("registry.ollama.ai/library/", "library/"):
        if tag.startswith(prefix):
            tag = tag[len(prefix):]
            break
    if ":" not in tag.rsplit("/", 1)[-1]:
        tag += ":latest"
    return tag


def is_qwen4_model(model_name: str) -> bool:
    """True for Qwen 4 base tags and Hearth variants derived from them."""
    name = canonical_ollama_model_tag(model_name).rsplit("/", 1)[-1].split(":", 1)[0]
    return name in {"qwen4", "hearth-qwen4"} or name.startswith("hearth-qwen4-")


def is_nanbeige_model(model_name: str) -> bool:
    """True for Nanbeige base tags and Hearth variants derived from them."""
    name = model_name.strip().lower()
    if name.startswith("nanbeige"):
        return True
    if name.startswith("hearth-nanbeige"):
        return True
    return base_model_from_hearth_variant(model_name).lower().startswith("nanbeige")


def _uses_no_thinking_default(model_name: str) -> bool:
    return is_qwen4_model(model_name) or is_nanbeige_model(model_name)


def should_disable_thinking(model_name: str, reasoning_effort: str | None = None) -> bool:
    """True when native Ollama /api/chat requests should send ``think: false``."""
    if reasoning_effort is not None:
        return str(reasoning_effort).strip().lower() == "none"
    return _uses_no_thinking_default(model_name)


def default_reasoning_effort_for_model(
    model_name: str,
    *,
    explicit_effort: str | None = None,
) -> str | None:
    """Qwen 4 and Nanbeige use ``none`` (no thinking); gpt-oss defaults to ``low`` when unset."""
    if explicit_effort is not None:
        raw = str(explicit_effort).strip()
        lowered = raw.lower()
        if lowered in {"off", "false", "0"}:
            return None
        if lowered == "none":
            return "none" if _uses_no_thinking_default(model_name) else None
        if raw:
            return raw
    if _uses_no_thinking_default(model_name):
        return "none"
    if is_gpt_oss_model(model_name):
        return "low"
    return None


def ollama_model_from_env() -> str | None:
    value = os.environ.get("HEARTH_OLLAMA_MODEL", "").strip()
    return value or None


def ollama_base_model_from_env() -> str | None:
    value = os.environ.get("HEARTH_OLLAMA_BASE_MODEL", "").strip()
    return value or None


def ollama_reasoning_effort_from_env() -> str | None:
    if "HEARTH_OLLAMA_REASONING_EFFORT" not in os.environ:
        return None
    value = os.environ.get("HEARTH_OLLAMA_REASONING_EFFORT", "").strip()
    return value or None


def configured_model_is_qwen4() -> bool:
    """Whether the runtime model, set by name or picked from installed RAM, is Qwen 4."""
    return is_qwen4_model(
        ollama_model_from_env() or ollama_base_model_from_env() or default_base_ollama_model_for_ram(_physical_ram_gib())
    )


@functools.cache
def _physical_ram_gib() -> int:
    return detect_physical_ram_gib()


def detect_physical_ram_gib() -> int:
    """Installed RAM in GiB (macOS ``hw.memsize``); 0 when unknown."""
    try:
        raw = subprocess.check_output(
            ["sysctl", "-n", "hw.memsize"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        mem_bytes = int(raw)
        return mem_bytes // 1024 // 1024 // 1024
    except (OSError, ValueError, subprocess.SubprocessError):
        return 0
