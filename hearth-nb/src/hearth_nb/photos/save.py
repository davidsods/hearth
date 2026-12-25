"""Plan local writes from stored OCR and hand them to the existing approval gate."""

from __future__ import annotations

import os
import re
from calendar import day_name
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING
from unicodedata import category
from zoneinfo import ZoneInfo

from hearth_nb.approvals import ImpactTag
from hearth_nb.approvals_store import PHOTO_LIST_ADD_ACTION
from hearth_nb.calendar_read import _RE_NAMED_MONTH_DAY, _WD
from hearth_nb.document_memory import document_memory_store
from hearth_nb.lists.deadlines import _day, _format_due, _when, mask_list_quotes, parse_request
from hearth_nb.lists.runtime import get_lists_store, list_deadlines_enabled, nb_lists_enabled
from hearth_nb.photos import photo_ocr_persist_enabled, photos_enabled
from hearth_nb.photos.limits import max_ocr_text_chars
from hearth_nb.photos.prompt import stored_photo_save_excerpt
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.reply_sanitize import sanitize_assistant_reply
from hearth_nb.secret_redaction import redact_credentials
from hearth_nb.send_turn import in_media_caption_turn
from hearth_nb.tools.lists import _expand_item_phrase

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate
    from hearth_nb.turn.context import TurnContext
    from hearth_nb.turn.protocol import HandlerResult

FLAG = "HEARTH_NB_PHOTO_SAVE_ENABLED"
SCHEDULE_FOLLOWUP_FLAG = "HEARTH_NB_PHOTO_SAVE_SCHEDULE_FOLLOWUP_ENABLED"
_REFERENCE = r"(?:this|that|these|those|it)(?:\s+(?:photo|image|picture|items))?"
_DEADLINE = r"(?:by|due(?:\s+(?:on|by))?)\s+"
_REQUEST = re.compile(
    r"(?:(?:please|pls)\s+)?(?:(?:add|put|save)\s+(?P<item>[^.!?\n]{1,200}?)\s+(?:to|on|in(?:to)?)\s+"
    r"(?:(?:my\s+)?(?:(?P<calendar>calendar)|(?P<notes>(?:apple\s+)?notes))"
    r"|(?P<owner>(?:my|our|the)\s+)?(?P<list_name>[\w'’ -]+?)(?(owner)(?:\s+list)?|\s+list))"
    rf"|remind\s+me\s+about\s+{_REFERENCE})"
    rf"(?:,?\s+(?P<when>(?:(?:on|at)\s+|{_DEADLINE}).+|(?:today|tomorrow)\b.*))?[.!?]?",
    re.IGNORECASE,
)
_DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|{_RE_NAMED_MONTH_DAY.pattern},?\s+\d{{4}})"
_DATE_CUE = re.compile(rf"\b(?:{_DATE}|{_RE_NAMED_MONTH_DAY.pattern}|\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?)\b", re.I)
_DAY = r"(?:mon(?:day)?|tue(?:sday)?|wed(?:nesday)?|thu(?:rsday)?|fri(?:day)?|sat(?:urday)?|sun(?:day)?)"
_CLOCK = r"(?:(?:0?[1-9]|1[0-2])(?::[0-5][0-9])?\s*[ap]\.?m\.?|(?:[01][0-9]|2[0-3]):[0-5][0-9]|noon|midnight)"
_EXTRA_TIME = re.compile(rf"\b(?:{_CLOCK}|(?:at|or|{_DAY})\s+\d+)\b", re.I)
_SESSION = re.compile(r"\bsessions?\b", re.I)
_SESSION_LABEL = re.compile(r"^session\s*:\s*", re.I)
_PRINTED_WEEKDAY = r"\b(?:" + "|".join(_WD) + r")\b"
_PARENTHESIZED_WEEKDAY = rf"\(\s*(?P<parenthesized>{_PRINTED_WEEKDAY})\.?\s*\)"
_WEEKDAY_BEFORE_DATE = re.compile(
    rf"(?:(?P<plain>{_PRINTED_WEEKDAY})|{_PARENTHESIZED_WEEKDAY})[\s.,:;!?·–—-]*$", re.I,
)
_WEEKDAY_AFTER_DATE = re.compile(
    rf"^(?:[\s,]+(?P<plain>{_PRINTED_WEEKDAY})\.?|[\s,]*{_PARENTHESIZED_WEEKDAY})",
    re.I,
)
_WEEKDAY_AT_END = re.compile(
    rf"(?:[\s,]*{_PARENTHESIZED_WEEKDAY}[.!?]*|[\s.,:;·–—-]*(?P<plain>{_PRINTED_WEEKDAY})[.,:;!?]*)$",
    re.I,
)
_SCHEDULE_TIME = re.compile(
    rf"[\s,·]+(?:at\s+)?(?P<start>{_CLOCK})(?:\s*(?:[-–—]|to)\s*(?P<end>{_CLOCK}))?", re.I,
)
_WHEN = re.compile(
    rf"(?:on\s+|{_DEADLINE})?(?P<date>{_DATE}|today|tomorrow|{_DAY}){_SCHEDULE_TIME.pattern}",
    re.I,
)
_VENUE = re.compile(r"^(?:location|venue|where):\s*(.+)$", re.I)
_BULLET = re.compile(r"^(?:[-*•☐☑]\s*|\d+[.)]\s+)")
_DATE_QUESTION = "What date and time should I use? Add it to your request, like ‘on May 5, 2030 at 6 pm’."
_ITEM_QUESTION = "Which items should I save? Send a clearer photo with one item per line."


