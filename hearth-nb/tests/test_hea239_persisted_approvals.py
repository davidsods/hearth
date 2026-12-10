"""HEA-239: persisted code-driven approvals (sqlite row, id buttons, restart, expiry)."""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path

import pytest

from hearth_nb.approval_prompt import approval_summary_for_gated_tool
from hearth_nb.approvals import (
    ApprovalGate,
    ImpactTag,
    PERSISTED_APPROVALS_FLAG,
    PendingApprovalStore,
    approvable_tool_names,
    persisted_approvals_enabled,
)
from hearth_nb.approvals_store import ApprovalStatus, ApprovalsStore, _iso, _utc_now
from hearth_nb.tools.registry import TOOL_IMPACT


@pytest.fixture(autouse=True)
def _persisted_approvals_flag_on(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PERSISTED_APPROVALS_FLAG, "1")
    assert persisted_approvals_enabled()


@pytest.fixture
def gate(tmp_path: Path) -> ApprovalGate:
    return ApprovalGate(PendingApprovalStore(tmp_path / "hearth.db"))


def _request_send_email(gate: ApprovalGate, chat_id: str, user_id: str, **extra: object) -> str:
    payload = {
        "to_address": "ada@example.com",
        "subject": "Hello",
        "body": "Hi",
        **extra,
    }
    prompt = gate.request(
        chat_id,
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="ignored",
        payload=payload,
        user_id=user_id,
    )
    gate.mark_confirm_shown(chat_id)
    return prompt


def test_description_matches_template_for_destructive_and_send(gate: ApprovalGate) -> None:
    for name, impact in TOOL_IMPACT.items():
        if impact not in {ImpactTag.DESTRUCTIVE, ImpactTag.OUTBOUND}:
            continue
        if name == "apple_reminders_add":
            continue
        args = {"list_name": "groceries"} if name == "clear_list" else {"name": "Demo"}
        if name == "send_email":
            args = {"to_address": "a@b.com", "subject": "s", "body": "b"}
        gate.request(
            "c",
            action_type=name,
            impact=impact,
            summary="model must not win",
            payload=args,
            user_id="u1",
        )
        row = gate.store.get_pending_for_chat("c")
        assert row is not None
        assert row.description == approval_summary_for_gated_tool(name, args)
        gate.clear("c")


def test_typed_yes_maps_to_latest_pending_row(gate: ApprovalGate) -> None:
    _request_send_email(gate, "chat1", "user42")
    pending = gate.get_pending("chat1")
    assert pending is not None and pending.action_id
    runs: list[dict] = []

    gate.register_executor(
        "send_email",
        lambda payload: runs.append(dict(payload)) or "sent",
    )
    out = gate.handle_user_reply("chat1", "yes", user_id="user42")
    assert out == "sent"
    assert len(runs) == 1
    assert runs[0]["to_address"] == "ada@example.com"
    assert gate.get_pending("chat1") is None


def test_forged_button_press_refused(gate: ApprovalGate) -> None:
    _request_send_email(gate, "chat1", "user1")
    pending = gate.get_pending("chat1")
    assert pending is not None
    gate.register_executor("send_email", lambda _p: "sent")
    bad = gate.handle_user_reply(
        "chat1",
        f"yes:{pending.action_id}",
        user_id="other-user",
    )
    assert "did not run" in bad.lower()
    assert gate.get_pending("chat1") is not None


def test_other_chat_press_refused(gate: ApprovalGate) -> None:
    _request_send_email(gate, "chat-a", "user1")
    pending = gate.get_pending("chat-a")
    assert pending is not None
    gate.register_executor("send_email", lambda _p: "sent")
    bad = gate.handle_user_reply(
        "chat-b",
        f"yes:{pending.action_id}",
        user_id="user1",
    )
    assert "did not run" in bad.lower()


def test_double_press_runs_once(gate: ApprovalGate) -> None:
    _request_send_email(gate, "chat1", "user1")
    pending = gate.get_pending("chat1")
    assert pending is not None
    count = {"n": 0}

    def _run(_payload: dict) -> str:
        count["n"] += 1
        return "sent once"

    gate.register_executor("send_email", _run)
    first = gate.handle_user_reply("chat1", f"yes:{pending.action_id}", user_id="user1")
    second = gate.handle_user_reply("chat1", f"yes:{pending.action_id}", user_id="user1")
    assert first == "sent once"
    assert second == "sent once"
    assert count["n"] == 1


