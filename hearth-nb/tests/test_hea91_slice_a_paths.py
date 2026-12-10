"""HEA-91 slice A: dir-fd path policy and durable journal (no executor)."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from hearth_nb.file_organize_config import nb_file_organize_enabled
from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_journal import (
    OrganizeClaim,
    begin_claim,
    bound_plan_hash,
    journal_inverse_before_mutation,
    reset_file_organize_journal_for_tests,
    rollback_last_journal_step,
)
from hearth_nb.file_organize_paths import (
    assert_destination_available,
    default_organize_root_paths,
    pin_organize_roots,
    resolve_existing_file,
    set_organize_roots_for_tests,
)


@pytest.fixture(autouse=True)
def _db(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(tmp_path / "hearth.db"))
    reset_file_organize_journal_for_tests()
    yield
    reset_file_organize_journal_for_tests()


@pytest.fixture
def root(tmp_path: Path) -> Path:
    d = tmp_path / "Downloads"
    d.mkdir()
    return d


def test_flag_default_off(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", raising=False)
    assert not nb_file_organize_enabled()


def test_symlink_root_refused(root: Path) -> None:
    link = root.parent / "linked"
    link.symlink_to(root, target_is_directory=True)
    set_organize_roots_for_tests([link])
    try:
        with pytest.raises(FileOrganizeValidationError, match="symlink"):
            pin_organize_roots(default_organize_root_paths())
    finally:
        set_organize_roots_for_tests(None)


def test_destination_must_be_missing(root: Path) -> None:
    pinned = pin_organize_roots([root])
    try:
        src = root / "a.txt"
        dst = root / "b.txt"
        src.write_text("a")
        dst.write_text("b")
        resolved = resolve_existing_file(pinned, src)
        with pytest.raises(FileOrganizeValidationError, match="already exists"):
            assert_destination_available(
                pinned,
                root_index=resolved.root_index,
                dst_parts=("b.txt",),
            )
    finally:
        from hearth_nb.file_organize_paths import close_pinned_roots

        close_pinned_roots(pinned)


def test_journal_before_mutation_persists() -> None:
    claim, _, _ = begin_claim("aid-1", plan_hash="h1")
    assert claim == OrganizeClaim.OK
    inv = journal_inverse_before_mutation(
        "aid-1",
        inverse_step={"op": "move", "n": 1},
        partial_label="1/2",
    )
    assert len(inv) == 1
    rolled = rollback_last_journal_step("aid-1")
    assert rolled == []


def test_stale_empty_executing_claim_resumes() -> None:
    claim, _, inv = begin_claim("stale-empty", plan_hash="h-stale")
    assert claim == OrganizeClaim.OK
    assert inv == []
    c = __import__("os").environ.get("HEARTH_DATA_DIR", "data")
    from hearth_nb.store.db import resolve_hearth_db_path
    from pathlib import Path

    path = resolve_hearth_db_path(Path(c).expanduser())
    conn = __import__("sqlite3").connect(path)
    conn.execute(
        "UPDATE file_organize_by_approval SET written_at=? WHERE approval_id=?",
        ("2000-01-01T00:00:00+00:00", "stale-empty"),
    )
    conn.commit()
    conn.close()
    again, _, inv2 = begin_claim("stale-empty", plan_hash="h-stale")
    assert again == OrganizeClaim.OK
    assert inv2 == []


def test_plan_hash_mismatch() -> None:
    steps = [{"op": "trash", "x": 1}]
    h = bound_plan_hash(steps)
    begin_claim("aid-2", plan_hash=h)
    journal_inverse_before_mutation(
        "aid-2", inverse_step={"op": "x"}, partial_label="1/1"
    )
    again, _, _ = begin_claim("aid-2", plan_hash="different")
    assert again == OrganizeClaim.PLAN_MISMATCH

def test_fifo_rejected_without_opening(root: Path, monkeypatch) -> None:
    from hearth_nb.file_organize_paths import close_pinned_roots

    fifo = root / "pipe"
    os.mkfifo(fifo)
    pinned = pin_organize_roots([root])
    def unexpected_open(*args, **kwargs):
        pytest.fail("Preview attempted to open the FIFO")

    monkeypatch.setattr(os, "open", unexpected_open)
    try:
        with pytest.raises(FileOrganizeValidationError, match="regular files"):
            resolve_existing_file(pinned, fifo)
    finally:
        close_pinned_roots(pinned)
