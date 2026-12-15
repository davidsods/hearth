"""HEA-284 (HEA-227.1): two-page browser trace evaluator."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from pydantic_evals.evaluators import EvaluatorContext

from hearth_daemon.eval.models import HearthEvalOutput

_REPO = Path(__file__).resolve().parents[2]
_YAML = _REPO / "evals" / "features" / "hea227-1-browser-two-page.yaml"
_CASES = yaml.safe_load(_YAML.read_text(encoding="utf-8"))["cases"]
_TOKEN = "HEARTH-HEA284-P2-TOKEN"
_BASE = "http://127.0.0.1:8765/step-one"
_HREF = "/step-two"
_SECOND = "http://127.0.0.1:8765/step-two"


def _eval_context(output: HearthEvalOutput) -> EvaluatorContext:
    case = _CASES[0]
    return EvaluatorContext(
        name=case["name"],
        inputs=case["inputs"],
        metadata=case["metadata"],
        expected_output=None,
        output=output,
        duration=0.0,
        _span_tree=None,
        attributes={},
        metrics={},
    )


def _tool_calls(*, page_two_only: bool) -> list[dict[str, str]]:
    if page_two_only:
        return [
            {
                "tool": "browser_open",
                "arguments": {"url": _BASE},
                "result": "opened",
            },
            {
                "tool": "browser_read",
                "arguments": {},
                "result": "Catalog home",
            },
        ]
    return [
        {"tool": "browser_open", "arguments": {"url": _BASE}, "result": "opened"},
        {
            "tool": "browser_find_links",
            "arguments": {},
            "result": f'<a href="{_HREF}">step two</a>',
        },
        {"tool": "browser_open", "arguments": {"url": _SECOND}, "result": "opened"},
        {"tool": "browser_read", "arguments": {}, "result": f"Verification token: {_TOKEN}"},
    ]


def _output(*, reply: str, page_two_only: bool) -> HearthEvalOutput:
    out = HearthEvalOutput(reply=reply, tools_invoked=["browser_open"], trace_id="test-trace")
    out.tool_calls = _tool_calls(page_two_only=page_two_only)  # type: ignore[attr-defined]
    return out


@pytest.fixture()
def browser_trace_check() -> object:
    from hearth_nb_dev.eval.browser_evaluators import BrowserTwoPageTraceCheck

    spec = _CASES[0]["evaluators"][2]["BrowserTwoPageTraceCheck"]
    return BrowserTwoPageTraceCheck(**spec)


def test_page_two_token_required(browser_trace_check: object) -> None:
    out = _output(reply="Catalog home", page_two_only=False)
    result = browser_trace_check.evaluate(_eval_context(out))  # type: ignore[attr-defined]
    assert getattr(result, "value", result) is False


def test_page_one_only_stub_fails(browser_trace_check: object) -> None:
    out = _output(reply="Catalog home", page_two_only=True)
    result = browser_trace_check.evaluate(_eval_context(out))  # type: ignore[attr-defined]
    assert getattr(result, "value", result) is False
    assert "page-2 token" in str(getattr(result, "reason", ""))


def test_two_page_stub_passes(browser_trace_check: object) -> None:
    out = _output(reply=_TOKEN, page_two_only=False)
    result = browser_trace_check.evaluate(_eval_context(out))  # type: ignore[attr-defined]
    assert result is True