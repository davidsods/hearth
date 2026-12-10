"""Hermetic notebook seed data for meeting prep eval cases (HEA-233)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from hearth_nb.meeting_prep import seed_meeting_prep_eval_fixtures


def apply_meeting_prep_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    notes = meta.get("meeting_prep_eval_notes")
    people = meta.get("meeting_prep_eval_people")
    if not notes and not people:
        return False
    data_dir = Path(os.environ.get("HEARTH_DATA_DIR") or "/tmp/hearth-meeting-prep-eval").expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    os.environ["HEARTH_DATA_DIR"] = str(data_dir)
    seed_meeting_prep_eval_fixtures(
        data_dir=data_dir,
        notes=[str(n) for n in notes] if isinstance(notes, list) else None,
        people=[p for p in people if isinstance(p, dict)] if isinstance(people, list) else None,
    )
    return True


def clear_meeting_prep_eval_fixture() -> None:
    """Notebook rows are per-run data_dir; nothing global to reset."""