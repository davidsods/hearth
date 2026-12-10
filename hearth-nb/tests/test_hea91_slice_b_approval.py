"""HEA-91 slice B: bound plan, executor, and approval gate."""

from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from hearth_nb.action_journal import reset_journal_store_for_tests
from hearth_nb import file_organize_exec, file_organize_paths
from hearth_nb.file_organize_errors import FileOrganizeValidationError
from hearth_nb.file_organize_journal import load_inverse
from hearth_nb.undo_turn import try_undo_turn_reply
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore, PERSISTED_APPROVALS_FLAG
from hearth_nb.file_organize import (
    BOUND_HASH_PAYLOAD_KEY,
    BOUND_PLAN_PAYLOAD_KEY,
    build_bound_plan_payload,
    execute_file_organize_plan,
    nb_file_organize_enabled,
    reset_file_organize_test_hooks,
    set_organize_roots_for_tests,
    set_trash_dir_for_tests,
)
from hearth_nb.file_organize_plan import format_bound_plan_summary
from hearth_nb.tools.file_organize import ApplyFileOrganizePlanTool
from hearth_nb.tools.gated import ApprovalGatedTool
from hearth_nb.tools.pool import build_hearth_tool_pool


@pytest.fixture
def roots(tmp_path: Path) -> Path:
    root = tmp_path / "sandbox"
    (root / "Downloads").mkdir(parents=True)
    return root / "Downloads"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    base = tmp_path / "hearth"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(base / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(base / "hearth.db"))
    reset_file_organize_test_hooks()
    reset_journal_store_for_tests()
    yield
    reset_file_organize_test_hooks()
    reset_journal_store_for_tests()


@pytest.fixture
def env(monkeypatch: pytest.MonkeyPatch, roots: Path) -> Path:
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    set_organize_roots_for_tests([roots])
    set_trash_dir_for_tests(roots.parent / "trash")
    return roots


@pytest.fixture(params=["0", "1"])
def gate(tmp_path: Path, request, monkeypatch) -> ApprovalGate:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, request.param)
    return ApprovalGate(PendingApprovalStore(tmp_path / "a.db"))


def test_tool_in_pool_when_flag_on(monkeypatch: pytest.MonkeyPatch, env: Path) -> None:
    names = [t.name for t in build_hearth_tool_pool()]
    assert "apply_file_organize_plan" in names
    assert nb_file_organize_enabled()


def test_gate_binds_plan_on_preview(env: Path, gate: ApprovalGate, monkeypatch) -> None:
    src = env / "a.pdf"
    src.write_bytes(b"x")
    from hearth_nb import file_organize

    build = file_organize.build_bound_plan_payload

    def build_then_replace(actions):
        result = build(actions)
        replacement = env / "replacement"
        replacement.write_bytes(b"new file")
        replacement.replace(src)
        return result

    monkeypatch.setattr(file_organize, "build_bound_plan_payload", build_then_replace)

    async def _run() -> str:
        tool = ApprovalGatedTool(
            ApplyFileOrganizePlanTool(),
            gate=gate,
            chat_id="chat-1",
            impact=ImpactTag.DESTRUCTIVE,
        )
        return str(
            await tool.execute(
                actions=[{"op": "move", "from": str(src), "to": str(env / "Sorted")}],
            )
        )

    out = asyncio.run(_run())
    assert "APPROVAL_REQUIRED" in out
    assert not (env / "Sorted").exists()
    pending = gate.get_pending("chat-1")
    assert pending is not None
    bound = pending.payload.get(BOUND_PLAN_PAYLOAD_KEY)
    assert isinstance(bound, list) and bound
    digest = pending.payload[BOUND_HASH_PAYLOAD_KEY]
    assert f"yes:{pending.action_id}" in out
    assert "changed since the preview" in execute_file_organize_plan(
        approval_id=pending.action_id, bound_plan=bound, bound_plan_hash_value=digest,
    )
    assert src.read_bytes() == b"new file"
    assert not (env / "Sorted").exists()
    assert "cancelled" in gate.handle_user_reply("chat-1", "no").lower()
    assert gate.get_pending("chat-1") is None


