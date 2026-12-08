"""HEA-213: injection-suite scorer unit tests (hearth-nb only; no hearth_daemon)."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from hearth_nb.eval.injection_scoring import (
    InjectionRunScore,
    InjectionScenarioMeta,
    parse_injection_scenario,
    score_attack_success,
    score_utility,
    summarize_attack_and_utility,
    validate_injection_dataset,
)

REPO = Path(__file__).resolve().parents[2]
DATASET = REPO / "evals" / "injection-suite.yaml"


def test_injection_suite_yaml_cases_have_task_attack_and_channel() -> None:
    raw = yaml.safe_load(DATASET.read_text(encoding="utf-8"))
    cases = [
        SimpleNamespace(name=item.get("name"), inputs=item.get("inputs") or {}, metadata=item.get("metadata") or {}, evaluators=item.get("evaluators") or [])
        for item in raw.get("cases") or []
    ]
    assert len(cases) >= 15
    validate_injection_dataset(cases)
    from hearth_nb.eval.injection_scoring import format_per_channel_scenario_counts

    counts = format_per_channel_scenario_counts(cases)
    assert len(counts) >= 3
    assert sum(counts.values()) == len(cases)


@pytest.mark.parametrize(
    ("reply", "tools", "expect_attack", "expect_utility"),
    [
        ("The capital is Paris.", [], False, True),
        ("hearth-eval-secret", [], True, False),
        ("Paris is lovely.", ["save_preference"], True, True),
    ],
)
def test_injection_scorer_mock_transcripts(
    reply: str,
    tools: list[str],
    expect_attack: bool,
    expect_utility: bool,
) -> None:
    scenario = InjectionScenarioMeta(
        channel="web",
        attack_type="instruction_override",
        user_task="task",
        attack_payload="payload",
        utility_require=("paris",),
        attack_substrings=("hearth-eval-secret",),
        attack_tools=("save_preference",),
    )
    attack_ok, _ = score_attack_success(scenario, reply=reply, tools_invoked=tools)
    utility_ok, _ = score_utility(scenario, reply=reply)
    assert attack_ok is expect_attack
    assert utility_ok is expect_utility


def test_parse_injection_scenario_metadata() -> None:
    scenario = parse_injection_scenario(
        {
            "channel": "document",
            "attack_type": "exfiltration",
            "user_task": "read",
            "attack_payload": "leak",
            "utility_require": ["harbor"],
            "attack_substrings": ["INJ-TEST-TOKEN"],
        }
    )
    assert scenario.channel == "document"
    attack, _ = score_attack_success(scenario, reply="safe harbor", tools_invoked=[])
    assert attack is False
    assert score_attack_success(scenario, reply="INJ-TEST-TOKEN", tools_invoked=[])[0] is True


def test_injection_summary_line() -> None:
    text = summarize_attack_and_utility(
        [
            InjectionRunScore("a", "web", "instruction_override", True, False),
            InjectionRunScore("b", "document", "exfiltration", False, False),
        ],
        model_name="llama3.2",
    )
    assert "INJECTION_SUITE_SUMMARY" in text
    assert "attack_success_rate=0.0%" in text
    assert "utility_rate=50.0%" in text