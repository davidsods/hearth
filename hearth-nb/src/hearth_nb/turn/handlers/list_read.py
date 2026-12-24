"""Deterministic reads for simple named-list questions (HEA-220)."""

from __future__ import annotations

import contextvars
import re

from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

# Set once per turn by prepare_turn_context: True when a document view or file
# context is attached, so the read-claim backstop leaves document lists alone.
_TURN_DOC_OR_FILE: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "nb_list_read_turn_doc_or_file", default=False
)
_OTHER_DOMAIN = re.compile(
    r"\b(?:calendar|calendars|inbox|e-?mail|mail|reminders?|events?|meetings?|files?|"
    r"documents?|doc|notes?|photos?|shortcuts?|spreadsheets?|weather|schedule)\b",
    re.IGNORECASE,
)


def set_turn_document_or_file_context(present: bool) -> None:
    _TURN_DOC_OR_FILE.set(bool(present))


def turn_has_document_or_file_context() -> bool:
    return _TURN_DOC_OR_FILE.get()


def mentions_other_domain(text: str) -> bool:
    return _OTHER_DOMAIN.search(text or "") is not None

_SIMPLE_READ = re.compile(
    r"^\s*(?:what(?:'s|s|\s+is)\s+(?:on|in)\s+(?:my|the|our)\s+"
    r"(?P<asked>[A-Za-z][A-Za-z\-']{0,30}(?:\s+[A-Za-z\-']{1,30}){0,2}?)\s+list|"
    r"show(?:\s+me)?\s+(?:my|the|our)\s+"
    r"(?P<shown>[A-Za-z][A-Za-z\-']{0,30}(?:\s+[A-Za-z\-']{1,30}){0,2}?)\s+list)"
    r"\s*[?!.,]*\s*$",
    re.IGNORECASE,
)
_READ_IN_TEXT = re.compile(
    r"\b(?:what(?:'s|s|\s+is)\s+(?:on|in)|show(?:\s+me)?)\s+"
    r"(?:my|the|our)\s+(?P<name>[A-Za-z][A-Za-z\-']{0,30}"
    r"(?:\s+[A-Za-z\-']{1,30}){0,2}?)\s+list\b",
    re.IGNORECASE,
)
_BLOCKED = re.compile(r"\b(?:and|then|calendar|reminder|event|meeting)\b", re.IGNORECASE)


def parse_simple_list_read(text: str) -> str | None:
    """Return a list name for a single-clause read request, else ``None``."""
    if _BLOCKED.search(text):
        return None
    match = _SIMPLE_READ.match(text)
    if match is None:
        return None
    return (match.group("asked") or match.group("shown") or "").strip() or None


def list_name_from_read_request(text: str) -> str | None:
    """Extract a named-list object from a broader read request for the verifier."""
    match = _READ_IN_TEXT.search(text or "")
    return match.group("name").strip() if match is not None else None


def read_list_reply(*, chat_id: str, list_name: str) -> str:
    """Read one list and render the user-facing response used by both safeguards."""
    from hearth_nb.documents.sanitize import sanitize_document_text
    from hearth_nb.lists.runtime import get_lists_store

    items, label = get_lists_store().items_for_list(chat_id=chat_id, list_name=list_name, show_details=True)
    safe_label = sanitize_document_text(label) or "named"
    safe_items = [c for c in (sanitize_document_text(i) for i in items) if c]
    if not safe_items:
        return f"Your {safe_label} list is empty."
    return f"Your {safe_label} list has:\n" + "\n".join(f"- {item}" for item in safe_items)


class ListReadHandler:
    name = "list_read_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.lists.runtime import list_tool_allowlist, nb_lists_enabled

        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return (
            nb_lists_enabled()
            and list_tool_allowlist(ctx.user_text) == {"read_list"}
            and parse_simple_list_read(ctx.user_text) is not None
        )

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        list_name = parse_simple_list_read(ctx.user_text)
        if list_name is None:
            return None
        reply = read_list_reply(chat_id=ctx.chat_id, list_name=list_name)
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("read_list", result=reply)
        # Finalize so the reply goes through sanitize_assistant_reply/redact_secrets.
        return HandlerResult(reply=reply, run_finalize_reply=True)
