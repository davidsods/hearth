"""HEA-91 approved design cases (refusals, approvals, interrupt + undo)."""

from __future__ import annotations

import asyncio
import errno
import os
from datetime import timedelta
from pathlib import Path

import pytest

from hearth_nb import file_organize_exec, file_organize_paths
from hearth_nb.action_journal import reset_journal_store_for_tests
from hearth_nb.approvals import ApprovalGate, ImpactTag, PERSISTED_APPROVALS_FLAG, PendingApprovalStore
from hearth_nb.approvals_store import _iso, _utc_now
from hearth_nb.file_organize import (
    build_bound_plan_payload,
    execute_file_organize_plan,
    reset_file_organize_test_hooks,
    set_organize_roots_for_tests,
    set_trash_dir_for_tests,
)
from hearth_nb.file_organize_config import organize_approval_ttl_seconds
from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_paths import pin_organize_roots, resolve_existing_file
from hearth_nb.tools.file_organize import ApplyFileOrganizePlanTool
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.undo_turn import try_undo_turn_reply


def _tree_snapshot(root: Path) -> dict[str, bytes]:
    snap: dict[str, bytes] = {}
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            snap[str(path.relative_to(root))] = path.read_bytes()
    return snap


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path / "hearth"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(base / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(base / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    reset_file_organize_test_hooks()
    reset_journal_store_for_tests()
    yield
    reset_file_organize_test_hooks()
    reset_journal_store_for_tests()


@pytest.fixture
def downloads(tmp_path: Path) -> Path:
    home = tmp_path / "home"
    dl = home / "Downloads"
    dl.mkdir(parents=True)
    set_organize_roots_for_tests([dl])
    set_trash_dir_for_tests(home / "Trash")
    return dl


@pytest.fixture(params=["0", "1"], ids=["persisted-flag-off", "persisted-flag-on"])
def gate(tmp_path: Path, request: pytest.FixtureRequest) -> ApprovalGate:
    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, request.param)
    store = PendingApprovalStore(tmp_path / f"gate-{request.param}.db")
    g = ApprovalGate(store)
    monkeypatch.undo()
    return g


def _preview_move(gate: ApprovalGate, chat_id: str, actions: list[dict]) -> None:
    async def _run() -> None:
        tool = ApprovalGatedTool(
            ApplyFileOrganizePlanTool(),
            gate=gate,
            chat_id=chat_id,
            impact=ImpactTag.DESTRUCTIVE,
        )
        await tool.execute(actions=actions)

    asyncio.run(_run())


def test_cross_volume_move_refused(downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    src = downloads / "vol.txt"
    src.write_text("stay")
    dest = downloads / "Dest"
    dest.mkdir()
    real_stat = os.stat
    root_dev = real_stat(downloads).st_dev
    other_dev = root_dev + 42

    def fake_stat(path: os.PathLike | str, *args: object, **kwargs: object) -> os.stat_result:
        st = real_stat(path, *args, **kwargs)
        if str(path).endswith("Dest"):
            return os.stat_result(
                (
                    st.st_mode,
                    st.st_ino,
                    other_dev,
                    st.st_nlink,
                    st.st_uid,
                    st.st_gid,
                    st.st_size,
                    st.st_atime,
                    st.st_mtime,
                    st.st_ctime,
                )
            )
        return st

    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(src), "to": str(dest)}]
    )
    monkeypatch.setattr(file_organize_paths.os, "stat", fake_stat)
    msg = execute_file_organize_plan(
        approval_id="vol",
        chat_id="c-vol",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    assert "disks" in msg.lower()
    assert src.read_text() == "stay"
    assert not (dest / "vol.txt").exists()


def test_parent_path_dotdot_outside_root_refused(downloads: Path) -> None:
    outside = downloads.parent / "outside.txt"
    outside.write_text("nope")
    with pytest.raises(FileOrganizeValidationError):
        build_bound_plan_payload(
            [{"op": "trash", "from": str((downloads / ".." / "outside.txt").resolve())}]
        )


def test_root_wrong_case_not_under_pinned_root(downloads: Path) -> None:
    alt = downloads.parent / "downloads"
    alt.mkdir(exist_ok=True)
    (alt / "case.txt").write_text("x")
    with pytest.raises(FileOrganizeValidationError):
        build_bound_plan_payload([{"op": "trash", "from": str(alt / "case.txt")}])


def test_root_swapped_after_preview_refused(downloads: Path) -> None:
    src = downloads / "swap.txt"
    src.write_text("original")
    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(src), "to": str(downloads / "Sorted")}]
    )
    backup = downloads.parent / "Downloads_backup"
    downloads.rename(backup)
    (downloads.parent / "Downloads").mkdir()
    msg = execute_file_organize_plan(
        approval_id="swap",
        chat_id="c-swap",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    assert "approved folders changed" in msg.lower()
    assert "preview again" in msg.lower()
    assert "moved" not in msg.lower()
    assert not (downloads / "Sorted" / "swap.txt").exists()
    assert (backup / "swap.txt").read_text() == "original"


def test_fifo_refused(downloads: Path) -> None:
    fifo = downloads / "pipe"
    os.mkfifo(fifo)
    pinned = pin_organize_roots([downloads])
    try:
        with pytest.raises(FileOrganizeValidationError, match="regular files"):
            resolve_existing_file(pinned, fifo)
    finally:
        file_organize_paths.close_pinned_roots(pinned)


def test_hard_link_refused_at_resolve(downloads: Path) -> None:
    path = downloads / "master.txt"
    path.write_text("linked")
    os.link(path, downloads / "alias.txt")
    pinned = pin_organize_roots([downloads])
    try:
        with pytest.raises(FileOrganizeValidationError, match="hard-linked"):
            resolve_existing_file(pinned, path)
    finally:
        file_organize_paths.close_pinned_roots(pinned)


def test_interrupt_partial_plan_undo_restores_tree(downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    names = ("one.txt", "two.txt", "three.txt")
    for name in names:
        (downloads / name).write_bytes(name.encode())
    before = _tree_snapshot(downloads)
    steps, digest = build_bound_plan_payload(
        [
            {"op": "move", "from": str(downloads / n), "to": str(downloads / "Bucket")}
            for n in names
        ]
    )
    real_rename = file_organize_paths.rename_resolved
    calls = {"n": 0}

    def stop_after_second(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] > 1:
            raise FileOrganizeValidationError("Interrupted plan")
        return real_rename(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_organize_exec, "rename_resolved", stop_after_second)
        msg = execute_file_organize_plan(
            approval_id="interrupt",
            chat_id="c-int",
            bound_plan=steps,
            bound_plan_hash_value=digest,
        )
    assert "Interrupted" in msg or "Stopped after" in msg
    undo = try_undo_turn_reply("undo", chat_id="c-int")
    assert undo is not None and "Undid" in undo
    after = _tree_snapshot(downloads)
    assert after == before


def test_exdev_from_rename_refused(downloads: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    (downloads / "ex.txt").write_text("x")
    (downloads / "Target").mkdir()

    def raise_exdev(*_a: object, **_k: object) -> None:
        raise OSError(errno.EXDEV, "跨设备链接", "", "")

    monkeypatch.setattr(file_organize_paths, "_rename_noreplace", raise_exdev)
    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(downloads / "ex.txt"), "to": str(downloads / "Target")}]
    )
    msg = execute_file_organize_plan(
        approval_id="exdev",
        chat_id="c-ex",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    assert (downloads / "ex.txt").exists()
    assert "couldn't finish" in msg.lower() or "organize" in msg.lower()


@pytest.mark.parametrize("persisted_flag", ["0", "1"])
def test_organize_pending_lives_in_persisted_store_only(
    downloads: Path, tmp_path: Path, persisted_flag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, persisted_flag)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "only-persisted.db"))
    assert gate._organize_store is not None
    src = downloads / "pending.txt"
    src.write_text("p")
    _preview_move(
        gate,
        "chat-p",
        [{"op": "move", "from": str(src), "to": str(downloads / "Out")}],
    )
    row = gate._organize_store.get_pending_for_chat("chat-p")
    assert row is not None and row.tool == "apply_file_organize_plan"
    assert organize_approval_ttl_seconds() == 300
    delta = _parse_iso(row.expires_at) - _parse_iso(row.created_at)
    assert 240 <= delta.total_seconds() <= 360
    pending = gate.get_pending("chat-p")
    assert pending is not None


