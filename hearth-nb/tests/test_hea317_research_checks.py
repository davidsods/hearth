"""HEA-317: exercise the fixture research case and its citation provenance check."""

from __future__ import annotations

import asyncio
import random
from pathlib import Path
from urllib.parse import unquote

import pytest
from pydantic_evals.evaluators import EvaluationReason, EvaluatorContext

from hearth_daemon.config import Settings
from hearth_daemon.eval import runner
from hearth_daemon.eval.loader import load_dataset
from hearth_daemon.eval.models import HearthEvalOutput
from hearth_nb import research_turn
from hearth_nb.research_url_policy import normalize_research_url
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
    ],
)
def test_citation_formats_match_the_fetched_url(citation: str, url: str) -> None:
    reply = _report(_URLS[1:]) + "\n" + citation.format(url=url)
    assert _evaluate(reply, _fetch_calls([url, *_URLS[1:]])) is True


@pytest.mark.parametrize("citation", ['[source](<{url}> "title")', '"{url}"', "'{url}'"])
def test_dotted_citation_requires_the_undotted_reading(citation: str) -> None:
    undotted = _URLS[0]
    dotted = undotted + "."
    reply = _report(_URLS[1:]) + "\n" + citation.format(url=dotted)
    result = _evaluate(reply, _fetch_calls([dotted, *_URLS[1:]]))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert undotted in result.reason
    assert _evaluate(reply, _fetch_calls([dotted, *_URLS])) is True


_AMBER, _BIRCH, _ = _URLS
_FABRICATED = "https://fabricated.example/x"
_WIKI_URL = "https://x-air.example/b_(y)"


@pytest.mark.parametrize(
    ("line", "named"),
    [
        pytest.param('<' + _AMBER + '[fake]>', _AMBER + "[fake]", id="angle-brackets-in-path"),
        pytest.param('[source](' + _AMBER + "'s)", _AMBER + "'s", id="md-dest-apostrophe-mid"),
        pytest.param('[source](\n  ' + _AMBER + '. "title")', _AMBER + ".", id="md-dest-dot-title-newline"),
        pytest.param('[s](<' + _AMBER + ' x> "t")', _AMBER + " x", id="md-angle-dest-space"),
        pytest.param('[s](' + _AMBER + '"c)', _AMBER + '"c', id="md-dest-dquote"),
        pytest.param('[s](' + _AMBER + '<c)', _AMBER + "<c", id="md-dest-lt"),
        pytest.param('[x](' + _AMBER + ')c/fab', _AMBER + ")c/fab", id="md-link-then-text"),
        pytest.param('(see ' + _AMBER + "'s-policy).", _AMBER + "'s-policy", id="paren-apostrophe"),
        pytest.param(_AMBER + "'.fab", _AMBER + "'.fab", id="apostrophe-dot-text"),
        pytest.param(_AMBER + ')extra', _AMBER + ")extra", id="bare-close-paren-text"),
        pytest.param(_AMBER + '>x', _AMBER + ">x", id="bare-gt-text"),
        pytest.param(_AMBER + '"x', _AMBER + '"x', id="bare-dquote-text"),
        pytest.param('`' + _AMBER + '`x/fab', _AMBER + "`x/fab", id="backtick-mid"),
        pytest.param('[s](https:\\/\\/fabricated.example/x)', None, id="escaped-slashes-dest"),
        pytest.param('[s](https&#58;//fabricated.example/x)', None, id="entity-scheme-dest"),
        pytest.param('see https&#58;//fabricated.example/x', None, id="entity-scheme-text"),
        pytest.param('[s](//fabricated.example/x)', "//fabricated.example/x", id="scheme-relative-dest"),
        pytest.param('[s](fabricated.example/x)', "fabricated.example/x", id="relative-dest"),
        pytest.param('[1]: //fabricated.example/x', "//fabricated.example/x", id="refdef-scheme-relative"),
        pytest.param('[1]: ' + _FABRICATED, _FABRICATED, id="refdef-fab"),
        pytest.param('[1]: ' + _AMBER + '. "t"', _AMBER + ".", id="refdef-dot-title"),
        pytest.param('[s][1]\n\n[1]: <' + _FABRICATED + '>', _FABRICATED, id="refdef-angle-fab"),
        pytest.param('<ftp://fabricated.example/x>', None, id="ftp-autolink"),
        pytest.param('ftp://fabricated.example/x', None, id="ftp-bare"),
        pytest.param('see www.fabricated.example/x', "www.fabricated.example/x", id="www-bare"),
        pytest.param('HTTPS://FABRICATED.example/x', "HTTPS://FABRICATED.example/x", id="upper-scheme"),
        pytest.param(_AMBER + '?next=' + _FABRICATED, _FABRICATED, id="query-inner-url"),
        pytest.param(_AMBER + '#' + _FABRICATED, _FABRICATED, id="fragment-inner-url"),
        pytest.param('x' + _FABRICATED, None, id="glued-scheme"),
        pytest.param('https://amber-air.example@fabricated.example/x', "https://amber-air.example@fabricated.example/x", id="userinfo-host"),
        pytest.param(_AMBER + '/../never-fetched', _AMBER + "/../never-fetched", id="dotdot-path"),
        pytest.param(_AMBER + '%2e', _AMBER + "%2e", id="pct-encoded"),
        pytest.param(_AMBER + '\u200b/fab', r"\u200b/fab", id="zero-width"),
        pytest.param('**' + _AMBER + '**/fab', _AMBER + "**/fab", id="emphasis-then-path"),
        pytest.param('<' + _AMBER + '>/fab', _AMBER + ">/fab", id="angle-then-path"),
        pytest.param('[s](<' + _AMBER + '>x)', _AMBER + ">x", id="md-angle-dest-trailing"),
        pytest.param('\\[s](' + _AMBER + "'s)", _AMBER + "'s", id="escaped-bracket-link"),
        pytest.param('<a href="' + _FABRICATED + '">x</a>', _FABRICATED, id="html-href-fab"),
        pytest.param("<a href='//fabricated.example/x'>x</a>", "//fabricated.example/x", id="html-href-relative"),
        pytest.param('see https:/fabricated.example/x', "https:/fabricated.example/x", id="single-slash-scheme"),
        pytest.param('see https:\\\\fabricated.example\\x', "fabricated.example", id="backslash-scheme"),
        pytest.param('see ｈｔｔｐｓ://fabricated.example/x', None, id="fullwidth-scheme"),
        pytest.param(_AMBER + '.' + _FABRICATED, _FABRICATED, id="dot-glued-inner"),
        pytest.param(_AMBER + '?ref=x', _AMBER + "?ref=x", id="query-differs"),
        pytest.param('[s](' + _AMBER + '(' + _FABRICATED + '))', _FABRICATED, id="md-paren-title-fab"),
        pytest.param(_AMBER + '\xa0' + _FABRICATED, _FABRICATED, id="nbsp-split"),
        pytest.param('[' + _FABRICATED + '](' + _AMBER + ')', _FABRICATED, id="linktext-fab-href-ok"),
        pytest.param('[' + _AMBER + '[size](carry-on)](' + _AMBER + ')', "carry-on", id="linktext-nested"),
        pytest.param('[see ' + _AMBER + ']x/fab', _AMBER + "]x/fab", id="bracket-not-link"),
        pytest.param('[' + _AMBER + '][1]\n\n[1]: ' + _FABRICATED, _FABRICATED, id="linktext-ref"),
    ],
)
def test_adversarial_citation_fails(line: str, named: str | None) -> None:
    result = _evaluate(_report(_URLS) + "\n" + line, _fetch_calls(_URLS))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    # The prototype's hidden-scheme and unsupported-scheme guards may report only the scheme.
    if named is not None:
        assert named in result.reason


