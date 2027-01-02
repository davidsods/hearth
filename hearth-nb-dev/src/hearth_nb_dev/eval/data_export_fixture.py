"""Export synthetic Hearth data through chat (HEA-543) or to a chosen folder (HEA-769)."""

import json
import os
import zipfile
from contextlib import contextmanager
from dataclasses import replace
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


def _export_mac_check_settings(data_dir, destination, owner, task, default_files):
    from hearth_nb.data_export import save_export_to_folder
    from hearth_nb.mac_checks import Check, CheckStore
    from hearth_nb.store.db import get_hearth_db

    chat = owner["chat_id"]
    check = Check(chat, "on", "19:30", "08:45", "fixture-calendar-id", "Fixture private calendar",
                  next_day="2026-05-04", done_day="2026-05-03", note="Fixture internal check note")
    store = CheckStore(data_dir)
    store.save(check)
    store.save(Check("another-chat", "on", "22:17", "04:32", "other-calendar", "Other chat calendar"))
    conn = get_hearth_db(data_dir).conn
    store.reminder_reply(chat, None)  # Initialize the weekday reminder table as the app does.
    confirmed = {"state": "confirmed", "at": "07:30", "task": f"{task} {_SECRETS['FIXTURE_API_KEY']}",
                 "next_day": "2026-05-04"}
    with conn:
        conn.executemany(
            "INSERT INTO mac_weekday_reminders VALUES (?, ?)",
            [(chat, json.dumps(confirmed)), ("another-chat", json.dumps({**confirmed, "task": "Other chat reminder"}))],
        )
        conn.execute("INSERT INTO mac_check_updates VALUES (?, ?, ?, ?)", (chat, "2026-05-03", "Fixture delivered update", 1))
        conn.execute("INSERT INTO mac_check_runs VALUES (?, ?, ?, ?, ?)", ("fixture-run-id", chat, 1, "source", "ok"))

    excluded = ("fixture-calendar-id", "Fixture private calendar", "Fixture internal check note",
                "22:17", "04:32", "Other chat reminder", "Fixture delivered update", "fixture-run-id", "2026-05-04")
    for state, reminder_state in (("on", "confirmed"), ("paused", "pending"), ("proposed", "pending")):
        if state != "on":
            store.save(replace(check, state=state))
            with conn:
                conn.execute(
                    "UPDATE mac_weekday_reminders SET body=? WHERE chat=?",
                    (json.dumps({**confirmed, "state": reminder_state, "task": "Fixture pending reminder"}), chat),
                )
        before = list(conn.iterdump())
        path = save_export_to_folder(data_dir, destination=destination, include_mac_check_settings=True, **owner)
        assert path is not None and path.parent == destination
        manifest, files = _read(path)
        assert list(conn.iterdump()) == before
        assert manifest["total"] == sum(manifest["counts"].values())
        assert files["data/notes.json"] == default_files["data/notes.json"]
        everything = "\n".join(files.values())
        assert not any(value in everything for value in (*excluded, "Fixture pending reminder"))

        for key, expected, title, snippets in (
            ("mac_checks", [{"state": state, "at": "19:30", "before": "08:45"}] if state != "proposed" else [],
             "Early-meeting checks", (state, "19:30", "08:45")),
            ("mac_weekday_reminders", [{"at": "07:30", "task": f"{task} <REDACTED>"}] if reminder_state == "confirmed" else [],
             "Weekday reminders", ("07:30", task, "<REDACTED>")),
        ):
            data, readable = f"data/{key}.json", f"readable/{key}.md"
            assert manifest["counts"][key] == len(expected)
            if expected:
                assert json.loads(files[data]) == expected
                assert all(text in files[readable] for text in snippets)
                assert f"{title}: {len(expected)} (`{readable}`)" in files["README.md"]
            else:
                assert data not in files and readable not in files
        assert manifest["entries_with_hidden_values"] == (2 if reminder_state == "confirmed" else 1)

    default = save_export_to_folder(data_dir, destination=destination, **owner)
    assert default is not None
    default_manifest, files = _read(default)
    assert default_manifest["counts"] == json.loads(default_files["manifest.json"])["counts"]
    assert files["README.md"].partition("## What's not inside")[2] == default_files["README.md"].partition("## What's not inside")[2]


def _check_mac_transcript_export(path, transcript, default_manifest, default_files):
    manifest, files = _read(path)
    data, readable = "data/mac_transcript.json", "readable/mac_transcript.md"
    expected = transcript["expected"]
    assert json.loads(files[data]) == expected
    bodies = [message["text"] for message in expected]
    positions = [files[readable].index(body) for body in bodies]
    assert positions == sorted(positions)
    everything = "\n".join(files.values())
    assert not any(value in everything for value in transcript["excluded"])
    assert manifest["counts"] == {**default_manifest["counts"], "mac_transcript": len(expected)}
    assert manifest["total"] == default_manifest["total"] + len(expected)
    assert manifest["entries_with_hidden_values"] == default_manifest["entries_with_hidden_values"] + 2
    assert files["data/notes.json"] == default_files["data/notes.json"]
    assert f"Selected Mac chat: {len(expected)}" in files["README.md"]
    assert data in files["README.md"] and readable in files["README.md"]
    assert "Your chat messages, and files or pictures you sent." not in files["README.md"]
    assert "mac_transcript" not in default_manifest["counts"]
    assert "Your chat messages, and files or pictures you sent." in default_files["README.md"]
    assert not any(body in "\n".join(default_files.values()) for body in bodies)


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
    mac_settings = script.get("mac_check_settings")
    if mac_settings:
        assert save_export_to_folder(data_dir, include_mac_check_settings=True, **owner) is None
    transcript = script.get("mac_transcript")
    if transcript:
        messages = [{**row, "content": row["content"].format(**_SECRETS)} for row in transcript["messages"]]
        assert save_export_to_folder(data_dir, selected_mac_transcript=messages, **owner) is None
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
        assert manifest["entries_with_hidden_values"] >= (1 if mac_settings else 2)
        assert expected["password"] not in "\n".join(files.values())
        assert expected["note"] in files["readable/notes.md"]
        assert expected["note"] in [note["text"] for note in json.loads(files["data/notes.json"])]
    if mac_settings:
        _export_mac_check_settings(data_dir, destination, owner, mac_settings["task"], files)
    if transcript:
        path = save_export_to_folder(data_dir, destination=destination, selected_mac_transcript=messages, **owner)
        assert path is not None and path.parent == destination
        _check_mac_transcript_export(path, transcript, manifest, files)
        assert set(destination.iterdir()) == {first, second, path} and first.read_bytes() == original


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
