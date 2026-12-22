"""Approval-gated tools that create and remove scheduled jobs (HEA-336 slice 2)."""

from __future__ import annotations

import time
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult

from hearth_nb import scheduled_tasks as st
from hearth_nb.reminders.runtime import default_user_timezone
from hearth_nb.scheduled_tasks.access import open_store
from hearth_nb.scheduled_tasks.schedule import ParsedJob, ScheduleClarify, parse_scheduled_request
from hearth_nb.scheduled_tasks.store import TooManyJobsError
from hearth_nb.scheduled_tasks.summary import describe_job

_OFF = "Scheduled tasks are off (HEARTH_NB_SCHEDULED_TASKS_ENABLED=false)."
NOT_READY = "I can't run scheduled tasks yet, so I did not save anything."


class _ScheduleTask(Tool):
    name = "schedule_task"
    description = (
        "Save a request to run on a repeating schedule, after the user says yes. "
        "Pass the user's own words, for example 'every weekday at 8am, brief me on my calendar'."
    )
    parameters = {
        "type": "object",
        "properties": {"text": {"type": "string", "description": "The user's 'every ...' request, verbatim."}},
        "required": ["text"],
    }

    async def execute(self, **kw: Any) -> ToolResult:
        if not st.scheduled_tasks_enabled():
            return ToolResult(_OFF)
        from hearth_nb.watch.scheduled import scheduled_watch_request

        text = str(kw.get("text") or "")
        if scheduled_watch_request(text) is not None:
            return ToolResult("Send the page link, condition and schedule in one message to approve a page watch.")
        if not st.runner_ready():
            return ToolResult(NOT_READY)
        chat_id = str(kw.get("_hearth_chat_id") or "")
        if not chat_id:
            return ToolResult("TOOL_ERROR: no chat to schedule this in.")
        # Re-parse here: the approved text, not model-supplied cron fields, defines the job.
        parsed = parse_scheduled_request(text, default_user_timezone())
        if isinstance(parsed, ScheduleClarify):
            return ToolResult(parsed.question)
        if not isinstance(parsed, ParsedJob):
            return ToolResult("I could not read that as a schedule, so I did not save anything.")
        try:
            job = open_store().add(chat_id, parsed, now_ms=int(time.time() * 1000))
        except TooManyJobsError:
            return ToolResult("You already have the maximum number of scheduled tasks. Stop one first.")
        return ToolResult(f"Done. I'll do this: {describe_job(job.schedule_text, job.request_text)}.")


class _UnscheduleTask(Tool):
    name = "unschedule_task"
    description = "Stop and remove one scheduled task by its id, after the user says yes."
    parameters = {
        "type": "object",
        "properties": {"job_id": {"type": "string"}},
        "required": ["job_id"],
    }

    async def execute(self, **kw: Any) -> ToolResult:
        if not st.scheduled_tasks_enabled():
            return ToolResult(_OFF)
        chat_id = str(kw.get("_hearth_chat_id") or "")
        store = open_store()
        job = store.get(str(kw.get("job_id") or ""))
        if not chat_id or job is None or job.chat_id != chat_id or not store.remove(job.id, chat_id):
            return ToolResult("I could not find that scheduled task, so nothing changed.")
        return ToolResult(f"Stopped: {describe_job(job.schedule_text, job.request_text)}.")


def scheduled_task_tools() -> list[Tool]:
    return [_ScheduleTask(), _UnscheduleTask()]
