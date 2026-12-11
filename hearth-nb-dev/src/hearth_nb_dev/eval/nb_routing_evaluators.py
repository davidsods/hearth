"""HEA-92: intent-routing check against the hearth-nb router (hermetic, no model).

The shared `IntentRoutingExpectation` evaluator lives in the frozen daemon package
and classifies with the daemon router, which has no nb-only intents such as
`contact_lookup`. Datasets for nb-only intents use this evaluator instead.
"""

from __future__ import annotations

import os
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Iterator

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@contextmanager
def _case_flag_on(meta: dict[str, Any]) -> Iterator[None]:
    """Turn on the case's own feature flag while classifying, if it isn't already set."""
    flag = str(meta.get("flag") or "").strip()
    if not flag.startswith("HEARTH_NB_") or os.environ.get(flag, "").strip():
        yield
        return
    os.environ[flag] = "1"
    try:
        yield
    finally:
        os.environ.pop(flag, None)


@dataclass
class NbIntentRoutingExpectation(Evaluator):
    """Assert the nb router's intent and, optionally, the tools its route allows."""

    expected_intent: str = ""
    require_route_tools: list[str] = field(default_factory=list)

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        from hearth_nb.intent_router import TurnIntent, build_turn_route, classify_turn_intent

        meta = ctx.metadata if isinstance(ctx.metadata, dict) else {}
        expected = self.expected_intent or str(meta.get("expected_intent") or "")
        raw = ctx.inputs
        if isinstance(raw, dict):
            prompt = str(raw.get("prompt") or "")
        else:
            prompt = str(getattr(raw, "prompt", raw) or "")
        if not prompt.strip():
            return EvaluationReason(value=False, reason="missing prompt")
        try:
            exp_enum = TurnIntent(expected) if expected else None
        except ValueError:
            return EvaluationReason(value=False, reason=f"unknown nb expected_intent {expected!r}")
        with _case_flag_on(meta):
            got = classify_turn_intent(prompt)
            route = build_turn_route(prompt, got)
        if exp_enum is not None and got != exp_enum:
            return EvaluationReason(
                value=False, reason=f"expected intent {expected!r}, got {got.value!r}"
            )
        if self.require_route_tools:
            allowed = set(route.tool_allowlist or ())
            missing = [t for t in self.require_route_tools if t not in allowed]
            if missing:
                return EvaluationReason(
                    value=False, reason=f"route does not allow required tools {missing}"
                )
        return True
