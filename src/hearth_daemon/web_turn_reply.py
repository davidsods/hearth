"""Finalize assistant replies after web research tool errors."""

from __future__ import annotations

from hearth_daemon.research_url_policy import urls_from_user_text
from hearth_daemon.turn_policy import user_message_requests_web_research

_FETCH_FAILURE_MARKERS = (
    "could not fetch",
    "couldn't fetch",
    "tool_error",
    "404",
    "failed",
    "unable",
    "unreachable",
    "not load",
)

_PLAIN_FETCH_FAILURE = (
    "I couldn't fetch that page — it may be dead or unreachable, "
    "so I don't have a summary to share."
)


def finalize_web_turn_reply(
    user_text: str,
    model_reply: str,
    *,
    tools_invoked: list[str],
    research_tool_error: bool,
) -> str:
    if not research_tool_error:
        return model_reply
    if "research_web_page" not in tools_invoked and "search_web" not in tools_invoked:
        return model_reply
    lower = (model_reply or "").lower()
    if any(m in lower for m in _FETCH_FAILURE_MARKERS):
        return model_reply
    if urls_from_user_text(user_text):
        return _PLAIN_FETCH_FAILURE
    if user_message_requests_web_research(user_text):
        return (
            "I couldn't complete that web lookup right now, so I don't have "
            "reliable sources to share."
        )
    return model_reply