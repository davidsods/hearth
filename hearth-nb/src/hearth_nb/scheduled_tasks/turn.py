"""Route plain-language scheduled-task requests and hold routine changes for approval."""

from __future__ import annotations

import re
from dataclasses import asdict, dataclass, replace
from datetime import datetime, time
from pathlib import Path
from typing import TYPE_CHECKING
from zoneinfo import ZoneInfo

from hearth_nb import scheduled_tasks as st
from hearth_nb.approvals import ImpactTag, current_approval_user_id
from hearth_nb.egress_policy import to_thread_with_context
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks import routines
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.scheduled_tasks.schedule import UNSAFE_REQUEST, ScheduleClarify, _clock, parse_scheduled_request, routine_text_safe, slot_time
from hearth_nb.scheduled_tasks.store import ScheduledJob
from hearth_nb.scheduled_tasks.summary import describe_job, scheduled_task_approval_summary
from hearth_nb.secret_redaction import redact_secrets
from hearth_nb.send_turn import in_media_caption_turn

if TYPE_CHECKING:
    from hearth_nb.approvals import ApprovalGate

_LIST = re.compile(
    r"\b(?:what(?:'s|\s+is|\s+do\s+i\s+have|\s+have\s+i\s+got)?\s+(?:i\s+)?(?:have\s+)?scheduled"
    r"|(?:list|show)\s+(?:me\s+)?(?:(?:all\s+)?my\s+)?(?:routines|scheduled\s+(?:tasks|jobs|requests)))\b",
    re.I,
)
_POLITE = r"^\s*(?:please\s+)?(?:(?:can|could|would|will)\s+(?:you|we)\s+(?:please\s+|mind\s+)?|i(?: would like|['’]d like| want| need)(?: you)? to\s+)?"
_STOP = re.compile(
    _POLITE + r"(pause|resume|stop|cancel|remove|delete|turn\s+off)\s+(?:my\s+|the\s+|that\s+)?(?P<what>(?s:.+?))\s*[.!?]*\s*$",
    re.I,
)
_EDIT = re.compile(_POLITE + r"(?:mov(?:e|ing)|edit(?:ing)?|chang(?:e|ing)|reschedul(?:e|ing)|renam(?:e|ing)|updat(?:e|ing)|shift(?:ing)?)\b", re.I)
_MAKE = re.compile(_POLITE + r"make\s+(?:my|the|that)\s+", re.I)
_ROUTINE_REF = re.compile(r"\b(?:routines?|schedules?|(?:recurring|scheduled)\s+(?:tasks?|jobs?|requests?)|recurring)\b", re.I)
_REPORT_REF = re.compile(r"\b(?:brief(?:ing)?|summary|check)\s*(?:until\b|[.!?]*$)", re.I)
_EDIT_REPORT = re.compile(r"\b(?:brief(?:ing)?|summary|check)\s+(?:to|from|run|happen|show|summarize|instead|so|daily|weekly|monthly|every)\b", re.I)
_RETROSPECTIVE = re.compile(r"\b(?:how\s+(?:much|many)\b[^.!?\n]*\bdid|did\s+i)\b", re.I)
_WEEKDAY = r"(?:mon|tues|wednes|thurs|fri|satur|sun)days?"
_CADENCE = (rf"(?:(?:every|each)\s+(?:other\s+)?(?:days?|weeks?|weekdays?|weekends?|months?|{_WEEKDAY}|morning|afternoon|evening|night)"
            r"|weekdays|weekends|twice a day)\b(?!\s+(?:in|last|previous|past)\b)")
_RECURS = re.compile(
    rf"\b(?:every|each)\s+(?:morning|afternoon|evening|night)\b(?!\s+(?:in|last|previous|past)\b)|\bat\s+\d[^!?\n]*\b{_CADENCE}"
    rf"|\b{_CADENCE}(?:(?:\s*,\s*(?:and\s+)?|\s+(?:and|or|through|on)\s+){_WEEKDAY}\b)*\s+(?:at\s+\d|(?:morning|afternoon|evening|night)\b)", re.I)
_SETUP = re.compile(_POLITE + rf"(?:schedule\b.*\b(?:recurring|daily|weekly|monthly|{_CADENCE})"
                    r"|(?:schedule|set up|create|start)\s+(?:a\s+)?(?:(?:recurring|daily|weekly|monthly)\s+)?routine)\b", re.I)