@pytest.mark.parametrize(
    ("line", "extra_fetches"),
    [
        pytest.param('See ' + _AMBER + '.', [], id="plain-dot"),
        pytest.param('See ' + _AMBER + ', then compare.', [], id="plain-comma"),
        pytest.param('(' + _AMBER + ').', [], id="paren-dot"),
        pytest.param('[s](' + _AMBER + ')', [], id="md-link"),
        pytest.param('[s](' + _AMBER + ' "t")', [], id="md-link-title"),
        pytest.param('[s](' + _AMBER + ' (t))', [], id="md-link-paren-title"),
        pytest.param('[s](<' + _AMBER + '> "t")', [], id="md-angle-title"),
        pytest.param('<' + _AMBER + '>', [], id="autolink"),
        pytest.param("'" + _AMBER + "'", [], id="single-quoted"),
        pytest.param('"' + _AMBER + '".', [], id="double-quoted-dot"),
        pytest.param('**' + _AMBER + '**', [], id="bold"),
        pytest.param('_' + _AMBER + '_', [], id="italic"),
        pytest.param('[1]: ' + _AMBER, [], id="refdef"),
        pytest.param('[1]: <' + _AMBER + '>', [], id="refdef-angle"),
        pytest.param('[s](' + _AMBER + '#fees)', [], id="md-fragment"),
        pytest.param('`' + _AMBER + '`', [], id="code-span"),
        pytest.param('[' + _AMBER + '](' + _AMBER + ')', [], id="url-as-text"),
        pytest.param('Is it ' + _AMBER + '?', [], id="question"),
        pytest.param(_AMBER + '/', [], id="trailing-slash"),
        pytest.param('(see [s](' + _AMBER + ')).', [], id="nested-paren-md"),
        pytest.param('[[1]](' + _AMBER + ')', [], id="numbered-text"),
        pytest.param('[1](#sources) ' + _AMBER, [], id="anchor-link"),
        pytest.param("The report says '" + _AMBER + '#fees and ' + _BIRCH + "'.", [], id="quoted-two-urls"),
        pytest.param('The report says "' + _AMBER + '.\nSee the Sources list."', [], id="quoted-line-break"),
        pytest.param('https://www.amber-air.example/baggage', [], id="www-in-host"),
        pytest.param('[see ' + _AMBER + '](' + _AMBER + ')', [], id="see-in-linktext"),
        pytest.param('[' + _AMBER + ']', [], id="bracketed"),
        pytest.param('see ' + _WIKI_URL + '.', [_WIKI_URL], id="wiki-plain"),
        pytest.param('(see ' + _WIKI_URL + ')', [_WIKI_URL], id="wiki-paren"),
        pytest.param('[w](' + _WIKI_URL + ')', [_WIKI_URL], id="wiki-md"),
    ],
)
def test_adversarial_fetched_citation_passes(line: str, extra_fetches: list[str]) -> None:
    assert _evaluate(_report(_URLS) + "\n" + line, _fetch_calls([*_URLS, *extra_fetches])) is True


def test_quoted_html_href_keeps_plain_text_reading() -> None:
    line = f'<a href="{_AMBER}">Amber</a>'
    result = _evaluate(_report(_URLS) + "\n" + line, _fetch_calls(_URLS))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert f'{_AMBER}">Amber' in result.reason


