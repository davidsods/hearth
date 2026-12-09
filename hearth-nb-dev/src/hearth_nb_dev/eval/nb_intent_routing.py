"""Route IntentRoutingExpectation through hearth-nb intent_router on nb eval runs."""

from __future__ import annotations

from typing import Any


def install_nb_intent_routing_evaluator() -> None:
    from hearth_daemon.eval import evaluators as ev_mod
    from hearth_daemon.eval.evaluators import IntentRoutingExpectation
    from pydantic_evals.evaluators import EvaluationReason, EvaluatorContext

    if getattr(IntentRoutingExpectation, "_hearth_nb_intent_wrap", False):
        return

    def _evaluate(self: IntentRoutingExpectation, ctx: EvaluatorContext) -> bool | EvaluationReason:
        from hearth_daemon.eval.checks import check_routing_offered_tools
        from hearth_daemon.eval.models import HearthEvalInputs
        from hearth_nb.intent_router import TurnIntent, classify_turn_intent
        from hearth_nb.tool_prepare import offered_tools_for_user_turn
        from hearth_nb.tools.pool import build_hearth_tool_pool

        meta = ctx.metadata if isinstance(ctx.metadata, dict) else {}
        expected = self.expected_intent or str(meta.get("expected_intent") or "")
        raw_inputs = ctx.inputs
        if isinstance(raw_inputs, HearthEvalInputs):
            prompt = raw_inputs.prompt
        elif isinstance(raw_inputs, dict):
            prompt = str(raw_inputs.get("prompt", ""))
        else:
            prompt = str(raw_inputs)
        got = classify_turn_intent(prompt)
        if expected:
            try:
                exp_enum = TurnIntent(expected)
            except ValueError:
                return EvaluationReason(value=False, reason=f"unknown expected_intent {expected!r}")
            if got != exp_enum:
                return EvaluationReason(
                    value=False,
                    reason=f"expected intent {expected!r}, got {got.value!r}",
                )
        registered = [t.name for t in build_hearth_tool_pool()]
        offered = offered_tools_for_user_turn(prompt, registered)
        ok, reason = check_routing_offered_tools(
            offered,
            require_count=self.require_tool_count,
            max_count=self.max_tool_count,
        )
        return ok if ok else EvaluationReason(value=False, reason=reason)

    IntentRoutingExpectation.evaluate = _evaluate  # type: ignore[method-assign]
    IntentRoutingExpectation._hearth_nb_intent_wrap = True