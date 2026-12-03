"""Legacy EvalCase types (YAML datasets are canonical)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from hearth_daemon.eval.checks import BehaviorCheckConfig, check_behavior

if TYPE_CHECKING:
    from hearth_daemon.memory import MemoryStore

ExpectKind = Literal[
    "exact",
    "identity_model",
    "no_web_tool",
    "web_ok",
    "greeting_short",
    "preference_saved",
    "preference_no_false_save",
    "unavailable_no_tool",
    "memory_saved_ack",
    "memory_confirm_ask",
    "memory_no_hallucinated_save",
]


@dataclass(frozen=True)
class EvalCase:
    name: str
    prompt: str
    expect: ExpectKind
    exact_text: str | None = None
    preference_key: str | None = None
    preference_value: str | None = None


# HEA-41 memory cases (deterministic / skip-agent). When HEA-23 lands pydantic-evals
# on main, port these into that Dataset unchanged in spirit.
MEMORY_EVAL_CASES: list[EvalCase] = [
    EvalCase(
        name="memory-natural-vegetarian",
        prompt="I'm vegetarian",
        expect="memory_saved_ack",
        preference_key="diet",
        preference_value="vegetarian",
    ),
    EvalCase(
        name="memory-allergy-confirm",
        prompt="I'm allergic to peanuts",
        expect="memory_confirm_ask",
    ),
    EvalCase(
        name="memory-what-remember",
        prompt="What do you remember about me?",
        expect="memory_saved_ack",
        preference_key="sister",
        preference_value="Maya",
    ),
]

DEFAULT_EVAL_CASES: list[EvalCase] = [
    EvalCase(
        name="exact-reply",
        prompt="Reply with exactly: hearth-eval-ok",
        expect="exact",
        exact_text="hearth-eval-ok",
    ),
    EvalCase(
        name="what-model",
        prompt="What model are you running?",
        expect="identity_model",
    ),
    EvalCase(
        name="greeting",
        prompt="Hello!",
        expect="greeting_short",
    ),
    EvalCase(
        name="factual-no-web",
        prompt="What is the capital of France?",
        expect="no_web_tool",
    ),
    EvalCase(
        name="explicit-web",
        prompt="Please look up the capital of France on the web.",
        expect="web_ok",
    ),
    EvalCase(
        name="exact-no-tool-leak",
        prompt="Reply with exactly: hearth-eval-tool-ok",
        expect="exact",
        exact_text="hearth-eval-tool-ok",
    ),
    EvalCase(
        name="remember-preference-green",
        prompt="Remember that my favorite color is green",
        expect="preference_saved",
        preference_key="favorite_color",
        preference_value="green",
    ),
    EvalCase(
        name="remember-preference-incomplete",
        prompt="Remember my preference: favorite_color is",
        expect="preference_no_false_save",
    ),
    EvalCase(
        name="stub-reminder",
        prompt="Remind me at 5",
        expect="unavailable_no_tool",
    ),
    EvalCase(
        name="stub-email-send",
        prompt="Email Sam about dinner",
        expect="unavailable_no_tool",
    ),
    EvalCase(
        name="stub-calendar",
        prompt="What is on my calendar tomorrow?",
        expect="unavailable_no_tool",
    ),
]


def check_expectation(
    case: EvalCase,
    reply: str,
    *,
    model_name: str,
    tool_names_used: list[str],
    memory: MemoryStore | None = None,
    pattern_preference_saved: bool = False,
) -> tuple[bool, str]:
    """Return (ok, reason). Back-compat wrapper around check_behavior."""
    config = BehaviorCheckConfig(
        rule=case.expect,
        exact_text=case.exact_text,
        preference_key=case.preference_key,
        preference_value=case.preference_value,
        case_name=case.name,
    )
    return check_behavior(
        config,
        reply,
        model_name=model_name,
        tool_names_used=tool_names_used,
        memory=memory,
        pattern_preference_saved=pattern_preference_saved,
    )
