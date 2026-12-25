"""Interpret routine requests with local Ollama and build deterministic, approval-bound plans."""

from datetime import date, datetime
from pathlib import Path
from time import time as clock
from typing import Annotated, Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field

from hearth_nb import research_ollama, scheduled_tasks as st
from hearth_nb.approvals_store import ROUTINE_CHANGE_ACTION as ACTION
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.guard import scheduled_run_active
from hearth_nb.scheduled_tasks.schedule import MAX_REQUEST_CHARS, ParsedJob, _clock, _DAY_NAMES, routine_text_safe, slot_time
from hearth_nb.scheduled_tasks.store import ScheduledJob, TooManyJobsError

QUESTIONS = {"day": "Which day or days should it run?", "time": "What time should it run? Include AM or PM.",
             "task": "What should I do each time?"}


class Interpretation(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task: str = Field(default="", max_length=MAX_REQUEST_CHARS)
    days: list[Annotated[int, Field(ge=0, le=6)]] = Field(default_factory=list, max_length=7)
    month_day: int | None = Field(default=None, ge=1, le=31)
    times: list[Annotated[str, Field(pattern=r"^(?:[01][0-9]|2[0-3]):[0-5][0-9]$")]] = Field(default_factory=list, max_length=2)
    alternate_weeks: bool = False
    until: date | None = Field(default=None, strict=False)
    clarify: Literal["day", "time", "task"] | None = None


async def interpret(settings, action: str, text: str, now: datetime) -> Interpretation | None:
    if not routine_text_safe(text):
        return None
    async with httpx.AsyncClient(trust_env=False) as client:
        return await research_ollama.ollama_json_chat(
            settings, client=client, timeout_seconds=15, schema=Interpretation.model_json_schema(), model_cls=Interpretation,
            system=("Copy the user's task verbatim. Days are 0 Sunday to 6 Saturday, empty for daily. "
                    "Use month_day for monthly, HH:MM for times, 08:00 for morning. 'Twice at 9 and 5' is 09:00 and 17:00. "
                    "Clarify missing or ambiguous days and times. Resolve pause dates to their next YYYY-MM-DD."),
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


def preview(job: ScheduledJob, action: str, now: datetime) -> str:
    if action == "delete" or job.paused_until_ms == -1:
        when = "No future runs." if action == "delete" else "Paused until you resume it."
    else:
        base = datetime.fromtimestamp(max(now.timestamp(), ((job.paused_until_ms or 0) - 1) / 1000), now.tzinfo)
        slot = slot_time(job.cron_expr, base, forward=True, anchor_ms=job.anchor_ms)
        when = f"Next run {slot:%A, %B %d at %I:%M %p %Z} ({job.tz})."
    return f"{action.capitalize()} this routine. {job.schedule_text}, {job.request_text}. {when} It only reports to you in this chat."


def register_routine_executor(gate, data_dir: Path) -> None:
    def execute(payload: dict) -> str:
        if not st.scheduled_tasks_enabled() or scheduled_run_active():
            return "Scheduled tasks are unavailable right now."
        job = ScheduledJob(**payload["job"])
        action = payload["operation"]
        if job.chat_id != payload["_hearth_chat_id"] or action not in {"create", "pause", "resume", "delete"}:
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
        elif not (store.remove(job.id, job.chat_id) if action == "delete" else store.set_pause(job, now_ms=now_ms)):
            return "That routine has changed. Please ask again."
        return {"create": "Done. Routine saved.", "pause": "Routine paused.",
                "resume": "Routine resumed.", "delete": "Stopped. Routine deleted."}[action]

    gate.register_executor(ACTION, execute)