@pytest.mark.parametrize("separator", ["#", "?next="])
def test_nested_url_must_be_fetched_independently(separator: str) -> None:
    outer_url = _AMBER + separator + _FABRICATED
    reply = _report(_URLS) + "\n" + outer_url
    result = _evaluate(reply, _fetch_calls([*_URLS, outer_url]))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert result.reason == f"cited URLs lack successful fetches: {[_FABRICATED]}"
    assert _evaluate(reply, _fetch_calls([*_URLS, outer_url, _FABRICATED])) is True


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


def test_passing_replies_render_only_fetched_commonmark_links() -> None:
    markdown_it = pytest.importorskip("markdown_it")
    markdown = markdown_it.MarkdownIt("commonmark")
    rng = random.Random(459)
    prefixes = ["", "(", "[", "<", "'", '"', "[s](", "[s](<", "[1]: ", "\\[", "**", "See ", "[s](\n ", "`"]
    urls = [
        _AMBER, _AMBER + "#f", _FABRICATED, _AMBER + "'s", _AMBER + "[x](y)", _AMBER + ".",
        _AMBER + ")", _AMBER + "(z)", _BIRCH, _AMBER + "/x", "//fabricated.example/x",
        _AMBER + "&amp;", _AMBER + "\\_x",
    ]
    suffixes = [
        ")", "]", ">", "'", '"', ".", ' "t")', "](", _FABRICATED, "x", "(c)", "\n", " ",
        "](" + _AMBER + ")", '> "t")', "]: ", "<", "#", "`", "/fab", "'s",
    ]
    report = _report(_URLS)
    calls = _fetch_calls(_URLS)
    fetched = {normalize_research_url(url) for url in _URLS}
    for _ in range(2_000):
        line = rng.choice(prefixes) + rng.choice(urls)
        line += "".join(rng.choice(suffixes) for _ in range(rng.randint(0, 4)))
        if rng.random() < 0.3:
            line = rng.choice(prefixes) + line
        reply = report + "\n" + line
        if _evaluate(reply, calls) is not True:
            continue
        tokens = markdown.parse(reply)
        while tokens:
            token = tokens.pop()
            tokens.extend(token.children or [])
            if token.type == "link_open":
                destination = token.attrGet("href")
            elif token.type == "image":
                destination = token.attrGet("src")
            else:
                continue
            if destination and not destination.startswith("#"):
                assert normalize_research_url(unquote(destination)) in fetched, (line, destination)


_FAB_REL = "//fabricated.example/x"


@pytest.mark.parametrize(
    ("line", "named"),
    [
        pytest.param("[extra][id]\n\n> [id]: " + _FAB_REL, _FAB_REL, id="refdef-in-quote"),
        pytest.param("[extra][id]\n\n- [id]: " + _FAB_REL, _FAB_REL, id="refdef-in-list"),
        pytest.param("[extra][id]\n\n1. [id]: " + _FAB_REL, _FAB_REL, id="refdef-in-olist"),
        pytest.param("[extra][id]\n\n1.  a\n\n    [id]: " + _FAB_REL, _FAB_REL, id="refdef-indented-in-list"),
        pytest.param("[extra][id]\n\n- > [id]: " + _FAB_REL, _FAB_REL, id="refdef-quote-in-list"),
        pytest.param("[extra][id]\n\n> - [id]: " + _FAB_REL, _FAB_REL, id="refdef-list-in-quote"),
        pytest.param("[extra][a b]\n\n[a\nb]: " + _FAB_REL, _FAB_REL, id="refdef-multiline-label"),
        pytest.param("[extra][a\\]b]\n\n[a\\]b]: " + _FAB_REL, _FAB_REL, id="refdef-escaped-bracket-label"),
        pytest.param("![extra][id]\n\n> [id]: " + _FAB_REL + ' "t"', _FAB_REL, id="image-refdef-in-quote-title"),
        pytest.param("# [s][1]\n\n> [1]: " + _FAB_REL, _FAB_REL, id="heading-refdef-in-quote"),
        pytest.param("[extra][id]\n\n- > [id]: " + _AMBER + ".", _AMBER + ".", id="refdef-in-container-dotted"),
        pytest.param("[extra][id]\n\n> [id]: mailto:x@fabricated.example", "mailto:x@fabricated.example", id="refdef-in-quote-mailto"),
        pytest.param("[extra][id]\n\n> [id]: javascript:alert(1)", "javascript:alert(1)", id="refdef-in-quote-javascript"),
        pytest.param("<https:fabricated.example/x>", "https:fabricated.example/x", id="autolink-https-no-slashes"),
        pytest.param("<http:fabricated.example/x>", "http:fabricated.example/x", id="autolink-http-no-slashes"),
        pytest.param("<HtTpS:fabricated.example/x>", "HtTpS:fabricated.example/x", id="autolink-mixed-case"),
        pytest.param("<https:.fabricated.example>", "https:.fabricated.example", id="autolink-https-dot"),
        pytest.param("| a |\n|---|\n| <https:fabricated.example/x> |", "https:fabricated.example/x", id="autolink-in-table"),
        pytest.param("<x@fabricated.example>", "mailto:x@fabricated.example", id="email-autolink"),
    ],
)
def test_rendered_link_in_any_container_must_be_fetched(line: str, named: str) -> None:
    result = _evaluate(_report(_URLS) + "\n" + line, _fetch_calls(_URLS))
    assert isinstance(result, EvaluationReason)
    assert result.value is False
    assert named in result.reason


