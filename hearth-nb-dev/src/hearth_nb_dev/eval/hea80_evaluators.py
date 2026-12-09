"""HEA-80 evaluators: assert configured Ollama model is recorded on each case."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext


@dataclass
class ActiveOllamaModelCheck(Evaluator):
    """Fail when eval harness recorded a different model than the case override."""

    expect_model: str = ""

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        meta = ctx.metadata if isinstance(ctx.metadata, dict) else {}
        expected = (self.expect_model or str(meta.get("ollama_model") or "")).strip()
        if not expected:
            return EvaluationReason(
                value=False,
                reason="ActiveOllamaModelCheck requires expect_model or metadata.ollama_model",
            )
        actual = str(ctx.attributes.get("model_name") or "").strip()
        if not actual:
            return EvaluationReason(value=False, reason="eval did not record model_name")
        if actual != expected:
            return EvaluationReason(
                value=False,
                reason=f"expected active model {expected!r}, eval recorded {actual!r}",
            )
        if expected.startswith("gpt-oss") and actual.lower().startswith("llama"):
            return EvaluationReason(
                value=False,
                reason=f"gpt-oss case ran with {actual!r} instead of {expected!r}",
            )
        return True