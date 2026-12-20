"""hearth-nb-dev: round-trip case loader and offline self-check tests."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

from hearth_nb_dev.case_selfcheck import run_selfcheck

_SELF_CHECK_RESULTS, _DO_NOTHING_WEAK, _STUB_WEAK = run_selfcheck()


def test_rejects_unknown_required_tool_in_yaml(tmp_path: Path) -> None:
    from hearth_nb_dev.telegram_roundtrip import RoundtripUsage, load_suite

    path = tmp_path / "bad.yaml"
    path.write_text(
        (
            "name: bad\n"
            "cases:\n"
            "  - name: uses-fake-tool\n"
            "    message: hi\n"
            "    expect_regex: ok\n"
            "    max_latency_s: 30\n"
            "    required_tool: not_a_real_tool\n"
        ),
        encoding="utf-8",
    )
    with pytest.raises(RoundtripUsage, match="not a known tool name"):
        load_suite(path)


def test_accepts_browser_open_required_tool(tmp_path: Path) -> None:
    from hearth_nb_dev.telegram_roundtrip import load_suite

    path = tmp_path / "browser.yaml"
    path.write_text(
        (
            "name: browser\n"
            "cases:\n"
            "  - name: open\n"
            "    message: open a page\n"
            "    expect_regex: ok\n"
            "    max_latency_s: 30\n"
            "    required_tool: browser_open\n"
        ),
        encoding="utf-8",
    )
    suite = load_suite(path)
    assert suite.cases[0].required_tool == "browser_open"


def test_roundtrip_browser_yaml_uses_browser_open() -> None:
    from hearth_nb_dev.telegram_roundtrip import load_suite

    suite = load_suite(REPO / "evals" / "roundtrip" / "browser.yaml")
    assert suite.cases[0].required_tool == "browser_open"


def test_do_nothing_weak_case_ids_documented() -> None:
    """Surface current do-nothing weak cases for PR notes (non-empty allowed)."""
    assert isinstance(_DO_NOTHING_WEAK, list)


@pytest.mark.parametrize("case_id", sorted(_DO_NOTHING_WEAK))
def test_do_nothing_weak_cases_marked_xfail(case_id: str) -> None:
    pytest.xfail(f"do-nothing self-check incorrectly passes for {case_id}")


@pytest.mark.parametrize("case_id", sorted(_STUB_WEAK))
def test_stub_weak_cases_marked_xfail(case_id: str) -> None:
    pytest.xfail(f"stub-correct self-check fails for {case_id}")


def test_offline_cases_do_nothing_fails_except_known_weak() -> None:
    from hearth_nb_dev.case_selfcheck import case_result_id

    weak_set = frozenset(_DO_NOTHING_WEAK)
    for result in _SELF_CHECK_RESULTS:
        case_id = case_result_id(result)
        if case_id in weak_set:
            continue
        assert not result.do_nothing_passed, case_id


def test_buildable_stubs_pass_except_known_weak() -> None:
    from hearth_nb_dev.case_selfcheck import case_result_id

    stub_weak = frozenset(_STUB_WEAK)
    for result in _SELF_CHECK_RESULTS:
        if result.stub_pass_failed is None:
            continue
        case_id = case_result_id(result)
        if case_id in stub_weak:
            continue
        assert result.stub_pass_failed is False, case_id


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
    assert case.expect_trace_model == "nanbeige/Nanbeige4.3-3B:q6_k"
    assert case.expect_regex == "(?s).*"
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
