"""HEA-256 prereq: fail-closed delivered-confirm gate for all bound approval tools."""

from __future__ import annotations

from pathlib import Path

import pytest

from hearth_nb.approvals import (
    ApprovalGate,
    ImpactTag,
    PERSISTED_APPROVALS_FLAG,
    PendingApprovalStore,
    pending_confirm_delivered,
    require_confirm_delivered,
    requires_confirm_delivery,
)
from hearth_nb.file_organize import (
    BOUND_HASH_PAYLOAD_KEY,
    BOUND_PLAN_PAYLOAD_KEY,
    build_bound_plan_payload,
    execute_file_organize_plan,
)
from hearth_nb.file_organize_plan import format_bound_plan_summary
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send
from hearth_nb.tools.shortcuts import (
    MSG_APPROVALS_STORE_UNAVAILABLE,
    register_shortcut_gate_executor,
    set_shortcuts_runner_for_tests,
)

_MCP_TOOL = "mcp_confirm_gate_dummy"
_HEARTH_TEST_ID = "11111111-1111-1111-1111-111111111111"


class _FakeShortcutsRunner:
    def __init__(self) -> None:
        self.runs: list[list[str]] = []

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[:1] == ["list"]:
            body = f"Hearth Test\t{_HEARTH_TEST_ID}\n"
            return 0, body, ""
        if argv[:1] == ["run"]:
            self.runs.append(list(argv))
            return 0, "ok", ""
        return 127, "", ""


def _gate(tmp_path: Path, *, persisted: str) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / f"gate-{persisted}.db"))


def test_mcp_tool_plain_yes_blocked_until_confirm_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    gate = _gate(tmp_path, persisted="1")
    ran: list[str] = []
    gate.register_executor(_MCP_TOOL, lambda _payload: ran.append("ran") or "done")
    gate.request(
        "mcp",
        action_type=_MCP_TOOL,
        impact=ImpactTag.OUTBOUND,
        summary="Outbound MCP action",
        payload={"q": 1},
        user_id="u1",
    )
    pending = gate.get_pending("mcp")
    assert pending is not None
    assert not require_confirm_delivered(pending)
    assert gate.handle_user_reply("mcp", "yes", user_id="u1") is not None
    assert ran == []
    mark_confirm_delivered_after_send(
        gate, "mcp", pending.action_id, user_id="u1"
    )
    assert gate.handle_user_reply("mcp", "yes", user_id="u1") == "done"
    assert ran == ["ran"]


