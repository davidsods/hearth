"""Load eval YAML datasets (schema check)."""

from __future__ import annotations

import pytest

from hearth_daemon.eval.loader import REPO_ROOT, V2_DATASET, list_dataset_files, load_dataset
from hearth_daemon.eval.models import HearthEvalInputs


def test_all_eval_datasets_load() -> None:
    paths = list_dataset_files()
    assert paths, "expected evals/*.yaml"
    for path in paths:
        if path.name in {
            "injection-suite.yaml",
            "hea97-calendar-write.yaml",
            "hea92-contacts.yaml",
            "reliability-research.yaml",
        }:
            continue  # custom evaluators; registered in hearth_nb_dev.eval (HEA-213, HEA-97, HEA-92, HEA-98)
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


def test_pending_regressions_load_outside_the_baselined_suites() -> None:
    evals_dir = V2_DATASET.parent
    pending = evals_dir / "regression-pending.yaml"
    cases = {case.name: case for case in load_dataset(pending).cases}
    assert cases["hea209_sf_weather_search"].metadata["source"] == "HEA-209"
    for name, kind in (
        ("hea210_pdf_document_needle", "pdf"),
        ("hea210_txt_caption_document_needle", "text"),
    ):
        case = cases[name]
        assert case.metadata["source"] == "HEA-210"
        assert case.inputs["document"]["kind"] == kind

    assert not list((evals_dir / "baselines").rglob("regression-pending.json"))
    for path in (
        V2_DATASET,
        evals_dir / "reliability-web-search.yaml",
        evals_dir / "reliability-telegram-documents.yaml",
    ):
        assert cases.keys().isdisjoint(case.name for case in load_dataset(path).cases)


def test_v2_dataset_has_areas_and_minimum_cases() -> None:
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