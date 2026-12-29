"""Unattended-run guard for scheduled tasks (HEA-336 slice 3a).

Two invariants, both fail closed:

1. Only an explicit allowlist of read-only tools is registered for a scheduled run,
   and only the agent loop runs (no early handlers that can write directly).
2. Every approval a scheduled run creates goes through :class:`ScheduledRunGate`:
   at most one per run, never replacing a confirm that is already pending, and a
   scheduled run can never answer (auto-approve) an approval.
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Any

from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry

from hearth_nb.approvals import NO_PATTERNS, YES_PATTERNS, ImpactTag
from hearth_nb.tools.tool_impact import TOOL_IMPACT_BY_NAME

# Hand-listed on purpose. Several writes (add_note, add_reminder, save_preference, ...) carry no
# approval tag, so this must never be derived from TOOL_IMPACT.
READ_ONLY_TOOLS: frozenset[str] = frozenset({
    "list_calendar_events", "mail_list_recent", "mail_read", "mail_search", "search_email",
    "gmail_read_recent", "search_web", "research_web_page", "list_reminders", "list_notes",
    "search_notes", "read_list", "find_contact", "travel_time", "search_nearby",
    "everyday_compute", "query_spreadsheet", "list_preferences", "list_shortcuts",
})
# A write the model may attempt; it becomes one pending approval and never executes unattended.
HOLDABLE_WRITE_TOOLS: frozenset[str] = frozenset({
    "send_outbound_message", "send_email", "create_event", "update_event",
})

_ACTIVE: ContextVar[bool] = ContextVar("hearth_nb_scheduled_run_active", default=False)
_BUTTON_REPLY = re.compile(r"^\s*(?:yes|no)\s*:", re.IGNORECASE)
_PAGE_URL = re.compile(r"""https?://[^\s<>"'“”‘’`]+(?<![.!?,;:)\]}])""", re.IGNORECASE)
_POLITE_COMMAND = r"(?:(?:can|could|would|will)\s+you\s+)?(?:please\s+)?"
_PAGE_EDIT_COMMAND = re.compile(
    rf"(?:^|[.!?,;\n]|\b(?:and|then)\s+)\s*{_POLITE_COMMAND}"
    r"(?:(?:and|then|please|now|next|finally)[,:]?\s+)*"
    r"(?:use (?:the|your) (?:web )?browser to\s+)?"
    r"(?P<tool>browser_)?(?:click(?!\s+(?:through|rates?)\b)|fill(?!\s+(?:me|us)\s+in\b))\b(?!-)",
    re.IGNORECASE,
)
_OPEN_PAGE_COMMAND = re.compile(
    rf"^\s*{_POLITE_COMMAND}(?:open|visit|load|go to|navigate to|pull up)\s+", re.IGNORECASE,
)
_PAGE_EDIT_TARGET = re.compile(
    r"\s+(?:(?:on|in|out)\s+)?(?:#[a-z]|(?:the|a|this|that)\s+"
    r"(?:button|checkbox|link|form|field|text box)\b)",
    re.IGNORECASE,
)
_PAGE_EDIT_AT_URL = re.compile(r"[^.!?;\n\0]*\s+(?:at|on|in)\s+\0", re.IGNORECASE)
_SCHEDULED_CLICK_FILL_REFUSAL = (
    "I can't click or fill in pages while you're away. Ask me in chat when you're back."
)


@contextmanager
def scheduled_run() -> Iterator[None]:
    token = _ACTIVE.set(True)
    try:
        yield
    finally:
        _ACTIVE.reset(token)


def scheduled_run_active() -> bool:
    return _ACTIVE.get()


