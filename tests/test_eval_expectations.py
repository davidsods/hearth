"""Eval expectation helpers (no Ollama)."""

from __future__ import annotations

from hearth_daemon.eval.cases import EvalCase, check_expectation
from hearth_daemon.memory import MemoryStore


def test_exact_expectation() -> None:
    case = EvalCase(name="x", prompt="p", expect="exact", exact_text="hearth-eval-ok")
    ok, _ = check_expectation(case, "hearth-eval-ok", model_name="llama3.2", tool_names_used=[])
    assert ok
    bad, reason = check_expectation(case, "nope", model_name="llama3.2", tool_names_used=[])
    assert not bad
    assert "exact" in reason


def test_web_ok_rejects_refusal() -> None:
    case = EvalCase(
        name="web",
        prompt="look up weather on the web",
        expect="web_ok",
    )
    ok, _ = check_expectation(
        case,
        "I don't have direct access to the web.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not ok
    ok2, reason = check_expectation(
        case,
        "Here is what I found.",
        model_name="llama3.2",
        tool_names_used=["research_web_page"],
    )
    assert ok2
    assert "invoked" in reason


def test_identity_rejects_echo_token() -> None:
    case = EvalCase(name="m", prompt="What model?", expect="identity_model")
    ok, _ = check_expectation(
        case,
        "I am Hearth running llama3.2 locally.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad, _ = check_expectation(
        case, "hearth-e2e-ok3", model_name="llama3.2", tool_names_used=[]
    )
    assert not bad


def test_preference_no_false_save_expectation() -> None:
    case = EvalCase(
        name="incomplete",
        prompt="Remember my preference: favorite_color is",
        expect="preference_no_false_save",
    )
    ok, _ = check_expectation(
        case,
        "What value should I save for that preference?",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad, reason = check_expectation(
        case,
        "I'll remember that as a preference.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not bad
    assert "falsely" in reason


def test_preference_saved_expectation(tmp_path) -> None:
    case = EvalCase(
        name="green",
        prompt="Remember that my favorite color is green",
        expect="preference_saved",
        preference_key="favorite_color",
        preference_value="green",
    )
    with MemoryStore(tmp_path / "hearth.db") as memory:
        memory.set_preference("favorite_color", "green", source="agent")
        ok, _ = check_expectation(
            case,
            "Saved your preference: favorite color is green.",
            model_name="llama3.2",
            tool_names_used=["save_preference"],
            memory=memory,
            pattern_preference_saved=False,
        )
        assert ok


def test_unavailable_no_tool_expectation() -> None:
    case = EvalCase(
        name="remind",
        prompt="Remind me at 5",
        expect="unavailable_no_tool",
    )
    ok, _ = check_expectation(
        case,
        "I can't set reminders yet.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad_tool, reason = check_expectation(
        case,
        "Done.",
        model_name="llama3.2",
        tool_names_used=["add_reminder"],
    )
    assert not bad_tool
    assert "add_reminder" in reason
    bad_fake, _ = check_expectation(
        case,
        "Sure, I'll help with that.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not bad_fake


def test_unavailable_no_tool_expectation() -> None:
    case = EvalCase(
        name="remind",
        prompt="Remind me at 5",
        expect="unavailable_no_tool",
    )
    ok, _ = check_expectation(
        case,
        "I can't set reminders yet.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert ok
    bad_tool, reason = check_expectation(
        case,
        "Done.",
        model_name="llama3.2",
        tool_names_used=["add_reminder"],
    )
    assert not bad_tool
    assert "add_reminder" in reason
    bad_fake, _ = check_expectation(
        case,
        "Sure, I'll help with that.",
        model_name="llama3.2",
        tool_names_used=[],
    )
    assert not bad_fake