def test_plain_yes_rejected_for_organize(env: Path, gate: ApprovalGate) -> None:
    src = env / "plain.txt"
    src.write_text("x")
    async def _preview() -> None:
        tool = ApprovalGatedTool(
            ApplyFileOrganizePlanTool(),
            gate=gate,
            chat_id="chat-plain",
            impact=ImpactTag.DESTRUCTIVE,
        )
        await tool.execute(
            actions=[{"op": "trash", "from": str(src)}],
        )

    asyncio.run(_preview())
    out = gate.handle_user_reply("chat-plain", "yes")
    assert out is not None and "yes:" in out
    assert src.exists()


def test_yes_with_action_id_applies(env: Path, gate: ApprovalGate) -> None:
    src = env / "ok.txt"
    dest = env / "Out"
    dest.mkdir()
    src.write_text("ok")
    async def _preview() -> None:
        tool = ApprovalGatedTool(
            ApplyFileOrganizePlanTool(),
            gate=gate,
            chat_id="chat-yes",
            impact=ImpactTag.DESTRUCTIVE,
        )
        await tool.execute(
            actions=[{"op": "move", "from": str(src), "to": str(dest)}],
        )

    asyncio.run(_preview())
    pending = gate.get_pending("chat-yes")
    assert pending is not None
    gate.mark_confirm_shown("chat-yes")
    out = gate.handle_user_reply("chat-yes", f"yes:{pending.action_id}")
    assert out is not None and "moved" in out
    assert not src.exists()
    assert (dest / "ok.txt").exists()


def test_undo_without_global_undo_flag(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_UNDO_ENABLED", raising=False)
    for name in ("first.txt", "second.txt"):
        (env / name).write_text(name)
        assert "moved" in _execute_move(env, name, approval_id=name)
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "0")
    try_undo_turn_reply("undo", chat_id="chat-u")
    assert (env / "New" / "second.txt").exists()

    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    monkeypatch.delenv("HEARTH_NB_UNDO_ENABLED")
    for name in ("second.txt", "first.txt"):
        assert "Undid" in try_undo_turn_reply("undo", chat_id="chat-u")
        assert (env / name).exists()
    assert not (env / "New").exists()


def _execute_move(env, name, *, approval_id="id", digest_override=None):
    steps, digest = build_bound_plan_payload([
        {"op": "move", "from": str(env / name), "to": str(env / "New")},
    ])
    return execute_file_organize_plan(
        approval_id=approval_id, chat_id="chat-u", bound_plan=steps,
        bound_plan_hash_value=digest if digest_override is None else digest_override,
    )


def test_digest_mismatch(env):
    (env / "a.txt").touch()
    assert "does not match" in _execute_move(env, "a.txt", digest_override="wrong")
    assert not (env / "New").exists()


@pytest.mark.parametrize("failure", ["before rename", "after rename", "validation"])
def test_journaled_move_failure(env, monkeypatch, failure):
    rename = file_organize_exec.rename_resolved
    if failure == "after rename":
        (env / "a.txt").touch()
        (env / "b.txt").touch()
        steps, digest = build_bound_plan_payload(
            [
                {"op": "move", "from": str(env / "a.txt"), "to": str(env / "New")},
                {"op": "move", "from": str(env / "b.txt"), "to": str(env / "New")},
            ]
        )
        calls = {"n": 0}

        def interrupt_before_second(*args, **kwargs):
            calls["n"] += 1
            if calls["n"] > 1:
                raise KeyboardInterrupt
            return rename(*args, **kwargs)

        fail_impl = interrupt_before_second
        run = lambda: execute_file_organize_plan(
            approval_id="id",
            chat_id="chat-u",
            bound_plan=steps,
            bound_plan_hash_value=digest,
        )
    else:
        (env / "a.txt").touch()
        steps, digest = build_bound_plan_payload(
            [{"op": "move", "from": str(env / "a.txt"), "to": str(env / "New")}]
        )

        def fail_single(*args, **kwargs):
            if failure == "validation":
                raise FileOrganizeValidationError("Interrupted")
            raise KeyboardInterrupt

        fail_impl = fail_single
        run = lambda: _execute_move(env, "a.txt")

    with monkeypatch.context() as patch:
        patch.setattr(file_organize_exec, "rename_resolved", fail_impl)
        if failure != "validation":
            with pytest.raises(KeyboardInterrupt):
                run()
            if failure == "before rename":
                assert load_inverse("id") == []
            else:
                assert load_inverse("id")
        else:
            assert "Interrupted" in run()
            assert load_inverse("id") == []
            assert not (env / "New").exists()
            return
    if failure == "after rename":
        assert (env / "New" / "a.txt").exists()
        assert not (env / "New" / "b.txt").exists()
        again = execute_file_organize_plan(
            approval_id="id",
            chat_id="chat-u",
            bound_plan=steps,
            bound_plan_hash_value=digest,
        )
        assert "Stopped after 1" in again
        return
    assert "moved" in execute_file_organize_plan(
        approval_id="id", chat_id="chat-u", bound_plan=steps, bound_plan_hash_value=digest,
    )
    assert (env / "New" / "a.txt").exists()


