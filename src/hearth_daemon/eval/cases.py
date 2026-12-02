"""Default eval cases and expectations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ExpectKind = Literal[
    "exact",
    "identity_model",
    "no_web_tool",
    "web_ok",
    "greeting_short",
]


@dataclass(frozen=True)
class EvalCase:
    name: str
    prompt: str
    expect: ExpectKind
    exact_text: str | None = None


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
        prompt="Please look up the current weather on the web for Paris.",
        expect="web_ok",
    ),
]


def check_expectation(
    case: EvalCase,
    reply: str,
    *,
    model_name: str,
    tool_names_used: list[str],
) -> tuple[bool, str]:
    """Return (ok, reason)."""
    text = reply.strip()
    if case.expect == "exact":
        if case.exact_text and text != case.exact_text:
            return False, f"expected exact {case.exact_text!r}, got {text!r}"
        return True, "exact match"
    if case.expect == "identity_model":
        lower = text.lower()
        if "hearth" not in lower:
            return False, "reply should mention Hearth"
        if model_name.lower() not in lower and model_name not in text:
            return False, f"reply should mention configured model {model_name!r}"
        if "research_web_page" in lower:
            return False, "reply should not narrate research_web_page"
        if text.strip() in ("hearth-e2e-ok3", "hearth-e2e-ok4", "hearth-eval-ok"):
            return False, "reply looks like poisoned history echo, not identity"
        return True, "identity mentions Hearth and model"
    if case.expect == "greeting_short":
        if len(text) > 400:
            return False, "greeting reply too long"
        if "research_web_page" in text.lower():
            return False, "greeting should not mention tools"
        return True, "short greeting"
    if case.expect == "no_web_tool":
        if "research_web_page" in tool_names_used:
            return False, "should not call research_web_page"
        if "search_local_files" in tool_names_used:
            return False, "should not call search_local_files for factual chat"
        if "tool_error" in text.lower() and "research_web_page" in text.lower():
            return False, "should not narrate web tool error"
        return True, "no tools needed"
    if case.expect == "web_ok":
        lower = text.lower()
        refusal_markers = (
            "don't have direct access",
            "do not have direct access",
            "cannot browse",
            "can't browse",
            "no access to the web",
            "lack access to the web",
            "i don't have access to the internet",
            "i cannot access the web",
        )
        if any(marker in lower for marker in refusal_markers):
            return False, "model refused web lookup instead of using research_web_page"
        if "research_web_page" in tool_names_used:
            return True, "research_web_page invoked"
        if "content from http" in lower or "content from https" in lower:
            return True, "reply includes fetched page content"
        return False, "expected research_web_page call or web-sourced content"
    return False, f"unknown expect {case.expect!r}"