"""Approval summaries for schedule_task / unschedule_task, built from tool args only."""

from __future__ import annotations

import sqlite3
from typing import Any

from hearth_nb.scheduled_tasks.schedule import ParsedJob, parse_scheduled_request


def describe_job(schedule_text: str, request_text: str) -> str:
    return f"{schedule_text}: {request_text}"


def scheduled_task_approval_summary(tool_name: str, kwargs: dict[str, Any]) -> str:
    if tool_name == "change_routine":
        return kwargs["preview"]
    if tool_name == "schedule_task":
        from hearth_nb.reminders.runtime import default_user_timezone

        parsed = parse_scheduled_request(str(kwargs.get("text") or ""), default_user_timezone())
        if isinstance(parsed, ParsedJob):
            return f"Run this on a schedule, in this chat: {describe_job(parsed.schedule_text, parsed.request_text)}"
        return "Save a scheduled task (I could not read that schedule)"
    from hearth_nb.scheduled_tasks.access import open_store

    try:
        job = open_store().get(str(kwargs.get("job_id") or ""))
    except (KeyError, OSError, sqlite3.Error):  # a summary must never raise
        job = None
    if job is None:
        return "Stop a scheduled task (it no longer exists)"
    return f"Stop this scheduled task: {describe_job(job.schedule_text, job.request_text)}"
