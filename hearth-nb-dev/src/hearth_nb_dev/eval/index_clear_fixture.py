"""Exercise the real CLI against a synthetic file index and neighboring data."""

import os
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from hearth_nb.documents.file_index import open_index
from hearth_nb.settings import NbSettings
from hearth_nb.store.db import drop_hearth_db_handle


def run_index_clear_fixture(data_dir: Path, fixture: dict) -> str:
    source = data_dir / "notes.txt"
    draft = "Synthetic draft body."
    retained = {
        source: "Synthetic project notes.",
        data_dir / "mail.json": '{"subject": "Synthetic inbox message"}',
        data_dir / "calendar.json": '{"title": "Synthetic appointment"}',
        data_dir / "connection-scopes.json": '{"calendar": {"id": "fixture-calendar", "label": "Synthetic calendar"}}',
    }
    for path, contents in retained.items():
        path.write_text(contents, encoding="utf-8")

    database = data_dir / "custom index.db"
    settings = NbSettings(HEARTH_DATA_DIR=data_dir, HEARTH_HEARTH_DB=str(database))
    try:
        with patch("hearth_nb.settings.get_settings", return_value=settings), open_index(data_dir) as db, db:
            file_key = (str(data_dir), str(source))
            db.execute("INSERT INTO indexed_folder VALUES (?)", file_key[:1])
            db.execute("INSERT INTO indexed_file VALUES (?, ?, 'synthetic-stamp')", file_key)
            db.execute("INSERT INTO indexed_passage VALUES (?, ?, NULL, ?, X'01')", (*file_key, retained[source]))
            db.execute("CREATE TABLE synthetic_drafts (body TEXT)")
            db.execute("INSERT INTO synthetic_drafts VALUES (?)", (draft,))
    finally:
        drop_hearth_db_handle(database)

    flag = fixture["flag"]

    def cli() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", "-m", "hearth_nb", "index-clear"],
            cwd=data_dir, capture_output=True, text=True, timeout=15, env=dict(
                HEARTH_DATA_DIR=str(data_dir), HEARTH_HEARTH_DB=str(database), HEARTH_NB_CONNECTION_SCOPES=flag,
                PYTHONPATH=os.pathsep.join(str(Path(entry).resolve()) for entry in sys.path if entry),
            ),
        )

    if flag == "0":
        before = {path: path.read_bytes() for path in data_dir.iterdir()}
        first = cli()
        assert first.returncode != 0 and not first.stdout
        assert {path: path.read_bytes() for path in data_dir.iterdir()} == before
        return first.stderr.strip()

    first, second = cli(), cli()
    for run in (first, second):
        assert run.returncode == 0 and not run.stderr, run.stderr
    with closing(sqlite3.connect(database)) as db:
        for table in ("indexed_folder", "indexed_file", "indexed_passage"):
            assert db.execute(f"SELECT COUNT(*) FROM {table}").fetchone() == (0,)
        assert db.execute("SELECT body FROM synthetic_drafts").fetchall() == [(draft,)]
    for path, contents in retained.items():
        assert path.read_bytes() == contents.encode()
    assert not (data_dir / "nb" / "hearth.db").exists()
    return first.stdout + second.stdout.strip()
