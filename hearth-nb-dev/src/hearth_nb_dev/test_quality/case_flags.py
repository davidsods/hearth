"""Per-case nb feature flags for the shared eval harness (metadata.flag)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any


def apply_nb_case_feature_flags(meta: Mapping[str, Any] | None) -> dict[str, str | None]:
    """Turn on ``metadata.flag`` and per-case Ollama/history env for one eval row."""
    backup: dict[str, str | None] = {}
    if not meta:
        return backup
    flag = meta.get("flag")
    if isinstance(flag, str) and flag.strip():
        key = flag.strip()
        backup[key] = os.environ.get(key)
        os.environ[key] = "1"
    for env_key, meta_key in (
        ("HEARTH_OLLAMA_MODEL", "ollama_model"),
        ("HEARTH_OLLAMA_REASONING_EFFORT", "reasoning_effort"),
    ):
        raw = meta.get(meta_key)
        if raw is None or str(raw).strip() == "":
            continue
        backup[env_key] = os.environ.get(env_key)
        os.environ[env_key] = str(raw).strip()
    if meta.get("nb_history_seed"):
        for hist_flag in ("HEARTH_NB_HISTORY_ENABLED", "HEARTH_NB_THREAD_HISTORY_ENABLED"):
            backup[hist_flag] = os.environ.get(hist_flag)
            os.environ[hist_flag] = "1"
    for key, value in meta.items():
        if not isinstance(key, str) or not key.startswith("HEARTH_NB_"):
            continue
        if value is None or str(value).strip() == "":
            continue
        backup.setdefault(key, os.environ.get(key))
        os.environ[key] = str(value).strip()
    return backup


def restore_nb_case_feature_flags(backup: Mapping[str, str | None] | None) -> None:
    if not backup:
        return
    for key, previous in backup.items():
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
