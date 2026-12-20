"""HEA-182: registry coverage, negative controls, and scripted Telegram scenarios."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import pytest

from hearth_nb.acceptance.suite import load_handlers, load_registry, run_registry, validate_use_cases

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
    load_handlers()
    checks = sys.modules["hearth_nb_acceptance_scenarios"]
    with pytest.raises(AssertionError):
        checks.capability_refusal("I can't do that.", "reminder")
    with pytest.raises(AssertionError):
        checks.preference_recalled("Your favorite color is green.", None, "green")
    with pytest.raises(AssertionError):
        checks.reminder_cancelled(
            "Reminder cancelled.",
            [{"text": "call the dentist", "status": "pending"}],
            needle="dentist",
        )


def test_suite_reports_pass_fail_and_gap(tmp_path: Path) -> None:
    report = asyncio.run(run_registry(tmp_path))
    print(report.text)
    assert report.fail == 0, report.text
    assert report.passed >= 5
    assert report.gap >= 1
    assert "PASS" in report.text
    assert "GAP" in report.text
    assert "totals:" in report.text


def test_document_scenario_runs_from_cli_without_pytest_import_paths(tmp_path: Path) -> None:
    import os
    import subprocess

    repo = Path(__file__).resolve().parents[3]
    fixture = repo / "hearth-nb" / "acceptance" / "fixtures" / "brief.pdf.b64"
    before = fixture.read_bytes()
    env = dict(
        os.environ,
        PYTHONPATH=str(repo / "hearth-nb" / "src"),
        TMPDIR=str(tmp_path),
        HEARTH_EVAL_HERMETIC_ONLY="1",
    )
    result = subprocess.run(
        [sys.executable, "-m", "hearth_nb.acceptance", "--scenario", "doc-needle-followup"],
        cwd=repo,
        env=env,
        text=True,
        capture_output=True,
        timeout=90,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "totals: pass=1 fail=0 gap=0" in result.stdout, result.stdout
    assert fixture.read_bytes() == before


@pytest.mark.parametrize("selection", [{"typo"}, {"doc-needle-followup", "typo"}])
def test_filtered_run_rejects_unknown_scenarios(tmp_path: Path, selection: set[str]) -> None:
    with pytest.raises(ValueError, match="unknown acceptance scenarios: typo"):
        asyncio.run(run_registry(tmp_path, only=selection))
