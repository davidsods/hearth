"""HEA-182: registry coverage, negative controls, and scripted Telegram scenarios."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from hearth_nb.acceptance.suite import (
    capability_refusal,
    load_handlers,
    load_registry,
    preference_recalled,
    reminder_cancelled,
    run_registry,
    sources_line,
    validate_use_cases,
)

pytestmark = pytest.mark.acceptance


def test_registry_rejects_a_use_case_with_no_scenario() -> None:
    with pytest.raises(ValueError, match="no scenario"):
        validate_use_cases(
            [
                {
                    "id": "empty",
                    "description": "missing scenarios",
                    "flag": None,
                    "engine": "hearth-nb",
                    "engine_supported": False,
                    "scenarios": [],
                }
            ]
        )


def test_registry_rejects_a_missing_handler() -> None:
    with pytest.raises(ValueError, match="does not exist"):
        validate_use_cases(
            [
                {
                    "id": "orphan",
                    "description": "handler missing",
                    "flag": None,
                    "engine": "hearth-nb",
                    "engine_supported": True,
                    "scenarios": [{"id": "missing", "handler": "not_a_real_handler"}],
                }
            ],
            {},
        )


def test_checked_in_registry_has_a_scenario_and_a_handler() -> None:
    cases = load_registry()
    handlers = load_handlers()
    validate_use_cases(cases, handlers)
    assert any(case["id"] == "reminders" and case["engine_supported"] for case in cases)
    assert any(case["id"] == "skills" and not case["engine_supported"] for case in cases)


def test_negative_controls_can_fail() -> None:
    with pytest.raises(AssertionError):
        capability_refusal("I can't do that.", "reminder")
    with pytest.raises(AssertionError):
        preference_recalled("Your favorite color is green.", None, "green")
    with pytest.raises(AssertionError):
        reminder_cancelled(
            "Reminder cancelled.",
            [{"text": "call the dentist", "status": "pending"}],
            needle="dentist",
        )
    with pytest.raises(AssertionError):
        sources_line("Rome is the capital of Italy.", url="https://example.test/rome", title="Rome")


def test_suite_reports_pass_fail_and_gap(tmp_path: Path) -> None:
    report = asyncio.run(run_registry(tmp_path))
    print(report.text)
    assert report.fail == 0, report.text
    assert report.passed >= 2
    assert report.gap >= 1
    assert "PASS" in report.text
    assert "GAP" in report.text
    assert "totals:" in report.text
