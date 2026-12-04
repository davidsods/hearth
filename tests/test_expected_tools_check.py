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