def photo_save_enabled() -> bool:
    return os.environ.get(FLAG, "").strip().lower() in {"1", "true", "yes", "on"}


def photo_save_request(text: str) -> dict[str, str | None] | None:
    if not photo_save_enabled():
        return None
    if list_deadlines_enabled() and (match := _REQUEST.fullmatch(mask_list_quotes(text.strip()))):
        if match["list_name"] and _refers_to_photo(match["item"]):
            return match.groupdict()
    if (match := _REQUEST.fullmatch(text.strip())) and (not match["item"] or _refers_to_photo(match["item"])):
        return match.groupdict() if match["list_name"] or ";" not in (match["item"] or "") else None
    if (deadline := parse_request(text)) and deadline[0] == "add" and _refers_to_photo(deadline[1]["item"] or ""):
        return deadline[1]
    return None


def _refers_to_photo(phrase: str) -> bool:
    return any(re.fullmatch(_REFERENCE, item, re.I) for item in _expand_item_phrase(phrase.replace(";", ",")))


def photo_save_key(chat_id: str, sender_id: str) -> str:
    return f"photo-save:{(chat_id, sender_id)!r}"


def _weekday_conflict(weekday: str, date_text: str, now: datetime) -> str | None:
    # Numeric slash dates are already ambiguous to the photo parser.
    if not (re.fullmatch(_DATE, date_text, re.I) or _RE_NAMED_MONTH_DAY.fullmatch(date_text)):
        return None
    try:
        day = _day(date_text, now)
    except (ValueError, OverflowError):
        return None
    printed_weekday = _WD[weekday.lower()]
    if printed_weekday == day.weekday():
        return None
    return (
        f"The photo says {day_name[printed_weekday]}, but {day:%B} {day.day}, {day.year} "
        f"falls on {day_name[day.weekday()]}. Which date should I use? "
        "Include the intended date and time in your calendar request."
    )