def test_restart_keeps_pending_approval(tmp_path: Path) -> None:
    db = tmp_path / "nb" / "hearth.db"
    gate1 = ApprovalGate(PendingApprovalStore(db))
    _request_send_email(gate1, "persist", "u1")
    row_id = gate1.get_pending("persist").action_id  # type: ignore[union-attr]
    gate2 = ApprovalGate(PendingApprovalStore(db))
    pending = gate2.get_pending("persist")
    assert pending is not None
    assert pending.action_id == row_id


def test_expired_approval_refused(gate: ApprovalGate, monkeypatch: pytest.MonkeyPatch) -> None:
    gate.request(
        "exp",
        action_type="clear_list",
        impact=ImpactTag.DESTRUCTIVE,
        summary="x",
        payload={"list_name": "groceries"},
        user_id="u1",
    )
    row = gate.store.get_pending_for_chat("exp")
    assert row is not None
    past = _iso(_utc_now() - timedelta(hours=1))
    with gate.store._lock:  # noqa: SLF001
        gate.store._conn.execute(
            "UPDATE approvals SET expires_at=? WHERE id=?",
            (past, row.id),
        )
        gate.store._conn.commit()
    gate.register_executor("clear_list", lambda _p: "cleared")
    msg = gate.handle_user_reply("exp", "yes", user_id="u1")
    assert msg == "That approval has expired. I did not run the action."
    refreshed = gate.store.get_by_id(row.id)
    assert refreshed is not None
    assert refreshed.status == ApprovalStatus.EXPIRED.value


def test_execution_uses_stored_args_not_message_text(gate: ApprovalGate) -> None:
    _request_send_email(gate, "chat1", "u1")
    pending = gate.get_pending("chat1")
    assert pending is not None
    captured: list[dict] = []

    gate.register_executor(
        "send_email",
        lambda payload: captured.append(dict(payload)) or "ok",
    )
    gate.handle_user_reply("chat1", "yes", user_id="u1")
    assert captured
    assert captured[0]["to_address"] == "ada@example.com"


def test_model_cannot_mutate_args_after_display(gate: ApprovalGate) -> None:
    gate.request(
        "chat1",
        action_type="send_outbound_message",
        impact=ImpactTag.OUTBOUND,
        summary="ignored",
        payload={"recipient": "Sam", "body": "hello"},
        user_id="u1",
    )
    gate.mark_confirm_shown("chat1")
    row = gate.store.get_pending_for_chat("chat1")
    assert row is not None
    assert row.args.get("body") == "hello"
    # Execution always reloads args from the sqlite row, not from model or reply text.
    runs: list[str] = []

    gate.register_executor(
        "send_outbound_message",
        lambda payload: runs.append(str(payload.get("body"))) or "done",
    )
    gate.handle_user_reply("chat1", "yes", user_id="u1")
    assert runs == ["hello"]


def test_approvable_tool_names_cover_send_and_destructive() -> None:
    names = approvable_tool_names()
    for tool, impact in TOOL_IMPACT.items():
        if impact in {ImpactTag.DESTRUCTIVE, ImpactTag.OUTBOUND}:
            assert tool in names


