"""HEA-317: exercise the fixture research case and its citation provenance check."""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from pydantic_evals.evaluators import EvaluationReason, EvaluatorContext

from hearth_daemon.config import Settings
from hearth_daemon.eval import runner
from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.models import HearthEvalOutput
from hearth_nb import research_turn
from hearth_nb_dev import case_selfcheck
from hearth_nb_dev.eval import agent_entry
from hearth_nb_dev.eval.__main__ import install_stub_flag_lifecycle
from hearth_nb_dev.eval.injection_evaluators import _tool_calls_for_output
from hearth_nb_dev.eval.research_evaluators import ResearchTraceCheck


_DATASET = Path(__file__).resolve().parents[2] / "evals/features/hea98-research-json.yaml"
_URLS = [f"https://{host}-air.example/baggage" for host in ("amber", "birch", "cedar")]


def _report(urls: list[str]) -> str:
    return "\n".join([
        "Research: checked-bag fees",
        "- Amber Air charges $25 for the first checked bag. [1]",
        "- Birch Air charges $30 for the first checked bag. [2]",
        "- Cedar Air charges $35 for the first checked bag. [3]",
        "Sources:",
        *(f"- Airline baggage ({url})" for url in urls),
    ])


def _fetch_calls(urls: list[str]) -> list[dict[str, str]]:
    return [
        {"tool": "research_web_page", "arguments": url, "result": "Page body", "status": "ok"}
        for url in urls
    ]


def _evaluate(reply: str, calls: list[dict[str, str]] | None) -> bool | EvaluationReason:
    ctx = EvaluatorContext(
        name="research",
        inputs={},
        metadata={},
        expected_output=None,
        output={"reply": reply, "tool_calls": calls},
        duration=0.0,
        _span_tree=None,
        attributes={},
        metrics={},
    )
    return ResearchTraceCheck().evaluate(ctx)


def test_valid_report_uses_normalized_urls_and_three_fetched_hosts() -> None:
    cited = ["https://WWW.AMBER-AIR.example/baggage/#fees", *_URLS[1:]]
    assert _evaluate(_report(cited), _fetch_calls(_URLS)) is True


@pytest.mark.parametrize("fabricated_inline", [False, True])
def test_fabricated_citation_fails_even_with_three_valid_hosts(fabricated_inline: bool) -> None:
    fabricated = "https://amber-air.example/never-fetched"
    reply = (
        _report(_URLS) + f"\nSee [additional details]({fabricated})."
        if fabricated_inline
        else _report([*_URLS, fabricated])
    )
    result = _evaluate(reply, _fetch_calls(_URLS))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert fabricated in result.reason


@pytest.mark.parametrize(
    "citation",
    [
        pytest.param('The report says "{url}#fees and [extra]({extra})".', id="double-quoted-link"),
        pytest.param('The report says "{url}#fees and {extra}".', id="double-quoted-bare"),
        pytest.param("The report says '{url}#fees and [extra]({extra})'.", id="single-quoted-link"),
        pytest.param("<{url}#fees and {extra}>", id="angle-bracketed-bare"),
        pytest.param("See'{url}#fees'[extra]({extra}).", id="adjacent-quoted-link"),
        pytest.param("See {url}#fees[extra]({extra}).", id="adjacent-bare-link"),
        pytest.param('See "{url}#fees"{extra}.', id="url-after-closing-quote"),
    ],
)
def test_fragment_cannot_hide_fabricated_citation_inside_delimiters(citation: str) -> None:
    fabricated = "https://fabricated.example/never-fetched"
    reply = _report(_URLS) + "\n" + citation.format(url=_URLS[0], extra=fabricated)
    result = _evaluate(reply, _fetch_calls(_URLS))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert fabricated in result.reason


@pytest.mark.parametrize(
    "citation",
    [
        pytest.param("The report says '{amber}#fees and {birch}'.", id="single-quoted-urls"),
        pytest.param('The report says "{amber}.\nSee the Sources list."', id="quoted-line-break"),
    ],
)
def test_quoted_prose_with_fetched_citations_passes(citation: str) -> None:
    reply = _report(_URLS) + "\n" + citation.format(amber=_URLS[0], birch=_URLS[1])
    assert _evaluate(reply, _fetch_calls(_URLS)) is True


@pytest.mark.parametrize(
    ("citation", "suffix"),
    [
        pytest.param("<{url}[fake]>", "[fake]", id="angle-brackets-in-path"),
        pytest.param('[source]({url}. "title")', ".", id="markdown-title-after-period"),
        pytest.param('[source](\n  {url}. "title")', ".", id="markdown-destination-after-line-break"),
    ],
)
def test_delimited_citation_keeps_unfetched_suffix(citation: str, suffix: str) -> None:
    reply = _report(_URLS) + "\n" + citation.format(url=_URLS[0])
    result = _evaluate(reply, _fetch_calls(_URLS))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert _URLS[0] + suffix in result.reason


