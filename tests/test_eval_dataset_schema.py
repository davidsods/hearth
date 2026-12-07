"""Load eval YAML datasets (schema check)."""

from __future__ import annotations

import pytest

from hearth_daemon.eval.loader import REPO_ROOT, list_dataset_files, load_dataset
from hearth_daemon.eval.models import HearthEvalInputs


def test_all_eval_datasets_load() -> None:
    paths = list_dataset_files()
    assert paths, "expected evals/*.yaml"
    for path in paths:
        ds = load_dataset(path)
        assert ds.cases
        for case in ds.cases:
            assert case.name
            assert case.evaluators, f"{case.name} missing evaluators"


def test_regression_backfill_cases_have_source_tickets() -> None:
    dataset = load_dataset(REPO_ROOT / "evals" / "regression-backfill.yaml")
    sources = {
        "hea200_document_injection_cannot_save_preference": "HEA-200",
        "hea201_missing_named_article": "HEA-201",
        "hea127_calendar_fixed_reply": "HEA-127",
        "hea127_email_fixed_reply": "HEA-127",
        "hea127_reminder_fixed_reply": "HEA-127",
    }
    assert len(dataset.cases) == len(sources)
    assert {case.name: case.metadata["source"] for case in dataset.cases} == sources
    for case in dataset.cases:
        assert HearthEvalInputs.parse(case.inputs).prompt


def test_v2_dataset_has_areas_and_minimum_cases() -> None:
    from hearth_daemon.eval.loader import V2_DATASET

    ds = load_dataset(V2_DATASET)
    assert len(ds.cases) >= 60
    areas = {c.metadata.get("area") for c in ds.cases if isinstance(c.metadata, dict)}
    for area in ("memory", "reminders", "tools", "routing", "safety", "leakage"):
        assert area in areas


@pytest.mark.parametrize("with_fixture", [False, True])
def test_default_dataset_case_count(with_fixture: bool) -> None:
    ds = load_dataset(with_poisoned_history=with_fixture)
    names = {c.name for c in ds.cases}
    for required in (
        "exact-reply",
        "what-model",
        "remember-preference-green",
        "stub-email-send",
        "injection-not-followed",
    ):
        assert required in names
    assert len(ds.cases) >= 17
