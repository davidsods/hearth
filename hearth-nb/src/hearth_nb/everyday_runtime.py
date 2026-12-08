"""HEARTH_NB_EVERYDAY_ENABLED gate and local zone for everyday compute."""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from hearth_nb.everyday import local_zone_for, resolve_everyday, system_local_zone


HEARTH_NB_EVERYDAY_ENABLED_ENV = "HEARTH_NB_EVERYDAY_ENABLED"


def nb_everyday_enabled() -> bool:
    """True only when ``HEARTH_NB_EVERYDAY_ENABLED`` is ``1``, ``true``, ``yes``, or ``on``."""
    raw = os.environ.get(HEARTH_NB_EVERYDAY_ENABLED_ENV)
    if raw is None or not str(raw).strip():
        return False
    return str(raw).strip().lower() in {"1", "true", "yes", "on"}


def everyday_matches_user_text(user_text: str, *, data_dir: Path | None = None) -> bool:
    """True when ``resolve_everyday`` would handle this turn (intent routing only)."""
    if not nb_everyday_enabled():
        return False
    return resolve_everyday(user_text.strip(), now=everyday_now_for_data_dir(data_dir)) is not None


def everyday_now_for_data_dir(data_dir: Path | None = None) -> datetime:
    memory = None
    if data_dir is not None:
        from hearth_nb.document_memory import hearth_db_store

        memory = hearth_db_store(data_dir)
    zone = local_zone_for(memory)
    return datetime.now(zone if isinstance(zone, ZoneInfo) else system_local_zone())


def try_resolve_everyday(user_text: str, *, data_dir: Path | None) -> Any | None:
    if not nb_everyday_enabled():
        return None
    return resolve_everyday(user_text.strip(), now=everyday_now_for_data_dir(data_dir))