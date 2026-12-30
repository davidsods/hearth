"""Deterministic reminder create, list, and cancel requests (HEA-179)."""

from __future__ import annotations

import asyncio
import re
from datetime import datetime
from zoneinfo import ZoneInfo

from hearth_nb import follow_through
from hearth_nb.document_memory import hearth_db_store
from hearth_nb.reminders import pending
from hearth_nb.reminders.preferences import (
    reminder_preference_resolution_enabled,
    resolve_reminder_title,
)
from hearth_nb.reminders.when import as_remind_me, split_request, split_series
from hearth_nb.turn.context import TurnContext
from hearth_nb.turn.protocol import HandlerResult

_BLOCKED = re.compile(
    r"\b(?:and\s+then|and\s+also|then\s+also|also\s+then|calendar|inbox|e-?mail|mail|spreadsheet|"
    r"shortcut|document|file|notes?|search\s+the\s+web|send\s+(?:a\s+)?message)\b",
    re.IGNORECASE,
)
# A second action besides the reminder, or a file that the chat may have to name.
# Other words are just part of the task ("email Priya").
_COMPOUND = re.compile(
    r"\b(?:and\s+then|and\s+also|then\s+also|also\s+then|search\s+the\s+web|document|file|spreadsheet)\b", re.IGNORECASE
)
_LIST_ONLY = re.compile(
    r"^\s*(?:what\s+reminders\s+do\s+i\s+have|"
    r"what(?:'s|s|\s+are)\s+(?:on\s+)?my\s+reminders|"
    r"(?:please\s+)?(?:list|show)(?:\s+me)?\s+(?:my\s+)?reminders)\b.*$",
    re.IGNORECASE,
)
_CANCEL = re.compile(
    r"^\s*(?:please\s+)?cancel(?:\s+my)?(?:\s+the)?\s+"
    r"(?:(?:reminder|reminders)\s+(?:about|for|to)\s+)?(?:the\s+)?(?P<match>.+?)"
    r"(?:\s+reminder)?\s*[.!?]*\s*$",
    re.IGNORECASE,
)


def parse_create_reminder(text: str) -> str | None:
    """Return reminder title for a single-clause create request, else ``None``."""
    parsed = _parse_create_reminder_titles(text)
    return parsed[0] if parsed is not None else None


def _parse_create_reminder_titles(text: str) -> tuple[str, str] | None:
    """Return the title and the task phrase used for preference matching."""
    if _COMPOUND.search(text or ""):
        return None
    request = split_request(text)
    if request is None or len(request[0]) > 200:
        return None
    reference = request[0]
    return re.sub(r"(?i)^the\s+", "", reference), reference


_CREATE_NO_TIME = re.compile(
    r"^\s*remind\s+me\s+(?P<how>to|about)\s+(?P<task>.+?)(?:,?\s+(?:please|thanks|thank\s+you))?\s*[.!?]*\s*$",
    re.IGNORECASE,
)


def _parse_series(text: str) -> tuple[str, str, datetime] | None:
    from hearth_nb.reminders.runtime import default_user_timezone

    if _COMPOUND.search(text or ""):
        return None
    series = split_series(text, datetime.now(ZoneInfo(default_user_timezone())))
    return series if series is not None and len(series[0]) <= 200 else None


def parse_create_reminder_missing_time(text: str) -> str | None:
    """HEA-199: task of a single-clause "remind me to X" that names no time, else ``None``."""
    asked = _missing_time_request(text)
    return re.sub(r"(?i)\bmy\b", "your", asked[1]) if asked is not None else None


def _missing_time_request(text: str) -> tuple[str, str] | None:
    """``("to" or "about", task)`` of a request that names no time."""
    from hearth_nb.action_verify import reminder_text_has_time

    if _BLOCKED.search(text or "") or parse_create_reminder(text) is not None:
        return None
    match = _CREATE_NO_TIME.match(as_remind_me(text) or "")
    if match is None or reminder_text_has_time(text):
        return None
    how, task = match["how"].lower(), match["task"].strip(" .")
    if how == "about" and re.search(r"(?i)\bremind\s+me\s+about\b", text):
        return None  # "remind me about the lease" can ask what Hearth knows
    return (how, task) if task and len(task) <= 200 else None


