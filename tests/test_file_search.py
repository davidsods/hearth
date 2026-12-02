"""File search: portable walk backend and sanitization."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_daemon.tools.file_search import (
    format_file_hits,
    search_files,
    set_file_search_backend_for_tests,
)
from hearth_daemon.tools.sanitize import sanitize_search_term


@pytest.fixture(autouse=True)
def _reset_backend() -> None:
    set_file_search_backend_for_tests(None)
    yield
    set_file_search_backend_for_tests(None)


def test_sanitize_search_term_strips_metacharacters() -> None:
    assert sanitize_search_term("hello; rm -rf /") == "hello rm -rf "
    assert sanitize_search_term('foo"bar`') == "foobar"


def test_walk_search_finds_files(tmp_path: Path) -> None:
    (tmp_path / "notes-budget.txt").write_text("x", encoding="utf-8")
    (tmp_path / "other.md").write_text("y", encoding="utf-8")
    sub = tmp_path / "subdir"
    sub.mkdir()
    (sub / "budget-2025.pdf").write_text("z", encoding="utf-8")

    hits = search_files("budget", roots=[tmp_path], limit=10)
    names = {h.path.name for h in hits}
    assert "notes-budget.txt" in names
    assert "budget-2025.pdf" in names
    assert all(h.backend == "walk" for h in hits)
    text = format_file_hits(hits)
    assert "Found" in text


def test_empty_query_returns_nothing(tmp_path: Path) -> None:
    assert search_files(";;;", roots=[tmp_path]) == []


def test_walk_search_respects_entry_cap(tmp_path: Path) -> None:
    from hearth_daemon.tools.file_search import (
        set_walk_search_limits_for_tests,
    )

    for i in range(30):
        (tmp_path / f"needle-file-{i}.txt").write_text("x", encoding="utf-8")
    (tmp_path / "noise.txt").write_text("y", encoding="utf-8")

    set_walk_search_limits_for_tests(max_wall_sec=30.0, max_entries=5)
    try:
        hits = search_files("needle", roots=[tmp_path], limit=10)
    finally:
        set_walk_search_limits_for_tests(max_wall_sec=None, max_entries=None)

    assert len(hits) <= 5