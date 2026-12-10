"""HEA-91 end-to-end organize scenarios (temp fixture tree)."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from hearth_nb.approvals import ApprovalGate, ImpactTag, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
from hearth_nb.file_organize import (
    build_bound_plan_payload,
    execute_file_organize_plan,
    organize_files_enabled,
    reset_file_organize_test_hooks,
    set_organize_roots_for_tests,
    set_trash_dir_for_tests,
)
from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_paths import pin_organize_roots, resolve_existing_file
from hearth_nb.tools.file_organize import ApplyFileOrganizePlanTool
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.undo_turn import try_undo_turn_reply


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path / "hearth"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(base / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(base / "hearth.db"))
    reset_file_organize_test_hooks()
    yield
    reset_file_organize_test_hooks()


@pytest.fixture
def sandbox(tmp_path: Path) -> Path:
    root = tmp_path / "home"
    downloads = root / "Downloads"
    downloads.mkdir(parents=True)
    (root / "Documents").mkdir()
    set_organize_roots_for_tests([downloads])
    set_trash_dir_for_tests(root / "Trash")
    return downloads


@pytest.fixture
def gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> ApprovalGate:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    return ApprovalGate(PendingApprovalStore(tmp_path / "gate.db"))


def test_flag_off_is_noop(monkeypatch: pytest.MonkeyPatch, sandbox: Path) -> None:
    monkeypatch.delenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", raising=False)
    assert not organize_files_enabled()
    (sandbox / "x.pdf").write_bytes(b"x")
    tool = ApplyFileOrganizePlanTool()
    out = asyncio.run(tool.execute(actions=[{"op": "move", "from": str(sandbox / "x.pdf"), "to": "Taxes"}]))
    assert "disabled" in str(out)
    assert (sandbox / "x.pdf").exists()


def test_outside_root_refused(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    outside = sandbox.parent.parent / "outside.txt"
    outside.write_text("nope")
    with pytest.raises(FileOrganizeValidationError):
        build_bound_plan_payload([{"op": "trash", "from": str(outside)}])


def test_symlink_file_refused(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    real = sandbox / "real.txt"
    real.write_text("r")
    link = sandbox / "link.txt"
    link.symlink_to(real)
    pinned = pin_organize_roots([sandbox])
    try:
        with pytest.raises(FileOrganizeValidationError, match="symlink"):
            resolve_existing_file(pinned, link)
    finally:
        from hearth_nb.file_organize_paths import close_pinned_roots

        close_pinned_roots(pinned)


def test_hard_link_refused(sandbox: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    path = sandbox / "a.txt"
    path.write_text("a")
    os.link(path, sandbox / "b.txt")
    pinned = pin_organize_roots([sandbox])
    try:
        with pytest.raises(FileOrganizeValidationError, match="hard-linked"):
            resolve_existing_file(pinned, path)
    finally:
        from hearth_nb.file_organize_paths import close_pinned_roots

        close_pinned_roots(pinned)


def test_move_pdfs_preview_then_yes_undo(sandbox: Path, gate: ApprovalGate, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    taxes = sandbox / "Taxes 2026"
    taxes.mkdir()
    pdfs = [sandbox / f"week-{i}.pdf" for i in range(2)]
    for p in pdfs:
        p.write_bytes(p.name.encode())
    before_by_name = {p.name: p.read_bytes() for p in pdfs}

    async def preview() -> None:
        tool = ApprovalGatedTool(
            ApplyFileOrganizePlanTool(),
            gate=gate,
            chat_id="c1",
            impact=ImpactTag.DESTRUCTIVE,
        )
        await tool.execute(
            actions=[
                {"op": "move", "from": str(pdfs[0]), "to": str(taxes)},
                {"op": "move", "from": str(pdfs[1]), "to": str(taxes)},
            ],
        )

    asyncio.run(preview())
    assert pdfs[0].exists() and pdfs[1].exists()
    pending = gate.get_pending("c1")
    assert pending is not None
    gate.mark_confirm_shown("c1")
    out = gate.handle_user_reply("c1", f"yes:{pending.action_id}")
    assert out is not None and "moved 2 of 2" in out
    assert all(not p.exists() for p in pdfs)
    for p in pdfs:
        assert (taxes / p.name).read_bytes() == before_by_name[p.name]

    undo = try_undo_turn_reply("undo", chat_id="c1")
    assert undo is not None and "Undid" in undo
    for p in pdfs:
        assert p.exists()