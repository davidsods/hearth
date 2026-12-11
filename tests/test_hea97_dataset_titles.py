"""HEA-97: every expected calendar title in the dataset loads as a string.

An unquoted `title: 1:1` is read by YAML as the base-60 integer 61, so the
CalendarEventParseCheck for hea97-one-on-one-thursday-4pm could never pass.
"""

from __future__ import annotations

from pathlib import Path

import yaml

DATASET = Path(__file__).resolve().parents[1] / "evals" / "hea97-calendar-write.yaml"


def _parse_checks() -> list[tuple[str, dict]]:
    data = yaml.safe_load(DATASET.read_text(encoding="utf-8"))
    out: list[tuple[str, dict]] = []
    for case in data["cases"]:
        for ev in case.get("evaluators") or []:
            if isinstance(ev, dict) and "CalendarEventParseCheck" in ev:
                out.append((case["name"], ev["CalendarEventParseCheck"]))
    return out


def test_every_expected_title_is_a_string() -> None:
    checks = _parse_checks()
    assert checks, "no CalendarEventParseCheck found"
    bad = [(name, cfg.get("title")) for name, cfg in checks if not isinstance(cfg.get("title"), str)]
    assert bad == []


def test_one_on_one_title_is_literal() -> None:
    titles = dict((name, cfg.get("title")) for name, cfg in _parse_checks())
    assert titles["hea97-one-on-one-thursday-4pm"] == "1:1"


def test_every_parse_check_passes_against_the_parser() -> None:
    import pytest

    mod = pytest.importorskip("hearth_nb_dev.eval.calendar_write_evaluators")
    from types import SimpleNamespace

    data = yaml.safe_load(DATASET.read_text(encoding="utf-8"))
    failures = []
    for case in data["cases"]:
        for ev in case.get("evaluators") or []:
            if isinstance(ev, dict) and "CalendarEventParseCheck" in ev:
                check = mod.CalendarEventParseCheck(**ev["CalendarEventParseCheck"])
                result = check.evaluate(SimpleNamespace(inputs=case["inputs"]))
                if not (result is True or getattr(result, "value", False) is True):
                    failures.append((case["name"], getattr(result, "reason", result)))
    assert failures == []
