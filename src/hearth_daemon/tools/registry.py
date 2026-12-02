"""Register M3 core tools on the PydanticAI agent."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from pydantic_ai import Agent, RunContext

from hearth_daemon.agent import AgentDeps
from hearth_daemon.approvals import ImpactTag
from hearth_daemon.config import Settings
from hearth_daemon.tools.calendar_adapter import (
    format_events,
    list_upcoming_events,
)
from hearth_daemon.tools.email_adapter import format_email_results, search_mailbox
from hearth_daemon.tools.file_search import format_file_hits, search_files
from hearth_daemon.tools.reminders_adapter import (
    create_reminder_stub,
    format_reminders,
    list_open_reminders,
)
from hearth_daemon.turn_policy import research_web_page_denied
from hearth_daemon.tools.web_research import WebResearchError, fetch_page_text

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
        hits = await asyncio.to_thread(search_files, query, roots=roots, limit=limit)
        return format_file_hits(hits)

    @agent.tool
    async def research_web_page(ctx: RunContext[AgentDeps], url: str) -> str:
        """Fetch a public web page as plain text. REQUIRED when the user asked to look something
        up on the web — call this with a relevant public https URL instead of refusing.

        Network fetch leaves the Mac for HTTP only; model inference stays local.

        Args:
            url: http or https URL (public sites only; private IPs blocked).
        """
        ctx.deps.tools_invoked.append("research_web_page")
        denied = research_web_page_denied(ctx.deps.user_turn_text)
        if denied is not None:
            return denied
        if not settings.web_research_enabled:
            return "Web research is disabled (HEARTH_WEB_RESEARCH_ENABLED=false)."
        try:
            text = await fetch_page_text(
                url,
                max_bytes=settings.web_research_max_bytes,
            )
        except WebResearchError as exc:
            return f"Web research blocked: {exc}"
        except Exception as exc:
            logger.warning("Web research failed url=%s err=%s", url, exc)
            return f"Could not fetch page: {exc}"
        return f"Content from {url}:\n\n{text}"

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