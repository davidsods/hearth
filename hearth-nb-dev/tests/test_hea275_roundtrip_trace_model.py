"""HEA-275: roundtrip grader expect_trace_model assertion.

Lives with the other roundtrip harness tests (hearth-nb-dev), which need the
hearth_daemon package that telegram_roundtrip imports.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

pytest.importorskip("hearth_nb_dev")

REPO = Path(__file__).resolve().parents[2]


# ---------------------------------------------------------------- roundtrip trace model


def _suite(tmp_path: Path, extra: str) -> Path:
    path = tmp_path / "suite.yaml"
    path.write_text(
        "name: t\ncases:\n  - name: m\n    message: hi\n    expect_regex: ok\n"
        "    max_latency_s: 30\n" + extra,
        encoding="utf-8",
    )
    return path


def test_expect_trace_model_loaded_from_hea46_suite() -> None:
    from hearth_nb_dev.telegram_roundtrip import load_suite

    suite = load_suite(REPO / "evals/roundtrip/hea46-active-model.yaml")
    case = next(c for c in suite.cases if c.name == "hea46-what-model")
    assert case.expect_trace_model == "nanbeige"
    assert case.needs_trace


@pytest.mark.parametrize("bad", ["''", "'  '", "3", "[]"])
def test_expect_trace_model_must_be_non_empty_string(tmp_path: Path, bad: str) -> None:
    from hearth_nb_dev.telegram_roundtrip import RoundtripUsage, load_suite

    with pytest.raises(RoundtripUsage, match="expect_trace_model"):
        load_suite(_suite(tmp_path, f"    expect_trace_model: {bad}\n"))


def _grade(tmp_path: Path, trace: dict[str, Any] | None) -> list[str]:
    from hearth_nb_dev.telegram_roundtrip import grade_attempt, load_suite

    case = load_suite(_suite(tmp_path, "    expect_trace_model: nanbeige\n")).cases[0]
    return grade_attempt(case, "ok", 0.1, trace)


def test_trace_model_assertion_passes_for_nanbeige(tmp_path: Path) -> None:
    assert _grade(tmp_path, {"model": "nanbeige/Nanbeige4.3-3B:q6_k", "spans": []}) == []
    assert _grade(
        tmp_path,
        {"model": "", "spans": [{"kind": "model", "attrs": {"model": "Nanbeige4.3-3B"}}]},
    ) == []


def test_trace_model_assertion_fails_for_other_or_missing_model(tmp_path: Path) -> None:
    failures = _grade(tmp_path, {"model": "gpt-oss:20b", "spans": []})
    assert failures and "gpt-oss:20b" in failures[0]
    failures = _grade(tmp_path, {"model": "", "spans": []})
    assert failures and "records no model" in failures[0]
    failures = _grade(
        tmp_path,
        {
            "model": "nanbeige/Nanbeige4.3-3B:q6_k",
            "spans": [{"kind": "model", "attrs": {"model": "gpt-oss:20b"}}],
        },
    )
    assert failures and "gpt-oss:20b" in failures[0]
    failures = _grade(
        tmp_path,
        {
            "model": "",
            "spans": [{"kind": "model", "attrs": {"response_model": "nanbeige/Nanbeige4.3-3B"}}],
        },
    )
    assert failures == []
    failures = _grade(tmp_path, None)
    assert failures and "no HEA-77 trace" in failures[0]
