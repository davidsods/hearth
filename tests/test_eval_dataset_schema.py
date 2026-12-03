"""Load eval YAML datasets (schema check)."""

from __future__ import annotations

import pytest

from hearth_daemon.eval.loader import list_dataset_files, load_dataset


def test_all_eval_datasets_load() -> None:
    paths = list_dataset_files()
    assert paths, "expected evals/*.yaml"
    for path in paths:
        ds = load_dataset(path)
        assert ds.cases
        for case in ds.cases:
            assert case.name
            assert case.evaluators, f"{case.name} missing evaluators"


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