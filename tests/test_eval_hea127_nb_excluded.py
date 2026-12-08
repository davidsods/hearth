"""Cycle 6 guardrails (Product): old-daemon hea127 fixed replies never run on nb."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.nb_engine_support import nb_engine_gap_reason

REPO = Path(__file__).resolve().parents[1]
DATASET = REPO / "evals" / "regression-backfill.yaml"
HEA127 = ("hea127_calendar_fixed_reply", "hea127_email_fixed_reply", "hea127_reminder_fixed_reply")


def _cases():
    return {c.name: c for c in load_dataset(DATASET).cases}


@pytest.mark.parametrize("name", HEA127)
def test_hea127_fixed_replies_are_unsupported_on_nb(name: str) -> None:
    case = _cases()[name]
    reason = nb_engine_gap_reason(
        case_inputs=case.inputs, case_metadata=case.metadata, config=SimpleNamespace(engine="nb", test_model=None, mode="")
    )
    assert reason == "engine_supported=false"


@pytest.mark.parametrize("name", HEA127)
def test_hea127_fixed_replies_still_run_on_old_daemon(name: str) -> None:
    case = _cases()[name]
    reason = nb_engine_gap_reason(
        case_inputs=case.inputs, case_metadata=case.metadata, config=SimpleNamespace(engine="old", test_model=None, mode="")
    )
    assert reason is None