def _parse_iso(value: str):
    from hearth_nb.approvals_store import _parse_iso as parse

    return parse(value)


@pytest.mark.parametrize("persisted_flag", ["0", "1"])
def test_organize_approval_expiry_refuses_move(
    downloads: Path, tmp_path: Path, persisted_flag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, persisted_flag)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "exp.db"))
    src = downloads / "expire.txt"
    src.write_text("e")
    _preview_move(
        gate,
        "chat-exp",
        [{"op": "trash", "from": str(src)}],
    )
    row = gate._organize_store.get_pending_for_chat("chat-exp")
    assert row is not None
    past = _iso(_utc_now() - timedelta(minutes=10))
    with gate._organize_store._lock:  # noqa: SLF001
        gate._organize_store._conn.execute(
            "UPDATE approvals SET expires_at=? WHERE id=?",
            (past, row.id),
        )
        gate._organize_store._conn.commit()
    out = gate.handle_user_reply("chat-exp", f"yes:{row.id}", user_id=row.user_id)
    assert out is not None and "expired" in out.lower()
    assert src.exists()


@pytest.mark.parametrize("persisted_flag", ["0", "1"])
def test_organize_wrong_sender_refused(
    downloads: Path, tmp_path: Path, persisted_flag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, persisted_flag)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "sender.db"))
    src = downloads / "sender.txt"
    src.write_text("s")
    _preview_move(
        gate,
        "chat-s",
        [{"op": "trash", "from": str(src)}],
    )
    row = gate._organize_store.get_pending_for_chat("chat-s")
    assert row is not None
    bad = gate.handle_user_reply("chat-s", f"yes:{row.id}", user_id="someone-else")
    assert bad is not None and "did not run" in bad.lower()
    assert src.exists()