def _named_apple(ctx: TurnContext) -> bool:
    """With both reminder apps on, a request that isn't a plain "remind me" still gets asked which one."""
    from hearth_nb.apple_reminders import classify_reminder_backend_route, nb_apple_reminders_enabled

    text = ctx.user_text or ""
    if not nb_apple_reminders_enabled() or re.match(r"\s*(?:please\s+)?remind\s+me\b", text, re.IGNORECASE):
        return False
    return classify_reminder_backend_route(text) != "hearth"


def parse_list_reminder_request(text: str) -> bool:
    return _LIST_ONLY.match(text or "") is not None


def _lists_apple_reminders(text: str) -> bool:
    from hearth_nb import connection_scopes
    from hearth_nb.apple_reminders import nb_apple_reminders_enabled
    from hearth_nb.reminders.runtime import nb_reminders_enabled

    return (
        parse_list_reminder_request(text)
        and not nb_reminders_enabled()
        and nb_apple_reminders_enabled()
        and connection_scopes.enabled()
    )


def parse_cancel_reminder_request(text: str) -> str | None:
    """Return a text match for a single-clause cancel request, else ``None``."""
    if _BLOCKED.search(text or ""):
        return None
    low = (text or "").lower()
    if "cancel" not in low:
        return None
    if "reminder" not in low and "remind" not in low:
        return None
    match = _CANCEL.match(text or "")
    if match is None:
        return None
    needle = (match.group("match") or "").strip(" .")
    if not needle or len(needle) > 120:
        return None
    # Pronoun-only cancels need the model path to disambiguate.
    if needle.lower() in {"it", "that", "this", "one"}:
        return None
    return needle


def _approval_user_reply(content: str) -> str:
    marker = "Tell the user: "
    if marker in content:
        return content.split(marker, 1)[-1].strip()
    return content.strip()


def _record_tool(ctx: TurnContext, name: str, content: str) -> None:
    from hearth_nb.action_verify import classify_tool_result

    ctx.state.tool_results.append(
        classify_tool_result(name, content, source="deterministic_reminder")
    )
    if ctx.tracing_hook is not None:
        ctx.tracing_hook.record_deterministic_tool(name, result=content)


async def _add_reminder(ctx: TurnContext, *, title: str, request: str) -> str:
    from hearth_nb.reminders.runtime import (
        default_user_timezone,
        get_reminder_service,
        resolve_due_time,
    )
    from hearth_nb.tools.reminders import _ctx

    svc = get_reminder_service(ctx.settings)
    if svc is None:
        return "Reminders are disabled (set HEARTH_NB_REMINDERS_ENABLED=1 to enable)."
    cid, _, sid = _ctx(
        _hearth_chat_id=ctx.chat_id,
        _hearth_user_turn_text=ctx.user_text,
        _hearth_source_message_id=ctx.source_message_id,
    )
    due = resolve_due_time(user_text=request, due_iso=None, tz_name=default_user_timezone())
    if isinstance(due, str):
        question = due.removeprefix("CLARIFY:").strip()
        pending.remember_unfinished(ctx.chat_id, ctx.user_id, title=title, request=request, question=question)
        return question
    _, msg = await svc.create(
        chat_id=cid,
        source_message_id=sid,
        text=title,
        due=due,
        tz=default_user_timezone(),
    )
    if msg.startswith("Reminder set"):
        from hearth_nb.action_journal import record_reminder_create

        row = svc.store.get_by_source_message(sid)
        if row is not None:
            record_reminder_create(chat_id=cid, reminder=row, source_message_id=sid)
    return msg