_FILLER = frozenset({"scheduled", "task", "tasks", "job", "jobs", "request", "requests", "one", "all", "everything"})
_MSG_NOT_READY = "I can't run scheduled tasks yet, so I did not save anything."
_MSG_UNAVAILABLE = "I can't hold an approval for that right now. I did not change anything."
_NO_CHOICE = "I couldn't tell which routine you meant. Nothing changed."
_CHOICE_NUMBER = re.compile(r"(?:option\s+|#)?([0-9]{1,9})[.!]?", re.I)
_MERIDIEM = r"[ap]\.?m"
_TIME_CUE = re.compile(
    rf"\b(?:at\s+|(?=\d{{1,2}}(?::|\s*{_MERIDIEM}\b)))"
    rf"(?P<hour>\d{{1,2}})(?::(?P<minute>\d{{2}}))?(?:\s*(?P<meridiem>{_MERIDIEM}))?\b",
    re.I,
)
_CHOICE_FILLER = _FILLER | {"a", "an", "at", "every", "in", "it", "my", "on", "please", "run", "runs", "that", "the", "which", "with"}
_CADENCE_CUES = {"daily", "weekly", "monthly", "morning", "afternoon", "evening", "night", "weekday", "weekdays", "weekend", "weekends"}


@dataclass(frozen=True)
class RoutineChoice:
    action: str
    jobs: list[ScheduledJob]
    until: str | None
    edit: routines.EditInterpretation | None
    request: str
    expires_at: float


_choices: dict[tuple[Path, str, str, str], RoutineChoice] = {}


def _choice_key(data_dir: Path, channel: str, chat_id: str, user_id: str | None) -> tuple[Path, str, str, str]:
    return data_dir, channel, str(chat_id), str(user_id or current_approval_user_id(chat_id))


def take_routine_choice(data_dir: Path, channel: str, chat_id: str, user_id: str | None) -> RoutineChoice | None:
    if scheduled_run_active():
        return None
    choice = _choices.pop(_choice_key(data_dir, channel, chat_id, user_id), None)
    return choice if choice and st.scheduled_tasks_enabled() and routines.clock() < choice.expires_at else None


def operation(text: str) -> str | None:
    if _EDIT.match(text):
        return "edit" if _ROUTINE_REF.search(text) or _EDIT_REPORT.search(text) else None
    if _MAKE.match(text) and (_ROUTINE_REF.search(text) or _EDIT_REPORT.search(text)):
        return "edit"
    if _LIST.search(text):
        return "list"
    if match := _STOP.match(text):
        if match[1].lower() == "cancel":
            return None if re.fullmatch(r"background\s+check", match["what"], re.I) else "delete"
        if not (_ROUTINE_REF.search(match["what"]) or _REPORT_REF.search(match["what"])):
            return None
        return {"pause": "pause", "resume": "resume"}.get(match[1].lower(), "delete")
    if _RETROSPECTIVE.search(text):
        return None
    return "create" if _RECURS.search(text) or _SETUP.match(text) else None


def scheduled_turn_should_run(user_text: str) -> bool:
    if not st.scheduled_tasks_enabled():
        return False
    text = user_text or ""
    return operation(text) is not None


def _words(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z]{4,}", text.lower())}


def _matches(token: str, words: set[str]) -> bool:
    return any(w.startswith(token[:5]) or token.startswith(w[:5]) for w in words)


def find_jobs_for_stop(what: str, jobs: list[ScheduledJob]) -> list[ScheduledJob]:
    tokens = _words(_ROUTINE_REF.sub(" ", what)) - _FILLER
    if not tokens:
        return list(jobs) if _ROUTINE_REF.search(what) else []
    hits = []
    for job in jobs:
        words = _words(f"{job.request_text} {job.schedule_text}")
        if job.schedule_text.startswith(("Every day ", "Every weekday ")):
            words.add("daily")
        if " AM" in job.schedule_text:
            words.add("morning")
        if all(_matches(token, words) for token in tokens):
            hits.append(job)
    return hits


