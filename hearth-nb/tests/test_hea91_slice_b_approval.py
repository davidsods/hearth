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
    (roots.parent / "trash").mkdir(exist_ok=True)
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


# --- review fixes (PR #335) -------------------------------------------------


def test_preview_does_not_create_directories(env: Path) -> None:
    src = env / "p.txt"
    src.write_text("p")
    build_bound_plan_payload([{"op": "move", "from": str(src), "to": str(env / "NewDir")}])
    assert not (env / "NewDir").exists()


def test_execute_requires_matching_bound_hash(env: Path) -> None:
    src = env / "h.txt"
    src.write_text("h")
    bound, ph = build_bound_plan_payload([{"op": "trash", "from": str(src)}])
    no_plan = execute_file_organize_plan(
        [{"op": "trash", "from": str(src)}], approval_id="h-1", chat_id="c"
    )
    assert "missing" in no_plan
    bad = execute_file_organize_plan(
        approval_id="h-2", chat_id="c", bound_plan=bound, bound_plan_hash_value="0" * 64
    )
    assert "does not match" in bad
    assert src.exists()


def test_move_never_overwrites_late_destination(env: Path) -> None:
    from hearth_nb.file_organize_errors import FileOrganizeValidationError
    from hearth_nb.file_organize_paths import (
        pin_organize_roots,
        close_pinned_roots,
        rename_resolved,
        resolve_existing_file,
    )

    src = env / "s.txt"
    src.write_text("src")
    pinned = pin_organize_roots([env])
    try:
        r = resolve_existing_file(pinned, src)
        (env / "d.txt").write_text("precious")
        with pytest.raises(FileOrganizeValidationError):
            rename_resolved(pinned, r, ("d.txt",), expected=r.identity)
    finally:
        close_pinned_roots(pinned)
    assert (env / "d.txt").read_text() == "precious"
    assert src.exists()


def test_prepared_but_unapplied_step_is_redone_on_retry(env: Path) -> None:
    from hearth_nb.file_organize_journal import begin_claim, journal_inverse_before_mutation

    src = env / "r.txt"
    src.write_text("r")
    bound, ph = build_bound_plan_payload([{"op": "move", "from": str(src), "to": str(env / "R")}])
    begin_claim("retry-1", plan_hash=ph)
    journal_inverse_before_mutation(
        "retry-1",
        inverse_step={"op": "move", "root_index": 0, "src_parts": ["R", "r.txt"],
                      "dst_parts": ["r.txt"], "src_identity": bound[0]["src_identity"]},
        partial_label="step 1/1",
    )  # crash before rename
    out = execute_file_organize_plan(
        approval_id="retry-1", chat_id="c", bound_plan=bound, bound_plan_hash_value=ph
    )
    assert "Done" in out
    assert not src.exists() and (env / "R" / "r.txt").exists()


def test_undo_rows_keyed_by_approval(env: Path) -> None:
    for i, name in enumerate(("a.txt", "b.txt")):
        f = env / name
        f.write_text(name)
        bound, ph = build_bound_plan_payload([{"op": "trash", "from": str(f)}])
        execute_file_organize_plan(
            approval_id=f"ap-{i}", chat_id="chat-k", bound_plan=bound, bound_plan_hash_value=ph
        )
    assert "Undid" in undo_newest_action(chat_id="chat-k")
    assert (env / "b.txt").exists() and not (env / "a.txt").exists()
    assert "Undid" in undo_newest_action(chat_id="chat-k")
    assert (env / "a.txt").exists()


def test_chat_undo_works_without_global_flag(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from hearth_nb.undo_turn import try_undo_turn_reply

    monkeypatch.delenv("HEARTH_NB_UNDO_ENABLED", raising=False)
    f = env / "c.txt"
    f.write_text("c")
    bound, ph = build_bound_plan_payload([{"op": "trash", "from": str(f)}])
    execute_file_organize_plan(
        approval_id="cu-1", chat_id="chat-cu", bound_plan=bound, bound_plan_hash_value=ph
    )
    out = try_undo_turn_reply("undo", chat_id="chat-cu")
    assert out and "Undid" in out and f.exists()


def test_flag_off_organize_inverse_not_applied(
    env: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    f = env / "o.txt"
    f.write_text("o")
    bound, ph = build_bound_plan_payload([{"op": "trash", "from": str(f)}])
    res = execute_file_organize_plan(
        approval_id="off-1", chat_id="chat-off", bound_plan=bound, bound_plan_hash_value=ph
    )
    assert "Done" in res, res
    assert not f.exists()
    monkeypatch.setenv("HEARTH_NB_FILE_ORGANIZE_ENABLED", "0")
    monkeypatch.setenv("HEARTH_NB_UNDO_ENABLED", "1")
    out = undo_newest_action(chat_id="chat-off")
    assert "Undid" not in out and not f.exists()


def test_tool_offered_to_model_when_flag_on(env: Path) -> None:
    from hearth_nb.tools.catalog import tool_name_offered_to_model

    assert tool_name_offered_to_model("apply_file_organize_plan")


def test_legacy_execute_rejects_replaced_pending(env: Path, gate: ApprovalGate) -> None:
    src = env / "rp.txt"
    src.write_text("x")
    ran: list[str] = []
    gate.register_executor("apply_file_organize_plan", lambda p: ran.append("x") or "ran")

    async def _preview() -> None:
        tool = ApprovalGatedTool(
            ApplyFileOrganizePlanTool(), gate=gate, chat_id="chat-r",
            impact=ImpactTag.DESTRUCTIVE,
        )
        await tool.execute(actions=[{"op": "trash", "from": str(src)}])

    asyncio.run(_preview())
    gate.register_executor("apply_file_organize_plan", lambda p: ran.append("x") or "ran")
    out = gate.execute_approved("chat-r", expect_action_id="not-the-id")
    assert out != "ran" and not ran and src.exists()
