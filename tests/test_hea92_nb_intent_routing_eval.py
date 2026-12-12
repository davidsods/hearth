"""HEA-92: contacts eval cases check intent against the hearth-nb router.

The shared IntentRoutingExpectation uses the frozen daemon router, which has no
`contact_lookup` intent, so every case in evals/hea92-contacts.yaml failed with
"unknown expected_intent 'contact_lookup'" on any model.
"""

from __future__ import annotations

import os
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

pytest.importorskip("pydantic_evals")
pytest.importorskip("hearth_nb_dev")

from hearth_nb_dev.eval.nb_routing_evaluators import NbIntentRoutingExpectation  # noqa: E402

DATASET = Path(__file__).resolve().parents[1] / "evals" / "hea92-contacts.yaml"
FLAG = "HEARTH_NB_CONTACTS_ENABLED"


def _ctx(prompt: str, **meta: object) -> SimpleNamespace:
    return SimpleNamespace(inputs={"prompt": prompt}, metadata=dict(meta))


def _ok(result: object) -> bool:
    return result is True or getattr(result, "value", False) is True


def test_contact_lookup_passes_with_case_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    ev = NbIntentRoutingExpectation(
        expected_intent="contact_lookup", require_route_tools=["find_contact"]
    )
    assert _ok(ev.evaluate(_ctx("What's Sam Miller's number?", flag=FLAG)))
    assert FLAG not in os.environ


def test_wrong_intent_fails_with_reason(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    ev = NbIntentRoutingExpectation(expected_intent="contact_lookup")
    result = ev.evaluate(_ctx("Tell me a joke about otters.", flag=FLAG))
    assert not _ok(result)
    assert "expected intent 'contact_lookup'" in result.reason


def test_unknown_intent_is_reported() -> None:
    result = NbIntentRoutingExpectation(expected_intent="not_an_intent").evaluate(
        _ctx("What's Sam Miller's number?")
    )
    assert not _ok(result)
    assert "unknown nb expected_intent" in result.reason


def test_dataset_routing_checks_pass(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(FLAG, raising=False)
    data = yaml.safe_load(DATASET.read_text(encoding="utf-8"))
    names = set()
    failures = []
    for case in data["cases"]:
        for ev in case.get("evaluators") or []:
            if not isinstance(ev, dict):
                continue
            names.update(ev)
            cfg = ev.get("NbIntentRoutingExpectation")
            if cfg is None:
                continue
            result = NbIntentRoutingExpectation(**cfg).evaluate(
                _ctx(case["inputs"]["prompt"], **(case.get("metadata") or {}))
            )
            if not _ok(result):
                failures.append((case["name"], getattr(result, "reason", result)))
    assert "IntentRoutingExpectation" not in names
    assert "NbIntentRoutingExpectation" in names
    assert failures == []
