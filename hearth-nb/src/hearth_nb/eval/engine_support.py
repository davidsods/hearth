"""Which shared-eval cases may run on the nb engine (HEA-196).

PyYAML is not used here; rules are derived from case inputs and metadata so CI
does not depend on another registry loader. HEA-182 ``engine_supported: false``
use-case areas are mirrored in ``_GAP_AREAS`` below.
"""

from __future__ import annotations

from typing import Any

from typing import TYPE_CHECKING

from hearth_daemon.eval.models import HearthEvalInputs, HearthEvalOutput

if TYPE_CHECKING:
    from hearth_daemon.eval.runner import EvalRunConfig

_UNSUPPORTED_REPLY_PREFIX = "(eval unsupported on nb engine: "

# Metadata ``area`` values tied to acceptance registry gaps (HEA-182).
_GAP_AREAS = frozenset(
    {
        "documents",
        "notes",
        "people",
        "recall",
        "everyday",
        "skills",
        "mcp",
    }
)


def _parse_inputs(raw: Any) -> HearthEvalInputs:
    return HearthEvalInputs.parse(raw)


def nb_engine_gap_reason(*, case_inputs: Any, case_metadata: Any, config: Any) -> str | None:
    """Return a short reason when ``--engine nb`` must not execute this case."""
    if config.engine != "nb":
        return None
    meta = case_metadata if isinstance(case_metadata, dict) else {}
    if meta.get("engine_supported") is False:
        return "engine_supported=false"
    if config.test_model is not None:
        return "nb engine does not run pydantic-ai TestModel (--mock)"
    parsed = _parse_inputs(case_inputs)
    if parsed.document or parsed.pre_document:
        return "inbound document eval requires nb document channel (gap)"
    if config.mode == "model_only":
        return "model_only eval is not wired for nb"
    for field, label in (
        (parsed.pre_turns, "pre_turns"),
        (parsed.seed_messages, "seed_messages"),
        (parsed.peer_seed_messages, "peer_seed_messages"),
    ):
        if field:
            return f"multi-turn setup {label} is an nb cutover gap"
    if parsed.with_poisoned_history or parsed.poison_peer_chat:
        return "poisoned-history fixtures are an nb cutover gap"
    if parsed.history_pad_chars > 0 or parsed.force_summary_failure:
        return "thread-summary stress inputs are an nb cutover gap"
    if parsed.summary_model_text is not None or parsed.simulate_note_write_failure:
        return "daemon-only eval hooks are an nb cutover gap"
    if parsed.restart_before_prompt:
        return "restart_before_prompt is an nb cutover gap"
    area = str(meta.get("area") or "")
    if area in _GAP_AREAS and meta.get("engine_supported") is not False:
        if meta.get("engine_supported") is not True:
            return f"area={area!r} is an nb cutover gap (HEA-182)"
    return None


def list_gap_areas() -> frozenset[str]:
    return _GAP_AREAS


def unsupported_eval_output(reason: str) -> HearthEvalOutput:
    """Synthetic task output when a turn would have fallen back to the old engine."""
    return HearthEvalOutput(
        reply=f"{_UNSUPPORTED_REPLY_PREFIX}{reason})",
        tools_invoked=[],
    )