def _schedule(lines: list[str], schedule: str | None, *, calendar: bool) -> dict[str, str] | str:
    from hearth_nb.calendar_write import _default_tz, _parse_clock

    followup = calendar and os.environ.get(SCHEDULE_FOLLOWUP_FLAG, "").strip().lower() in {"1", "true", "yes", "on"}
    session_label_index = None
    if followup:
        labels = [index for index, line in enumerate(lines) if _SESSION_LABEL.match(line)]
        if len(labels) > 1 and not schedule:
            return _DATE_QUESTION
        if len(labels) == 1:
            lines = lines.copy()
            session_label_index = labels[0]
            lines[session_label_index] = _SESSION_LABEL.sub("", lines[session_label_index])
            if not lines[session_label_index]:
                lines.pop(session_label_index)
                session_label_index = None
            if not lines:
                return _DATE_QUESTION

    now = None
    dates = [(index, match) for index, line in enumerate(lines) for match in _DATE_CUE.finditer(line)]
    title = lines[0]
    location = next((m[1] for line in lines if (m := _VENUE.fullmatch(line))), "")
    if dates:
        index, date_match = dates[0]
        prefix = lines[index][:date_match.start()]
        suffix = lines[index][date_match.end():]
        tail_start = index + 1
        if followup and not schedule and len(dates) == 1:
            weekdays = []
            weekday_before = _WEEKDAY_BEFORE_DATE.search(prefix)
            if weekday_before:
                prefix = prefix[:weekday_before.start()]
            elif index and prefix.strip(" ,:–—-").lower() in {"", "date", "when"}:
                weekday_before = _WEEKDAY_BEFORE_DATE.fullmatch(lines[index - 1])
            if weekday_before:
                weekdays.append(weekday_before["plain"] or weekday_before["parenthesized"])
            if weekday_after := _WEEKDAY_AFTER_DATE.match(suffix):
                weekdays.append(weekday_after["plain"] or weekday_after["parenthesized"])
                suffix = suffix[weekday_after.end():]
            if weekday_at_end := _WEEKDAY_AT_END.search(suffix):
                time_text = suffix[:weekday_at_end.start()]
                if weekday_at_end["parenthesized"] or _SCHEDULE_TIME.fullmatch(time_text):
                    weekdays.append(weekday_at_end["plain"] or weekday_at_end["parenthesized"])
                    suffix = time_text
            if tail_start < len(lines) and (weekday_next_line := _WEEKDAY_AT_END.fullmatch(lines[tail_start])):
                weekdays.append(weekday_next_line["plain"] or weekday_next_line["parenthesized"])
                tail_start += 1
            elif tail_start < len(lines) and _DATE_CUE.fullmatch(date_match[0] + suffix):
                next_line = lines[tail_start]
                if weekday_next := _WEEKDAY_AT_END.search(next_line):
                    next_time = next_line[:weekday_next.start()]
                    if weekday_next["parenthesized"] or _SCHEDULE_TIME.fullmatch(" " + next_time):
                        weekdays.append(weekday_next["plain"] or weekday_next["parenthesized"])
                        suffix = (" " + next_time.strip()) if next_time.strip() else suffix
                        tail_start += 1
                elif _SCHEDULE_TIME.fullmatch(" " + next_line):
                    suffix = " " + next_line.strip()
                    tail_start += 1
                    if tail_start < len(lines) and (weekday_after_time := _WEEKDAY_AT_END.fullmatch(lines[tail_start])):
                        weekdays.append(weekday_after_time["plain"] or weekday_after_time["parenthesized"])
                        tail_start += 1
            if weekdays:
                now = datetime.now(_default_tz(default_user_timezone()))
                for weekday in weekdays:
                    if conflict := _weekday_conflict(weekday, date_match[0], now):
                        return conflict
        heading = re.sub(rf"^{_DAY}[,.]?\s+", "", prefix, flags=re.I).strip(" ,:–—-")
        title = heading if heading and heading.lower() not in {"date", "when"} else (title if index else "")
    if "?" in title or not any(char.isalpha() for char in title):
        return "What should I call the item from the photo? Send a clearer photo with its title."
    if not schedule:
        if len(dates) != 1:
            return _DATE_QUESTION
        schedule = date_match[0] + suffix
        if tail_start < len(lines) and _DATE_CUE.fullmatch(schedule):
            schedule += " " + lines[tail_start]
            tail_start += 1
        if any(_EXTRA_TIME.search(line) for line in [*lines[:index], prefix, *lines[tail_start:]]) or any(
            _SESSION.search(line) for line_index, line in enumerate(lines)
            if (0 < line_index < index or line_index >= tail_start)
            and line_index != session_label_index and not _VENUE.match(line)
        ):
            return _DATE_QUESTION
    if not (when := _WHEN.fullmatch(schedule.rstrip(".!?"))):
        return _DATE_QUESTION
    if now is None:
        now = datetime.now(_default_tz(default_user_timezone()))
    try:
        day = _day(when["date"], now)
    except ValueError:
        return _DATE_QUESTION
    def combine(clock: str) -> datetime:
        hour, minute = _parse_clock(clock.replace(".", "")) or map(int, clock.split(":"))
        return datetime(day.year, day.month, day.day, hour, minute, tzinfo=now.tzinfo)

    start = combine(when["start"])
    end = combine(when["end"]) if when["end"] else start + timedelta(hours=1)
    if start <= now or end <= start or any(
        dt.replace(fold=1).utcoffset() != dt.utcoffset() for dt in (start, end)
    ):
        return _DATE_QUESTION
    return {"title": title, "start": start.isoformat(), "end": end.isoformat(), "location": location}


