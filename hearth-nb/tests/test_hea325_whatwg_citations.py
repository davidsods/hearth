"""HEA-325: research citation checks use the WHATWG URL parser (ada-url) for host matching."""

from __future__ import annotations

import pytest
from pydantic_evals.evaluators import EvaluationReason

from hearth_nb_dev.eval.research_evaluators import bare_domain_citations, canonical_research_url
from test_hea317_research_checks import _evaluate, _fetch_calls, _report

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