class ReminderEarlyHandler:
    name = "reminder_early"

    def match(self, ctx: TurnContext) -> bool:
        if ctx.model_user_text is not None or ctx.doc_view is not None or ctx.file_context:
            return False
        return follow_through.enabled() or _lists_apple_reminders(ctx.user_text) or self._matches_reminder(ctx)

    @staticmethod
    def _matches_reminder(ctx: TurnContext) -> bool:
        from hearth_nb.reminders.routing import reminder_tool_allowlist
        from hearth_nb.reminders.runtime import nb_reminders_enabled

        if not nb_reminders_enabled():
            return False
        if pending.answered_request(ctx.chat_id, ctx.user_id, ctx.user_text or "") is not None:
            return True
        text = ctx.user_text or ""
        allow = reminder_tool_allowlist(text)
        if parse_list_reminder_request(text):
            return allow == frozenset({"list_reminders"})
        if needle := parse_cancel_reminder_request(text):
            return allow == frozenset({"cancel_reminder", "list_reminders"}) and bool(needle)
        if _named_apple(ctx):
            return False
        if parse_create_reminder(text) is not None or _parse_series(text) is not None:
            return allow == frozenset({"add_reminder", "list_reminders"})
        if parse_create_reminder_missing_time(text) is not None:
            return allow == frozenset({"add_reminder", "list_reminders"})
        return False

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.reminders.runtime import format_reminder_list, get_reminder_service

        if (reply := follow_through.reply_for_turn(ctx)) is not None:
            return HandlerResult(reply=reply, remember_history=False)

        text = ctx.user_text or ""
        if _lists_apple_reminders(text):
            from hearth_nb.apple_reminders import EventKitAppleRemindersBackend

            if ctx.trace_channel == "telegram" and not re.fullmatch(r"[1-9][0-9]*", ctx.chat_id):
                return HandlerResult(reply="Ask in a private chat to see your Apple Reminders.")
            titles = await asyncio.to_thread(EventKitAppleRemindersBackend().list_open_titles)
            if isinstance(titles, str):
                return HandlerResult(reply=titles)
            if not titles:
                return HandlerResult(reply="You have no open Apple Reminders.")
            return HandlerResult(reply="Your open Apple Reminders:\n" + "\n".join(f"- {title}" for title in titles))

        if follow_through.enabled() and not self._matches_reminder(ctx):
            return None

        svc = get_reminder_service(ctx.settings)
        if svc is None:
            return None

        if parse_list_reminder_request(text):
            reply = format_reminder_list(svc.store.list_for_chat(ctx.chat_id))
            _record_tool(ctx, "list_reminders", reply)
            return HandlerResult(reply=reply, run_finalize_reply=True)

        if match_text := parse_cancel_reminder_request(text):
            target = svc.store.find_match(ctx.chat_id, match_text)
            if target is None:
                reply = "I couldn't find an open reminder matching that. Which one should I cancel?"
                return HandlerResult(reply=reply, run_finalize_reply=True)
            tool = ctx.registry.get("cancel_reminder") if ctx.registry is not None else None
            if tool is None:
                return None
            out = await tool.execute(text_match=match_text)
            content = str(out)
            _record_tool(ctx, "cancel_reminder", content)
            reply = _approval_user_reply(content) if "APPROVAL_REQUIRED" in content else content
            return HandlerResult(reply=reply, run_finalize_reply=True)

        if (answered := pending.answered_request(ctx.chat_id, ctx.user_id, text)) is not None:
            pending.forget(ctx.chat_id, ctx.user_id)
            text = answered
        series = _parse_series(text)
        parsed = _parse_create_reminder_titles(text)
        if series is not None:
            reference = series[0]
            title = re.sub(r"(?i)^the\s+", "", reference)
        elif parsed is not None:
            title, reference = parsed
        else:
            missing = _missing_time_request(text)
            if missing is None:
                return None
            # HEA-199: ask for the time in plain words; nothing is stored yet.
            pending.remember(ctx.chat_id, ctx.user_id, f"remind me {missing[0]} {missing[1]}")
            task = parse_create_reminder_missing_time(text)
            return HandlerResult(reply=f"When should I remind you {missing[0]} {task}?", run_finalize_reply=True)
        if reminder_preference_resolution_enabled():
            preferences = hearth_db_store(ctx.settings.data_dir).list_preferences()
            provider = None if "cloud" in ctx.settings.ollama_model.casefold() else ctx.provider
            title = await resolve_reminder_title(
                reference, preferences, fallback_title=title, provider=provider
            )
            if title is None:
                return None
        if series is not None:
            from hearth_nb.tools.reminders import _add

            reply = await _add(title, due_iso=series[2].isoformat(), recurrence=series[1], _hearth_chat_id=ctx.chat_id,
                               _hearth_user_turn_text=ctx.user_text, _hearth_source_message_id=ctx.source_message_id)
        else:
            reply = await _add_reminder(ctx, title=title, request=text)
        _record_tool(ctx, "add_reminder", reply)
        return HandlerResult(reply=reply, run_finalize_reply=True)
