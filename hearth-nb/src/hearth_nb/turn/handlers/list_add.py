"""Deterministic "add X to my Y list" turns (SUITEFIX pr238-lists, HEA-106).

Small local models skip the add_to_list call and then get the generic
"didn't update your list" guard reply. A plain single-clause add is safe to
run without the model: write the list, record the tool, reply with the items.
"""

from __future__ import annotations

import re

from hearth_nb.lists.deadlines import deadline_reply, mask_list_quotes, parse_request
from hearth_nb.lists.runtime import list_deadlines_enabled
from hearth_nb.reply_sanitize import fold_typographic_apostrophes, sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_SIMPLE_ADD = re.compile(
    r"^\s*(?:(?:please|pls)\s+)?add\s+(?P<items>[^.!?\n]{1,200}?)\s+"
    r"to\s+(?:my|the|our)\s+(?P<name>[A-Za-z][A-Za-z\-']{0,30}(?:\s+[A-Za-z\-']{1,30}){0,2}?)"
    r"(?:\s+list)?\s*[.!]?\s*$",
    re.IGNORECASE,
)
_BLOCKED = re.compile(
    r"\b(?:calendar|reminder|event|meeting|shortcut|preference|email|mail|spreadsheet|sheet|"
    r"don'?t|do\s+not|never|then|also)\b",
    re.IGNORECASE,
)


def parse_simple_list_add(text: str) -> tuple[str, list[str]] | None:
    """Return ``(list_name, items)`` for a bare add-to-list request, else ``None``."""
    from hearth_nb.tools.lists import _expand_item_phrase

    syntax = text
    deadlines = list_deadlines_enabled()
    if deadlines:
        syntax = fold_typographic_apostrophes(mask_list_quotes(text))
    if _BLOCKED.search(syntax):
        return None
    m = _SIMPLE_ADD.match(syntax)
    if m is None:
        return None
    start, end = m.span("items")
    items = _expand_item_phrase(text[start:end], syntax=m.group("items"))
    # Multiple apostrophes make separator boundaries ambiguous. Let the model
    # supply structured items instead of guessing which marks form a pair.
    if deadlines and len(items) > 1 and m.group("items").count("'") >= 2:
        return None
    name = m.group("name").strip()
    if not items or not name or re.search(r"\bto\b", m.group("items"), re.IGNORECASE):
        return None
    return name, items


class ListAddHandler:
    name = "list_add_early"

    def match(self, ctx: TurnContext) -> bool:
        from hearth_nb.lists.runtime import nb_lists_enabled
        from hearth_nb.photos.save import photo_save_request

        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        if not nb_lists_enabled() or photo_save_request(ctx.user_text):
            return False
        return parse_request(ctx.user_text) is not None or parse_simple_list_add(ctx.user_text) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        if request := parse_request(ctx.user_text):
            reply = redact_secrets(sanitize_assistant_reply(deadline_reply(ctx.chat_id, ctx.settings, *request)))
            return HandlerResult(reply=reply, reset_briefing=True, remember_history_plain=True)
        parsed = parse_simple_list_add(ctx.user_text)
        if parsed is None:
            return None
        list_name, items = parsed
        from hearth_nb.action_journal import record_list_add
        from hearth_nb.lists.runtime import get_lists_store

        n, label = get_lists_store().add_items(chat_id=ctx.chat_id, list_name=list_name, items=items)
        if n:
            record_list_add(
                chat_id=ctx.chat_id or "hearth-nb",
                list_name=list_name,
                items=items,
                source_message_id=ctx.source_message_id,
            )
        if ctx.tracing_hook is not None:
            ctx.tracing_hook.record_deterministic_tool("add_to_list")
        joined = ", ".join(items)
        if n:
            reply = f"Added {joined} to your {label} list."
        else:
            reply = f"{joined} already on your {label} list."
        return HandlerResult(reply=reply, reset_briefing=True, remember_history_plain=True)
