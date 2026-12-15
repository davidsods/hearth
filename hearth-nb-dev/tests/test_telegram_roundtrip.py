"""hearth-nb-dev: round-trip case loader and offline self-check tests."""

from __future__ import annotations

from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]

DO_NOTHING_WEAK_XFAIL = frozenset(
    {
        "evals/features/hea052-local-file-named.yaml::hea52-local-file-named-pdf",
        "evals/features/hea225-section-marker.yaml::hea225-section-2-marker",
        "evals/features/hea235-inline-recipe.yaml::hea235-inline-recipe-grocery-list",
        "evals/features/hea57-voice-nospeech.yaml::hea57-voice-nospeech-reply",
        "evals/features/hea91-organize-files.yaml::organize-flag-off-no-tool",
        "evals/features/hea98-research-json.yaml::hea98-research-report-format",
    }
)

STUB_PASS_XFAIL = frozenset(
    {
        "evals/roundtrip/voice.yaml::voice-two-plus-two",
        "evals/features/hea100-no-number-asks.yaml::ask-for-tracking-number",
        "evals/features/hea100-no-number-asks.yaml::track-labeled-ups-number",
        "evals/features/hea147-office-full-text-label.yaml::office-units-fit-in-one-segment",
        "evals/features/hea165-doc-save-preference.yaml::doc-save-preference",
        "evals/features/hea170-quote-last-line.yaml::quote-last-line-of-stored-document",
        "evals/features/hea191-search-sources.yaml::search-tool-reads-a-page-and-delivers-visible-sources",
        "evals/features/hea56-routine-phrasings.yaml::propose-gym-log-with-description",
        "evals/features/hea56-routine-phrasings.yaml::refuse-wrapped-email-routine",
        "evals/features/hea88-watch-phrasing.yaml::create-watch-with-telegram-and-once-an-hour",
    }
)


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


@pytest.fixture(scope="module")
def selfcheck_snapshot() -> tuple[list, list[str], list[str]]:
    from hearth_nb_dev.case_selfcheck import run_selfcheck

    return run_selfcheck()


@pytest.mark.parametrize("case_id", sorted(DO_NOTHING_WEAK_XFAIL))
def test_do_nothing_weak_cases_marked_xfail(case_id: str) -> None:
    pytest.xfail(f"do-nothing self-check incorrectly passes for {case_id}")


def test_do_nothing_snapshot_matches_xfail_list(selfcheck_snapshot: object) -> None:
    _results, weak, _stub = selfcheck_snapshot  # type: ignore[misc]
    assert frozenset(weak) == DO_NOTHING_WEAK_XFAIL


@pytest.mark.parametrize("case_id", sorted(STUB_PASS_XFAIL))
def test_stub_weak_cases_marked_xfail(case_id: str) -> None:
    pytest.xfail(f"stub-correct self-check fails for {case_id}")


def test_stub_snapshot_matches_xfail_list(selfcheck_snapshot: object) -> None:
    _results, _weak, stub_fails = selfcheck_snapshot  # type: ignore[misc]
    assert frozenset(stub_fails) == STUB_PASS_XFAIL


def test_offline_cases_do_nothing_fails_except_known_weak(selfcheck_snapshot: object) -> None:
    from hearth_nb_dev.case_selfcheck import case_result_id

    results, weak, _stub = selfcheck_snapshot  # type: ignore[misc]
    assert frozenset(weak) == DO_NOTHING_WEAK_XFAIL
    for result in results:
        case_id = case_result_id(result)
        if case_id in DO_NOTHING_WEAK_XFAIL:
            continue
        assert not result.do_nothing_passed, case_id


def test_buildable_stubs_pass_except_known_weak(selfcheck_snapshot: object) -> None:
    from hearth_nb_dev.case_selfcheck import case_result_id

    results, _weak, stub_fails = selfcheck_snapshot  # type: ignore[misc]
    assert frozenset(stub_fails) == STUB_PASS_XFAIL
    for result in results:
        if result.stub_pass_failed is None:
            continue
        case_id = case_result_id(result)
        if case_id in STUB_PASS_XFAIL:
            continue
        assert result.stub_pass_failed is False, case_id