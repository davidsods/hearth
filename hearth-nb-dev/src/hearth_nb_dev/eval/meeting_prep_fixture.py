"""Hermetic notebook seed data for meeting prep eval cases (HEA-233)."""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from unittest.mock import patch

from hearth_nb.meeting_prep import seed_meeting_prep_eval_fixtures


def apply_meeting_prep_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    notes = meta.get("meeting_prep_eval_notes")
    people = meta.get("meeting_prep_eval_people")
    if not notes and not people:
        return False
    raw_dir = os.environ.get("HEARTH_DATA_DIR")
    if not raw_dir:
        # Shared nb eval seeds into the runtime data_dir inside agent_entry.
        return True
    data_dir = Path(raw_dir).expanduser()
    data_dir.mkdir(parents=True, exist_ok=True)
    seed_meeting_prep_eval_fixtures(
        data_dir=data_dir,
        notes=[str(n) for n in notes] if isinstance(notes, list) else None,
        people=[p for p in people if isinstance(p, dict)] if isinstance(people, list) else None,
    )
    return True


def clear_meeting_prep_eval_fixture() -> None:
    """Notebook rows are per-run data_dir; nothing global to reset."""


def meeting_prep_apple_note_fixture(meta: Mapping[str, Any]):
    """Return a patch for a single synthetic Apple Notes read."""
    if not meta.get("meeting_prep_eval_apple_note"):
        return None

    def read_note(arguments: dict[str, Any]) -> dict[str, Any]:
        if arguments != {"id": "x-coredata://TEST/ICNote/p1"}:
            raise AssertionError("Unexpected Apple Notes request in meeting prep eval")
        return {"text": "Synthetic meeting note.", "truncated": False}

    return patch("hearth_nb.tools.apple_notes._invoke", side_effect=read_note)
