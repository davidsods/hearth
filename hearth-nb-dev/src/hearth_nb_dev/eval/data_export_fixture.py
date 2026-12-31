"""Export synthetic Hearth data through chat (HEA-543) or to a chosen folder (HEA-769)."""

import json
import os
import zipfile
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

_SECRETS = {"HEARTH_TELEGRAM_BOT_TOKEN": "123456789:AAFixtureFixtureFixtureFixtureFixtur", "FIXTURE_API_KEY": "plain-looking-fixture-value"}


def _fill(data_dir, chat_id, script):
    from hearth_nb.document_memory import hearth_db_store
    from hearth_nb.store.db import get_hearth_db

    store = hearth_db_store(data_dir)
    for key, value in script.get("preferences", {}).items():
        store.set_preference(key, value.format(**_SECRETS), source="eval")
    now = "2026-05-01T09:00:00+00:00"
    with get_hearth_db(data_dir).conn as conn:
        for body in script.get("notes", []):
            body = body.format(**_SECRETS)
            conn.execute("INSERT INTO notes (body, body_norm, source_chat_id, created_at, updated_at) VALUES (?,?,?,?,?)", (body, body.casefold(), chat_id, now, now))
        for chat, name, item in [(chat_id, *row) for row in script.get("lists", [])] + [("another-chat", *row) for row in script.get("other_chat_lists", [])]:
            conn.execute("INSERT INTO list_items (chat_id, list_key, list_label, item_text, created_at) VALUES (?,?,?,?,?)", (chat, name.casefold(), name, item, now))


def _read(path):
    with zipfile.ZipFile(path) as archive:
        assert archive.testzip() is None
        files = {name: archive.read(name).decode() for name in archive.namelist()}
    assert path.stat().st_mode & 0o777 == 0o600
    everything = "\n".join(files.values())
    assert not [name for name, value in _SECRETS.items() if value in everything], "a planted secret is in the ZIP"
    manifest = json.loads(files["manifest.json"])
    assert sorted(files) == manifest["files"]
    for key, count in manifest["counts"].items():
        assert count == len(json.loads(files.get(f"data/{key}.json", "[]"))), key
    return manifest, files


def _export_to_chosen_folder(chat_id, script, root):
    from hearth_nb.data_export import save_export_to_folder

    data_dir = root / "hearth"
    destination = root / "Chosen folder"
    destination.mkdir()
    database = root / "hearth.db"
    unreadable = b"not a SQLite database"
    database.write_bytes(unreadable)
    owner = {"chat_id": chat_id, "user_id": chat_id, "library": f"mac:{chat_id}"}
    # A data read before either destination check would raise a SQLite error.
    assert save_export_to_folder(data_dir, **owner) is None
    missing = root / "Missing folder"
    try:
        save_export_to_folder(data_dir, destination=missing, **owner)
    except FileNotFoundError as exc:
        assert Path(exc.filename) == missing
    else:
        raise AssertionError("the export accepted a missing folder")
    assert set(root.iterdir()) == {destination, database}
    assert not list(destination.iterdir()) and database.read_bytes() == unreadable

    database.unlink()
    _fill(data_dir, chat_id, script)
    first = save_export_to_folder(data_dir, destination=destination, **owner)
    assert first is not None and first.parent == destination and first.suffix == ".zip"
    original = first.read_bytes()
    second = save_export_to_folder(data_dir, destination=destination, **owner)
    assert second is not None and second.parent == destination and second.suffix == ".zip"
    assert first != second and set(destination.iterdir()) == {first, second}
    assert first.read_bytes() == original and not (data_dir / "files").exists()
    expected = script["chosen_folder"]
    for path in (first, second):
        manifest, files = _read(path)
        assert manifest["entries_with_hidden_values"] >= 2
        assert expected["password"] not in "\n".join(files.values())
        assert expected["note"] in files["readable/notes.md"]
        assert expected["note"] in [note["text"] for note in json.loads(files["data/notes.json"])]


@contextmanager
def use_data_export_eval_fixture(metadata):
    script = metadata.get("data_export")
    if not script:
        yield None
        return

    if "chosen_folder" in script:
        from hearth_nb.settings import reload_settings
        from hearth_nb.store.db import drop_hearth_db_handle

        async def replay_folder(_settings, _gate, chat_id):
            with TemporaryDirectory(prefix="hearth-export-eval-") as folder:
                root = Path(folder)
                database = root / "hearth.db"
                try:
                    with patch.dict(os.environ, {**_SECRETS, "HEARTH_HEARTH_DB": str(database)}):
                        reload_settings()
                        _export_to_chosen_folder(chat_id, script, root)
                finally:
                    drop_hearth_db_handle(database)
                    reload_settings()

        yield replay_folder
        return

    from hearth_nb.app import chat
    from hearth_nb.documents.files import safe_file_key
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    async def replay(settings, gate, chat_id):
        """Turns: ``say`` with ``reply`` phrases, and ``saved``: text the new ZIP must hold."""
        with patch.dict(os.environ, _SECRETS):
            _fill(settings.data_dir, chat_id, script)
            results = Path(settings.data_dir) / "files" / safe_file_key(chat_id)
            seen = set(results.glob("*.zip"))  # repeats share one data folder
            for turn in script["turns"]:
                pending = gate.get_pending(chat_id)
                reply = await chat(turn["say"], settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)
                assert all(phrase in reply for phrase in turn["reply"]), reply
                assert not any(value in reply for value in _SECRETS.values()), reply
                new = set(results.glob("*.zip")) - seen
                seen |= new
                assert len(new) == bool(turn.get("saved")), new
                for path in new:
                    manifest, files = _read(path)
                    everything = "\n".join(files.values())
                    assert manifest["total"] and all(text in everything for text in turn["saved"]), everything
                    assert not any(item in everything for _name, item in script.get("other_chat_lists", [])), everything
                if (now := gate.get_pending(chat_id)) and now != pending:
                    mark_confirm_delivered_after_send(gate, chat_id, now.action_id, user_id=chat_id, sent_text=reply)
            if gate.get_pending(chat_id):
                await chat("no", settings=settings, approval_gate=gate, chat_id=chat_id, user_id=chat_id)

    yield replay
