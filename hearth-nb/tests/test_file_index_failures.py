"""Honest forget-folder replies and per-file / per-folder failure isolation."""

import os
from pathlib import Path

import pytest

from hearth_nb.documents import file_index as index
from hearth_nb.settings import reload_settings
from hearth_nb.store.db import reset_hearth_db_cache_for_tests


class Fake:
    def embed(self, texts, *, query=False):
        if any("poison" in text for text in texts):
            raise ValueError("Local Ollama request failed")
        return [[1, 0] for _ in texts]

    def quote(self, query, passages, model):
        for number, passage in enumerate(passages, 1):
            if "cat" in passage.text:
                return {"source": number, "quote": passage.text}
        return {"source": 0, "quote": ""}


@pytest.fixture
def run(tmp_path, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    monkeypatch.setenv(index.FLAG, "1")
    monkeypatch.setattr(index, "Ollama", Fake)
    reload_settings()
    reset_hearth_db_cache_for_tests()
    return lambda command, value: index.run_command(tmp_path, "", command, str(value))


def make(folder: Path, name: str = "note.txt", text: str = "A cat is allowed.") -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    (folder / name).write_text(text)
    return folder


def roots(tmp_path: Path) -> list[str]:
    with index.open_index(tmp_path) as db:
        return [row[0] for row in db.execute("SELECT path FROM indexed_folder ORDER BY path")]


def down(self, texts, *, query=False):
    raise ConnectionRefusedError


def test_forget_normalises_path_and_case(tmp_path, run):
    folder = make(tmp_path.resolve() / "Docs")
    for spelled in ("~/Docs/", f"{folder}/../Docs", str(folder).replace("Docs", "dOCS")):
        run("index-folder", folder)
        # On a case-sensitive disk the case variant does not exist, so it still matches.
        assert run(index.FORGET, spelled) == "That folder is no longer indexed."
        assert roots(tmp_path) == []
    run("index-folder", folder)
    assert "nothing was removed" in run(index.FORGET, tmp_path / "Other")
    assert "nothing was removed" in run(index.FORGET, tmp_path / ".hidden")
    assert roots(tmp_path) == [str(folder)]


def test_forget_reports_covering_parent(tmp_path, run):
    parent = make(tmp_path.resolve() / "docs")
    child = make(parent / "child")
    run("index-folder", parent)
    reply = run(index.FORGET, child)
    assert "nothing was removed" in reply and f"{index.FORGET} {parent}" in reply
    run("index-folder", child)
    reply = run(index.FORGET, child)
    assert "still searchable" in reply and f"{index.FORGET} {parent}" in reply
    assert roots(tmp_path) == [str(parent)]


@pytest.mark.parametrize("replacement", ["file", "symlink", "loop"])
def test_replaced_root_does_not_break_search(tmp_path, run, replacement):
    base = tmp_path.resolve()
    good = make(base / "good")
    bad = make(base / "bad", text="Stale words.")
    run("index-folder", good)
    run("index-folder", bad)
    (bad / "note.txt").unlink()
    bad.rmdir()
    if replacement == "file":
        bad.write_text("not a folder")
    else:
        bad.symlink_to(good if replacement == "symlink" else bad)
    reply = run(index.SEARCH, "cat?")
    assert "Source: note.txt" in reply and f"{index.FORGET} {bad}" in reply
    with index.open_index(tmp_path) as db:
        query = "SELECT 1 FROM indexed_passage WHERE folder = ?"
        assert db.execute(query, (str(bad),)).fetchone() is None
    assert run(index.FORGET, bad) == "That folder is no longer indexed."
    assert roots(tmp_path) == [str(good)]


@pytest.mark.skipif(os.geteuid() == 0, reason="root ignores permissions")
@pytest.mark.parametrize("target, mode", [("sub", 0), ("sub", 0o400), ("sub/note.txt", 0), (".", 0)])
def test_unreadable_item_is_skipped_and_reported(tmp_path, run, target, mode):
    folder = make(tmp_path.resolve() / "docs", "ok.txt")
    make(folder / "sub", text="Other words.")
    (folder / "sub" / "deeper").mkdir()
    other = make(tmp_path.resolve() / "other")
    run("index-folder", folder)
    run("index-folder", other)
    locked = folder / target
    original = locked.stat().st_mode
    # Changing the file itself also changes its stamp, so it is re-read.
    locked.chmod(mode)
    try:
        reply = run(index.SEARCH, "cat?")
        assert "Source:" in reply and f"{index.FORGET} {folder}" in reply
        assert f"{index.FORGET} {other}" not in reply
    finally:
        locked.chmod(original)


def test_file_deleted_during_listing_or_failing_to_embed(tmp_path, run, monkeypatch):
    folder = make(tmp_path.resolve() / "docs")
    make(folder, "gone.txt")
    make(folder, "bad.txt", "poison")
    lstat = Path.lstat

    def vanish(path):
        if path.name == "gone.txt":
            raise FileNotFoundError(path)
        return lstat(path)

    monkeypatch.setattr(Path, "lstat", vanish)
    reply = run("index-folder", folder)
    assert reply.startswith("Indexed 1 readable files.")
    assert f"{index.FORGET} {folder}" in reply and "poison" not in reply
    assert "Source: note.txt" in run(index.SEARCH, "cat?")


def test_failed_first_index_is_not_registered(tmp_path, run, monkeypatch):
    folder = make(tmp_path.resolve() / "docs", text="poison")
    assert "was not added" in run("index-folder", folder)
    assert roots(tmp_path) == []

    make(folder)
    with monkeypatch.context() as patch:
        patch.setattr(Fake, "embed", down)
        assert run("index-folder", folder) == index.ERROR
    assert roots(tmp_path) == []

    run("index-folder", folder)
    monkeypatch.setattr(Fake, "embed", down)
    (folder / "note.txt").write_text("Changed.")
    # Ollama being down is not a folder problem, and keeps an existing registration.
    assert run("index-folder", folder) == index.ERROR
    assert run(index.SEARCH, "cat?") == index.ERROR
    assert roots(tmp_path) == [str(folder)]
