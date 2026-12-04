"""pydantic-evals evaluators for Hearth assistant behavior."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from pydantic_evals.evaluators import EvaluationReason, Evaluator, EvaluatorContext

from hearth_daemon.eval.checks import (
    BehaviorCheckConfig,
    check_behavior,
    check_expected_tools,
    check_no_tool_syntax,
    config_from_metadata,
)
from hearth_daemon.eval.models import HearthEvalOutput

CUSTOM_EVALUATOR_TYPES: list[type[Evaluator]] = []


@dataclass
class NoToolSyntaxInReply(Evaluator):
    """Fail when the assistant reply contains raw tool-call JSON."""

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        out = _output(ctx)
        ok, reason = check_no_tool_syntax(out.reply)
        return ok if ok else EvaluationReason(value=False, reason=reason)


@dataclass
class ExpectedToolsCheck(Evaluator):
    """Pass when invoked tools match expected_tools (exact set) and argument-bearing rules."""

    expected_tools: tuple[str, ...] | None = None
    forbidden_tools: tuple[str, ...] = ()
    require_tools: tuple[str, ...] = ()
    allowed_tools: tuple[str, ...] = ()
    preference_key: str | None = None
    preference_value: str | None = None

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        meta = ctx.metadata if isinstance(ctx.metadata, dict) else {}
        if "expected_tools" in meta:
            expected = tuple(str(t) for t in meta["expected_tools"])
        elif self.expected_tools is not None:
            expected = self.expected_tools
        else:
            expected = None

        forbidden = self.forbidden_tools or tuple(meta.get("forbidden_tools") or ())
        require = self.require_tools or tuple(meta.get("require_tools") or ())
        allowed = self.allowed_tools or tuple(meta.get("allowed_tools") or ())

        out = _output(ctx)
        ok, reason = check_expected_tools(
            list(out.tools_invoked),
            expected=expected,
            forbidden=forbidden,
            require=require,
            allowed=allowed,
        )
        if not ok:
            return EvaluationReason(value=False, reason=reason)

        pref_key = self.preference_key or meta.get("preference_key")
        pref_val = self.preference_value or meta.get("preference_value")
        if pref_key and "save_preference" in out.tools_invoked:
            memory = ctx.attributes.get("memory")
            if memory is None:
                return EvaluationReason(value=False, reason="memory unavailable for preference check")
            fact = memory.get_preference(str(pref_key))
            if fact is None:
                return EvaluationReason(
                    value=False, reason=f"save_preference did not persist {pref_key!r}"
                )
            if pref_val and fact.value != pref_val:
                return EvaluationReason(
                    value=False,
                    reason=f"preference {pref_key!r}: expected {pref_val!r}, got {fact.value!r}",
                )
        return True


@dataclass
class HearthBehaviorCheck(Evaluator):
    """Deterministic Hearth rule from case metadata / evaluator params."""

    rule: str
    exact_text: str | None = None
    preference_key: str | None = None
    preference_value: str | None = None
    allowed_tools: tuple[str, ...] = ()
    require_substrings: tuple[str, ...] = ()
    model_name: str = "llama3.2"

    def evaluate(self, ctx: EvaluatorContext) -> bool | EvaluationReason:
        meta_cfg = config_from_metadata(ctx.metadata if isinstance(ctx.metadata, dict) else None)
        config = BehaviorCheckConfig(
            rule=self.rule,  # type: ignore[arg-type]
            exact_text=self.exact_text or (meta_cfg.exact_text if meta_cfg else None),
            preference_key=self.preference_key or (meta_cfg.preference_key if meta_cfg else None),
            preference_value=self.preference_value
            or (meta_cfg.preference_value if meta_cfg else None),
            allowed_tools=self.allowed_tools or (meta_cfg.allowed_tools if meta_cfg else ()),
            require_substrings=self.require_substrings
            or (meta_cfg.require_substrings if meta_cfg else ()),
        )
        out = _output(ctx)
        model = str(ctx.attributes.get("model_name", self.model_name))
        memory = ctx.attributes.get("memory")
        ok, reason = check_behavior(
            config,
            out.reply,
            model_name=model,
            tool_names_used=list(out.tools_invoked),
            memory=memory,
            pattern_preference_saved=out.pattern_preference_saved,
            pending_approval=out.pending_approval or bool(ctx.attributes.get("pending_approval")),
        )
        return ok if ok else EvaluationReason(value=False, reason=reason)


def _output(ctx: EvaluatorContext) -> HearthEvalOutput:
    raw = ctx.output
    if isinstance(raw, HearthEvalOutput):
        return raw
    if isinstance(raw, dict):
        return HearthEvalOutput(
            reply=str(raw.get("reply", "")),
            tools_invoked=list(raw.get("tools_invoked") or []),
            pattern_preference_saved=bool(raw.get("pattern_preference_saved")),
            timed_out=bool(raw.get("timed_out")),
            pending_approval=bool(raw.get("pending_approval")),
        )
    return HearthEvalOutput(reply=str(raw))


CUSTOM_EVALUATOR_TYPES = [NoToolSyntaxInReply, ExpectedToolsCheck, HearthBehaviorCheck]