"""Sanitize, redact secrets, and verify action claims before a reply leaves the runner."""

from __future__ import annotations

from typing import Any, Sequence

from hearth_nb.action_verify import (
    ToolResultRecord,
    honest_executor_reply,
    verify_claimed_actions,
)
from hearth_nb.preference_turn import finalize_preference_turn_reply_if_enabled
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply
from hearth_nb.exact_reply_turn import finalize_exact_reply_turn
from hearth_nb.web_citations import ensure_web_sources_cited
from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.web_turn_context import (
    user_urls_lack_successful_fetch,
    web_turn_context_from_tool_results,
)
from hearth_nb.web_turn_reply import (
    _EMPTY_PAGE_REPLY,
    _reply_is_honest_failure,
    finalize_web_turn_reply,
    finalize_web_turn_reply_from_tools,
)


def _finalize_baseline_dead_url_honest(
    user_text: str,
    reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    """Replace invented dead-URL summaries; skip when a later fetch/search succeeded (HEA-201)."""
    if not urls_from_user_text(user_text):
        return reply
    ctx = web_turn_context_from_tool_results(tool_results)
    if ctx.research_fetched_plaintext.strip():
        return reply
    if not user_urls_lack_successful_fetch(user_text, tool_results):
        return reply
    if "research_web_page" not in ctx.tools_invoked:
        return reply
    if _reply_is_honest_failure(reply):
        return reply
    if ctx.research_failure == "empty":
        return _EMPTY_PAGE_REPLY
    return finalize_web_turn_reply(
        user_text,
        reply,
        tools_invoked=ctx.tools_invoked,
        research_tool_error=True,
        research_fetched_plaintext=ctx.research_fetched_plaintext,
        web_search_grounding_failed=ctx.web_search_grounding_failed,
        research_failure=ctx.research_failure,
    )


def finalize_turn_reply(
    user_text: str,
    reply: str,
    *,
    tool_results: Sequence[ToolResultRecord],
    memory: Any | None = None,
    pattern_saved: tuple[str, str] | None = None,
) -> str:
    text = finalize_stub_capability_turn_reply(
        user_text, reply or "", tool_results=tool_results
    )
    text = sanitize_assistant_reply(text)
    text = redact_secrets(text)
    text = honest_executor_reply(text)
    text = finalize_preference_turn_reply_if_enabled(
        user_text,
        text,
        tool_results=tool_results,
        pattern_saved=pattern_saved,
    )
    web_ctx = web_turn_context_from_tool_results(tool_results)
    text = _finalize_baseline_dead_url_honest(user_text, text, tool_results)
    # Baseline injection defense (HEA-200): always ground web replies from tool text.
    text = finalize_web_turn_reply_from_tools(user_text, text, tool_results)
    text = redact_secrets(text)
    text = ensure_web_sources_cited(
        text,
        sources=list(web_ctx.source_urls),
        titles=web_ctx.source_titles,
        research_tool_error=web_ctx.research_tool_error,
        page_truncated=web_ctx.page_truncated,
    )
    text = verify_claimed_actions(
        user_text,
        text,
        tool_results=tool_results,
        memory=memory,
        pattern_saved=pattern_saved,
    )
    text = finalize_exact_reply_turn(user_text, text)
    return redact_secrets(text)