def register_photo_save_executor(gate: ApprovalGate) -> None:
    gate.register_executor(PHOTO_LIST_ADD_ACTION, _save_list)


def _save_list(plan: dict) -> str:
    from hearth_nb.scheduled_tasks.guard import scheduled_run_active

    if not nb_lists_enabled() or scheduled_run_active() or (plan.get("due_label") and not list_deadlines_enabled()):
        return "Photo list saves are unavailable."
    count, label = get_lists_store().add_items(
        chat_id=plan["_hearth_chat_id"], list_name=plan["list_name"], items=plan["items"],
        due_date=plan.get("due_date"), due_at=plan.get("due_at"),
    )
    return f"Added {count} item(s) to your {label} list." if count else f"Nothing new added to your {label} list."


def _propose_list(gate: ApprovalGate, ctx: TurnContext, name: str, lines: list[str], when: str | None) -> str:
    if not nb_lists_enabled():
        return "Lists are disabled."
    items = [_BULLET.sub("", line).strip() for line in lines]
    if items and items[0].lower().rstrip(":") in {name.lower(), f"{name.lower()} list", "shopping list", "grocery list"}:
        items.pop(0)
    if not items or any(re.search(r"\?|\bor\b|(?<!\d)/|/(?!\d)", item, re.I)
                        or re.fullmatch(_REFERENCE, item, re.I) or not any(c.isalnum() for c in item) for item in items):
        return _ITEM_QUESTION
    if sum(map(len, items)) + 3 * len(items) > 900:
        return "There are too many items to show in one approval. Send a shorter list."
    payload = {"list_name": name, "items": items}
    if when:
        if not list_deadlines_enabled():
            return "List deadlines are disabled. Ask again with just the list name."
        try:
            phrase = re.sub(rf"^(?:on\s+|{_DEADLINE})", "", when.rstrip(".!?"), flags=re.I)
            due = _when(phrase, datetime.now(ZoneInfo(default_user_timezone())))
        except (ValueError, OverflowError):
            return _DATE_QUESTION
        key, value = ("due_at", due.astimezone(UTC)) if isinstance(due, datetime) else ("due_date", due)
        payload.update({key: value.isoformat(), "due_label": _format_due(due)})
    register_photo_save_executor(gate)
    return gate.request(
        ctx.chat_id, action_type=PHOTO_LIST_ADD_ACTION, impact=ImpactTag.OUTBOUND,
        summary="", payload=payload, user_id=ctx.user_id, photo_save=True,
    )


def _propose_calendar(gate: ApprovalGate, ctx: TurnContext, fields: dict[str, str], *, photo_save: bool = True) -> str:
    from hearth_nb.calendar_write import CalendarWriteClarify, CalendarWriteValidationError, nb_calendar_write_enabled, validate_create_request
    from hearth_nb.tools.calendar_write import CreateEventTool
    from hearth_nb.tools.registry import wrap_tool
    if not nb_calendar_write_enabled():
        return "Calendar writes are disabled."
    try:
        request = validate_create_request(**fields, tz_name=default_user_timezone())
    except (CalendarWriteClarify, CalendarWriteValidationError) as exc:
        return str(exc)
    wrap_tool(CreateEventTool(), gate=gate, chat_id=ctx.chat_id)
    return gate.request(
        ctx.chat_id, action_type="create_event", impact=ImpactTag.OUTBOUND, summary="",
        payload={**fields, "calendar": request.calendar}, user_id=ctx.user_id, photo_save=photo_save,
    )


