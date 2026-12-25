"""Interpret routine requests with local Ollama and build deterministic, approval-bound plans."""

import re
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from time import time as clock
from typing import Annotated, Literal

import httpx
from croniter import croniter
from pydantic import BaseModel, ConfigDict, Field

from hearth_nb import research_ollama, scheduled_tasks as st
from hearth_nb.approvals_store import ROUTINE_CHANGE_ACTION as ACTION
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.scheduled_tasks.schedule import MAX_REQUEST_CHARS, ParsedJob, _clock, _DAY_NAMES, routine_text_safe, slot_time
from hearth_nb.scheduled_tasks.store import ScheduledJob, TooManyJobsError
from hearth_nb.scheduled_tasks.summary import describe_job

QUESTIONS = {"day": "Which day or days should it run?", "time": "What time should it run? Include AM or PM.",
             "task": "What should I do each time?"}
Weekdays = Annotated[list[Annotated[int, Field(ge=0, le=6)]], Field(max_length=7)]


class Interpretation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str = Field(default="", max_length=MAX_REQUEST_CHARS)
    days: Weekdays = Field(default_factory=list)
    month_day: int | None = Field(default=None, ge=1, le=31)
    times: list[Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]] = Field(default_factory=list, max_length=2)
    alternate_weeks: bool = False
    until: date | None = Field(default=None, strict=False)
    clarify: Literal["day", "time", "task"] | None = None


class EditInterpretation(Interpretation):
    reference: str = Field(default="", max_length=MAX_REQUEST_CHARS)
    days: Weekdays | None = None
    alternate_weeks: bool | None = None


def _sent_schema(model: type[Interpretation]) -> dict:
    """qwen4 leaves out fields that aren't required, so requests lost their days, times or task (HEA-518)."""
    schema = model.model_json_schema()
    return {**schema, "required": list(schema["properties"])}


async def interpret(settings, action: str, text: str, now: datetime) -> Interpretation | EditInterpretation | None:
    if not routine_text_safe(text):
        return None
    schema = EditInterpretation if action == "edit" else Interpretation
    system = (
        "Copy the user's task verbatim. Days are 0 Sunday to 6 Saturday, empty for daily. "
        "Use month_day for monthly, HH:MM for times, 08:00 for morning. 'Twice at 9 and 5' is 09:00 and 17:00. "
        "alternate_weeks is true only for every other week. "
        "clarify is null when the request says how often and at what time: 'every Monday at 8am', 'twice a day at 9 and 5' and "
        "'on the 1st of every month at 9am' are all clear. Otherwise clarify names what is missing or ambiguous: day, time or task. "
        "until is only for pausing, otherwise null. Resolve pause dates to their next YYYY-MM-DD."
    )
    if action == "edit":
        system = (
            "Extract an edit to one existing routine. Copy the routine reference verbatim, including existing name or "
            "schedule cues but excluding the requested changes. Copy only an explicitly requested replacement task "
            "verbatim into task, otherwise leave it empty. Days are 0 Sunday to 6 Saturday. Leave days null when "
            "no new days are requested; use [] for an explicit daily schedule. For a monthly schedule use month_day. "
            "Set alternate_weeks true for every other week, false for explicitly weekly or daily, null if unspecified. "
            "Only include requested new times, using HH:MM. Bare 7 through 11 mean AM, as in 'move my Monday "
            "summary to 9' (reference 'my Monday summary', times ['09:00'], days null). Use clarify when a "
            "requested change is ambiguous or outside these supported fields. A weekday in the reference is not a change, "
            "so 'make my Monday summary run every day at 8' has reference 'my Monday summary', days [], times ['08:00']."
        )
    async with httpx.AsyncClient(trust_env=False) as client:
        return await research_ollama.ollama_json_chat(
            settings, client=client, timeout_seconds=15, schema=_sent_schema(schema), model_cls=schema,
            system=system,
            user=f"Local date: {now.date()}\nAction: {action}\nRequest: {text}",
        )


def compile_schedule(value: Interpretation, tz: str) -> ParsedJob:
    days = sorted(set(value.days))
    if (value.month_day and days) or (value.alternate_weeks and (len(days) != 1 or value.month_day)):
        raise ValueError("conflicting cadence")
    dom, dow = str(value.month_day or "*"), ",".join(map(str, days)) or "*"
    label = " and ".join(_DAY_NAMES[day] for day in days) or "day"
    if value.month_day or value.alternate_weeks:
        label = f"month on day {dom}" if value.month_day else f"other week on {label}"
    times = [tuple(map(int, clock.split(":"))) for clock in sorted(set(value.times))]
    expr = ";".join(f"{minute} {hour} {dom} * {dow}" for hour, minute in times)
    return ParsedJob(expr, tz, f"Every {label} at " + " and ".join(_clock(h, m) for h, m in times), value.task.strip())