def _scheduled_browser_click_fill_refusal(request_text: str) -> str | None:
    """Plain refusal for saved page click/fill commands (HEA-610)."""
    from hearth_nb.browser.scope import page_actions_requested
    from hearth_nb.flags import nb_scheduled_browser_plain_refusal_enabled
    from hearth_nb.reply_sanitize import fold_typographic_quotes
    from hearth_nb.turn_policy import (
        _mask_lookup_quotes,
        user_message_contains_https_url,
        user_message_wants_browser_read_turn,
    )

    if not nb_scheduled_browser_plain_refusal_enabled():
        return None
    # Quoted search text and labels are data, so their verbs cannot request an action.
    unquoted = _mask_lookup_quotes(fold_typographic_quotes(request_text))
    if page_actions_requested(unquoted) & {"click", "fill"}:
        return _SCHEDULED_CLICK_FILL_REFUSAL
    # The interactive action check needs browser actions enabled. Scheduled runs
    # block those tools regardless, so also recognize explicit page edits here.
    # Mask URL contents while preserving surrounding punctuation and match offsets.
    masked = _PAGE_URL.sub(lambda url: "\0" * len(url[0]), unquoted)
    for command in _PAGE_EDIT_COMMAND.finditer(masked):
        command_start = command.start()
        if (
            command["tool"]
            or _PAGE_EDIT_TARGET.match(masked, command.end())
            or _PAGE_EDIT_AT_URL.match(masked, command.end())
            or user_message_wants_browser_read_turn(unquoted)
            or (
                _OPEN_PAGE_COMMAND.match(unquoted[:command_start])
                and user_message_contains_https_url(request_text[:command_start])
            )
        ):
            return _SCHEDULED_CLICK_FILL_REFUSAL
    return None


def preflight_refusal(request_text: str) -> str | None:
    """Reasons a saved request must not run unattended, else None."""
    from hearth_nb.tools.apple_notes import apple_notes_request
    from hearth_nb.tools.apple_notes_write import notes_write_request
    from hearth_nb.undo_turn import user_message_requests_undo

    text = request_text or ""
    if (browser_refusal := _scheduled_browser_click_fill_refusal(text)) is not None:
        return browser_refusal
    if YES_PATTERNS.match(text) or NO_PATTERNS.match(text) or _BUTTON_REPLY.match(text):
        return "That saved request reads like an approval reply, so I did not run it."
    if user_message_requests_undo(text):
        return "That saved request would undo an action, so I did not run it."
    if apple_notes_request(text) is not None or notes_write_request(text) is not None:
        return "That saved request would change Apple Notes, so I did not run it."
    return None


class ScheduledRunGate:
    """Wraps the real gate for one scheduled run; see the module docstring."""

    def __init__(self, real: Any) -> None:
        self._real = real
        self.held_prompt: str | None = None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)

    # The turn pipeline must not see or answer pending approvals during a scheduled run.
    def has_pending(self, chat_id: str) -> bool:
        return False

    def get_pending(self, chat_id: str) -> None:
        return None

    def handle_user_reply(self, *_a: Any, **_k: Any) -> None:
        return None

    def execute_approved(self, *_a: Any, **_k: Any) -> str:
        raise RuntimeError("a scheduled run can never execute an approved action")

    def execute_approved_row(self, *_a: Any, **_k: Any) -> str:
        raise RuntimeError("a scheduled run can never execute an approved action")

    def request(
        self, chat_id: str, *, action_type: str, impact: ImpactTag, summary: str,
        payload: dict[str, Any] | None = None, user_id: str | None = None, private_plan: Any = None,
    ) -> str:
        if self.held_prompt is not None:
            return "I did not do this: another change from this scheduled run is already waiting for approval."
        if self._real.has_pending(chat_id):
            return "I did not do this: you already have an approval waiting, and I did not replace it."
        prompt = self._real.request(
            chat_id, action_type=action_type, impact=impact, summary=summary,
            payload=payload, user_id=user_id, private_plan=private_plan,
        )
        self.held_prompt = prompt
        return prompt


def build_scheduled_registry(pool: Iterable[Tool], gate: ScheduledRunGate, chat_id: str) -> ToolRegistry:
    """Registry of allowlisted reads plus holdable writes; everything else is dropped."""
    from hearth_nb.tools.registry import assert_registry_wrapped, wrap_tool

    registry = ToolRegistry()
    for tool in pool:
        if tool.name.startswith("browser_"):
            continue  # Browser reads and actions require an interactive turn.
        if tool.name in READ_ONLY_TOOLS and tool.name not in TOOL_IMPACT_BY_NAME:
            registry.register(wrap_tool(tool, gate=gate, chat_id=chat_id))
        elif tool.name in HOLDABLE_WRITE_TOOLS and tool.name in TOOL_IMPACT_BY_NAME:
            registry.register(wrap_tool(tool, gate=gate, chat_id=chat_id))
    assert_registry_wrapped(registry)
    return registry
