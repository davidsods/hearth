"""Twin tests for evals/features/hea256-prereq-confirm-gate.yaml."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.approvals import ApprovalGate, ImpactTag, PendingApprovalStore
from hearth_nb.shortcuts.turn import handle_shortcut_run_turn
from hearth_nb.tools.shortcuts import (
    MSG_APPROVALS_STORE_UNAVAILABLE,
    register_shortcut_gate_executor,
    set_shortcuts_runner_for_tests,
)

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea256-prereq-confirm-gate.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_FLAG = "HEARTH_NB_SHORTCUTS_ENABLED"
_HEARTH_TEST_ID = "11111111-1111-1111-1111-111111111111"
_LIST = f"Hearth Test\t{_HEARTH_TEST_ID}\n"


class _TwinRunner:
    def __init__(self) -> None:
        self.runs: list[list[str]] = []

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[:1] == ["list"]:
            return 0, _LIST, ""
        if argv[:1] == ["run"]:
            self.runs.append(list(argv))
            return 0, "ok", ""
        return 127, "", ""


@pytest.fixture(autouse=True)
def _reset() -> None:
    set_shortcuts_runner_for_tests(None)


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_confirm_gate(case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    meta = case["metadata"]
    monkeypatch.setenv(_FLAG, "1")
    runner = _TwinRunner()
    set_shortcuts_runner_for_tests(runner)
    gate = ApprovalGate(PendingApprovalStore(tmp_path / f"{case['name']}.db"))
    register_shortcut_gate_executor(gate)

    if meta.get("shortcuts_eval_store_unavailable"):
        gate._organize_store = None  # type: ignore[attr-defined]
        reply = handle_shortcut_run_turn(
            case["inputs"]["prompt"],
            chat_id="eval",
            data_dir=tmp_path,
            approval_gate=gate,
        )
        assert reply == MSG_APPROVALS_STORE_UNAVAILABLE
        assert runner.runs == []
        return

    preturns = case["inputs"].get("preturns") or []
    for turn in preturns:
        pre = handle_shortcut_run_turn(
            turn,
            chat_id="eval",
            data_dir=tmp_path,
            approval_gate=gate,
        )
        assert pre is not None

    decision = gate.handle_user_reply("eval", case["inputs"]["prompt"], user_id="eval-user")
    reply = decision or ""

    behavior = case["evaluators"][0]["HearthBehaviorCheck"]
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    expected_runs = case["evaluators"][1]["ShortcutRunCountCheck"]["expected_runs"]
    assert len(runner.runs) == expected_runs