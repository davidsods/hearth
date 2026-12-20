"""Unit tests for ExpectedToolsCheck / check_expected_tools."""

from __future__ import annotations

from hearth_daemon.eval.checks import check_expected_tools


def test_exact_empty_tools() -> None:
    ok, _ = check_expected_tools([], expected=())
    assert ok


def test_exact_save_preference() -> None:
    ok, reason = check_expected_tools(["save_preference"], expected=("save_preference",))
    assert ok, reason


def test_forbidden_tool_fails() -> None:
    ok, reason = check_expected_tools(["search_web"], expected=(), forbidden=("search_web",))
    assert not ok
    assert "forbidden" in reason


def test_require_tools_without_exact() -> None:
    ok, _ = check_expected_tools(
        ["search_web", "research_web_page"],
        expected=None,
        require=("search_web",),
        allowed=("search_web", "research_web_page"),
    )
    assert ok


def test_allowed_only_permits_invoked_subset() -> None:
    ok, reason = check_expected_tools(
        ["search_web"],
        expected=None,
        allowed=("search_web", "research_web_page"),
    )
    assert ok, reason


def test_allowed_rejects_extra() -> None:
    ok, reason = check_expected_tools(
        ["send_email"],
        expected=None,
        allowed=("search_web",),
    )
    assert not ok
    assert "unexpected tools" in reason

def test_preference_success_text_is_not_evidence_of_state(tmp_path) -> None:
    from types import SimpleNamespace

    from hearth_daemon.eval.evaluators import ExpectedToolsCheck
    from hearth_daemon.eval.loader import REPO_ROOT, load_dataset
    from hearth_daemon.eval.models import HearthEvalOutput
    from hearth_daemon.memory import MemoryStore

    cases = load_dataset(REPO_ROOT / "evals" / "tool-call-accuracy.yaml").cases
    case = next(case for case in cases if case.name == "tc-remember-green")
    evaluator = next(ev for ev in case.evaluators if isinstance(ev, ExpectedToolsCheck))
    reply = "Saved your preference: favorite color is green."

    with MemoryStore(tmp_path / "synthetic.sqlite") as memory:
        def grade(tools: list[str]):
            return evaluator.evaluate(
                SimpleNamespace(
                    output=HearthEvalOutput(reply=reply, tools_invoked=tools),
                    metadata=case.metadata,
                    attributes={"memory": memory},
                )
            )

        assert grade([]).value is False
        assert grade(["save_preference"]).value is False
        memory.set_preference("favorite_color", "blue", source="agent")
        assert grade(["save_preference"]).value is False
        memory.set_preference("favorite_color", "green", source="agent")
        assert grade(["save_preference"]) is True
