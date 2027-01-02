"""Sanitize, redact secrets, and verify action claims before a reply leaves the runner."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any, Sequence

from hearth_nb.action_verify import (
    MSG_REMINDER,
    ToolResultRecord,
    honest_executor_reply,
    verify_claimed_actions,
)
from hearth_nb.approval_outcome_reply import finalize_approval_outcome_reply_if_enabled
from hearth_nb.approval_prompt import merge_model_reply_with_approval_prompt
from hearth_nb.approval_provenance import is_genuine_approval_record
from hearth_nb.flags import flag_env_value
from hearth_nb.preference_turn import finalize_preference_turn_reply_if_enabled
from hearth_nb.reply_prompt_guard import (
    block_system_prompt_leak_reply,
    reply_looks_like_system_prompt_leak,
)
from hearth_nb.reply_sanitize import sanitize_assistant_reply, strip_raw_invocations
from hearth_nb.secret_redaction import redact_reply
from hearth_nb.shortcut_reply import (
    finalize_shortcut_turn_reply_if_enabled,
    hold_run_shortcut_confirm,
    restore_run_shortcut_confirm,
)
from hearth_nb.stub_capability_reply import finalize_stub_capability_turn_reply
from hearth_nb.exact_reply_turn import finalize_exact_reply_turn
from hearth_nb.web_citations import ensure_web_sources_cited
from hearth_nb.research_url_policy import urls_from_user_text
from hearth_nb.web_turn_context import (
    failed_user_url_keys,
    live_fetched_plaintext,
    research_approval_blocked_urls,
    succeeded_user_url_keys,
    web_turn_context_from_tool_results,
)
from hearth_nb.web_turn_reply import (
    _EMPTY_PAGE_REPLY,
    _PLAIN_FETCH_FAILURE,
    page_failure_reply,
    unopened_page_reply,
    could_not_load_url_notice,
    finalize_user_linked_url_failure,
    finalize_web_turn_reply_from_tools,
    grounded_fallback_from_page,
    reply_shares_fetched_page,
    sources_for_reply,
)

if TYPE_CHECKING:
    from hearth_nb.browser.evidence import PageObservation


def _approval_reply_when_leak_blocked(
    reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str | None:
    """Prefer gate copy over the leak safe-line when approval is still pending."""
    from hearth_nb.action_verify import _send_tool_records, msg_send_approval_pending

    if not reply_looks_like_system_prompt_leak(reply):
        return None

    pending = [
        rec for rec in _send_tool_records(tool_results) if is_genuine_approval_record(rec)
    ]
    if pending:
        rec = pending[-1]
        return msg_send_approval_pending(rec.name, rec.content)
    for rec in reversed(list(tool_results)):
        # HEA-382: only genuine gate records may replace the leak safe-line.
        if is_genuine_approval_record(rec):
            return msg_send_approval_pending(rec.name, rec.content)
    return None


def _append_failed_url_notices(text: str, failed: Sequence[str]) -> str:
    out = (text or "").strip()
    low = out.lower()
    for url in failed:
        notice = could_not_load_url_notice(url)
        if notice.lower() not in low:
            out = f"{out}\n\n{notice}".strip() if out else notice
            low = out.lower()
    return out


_SEGMENT_SPLIT = re.compile(r"(?<=[.!?])\s+|\n+")


def _ground_segments(reply: str, page_plain: str) -> str:
    parts = [s.strip() for s in _SEGMENT_SPLIT.split((reply or "").strip()) if s.strip()]
    kept = [segment for segment in parts if reply_shares_fetched_page(segment, page_plain)]
    return " ".join(kept) if kept else ""


def _finalize_baseline_dead_url_honest(
    user_text: str,
    reply: str,
    tool_results: Sequence[ToolResultRecord],
) -> str:
    if not urls_from_user_text(user_text):
        return reply
    ctx = web_turn_context_from_tool_results(tool_results, user_text=user_text)
    if not {"research_web_page", "browser_open"} & set(ctx.tools_invoked):
        return reply

    blocked = research_approval_blocked_urls(tool_results)
    failed = failed_user_url_keys(user_text, tool_results)
    failed_actionable = [u for u in failed if u not in blocked]
    succeeded = succeeded_user_url_keys(user_text, tool_results)
    if not failed_actionable:
        return reply

    if succeeded:
        live_plain = live_fetched_plaintext(user_text, tool_results)
        text = _ground_segments(reply or "", live_plain) if live_plain else (reply or "")
        if not text.strip() and live_plain:
            text = grounded_fallback_from_page(live_plain)
        return text

    if ctx.research_failure == "empty":
        return _EMPTY_PAGE_REPLY
    return _PLAIN_FETCH_FAILURE


def _finalize_raw_invocations(
    user_text: str, reply: str, tool_results: Sequence[ToolResultRecord]
) -> str:
    text = strip_raw_invocations(reply)
    if text == reply or any(is_genuine_approval_record(rec) for rec in tool_results):
        return text

    from hearth_nb.reminders.routing import (
        reminder_tool_allowlist,
        user_message_asks_about_reminders,
        user_message_requests_reminder_action,
    )

    if (
        user_message_requests_reminder_action(user_text)
        and not user_message_asks_about_reminders(user_text)
        and "add_reminder" in reminder_tool_allowlist(user_text)
    ):
        for rec in reversed(tool_results):
            if rec.name == "add_reminder" and rec.status == "ok":
                return text or strip_raw_invocations(rec.content)
        return MSG_REMINDER

    from hearth_nb.documents.prompt import user_message_requests_non_document_action

    if not any(rec.status == "ok" for rec in tool_results):
        if not text or user_message_requests_non_document_action(user_text):
            return "I didn't complete the requested action."
    return text or "I couldn't summarize the result."


def finalize_turn_reply(
    user_text: str,
    reply: str,
    *,
    tool_results: Sequence[ToolResultRecord],
    page_observations: Sequence[PageObservation] = (),
    memory: Any | None = None,
    pattern_saved: tuple[str, str] | None = None,
    system_prompt: str | None = None,
) -> str:
    if flag_env_value("HEARTH_NB_HIDE_RAW_TOOL_CALLS_ENABLED"):
        reply = _finalize_raw_invocations(user_text, reply or "", tool_results)
    text = finalize_stub_capability_turn_reply(
        user_text, reply or "", tool_results=tool_results
    )
    text = sanitize_assistant_reply(text)
    text = redact_reply(text)
    text = honest_executor_reply(text)
    text = finalize_preference_turn_reply_if_enabled(
        user_text,
        text,
        tool_results=tool_results,
        pattern_saved=pattern_saved,
    )
    web_ctx = web_turn_context_from_tool_results(tool_results, user_text=user_text)
    failed_urls = failed_user_url_keys(user_text, tool_results)
    succeeded_urls = succeeded_user_url_keys(user_text, tool_results)
    blocked_urls = research_approval_blocked_urls(tool_results)
    failed_for_notice = [u for u in failed_urls if u not in blocked_urls]
    text = _finalize_baseline_dead_url_honest(user_text, text, tool_results)
    text = finalize_web_turn_reply_from_tools(user_text, text, tool_results)
    if web_ctx.user_fetch_failed_urls and succeeded_urls:
        text = finalize_user_linked_url_failure(
            user_text,
            text,
            user_fetch_failed_urls=web_ctx.user_fetch_failed_urls,
            research_fetched_plaintext=web_ctx.research_fetched_plaintext,
        )
    if (
        failed_for_notice
        and succeeded_urls
        and "research_web_page" in web_ctx.tools_invoked
    ):
        text = _append_failed_url_notices(text, failed_for_notice)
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
        page_observations=page_observations,
        memory=memory,
        pattern_saved=pattern_saved,
    )
    text = page_failure_reply(text, page_observations)
    text = unopened_page_reply(user_text, text, tool_results, page_observations)
    text = finalize_approval_outcome_reply_if_enabled(text, tool_results)
    text = merge_model_reply_with_approval_prompt(text, tool_results)
    approval_over_leak = _approval_reply_when_leak_blocked(text, tool_results)
    if approval_over_leak is not None:
        text = approval_over_leak
    else:
        text = block_system_prompt_leak_reply(text, system_prompt=system_prompt)
    text = finalize_shortcut_turn_reply_if_enabled(
        user_text, text, tool_results=tool_results
    )
    text = finalize_exact_reply_turn(user_text, text)
    text, held_confirm = hold_run_shortcut_confirm(text, tool_results)
    text = redact_reply(text)
    return restore_run_shortcut_confirm(text, held_confirm)