@pytest.mark.parametrize("persisted_flag", ["0", "1"])
def test_plain_yes_zero_moves(
    downloads: Path, tmp_path: Path, persisted_flag: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, persisted_flag)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "plain.db"))
    src = downloads / "plain.txt"
    src.write_text("plain")
    _preview_move(
        gate,
        "chat-plain",
        [{"op": "move", "from": str(src), "to": str(downloads / "Hold")}],
    )
    row = gate._organize_store.get_pending_for_chat("chat-plain")
    assert row is not None
    out = gate.handle_user_reply("chat-plain", "yes", user_id=row.user_id)
    assert out is not None and "yes:" in out
    assert src.exists() and src.read_text() == "plain"


def test_repeat_yes_idempotent_claim(downloads: Path) -> None:
    src = downloads / "once.txt"
    src.write_text("once")
    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(src), "to": str(downloads / "Done")}]
    )
    first = execute_file_organize_plan(
        approval_id="repeat-aid",
        chat_id="chat-r",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    second = execute_file_organize_plan(
        approval_id="repeat-aid",
        chat_id="chat-r",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    assert "moved" in first
    assert second == first
    assert not src.exists()
    assert (downloads / "Done" / "once.txt").read_text() == "once"


def test_empty_claim_abandoned_after_exception_before_journal(
    downloads: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = downloads / "pre.txt"
    src.write_text("x")
    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(src), "to": str(downloads / "T")}]
    )
    real_pin = file_organize_paths.pin_organize_roots
    calls = {"n": 0}

    def flaky_pin(roots: list[Path]) -> object:
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("before journal")
        return real_pin(roots)

    monkeypatch.setattr(file_organize_exec, "pin_organize_roots", flaky_pin)
    with pytest.raises(RuntimeError, match="before journal"):
        execute_file_organize_plan(
            approval_id="pre-journal",
            chat_id="c-pj",
            bound_plan=steps,
            bound_plan_hash_value=digest,
        )
    msg = execute_file_organize_plan(
        approval_id="pre-journal",
        chat_id="c-pj",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    assert "moved" in msg


def test_mid_plan_runtime_error_settles_claim_and_undo_restores(
    downloads: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (downloads / "a.txt").write_text("a")
    (downloads / "b.txt").write_text("b")
    before = _tree_snapshot(downloads)
    steps, digest = build_bound_plan_payload(
        [
            {"op": "move", "from": str(downloads / "a.txt"), "to": str(downloads / "Bucket")},
            {"op": "move", "from": str(downloads / "b.txt"), "to": str(downloads / "Bucket")},
        ]
    )
    real_rename = file_organize_paths.rename_resolved
    calls = {"n": 0}

    def boom_on_second(*args: object, **kwargs: object) -> object:
        calls["n"] += 1
        if calls["n"] > 1:
            raise RuntimeError("mid plan")
        return real_rename(*args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(file_organize_exec, "rename_resolved", boom_on_second)
        with pytest.raises(RuntimeError, match="mid plan"):
            execute_file_organize_plan(
                approval_id="mid-exc",
                chat_id="c-me",
                bound_plan=steps,
                bound_plan_hash_value=digest,
            )
    undo = try_undo_turn_reply("undo", chat_id="c-me")
    assert undo is not None and "Undid" in undo
    assert _tree_snapshot(downloads) == before
    repeat = execute_file_organize_plan(
        approval_id="mid-exc",
        chat_id="c-me",
        bound_plan=steps,
        bound_plan_hash_value=digest,
    )
    assert "Stopped after" in repeat or "moved" in repeat