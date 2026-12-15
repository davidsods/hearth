"""Hermetic offered-tool assertions against the nb routes."""

from dataclasses import replace
from types import SimpleNamespace

import pytest
from pydantic_evals.evaluators import EvaluationReason

from hearth_nb import intent_router
from hearth_nb_dev.eval.nb_routing_evaluators import NbIntentRoutingExpectation

FACTUAL_PROMPT = "What is the capital of Italy?"
WEB_PROMPT = "Please look up the capital of France on the web."
FILE_PROMPT = "Find my budget spreadsheet on this Mac"


def _context(prompt: str) -> SimpleNamespace:
    return SimpleNamespace(inputs={"prompt": prompt}, metadata={})


@pytest.mark.parametrize(
    ("prompt", "intent", "profile", "allowlist"),
    [
        (FACTUAL_PROMPT, "question_no_tools", "none", []),
        ("Hello!", "greeting", "none", []),
        (WEB_PROMPT, "web_research", "all", ["search_web", "research_web_page"]),
        (FILE_PROMPT, "file_local", "no_web", ["search_local_files"]),
    ],
)
def test_routing_evaluator_checks_offered_tools(
    prompt: str, intent: str, profile: str, allowlist: list[str],
) -> None:
    route = intent_router.route_from_intent(prompt)
    assert route.tool_profile == profile
    assert set(route.tool_allowlist or ()) == set(allowlist)
    check = NbIntentRoutingExpectation(
        expected_intent=intent,
        require_tool_count=len(allowlist),
        max_tool_count=7,
        allowed_offered_tools=allowlist,
    )

    assert check.evaluate(_context(prompt)) is True


@pytest.mark.parametrize(
    "check",
    [
        NbIntentRoutingExpectation(require_tool_count=0),
        NbIntentRoutingExpectation(max_tool_count=1),
        NbIntentRoutingExpectation(allowed_offered_tools=["search_web"]),
    ],
)
def test_routing_evaluator_rejects_web_route_with_unmet_constraints(
    check: NbIntentRoutingExpectation,
) -> None:
    result = check.evaluate(_context(WEB_PROMPT))

    assert isinstance(result, EvaluationReason)
    assert result.value is False


def test_routing_evaluator_handles_unknown_offered_tools(monkeypatch: pytest.MonkeyPatch) -> None:
    route = replace(intent_router.route_from_intent(WEB_PROMPT), tool_allowlist=None)
    monkeypatch.setattr(intent_router, "build_turn_route", lambda *_: route)
    ctx = _context(WEB_PROMPT)

    assert NbIntentRoutingExpectation(max_tool_count=7).evaluate(ctx) is True
    for check in (
        NbIntentRoutingExpectation(require_tool_count=0),
        NbIntentRoutingExpectation(allowed_offered_tools=[]),
    ):
        result = check.evaluate(ctx)
        assert isinstance(result, EvaluationReason)
        assert result.value is False