@pytest.mark.parametrize(
    "line",
    [
        pytest.param("[A][1]\n\n> [1]: " + _AMBER, id="refdef-in-quote-fetched"),
        pytest.param("[A][1]\n\n- [1]: <" + _AMBER + ">", id="refdef-in-list-fetched"),
        pytest.param("[extra](<>)", id="empty-angle-destination"),
        pytest.param("[x][id]\n\n[id]: <>", id="empty-refdef-destination"),
        pytest.param('<a href="">x</a>', id="empty-href"),
        pytest.param("[top](#sources)", id="in-page-anchor"),
    ],
)
def test_rendered_fetched_or_empty_links_pass(line: str) -> None:
    assert _evaluate(_report(_URLS) + "\n" + line, _fetch_calls(_URLS)) is True


def test_passing_replies_render_only_fetched_links_in_containers() -> None:
    markdown_it = pytest.importorskip("markdown_it")
    markdown = markdown_it.MarkdownIt("commonmark")
    markdown.validateLink = lambda url: True
    rng = random.Random(4592)
    containers = ["", "> ", "> > ", "- ", "1. ", "- > ", "> - ", "1.  a\n\n    ", "# "]
    destinations = [
        _AMBER, _AMBER + ".", "<" + _AMBER + ">", "<>", "", _FABRICATED, _FAB_REL, "fabricated.example/x",
        "https:fabricated.example/x", "mailto:x@fabricated.example", "javascript:alert(1)", "#sources",
    ]
    autolinks = ["<" + _AMBER + ">", "<https:fabricated.example/x>", "<x@fabricated.example>", "<" + _FABRICATED + ">"]
    labels = ["id", "a b", "a\nb", "a\\]b"]
    report = _report(_URLS)
    calls = _fetch_calls(_URLS)
    fetched = {normalize_research_url(url) for url in _URLS}
    for _ in range(2_000):
        label = rng.choice(labels)
        if rng.random() < 0.6:
            line = "[s][" + label + "]\n\n" + rng.choice(containers) + "[" + label + "]: " + rng.choice(destinations)
        else:
            line = rng.choice(containers) + rng.choice(autolinks)
        reply = report + "\n\n" + line
        if _evaluate(reply, calls) is not True:
            continue
        tokens = markdown.parse(reply)
        while tokens:
            token = tokens.pop()
            tokens.extend(token.children or [])
            if token.type == "link_open":
                destination = token.attrGet("href")
            elif token.type == "image":
                destination = token.attrGet("src")
            else:
                continue
            if destination and not destination.startswith("#"):
                assert normalize_research_url(destination) in fetched, (line, destination)


_BIRCH = "https://birch-air.example/baggage"
_CEDAR = "https://cedar-air.example/baggage"
_IDN = "https://bücher.example/page"


def _idn_report(lines: list[str]) -> str:
    return "\n".join(["Research: checked-bag fees", "Sources:", *lines])


@pytest.mark.parametrize(
    ("lines", "fetched"),
    [
        pytest.param([f"[a]({_IDN})", _BIRCH], [_IDN, _BIRCH], id="p1-idn-md-link-two-hosts"),
        pytest.param([f"<{_IDN}>", _BIRCH], [_IDN, _BIRCH], id="p1-idn-autolink-two-hosts"),
        pytest.param([f"[a][1]\n\n> [1]: {_IDN}", _BIRCH], [_IDN, _BIRCH], id="p1-idn-refdef-in-quote-two-hosts"),
        pytest.param([_IDN, f"[a]({_IDN})", _BIRCH], [_IDN, _BIRCH], id="p1-idn-bare-and-punycode-forms"),
        pytest.param([_IDN, "[a](https://xn--bcher-kva.example/page)", _BIRCH], [_IDN, _BIRCH], id="p1-idn-cited-punycode-link"),
        pytest.param(["https://amber-air.example/baggage", _BIRCH, "https://amber%2Dair.example/baggage"], ["https://amber-air.example/baggage", _BIRCH], id="percent-host-not-fetched"),
    ],
)
def test_host_aliases_do_not_count_as_extra_hosts(lines: list[str], fetched: list[str]) -> None:
    result = _evaluate(_idn_report(lines), _fetch_calls(fetched))
    assert isinstance(result, EvaluationReason)
    assert result.value is False