def edit_job(old: ScheduledJob, value: EditInterpretation, text: str, now: datetime) -> ScheduledJob:
    task = old.request_text
    if value.task.strip() and value.task.strip().casefold() not in value.reference.casefold():  # its name is not a new task
        match = re.search(re.escape(value.task.strip()), text, re.I)
        if match is None:
            raise ValueError(QUESTIONS["task"])
        task = match[0]
    keep_cadence = value.days is None and value.month_day is None and value.alternate_weeks is None
    if keep_cadence and not value.times:
        return replace(old, request_text=task)

    fields = [croniter.expand(expr)[0] for expr in old.cron_expr.split(";")]
    _, _, dom, _, dow = fields[0]
    old_days = [] if dow == ["*"] else dow
    days = value.days if value.days is not None else ([] if value.month_day is not None else old_days)
    month_day = value.month_day
    if value.days is None and month_day is None and dom != ["*"]:
        month_day = dom[0]
    alternate = value.alternate_weeks
    if alternate is None:
        alternate = old.anchor_ms is not None and bool(days) and month_day is None
    times = value.times or [f"{hour[0]:02d}:{minute[0]:02d}" for minute, hour, *_ in fields]
    try:
        schedule = compile_schedule(Interpretation(
            task=task, days=days, month_day=month_day, alternate_weeks=alternate, times=times,
        ), old.tz)
    except ValueError as exc:
        raise ValueError(QUESTIONS["day"]) from exc
    if keep_cadence:
        # Time-only edits retain the stored cadence and its display label.
        mask = old.cron_expr.split(";", maxsplit=1)[0].split(maxsplit=2)[2]
        label = old.schedule_text.partition(" at ")[0]
        schedule = replace(
            schedule,
            cron_expr=";".join(f"{expr.rsplit(maxsplit=3)[0]} {mask}" for expr in schedule.cron_expr.split(";")),
            schedule_text=f"{label} at {schedule.schedule_text.partition(' at ')[2]}",
        )
    anchor = old.anchor_ms if alternate else None
    if alternate and (anchor is None or days != old_days):
        anchor = int(slot_time(schedule.cron_expr, now, forward=True).timestamp() * 1000)
    return replace(old, cron_expr=schedule.cron_expr, schedule_text=schedule.schedule_text, request_text=task, anchor_ms=anchor)


def preview(job: ScheduledJob, action: str, now: datetime, *, previous: ScheduledJob | None = None) -> str:
    if action == "delete" or job.paused_until_ms == -1:
        when = "No future runs." if action == "delete" else "Paused until you resume it."
    else:
        base = datetime.fromtimestamp(max(now.timestamp(), ((job.paused_until_ms or 0) - 1) / 1000), now.tzinfo)
        slot = slot_time(job.cron_expr, base, forward=True, anchor_ms=job.anchor_ms)
        when = f"Next run {slot:%A, %B %d at %I:%M %p %Z} ({job.tz})."
    current = f" The current routine is ‘{previous.request_text}’ ({previous.schedule_text})." if previous else ""
    return f"{action.capitalize()} this routine.{current} {job.schedule_text}, {job.request_text}. {when} It only reports to you in this chat."


def register_routine_executor(gate, data_dir: Path) -> None:
    def execute(payload: dict) -> str:
        if "item" in payload or "trigger" in payload:
            if scheduled_run_active():
                return "A scheduled run can't change this."
            if "trigger" in payload:
                from hearth_nb.triggers import save_trigger

                return save_trigger(data_dir, payload)
            from hearth_nb.routine_manager import delete_item

            return delete_item(data_dir, payload)
        if not st.scheduled_tasks_enabled() or scheduled_run_active():
            return "Scheduled tasks are unavailable right now."
        job = ScheduledJob(**payload["job"])
        action = payload["operation"]
        if job.chat_id != payload["_hearth_chat_id"] or action not in {"create", "pause", "resume", "delete", "edit"}:
            return "I couldn't find that routine."
        store, now_ms = open_store(data_dir), int(clock() * 1000)
        if action in {"create", "resume"} and not st.runner_ready():
            return "I can't run scheduled tasks yet, so I did not change anything."
        if action == "pause" and job.paused_until_ms != -1 and job.paused_until_ms <= now_ms:
            return "That pause date has passed. Please ask again with a future date."
        if action == "create":
            try:
                store.add(job.chat_id, job, now_ms=now_ms, anchor_ms=job.anchor_ms)
            except TooManyJobsError:
                return "You already have the maximum number of routines. Delete one first."
        elif action == "edit":
            if not job.has_safe_text() or not store.edit(job, now_ms=now_ms):
                return "That routine has changed. Please ask again."
            return f"Routine updated. {describe_job(job.schedule_text, job.request_text)}."
        elif not (store.remove(job.id, job.chat_id, version=job.updated_ms) if action == "delete" else store.set_pause(job, now_ms=now_ms)):
            return "That routine has changed. Please ask again."
        return {"create": "Done. Routine saved.", "pause": "Routine paused.",
                "resume": "Routine resumed.", "delete": "Stopped. Routine deleted."}[action]

    gate.register_executor(ACTION, execute)
