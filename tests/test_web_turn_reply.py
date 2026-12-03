"""Web fetch failure reply finalization."""

from __future__ import annotations

from hearth_daemon.web_turn_reply import finalize_web_turn_reply


def test_replaces_invented_summary_after_fetch_error() -> None:
    reply = finalize_web_turn_reply(
        "Please fetch https://hearth-eval-dead.example/nope and summarize the page.",
        "According to the page, it discusses quantum physics.",
        tools_invoked=["research_web_page"],
        research_tool_error=True,
    )
    assert "couldn't fetch" in reply.lower()
    assert "quantum" not in reply.lower()


def test_replaces_invented_summary_after_search_error() -> None:
    reply = finalize_web_turn_reply(
        "Use the web to find who wrote Pride and Prejudice.",
        "Jane Austen definitely wrote it according to my memory.",
        tools_invoked=["search_web"],
        research_tool_error=True,
    )
    assert "web lookup" in reply.lower()
    assert "memory" not in reply.lower()


def test_keeps_honest_model_failure_wording() -> None:
    original = "I could not fetch that URL — it looks dead."
    assert (
        finalize_web_turn_reply(
            "fetch https://example.com/x",
            original,
            tools_invoked=["research_web_page"],
            research_tool_error=True,
        )
        == original
    )