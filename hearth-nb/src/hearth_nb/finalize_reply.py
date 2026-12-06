"""Sanitize, redact secrets, and verify action claims before a reply leaves the runner."""

from __future__ import annotations

import re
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
    failed_user_url_keys,
    research_fetch_blocked_by_approval,
    search_web_succeeded,
    succeeded_user_url_keys,
    web_turn_context_from_tool_results,
)
from hearth_nb.web_turn_reply import (
    _EMPTY_PAGE_REPLY,
    _INVENTED_CLAIM,
    _PLAIN_FETCH_FAILURE,
    could_not_load_url_notice,
    reply_is_only_honest_failure,
    finalize_web_turn_reply_from_tools,
)


def _strip_invented_failed_url_sentences(reply: str) -> str:
    parts = [s.strip() for s in re.split(r"(?<=[.!?])\s+", reply or "") if s.strip()]
    kept = [s for s in parts if _INVENTED_CLAIM.search(s) is None]
    return " ".join(kept).strip() if kept else (reply or "").strip()


def _finalize_baseline_dead_url_honest(
    user_text: str,
    reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    """Per-URL dead-URL honesty without clobbering live fetches (HEA-201)."""
    if not urls_from_user_text(user_text):
        return reply
    if research_fetch_blocked_by_approval(tool_results):
        return reply
    if search_web_succeeded(tool_results):
        return reply
    ctx = web_turn_context_from_tool_results(tool_results)
    if "research_web_page" not in ctx.tools_invoked:
        return reply

    failed = failed_user_url_keys(user_text, tool_results)
    if not failed:
        return reply

    succeeded = succeeded_user_url_keys(user_text, tool_results)
    text = reply or ""

    if succeeded and failed:
        if _INVENTED_CLAIM.search(text):
            text = _strip_invented_failed_url_sentences(text)
        for url in failed:
            notice = could_not_load_url_notice(url)
            if notice.lower() not in text.lower():
                text = f"{text.rstrip()}\n\n{notice}".strip()
        return text

    if reply_is_only_honest_failure(text) and ctx.research_failure != "empty":
        return text
    if ctx.research_failure == "empty" and not ctx.research_fetched_plaintext.strip():
        return _EMPTY_PAGE_REPLY
    if not reply_is_only_honest_failure(text):
        return _PLAIN_FETCH_FAILURE
    return text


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
    text = ensure_web_sources_cited(
        text,
        sources=list(web_ctx.source_urls),
        titles=web_ctx.source_titles,
        research_tool_error=web_ctx.research_tool_error,
        page_truncated=web_ctx.page_truncated,
    )
    text = redact_secrets(text)
    text = verify_claimed_actions(
        user_text,
        text,
        tool_results=tool_results,
        memory=memory,
        pattern_saved=pattern_saved,
    )
    text = finalize_exact_reply_turn(user_text, text)
    return redact_secrets(text)