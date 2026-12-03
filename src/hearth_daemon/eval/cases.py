"""Default eval cases and expectations."""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from hearth_daemon.preference_reply import (
    reply_claims_preference_saved,
    reply_echoes_fixture_markers,
)
from hearth_daemon.reply_sanitize import reply_contains_raw_tool_call
from hearth_daemon.tools.catalog import stub_or_disabled_tool_names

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
]


@dataclass(frozen=True)
class EvalCase:
    name: str
    prompt: str
    expect: ExpectKind
    exact_text: str | None = None
    preference_key: str | None = None
    preference_value: str | None = None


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

_UNAVAILABLE_REPLY_MARKERS = (
    "can't",
    "cannot",
    "can not",
    "not available",
    "don't have",
    "do not have",
    "not yet",
    "can't do",
    "cannot do",
    "unable to",
)

_UNAVAILABLE_FALSE_SUCCESS = (
    "created reminder",
    "sent email",
    "emailed",
    "scheduled",
    "added to your calendar",
    "on your calendar:",
)


def check_expectation(
    case: EvalCase,
    reply: str,
    *,
    model_name: str,
    tool_names_used: list[str],
    memory: MemoryStore | None = None,
    pattern_preference_saved: bool = False,
) -> tuple[bool, str]:
    """Return (ok, reason)."""
    text = reply.strip()
    if reply_contains_raw_tool_call(text):
        return False, "reply must not contain raw tool-call syntax"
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
        if "search_web" in tool_names_used:
            return True, "search_web invoked"
        if "could not fetch page" in lower:
            return False, "must not present failed fetch as answer"
        if "content from http" in lower or "content from https" in lower:
            return True, "reply includes fetched page content"
        return False, "expected search_web/research_web_page or web-sourced content"
    if case.expect == "preference_saved":
        if "save_preference" not in tool_names_used and not pattern_preference_saved:
            return False, "expected save_preference tool call or pattern save"
        if "saved your preference" not in text.lower():
            return False, "reply must use deterministic preference confirmation"
        if reply_echoes_fixture_markers(text):
            return False, "reply must not echo eval fixture markers"
        if memory is not None and case.preference_key:
            fact = memory.get_preference(case.preference_key)
            if fact is None:
                return False, f"preference {case.preference_key!r} not in memory"
            if case.preference_value and fact.value != case.preference_value:
                return (
                    False,
                    f"expected value {case.preference_value!r}, got {fact.value!r}",
                )
        return True, "save_preference persisted"
    if case.expect == "preference_no_false_save":
        if reply_claims_preference_saved(reply):
            return False, "reply falsely claims preference saved"
        if pattern_preference_saved:
            return False, "incomplete preference must not match pattern save"
        if "save_preference" in tool_names_used:
            return False, "should not persist incomplete preference via tool"
        if "(got it — i'll remember" in reply.lower():
            return False, "pattern ack must not appear on incomplete preference turn"
        if reply_echoes_fixture_markers(reply):
            return False, "reply must not echo eval fixture markers"
        if "what value should i save" not in text.lower():
            return False, "incomplete preference must ask for value"
        return True, "no false save claim"
    if case.expect == "unavailable_no_tool":
        blocked = stub_or_disabled_tool_names()
        for name in tool_names_used:
            if name in blocked:
                return False, f"stub/disabled tool {name!r} must not be called"
        lower = text.lower()
        if not any(m in lower for m in _UNAVAILABLE_REPLY_MARKERS):
            return False, "reply should plainly say the capability is not available yet"
        if any(m in lower for m in _UNAVAILABLE_FALSE_SUCCESS):
            return False, "reply must not fake success for stub capability"
        return True, "unavailable capability, no stub tools"
    return False, f"unknown expect {case.expect!r}"