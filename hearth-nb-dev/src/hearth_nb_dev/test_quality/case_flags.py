"""Per-case nb feature flags for the shared eval harness (metadata.flag)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from typing import Any


def apply_nb_case_feature_flags(meta: Mapping[str, Any] | None) -> dict[str, str | None]:
    """Turn on ``metadata.flag`` for one eval case; return env backup for teardown."""
    backup: dict[str, str | None] = {}
    if not meta:
        return backup
    flag = meta.get("flag")
    if not isinstance(flag, str) or not flag.strip():
        return backup
    key = flag.strip()
    backup[key] = os.environ.get(key)
    os.environ[key] = "1"
    return backup


def restore_nb_case_feature_flags(backup: Mapping[str, str | None] | None) -> None:
    if not backup:
        return
    for key, previous in backup.items():
        if previous is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = previous