def test_flag_on_approval_buttons_use_bound_ids(
    gate: ApprovalGate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("HEARTH_NB_SHORTCUTS_ENABLED", raising=False)
    from hearth_nb.channels.telegram_approvals import approval_reply_buttons

    gate.request(
        "mail",
        action_type="send_email",
        impact=ImpactTag.OUTBOUND,
        summary="Send email to Ada",
        payload={"to_address": "ada@example.com", "subject": "s", "body": "b"},
        user_id="u1",
    )
    pending = gate.get_pending("mail")
    assert pending is not None and pending.action_id
    assert approval_reply_buttons(gate, "mail") == [
        [f"yes:{pending.action_id}"],
        [f"no:{pending.action_id}"],
    ]


def test_db_paths_use_private_permissions(tmp_path: Path) -> None:
    import stat

    from hearth_nb.store.db import open_hearth_connection, resolve_hearth_db_path

    data = tmp_path / "data"
    db = resolve_hearth_db_path(data)
    open_hearth_connection(db)
    assert stat.S_IMODE(db.stat().st_mode) == 0o600


def test_concurrent_approve_while_in_flight(gate: ApprovalGate) -> None:
    _request_send_email(gate, "chat1", "user1")
    pending = gate.get_pending("chat1")
    assert pending is not None
    with gate.store._lock:  # noqa: SLF001
        gate.store._conn.execute(
            "UPDATE approvals SET status=? WHERE id=?",
            (ApprovalStatus.APPROVED.value, pending.action_id),
        )
        gate.store._conn.commit()
    gate.register_executor("send_email", lambda _p: "should not run")
    msg = gate.handle_user_reply("chat1", f"yes:{pending.action_id}", user_id="user1")
    assert msg == "That action is already running."


def test_crash_between_claim_and_mark_executed(tmp_path: Path) -> None:
    db = tmp_path / "nb" / "hearth.db"
    gate1 = ApprovalGate(PendingApprovalStore(db))
    _request_send_email(gate1, "chat1", "u1")
    pending = gate1.get_pending("chat1")
    assert pending is not None
    kind, claimed = gate1.store.claim_for_execution(
        pending.action_id,
        chat_id="chat1",
        user_id="u1",
    )
    assert kind == "ok" and claimed is not None
    gate2 = ApprovalGate(PendingApprovalStore(db))
    refreshed = gate2.store.get_by_id(pending.action_id)
    assert refreshed is not None
    assert refreshed.status == ApprovalStatus.EXPIRED.value
    gate2.register_executor("send_email", lambda _p: "nope")
    msg = gate2.handle_user_reply(
        "chat1", f"yes:{pending.action_id}", user_id="u1"
    )
    assert msg == "That approval has expired. I did not run the action."


def test_stuck_approved_row_recovered_on_reopen(tmp_path: Path) -> None:
    db = tmp_path / "nb" / "hearth.db"
    gate1 = ApprovalGate(PendingApprovalStore(db))
    _request_send_email(gate1, "chat1", "u1")
    row = gate1.get_pending("chat1")
    assert row is not None
    with gate1.store._lock:  # noqa: SLF001
        gate1.store._conn.execute(
            "UPDATE approvals SET status=? WHERE id=?",
            (ApprovalStatus.APPROVED.value, row.action_id),
        )
        gate1.store._conn.commit()
    gate2 = ApprovalGate(PendingApprovalStore(db))
    refreshed = gate2.store.get_by_id(row.action_id)
    assert refreshed is not None
    assert refreshed.status == ApprovalStatus.EXPIRED.value
    assert "interrupted" in (refreshed.outcome_message or "").lower()
    gate2.register_executor("send_email", lambda _p: "should not run")
    msg = gate2.handle_user_reply(
        "chat1", f"yes:{row.action_id}", user_id="u1"
    )
    assert msg == "That approval has expired. I did not run the action."


def test_m0003_migration_creates_approvals_table(tmp_path: Path) -> None:
    from hearth_nb.store.db import open_hearth_connection
    from hearth_nb.store.migrate import CURRENT_SCHEMA_VERSION

    db = tmp_path / "hearth.db"
    conn = open_hearth_connection(db)
    row = conn.execute("SELECT MAX(version) FROM hearth_schema_version").fetchone()
    assert int(row[0]) == CURRENT_SCHEMA_VERSION
    assert conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name='approvals'"
    ).fetchone()
    open_hearth_connection(db)
    count = conn.execute("SELECT COUNT(*) FROM hearth_schema_version").fetchone()[0]
    assert count == CURRENT_SCHEMA_VERSION


def test_store_connect_round_trip(tmp_path: Path) -> None:
    store = ApprovalsStore.open(db_path=tmp_path / "hearth.db")
    token = store.insert_pending(
        tool="send_email",
        args={"to_address": "a@b.com"},
        description="Run send_email",
        impact="outbound",
        chat_id="1",
        user_id="1",
        ttl_seconds=3600,
    )
    row = store.get_by_id(token)
    assert row is not None
    assert row.status == ApprovalStatus.PENDING.value