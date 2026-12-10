"""Deterministic reads for simple named-list questions (HEA-220)."""

from __future__ import annotations

import re

from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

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
    from hearth_nb.lists.runtime import get_lists_store

    items, label = get_lists_store().items_for_list(chat_id=chat_id, list_name=list_name)
    if not items:
        return f"Your {label} list is empty."
    return f"Your {label} list has:\n" + "\n".join(f"- {item}" for item in items)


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
        return HandlerResult(reply=reply, remember_history_plain=True)
