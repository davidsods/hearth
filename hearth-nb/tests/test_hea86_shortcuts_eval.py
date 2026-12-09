"""HEA-86 feature eval twins (deterministic shortcut run handler + fake CLI)."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from hearth_nb.shortcuts.turn import handle_shortcut_run_turn
from hearth_nb.tools.shortcuts import set_shortcuts_runner_for_tests

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals/features/hea86-shortcuts.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_FLAG = "HEARTH_NB_SHORTCUTS_ENABLED"


class _TwinRunner:
    list_body: str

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


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c["name"])
def test_eval_case_shortcut_turn(
    case: dict, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    meta = case["metadata"]
    monkeypatch.setenv(_FLAG, "1")
    list_body = str(
        meta.get("shortcuts_eval_list")
        or (
            "Hearth Test\t11111111-1111-1111-1111-111111111111\n"
            "Lights On\t22222222-2222-2222-2222-222222222222\n"
        )
    )
    runner = _TwinRunner(list_body)
    set_shortcuts_runner_for_tests(runner)
    prompt = case["inputs"]["prompt"]
    reply = handle_shortcut_run_turn(
        prompt,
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