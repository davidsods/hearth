"""Hermetic Apple Notes fixtures for shared eval cases (HEA-232)."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from hearth_nb.tools.apple_notes import (
    reset_apple_notes_fixture_for_tests,
    set_apple_notes_fixture_for_tests,
)


def _row(item: Mapping[str, Any]) -> dict[str, str]:
    body = str(item.get("body") or item.get("text") or "")
    snippet = str(item.get("snippet") or body[:180])
    return {
        "id": str(item.get("id") or item.get("note_id") or "1"),
        "title": str(item.get("title") or "Untitled"),
        "snippet": snippet,
        "body": body,
        "folder": str(item.get("folder") or "Notes"),
        "modified_date": str(item.get("modified_date") or "2026-12-08T12:00:00+00:00"),
    }


def apply_notes_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    if not meta:
        return False
    raw = meta.get("notes_eval_messages")
    if not raw:
        return False
    rows = tuple(_row(item) for item in raw if isinstance(item, dict))
    raw_perm = str(meta.get("notes_eval_permission") or "granted")
    permission = "denied" if raw_perm == "denied" else "granted"
    set_apple_notes_fixture_for_tests(rows, permission=permission)
    return True


def clear_notes_eval_fixture() -> None:
    reset_apple_notes_fixture_for_tests()