def test_unlisted_action_type_blocks_yes_until_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Action types outside TOOL_IMPACT still fail-closed on the delivery gate."""
    assert requires_confirm_delivery(None) is True
    assert requires_confirm_delivery("synthetic_unlisted_action_type") is True

    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    gate = _gate(tmp_path, persisted="1")
    ran: list[str] = []
    tool = "mcp_synthetic_unlisted_action_type"
    gate.register_executor(tool, lambda _payload: ran.append("once") or "once")
    gate.request(
        "syn",
        action_type=tool,
        impact=ImpactTag.OUTBOUND,
        summary="Synthetic action",
        payload={},
        user_id="u-syn",
    )
    pending = gate.get_pending("syn")
    assert pending is not None
    assert gate.handle_user_reply("syn", "yes", user_id="u-syn") is not None
    assert ran == []
    assert gate.handle_user_reply("syn", f"yes:{pending.action_id}", user_id="u-syn") is not None
    assert ran == []
    mark_confirm_delivered_after_send(gate, "syn", pending.action_id, user_id="u-syn")
    assert gate.handle_user_reply("syn", "yes", user_id="u-syn") == "once"
    assert ran == ["once"]
    assert gate.get_pending("syn") is None


def test_run_shortcut_shortcuts_flag_off_blocks_yes_until_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_SHORTCUTS_ENABLED", raising=False)
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    gate = _gate(tmp_path, persisted="0")
    ran: list[str] = []
    gate.register_executor("run_shortcut", lambda _payload: ran.append("ran") or "ran")
    gate.request(
        "off",
        action_type="run_shortcut",
        impact=ImpactTag.OUTBOUND,
        summary="Run 'Hearth Test'? yes/no",
        payload={"name": "Hearth Test", "shortcut_uuid": _HEARTH_TEST_ID},
        user_id="off-user",
    )
    pending = gate.get_pending("off")
    assert pending is not None
    assert gate.handle_user_reply("off", "yes", user_id="off-user") is not None
    assert ran == []
    assert gate.handle_user_reply("off", f"yes:{pending.action_id}", user_id="off-user") is not None
    assert ran == []
    gate.mark_confirm_delivered(
        pending.action_id, chat_id="off", user_id="off-user"
    )
    assert gate.handle_user_reply("off", "yes", user_id="off-user") == "ran"
    assert ran == ["ran"]


def test_legacy_in_memory_send_email_blocks_plain_yes_until_delivery(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    gate = _gate(tmp_path, persisted="0")
    ran: list[str] = []
    gate.register_executor(
        "send_email",
        lambda _payload: ran.append("sent") or "sent",
    )
    gate.request(
        "legacy",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="send_email",
        payload={"to_address": "a@b.com", "subject": "s", "body": "b"},
        user_id="legacy-user",
    )
    pending = gate.get_pending("legacy")
    assert pending is not None
    assert gate.handle_user_reply("legacy", "yes", user_id="legacy-user") is not None
    assert ran == []
    gate.mark_confirm_delivered(
        pending.action_id, chat_id="legacy", user_id="legacy-user"
    )
    assert gate.handle_user_reply("legacy", "yes", user_id="legacy-user") == "sent"
    assert ran == ["sent"]


@pytest.mark.parametrize("persisted_flag", ["0", "1"])
def test_run_shortcut_confirm_gate_regression(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, persisted_flag: str
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, persisted_flag)
    gate = _gate(tmp_path, persisted=persisted_flag)
    fake = _FakeShortcutsRunner()
    set_shortcuts_runner_for_tests(fake)
    register_shortcut_gate_executor(gate)
    gate.request(
        "sc",
        action_type="run_shortcut",
        impact=ImpactTag.OUTBOUND,
        summary="Run 'Hearth Test'? yes/no",
        payload={"name": "Hearth Test", "shortcut_uuid": _HEARTH_TEST_ID},
    )
    pending = gate.get_pending("sc")
    assert pending is not None
    assert gate.handle_user_reply("sc", "yes") is not None
    assert fake.runs == []
    assert gate.handle_user_reply("sc", f"yes:{pending.action_id}") is not None
    assert fake.runs == []
    mark_confirm_delivered_after_send(gate, "sc", pending.action_id)
    gate.handle_user_reply("sc", "yes")
    assert len(fake.runs) == 1


def test_organize_yes_id_blocked_until_confirm_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    base = tmp_path / "hearth"
    monkeypatch.setenv("HEARTH_DATA_DIR", str(base / "data"))
    monkeypatch.setenv("HEARTH_HEARTH_DB", str(base / "hearth.db"))
    monkeypatch.setenv("HEARTH_NB_ORGANIZE_FILES_ENABLED", "1")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    roots = tmp_path / "downloads"
    roots.mkdir()
    src = roots / "a.txt"
    src.write_text("x")
    from hearth_nb.file_organize import set_organize_roots_for_tests, set_trash_dir_for_tests

    set_organize_roots_for_tests([roots])
    set_trash_dir_for_tests(roots.parent / "trash")

    gate = _gate(tmp_path, persisted="0")
    steps, digest = build_bound_plan_payload(
        [{"op": "move", "from": str(src), "to": str(roots / "Out")}]
    )
    gate.request(
        "org",
        action_type="apply_file_organize_plan",
        impact=ImpactTag.DESTRUCTIVE,
        summary=format_bound_plan_summary(steps),
        payload={
            BOUND_PLAN_PAYLOAD_KEY: steps,
            BOUND_HASH_PAYLOAD_KEY: digest,
        },
    )
    pending = gate.get_pending("org")
    assert pending is not None
    gate.register_executor(
        "apply_file_organize_plan",
        lambda payload: execute_file_organize_plan(
            approval_id=str(payload.get("action_id") or pending.action_id),
            chat_id="org",
            bound_plan=payload[BOUND_PLAN_PAYLOAD_KEY],
            bound_plan_hash_value=payload[BOUND_HASH_PAYLOAD_KEY],
        ),
    )
    assert gate.handle_user_reply("org", f"yes:{pending.action_id}") is not None
    assert src.exists()
    mark_confirm_delivered_after_send(gate, "org", pending.action_id)
    out = gate.handle_user_reply("org", f"yes:{pending.action_id}")
    assert out is not None and "moved" in out.lower()


def test_failed_send_does_not_mark_confirm_delivered(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    gate = _gate(tmp_path, persisted="0")
    register_shortcut_gate_executor(gate)
    gate.request(
        "chat",
        action_type="run_shortcut",
        impact=ImpactTag.OUTBOUND,
        summary="Run 'Hearth Test'? yes/no",
        payload={"name": "Hearth Test", "shortcut_uuid": _HEARTH_TEST_ID},
    )
    pending = gate.get_pending("chat")
    assert pending is not None
    assert not gate.mark_confirm_delivered(
        "wrong-approval-id", chat_id="chat", user_id=pending.user_id
    )
    assert not pending_confirm_delivered(gate.get_pending("chat") or pending)


def test_identical_prompts_mark_only_sent_approval_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    gate = _gate(tmp_path, persisted="1")
    shared_summary = "Run send_email: body='hi', subject='Hello', to_address='ada@example.com'"
    payload = {"to_address": "ada@example.com", "subject": "Hello", "body": "hi"}
    gate.register_executor("send_email", lambda _p: "ok")
    gate.request(
        "chat-a",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary=shared_summary,
        payload=payload,
        user_id="owner",
    )
    gate.request(
        "chat-b",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary=shared_summary,
        payload=payload,
        user_id="owner",
    )
    pending_a = gate.get_pending("chat-a")
    pending_b = gate.get_pending("chat-b")
    assert pending_a is not None and pending_b is not None
    assert pending_a.action_id != pending_b.action_id
    mark_confirm_delivered_after_send(
        gate, "chat-a", pending_a.action_id, user_id="owner"
    )
    assert pending_confirm_delivered(gate.get_pending("chat-a") or pending_a)
    assert not pending_confirm_delivered(gate.get_pending("chat-b") or pending_b)


def test_run_shortcut_refuses_when_side_store_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "0")
    memory = PendingApprovalStore(tmp_path / "broken.db")
    memory._organize_store = None  # type: ignore[attr-defined]
    gate = ApprovalGate(memory)
    register_shortcut_gate_executor(gate)
    reply = gate.request(
        "x",
        action_type="run_shortcut",
        impact=ImpactTag.OUTBOUND,
        summary="Run 'Hearth Test'? yes/no",
        payload={"name": "Hearth Test"},
    )
    assert reply == MSG_APPROVALS_STORE_UNAVAILABLE


def test_run_shortcut_turn_handler_store_unavailable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from hearth_nb.shortcuts.turn import handle_shortcut_run_turn

    monkeypatch.setenv("HEARTH_NB_SHORTCUTS_ENABLED", "true")
    monkeypatch.setattr(
        "hearth_nb.shortcuts.turn.try_open_shortcuts_approvals_store",
        lambda _data_dir: None,
    )
    fake = _FakeShortcutsRunner()
    set_shortcuts_runner_for_tests(fake)
    reply = handle_shortcut_run_turn(
        "run Hearth Test",
        chat_id="c",
        data_dir=tmp_path,
    )
    assert reply == MSG_APPROVALS_STORE_UNAVAILABLE
    assert fake.runs == []