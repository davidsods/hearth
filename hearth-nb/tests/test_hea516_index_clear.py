"""CLI regressions for clearing only Hearth's file index."""

import sqlite3
import sys
from contextlib import closing
from pathlib import Path

import pytest
import yaml

from hearth_nb.__main__ import main
from hearth_nb.documents.file_index import clear_index, open_index
from hearth_nb.store.db import drop_hearth_db_handle
from hearth_nb_dev.eval.index_clear_fixture import run_index_clear_fixture

DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea516-index-clear-ui-cli.yaml"
CASES = yaml.safe_load(DATASET.read_text())["cases"]
CACHED_TEXT = "synthetic cached passage for WAL regression"


@pytest.fixture(autouse=True)
def cli_database(tmp_path, monkeypatch):
    database = tmp_path / "index.db"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(database))
    # Start from an explicit opt-out even though an unset flag now enables scopes.
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "0")
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_ENFORCE", raising=False)
    monkeypatch.setattr(sys, "argv", ["hearth_nb", "index-clear"])
    return database


@pytest.fixture
def live_index(tmp_path, cli_database, monkeypatch):
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    try:
        with open_index(tmp_path) as db, db:
            db.execute("INSERT INTO indexed_folder VALUES ('folder')")
            db.execute("INSERT INTO indexed_file VALUES ('folder', 'file', 'stamp')")
            db.execute("INSERT INTO indexed_passage VALUES ('folder', 'file', NULL, ?, X'01')", (CACHED_TEXT,))
        wal = cli_database.with_name("index.db-wal")
        with closing(sqlite3.connect(cli_database)) as observer:
            yield observer, wal
    finally:
        drop_hearth_db_handle(cli_database)


@pytest.mark.parametrize("case", CASES, ids=[case["name"] for case in CASES])
def test_cli_clears_only_when_enabled(case, tmp_path):
    reply = run_index_clear_fixture(tmp_path, case["metadata"]["index_clear_eval_fixture"])
    assert reply == case["evaluators"][0]["HearthBehaviorCheck"]["exact_text"]


def test_cli_and_helper_leave_missing_index_uncreated(tmp_path, monkeypatch, capsys):
    monkeypatch.delenv("HEARTH_HEARTH_DB", raising=False)
    with pytest.raises(PermissionError, match="Connection scopes are off"):
        clear_index(tmp_path, scopes_enabled=False)
    with pytest.raises(SystemExit, match="Connection scopes are off"):
        main()
    assert not list(tmp_path.iterdir())
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    assert "Nothing remained to remove." in capsys.readouterr().out
    assert not list(tmp_path.iterdir())


def test_cli_refuses_to_clear_outside_enforced_sandbox(live_index, monkeypatch, capsys):
    observer, wal = live_index
    monkeypatch.setenv("HEARTH_NB_OS_EGRESS_ENFORCE", "1")
    monkeypatch.delenv("HEARTH_NB_OS_EGRESS_SANDBOX_ACTIVE", raising=False)
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 2
    assert "HEARTH_NB_OS_EGRESS_ENFORCE" in capsys.readouterr().err
    assert observer.execute("SELECT text FROM indexed_passage").fetchone() == (CACHED_TEXT,)
    assert CACHED_TEXT.encode() in wal.read_bytes()


@pytest.mark.parametrize("busy", [False, True], ids=["idle-reader", "busy-retry"])
def test_clear_truncates_wal_with_another_connection_open(live_index, cli_database, capsys, busy):
    observer, wal = live_index
    if busy:
        observer.execute("BEGIN")
        assert observer.execute("SELECT text FROM indexed_passage").fetchone() == (CACHED_TEXT,)
        with pytest.raises(SystemExit, match="Try again to finish clearing cached contents"):
            main()
        assert not capsys.readouterr().out and CACHED_TEXT.encode() in wal.read_bytes()
        observer.rollback()
        assert observer.execute("SELECT text FROM indexed_passage").fetchall() == []
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    expected = "Nothing remained to remove." if busy else "Removed cached file contents and index entries for 1 folder."
    assert expected in capsys.readouterr().out
    assert observer.execute("SELECT text FROM indexed_passage").fetchall() == []
    assert wal.stat().st_size == 0
    assert CACHED_TEXT.encode() not in cli_database.read_bytes()


def _synthetic_index(database):
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("CREATE TABLE indexed_folder (path TEXT PRIMARY KEY)")
        db.execute("INSERT INTO indexed_folder VALUES ('folder')")


def _folders(database):
    with closing(sqlite3.connect(database)) as db:
        return db.execute("SELECT COUNT(*) FROM indexed_folder").fetchone()[0]


RETARGETS = ["file-symlink", "parent-symlink", "configured-mismatch"]


@pytest.mark.parametrize("retarget", RETARGETS)
def test_cli_refuses_symlink_retargeted_database(tmp_path, cli_database, monkeypatch, retarget):
    confirmed_dir = (tmp_path / "confirmed").resolve()
    confirmed_dir.mkdir()
    confirmed = confirmed_dir / "index.db"
    wrong = tmp_path.resolve() / "wrong.db"
    _synthetic_index(confirmed)
    _synthetic_index(wrong)
    if retarget == "file-symlink":
        confirmed.unlink()
        confirmed.symlink_to(wrong)
    elif retarget == "parent-symlink":
        confirmed_dir.rename(tmp_path / "moved")
        other = tmp_path.resolve() / "other"
        other.mkdir()
        (other / "index.db").write_bytes(wrong.read_bytes())
        confirmed_dir.symlink_to(other)
        wrong = other / "index.db"
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_NB_INDEX_CLEAR_DATABASE", str(confirmed))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(wrong if retarget == "configured-mismatch" else confirmed))
    with pytest.raises(SystemExit, match="couldn't clear its local index"):
        main()
    assert _folders(wrong) == 1
    if retarget == "configured-mismatch":
        assert _folders(confirmed) == 1


def test_cli_clears_confirmed_database_and_refuses_unconfirmed_symlink(tmp_path, cli_database, monkeypatch, capsys):
    confirmed = tmp_path.resolve() / "confirmed.db"
    _synthetic_index(confirmed)
    link = tmp_path.resolve() / "link.db"
    link.symlink_to(confirmed)
    monkeypatch.setenv("HEARTH_NB_CONNECTION_SCOPES", "1")
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(link))
    with pytest.raises(SystemExit, match="couldn't clear its local index"):
        main()
    assert _folders(confirmed) == 1
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(confirmed))
    monkeypatch.setenv("HEARTH_NB_INDEX_CLEAR_DATABASE", str(confirmed))
    with pytest.raises(SystemExit) as exit_info:
        main()
    assert exit_info.value.code == 0
    assert "Removed cached file contents and index entries for 1 folder." in capsys.readouterr().out
    assert _folders(confirmed) == 0
