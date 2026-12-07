"""Eval substring rules for web behavior checks."""

import pytest

from hearth_daemon.eval.checks import (
    BehaviorCheckConfig,
    check_behavior,
    check_no_tool_syntax,
    reply_mentions_required_substring,
)


@pytest.mark.parametrize("marker", ["", "【source】", "【3†L10-L12】"])
def test_visible_sources_eval_rejects_stray_citation_markers(marker: str) -> None:
    ok, reason = check_behavior(
        BehaviorCheckConfig(rule="visible_sources", require_substrings=("Paris",)),
        f"Paris is the capital of France.{marker}\n\nSources:\n- Fixture (https://example.com)",
        model_name="gpt-oss:20b",
        tool_names_used=["research_web_page"],
    )
    assert ok == (not marker), reason
    if marker:
        assert "citation marker" in reason


def test_eval_reply_syntax_check_scopes_citation_markers_to_web_tools() -> None:
    reply = "Here is the answer. 【source】"
    assert check_no_tool_syntax(reply)[0]
    assert not check_no_tool_syntax(reply, tool_names_used=["search_web"])[0]


def test_python_token_accepts_python_org_url() -> None:
    assert reply_mentions_required_substring(
        "See https://www.python.org/ for the official site.", "python"
    )


def test_python_token_accepts_capitalized_word() -> None:
    assert reply_mentions_required_substring(
        "The official site is the Python home page.", "python"
    )


def test_python_token_rejects_unrelated_reply() -> None:
    assert not reply_mentions_required_substring("Try the Rust language site.", "python")