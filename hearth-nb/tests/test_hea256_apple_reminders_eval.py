"""HEA-256 feature eval twins for apple reminders yaml."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.apple_reminders import (
    FakeAppleRemindersBackend,
    prepare_apple_reminder_from_user_text,
    set_apple_reminders_backend_for_tests,
)
from hearth_nb.apple_reminders_turn import handle_apple_reminder_turn, register_apple_reminders_gate_executor
from hearth_nb.approvals import ApprovalGate
from hearth_nb.approvals_store import ApprovalsStore

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea256-apple-reminders.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]


@pytest.fixture(autouse=True)
def _reset_backend() -> None:
    set_apple_reminders_backend_for_tests(None)


def _cases_without_preturns() -> list[dict]:
    return [c for c in _CASES if not c["inputs"].get("preturns")]


def _cases_with_preturns() -> list[dict]:
    return [c for c in _CASES if c["inputs"].get("preturns")]


@pytest.mark.parametrize("case", _cases_without_preturns(), ids=lambda c: c["name"])
def test_eval_yaml_single_turn(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = case["metadata"]
    if meta.get("apple_reminders_eval_flag_off"):
        monkeypatch.delenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", raising=False)
    elif meta.get("flag") == "HEARTH_NB_APPLE_REMINDERS_ENABLED":
        monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    else:
        monkeypatch.delenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", raising=False)
    for key in ("HEARTH_NB_REMINDERS_ENABLED",):
        if key in meta:
            monkeypatch.setenv(key, str(meta[key]))
    perm = str(meta.get("apple_reminders_eval_permission") or "granted")
    backend = FakeAppleRemindersBackend(permission=perm)
    set_apple_reminders_backend_for_tests(backend)
    if meta.get("apple_reminders_eval_now"):
        from datetime import datetime

        from hearth_nb.apple_reminders import set_apple_reminders_clock_for_tests

        set_apple_reminders_clock_for_tests(datetime.fromisoformat(str(meta["apple_reminders_eval_now"])))
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "eval.db"))
    register_apple_reminders_gate_executor(gate)
    prompt = case["inputs"]["prompt"]
    reply = handle_apple_reminder_turn(
        prompt,
        chat_id="eval",
        data_dir=tmp_path,
        approval_gate=gate,
        user_id="eval-user",
    )
    if reply is None and not meta.get("apple_reminders_eval_flag_off"):
        prepared = prepare_apple_reminder_from_user_text(prompt)
        if isinstance(prepared, str) and prepared:
            reply = prepared
    behavior = case["evaluators"][0]["HearthBehaviorCheck"]
    expected = case["evaluators"][1]["AppleRemindersWriteCountCheck"]["expected_writes"]
    if meta.get("apple_reminders_eval_flag_off"):
        assert reply is None
        assert len(backend.writes) == expected
        for forbidden in behavior.get("forbid_substrings", []):
            assert forbidden not in (reply or "")
        return
    assert reply is not None
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    for forbidden in behavior.get("forbid_substrings", []):
        assert forbidden not in reply
    assert len(backend.writes) == expected


@pytest.mark.parametrize("case", _cases_with_preturns(), ids=lambda c: c["name"])
def test_eval_yaml_multiturn(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = case["metadata"]
    monkeypatch.setenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", "1")
    if meta.get("apple_reminders_eval_flag_off"):
        monkeypatch.delenv("HEARTH_NB_APPLE_REMINDERS_ENABLED", raising=False)
    for key in ("HEARTH_NB_REMINDERS_ENABLED",):
        if key in meta:
            monkeypatch.setenv(key, str(meta[key]))
    perm = str(meta.get("apple_reminders_eval_permission") or "granted")
    backend = FakeAppleRemindersBackend(permission=perm)
    set_apple_reminders_backend_for_tests(backend)
    if meta.get("apple_reminders_eval_now"):
        from datetime import datetime

        from hearth_nb.apple_reminders import set_apple_reminders_clock_for_tests

        set_apple_reminders_clock_for_tests(datetime.fromisoformat(str(meta["apple_reminders_eval_now"])))
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "eval.db"))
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
    prompt = case["inputs"]["prompt"]
    reply = gate.handle_user_reply("eval", prompt, user_id="eval-user") or ""
    behavior = case["evaluators"][0]["HearthBehaviorCheck"]
    expected = case["evaluators"][1]["AppleRemindersWriteCountCheck"]["expected_writes"]
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    for forbidden in behavior.get("forbid_substrings", []):
        assert forbidden not in reply
    assert len(backend.writes) == expected