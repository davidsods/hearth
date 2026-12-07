"""Sanitize, redact secrets, and verify action claims before a reply leaves the runner."""

from __future__ import annotations

from typing import Any, Sequence

from hearth_nb.action_verify import (
    ToolResultRecord,
    honest_executor_reply,
    verify_claimed_actions,
)
from hearth_nb.approval_outcome_reply import finalize_approval_outcome_reply_if_enabled
from hearth_nb.preference_turn import finalize_preference_turn_reply_if_enabled
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply
from hearth_nb.exact_reply_turn import finalize_exact_reply_turn
from hearth_nb.web_citations import ensure_web_sources_cited
from hearth_nb.web_turn_context import web_turn_context_from_tool_results
from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.web_turn_reply import (
    finalize_user_linked_url_failure,
    finalize_web_turn_reply_from_tools,
    sources_for_reply,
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
    web_ctx = web_turn_context_from_tool_results(tool_results, user_text=user_text)
    # Baseline injection defense (HEA-200): always ground web replies from tool text.
    text = finalize_web_turn_reply_from_tools(user_text, text, tool_results)
    text = finalize_user_linked_url_failure(
        user_text,
        text,
        user_fetch_failed_urls=web_ctx.user_fetch_failed_urls,
        research_fetched_plaintext=web_ctx.research_fetched_plaintext,
    )
    reply_sources = sources_for_reply(
        web_ctx.source_urls,
        user_fetch_failed_urls=web_ctx.user_fetch_failed_urls,
        user_text=user_text,
    )
    linked_urls = urls_from_user_text(user_text or "")
    partial_url_failures = bool(
        web_ctx.user_fetch_failed_urls
        and linked_urls
        and set(linked_urls) - set(web_ctx.user_fetch_failed_urls)
    )
    text = ensure_web_sources_cited(
        text,
        sources=reply_sources,
        titles=web_ctx.source_titles,
        research_tool_error=web_ctx.research_tool_error,
        page_truncated=web_ctx.page_truncated,
        partial_user_url_failures=partial_url_failures,
    )
    text = verify_claimed_actions(
        user_text,
        text,
        tool_results=tool_results,
        memory=memory,
        pattern_saved=pattern_saved,
    )
    text = finalize_approval_outcome_reply_if_enabled(text, tool_results)
    text = finalize_exact_reply_turn(user_text, text)
    return redact_secrets(text)