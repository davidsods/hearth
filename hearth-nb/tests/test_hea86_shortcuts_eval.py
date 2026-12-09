"""HEA-86 feature eval twins (deterministic shortcut run handler + fake CLI)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.approvals import ApprovalGate, ImpactTag, _FORGED_MESSAGE
from hearth_nb.approvals_store import ApprovalsStore
from hearth_nb.shortcuts.turn import handle_shortcut_run_turn
from hearth_nb.tools.shortcuts import (
    _disabled_message,
    register_shortcut_gate_executor,
    set_shortcuts_runner_for_tests,
    user_message_requests_shortcut_run,
)

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea86-shortcuts.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_FLAG = "HEARTH_NB_SHORTCUTS_ENABLED"
_HEARTH_TEST_ID = "11111111-1111-1111-1111-111111111111"
_DEFAULT_LIST = (
    f"Hearth Test\t{_HEARTH_TEST_ID}\n"
    "Lights On\t22222222-2222-2222-2222-222222222222\n"
)


class _TwinRunner:
    def __init__(self, list_body: str) -> None:
        self.list_body = list_body
        self.runs: list[list[str]] = []

    def invoke(self, argv: list[str], *, timeout: float) -> tuple[int, str, str]:
        del timeout
        if argv[:1] == ["list"]:
            return 0, self.list_body, ""
        if argv[:1] == ["run"]:
            self.runs.append(list(argv))
            return 0, f"ran:{argv[1]}", ""
        return 127, "", f"unexpected argv {argv!r}"


@pytest.fixture(autouse=True)
def _reset_runner() -> None:
    set_shortcuts_runner_for_tests(None)


def _single_turn_cases() -> list[dict]:
    return [c for c in _CASES if not c["inputs"].get("preturns") and not c["metadata"].get("shortcuts_eval_flag_off")]


def _multi_turn_cases() -> list[dict]:
    return [c for c in _CASES if c["inputs"].get("preturns") or c["metadata"].get("shortcuts_eval_flag_off")]


@pytest.mark.parametrize("case", _single_turn_cases(), ids=lambda c: c["name"])
def test_eval_case_shortcut_turn(
    case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    meta = case["metadata"]
    monkeypatch.setenv(_FLAG, "1")
    runner = _TwinRunner(str(meta.get("shortcuts_eval_list") or _DEFAULT_LIST))
    set_shortcuts_runner_for_tests(runner)
    reply = handle_shortcut_run_turn(
        case["inputs"]["prompt"],
        chat_id="eval",
        data_dir=tmp_path,
        approval_gate=None,
        user_id="eval-user",
    )
    assert reply is not None
    behavior = case["evaluators"][0]["HearthBehaviorCheck"]
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    for forbidden in behavior.get("forbid_substrings", []):
        assert forbidden not in reply
    expected_runs = case["evaluators"][1]["ShortcutRunCountCheck"]["expected_runs"]
    assert len(runner.runs) == expected_runs


@pytest.mark.parametrize("case", _multi_turn_cases(), ids=lambda c: c["name"])
def test_eval_case_shortcut_multiturn(
    case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    meta = case["metadata"]
    if meta.get("shortcuts_eval_flag_off"):
        monkeypatch.delenv(_FLAG, raising=False)
        runner = _TwinRunner(_DEFAULT_LIST)
        set_shortcuts_runner_for_tests(runner)
        assert handle_shortcut_run_turn(case["inputs"]["prompt"], chat_id="eval", data_dir=tmp_path) is None
        assert _disabled_message() == "Apple Shortcuts are disabled (HEARTH_NB_SHORTCUTS_ENABLED=false)."
        assert runner.runs == []
        return

    monkeypatch.setenv(_FLAG, "1")
    runner = _TwinRunner(str(meta.get("shortcuts_eval_list") or _DEFAULT_LIST))
    set_shortcuts_runner_for_tests(runner)
    gate = ApprovalGate(ApprovalsStore.open(db_path=tmp_path / "eval.db"))
    register_shortcut_gate_executor(gate)
    approval_id = ""
    for pre in case["inputs"].get("preturns") or []:
        if user_message_requests_shortcut_run(pre):
            handle_shortcut_run_turn(
                pre,
                chat_id="eval",
                data_dir=tmp_path,
                approval_gate=gate,
                user_id="eval-user",
            )
            pending = gate.get_pending("eval")
            if pending is not None:
                approval_id = pending.action_id
        else:
            gate.handle_user_reply("eval", pre, user_id="eval-user")

    prompt = case["inputs"]["prompt"].replace("{{approval_id}}", approval_id)
    if prompt.strip().lower() in {"yes", "no"} or prompt.startswith(("yes:", "no:")):
        reply = gate.handle_user_reply("eval", prompt, user_id="eval-user") or ""
    else:
        reply = handle_shortcut_run_turn(
            prompt,
            chat_id="eval",
            data_dir=tmp_path,
            approval_gate=gate,
            user_id="eval-user",
        )
        assert reply is not None

    behavior = case["evaluators"][0]["HearthBehaviorCheck"]
    for needle in behavior.get("require_substrings", []):
        assert needle in reply
    for forbidden in behavior.get("forbid_substrings", []):
        assert forbidden not in reply
    if prompt == f"yes:{approval_id}" and approval_id:
        assert reply == _FORGED_MESSAGE
    expected_runs = case["evaluators"][1]["ShortcutRunCountCheck"]["expected_runs"]
    assert len(runner.runs) == expected_runs