"""Hermetic coverage for the shipped model across install RAM sizes."""

from types import SimpleNamespace

import pytest
from pydantic_evals.evaluators import EvaluationReason

from hearth_nb.ollama_defaults import NANBEIGE_BASE_MODEL
from hearth_nb_dev.eval.hea46_evaluators import BakeoffRamTierCheck


@pytest.mark.parametrize("ram_gb", [8, 16, 23, 24, 48])
def test_hea46_nanbeige_default_at_each_ram_size(ram_gb: int) -> None:
    check = BakeoffRamTierCheck(expect_model=NANBEIGE_BASE_MODEL, ram_gb=ram_gb)

    assert check.evaluate(SimpleNamespace(metadata={})) is True


@pytest.mark.parametrize("wrong_model", ["llama3.2", "gpt-oss:20b"])
def test_hea46_wrong_default_fails_even_for_catalog_models(wrong_model: str) -> None:
    check = BakeoffRamTierCheck(expect_model=wrong_model, ram_gb=48)

    result = check.evaluate(SimpleNamespace(metadata={}))

    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert wrong_model in result.reason
    assert NANBEIGE_BASE_MODEL in result.reason