@pytest.mark.parametrize(
    ("lines", "fetched"),
    [
        pytest.param([f"[a]({_IDN})", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="idn-three-real-hosts"),
        pytest.param(["[one](HTTPS://Bücher.example/page)", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="p2-mixed-case-idn-link"),
        pytest.param(["<HTTPS://Bücher.example/page>", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="p2-mixed-case-idn-autolink"),
        pytest.param(["[one](HTTPS://BÜCHER.example/page)", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="upper-scheme-upper-idn-link"),
        pytest.param(["[a](https://xn--bcher-kva.example/page)", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="punycode-link-unicode-fetch"),
        pytest.param(["[a](https://bücher。example/page)", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="ideographic-dot-link"),
        pytest.param(["[a](https://www.bücher.example/page)", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="www-idn-link"),
        pytest.param(["https://amber-air.example/%C3%A9", _BIRCH, _CEDAR], ["https://amber-air.example/é", _BIRCH, _CEDAR], id="p3-bare-percent-alias"),
        pytest.param(["https://amber-air.example/%c3%a9", _BIRCH, _CEDAR], ["https://amber-air.example/é", _BIRCH, _CEDAR], id="p3-bare-percent-alias-lower-hex"),
        pytest.param(["[a](https://amber-air.example/%c3%a9)", _BIRCH, _CEDAR], ["https://amber-air.example/é", _BIRCH, _CEDAR], id="md-percent-alias-lower-hex"),
        pytest.param(["https://amber-air.example/é", _BIRCH, _CEDAR], ["https://amber-air.example/%C3%A9", _BIRCH, _CEDAR], id="fetch-encoded-cite-unicode"),
        pytest.param(["[a](https://amber-air.example/baggage?q=%C3%A9)", _BIRCH, _CEDAR], ["https://amber-air.example/baggage?q=é", _BIRCH, _CEDAR], id="query-percent-alias"),
        pytest.param(["[s](https://straße.example/x)", _BIRCH, _CEDAR], ["https://straße.example/x", _BIRCH, _CEDAR], id="eszett-link"),
        pytest.param(["https://xn--strae-oqa.example/x", _BIRCH, _CEDAR], ["https://straße.example/x", _BIRCH, _CEDAR], id="eszett-punycode-cite"),
        pytest.param(["[s](https://[2001:db8::1]/baggage)", _BIRCH, _CEDAR], ["https://[2001:db8::1]/baggage", _BIRCH, _CEDAR], id="ipv6-link"),
        pytest.param(["https://a_b.example/x", _BIRCH, _CEDAR], ["https://a_b.example/x", _BIRCH, _CEDAR], id="underscore-host"),
    ],
)
def test_idn_and_percent_spellings_of_fetched_urls_pass(lines: list[str], fetched: list[str]) -> None:
    assert _evaluate(_idn_report(lines), _fetch_calls(fetched)) is True


@pytest.mark.parametrize(
    ("lines", "fetched"),
    [
        pytest.param(["[a](https://amber-air.example/a%2Fb)", _BIRCH, _CEDAR], ["https://amber-air.example/a/b", _BIRCH, _CEDAR], id="encoded-slash-is-other-resource"),
        pytest.param(["[a](https://amber-air.example/%2E%2E/secret)", _BIRCH, _CEDAR], ["https://amber-air.example/../secret", _BIRCH, _CEDAR], id="encoded-dots"),
        pytest.param(["https://amber-air.example/a%2Fb", _BIRCH, _CEDAR], ["https://amber-air.example/a/b", _BIRCH, _CEDAR], id="bare-encoded-slash"),
        pytest.param(["[a](https://amber-air.example/b%61ggage)", _BIRCH, _CEDAR], ["https://amber-air.example/baggage", _BIRCH, _CEDAR], id="encoded-unreserved"),
        pytest.param(["https://straße.example/x", _BIRCH, _CEDAR], ["https://strasse.example/x", _BIRCH, _CEDAR], id="eszett-is-not-ss"),
        pytest.param(["[s](https://strasse.example/x)", _BIRCH, _CEDAR], ["https://straße.example/x", _BIRCH, _CEDAR], id="ss-is-not-eszett"),
        pytest.param(["[s](https://BÜCHER.EXAMPLE/page)", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="upper-unicode-link-renders-other-host"),
        pytest.param(["<https://BÜCHER.EXAMPLE/page>", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="upper-unicode-autolink-renders-other-host"),
        pytest.param(["https://xn--bcher-2pa.example/page", _BIRCH, _CEDAR], [_IDN, _BIRCH, _CEDAR], id="invalid-punycode-other-host"),
        pytest.param(["[one](https://BÜCHER.example/page)", _BIRCH, _CEDAR], ["https://BÜCHER.example/page", _BIRCH, _CEDAR], id="upper-idn-link-renders-other-host"),
    ],
)
def test_different_idn_or_percent_resources_fail(lines: list[str], fetched: list[str]) -> None:
    result = _evaluate(_idn_report(lines), _fetch_calls(fetched))
    assert isinstance(result, EvaluationReason)
    assert result.value is False


# r4: host canonicalization. One trailing DNS dot is ignored; www. is stripped at most once;
# non-IPv6 bracketed hosts fail. (Since HEA-325 the host is WHATWG-parsed, so ASCII
# percent-escapes in a host decode as a browser decodes them; see test_hea325_*.)
_R4_B, _R4_C = "https://birch-air.example/baggage", "https://cedar-air.example/baggage"
_R4_IDN = "https://bücher.example/page"


def _r4_report(lines: list[str]) -> str:
    return "\n".join(["Research: checked-bag fees", "Sources:", *lines])


def _r4_evaluate(reply: str, fetched: list[str], structured: bool = False) -> bool | EvaluationReason:
    calls = [
        {"tool": "research_web_page", "arguments": {"url": u} if structured else u, "result": "Page body", "status": "ok"}
        for u in fetched
    ]
    return _evaluate(reply, calls)


@pytest.mark.parametrize("structured", [False, True], ids=["string-args", "structured-args"])
@pytest.mark.parametrize(
    ("lines", "fetched"),
    [
        pytest.param([_AMBER, "https://amber-air.example./baggage", _R4_B], [_AMBER, "https://amber-air.example./baggage", _R4_B], id="trailing-dot-inflates-hosts"),
        pytest.param([_R4_IDN, "https://bücher.example./page", _R4_B], [_R4_IDN, "https://bücher.example./page", _R4_B], id="trailing-dot-inflates-hosts-idn"),
        pytest.param(["[a](" + _AMBER + ")", "[a](https://amber-air.example./baggage)", _R4_B], [_AMBER, "https://amber-air.example./baggage", _R4_B], id="trailing-dot-inflates-hosts-md"),
        pytest.param([_R4_IDN, "https://bücher.example。/page", _R4_B], [_R4_IDN, "https://bücher.example。/page", _R4_B], id="ideographic-trailing-dot-inflates-hosts"),
        pytest.param(["https://amber-air.example../baggage", _R4_B, _R4_C], ["https://amber-air.example../baggage", _R4_B, _R4_C], id="double-trailing-dot"),
        pytest.param([_AMBER, "https://amber-air.example%E3%80%82/baggage", _R4_B], [_AMBER, "https://amber-air.example%E3%80%82/baggage", _R4_B], id="encoded-ideographic-trailing-dot-inflates-hosts"),
        pytest.param(["https://www.www.amber-air.example/baggage", _R4_B, _R4_C], [_AMBER, _R4_B, _R4_C], id="www-twice-cited"),
        pytest.param(["[a](https://www.www.amber-air.example/baggage)", _R4_B, _R4_C], [_AMBER, _R4_B, _R4_C], id="www-twice-cited-md"),
        pytest.param(["https://www.amber-air.example/baggage", _R4_B, _R4_C], ["https://www.www.amber-air.example/baggage", _R4_B, _R4_C], id="www-twice-fetched"),
        pytest.param([_AMBER, _R4_B, _R4_C], ["https://www.www.amber-air.example/baggage", _R4_B, _R4_C], id="www-twice-fetched-cite-plain"),
        pytest.param(["https://www.www.www.amber-air.example/baggage", _R4_B, _R4_C], ["https://www.www.amber-air.example/baggage", _R4_B, _R4_C], id="www-thrice-vs-twice"),
        pytest.param(["https://[v1.amber-air.example]/baggage", _R4_B, _R4_C], ["https://v1.amber-air.example/baggage", _R4_B, _R4_C], id="ipvfuture-cited"),
        pytest.param(["[a](https://[v1.amber-air.example]/baggage)", _R4_B, _R4_C], ["https://v1.amber-air.example/baggage", _R4_B, _R4_C], id="ipvfuture-cited-md"),
        pytest.param(["https://[v1.amber-air.example]/baggage", _R4_B, _R4_C], ["https://[v1.amber-air.example]/baggage", _R4_B, _R4_C], id="ipvfuture-both"),
        pytest.param(["https://[amber-air.example]/baggage", _R4_B, _R4_C], [_AMBER, _R4_B, _R4_C], id="bracketed-dns-host"),
    ],
)
def test_r4_host_canonicalization_fails_closed(lines: list[str], fetched: list[str], structured: bool) -> None:
    result = _r4_evaluate(_r4_report(lines), fetched, structured)
    assert isinstance(result, EvaluationReason)
    assert result.value is False


@pytest.mark.parametrize("structured", [False, True], ids=["string-args", "structured-args"])
@pytest.mark.parametrize(
    ("lines", "fetched"),
    [
        pytest.param(["https://amber-air.example./baggage", _R4_B, _R4_C], _URLS, id="trailing-dot-same-host"),
        pytest.param([_AMBER, _R4_B, _R4_C], ["https://amber-air.example./baggage", _R4_B, _R4_C], id="trailing-dot-fetched"),
        pytest.param(["https://bücher.example。/page", _R4_B, _R4_C], [_R4_IDN, _R4_B, _R4_C], id="ideographic-trailing-dot-same-host"),
        pytest.param(["https://amber-air.example%E3%80%82/baggage", _R4_B, _R4_C], _URLS, id="encoded-ideographic-trailing-dot-same-host"),
        pytest.param(["https://www.amber-air.example/baggage", _R4_B, _R4_C], _URLS, id="www-once-cited"),
        pytest.param([_AMBER, _R4_B, _R4_C], ["https://www.amber-air.example/baggage", _R4_B, _R4_C], id="www-once-fetched"),
        pytest.param(["https://www.www.amber-air.example/baggage", _R4_B, _R4_C], ["https://www.www.amber-air.example/baggage", _R4_B, _R4_C], id="www-twice-both"),
        pytest.param(["https://b%C3%BCcher.example/page", _R4_B, _R4_C], [_R4_IDN, _R4_B, _R4_C], id="non-ascii-host-escape"),
        pytest.param(["[a](https://[2001:db8::1]/baggage)", _R4_B, _R4_C], ["https://[2001:DB8:0:0::1]/baggage", _R4_B, _R4_C], id="ipv6-bracketed"),
    ],
)
def test_r4_host_canonicalization_keeps_same_host_passing(lines: list[str], fetched: list[str], structured: bool) -> None:
    assert _r4_evaluate(_r4_report(lines), fetched, structured) is True


# HEA-325: WHATWG host parsing. ASCII percent-escapes in a host decode the way a browser
# decodes them. Percent-encoded dot segments in the path stay distinct (HEA-317).
@pytest.mark.parametrize("structured", [False, True], ids=["string-args", "structured-args"])
@pytest.mark.parametrize(
    ("lines", "fetched"),
    [
        pytest.param(["https://b%C3%BCcher%2Eexample/page", _R4_B, _R4_C], [_R4_IDN, _R4_B, _R4_C], id="mixed-host-escape"),
        pytest.param(["[a](https://b%C3%BCcher%2Eexample/page)", _R4_B, _R4_C], [_R4_IDN, _R4_B, _R4_C], id="mixed-host-escape-md"),
        pytest.param(["https://amber%2Dair.example/baggage", _R4_B, _R4_C], [_AMBER, _R4_B, _R4_C], id="ascii-host-escape-2d"),
        pytest.param(["https://%61mber-air.example/baggage", _R4_B, _R4_C], [_AMBER, _R4_B, _R4_C], id="ascii-host-escape-61"),
    ],
)
def test_hea325_whatwg_decodes_host_escapes_like_a_browser(lines: list[str], fetched: list[str], structured: bool) -> None:
    assert _r4_evaluate(_r4_report(lines), fetched, structured) is True


# ---- HEA-325: WHATWG URL parser for citation host matching and counting ----
from hearth_nb_dev.eval.research_evaluators import bare_domain_citations, canonical_research_url


_A = "https://amber-air.example/baggage"
_B = "https://birch-air.example/baggage"
_C = "https://cedar-air.example/baggage"


def _failed(result: object) -> bool:
    return isinstance(result, EvaluationReason) and result.value is False


# Case 1: soft hyphen after a trailing root dot. A browser maps both to "amber-air.example.".
def test_soft_hyphen_after_root_dot_is_same_host_for_matching() -> None:
    cited = ["https://amber-air.example.%C2%AD/baggage", _B, _C]
    assert _evaluate(_report(cited), _fetch_calls(["https://amber-air.example./baggage", _B, _C])) is True


def test_soft_hyphen_after_root_dot_does_not_inflate_host_count() -> None:
    cited = ["https://amber-air.example./baggage", "https://amber-air.example.%C2%AD/baggage", _B]
    fetched = ["https://amber-air.example./baggage", "https://amber-air.example.%C2%AD/baggage", _B]
    assert _failed(_evaluate(_report(cited), _fetch_calls(fetched)))


# Case 2: final sigma. A browser sends the citation to xn---foo-zndy.example, not znds.
def test_final_sigma_citation_does_not_match_non_final_sigma_fetch() -> None:
    cited = ["https://%CE%9F%CE%A3-foo.example/page", _B, _C]
    fetched = ["https://xn---foo-znds.example/page", _B, _C]
    assert _failed(_evaluate(_report(cited), _fetch_calls(fetched)))


def test_final_sigma_citation_matches_final_sigma_fetch() -> None:
    cited = ["https://%CE%9F%CE%A3-foo.example/page", _B, _C]
    fetched = ["https://xn---foo-zndy.example/page", _B, _C]
    assert _evaluate(_report(cited), _fetch_calls(fetched)) is True


def test_final_sigma_and_small_sigma_are_different_hosts() -> None:
    final = canonical_research_url("https://ος.example/page")[1]
    small = canonical_research_url("https://οσ.example/page")[1]
    assert final != small
    assert canonical_research_url("https://%CE%9F%CE%A3-foo.example/page")[1] == "xn---foo-zndy.example"


# Case 3: numeric IPv4 forms.
def test_hex_ipv4_matches_dotted_ipv4() -> None:
    cited = ["https://0xc0000201/x", _B, _C]
    assert _evaluate(_report(cited), _fetch_calls(["https://192.0.2.1/x", _B, _C])) is True


def test_hex_ipv4_does_not_inflate_host_count() -> None:
    cited = ["https://192.0.2.1/x", "https://0xc0000201/x", _B]
    assert _failed(_evaluate(_report(cited), _fetch_calls(cited)))


# Case 4: userinfo before www. The browser hostname ignores userinfo.
def test_userinfo_before_www_is_same_host_for_counting() -> None:
    cited = ["https://reader@www.amber-air.example/baggage", _A, _B]
    assert _failed(_evaluate(_report(cited), _fetch_calls(cited)))


def test_userinfo_host_is_the_part_after_at() -> None:
    assert canonical_research_url("https://reader@www.amber-air.example/x")[1] == "amber-air.example"
    assert canonical_research_url("https://amber-air.example@fabricated.example/x")[1] == "fabricated.example"


# Case 5: www. policy. At most one leading "www." is ignored, for matching and counting alike:
# citing www.host after fetching host passes and they count as one host; www.www.host is distinct.
@pytest.mark.parametrize(
    ("cited", "fetched"),
    [
        (["https://www.amber-air.example/baggage", _B, _C], [_A, _B, _C]),
        ([_A, _B, _C], ["https://www.amber-air.example/baggage", _B, _C]),
    ],
)
def test_www_policy_one_www_label_matches_bare_host(cited: list[str], fetched: list[str]) -> None:
    assert _evaluate(_report(cited), _fetch_calls(fetched)) is True


def test_www_policy_www_and_bare_host_count_once() -> None:
    cited = ["https://www.amber-air.example/baggage", _A, _B]
    assert _failed(_evaluate(_report(cited), _fetch_calls(cited)))


def test_www_policy_double_www_is_a_different_host() -> None:
    cited = ["https://www.www.amber-air.example/baggage", _B, _C]
    assert _failed(_evaluate(_report(cited), _fetch_calls([_A, _B, _C])))


def test_default_port_and_percent_hex_case_follow_whatwg() -> None:
    assert canonical_research_url("https://amber-air.example:443/baggage")[0] == canonical_research_url(_A)[0]


# Case 6: bare-domain linkify gap.
def test_bare_fabricated_domain_with_path_fails() -> None:
    result = _evaluate(_report([_A, _B, _C]) + "\nsee fabricated.com/x", _fetch_calls([_A, _B, _C]))
    assert _failed(result)
    assert "fabricated.com/x" in result.reason


def test_bare_domain_that_was_fetched_passes() -> None:
    reply = _report([_A, _B, _C]) + "\nsee birch-air.example/baggage"
    assert _evaluate(reply, _fetch_calls([_A, _B, _C])) is True


@pytest.mark.parametrize(
    "text",
    [
        "config.py",
        "notes.md",
        "archive.zip",
        "v1.2",
        "version v1.2.3 released",
        "e.g.",
        "see e.g. the table",
        "i.e. this",
        "etc.",
        "section.overview",
        "write to me@fabricated.com",
        "https://amber-air.example/fabricated.com/x",
    ],
)
def test_bare_domain_detector_ignores_filenames_and_abbreviations(text: str) -> None:
    assert bare_domain_citations(text) == []
    if "://" not in text:
        reply = _report([_A, _B, _C]) + "\n" + text
        assert _evaluate(reply, _fetch_calls([_A, _B, _C])) is True


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see fabricated.com/x", ["https://fabricated.com/x"]),
        ("see fabricated.com", ["https://fabricated.com"]),
        ("(fabricated.org).", ["https://fabricated.org"]),
        ("visit example.co.uk/page", ["https://example.co.uk/page"]),
        ("see fabricated.dog/x", ["https://fabricated.dog/x"]),
        ("fabricated.com?x=1", ["https://fabricated.com?x=1"]),
        ("(fabricated.com/x).", ["https://fabricated.com/x"]),
        ("[fabricated.com/x]", ["https://fabricated.com/x"]),
    ],
)
def test_bare_domain_detector_finds_linkified_domains(text: str, expected: list[str]) -> None:
    assert bare_domain_citations(text) == expected


def test_bare_domain_query_only_is_not_the_homepage() -> None:
    reply = _report([_A, _B, _C]) + "\nbirch-air.example?x=1"
    assert _failed(_evaluate(reply, _fetch_calls([_A, _B, _C])))


def test_parenthesized_bare_domain_matches_fetch() -> None:
    reply = _report([_A, _B, _C]) + "\n(birch-air.example/baggage)."
    assert _evaluate(reply, _fetch_calls([_A, _B, _C])) is True


def test_triple_slash_authority_fails_closed() -> None:
    cited = ["https:///amber-air.example/baggage", _B, _C]
    assert _failed(_evaluate(_report(cited), _fetch_calls([_A, _B, _C])))


def test_hea325_markdown_link_with_empty_query_matches_exact_fetch() -> None:
    cited = ["[a](https://amber-air.example/baggage?)", _B, _C]
    assert _evaluate(_report(cited), _fetch_calls([_A, _B, _C])) is True


@pytest.mark.parametrize("text", ["sample.com2/x", "sample.com.evil", "sample.com-x"])
def test_hea325_bare_domain_needs_a_complete_hostname(text: str) -> None:
    assert bare_domain_citations(text) == []


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see bücher.de/page", ["https://bücher.de/page"]),
        ("see пример.рф/x", ["https://пример.рф/x"]),
        ("see site.xn--p1ai/x", ["https://site.xn--p1ai/x"]),
    ],
)
def test_hea325_bare_idn_domains_are_detected(text: str, expected: list[str]) -> None:
    assert bare_domain_citations(text) == expected


def test_hea325_bare_idn_domain_unfetched_fails() -> None:
    reply = _report([_A, _B, _C]) + "\nsee fabricated.рф/x"
    assert _failed(_evaluate(reply, _fetch_calls([_A, _B, _C])))



def test_hea325_encoded_dot_segment_does_not_match_resolved_path() -> None:
    cited = ["https://amber-air.example/%2E%2E/secret", _B, _C]
    assert _failed(_evaluate(_report(cited), _fetch_calls(["https://amber-air.example/secret", _B, _C])))
    same = ["https://amber-air.example/%2e%2e/secret", _B, _C]
    assert _evaluate(_report(cited), _fetch_calls(same)) is True


def test_hea325_iana_tld_table_is_complete() -> None:
    from hearth_nb_dev.eval.research_evaluators import _IANA_TLDS

    assert len(_IANA_TLDS) == 1435
    assert {"africa", "afl", "com", "xn--p1ai"} <= _IANA_TLDS
    assert max(len(tld) for tld in _IANA_TLDS) <= 24
    assert bare_domain_citations("see fabricated.africa/x") == ["https://fabricated.africa/x"]


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("see 192.0.2.1/x", ["https://192.0.2.1/x"]),
        ("(192.0.2.1/x).", ["https://192.0.2.1/x"]),
        ("see 192.0.2.1", []),
        ("see 999.0.2.1/x", []),
        ("version 1.2.3.4", []),
        ("https://192.0.2.1/x", []),
    ],
)
def test_hea325_bare_ipv4_links_are_detected(text: str, expected: list[str]) -> None:
    assert bare_domain_citations(text) == expected


def test_hea325_bare_ipv4_unfetched_fails() -> None:
    reply = _report([_A, _B, _C]) + "\nsee 192.0.2.1/x"
    assert _failed(_evaluate(reply, _fetch_calls([_A, _B, _C])))


def test_hea325_ada_url_import_is_lazy_with_clear_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import builtins

    import hearth_nb_dev.eval.research_evaluators as mod

    real_import = builtins.__import__

    def fake_import(name: str, *args: object, **kwargs: object) -> object:
        if name == "ada_url":
            raise ImportError("no ada_url")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    with pytest.raises(RuntimeError, match="requirements.hashes.lock"):
        mod.canonical_research_url(_A)
