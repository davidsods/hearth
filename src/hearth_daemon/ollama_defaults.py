"""Default local Ollama model selection from installed RAM (Mac install + daemon)."""

from __future__ import annotations

import os
import re
import subprocess
from typing import Literal

ReasoningEffort = Literal["low", "medium", "high"]

LLAMA32_BASE_MODEL = "llama3.2"
LLAMA32_SMALL_MODEL = "llama3.2:1b"
GPT_OSS_20B_MODEL = "gpt-oss:20b"

RAM_GIB_FOR_GPT_OSS = 24

GPT_OSS_DOWNLOAD_GIB = 13.0
LLAMA32_DOWNLOAD_GIB = 2.0
LLAMA32_1B_DOWNLOAD_GIB = 1.3

_HEARTH_VARIANT_PREFIX = "hearth-"


def default_base_ollama_model_for_ram(ram_gb: int) -> str:
    """Pick the default Ollama *base* tag from physical RAM (GiB)."""
    if ram_gb >= RAM_GIB_FOR_GPT_OSS:
        return GPT_OSS_20B_MODEL
    return LLAMA32_BASE_MODEL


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
    """Map ``hearth-llama3.2`` / ``hearth-gpt-oss-20b`` back to an Ollama base tag."""
    name = variant_name.strip()
    if not name.startswith(_HEARTH_VARIANT_PREFIX):
        return name
    rest = name[len(_HEARTH_VARIANT_PREFIX) :]
    if rest.startswith("gpt-oss-"):
        tag = rest[len("gpt-oss-") :]
        return f"gpt-oss:{tag}" if tag else GPT_OSS_20B_MODEL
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


def default_reasoning_effort_for_model(
    model_name: str,
    *,
    explicit_effort: str | None = None,
) -> str | None:
    """gpt-oss defaults to ``low`` when effort is unset; other models get none."""
    if explicit_effort is not None and str(explicit_effort).strip() != "":
        return str(explicit_effort).strip()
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


def default_ollama_model_for_settings() -> str:
    """Daemon Settings default when ``HEARTH_OLLAMA_MODEL`` is unset (pydantic default_factory)."""
    ram = detect_physical_ram_gib()
    return default_base_ollama_model_for_ram(ram)


_PULL_FAIL_RE = re.compile(r"(?i)(pull|download|disk|space|no space|not enough)")


def pull_failure_looks_retriable(stderr: str) -> bool:
    """Heuristic: treat pull/disk errors as candidates for llama3.2 fallback."""
    return bool(_PULL_FAIL_RE.search(stderr))


class OllamaPullError(RuntimeError):
  def __init__(self, model: str, stderr: str) -> None:
      self.model = model
      self.stderr = stderr
      super().__init__(f"ollama pull {model} failed: {stderr.strip() or 'unknown error'}")