"""HEA-46 evaluators: RAM-tier catalog checks for nb bake-off feature cases."""

from __future__ import annotations

from dataclasses import dataclass

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_nb.model_bakeoff_catalog import catalog_for_tag, ram_tier_install_model


@dataclass
class BakeoffRamTierCheck(Evaluator):
    """Assert the catalog's install model for ``metadata.bakeoff_ram_gb``."""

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
        spec = catalog_for_tag(actual)
        if spec is None:
            return EvaluationReason(value=False, reason=f"no catalog row for {actual!r}")
        return True