def _propose_reminder(gate: ApprovalGate, ctx: TurnContext, fields: dict[str, str], *, photo_save: bool = True) -> str:
    from hearth_nb.apple_reminders import (
        AppleReminderClarify, ResolvedAppleReminder, _backend, _format_due_display,
        build_tool_payload, enforce_list_write_guard, format_confirm_summary, nb_apple_reminders_enabled,
    )
    from hearth_nb.apple_reminders_turn import register_apple_reminders_gate_executor
    if not nb_apple_reminders_enabled():
        return "Apple Reminders is disabled."
    target = _backend().resolve_list(None)
    if isinstance(target, str):
        return target
    try:
        enforce_list_write_guard(target.title)
    except AppleReminderClarify as exc:
        return exc.question
    due = datetime.fromisoformat(fields["start"])
    prepared = ResolvedAppleReminder(fields["title"], due, _format_due_display(due), target.title, target.calendar_id)
    register_apple_reminders_gate_executor(gate)
    return gate.request(
        ctx.chat_id, action_type="apple_reminders_add", impact=ImpactTag.OUTBOUND,
        summary=format_confirm_summary(title=prepared.title, due_phrase=prepared.due_phrase, list_name=prepared.list_name),
        payload=build_tool_payload(prepared), user_id=ctx.user_id, photo_save=photo_save,
    )


async def _propose(gate: ApprovalGate, ctx: TurnContext, request: dict[str, str | None], ocr: str) -> str:
    if (item := request.get("item")) and not re.fullmatch(_REFERENCE, item, re.I):
        return "Which items should I save? Ask again with just the photo reference and the destination."
    if request.get("notes"):
        from hearth_nb.flags import flag_env_value
        from hearth_nb.tools.apple_notes_write import FLAG as NOTES_FLAG, request_notes_write
        if not flag_env_value(NOTES_FLAG):
            return "Apple Notes writes are disabled."
        if request["when"]:
            return "Ask again with just the Notes destination to save the photo text."
        title, _, body = ocr.partition("\n")
        return await request_notes_write(
            {"operation": "create", "title": title.strip(), "body": body, "folder": ""},
            gate=gate, chat_id=ctx.chat_id, user_id=ctx.user_id, data_dir=ctx.settings.data_dir, photo_save=True,
        )
    lines = [line.strip() for line in ocr.splitlines() if line.strip()]
    if name := request.get("list_name"):
        return _propose_list(gate, ctx, name, lines, request["when"])
    fields = _schedule(lines, request["when"], calendar=bool(request.get("calendar")))
    if isinstance(fields, str):
        return fields
    propose_schedule = _propose_calendar if request.get("calendar") else _propose_reminder
    return propose_schedule(gate, ctx, fields)


class PhotoSaveHandler:
    name = "photo_save_early"

    def match(self, ctx: TurnContext) -> bool:
        return ctx.model_user_text is None and ctx.doc_view is None and photo_save_request(ctx.user_text) is not None

    async def handle(self, ctx: TurnContext) -> HandlerResult | None:
        from hearth_nb.channels.telegram_approvals import approval_gate_for
        from hearth_nb.turn.protocol import HandlerResult
        if (request := photo_save_request(ctx.user_text)) is None:
            return None
        if not ctx.user_id or in_media_caption_turn():
            return HandlerResult(reply="Ask to save the photo in a text message from a verified sender.")
        if not (photos_enabled() and photo_ocr_persist_enabled() and (
            photo := document_memory_store(ctx.settings.data_dir).get_thread_photo(photo_save_key(ctx.chat_id, ctx.user_id))
        )):
            return HandlerResult(reply="I don't have a photo from you to save from. Send it here and ask again.")
        if not (ocr := stored_photo_save_excerpt(photo.image_block)) or len(ocr) >= max_ocr_text_chars():
            return HandlerResult(reply="I couldn't read enough text from the latest photo. Send a clearer photo and ask again.")
        if sanitize_assistant_reply(ocr) != ocr or redact_credentials(ocr) != ocr or any(
            char != "\n" and category(char).startswith("C") for char in ocr
        ):
            return HandlerResult(reply="I couldn't show the photo text safely. Type the details you want to save.")
        ctx.approval_gate = ctx.approval_gate or approval_gate_for(ctx.settings)
        return HandlerResult(reply=await _propose(ctx.approval_gate, ctx, request, ocr), remember_history=False)