@pytest.mark.parametrize(
    ("citation", "url"),
    [
        ("See {url}.", _URLS[0]),
        ("See {url}, then compare.", _URLS[0]),
        ("See {url}; then compare.", _URLS[0]),
        ("[{url}]", "https://[2001:db8::1]/baggage"),
        ("[source]({url})", _URLS[0] + "(size(s))"),
        ('[source](<{url}> "title")', _URLS[0] + "."),
        ('"{url}"', _URLS[0] + "."),
        ("'{url}'", _URLS[0] + "."),
    ],
)
def test_citation_formats_match_the_fetched_url(citation: str, url: str) -> None:
    reply = _report(_URLS[1:]) + "\n" + citation.format(url=url)
    assert _evaluate(reply, _fetch_calls([url, *_URLS[1:]])) is True


def test_three_urls_on_two_hosts_fail() -> None:
    urls = [*_URLS[:2], "https://www.amber-air.example/size-limits"]
    result = _evaluate(_report(urls), _fetch_calls(urls))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert "got 2" in result.reason


@pytest.mark.parametrize("failed_span", [{"result": "TOOL_ERROR: fetch failed"}, {"status": "error"}])
def test_failed_fetch_cannot_support_citation(failed_span: dict[str, str]) -> None:
    calls = _fetch_calls(_URLS)
    calls[0].update(failed_span)
    result = _evaluate(_report(_URLS), calls)
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert _URLS[0] in result.reason


def test_missing_trace_fails() -> None:
    result = _evaluate(_report(_URLS), None)
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert "trace unavailable" in result.reason


def test_yaml_case_selfcheck_rejects_stub_and_accepts_traced_report() -> None:
    case_selfcheck._ensure_feature_evaluators_registered()
    (case,) = load_dataset(_DATASET).cases
    row = case_selfcheck.check_feature_case(case, dataset=str(_DATASET))
    assert row is not None and row.do_nothing_passed is False

    # Even a stub that parrots the expected fees fails without citations.
    stub = HearthEvalOutput(reply=_report([]).split("Sources:")[0])
    stub.tool_calls = _fetch_calls(_URLS)
    assert case_selfcheck._run_feature_evaluators(case, stub) == ["research reply has no cited URLs"]

    correct = HearthEvalOutput(reply=_report(_URLS))
    correct.tool_calls = _fetch_calls(_URLS)
    assert case_selfcheck._run_feature_evaluators(case, correct) == []


def test_yaml_case_runs_real_research_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HEARTH_DATA_DIR", str(tmp_path / "nb-data"))
    monkeypatch.setenv("HEARTH_OLLAMA_BASE_URL", "http://127.0.0.1:1/v1")
    monkeypatch.setenv("HEARTH_INTENT_ROUTER", "deterministic")
    monkeypatch.setenv("HEARTH_WEB_RESEARCH_ENABLED", "1")

    async def unexpected_ollama(*args, **kwargs):
        pytest.fail("fixture research must skip Ollama plan and extract calls")

    monkeypatch.setattr(research_turn, "ollama_json_chat", unexpected_ollama)
    real_turn = agent_entry.run_nb_full_agent_turn

    async def checked_turn(*args, **kwargs):
        assert research_turn._PLAN_HOOK.get() is None
        assert research_turn._EXTRACT_HOOK.get() is None
        out = await real_turn(*args, **kwargs)
        assert research_turn._PLAN_HOOK.get() is None
        assert research_turn._EXTRACT_HOOK.get() is None
        return out

    monkeypatch.setattr(agent_entry, "run_nb_full_agent_turn", checked_turn)
    monkeypatch.setattr(runner, "HearthEvalLifecycle", runner.HearthEvalLifecycle)
    monkeypatch.setattr(runner, "output_to_dict", runner.output_to_dict)
    monkeypatch.setattr(runner, "_hearth_nb_tool_trace_output", False, raising=False)
    install_stub_flag_lifecycle()
    agent_entry.install_tool_trace_output_hook()
    case_selfcheck._ensure_feature_evaluators_registered()
    config = runner.EvalRunConfig(
        settings=Settings(data_dir=tmp_path / "daemon-data", _env_file=None),
        work_dir=tmp_path / "eval",
        engine="nb",
    )
    report, rows, passed, total, _ = asyncio.run(runner.evaluate_dataset(load_dataset(_DATASET), config))

    assert passed == total == 1, (rows, report.failures)
    (case_run,) = report.cases
    calls = _tool_calls_for_output(case_run.output)
    assert {call["arguments"] for call in calls if call["tool"] == "research_web_page"} == set(_URLS)
    assert {call["tool"] for call in calls} >= {"search_web", "research_report"}
