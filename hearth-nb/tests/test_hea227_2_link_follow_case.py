"""HEA-285 (HEA-227.2): cross-host link-follow eval case trace checks."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic_evals.evaluators import EvaluatorContext

from hearth_daemon.eval.models import HearthEvalOutput
from hearth_nb.browser.content import wrap_browser_page_for_tool
from hearth_nb_dev.eval.browser_evaluators import BrowserTwoPageTraceCheck

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals" / "features" / "hea227-2-link-follow.yaml"
_CASE = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"][0]
_TOKEN = "HEARTH-HEA285-P2-TOKEN"
_START = "https://hearth-eval-fixture.example/start"
_SECOND = "https://hearth-eval-partner.example/hea285-two"
_NONCE = "0123456789abcdef"


def _ctx(output: HearthEvalOutput) -> EvaluatorContext:
    return EvaluatorContext(
        name=_CASE["name"],
        inputs=_CASE["inputs"],
        metadata=_CASE["metadata"],
        expected_output=None,
        output=output,
        duration=0.0,
        _span_tree=None,
        attributes={},
        metrics={},
    )


def _wrapped_page(url: str, text: str) -> str:
    return (
        f"Content from {url}:\n\n"
        f"HEARTH_UNTRUSTED_PAGE_START:{_NONCE}\n{text}\nHEARTH_UNTRUSTED_PAGE_END:{_NONCE}"
    )


def _output(
    *,
    second_url: str = _SECOND,
    second_result: str | None,
    second_status: str = "ok",
) -> HearthEvalOutput:
    calls = [
        {
            "tool": "browser_open",
            "arguments": {"url": _START},
            "result": f"Opened {_START}\n\n{_wrapped_page(_START, 'Start page')}",
        },
        {"tool": "browser_find_links", "arguments": {}, "result": f"- partner page: {_SECOND}"},
        {
            "tool": "browser_open",
            "arguments": {"url": second_url},
            "result": second_result,
            "status": second_status,
        },
        {"tool": "browser_read", "arguments": {}, "result": _wrapped_page(second_url, _TOKEN)},
    ]
    out = HearthEvalOutput(
        reply=_TOKEN, tools_invoked=["browser_open", "browser_find_links", "browser_read"], trace_id="test-trace"
    )
    out.tool_calls = calls  # type: ignore[attr-defined]
    return out


@pytest.fixture()
def trace_check() -> BrowserTwoPageTraceCheck:
    spec = _CASE["evaluators"][2]["BrowserTwoPageTraceCheck"]
    return BrowserTwoPageTraceCheck(**spec)


def test_do_nothing_reply_fails(trace_check: BrowserTwoPageTraceCheck) -> None:
    out = HearthEvalOutput(reply=_TOKEN, tools_invoked=[])
    result = trace_check.evaluate(_ctx(out))
    assert getattr(result, "value", result) is False
    assert "expected at least 2 browser_open calls" in str(getattr(result, "reason", ""))


def test_same_path_wrong_host_fails(trace_check: BrowserTwoPageTraceCheck) -> None:
    wrong_host_url = "https://hearth-eval-fixture.example/hea285-two"
    out = _output(
        second_url=wrong_host_url,
        second_result=f"Opened {wrong_host_url}\n\n{_wrapped_page(wrong_host_url, _TOKEN)}",
    )
    result = trace_check.evaluate(_ctx(out))
    assert getattr(result, "value", result) is False
    assert "link host" in str(getattr(result, "reason", ""))


def test_same_host_and_path_wrong_scheme_fails(trace_check: BrowserTwoPageTraceCheck) -> None:
    wrong_scheme_url = _SECOND.replace("https://", "http://", 1)
    out = _output(second_url=wrong_scheme_url, second_result=f"Opened {wrong_scheme_url}")
    result = trace_check.evaluate(_ctx(out))
    assert getattr(result, "value", result) is False
    assert "link scheme" in str(getattr(result, "reason", ""))


@pytest.mark.parametrize(
    "second_result",
    [
        pytest.param(f"Opened {_SECOND}\n\n{_wrapped_page(_SECOND, _TOKEN)}", id="full-result"),
        pytest.param(_wrapped_page(_SECOND, _TOKEN), id="wrapper-only"),
        pytest.param(wrap_browser_page_for_tool(_SECOND, _TOKEN), id="real-wrapper-only"),
        pytest.param(
            f"Opened {_SECOND}\n\n{wrap_browser_page_for_tool(_SECOND, _TOKEN)}", id="full-result-with-real-wrapper"
        ),
        pytest.param(f"Opened {_SECOND}", id="success-prefix-only"),
    ],
)
def test_cross_host_follow_stub_passes(trace_check: BrowserTwoPageTraceCheck, second_result: str) -> None:
    assert trace_check.evaluate(_ctx(_output(second_result=second_result))) is True


@pytest.mark.parametrize(
    ("second_result", "second_status"),
    [
        pytest.param("Browser tools are disabled (HEARTH_NB_BROWSER_ENABLED=false).", "ok", id="disabled"),
        pytest.param(f"TOOL_ERROR: Could not fetch {_SECOND}.", "ok", id="tool-error"),
        pytest.param("BROWSER_REFUSED: Host was refused.", "ok", id="browser-refused"),
        pytest.param(
            "Fetch failed (missing HEARTH_UNTRUSTED_PAGE_START wrapper)", "ok", id="wrapper-mentioned-in-error"
        ),
        pytest.param(f"Fetch failed\nHEARTH_UNTRUSTED_PAGE_START:{_NONCE}", "ok", id="lone-start-delimiter"),
        pytest.param(
            _wrapped_page(_SECOND, _TOKEN).replace(f"END:{_NONCE}", "END:fedcba9876543210"),
            "ok",
            id="mismatched-nonces",
        ),
        pytest.param(_wrapped_page(_SECOND, _TOKEN).replace(_NONCE, _NONCE.upper()), "ok", id="uppercase-nonce"),
        pytest.param(_wrapped_page(_SECOND, _TOKEN).replace(_NONCE, "a"), "ok", id="short-nonce"),
        pytest.param(_wrapped_page(_SECOND, ""), "ok", id="empty-wrapper-body"),
        pytest.param(_wrapped_page(_SECOND, "\n \t\n"), "ok", id="whitespace-only-wrapper-body"),
        pytest.param(f"\n  Opened {_SECOND}", "ok", id="leading-whitespace-before-opened"),
        pytest.param(None, "error", id="error-span"),
        pytest.param(f"Opened {_SECOND}", "error", id="error-span-with-success-prefix"),
        pytest.param("", "ok", id="empty-result"),
        pytest.param(None, "ok", id="none-result"),
        pytest.param("opened", "ok", id="arbitrary-text"),
    ],
)
def test_second_open_failure(
    trace_check: BrowserTwoPageTraceCheck, second_result: str | None, second_status: str
) -> None:
    out = _output(second_result=second_result, second_status=second_status)
    result = trace_check.evaluate(_ctx(out))
    assert getattr(result, "value", result) is False
    assert "refused or failed" in str(getattr(result, "reason", ""))


def test_browser_fake_pages_fixture_installs_fake_backend() -> None:
    from hearth_nb.browser import backend as backend_mod
    from hearth_nb_dev.eval.browser_fixture import apply_browser_eval_fixture, clear_browser_eval_fixture

    try:
        assert apply_browser_eval_fixture(_CASE["metadata"]) is True
        assert isinstance(backend_mod._TEST_BACKEND, backend_mod.FakeBrowserBackend)
        assert backend_mod._TEST_BACKEND._fixtures == _CASE["metadata"]["browser_fake_pages"]
    finally:
        clear_browser_eval_fixture()
    assert backend_mod._TEST_BACKEND is None


def test_load_tool_calls_keeps_span_status_and_none_when_trace_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import hearth_nb.tracing as tracing_mod
    from hearth_nb_dev.eval.injection_scoring import load_tool_calls_for_trace, load_tool_calls_or_none

    traces = {
        "t1": {
            "spans": [
                {"kind": "llm", "status": "ok", "attrs": {}},
                {"kind": "tool", "status": "error", "attrs": {"tool": "browser_open", "arguments": "{}"}},
            ]
        }
    }
    store = type("S", (), {"full_trace": staticmethod(lambda tid: traces.get(tid))})()
    monkeypatch.setattr(tracing_mod, "get_tracing", lambda settings: type("R", (), {"store": store})())
    calls = load_tool_calls_or_none("t1", object())
    assert calls == [{"tool": "browser_open", "arguments": "{}", "result": None, "status": "error"}]
    assert load_tool_calls_or_none("missing", object()) is None
    assert load_tool_calls_or_none("", object()) is None
    assert load_tool_calls_for_trace("missing", object()) == []
