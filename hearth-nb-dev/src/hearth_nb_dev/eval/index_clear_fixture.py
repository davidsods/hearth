"""Exercise offline Mac CLI commands against synthetic stores."""

import json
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
    if scenario := fixture.get("memory_view"):
        return run_memory_view_fixture(data_dir, scenario)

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


def run_memory_view_fixture(data_dir: Path, scenario: str) -> str:
    """Exercise the offline Mac helper and reopen its store for chat recall."""
    from hearth_nb.document_memory import HearthDbStore
    from hearth_nb.notebook.runtime import notebook_backend_for_eval_db
    from hearth_nb.notebook.store import list_active_notes, save_note, upsert_person

    database = data_dir / "nb" / "hearth.db"
    env = {
        "HOME": str(data_dir),
        "XDG_CONFIG_HOME": str(data_dir),
        "HEARTH_DATA_DIR": str(data_dir),
        "HEARTH_NB_NOTES_ENABLED": "1",
        "PYTHONPATH": os.pathsep.join(str(Path(entry).resolve()) for entry in sys.path if entry),
    }

    def run(arguments: list[str], request: dict | None = None) -> str:
        result = subprocess.run(
            [sys.executable, "-B", *arguments], cwd=data_dir, env=env, text=True,
            input=json.dumps(request) if request is not None else "",
            capture_output=True, timeout=15, check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout.strip()

    def helper(**request) -> dict:
        return json.loads(run(["-m", "hearth_nb", "mac-memory"], request))

    if scenario == "disabled":
        reply = helper(action="list")
        assert reply["error"] == "disabled"
        assert not database.exists()
        return reply["message"]

    env["HEARTH_NB_MAC_MEMORY_ENABLED"] = "1"
    if scenario == "empty":
        reply = helper(action="list")
        assert reply["items"] == []
        assert reply["message"] == "Hearth hasn't saved anything yet."
        return reply["message"]

    try:
        backend = notebook_backend_for_eval_db(database)
        preferences = HearthDbStore(database)
        preference = preferences.set_preference("coffee", "decaf")
        preferences.set_preference("passport_number", "TEST42Z")
        person, _ = upsert_person(backend, name="Maya", relationship="neighbor")
        note, _ = save_note(
            backend, body="The spare keys are in the hall", source_message_id=42, source_chat_id="synthetic",
        )
        assert note is not None and person is not None
        listing = helper(action="list")
        assert listing["error"] is None
        items = {item["kind"]: item for item in listing["items"]}
        assert set(items) == {"preference", "person", "note"}
        assert items["preference"]["text"] == "Your preference for coffee is decaf."
        assert items["preference"]["source"] == "You"
        assert items["person"]["text"] == "Maya is your neighbor."
        assert items["person"]["source"] == "Unknown"
        assert items["note"]["text"] == "The spare keys are in the hall."
        assert items["note"]["source"] == "Saved message"
        for kind, saved in (
            ("preference", preference.updated_at), ("person", person.created_at), ("note", note.created_at),
        ):
            assert items[kind]["saved_date"] == saved[:10]
        assert "TEST42Z" not in json.dumps(listing)
        assert "passport" not in json.dumps(listing)

        target = {"action": "delete", "kind": "note", "ref": items["note"]["ref"]}
        assert items["person"]["ref"] == target["ref"]  # Different kinds can share the same row ID.
        refusal = helper(**target)
        assert refusal["error"] == "confirmation_required"
        assert "Confirm" in refusal["message"]
        assert helper(**{**target, "kind": "preference"}, confirmed=True)["error"] == "not_found"
        assert helper(action="list") == listing
        assert [item.id for item in list_active_notes(backend)] == [note.id]

        assert helper(**target, confirmed=True)["error"] is None
        drop_hearth_db_handle(database)
        reopened = notebook_backend_for_eval_db(database)
        assert list_active_notes(reopened) == []
        after = helper(action="list")
        assert after["items"] == [item for item in listing["items"] if item["kind"] != "note"]

        # Reopen the database through the existing chat boundary in a fresh process.
        recall = run(["-c", """
from hearth_nb.notebook.chat_hook import try_notebook_early_reply
from hearth_nb.settings import get_settings
print(try_notebook_early_reply('What do you remember about me?',
    data_dir=get_settings().data_dir, chat_id='synthetic', source_message_id=None))
"""])
        assert "spare keys" not in recall
        assert "coffee: decaf" in recall and "Maya: your neighbor" in recall
        # The legacy chat display has its own filter. Keep its synthetic secret out of the eval transcript.
        recall_excerpt = "\n".join(line for line in recall.splitlines() if "passport number:" not in line)
        return json.dumps(listing) + "\n" + refusal["message"] + "\nLater recall:\n" + recall_excerpt
    finally:
        drop_hearth_db_handle(database)
