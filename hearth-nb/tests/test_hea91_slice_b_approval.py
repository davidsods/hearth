"""HEA-91 slice B: bound plan, executor, and approval gate."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.action_journal import reset_journal_store_for_tests, undo_newest_action
from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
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
    monkeypatch.setenv("HEARTH_NB_FILE_ORGANIZE_ENABLED", "1")
    monkeypatch.setenv("HEARTH_FILE_SEARCH_ROOTS", str(roots.parent))
    set_organize_roots_for_tests([roots])
    set_trash_dir_for_tests(roots.parent / "trash")
    return roots


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "a.db"))


def test_tool_in_pool_when_flag_on(monkeypatch: pytest.MonkeyPatch, env: Path) -> None:
    names = [t.name for t in build_hearth_tool_pool()]
    assert "apply_file_organize_plan" in names
    assert nb_file_organize_enabled()


def test_gate_binds_plan_on_preview(env: Path, gate: ApprovalGate) -> None:
    src = env / "a.pdf"
    src.write_bytes(b"x")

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
    assert src.exists()
    pending = gate.get_pending("chat-1")
    assert pending is not None
    bound = pending.payload.get(BOUND_PLAN_PAYLOAD_KEY)
    assert isinstance(bound, list) and bound
    assert pending.payload.get(BOUND_HASH_PAYLOAD_KEY)


def test_plain_yes_rejected_for_organize(env: Path, gate: ApprovalGate) -> None:
    src = env / "plain.txt"
    src.write_text("x")
    gate.register_executor(
        "apply_file_organize_plan",
        lambda payload: execute_file_organize_plan(
            approval_id=str(payload.get("action_id") or ""),
            chat_id=str(payload.get("_hearth_chat_id") or ""),
            bound_plan=payload.get(BOUND_PLAN_PAYLOAD_KEY),
            bound_plan_hash_value=str(payload.get(BOUND_HASH_PAYLOAD_KEY) or ""),
        ),
    )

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
    gate.register_executor(
        "apply_file_organize_plan",
        lambda payload: execute_file_organize_plan(
            approval_id=str(payload.get("action_id") or ""),
            chat_id=str(payload.get("_hearth_chat_id") or "chat-yes"),
            bound_plan=payload.get(BOUND_PLAN_PAYLOAD_KEY),
            bound_plan_hash_value=str(payload.get(BOUND_HASH_PAYLOAD_KEY) or ""),
        ),
    )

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
    out = gate.handle_user_reply("chat-yes", f"yes:{pending.action_id}")
    assert out is not None and ("Done" in out or "Applied" in out)
    assert not src.exists()
    assert (dest / "ok.txt").exists()


def test_undo_without_global_undo_flag(env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HEARTH_NB_UNDO_ENABLED", raising=False)
    src = env / "u.txt"
    folder = env / "F"
    folder.mkdir()
    src.write_text("u")
    bound, ph = build_bound_plan_payload([{"op": "move", "from": str(src), "to": str(folder)}])
    execute_file_organize_plan(
        approval_id="undo-1",
        chat_id="chat-u",
        bound_plan=bound,
        bound_plan_hash_value=ph,
    )
    assert not src.exists()
    out = undo_newest_action(chat_id="chat-u")
    assert "Undid" in out
    assert src.exists()
