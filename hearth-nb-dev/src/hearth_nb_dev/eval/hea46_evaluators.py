"""HEA-46 evaluators: RAM-tier catalog checks for nb bake-off feature cases."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_nb.model_bakeoff_catalog import catalog_for_tag, ram_tier_install_model
from hearth_nb.ollama_defaults import is_nanbeige_model, is_qwen4_model


@dataclass
class BakeoffRamTierCheck(Evaluator):
    """Assert the install model and require catalog entries for bake-off candidates."""

    expect_model: str = ""
    ram_gb: int = 0

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        meta = ctx.metadata if isinstance(ctx.metadata, dict) else {}
        ram = int(self.ram_gb or meta.get("bakeoff_ram_gb") or 0)
        expected = (self.expect_model or str(meta.get("expect_install_model") or "")).strip()
        if ram <= 0 or not expected:
            return EvaluationReason(
                value=False,
                reason="BakeoffRamTierCheck needs ram_gb and expect_install_model",
            )
        actual = ram_tier_install_model(ram)
        if actual != expected:
            return EvaluationReason(
                value=False,
                reason=f"ram {ram} GiB → {actual!r}, expected {expected!r}",
            )
        if not is_qwen4_model(actual) and not is_nanbeige_model(actual) and catalog_for_tag(actual) is None:
            return EvaluationReason(value=False, reason=f"no catalog row for {actual!r}")
        return True