def _find_choice_jobs(what: str, jobs: list[ScheduledJob], *, allow_generic: bool = False) -> list[ScheduledJob]:
    if not allow_generic and (number := _CHOICE_NUMBER.fullmatch(what.strip())):
        index = int(number[1]) - 1
        return [jobs[index]] if 0 <= index < len(jobs) else []
    cue = _TIME_CUE.search(what)
    if cue:
        hour, minute = int(cue["hour"]), int(cue["minute"] or 0)
        meridiem = cue["meridiem"]
        if hour > 23 or minute > 59 or (meridiem and not 1 <= hour <= 12):
            return []
        hours = {hour}
        if meridiem:
            hours = {hour % 12 + (12 if meridiem.lower().startswith("p") else 0)}
        elif cue["minute"] is None and 1 <= hour <= 12:
            hours = {hour % 12, hour % 12 + 12}
        times = {_clock(h, minute).casefold() for h in hours}
        jobs = [job for job in jobs if times.intersection(
            part.strip() for part in job.schedule_text.casefold().partition(" at ")[2].split(" and ")
        )]
        what = f"{what[:cue.start()]} {what[cue.end():]}"
    query = re.sub(r"\bevery day\b", "daily", what, flags=re.I)
    tokens = set(re.findall(r"[^\W_]+", _ROUTINE_REF.sub(" ", query).casefold())) - _CHOICE_FILLER
    day_tokens = {token for token in tokens if re.fullmatch(_WEEKDAY, token)}
    days = {token.removesuffix("s") for token in day_tokens}
    tokens -= day_tokens
    if not tokens and not days:
        return jobs if cue or (allow_generic and _ROUTINE_REF.search(what)) else []
    hits = []
    for job in jobs:
        schedule_words = set(re.findall(r"[^\W_]+", job.schedule_text.casefold()))
        if not days.issubset(schedule_words):
            continue
        task_words = set(re.findall(r"[^\W_]+", job.request_text.casefold())) - _CADENCE_CUES
        words = schedule_words.union(task_words)
        if job.schedule_text.startswith("Every day "):
            words.add("daily")
        if " AM" in job.schedule_text:
            words.add("morning")
        name_words = {word for word in words - _CHOICE_FILLER if len(word) >= 4}
        if all(token in words or (len(token) >= 4 and _matches(token, name_words)) for token in tokens):
            hits.append(job)
    return hits


def format_job_list(jobs: list[ScheduledJob]) -> str:
    if not jobs:
        return "You don't have anything scheduled."
    lines = []
    for i, job in enumerate(jobs, 1):
        label = describe_job(job.schedule_text, job.request_text) if job.has_safe_text() else "Routine with hidden or sensitive text"
        paused = job.paused_until_ms == -1 or (job.paused_until_ms or 0) > routines.clock() * 1000
        lines.append(f"{i}. {label}" + (" (paused)" if paused else ""))
    return "Here's what you have scheduled:\n" + "\n".join(lines)


def _request(gate: "ApprovalGate", chat_id: str, user_id: str | None, tool: str, impact: ImpactTag, args: dict) -> str:
    if gate._organize_store is None:
        return _MSG_UNAVAILABLE
    payload = {**args, "_hearth_chat_id": str(chat_id)}
    return gate.request(
        str(chat_id),
        action_type=tool,
        impact=impact,
        summary=scheduled_task_approval_summary(tool, args),
        payload=payload,
        user_id=str(user_id or current_approval_user_id(chat_id)),
    )


