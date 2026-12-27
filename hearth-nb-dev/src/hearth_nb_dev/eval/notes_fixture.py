"""Hermetic Apple Notes fixtures for shared eval cases (HEA-232)."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime, timedelta, timezone
from typing import Any
from unittest.mock import patch

from hearth_nb.tools import apple_notes


_assert_bootstrap_filters = None
_read_guard = None


def _row(item: Mapping[str, Any], now: datetime) -> dict[str, str]:
    body = str(item.get("body") or item.get("text") or "")
    snippet = str(item.get("snippet") or body[:180])
    return {
        "id": str(item.get("id") or item.get("note_id") or "1"),
        "title": str(item.get("title") or "Untitled"),
        "snippet": snippet,
        "body": body,
        "folder": str(item.get("folder") or "Notes"),
        "modified_date": (
            (now - timedelta(days=int(item["modified_days_ago"]))).isoformat()
            if "modified_days_ago" in item else str(item.get("modified_date") or "2026-12-08T12:00:00+00:00")
        ),
    }


def apply_notes_eval_fixture(meta: Mapping[str, Any] | None) -> bool:
    global _assert_bootstrap_filters, _read_guard
    if not meta:
        return False
    raw = meta.get("notes_eval_messages")
    if not raw:
        return False
    now = datetime.now(timezone.utc)
    rows = tuple(_row(item, now) for item in raw if isinstance(item, dict))
    raw_perm = str(meta.get("notes_eval_permission") or "granted")
    permission = "denied" if raw_perm == "denied" else "granted"
    apple_notes.set_apple_notes_fixture_for_tests(rows, permission=permission)
    if forbidden_ids := meta.get("notes_eval_forbidden_read_ids"):
        read_note = apple_notes.read_apple_note_text

        def read_checked(note_id: str, *, require_complete: bool = False) -> dict[str, Any]:
            if note_id in forbidden_ids:
                raise AssertionError(f"Unexpected read of excluded fixture note {note_id!r}.")
            return read_note(note_id, require_complete=require_complete)

        _read_guard = patch.object(apple_notes, "read_apple_note_text", read_checked)
        _read_guard.start()
    if meta.get("notes_eval_assert_bootstrap_filters"):
        from hearth_nb.memory import bootstrap

        expected = {f"{row['title'][:150]}\n{row['snippet'][:400]}" for row in rows}
        seen = set()
        source_text = bootstrap._source_text

        def track(text: str) -> str:
            evidence = source_text(text)
            if text in expected and not evidence:
                seen.add(text)
            return evidence

        fixture = patch.object(bootstrap, "_source_text", track)
        fixture.start()

        def verify() -> None:
            fixture.stop()
            if seen != expected:
                raise AssertionError("The memory bootstrap did not filter every expected Notes row.")

        _assert_bootstrap_filters = verify
    return True


def clear_notes_eval_fixture() -> None:
    global _assert_bootstrap_filters, _read_guard
    apple_notes.reset_apple_notes_fixture_for_tests()
    if _read_guard is not None:
        _read_guard.stop()
        _read_guard = None
    verify, _assert_bootstrap_filters = _assert_bootstrap_filters, None
    if verify:
        verify()
