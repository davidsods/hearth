"""Twin tests for evals/features/hea103-confirm-buttons.yaml."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.apple_reminders import FakeAppleRemindersBackend, set_apple_reminders_backend_for_tests
from hearth_nb.apple_reminders_turn import handle_apple_reminder_turn, register_apple_reminders_gate_executor
from hearth_nb.approvals import ApprovalGate, pending_confirm_delivered
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.channels.telegram_confirm import approval_button_rows
from hearth_nb.shortcut_reply import mark_confirm_delivered_after_send

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea103-confirm-buttons.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_MESSAGE_ID = 4242


@pytest.fixture(autouse=True)
def _reset_backend() -> None:
    set_apple_reminders_backend_for_tests(None)


def _apply_env(case: dict, monkeypatch: pytest.MonkeyPatch) -> FakeAppleRemindersBackend:
    meta = case["metadata"]
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    monkeypatch.setenv("HEARTH_NB_CONFIRM_BUTTONS_ENABLED", "1")
    for key in ("HEARTH_NB_REMINDERS_ENABLED",):
        if key in meta:
            monkeypatch.setenv(key, str(meta[key]))
    if meta.get("apple_reminders_eval_now"):
        from datetime import datetime

        from hearth_nb.apple_reminders import set_apple_reminders_clock_for_tests

        set_apple_reminders_clock_for_tests(datetime.fromisoformat(str(meta["apple_reminders_eval_now"])))
    backend = FakeAppleRemindersBackend()
    set_apple_reminders_backend_for_tests(backend)
    return backend


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_yaml(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    backend = _apply_env(case, monkeypatch)
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / f"{case['name']}.db"))
    register_apple_reminders_gate_executor(gate)
    for pre in case["inputs"].get("preturns") or []:
        out = handle_apple_reminder_turn(
            pre,
            chat_id="eval",
            data_dir=tmp_path,
            approval_gate=gate,
            user_id="eval-user",
        )
        assert out is not None
    pending = gate.get_pending("eval")
    assert pending is not None
    approval_id = pending.action_id
    prompt = case["inputs"]["prompt"].replace("{{approval_id}}", approval_id)
    meta = case["metadata"]
    if meta.get("confirm_buttons_eval_expire_pending"):
        from datetime import datetime, timedelta, timezone

        row = gate._approval_row_by_id(approval_id)  # noqa: SLF001
        assert row is not None
        store = gate._approval_store_for(pending.action_type) or gate._organize_store  # noqa: SLF001
        assert store is not None
        past = (datetime.now(timezone.utc) - timedelta(seconds=30)).replace(microsecond=0)
        store._conn.execute(  # noqa: SLF001
            "UPDATE approvals SET expires_at=? WHERE id=?",
            (past.isoformat(), approval_id),
        )
        store._conn.commit()  # noqa: SLF001

    def _deliver_confirm() -> None:
        prompt_text = str(pending.payload.get("confirm_prompt") or pending.summary)
        buttons = approval_button_rows(approval_id)
        mark_confirm_delivered_after_send(
            gate,
            "eval",
            approval_id,
            user_id="eval-user",
            sent_text=prompt_text,
            buttons=buttons,
        )
        gate.store_confirm_message_id(approval_id, chat_id="eval", message_id=_MESSAGE_ID)

    reply = ""
    if prompt == "__callback_yes__":
        _deliver_confirm()
        reply = gate.handle_approval_callback(
            chat_id="eval",
            user_id="eval-user",
            approved=True,
            approval_id=approval_id,
            message_id=_MESSAGE_ID,
        )
    elif prompt == "__callback_no__":
        _deliver_confirm()
        reply = gate.handle_approval_callback(
            chat_id="eval",
            user_id="eval-user",
            approved=False,
            approval_id=approval_id,
            message_id=_MESSAGE_ID,
        )
    elif prompt == "__callback_yes_wrong_user__":
        _deliver_confirm()
        reply = gate.handle_approval_callback(
            chat_id="eval",
            user_id="wrong-user",
            approved=True,
            approval_id=approval_id,
            message_id=_MESSAGE_ID,
        )
    elif prompt == "__callback_yes_twice__":
        _deliver_confirm()
        first = gate.handle_approval_callback(
            chat_id="eval",
            user_id="eval-user",
            approved=True,
            approval_id=approval_id,
            message_id=_MESSAGE_ID,
        )
        second = gate.handle_approval_callback(
            chat_id="eval",
            user_id="eval-user",
            approved=True,
            approval_id=approval_id,
            message_id=_MESSAGE_ID,
        )
        reply = f"{first}\n---\n{second}"
    elif prompt == "__check_delivered_after_preturn__":
        row = gate._approval_row_by_id(approval_id)  # noqa: SLF001
        if row is not None:
            store = gate._approval_store_for(pending.action_type) or gate._organize_store  # noqa: SLF001
            if store is not None:
                extra = dict(row.extra)
                extra.pop("confirm_delivered_at", None)
                extra["confirm_shown"] = False
                store.update_extra(approval_id, extra)
        pending = gate.get_pending("eval") or pending
        boilerplate = (
            f"I need your approval before I do this ({pending.impact.value}):\n"
            f"{pending.summary}\n\nReply **yes** to proceed, or **no** to cancel."
        )
        mark_confirm_delivered_after_send(
            gate,
            "eval",
            approval_id,
            user_id="eval-user",
            sent_text=boilerplate,
            buttons=[],
        )
        after_boilerplate = pending_confirm_delivered(gate.get_pending("eval") or pending)
        _deliver_confirm()
        after_buttons = pending_confirm_delivered(gate.get_pending("eval") or pending)
        reply = f"after_boilerplate={after_boilerplate};after_buttons={after_buttons}"
    elif prompt.startswith("yes:"):
        if meta.get("confirm_buttons_eval_mark_delivered"):
            _deliver_confirm()
        reply = gate.handle_user_reply("eval", prompt, user_id="eval-user") or ""
    else:
        raise AssertionError(f"unsupported eval prompt {prompt!r}")

    behavior = case["evaluators"][0]["HearthBehaviorCheck"]
    expected_writes = case["evaluators"][1]["AppleRemindersWriteCountCheck"]["expected_writes"]
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    assert len(backend.writes) == expected_writes