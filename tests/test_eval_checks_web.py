"""Eval substring rules for web behavior checks."""

from hearth_daemon.eval.checks import reply_mentions_required_substring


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