async def handle_scheduled_task_turn(
    user_text: str,
    *,
    chat_id: str,
    data_dir: Path,
    approval_gate: "ApprovalGate | None",
    user_id: str | None = None,
    settings=None,
    trace_channel: str = "hearth-nb",
    choice: RoutineChoice | None = None,
) -> str | None:
    action = operation(user_text)
    if choice is not None and action == "create" and not _SETUP.match(user_text):
        action = None  # A cadence can be a description of one of the displayed options.
    if not st.scheduled_tasks_enabled() or (action is None and choice is None):
        return None
    if not routine_text_safe(user_text):
        return UNSAFE_REQUEST
    if in_media_caption_turn():
        return None
    old, edit, until, original_request = None, None, None, user_text
    if action == "list":
        return await to_thread_with_context(lambda: format_job_list(open_store(data_dir).list_for_chat(chat_id)))
    if str(chat_id).startswith("-"):
        return "Manage routines in a private chat so only you receive the reports."
    if action is None and choice is not None:
        hits = _find_choice_jobs(user_text, choice.jobs)
        if len(hits) != 1:
            return _NO_CHOICE
        chosen = hits[0]
        old = await to_thread_with_context(lambda: open_store(data_dir).get(chosen.id))
        if old is None or old.chat_id != str(chat_id) or old.updated_ms != chosen.updated_ms:
            return "That routine has changed. Please ask again."
        action, until, edit, original_request = choice.action, choice.until, choice.edit, choice.request
    elif action in {"edit", "pause", "resume", "delete"}:
        if action == "edit":
            now = datetime.fromtimestamp(routines.clock(), ZoneInfo(default_user_timezone()))
            edit = await routines.interpret(settings, action, user_text, now) if settings else None
            if not isinstance(edit, routines.EditInterpretation):
                return "Which routine should I edit, and what should change?"
            if edit.clarify:
                return routines.QUESTIONS[edit.clarify]
            if edit.until is not None:
                return "What should I change about the regular schedule or task?"
            reference = edit.reference.strip()
            if not reference or reference.casefold() not in user_text.casefold():
                return "Which routine should I edit, and what should change?"
            if not (
                edit.task.strip() or edit.times or edit.days is not None
                or edit.month_day is not None or edit.alternate_weeks is not None
            ):
                return "What should I change about the routine's schedule or task?"
        else:
            stop = _STOP.match(user_text)
            assert stop is not None
            parts = re.split(r"\s+until\b", stop["what"], maxsplit=1, flags=re.I) if action == "pause" else [stop["what"]]
            reference, *rest = parts
            until = rest[0].strip() if rest else None
        jobs = await to_thread_with_context(lambda: open_store(data_dir).list_for_chat(chat_id))
        if action == "edit":
            hits = _find_choice_jobs(reference, jobs, allow_generic=True)
        elif stop[1].lower() == "cancel" and not _ROUTINE_REF.search(reference):
            hits = [job for job in jobs if job.request_text.casefold() == reference.casefold()]
        else:
            hits = find_jobs_for_stop(reference, jobs)
        if not hits:
            return "I couldn't find that routine." if action == "edit" or _ROUTINE_REF.search(reference) else None
        if len(hits) > 1:
            if str(chat_id).startswith("-"):
                return "Manage routines in a private chat so only you receive the reports."
            if len(_choices) >= 128:
                _choices.pop(next(iter(_choices)))
            key = _choice_key(data_dir, trace_channel, chat_id, user_id)
            _choices[key] = RoutineChoice(action, hits, until, edit, user_text if edit else "", routines.clock() + 300)
            return "Which one did you mean? Reply with its number or describe the routine.\n" + format_job_list(hits)
        old = hits[0]

    if str(chat_id).startswith("-"):
        return "Manage routines in a private chat so only you receive the reports."
    if old and action != "delete" and not old.has_safe_text():
        return UNSAFE_REQUEST

    zone = old.tz if old else default_user_timezone()
    now = datetime.fromtimestamp(routines.clock(), ZoneInfo(zone))
    if action == "create":
        parsed = parse_scheduled_request(user_text, zone)
        if isinstance(parsed, ScheduleClarify):
            return parsed.question
        anchor = None
        if parsed is None:
            if re.search(r"\bafternoon\b", user_text, re.I) and not re.search(r"\b(?:at\s+\d|\d\s*[ap]m\b|\d:\d\d)", user_text, re.I):
                return routines.QUESTIONS["time"] + " Please include the full routine in your next request."
            value = await routines.interpret(settings, action, user_text, now) if settings else None
            if not value:
                return "What would you like to run, and on which days and at what time?"
            if value.clarify or not value.task.strip() or not value.times:
                return routines.QUESTIONS[value.clarify or ("time" if value.task.strip() else "task")]
            if (task := re.search(re.escape(value.task.strip()), user_text, re.I)) is None:
                return routines.QUESTIONS["task"]
            try:
                parsed = routines.compile_schedule(value.model_copy(update={"task": task[0]}), zone)
            except ValueError:
                return routines.QUESTIONS["day"]
            if value.alternate_weeks:
                anchor = int(slot_time(parsed.cron_expr, now, forward=True).timestamp() * 1000)
        job = ScheduledJob("", str(chat_id), parsed.cron_expr, zone, parsed.schedule_text, parsed.request_text,
                           0, None, anchor_ms=anchor, read_only=True)
    elif action == "edit":
        assert old is not None and edit is not None
        try:
            job = routines.edit_job(old, edit, original_request, now)
        except ValueError as exc:
            return str(exc)
        if job == old:
            return "That routine already matches the request. Nothing changed."
    else:
        assert old is not None
        pause = -1 if action == "pause" else None
        if until is not None:
            value = await routines.interpret(settings, action, until, now) if settings and until else None
            if not value or not value.until or value.until <= now.date():
                return "What future date should it resume? Please include the routine in your next request."
            pause = int(datetime.combine(value.until, time.min, now.tzinfo).timestamp() * 1000)
        job = replace(old, paused_until_ms=pause)

    if action in {"create", "resume"} and not st.runner_ready():
        return _MSG_NOT_READY
    if approval_gate is None:
        return _MSG_UNAVAILABLE
    preview = routines.preview(job, action, now, previous=old if action == "edit" else None)
    if not job.has_safe_text() or redact_secrets(preview) != preview:
        if action != "delete":
            return UNSAFE_REQUEST
        preview = "Delete this routine. No future runs."
    if action == "delete":
        job = replace(job, request_text="", schedule_text="")
    routines.register_routine_executor(approval_gate, data_dir)
    return await to_thread_with_context(
        _request, approval_gate, chat_id, user_id, routines.ACTION, ImpactTag.BEHAVIOR,
        {"operation": action, "job": asdict(job), "preview": preview})
