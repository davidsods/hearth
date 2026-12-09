"""Regression tests for the HEA-91 preview and approval journal."""

import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor, TimeoutError
from threading import Event

import pytest

from hearth_nb import action_journal, file_organize_journal as journal
from hearth_nb.flags import flag_env_value
from hearth_nb.file_organize_display import escape_path_segment
from hearth_nb.file_organize_paths import (
    FileOrganizeValidationError,
    assert_destination_available,
    close_pinned_roots,
    default_organize_root_paths,
    pin_organize_roots,
    resolve_existing_file,
)


@pytest.fixture
def pinned(tmp_path):
    root = tmp_path.resolve()
    roots = pin_organize_roots([root])
    try:
        yield roots, root
    finally:
        close_pinned_roots(roots)


@pytest.fixture
def db(monkeypatch, tmp_path):
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    return journal._handle()


def test_flag_default_off(monkeypatch):
    monkeypatch.delenv("HEARTH_NB_FILE_ORGANIZE_ENABLED", raising=False)
    assert not flag_env_value("HEARTH_NB_FILE_ORGANIZE_ENABLED")


@pytest.mark.parametrize("parts", [(), ("..", "out"), ("a/b",), ("/tmp",), (".ssh", "out")])
def test_invalid_destination_components(pinned, parts):
    roots, _ = pinned
    with pytest.raises(FileOrganizeValidationError, match="not allowed"):
        assert_destination_available(roots, root_index=0, dst_parts=parts)


def test_configured_symlink_root(pinned, monkeypatch):
    _, root = pinned
    (root / "link").symlink_to(root, target_is_directory=True)
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(root / "link"))
    with pytest.raises(FileOrganizeValidationError, match="symlink"):
        pin_organize_roots(default_organize_root_paths())


def test_symlink_source(pinned):
    roots, root = pinned
    (root / "file").touch()
    (root / "link").symlink_to(root / "file")
    with pytest.raises(FileOrganizeValidationError, match="regular"):
        resolve_existing_file(roots, root / "link")


def test_fifo_metadata_only(pinned, monkeypatch):
    roots, root = pinned
    os.mkfifo(root / "fifo")
    open_path = os.open

    def reject_fifo_open(path, *args, **kwargs):
        assert path != "fifo", "Opening a FIFO for reading can block"
        return open_path(path, *args, **kwargs)

    monkeypatch.setattr(os, "open", reject_fifo_open)
    with pytest.raises(FileOrganizeValidationError, match="regular"):
        resolve_existing_file(roots, root / "fifo")
    with pytest.raises(FileOrganizeValidationError, match="already exists"):
        assert_destination_available(roots, root_index=0, dst_parts=("fifo",))


def test_journal_persists_and_retains_live_ownership(db):
    status, owner, _ = journal.begin_claim("aid", plan_hash="hash")
    assert status == journal.OrganizeClaim.OK
    step = {"op": "move", "n": 1}
    journal.journal_inverse_before_mutation("aid", owner=owner, inverse_step=step)
    with sqlite3.connect(db.path) as reader:
        raw, = reader.execute("SELECT inverse_json FROM file_organize_by_approval").fetchone()
    assert json.loads(raw) == [step]
    assert journal.begin_claim("aid", plan_hash="hash") == (
        journal.OrganizeClaim.IN_FLIGHT, None, [step],
    )
    assert journal.begin_claim("aid", plan_hash="different")[0] == journal.OrganizeClaim.PLAN_MISMATCH


def test_inverse_requires_owned_approval(db):
    for aid, digest in [("", "hash"), ("aid", " ")]:
        with pytest.raises(ValueError):
            journal.begin_claim(aid, plan_hash=digest)
    journal.begin_claim("aid", plan_hash="hash")
    for aid in ("missing", "aid"):
        with pytest.raises(ValueError, match="owned"):
            journal.journal_inverse_before_mutation(aid, owner="wrong", inverse_step={})


def test_claim_shares_db_lock_and_rolls_back(db):
    started = Event()

    def claim():
        started.set()
        return journal.begin_claim("aid", plan_hash="hash")

    with ThreadPoolExecutor() as pool:
        with db.lock:
            future = pool.submit(claim)
            assert started.wait(2)
            with pytest.raises(TimeoutError):
                future.result(timeout=0.1)
        assert future.result(timeout=2)[0] == journal.OrganizeClaim.OK
    db.conn.execute("UPDATE file_organize_by_approval SET inverse_json='invalid'")
    db.conn.commit()
    with pytest.raises(json.JSONDecodeError):
        claim()
    assert not db.conn.in_transaction


def test_organize_flag_does_not_enable_general_undo(monkeypatch):
    monkeypatch.setenv("HEARTH_NB_FILE_ORGANIZE_ENABLED", "1")
    monkeypatch.setattr(action_journal, "undo_enabled", lambda: False)
    with pytest.raises(RuntimeError, match="undo disabled"):
        action_journal.undo_newest_action(chat_id="chat")


def test_stored_organize_action_has_no_executor_dispatch():
    row = action_journal.JournalRow("id", "chat", "file_organize", "{}", "{}", "", None, None, True)
    assert not action_journal.apply_inverse(row)


def test_path_controls_are_printable():
    assert escape_path_segment("a\nb") == r"a\u000ab"


@pytest.mark.parametrize("codepoint", [0x0085, 0x2066, 0x2067, 0x2068, 0x2069])
def test_path_bidi_isolates_and_next_line_are_printable(codepoint):
    assert escape_path_segment(f"a{chr(codepoint)}b") == rf"a\u{codepoint:04x}b"


def test_distinct_approvals_keep_independent_inverses(db):
    for aid in ("first", "second"):
        _, owner, _ = journal.begin_claim(aid, plan_hash="hash")
        journal.journal_inverse_before_mutation(aid, owner=owner, inverse_step={"file": aid})
    with sqlite3.connect(db.path) as reader:
        rows = reader.execute("SELECT approval_id, inverse_json FROM file_organize_by_approval")
        assert {aid: json.loads(raw) for aid, raw in rows} == {
            "first": [{"file": "first"}], "second": [{"file": "second"}],
        }
