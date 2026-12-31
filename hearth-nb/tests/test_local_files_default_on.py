"""Local search must stay within folders the user made available."""

import asyncio
from pathlib import Path

import pytest

from hearth_nb.tools.file_search import SearchLocalFilesTool


def _snapshot(root: Path) -> dict[Path, str | bytes | Path]:
    entries: dict[Path, str | bytes | Path] = {}
    value: str | bytes | Path
    for path in root.rglob("*"):
        if path.is_symlink():
            value = path.readlink()
        elif path.is_file():
            value = path.read_bytes()
        else:
            value = "directory"
        entries[path.relative_to(root)] = value
    return entries


def test_local_search_requires_an_allowed_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, save_connected_folder
) -> None:
    root = tmp_path.resolve() / "sources"
    allowed = root / "allowed"
    allowed.mkdir(parents=True)
    inside = allowed / "budget-summary.txt"
    inside.write_text("Synthetic summary", encoding="utf-8")
    outside = root / "budget-private.txt"
    outside.write_text("Synthetic private file", encoding="utf-8")
    escape = allowed / "budget-escape.txt"
    escape.symlink_to(outside)
    before = _snapshot(root)

    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.chdir(root)
    monkeypatch.setenv("HOME", str(root))
    monkeypatch.setenv("USERPROFILE", str(root))
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HEARTH_NB_FILE_SEARCH_ENABLED", "1")
    monkeypatch.delenv("HEARTH_FILE_SEARCH_ROOTS", raising=False)
    search = SearchLocalFilesTool()

    unconfigured = asyncio.run(search.execute(query="budget"))
    assert "Connect a folder in Connections" in unconfigured
    assert outside.name not in unconfigured
    assert inside.name not in unconfigured
    assert _snapshot(root) == before

    save_connected_folder(allowed)
    found = asyncio.run(search.execute(query="budget"))
    assert inside.name in found
    assert outside.name not in found
    assert escape.name not in found
    assert _snapshot(root) == before

    monkeypatch.setenv("HEARTH_NB_FILE_SEARCH_ENABLED", "false")
    disabled = asyncio.run(search.execute(query="budget"))
    assert "Local file search is disabled" in disabled
    assert inside.name not in disabled
    assert _snapshot(root) == before