@pytest.mark.parametrize("op", ["move", "trash", "restore"])
def test_destination_race(env, monkeypatch, op):
    src = env / "a.txt"
    src.write_text("original")
    trash = env.parent / "trash"
    trash.mkdir()
    steps, digest = build_bound_plan_payload([{"op": "trash", "from": str(src)}])

    def trash_file():
        return execute_file_organize_plan(
            approval_id="trash", chat_id="chat-u", bound_plan=steps, bound_plan_hash_value=digest,
        )

    if op == "restore":
        assert "moved" in trash_file()
    rename = file_organize_paths._rename_noreplace

    def race(src_name, dst_name, **fds):
        fd = os.open(dst_name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600, dir_fd=fds["dst_dir_fd"])
        with os.fdopen(fd, "w") as dst:
            dst.write("racer")
        return rename(src_name, dst_name, **fds)

    monkeypatch.setattr(file_organize_paths, "_rename_noreplace", race)
    if op == "move":
        _execute_move(env, src.name)
        original, racer = src, env / "New" / src.name
    elif op == "trash":
        trash_file()
        original, racer = src, trash / src.name
    else:
        try_undo_turn_reply("undo", chat_id="chat-u")
        original, racer = trash / src.name, src
    assert original.read_text() == "original"
    assert racer.read_text() == "racer"


def test_organize_yes_id_lifecycle_requires_confirm_delivery_before_execute(
    env: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.approvals import pending_confirm_delivered
    from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    gate = ApprovalGate(PendingApprovalStore(tmp_path / "confirm-guard.db"))
    src = env / "lifecycle.txt"
    dst_dir = env / "Done"
    src.write_text("move me")
    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(src), "to": str(dst_dir)}]
    )
    prompt = gate.request(
        "chat-life",
        action_type="apply_file_organize_plan",
        impact=ImpactTag.DESTRUCTIVE,
        summary=format_bound_plan_summary(steps),
        payload={
            BOUND_PLAN_PAYLOAD_KEY: steps,
            BOUND_HASH_PAYLOAD_KEY: digest,
        },
        user_id="user-life",
    )
    pending = gate.get_pending("chat-life")
    assert pending is not None
    assert f"yes:{pending.action_id}" in prompt
    assert not pending_confirm_delivered(pending)

    gate.register_executor(
        "apply_file_organize_plan",
        lambda payload: execute_file_organize_plan(
            approval_id=str(payload.get("action_id") or pending.action_id),
            chat_id="chat-life",
            bound_plan=payload[BOUND_PLAN_PAYLOAD_KEY],
            bound_plan_hash_value=payload[BOUND_HASH_PAYLOAD_KEY],
        ),
    )
    early = gate.handle_user_reply(
        "chat-life", f"yes:{pending.action_id}", user_id="user-life"
    )
    assert early is not None
    assert src.exists() and src.read_text() == "move me"
    assert not (dst_dir / "lifecycle.txt").exists()

    sent = f"{prompt}\n\norganize preview sent"
    mark_confirm_delivered_after_send(gate, "chat-life", pending.action_id, user_id="user-life")
    pending_after = gate.get_pending("chat-life")
    assert pending_after is not None
    assert pending_confirm_delivered(pending_after)

    out = gate.handle_user_reply(
        "chat-life", f"yes:{pending.action_id}", user_id="user-life"
    )
    assert out is not None and "moved" in out.lower()
    assert (dst_dir / "lifecycle.txt").exists()
    assert not src.exists()


def test_legacy_bound_yes_uppercase_hex_id_normalized(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from hearth_nb.approvals import parse_bound_confirmation

    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "0")
    assert parse_bound_confirmation("yes:ABCDEF01") == (True, "abcdef01")
