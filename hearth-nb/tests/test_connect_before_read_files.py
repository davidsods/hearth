"""Exercise file reads, searches and comparisons against a saved Connections selection."""

import asyncio
import json
from pathlib import Path

import pytest

from hearth_nb import connection_scopes
from hearth_nb.app import load_settings
from hearth_nb.file_read_turn import try_file_read_turn
from hearth_nb.settings import reload_settings
from hearth_nb.tools.file_search import SearchLocalFilesTool


def _snapshot(root: Path) -> dict:
    return {
        path.relative_to(root): (
            ("link", path.readlink()) if path.is_symlink() else
            ("file", path.read_bytes(), path.stat().st_mtime_ns, path.stat().st_ino)
            if path.is_file() else ("directory", path.stat().st_ino)
        )
        for path in root.rglob("*")
    }


@pytest.fixture
def sources(tmp_path, monkeypatch):
    for name, value in {
        "HOME": str(tmp_path),
        "XDG_CONFIG_HOME": str(tmp_path / "config"),
        "HEARTH_DATA_DIR": str(tmp_path / "data"),
        "HEARTH_OLLAMA_BASE_URL": "http://127.0.0.1:11434/v1",
        "HEARTH_NB_FILE_READ": "1",
        "HEARTH_NB_DOCUMENT_QA_ENABLED": "1",
        "HEARTH_NB_FILE_SEARCH_ENABLED": "1",
        "HEARTH_NB_CONNECTION_SCOPES": "0",
    }.items():
        monkeypatch.setenv(name, value)
    root = tmp_path.resolve() / "sources"
    connected = root / "connected"
    connected.mkdir(parents=True)
    inside = connected / "report.txt"
    inside.write_text("Spruce marker: connected report.", encoding="utf-8")
    outside = root / "private.txt"
    outside.write_text("Spruce marker: private report.", encoding="utf-8")
    escape = connected / "escape.txt"
    escape.symlink_to(outside)
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(root))
    data = tmp_path / "data"
    data.mkdir()
    saved = data / "connection-scopes.json"
    info = connected.stat()
    selection = {"path": str(connected), "device": info.st_dev, "inode": info.st_ino}
    return root, inside, outside, escape, saved, selection


def test_file_read_requires_a_connected_folder(sources):
    root, inside, outside, escape, saved, selection = sources
    before = _snapshot(root)
    reload_settings()
    settings = load_settings()

    def ask(prompt):
        return asyncio.run(try_file_read_turn(prompt, settings=settings, chat_id="740"))

    for prompt in ("Read report.txt", f"Read {inside.as_posix()}"):
        refused = ask(prompt)
        assert refused.reply is not None
        assert "Connect a folder in Connections" in refused.reply
        assert refused.view is None and not refused.searched
    assert _snapshot(root) == before

    saved.write_text(json.dumps({"folders": [selection]}), encoding="utf-8")
    opened = ask("Open report.txt")
    assert "opened it" in opened.reply and opened.searched
    read = ask(f"Read {inside.as_posix()}")
    assert read.view is not None and "Spruce marker: connected report." in read.view.excerpt
    for blocked in (outside, escape):
        refused = ask(f"Read {blocked.as_posix()}")
        assert "outside" in refused.reply and refused.view is None
    assert _snapshot(root) == before

    saved.write_text("{}", encoding="utf-8")
    refused = ask("Read report.txt")
    assert "Connect a folder in Connections" in refused.reply
    assert refused.view is None and not refused.searched
    assert _snapshot(root) == before


def test_file_search_requires_a_connected_folder(sources):
    root, inside, outside, escape, saved, selection = sources
    before = _snapshot(root)
    search = SearchLocalFilesTool()
    reload_settings()

    def find():
        return asyncio.run(search.execute(query="spruce"))

    assert "Connect a folder in Connections" in find()
    assert _snapshot(root) == before

    saved.write_text(json.dumps({"folders": [selection]}), encoding="utf-8")
    found = find()
    assert inside.name in found and "Spruce marker: connected report." in found
    assert outside.name not in found and escape.name not in found
    assert "Spruce marker: private report." not in found
    assert _snapshot(root) == before

    stale = {**selection, "inode": selection["inode"] + 1}
    for state in ({"folders": [stale]}, {}):
        saved.write_text(json.dumps(state), encoding="utf-8")
        assert "Connect a folder in Connections" in find()
        assert _snapshot(root) == before


def test_file_compare_requires_a_connected_folder(sources, monkeypatch):
    root, inside, outside, escape, saved, selection = sources
    revised = inside.with_name("revised.txt")
    revised.write_text("Spruce marker: revised report.", encoding="utf-8")
    before = _snapshot(root)
    monkeypatch.setenv("HEARTH_FILE_COMPARE", "1")
    reload_settings()
    settings = load_settings()

    def ask(prompt):
        return asyncio.run(try_file_read_turn(prompt, settings=settings, chat_id="740"))

    prompt = "Compare report.txt and revised.txt"
    refused = ask(prompt)
    assert refused.reply == connection_scopes.NO_CONNECTED_FOLDERS and not refused.searched
    assert _snapshot(root) == before

    saved.write_text(json.dumps({"folders": [selection]}), encoding="utf-8")
    compared = ask(prompt)
    assert compared.searched
    assert "connected report." in compared.reply and "revised report." in compared.reply
    for blocked in (outside, escape):
        assert "outside" in ask(f'Compare report.txt and "{blocked}"').reply
    assert "couldn't find a file called private.txt" in ask("Compare report.txt and private.txt").reply
    assert _snapshot(root) == before

    saved.write_text("{}", encoding="utf-8")
    refused = ask(prompt)
    assert refused.reply == connection_scopes.NO_CONNECTED_FOLDERS and not refused.searched
    assert _snapshot(root) == before
