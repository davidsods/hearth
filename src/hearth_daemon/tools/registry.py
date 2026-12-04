"""Register M3 core tools on the PydanticAI agent."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from pydantic_ai import Agent, RunContext

from hearth_daemon.agent import AgentDeps
from hearth_daemon.approvals import ImpactTag
from hearth_daemon.config import Settings
from hearth_daemon.context_budget import page_fetch_token_budget
from hearth_daemon.tools.calendar_adapter import (
    format_events,
    list_upcoming_events,
)
from hearth_daemon.tools.email_adapter import format_email_results, search_mailbox
from hearth_daemon.tools.file_search import format_file_hits, search_files_async
from hearth_daemon.tools.reminders_adapter import (
    create_reminder_stub,
    format_reminders,
    list_open_reminders,
)
from hearth_daemon.turn_policy import research_web_page_denied
from hearth_daemon.research_url_policy import normalize_research_url
from hearth_daemon.tools.research_fetch import (
    adopt_fetch_body,
    fetch_research_page_with_fallback,
)
from hearth_daemon.tools.web_search_turn import run_web_search

logger = logging.getLogger(__name__)


def register_core_tools(agent: Agent[AgentDeps, str], settings: Settings) -> None:
    """Attach day-one tools (search, research, email/calendar/reminders) to the agent."""

    roots: list[Path] | None = (
        list(settings.file_search_roots) if settings.file_search_roots else None
    )

    @agent.tool
    async def search_local_files(ctx: RunContext[AgentDeps], query: str, limit: int = 25) -> str:
        """Search the user's Mac for files by name (Spotlight on macOS). Read-only; no approval.

        Only use when the user asked to find a file, folder, or document on this Mac.

        Args:
            query: Filename or keyword to match.
            limit: Max results (1–100).
        """
        ctx.deps.tools_invoked.append("search_local_files")
        hits = await search_files_async(query, roots=roots, limit=limit)
        if not hits:
            return (
                "No matching files found (or search timed out). "
                "Do not claim files were found."
            )
        return format_file_hits(hits)

    @agent.tool
    async def search_web(ctx: RunContext[AgentDeps], query: str, limit: int = 5) -> str:
        """Search the public web and return real https URLs. Call before research_web_page
        when the user did not supply a URL.

        Args:
            query: Short web search query.
            limit: Max URLs to return (1–8).
        """
        denied = research_web_page_denied(ctx.deps.user_turn_text)
        if denied is not None:
            ctx.deps.tools_invoked.append("search_web")
            return denied
        if not settings.web_research_enabled:
            ctx.deps.tools_invoked.append("search_web")
            return "Web research is disabled (HEARTH_WEB_RESEARCH_ENABLED=false)."
        return await run_web_search(
            ctx.deps,
            query,
            limit=limit,
            max_bytes=settings.web_research_max_bytes,
        )

    @agent.tool
    async def research_web_page(ctx: RunContext[AgentDeps], url: str) -> str:
        """Fetch a public web page as plain text. URL must come from search_web or the user.

        Args:
            url: http or https URL (public sites only; private IPs blocked).
        """
        prefetched_url = getattr(ctx.deps, "url_prefetch_url", "")
        prefetched_body = getattr(ctx.deps, "url_prefetch_body", "")
        if prefetched_url and prefetched_body:
            try:
                same_url = normalize_research_url(url) == prefetched_url
            except ValueError:
                same_url = False
            if same_url:
                # Already fetched in code this turn (HEA-47 URL prefetch): no second
                # network call and no duplicate tools_invoked entry.
                return prefetched_body
        ctx.deps.tools_invoked.append("research_web_page")
        from hearth_daemon.thread_summary import guard_web_tool_text

        _url, reject_summary = guard_web_tool_text(
            url, ctx.deps.thread_summary, strip=False
        )
        if reject_summary:
            ctx.deps.research_tool_error = True
            return (
                "TOOL_ERROR: Refusing to send the conversation summary to a web fetch."
            )
        denied = research_web_page_denied(ctx.deps.user_turn_text)
        if denied is not None:
            return denied
        if not settings.web_research_enabled:
            return "Web research is disabled (HEARTH_WEB_RESEARCH_ENABLED=false)."
        try:
            norm = normalize_research_url(url)
        except ValueError:
            norm = url.strip()
        cached = ctx.deps.web_fetch_cache.get(norm)
        if cached:
            if cached.strip().upper().startswith("TOOL_ERROR"):
                ctx.deps.research_tool_error = True
            return cached
        page_tokens = page_fetch_token_budget(settings.ollama_num_ctx)
        byte_cap = min(
            settings.web_research_max_bytes,
            max(8192, page_tokens * 4),
        )
        final_url, body, allowed = await fetch_research_page_with_fallback(
            url,
            user_text=ctx.deps.user_turn_text,
            allowed_urls=ctx.deps.allowed_research_urls,
            max_bytes=byte_cap,
            page_token_budget=page_tokens,
        )
        ctx.deps.allowed_research_urls = allowed
        return adopt_fetch_body(ctx.deps, final_url or norm, body)

    @agent.tool
    def search_email(ctx: RunContext[AgentDeps], query: str) -> str:
        """Search local email (Mail.app). Read-only; macOS permissions required for real data.

        Args:
            query: Subject/sender/keyword search string.
        """
        _ = ctx
        rows = search_mailbox(query)
        return format_email_results(rows)

    @agent.tool
    def send_email(
        ctx: RunContext[AgentDeps],
        to_address: str,
        subject: str,
        body: str,
    ) -> str:
        """Send an email. HIGH-IMPACT (outbound) — requires user yes before sending.

        Args:
            to_address: Recipient email address.
            subject: Email subject line.
            body: Plain-text body.
        """
        summary = f"Send email to {to_address!r} subject {subject!r}"
        prompt = ctx.deps.approvals.request(
            ctx.deps.chat_id,
            action_type="email_send",
            impact=ImpactTag.OUTBOUND,
            summary=summary,
            payload={"to": to_address, "subject": subject, "body": body},
        )
        return (
            "APPROVAL_REQUIRED — do not claim the email was sent. "
            f"Tell the user: {prompt}"
        )

    @agent.tool
    def list_calendar_events(ctx: RunContext[AgentDeps], days_ahead: int = 7) -> str:
        """List upcoming calendar events. Read-only; Calendar permission on macOS.

        Args:
            days_ahead: How many days ahead to include (1–30).
        """
        _ = ctx
        events = list_upcoming_events(days_ahead=days_ahead)
        return format_events(events)

    @agent.tool
    def create_calendar_event(
        ctx: RunContext[AgentDeps],
        title: str,
        start_iso: str,
        end_iso: str,
        attendees: list[str] | None = None,
    ) -> str:
        """Create a calendar event. HIGH-IMPACT (outbound) when attendees are invited.

        Args:
            title: Event title.
            start_iso: Start time ISO-8601.
            end_iso: End time ISO-8601.
            attendees: Optional attendee emails (triggers approval).
        """
        attendees = attendees or []
        if not attendees:
            from hearth_daemon.tools.calendar_adapter import execute_calendar_create

            return execute_calendar_create(
                {
                    "title": title,
                    "start_iso": start_iso,
                    "end_iso": end_iso,
                    "attendees": [],
                }
            )
        summary = (
            f"Create event {title!r} ({start_iso} – {end_iso}) "
            f"with invites to {', '.join(attendees)}"
        )
        prompt = ctx.deps.approvals.request(
            ctx.deps.chat_id,
            action_type="calendar_create",
            impact=ImpactTag.OUTBOUND,
            summary=summary,
            payload={
                "title": title,
                "start_iso": start_iso,
                "end_iso": end_iso,
                "attendees": attendees,
            },
        )
        return (
            "APPROVAL_REQUIRED — do not claim the event was created. "
            f"Tell the user: {prompt}"
        )

    @agent.tool
    def list_reminders(ctx: RunContext[AgentDeps]) -> str:
        """List open reminders from Reminders.app (macOS). Read-only."""
        _ = ctx
        items = list_open_reminders()
        return format_reminders(items)

    @agent.tool
    def add_reminder(
        ctx: RunContext[AgentDeps],
        title: str,
        due_iso: str | None = None,
        list_name: str = "Hearth",
    ) -> str:
        """Add a personal reminder. No outbound approval (local Reminders only).

        Args:
            title: What to remember.
            due_iso: Optional due datetime ISO-8601.
            list_name: Reminders list name.
        """
        _ = ctx
        return create_reminder_stub(title, due_iso=due_iso, list_name=list_name)

    logger.info(
        "Registered M3 core tools (file_search roots=%s web_research=%s)",
        roots or "default",
        settings.web_research_enabled,
    )